"""Portable backup and restore endpoints."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from anyio import CancelScope
from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.routing import APIRoute
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.types import Receive, Scope, Send

from openkb import audit, config
from openkb._backup_archive import (
    BackupConflict,
    BackupError,
    BackupPartialRequired,
    BackupPassphraseInvalid,
    BackupPassphraseRequired,
    BackupSizeLimit,
    valid_name,
)
from openkb.api_backup_models import (
    BackupCreateRequest,
    BackupCreateResponse,
    BackupErrorResponse,
    BackupPlanResponse,
    RestoreApplyRequest,
    RestoreApplyResponse,
    RestoredKbItem,
    RestoreUploadDeleteResponse,
    RestoreUploadResponse,
)
from openkb.api_backup_upload import receive_archive
from openkb.auth import Principal
from openkb.auth_store import AuthError
from openkb.backup import BACKUP_SUFFIX, RestoreResult, create_backup, restore_backup
from openkb.backup_bundle import (
    _sources,
    _target_conflicts,
    create_full_backup,
    read_backup_info,
    restore_full_backup,
)
from openkb.backup_service import (
    TICKET_TTL_SECONDS,
    UPLOAD_TTL_SECONDS,
    Kind,
    Transfer,
    TransferError,
    TransferRegistry,
    bundle_global_summary,
    discard,
    disk_full,
    global_has_secrets,
    kb_has_secrets,
    max_restore_uncompressed_bytes,
    paused_kbs,
)
from openkb.connectors.sync_service import GDriveSyncRegistry
from openkb.permissions import require_permission

logger = logging.getLogger(__name__)


def _registry(request: Request) -> TransferRegistry:
    return request.app.state.backup_registry


class _TransferRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def safe_handler(request: Request) -> Response:
            try:
                await run_in_threadpool(_registry(request).sweep)
                return await handle(request)
            except AuthError as exc:
                error = TransferError(exc.code, str(exc), exc.status)
            except TransferError as exc:
                error = exc
            except BackupPassphraseRequired:
                error = TransferError("passphrase_required", "A backup passphrase is required.")
            except BackupPassphraseInvalid:
                error = TransferError(
                    "passphrase_invalid", "Incorrect backup passphrase or damaged credentials."
                )
            except BackupConflict:
                error = TransferError("conflict", "A restore name or destination is already taken.")
            except BackupSizeLimit:
                error = TransferError(
                    "too_large", "Backup exceeds the uncompressed size limit.", 413
                )
            except BackupPartialRequired as exc:
                error = (
                    _space_error()
                    if disk_full(exc)
                    else TransferError(
                        "partial_required",
                        "Some sources could not be read. Allow a partial backup to skip them.",
                    )
                )
            except RequestValidationError:
                # FastAPI's default validation body can echo user input, including passphrases.
                error = TransferError("error", "Invalid backup or restore request.")
            except HTTPException as exc:
                detail = "Bearer token required." if exc.status_code == 401 else "Invalid request."
                code = (
                    "unauthenticated"
                    if exc.status_code == 401
                    and getattr(request.state, "auth_mode", None) == "users"
                    else "error"
                )
                error = TransferError(code, detail, exc.status_code)
            except Exception as exc:
                # The client gets a fixed message; keep the cause diagnosable here.
                # Only our own BackupError text is logged (it names paths, never
                # secret values); an arbitrary exception is logged by type alone.
                logger.warning(
                    "Backup/restore request failed: %s",
                    exc if isinstance(exc, BackupError) else type(exc).__name__,
                )
                error = (
                    _space_error()
                    if disk_full(exc)
                    else TransferError("error", "Could not complete the backup or restore request.")
                )
            return JSONResponse(
                {"detail": str(error), "code": error.code},
                status_code=error.status,
                headers={"Cache-Control": "no-store"},
            )

        return safe_handler


backup_router = APIRouter(
    prefix="/api/v1",
    route_class=_TransferRoute,
    responses={
        status: {"model": BackupErrorResponse} for status in (400, 401, 403, 404, 409, 413, 500)
    },
)
_AUTH = [Depends(require_permission("backup"))]


def _space_error() -> TransferError:
    return TransferError("error", "Insufficient free disk space for this transfer.", 500)


def _name(value: str) -> str:
    try:
        return valid_name(value)
    except ValueError:
        raise TransferError("error", "Invalid knowledge base name.") from None


def _single_source(value: str) -> tuple[str, Path]:
    name = _name(value)
    path = config.resolve_kb_alias(name).resolve()
    if not config._is_kb_dir(path):
        raise TransferError("not_found", "Knowledge base not found.", 404)
    return name, path


def _bundle_sources() -> tuple[list[tuple[str, Path]], list[dict]]:
    return _sources(config.kb_root_dir(), config.load_global_config())


def _plan(kb: str | None) -> BackupPlanResponse:
    global_secrets = global_has_secrets()
    entries: list[dict] = []
    if kb is None:
        good, skipped = _bundle_sources()
        entries.extend(
            {
                "name": item["name"],
                "path": item["path"],
                "has_secrets": False,
                "issue": _source_reason(item["reason"]),
            }
            for item in skipped
        )
    else:
        good = [_single_source(kb)]
    entries[:0] = [
        {"name": name, "path": str(path), "has_secrets": kb_has_secrets(path), "issue": None}
        for name, path in good
    ]
    return BackupPlanResponse.model_validate(
        {
            "scope": "all" if kb is None else "kb",
            "kbs": entries,
            "global_has_secrets": global_secrets,
            "needs_passphrase": (kb is None and global_secrets)
            or any(k["has_secrets"] for k in entries),
        }
    )


def _source_reason(reason: str) -> str:
    if reason in ("directory is missing", "not a knowledge base directory", "name is not portable"):
        return reason
    return "directory is unreadable or invalid"


def _skipped(kind: Kind, manifest: dict) -> list[dict]:
    def records(items: list[dict], name: str | None) -> list[dict]:
        return [
            {
                "name": name,
                "path": item["path"],
                "reason": item["reason"]
                if item["reason"] in ("secrets excluded", "symlink", "unreadable")
                else "unreadable or unsupported path",
            }
            for item in items
        ]

    if kind == "kb":
        return records(manifest["skipped"], manifest["kb_name"])
    result = [
        {"name": item["name"], "path": item["path"], "reason": _source_reason(item["reason"])}
        for item in manifest["skipped"]
    ]
    result.extend(records(manifest["global"]["skipped"], None))
    for kb in manifest["kbs"]:
        result.extend(records(kb["skipped"], kb["name"]))
    return result


@backup_router.get("/backup/plan", dependencies=_AUTH)
async def plan_backup(
    request: Request, response: Response, kb: str | None = None
) -> BackupPlanResponse:
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(_plan, kb)


@backup_router.post("/backup")
async def backup_endpoint(
    body: BackupCreateRequest,
    request: Request,
    response: Response,
    principal: Principal = Depends(require_permission("backup")),
) -> BackupCreateResponse:
    response.headers["Cache-Control"] = "no-store"
    registry = _registry(request)
    with registry.operation():
        args: dict[str, Any] = {
            "include_secrets": body.include_secrets,
            "passphrase": body.passphrase.get_secret_value() if body.passphrase else None,
            "allow_partial": body.allow_partial,
        }
        kind: Kind
        if body.kb is None:
            sources, skipped = await run_in_threadpool(_bundle_sources)
            if skipped and not body.allow_partial:
                raise BackupPartialRequired()
            kind, label = "bundle", "openkb-full"
        else:
            label, kb_dir = await run_in_threadpool(_single_source, body.kb)
            sources = [(label, kb_dir)]
            kind = "kb"
        state = request.app.state
        async with paused_kbs(
            [path for _, path in sources], state.gdrive_registry, state.upload_registry
        ):
            # Keep the guard and quiescence until the worker either publishes a ticket or cleans up.
            with CancelScope(shield=True):
                result = await run_in_threadpool(_build, registry, kind, label, sources, args)
                ip = request.client.host if request.client else None
                await run_in_threadpool(
                    audit.record,
                    "backup.create",
                    actor=principal.id,
                    target=kind,
                    kb=body.kb,
                    ip=ip,
                )
                return result


def _build(
    registry: TransferRegistry, kind: Kind, label: str, sources: list[tuple[str, Path]], args: dict
) -> BackupCreateResponse:
    directory = registry.new_directory()
    path = directory / "archive.zip"
    try:
        filename = f"{label}-{datetime.now():%Y%m%d-%H%M%S}{BACKUP_SUFFIX}"
        if kind == "kb":
            manifest = create_backup(sources[0][1], path, name=label, **args)
            names = [manifest["kb_name"]]
        else:
            manifest = create_full_backup(path, _expected_sources=sources, **args)
            names = [kb["name"] for kb in manifest["kbs"]]
        size = path.stat().st_size
        result = BackupCreateResponse.model_validate(
            {
                "ticket": "",
                "filename": filename,
                "size": size,
                "kind": kind,
                "includes_secrets": manifest["includes_secrets"],
                "kbs": names,
                "skipped": _skipped(kind, manifest),
                "expires_in": TICKET_TTL_SECONDS,
            }
        )
        result.ticket = registry.register_download(path, filename, kind, size)
        return result
    except BaseException:
        discard(directory)
        raise


class _OneShotFile(FileResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Range requests cannot resume a one-shot download. Send the entire file.
        scope = {**scope, "headers": [(k, v) for k, v in scope["headers"] if k != b"range"]}
        try:
            await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                await run_in_threadpool(discard, Path(self.path).parent)


@backup_router.get("/backup/download/{ticket}", response_class=FileResponse)
async def download_backup(ticket: str, request: Request) -> FileResponse:
    with CancelScope(shield=True):
        entry = await run_in_threadpool(_registry(request).take_download, ticket)
    return _OneShotFile(
        entry.path,
        filename=entry.filename,
        media_type="application/zip",
        headers={
            "Cache-Control": "no-store",
            "Accept-Ranges": "none",
            "Referrer-Policy": "no-referrer",
        },
    )


def _inspect_upload(
    path: Path, filename: str, size: int, registry: TransferRegistry
) -> RestoreUploadResponse:
    try:
        info = read_backup_info(path)
        kind: Kind = info["kind"]
        manifest = info["manifest"]
        if kind == "kb":
            kbs = [
                {
                    "name": manifest["kb_name"],
                    "source_path": manifest["source_kb_dir"],
                    "includes_secrets": manifest["includes_secrets"],
                }
            ]
            global_info = None
        else:
            kbs = manifest["kbs"]
            global_info = bundle_global_summary(path, manifest)
        conflicts = _target_conflicts(config.kb_root_dir(), kbs, config.load_global_config())
        response = RestoreUploadResponse.model_validate(
            {
                "upload_id": "",
                "filename": filename,
                "size": size,
                "kind": kind,
                "created_at": manifest["created_at"],
                "openkb_version": manifest["openkb_version"],
                "source_platform": manifest["source_platform"],
                "includes_secrets": manifest["includes_secrets"],
                "kbs": [{**kb, "conflict": conflicts.get(kb["name"])} for kb in kbs],
                "global": global_info,
                "skipped": _skipped(kind, manifest),
                "expires_in": UPLOAD_TTL_SECONDS,
            }
        )
    except Exception as exc:
        logger.warning("Uploaded restore archive rejected: %s", exc)
        raise TransferError("invalid_archive", "Not a valid OpenKB backup archive.") from None
    response.upload_id = registry.register_upload(path, filename, kind, size)
    return response


@backup_router.post(
    "/restore/upload",
    dependencies=_AUTH,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["file"],
                        "properties": {"file": {"type": "string", "format": "binary"}},
                    }
                }
            },
        }
    },
)
async def upload_restore(request: Request, response: Response) -> RestoreUploadResponse:
    response.headers["Cache-Control"] = "no-store"
    registry = _registry(request)
    directory = await run_in_threadpool(registry.new_directory)
    path = directory / "archive.zip"
    try:
        filename, size = await receive_archive(request, path)
        with CancelScope(shield=True):
            return await run_in_threadpool(_inspect_upload, path, filename, size, registry)
    except BaseException:
        with CancelScope(shield=True):
            await run_in_threadpool(discard, directory)
        raise


def _restored_item(result: RestoreResult, drive: GDriveSyncRegistry) -> RestoredKbItem:
    warnings = list(result.warnings)
    try:
        drive.resume_enabled(result.name, result.kb_dir)
    except Exception:
        warnings.append("Could not restart Google Drive sync. Check the connector settings.")
    return RestoredKbItem(
        name=result.name,
        path=str(result.kb_dir),
        includes_secrets=result.includes_secrets,
        warnings=warnings,
    )


def _apply_restore(
    entry: Transfer, body: RestoreApplyRequest, drive: GDriveSyncRegistry
) -> RestoreApplyResponse:
    passphrase = body.passphrase.get_secret_value() if body.passphrase else None
    max_bytes = max_restore_uncompressed_bytes()
    root = config.kb_root_dir()
    if entry.kind == "kb":
        if body.skip_existing or body.overwrite_global:
            raise TransferError("error", "skip_existing and overwrite_global require a bundle.")
        name = (
            _name(body.name)
            if body.name is not None
            else read_backup_info(entry.path)["manifest"]["kb_name"]
        )
        if _target_conflicts(root, [{"name": name}], config.load_global_config()):
            raise BackupConflict()
        result = restore_backup(
            entry.path,
            name=name,
            path=root / name,
            passphrase=passphrase,
            skip_secrets=body.skip_secrets,
            max_bytes=max_bytes,
        )
        return RestoreApplyResponse(
            kind="kb", restored=[_restored_item(result, drive)], skipped=[], warnings=[]
        )
    if body.name is not None:
        raise TransferError("error", "name is only valid for a single-KB archive.")
    full = restore_full_backup(
        entry.path,
        root=root,
        skip_existing=body.skip_existing,
        overwrite_global=body.overwrite_global,
        passphrase=passphrase,
        skip_secrets=body.skip_secrets,
        max_bytes=max_bytes,
    )
    return RestoreApplyResponse.model_validate(
        {
            "kind": "bundle",
            "restored": [_restored_item(item, drive) for item in full.restored_kbs],
            "skipped": [
                {
                    "name": item["name"],
                    "reason": _source_reason(item["reason"])
                    if item["reason"] != "name is already taken"
                    and not item["reason"].startswith("target already exists")
                    else "name or destination is already taken",
                }
                for item in full.skipped_kbs
            ],
            "global": {
                "users_applied": full.users_applied,
                "settings_applied": full.global_keys_applied,
                "settings_kept": full.global_keys_kept,
                "env_keys_applied": full.env_keys_applied,
                "env_keys_kept": full.env_keys_kept,
                "skills_applied": full.skills_applied,
                "skills_kept": full.skills_kept,
            },
            "warnings": full.warnings,
        }
    )


def _restore(
    registry: TransferRegistry, body: RestoreApplyRequest, drive: GDriveSyncRegistry
) -> RestoreApplyResponse:
    with registry.hold_for_restore(body.upload_id) as entry:
        try:
            return _apply_restore(entry, body, drive)
        except (BackupPassphraseRequired, BackupPassphraseInvalid, BackupConflict, BackupSizeLimit):
            raise
        except BackupError as exc:
            logger.warning("Restore failed: %s", exc)
            if disk_full(exc):
                raise _space_error() from None
            raise TransferError(
                "invalid_archive", "Could not verify or restore the backup archive."
            ) from None


@backup_router.post("/restore")
async def restore_endpoint(
    body: RestoreApplyRequest,
    request: Request,
    response: Response,
    principal: Principal = Depends(require_permission("backup")),
) -> RestoreApplyResponse:
    response.headers["Cache-Control"] = "no-store"
    registry = _registry(request)
    with registry.operation(), CancelScope(shield=True):
        result = await run_in_threadpool(
            _restore, registry, body, request.app.state.gdrive_registry
        )
    ip = request.client.host if request.client else None
    await run_in_threadpool(
        audit.record, "backup.restore", actor=principal.id, target=result.kind, kb=body.name, ip=ip
    )
    return result


@backup_router.delete("/restore/upload/{upload_id}", dependencies=_AUTH)
async def delete_restore_upload(upload_id: str, request: Request) -> RestoreUploadDeleteResponse:
    await run_in_threadpool(_registry(request).cancel_upload, upload_id)
    return RestoreUploadDeleteResponse(deleted=True)
