"""Global-config REST endpoints (GET/PATCH /api/v1/config).

An APIRouter (sibling of api_graph.py / api_output.py) so api.py stays under the
per-file line gate (tests/test_file_size.py). Global writes are serialized by
save_global_config's own lock (openkb/config.py), NOT the per-KB mutation lock,
so these endpoints need no create_app closure and extract cleanly.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool

from openkb import audit
from openkb.api_config import (
    apply_global_config_patch,
    list_available_models,
    read_global_config,
)
from openkb.api_models import (
    GlobalConfigPatchRequest,
    GlobalConfigResponse,
    ModelListResponse,
)
from openkb.auth import Principal
from openkb.permissions import require_permission

config_router = APIRouter()


@config_router.get("/api/v1/config", response_model=GlobalConfigResponse)
async def global_config_get(
    _: Principal = Depends(require_permission("kb.read")),
) -> GlobalConfigResponse:
    return read_global_config()


@config_router.patch("/api/v1/config", response_model=GlobalConfigResponse)
async def global_config_patch(
    request: GlobalConfigPatchRequest,
    fastapi_request: Request,
    principal: Principal = Depends(require_permission("settings")),
) -> GlobalConfigResponse:
    # apply_global_config_patch acquires a blocking portalocker flock; run it in
    # a threadpool so the async event loop is not frozen under lock contention
    # (matches the /init endpoint's run_in_threadpool offload in api.py). The
    # read path below holds no lock, so it stays on the event loop.
    await run_in_threadpool(apply_global_config_patch, request)
    ip = fastapi_request.client.host if fastapi_request.client else None
    await run_in_threadpool(audit.record, "config.update_global", actor=principal.id, ip=ip)
    return read_global_config()


@config_router.get("/api/v1/config/models", response_model=ModelListResponse)
async def config_models_list(
    kb: str | None = Query(default=None),
    _: Principal = Depends(require_permission("chat")),
) -> ModelListResponse:
    """Model ids from ``{OPENAI_API_BASE}/models`` for UI auto-suggest."""
    return await run_in_threadpool(list_available_models, kb)
