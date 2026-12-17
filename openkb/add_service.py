"""App-local upload jobs; request handlers stage bytes, then observe detached work."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from collections import OrderedDict
from pathlib import Path
from threading import Event
from typing import Any, AsyncIterator
from uuid import uuid4

from fastapi import HTTPException, UploadFile, status
from starlette.concurrency import run_in_threadpool

from openkb import audit
from openkb.api_models import (
    AddCounts,
    AddFileItem,
    AddProgressFile,
    AddProgressSnapshot,
    AddResponse,
)
from openkb.cli import SUPPORTED_EXTENSIONS, _add_for_api
from openkb.config import LlmCredentialBundle, resolve_credential_bundle
from openkb.converter import artifact_name_key

logger = logging.getLogger(__name__)

MAX_CONCURRENT_COMPILES = 5
UPLOAD_CHUNK_BYTES = 1024 * 1024
MAX_UPLOAD_FILE_BYTES = int(os.environ.get("OPENKB_MAX_UPLOAD_FILE_BYTES", str(100 * 1024 * 1024)))
MAX_UPLOAD_REQUEST_BYTES = int(
    os.environ.get("OPENKB_MAX_UPLOAD_REQUEST_BYTES", str(500 * 1024 * 1024))
)


def _safe_upload_name(filename: str | None) -> str:
    name = Path(filename or "").name
    if not name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is missing a filename.",
        )
    return name


def _reserve_upload_path(raw_dir: Path, upload: UploadFile, reserved: set[str]) -> tuple[Path, str]:
    """Plan a live raw path without writing anything there before commit."""
    original_name = _safe_upload_name(upload.filename)
    suffix = Path(original_name).suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Unsupported file type: {suffix}. "
                f"Supported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}"
            ),
        )
    saved_path = raw_dir / original_name
    stem, original_suffix = saved_path.stem, saved_path.suffix
    counter = 1
    while artifact_name_key(saved_path.name) in reserved:
        saved_path = raw_dir / f"{stem}-{counter}{original_suffix}"
        counter += 1
    reserved.add(artifact_name_key(saved_path.name))
    return saved_path, original_name


async def _write_upload(
    saved_path: Path,
    upload: UploadFile,
    request_bytes_so_far: int,
) -> int:
    """Copy a request-owned upload into private staging, enforcing byte limits."""
    try:
        file_bytes = 0
        with saved_path.open("wb") as handle:
            while chunk := await upload.read(UPLOAD_CHUNK_BYTES):
                file_bytes += len(chunk)
                request_bytes = request_bytes_so_far + file_bytes
                if file_bytes > MAX_UPLOAD_FILE_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=(f"Uploaded file exceeds limit of {MAX_UPLOAD_FILE_BYTES} bytes."),
                    )
                if request_bytes > MAX_UPLOAD_REQUEST_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            f"Upload request exceeds limit of {MAX_UPLOAD_REQUEST_BYTES} bytes."
                        ),
                    )
                handle.write(chunk)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Upload save failed: {exc}",
        ) from exc
    finally:
        await upload.close()
    return file_bytes


async def _add_saved_file(
    kb_dir: Path,
    staged_path: Path,
    original_name: str,
    *,
    bundle: LlmCredentialBundle,
    stop: Event,
    upload_path: Path,
    uploaded_by: str = "api-token",
    restrict_owner: str | None = None,
    kb: str = "",
    client_ip: str | None = None,
) -> AddFileItem:
    def _execute() -> AddFileItem:
        result = _add_for_api(
            staged_path,
            kb_dir,
            bundle=bundle,
            _batch_stop=stop,
            upload_path=upload_path,
            uploaded_by=uploaded_by,
            restrict_owner=restrict_owner,
        )
        audit_outcome = (
            "denied"
            if getattr(result, "denied", False)
            else "failed"
            if result.status == "failed"
            else "ok"
        )
        audit.record(
            "doc.add",
            actor=uploaded_by,
            target=original_name,
            kb=kb,
            ip=client_ip,
            outcome=audit_outcome,
        )
        return AddFileItem(
            original_name=original_name,
            saved_path=result.saved_path,
            status=result.status,
            message=result.message,
        )

    return await run_in_threadpool(_execute)


# Retain the latest terminal snapshot per KB for reopening the progress dialog.
# Bound both its lifetime and the number of retained KBs independently of active jobs.
_TERMINAL_TTL_SECONDS = 3600
_MAX_TERMINAL_SNAPSHOTS = 64


class UploadJob:
    def __init__(self, names: list[str], *, stream: bool) -> None:
        self.progress = AddProgressSnapshot(
            id=uuid4().hex,
            started_at=time.time(),
            files=[AddProgressFile(index=index, name=name) for index, name in enumerate(names)],
        )
        # Only the initiating SSE response consumes these frames. Status reads
        # the snapshot instead. The multipart file limit also bounds the frames.
        self._events: list[tuple[str, dict[str, Any]]] | None = [] if stream else None
        self._changed = asyncio.Event()
        self.task: asyncio.Task[AddResponse | Exception]

    def emit(self, event: str, data: dict[str, Any]) -> None:
        if self._events is not None:
            self._events.append((event, data))
            self._changed.set()

    async def events(self) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        events = self._events
        assert events is not None
        cursor = 0
        while True:
            while cursor < len(events):
                event, data = events[cursor]
                cursor += 1
                yield event, data
                if event == "done":
                    return
            self._changed.clear()
            await self._changed.wait()

    async def result(self) -> AddResponse:
        # Cancellation of a non-streaming request cancels only its wait.
        outcome = await asyncio.shield(self.task)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def counts(self) -> AddCounts:
        return AddCounts(
            added_count=sum(file.status == "added" for file in self.progress.files),
            skipped_count=sum(file.status == "skipped" for file in self.progress.files),
            failed_count=sum(file.status == "failed" for file in self.progress.files),
        )


class UploadRegistry:
    """One upload per resolved KB path; only accessed on the app's event loop."""

    def __init__(self) -> None:
        self._staging: dict[Path, asyncio.Event] = {}
        self._running: dict[Path, UploadJob] = {}
        self._finished: OrderedDict[Path, tuple[float, AddProgressSnapshot]] = OrderedDict()
        # Paths with a KB-lifecycle operation (delete) in flight. Set BEFORE
        # checking/stopping anything else so a new add POST that arrives mid-delete
        # also gets 409, instead of racing a detached upload worker against rmtree.
        self._blocked: set[Path] = set()

    def block_new(self, kb_dir: Path, *, drain: bool = False) -> None:
        if not drain and (kb_dir in self._staging or kb_dir in self._running):
            raise HTTPException(status_code=409, detail="An upload is already running for this KB.")
        if kb_dir in self._blocked:
            raise HTTPException(status_code=409, detail="This KB is already being deleted.")
        self._blocked.add(kb_dir)

    async def drain(self, kb_dir: Path) -> None:
        """Wait for staging and detached processing after blocking new uploads."""
        if ready := self._staging.get(kb_dir):
            await ready.wait()
        if job := self._running.get(kb_dir):
            await asyncio.shield(job.task)

    def allow_new(self, kb_dir: Path) -> None:
        self._blocked.discard(kb_dir)

    def discard(self, kb_dir: Path) -> None:
        """Drop any terminal snapshot for ``kb_dir`` (e.g. after a successful delete)."""
        self._finished.pop(kb_dir, None)

    async def accept(
        self,
        kb: str,
        kb_dir: Path,
        files: list[UploadFile],
        *,
        stream: bool,
        uploaded_by: str,
        restrict_owner: str | None,
        client_ip: str | None,
    ) -> UploadJob:
        if kb_dir in self._blocked:
            raise HTTPException(
                status_code=409,
                detail={"code": "kb_deleting", "message": "This KB is being deleted."},
            )
        if kb_dir in self._staging or kb_dir in self._running:
            raise HTTPException(status_code=409, detail="An upload is already running for this KB.")
        if not files:
            raise HTTPException(status_code=400, detail="No files uploaded.")

        # No request-owned UploadFile reaches the detached worker. Keep bytes
        # out of raw/ so a watcher cannot ingest them before the uploader does.
        self._staging[kb_dir] = asyncio.Event()
        staging = kb_dir / ".openkb" / "staging" / f"upload-{uuid4().hex}"
        try:
            bundle = resolve_credential_bundle(kb_dir)
            raw_dir = kb_dir / "raw"
            reserved = (
                {artifact_name_key(path.name) for path in raw_dir.iterdir()}
                if raw_dir.is_dir()
                else set()
            )
            saved = [_reserve_upload_path(raw_dir, upload, reserved) for upload in files]
            staging.mkdir(parents=True, mode=0o700)
            request_bytes = 0
            for (path, _), upload in zip(saved, files):
                request_bytes += await _write_upload(staging / path.name, upload, request_bytes)
            job = UploadJob([name for _, name in saved], stream=stream)
            job.task = asyncio.create_task(
                self._run(
                    job,
                    kb,
                    kb_dir,
                    staging,
                    saved,
                    bundle,
                    uploaded_by=uploaded_by,
                    restrict_owner=restrict_owner,
                    client_ip=client_ip,
                )
            )
            self._running[kb_dir] = job
            self._finished.pop(kb_dir, None)
            return job
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        finally:
            self._staging.pop(kb_dir).set()

    async def _run(
        self,
        job: UploadJob,
        kb: str,
        kb_dir: Path,
        staging: Path,
        saved: list[tuple[Path, str]],
        bundle: LlmCredentialBundle,
        *,
        uploaded_by: str,
        restrict_owner: str | None,
        client_ip: str | None,
    ) -> AddResponse | Exception:
        progress = job.progress
        job.emit(
            "start", {"endpoint": "add", "kb": kb, "file_count": len(saved), "job_id": progress.id}
        )
        # Bound the whole per-file worker (including commit wait) so neither
        # staging nor the number of processing rows exceeds the batch limit.
        slots = asyncio.Semaphore(MAX_CONCURRENT_COMPILES)
        stop = Event()
        completed: set[int] = set()

        async def process(index: int, upload_path: Path, name: str) -> AddFileItem | None:
            async with slots:
                if stop.is_set():
                    return None
                payload = {"original_name": name, "saved_path": str(upload_path)}
                job.emit("uploaded", payload)
                progress.files[index].status = "processing"
                job.emit("file_start", {**payload, "index": index})
                staged_path = staging / upload_path.name
                try:
                    item = await _add_saved_file(
                        kb_dir,
                        staged_path,
                        name,
                        bundle=bundle,
                        stop=stop,
                        upload_path=upload_path,
                        uploaded_by=uploaded_by,
                        restrict_owner=restrict_owner,
                        kb=kb,
                        client_ip=client_ip,
                    )
                    completed.add(index)
                    progress.files[index] = AddProgressFile.model_validate(
                        {
                            "index": index,
                            "name": name,
                            "status": item.status,
                            "message": item.message,
                        }
                    )
                except Exception:
                    stop.set()
                    raise
                finally:
                    staged_path.unlink(missing_ok=True)
                job.emit("file_done", {**item.model_dump(), "index": index})
                return item

        try:
            # Drain in-flight workers even on job failure, before unblocking
            # a new upload or deletion. Gather returns results in upload order.
            outcomes = await asyncio.gather(
                *(process(index, path, name) for index, (path, name) in enumerate(saved)),
                return_exceptions=True,
            )
            items: list[AddFileItem] = []
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    raise outcome
                if outcome is not None:
                    items.append(outcome)
            progress.result = job.counts()
            result = AddResponse(kb=kb, files=items, **progress.result.model_dump())
            progress.phase = "done"
            job.emit("final", result.model_dump())
            return result
        except Exception as exc:
            # Preserve the old stream/JSON failure behavior. The status endpoint
            # does not need exception details (which can contain local paths).
            logger.exception("Upload job %s failed", progress.id)
            progress.error = "Upload processing failed (see server logs)."
            progress.phase = "error"
            for file in progress.files:
                if file.status in ("pending", "processing"):
                    file.status = "failed"
                    file.message = progress.error
                    if file.index not in completed:
                        await run_in_threadpool(
                            audit.record,
                            "doc.add",
                            actor=uploaded_by,
                            target=file.name,
                            kb=kb,
                            ip=client_ip,
                            outcome="failed",
                        )
            progress.result = job.counts()
            message = exc.detail if isinstance(exc, HTTPException) else f"Add failed: {exc}"
            job.emit("error", {"message": message})
            return exc
        finally:
            shutil.rmtree(staging, ignore_errors=True)
            progress.finished_at = time.time()
            self._finished[kb_dir] = (time.monotonic(), progress)
            del self._running[kb_dir]
            self._prune()
            job.emit("done", {})

    def _prune(self) -> None:
        cutoff = time.monotonic() - _TERMINAL_TTL_SECONDS
        while self._finished:
            completed_at, _ = next(iter(self._finished.values()))
            if completed_at > cutoff and len(self._finished) <= _MAX_TERMINAL_SNAPSHOTS:
                break
            self._finished.popitem(last=False)

    def snapshot(self, kb_dir: Path) -> AddProgressSnapshot | None:
        self._prune()
        job = self._running.get(kb_dir)
        if job is not None:
            return job.progress.model_copy(deep=True)
        finished = self._finished.get(kb_dir)
        return finished[1] if finished is not None else None

    async def wait_for_jobs(self) -> None:
        # Lifespan shutdown happens after the server has stopped accepting requests.
        for job in list(self._running.values()):
            await asyncio.shield(job.task)
