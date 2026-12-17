"""Private transfer staging, expiry, and coordination for backup and restore."""

from __future__ import annotations

import errno
import hmac
import io
import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
from contextlib import ExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, AsyncIterator, Iterator, Literal
from zipfile import ZipFile

from anyio import CancelScope
from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from openkb import _backup_global, config
from openkb._backup_archive import SECRET_PATHS, ByteBudget, stream_member
from openkb._backup_global import (
    ENV_FILE,
    SECRET_FILES,
    SETTINGS,
    SKILLS,
    USERS_FILE,
    load_settings,
)
from openkb.backup import _check_digest, _linked
from openkb.backup_bundle import _registry_paths, list_backup_kbs
from openkb.connectors.sync_service import SyncInProgressError

if TYPE_CHECKING:
    from openkb.add_service import UploadRegistry
    from openkb.connectors.sync_service import GDriveSyncRegistry

TICKET_TTL_SECONDS = 600
UPLOAD_TTL_SECONDS = 1800
# Streamed-upload byte cap: the compressed archive, enforced while it is
# written to disk.
DEFAULT_MAX_RESTORE_UPLOAD_BYTES = 20 * 1024**3
# Aggregate uncompressed budget for a restore (outer archive files plus
# expanded inner KB archives for a bundle): generous but finite, so a crafted
# archive cannot exhaust server disk purely through expansion.
DEFAULT_MAX_RESTORE_UNCOMPRESSED_BYTES = 50 * 1024**3
_DIR_NAME_RE = re.compile(r"openkb-transfer-[A-Za-z0-9_-]+")
Kind = Literal["kb", "bundle"]


def _positive_int_env(key: str, default: int) -> int:
    raw = os.environ.get(key)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value <= 0:
        raise TransferError("error", f"{key} must be a positive byte count.", 500)
    return value


def max_restore_upload_bytes() -> int:
    return _positive_int_env("OPENKB_MAX_RESTORE_BYTES", DEFAULT_MAX_RESTORE_UPLOAD_BYTES)


def max_restore_uncompressed_bytes() -> int:
    return _positive_int_env(
        "OPENKB_MAX_RESTORE_UNCOMPRESSED_BYTES", DEFAULT_MAX_RESTORE_UNCOMPRESSED_BYTES
    )


class TransferError(Exception):
    """An API-safe diagnostic: ``code``/``status`` map directly onto the
    binding JSON error contract. Always constructed with a fixed, human
    message — never built from a raw caught exception's text, which could
    echo a passphrase or another secret value back to the client."""

    def __init__(self, code: str, detail: str, status: int = 400) -> None:
        super().__init__(detail)
        self.code = code
        self.status = status


class TransferBusyError(TransferError):
    def __init__(self, detail: str = "A backup or restore is already running.") -> None:
        super().__init__("busy", detail, 409)


# ---------------------------------------------------------------------------
# Transfers directory
# ---------------------------------------------------------------------------


def transfers_dir() -> Path:
    """Resolve the private staging directory.

    Re-reads ``config.GLOBAL_CONFIG_DIR`` on every call (not cached at import
    time) so a test that monkeypatches it is honored.
    """
    return config.GLOBAL_CONFIG_DIR.resolve() / "transfers"


def _reject_if_overlaps_kb_or_skills(path: Path) -> None:
    occupied = {p.resolve() for _, p in list_backup_kbs()}
    occupied.update(p.resolve() for _, p in _registry_paths(config.load_global_config()))
    occupied.add(_backup_global.skills_root().resolve())
    for other in occupied:
        if path == other or path.is_relative_to(other) or other.is_relative_to(path):
            raise TransferError(
                "error",
                "Backup transfers directory must be outside KB and skill directories.",
                500,
            )


def _private_dir() -> Path:
    path = transfers_dir()
    _reject_if_overlaps_kb_or_skills(path)
    if os.path.lexists(path):
        info = path.lstat()
        if _linked(info) or not stat.S_ISDIR(info.st_mode):
            raise TransferError("error", "Backup transfers path is not a plain directory.", 500)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        path.chmod(0o700)
    return path


def ensure_free_space(directory: Path, needed: int) -> None:
    try:
        free = shutil.disk_usage(directory).free
    except OSError:
        return
    if free < needed:
        raise TransferError("error", "Insufficient free disk space for this transfer.", 500)


def disk_full(exc: BaseException) -> bool:
    """Walk an exception's ``__cause__`` chain for an out-of-space OSError.

    ``create_backup``/``restore_backup`` wrap the underlying OSError in a
    ``BackupError`` (sometimes more than once), so the raw errno can be
    several ``__cause__`` hops below the exception the caller sees.
    """
    cause: BaseException | None = exc
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, OSError) and (
            cause.errno in {errno.ENOSPC, getattr(errno, "EDQUOT", -1)}
            or getattr(cause, "winerror", None) in {39, 112}
        ):
            return True
        cause = cause.__cause__
    return False


def discard(directory: Path) -> None:
    shutil.rmtree(directory, ignore_errors=True)


# ---------------------------------------------------------------------------
# Transfer registry: download tickets, staged uploads, the busy guard
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Transfer:
    path: Path
    filename: str
    kind: Kind
    size: int
    expires_at: float


class TransferRegistry:
    """One instance per FastAPI app (``app.state.backup_registry``).

    Tickets/upload_ids are opaque ``secrets.token_urlsafe`` keys into these
    dicts — never used to build a filesystem path from client input; the path
    a client can reach is always looked up as a dict VALUE by that key.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._operation = threading.Lock()
        self._downloads: dict[bytes, Transfer] = {}
        self._uploads: dict[str, Transfer] = {}
        self._restoring: str | None = None

    @contextmanager
    def operation(self) -> Iterator[None]:
        """Guard the single heavy create/restore slot; 409 busy if taken."""
        if not self._operation.acquire(blocking=False):
            raise TransferBusyError()
        try:
            yield
        finally:
            self._operation.release()

    def new_directory(self, *, needed: int = 0) -> Path:
        root = _private_dir()
        ensure_free_space(root, max(needed, 1024 * 1024))
        return Path(tempfile.mkdtemp(prefix="openkb-transfer-", dir=root))

    # -- downloads ------------------------------------------------------

    def register_download(self, path: Path, filename: str, kind: Kind, size: int) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._downloads[token.encode("ascii")] = Transfer(
                path, filename, kind, size, time.monotonic() + TICKET_TTL_SECONDS
            )
        return token

    def take_download(self, ticket: str) -> Transfer:
        """Single-use: pop (invalidate) the matching ticket here, before the
        caller starts streaming the file. Scans every key (no early exit) so
        elapsed time does not leak how many characters matched."""
        candidate = ticket.encode("utf-8")
        with self._lock:
            match = None
            for key in self._downloads:
                if hmac.compare_digest(key, candidate):
                    match = key
            entry = self._downloads.pop(match) if match is not None else None
        if entry is None or entry.expires_at <= time.monotonic() or not entry.path.is_file():
            if entry is not None:
                discard(entry.path.parent)
            raise TransferError("not_found", "Download ticket is unknown, used or expired.", 404)
        return entry

    # -- uploads ----------------------------------------------------------

    def register_upload(self, path: Path, filename: str, kind: Kind, size: int) -> str:
        upload_id = secrets.token_urlsafe(32)
        with self._lock:
            self._uploads[upload_id] = Transfer(
                path, filename, kind, size, time.monotonic() + UPLOAD_TTL_SECONDS
            )
        return upload_id

    def _get_upload(self, upload_id: str) -> Transfer:
        entry = self._uploads.get(upload_id)
        if entry is None or entry.expires_at <= time.monotonic():
            raise TransferError("not_found", "Restore upload is unknown or expired.", 404)
        return entry

    @contextmanager
    def hold_for_restore(self, upload_id: str) -> Iterator[Transfer]:
        with self._lock:
            entry = self._get_upload(upload_id)
            self._restoring = upload_id
        try:
            yield entry
        except BaseException:
            raise  # Keep the staged upload on failure.
        else:
            with self._lock:
                del self._uploads[upload_id]
            discard(entry.path.parent)
        finally:
            with self._lock:
                self._restoring = None

    def cancel_upload(self, upload_id: str) -> None:
        with self._lock:
            if upload_id == self._restoring:
                raise TransferError("busy", "This upload is being restored.", 409)
            entry = self._get_upload(upload_id)
            del self._uploads[upload_id]
        discard(entry.path.parent)

    # -- expiry -------------------------------------------------------------

    def sweep(self) -> None:
        now = time.monotonic()
        with self._lock:
            expired = [
                self._downloads.pop(key)
                for key, entry in list(self._downloads.items())
                if entry.expires_at <= now
            ]
            expired.extend(
                self._uploads.pop(key)
                for key, entry in list(self._uploads.items())
                if entry.expires_at <= now and key != self._restoring
            )
        for entry in expired:
            discard(entry.path.parent)

    def sweep_startup(self) -> None:
        """Remove aged, orphaned transfer directories left by a prior process."""
        root = transfers_dir()
        if not os.path.lexists(root):
            return
        root = _private_dir()
        cutoff = time.time() - UPLOAD_TTL_SECONDS
        for path in root.iterdir():
            if not _DIR_NAME_RE.fullmatch(path.name):
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode) and not _linked(info) and info.st_mtime <= cutoff:
                discard(path)


@asynccontextmanager
async def paused_kbs(
    paths: list[Path], drive: GDriveSyncRegistry, uploads: UploadRegistry
) -> AsyncIterator[None]:
    """Drain writers that can modify archived files outside the ingest lock.

    Watcher ingest prepares under .openkb/staging (excluded from the archive)
    and publishes under the ingest lock, so it can remain active.
    """
    blocked: list[Path] = []
    stack = ExitStack()
    try:
        for path in dict.fromkeys(paths):
            try:
                uploads.block_new(path, drain=True)
            except HTTPException:
                raise TransferBusyError("A KB lifecycle operation is already running.") from None
            blocked.append(path)
        for path in blocked:
            await uploads.drain(path)
        for path in blocked:
            try:
                with CancelScope(shield=True):
                    await run_in_threadpool(stack.enter_context, drive.pause_for_backup(path))
            except SyncInProgressError:
                raise TransferBusyError("Google Drive is already paused for backup.") from None
        yield
    finally:
        try:
            with CancelScope(shield=True):
                await run_in_threadpool(stack.close)
        finally:
            for path in blocked:
                uploads.allow_new(path)


def kb_has_secrets(kb_dir: Path) -> bool:
    return any((kb_dir / relative).is_file() for relative in SECRET_PATHS)


def global_has_secrets() -> bool:
    return any((config.GLOBAL_CONFIG_DIR / name).is_file() for name in SECRET_FILES)


def bundle_global_summary(archive: Path, manifest: dict) -> dict:
    """Public summary of the bundle's global section.

    ``global.yaml`` is plaintext configuration (not a credential): reporting
    its top-level KEYS is safe, but this never reads the encrypted
    ``secrets.enc`` member's ciphertext (only its presence, by path) and never
    needs a passphrase.
    """
    section = manifest["global"]
    files = {record["path"]: record for record in section["files"]}
    skills = sorted(
        {
            path[len(SKILLS) :].split("/", 1)[0]
            for path in (*section["directories"], *files)
            if path.startswith(SKILLS) and path != SKILLS
        }
    )
    settings_keys: list[str] = []
    if SETTINGS in files:
        with ZipFile(archive) as zf, io.BytesIO() as out:
            digest = stream_member(
                zf, zf.getinfo(SETTINGS), ByteBudget(_backup_global.MAX_SETTINGS_BYTES), out
            )
            _check_digest(files[SETTINGS], digest)
            settings_keys = sorted(
                load_settings(out.getvalue()).keys() - _backup_global.MACHINE_KEYS
            )
    names = _backup_global.manifest_secret_files(section)
    return {
        "settings_keys": settings_keys,
        "has_env": ENV_FILE in names,
        "has_users": USERS_FILE in names,
        "skills": skills,
    }
