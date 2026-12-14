"""Multipart upload and progress endpoints."""

from __future__ import annotations

from typing import AsyncIterator

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import StreamingResponse

from openkb.add_service import UploadJob, UploadRegistry
from openkb.api_helpers import _resolve_kb, _sse, require_bearer_token
from openkb.api_models import AddProgressSnapshot, AddResponse

add_router = APIRouter(dependencies=[Depends(require_bearer_token)])


def _registry(request: Request) -> UploadRegistry:
    return request.app.state.upload_registry


async def _stream_job(job: UploadJob) -> AsyncIterator[str]:
    async for event, data in job.events():
        yield _sse(event, data)


@add_router.post("/api/v1/add", response_model=AddResponse)
async def add_endpoint(
    request: Request,
    kb: str = Form(...),
    stream: str = Form("true"),
    files: list[UploadFile] = File(default=[]),
) -> AddResponse | StreamingResponse:
    streaming = stream.strip().lower() not in {"false", "0", "no", "off"}
    job = await _registry(request).accept(kb, _resolve_kb(kb).resolve(), files, stream=streaming)
    if streaming:
        return StreamingResponse(_stream_job(job), media_type="text/event-stream")
    return await job.result()


@add_router.get("/api/v1/add/active", response_model=AddProgressSnapshot | None)
async def active_add_endpoint(request: Request, kb: str = Query(...)) -> AddProgressSnapshot | None:
    return _registry(request).snapshot(_resolve_kb(kb).resolve())
