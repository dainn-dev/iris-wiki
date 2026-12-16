"""Parse multipart incrementally so the file limit applies before disk writes."""

from __future__ import annotations

from pathlib import Path
from typing import BinaryIO

from fastapi import Request
from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from openkb.add_service import UPLOAD_CHUNK_BYTES, _safe_upload_name
from openkb.backup_service import TransferError, ensure_free_space, max_restore_upload_bytes

_OVERHEAD = 64 * 1024


def _invalid() -> TransferError:
    return TransferError("error", "Expected one complete multipart upload in the file field.")


def _too_large() -> TransferError:
    return TransferError("too_large", "Restore upload exceeds the configured byte limit.", 413)


class _ArchivePart:
    def __init__(self, out: BinaryIO, limit: int, boundary: bytes) -> None:
        self.out = out
        self.limit = limit
        self.filename = ""
        self.size = 0
        self.done = False
        self.headers: dict[bytes, bytes] = {}
        self.field = bytearray()
        self.value = bytearray()
        self.header_bytes = 0
        self.parser = MultipartParser(
            boundary,
            {
                "on_part_begin": self.begin,
                "on_header_field": self.header_field,
                "on_header_value": self.header_value,
                "on_header_end": self.header_end,
                "on_headers_finished": self.headers_finished,
                "on_part_data": self.write,
                "on_end": self.finish,
            },
        )

    def begin(self) -> None:
        if self.filename:
            raise _invalid()

    def append_header(self, target: bytearray, data: bytes, start: int, end: int) -> None:
        self.header_bytes += end - start + 1
        if self.header_bytes > _OVERHEAD:
            raise _invalid()
        target.extend(data[start:end])

    def header_field(self, data: bytes, start: int, end: int) -> None:
        self.append_header(self.field, data, start, end)

    def header_value(self, data: bytes, start: int, end: int) -> None:
        self.append_header(self.value, data, start, end)

    def header_end(self) -> None:
        self.headers[bytes(self.field).lower()] = bytes(self.value)
        self.field.clear()
        self.value.clear()

    def headers_finished(self) -> None:
        kind, options = parse_options_header(self.headers.get(b"content-disposition", b""))
        filename = options.get(b"filename")
        if kind != b"form-data" or options.get(b"name") != b"file" or not filename:
            raise _invalid()
        name = _safe_upload_name(filename.decode("utf-8", errors="replace").replace("\\", "/"))
        if name in {".", ".."} or any(ord(char) < 32 or ord(char) == 127 for char in name):
            raise _invalid()
        self.filename = name

    def write(self, data: bytes, start: int, end: int) -> None:
        self.size += end - start
        if self.size > self.limit:
            raise _too_large()
        self.out.write(memoryview(data)[start:end])

    def finish(self) -> None:
        self.done = True


async def receive_archive(request: Request, path: Path) -> tuple[str, int]:
    kind, options = parse_options_header(request.headers.get("content-type"))
    boundary = options.get(b"boundary", b"")
    if kind != b"multipart/form-data" or not 1 <= len(boundary) <= 70:
        raise _invalid()
    limit = max_restore_upload_bytes()
    received = 0
    try:
        length = request.headers.get("content-length", "")
        if length.isdecimal():
            if int(length) > limit + _OVERHEAD:
                raise _too_large()
            await run_in_threadpool(ensure_free_space, path.parent, int(length))
        with path.open("xb") as out:
            part = _ArchivePart(out, limit, boundary)
            async for chunk in request.stream():
                received += len(chunk)
                if received > limit + _OVERHEAD:
                    raise _too_large()
                for offset in range(0, len(chunk), UPLOAD_CHUNK_BYTES):
                    await run_in_threadpool(
                        part.parser.write, chunk[offset : offset + UPLOAD_CHUNK_BYTES]
                    )
            part.parser.finalize()
            if not part.done or not part.filename:
                raise _invalid()
        return part.filename, part.size
    except (ClientDisconnect, MultipartParseError):
        raise _invalid() from None
