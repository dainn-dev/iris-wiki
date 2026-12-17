"""Global-config REST endpoints (GET/PATCH /api/v1/config).

An APIRouter (sibling of api_graph.py / api_output.py) so api.py stays under the
per-file line gate (tests/test_file_size.py). Global writes are serialized by
save_global_config's own lock (openkb/config.py), NOT the per-KB mutation lock,
so these endpoints need no create_app closure and extract cleanly.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Annotated

import litellm
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, StringConstraints

from openkb import audit, config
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
from openkb.config import resolve_credential_bundle
from openkb.model_routing import litellm_model_id
from openkb.permissions import require_permission

logger = logging.getLogger(__name__)
config_router = APIRouter()


class ModelConnectionTest(BaseModel):
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]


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


@config_router.post("/api/v1/config/models/test", status_code=204)
async def config_models_test(
    request: ModelConnectionTest,
    _: Principal = Depends(require_permission("settings")),
) -> Response:
    """Probe a custom model with the saved server credentials, without saving it."""
    # Checked on the RAW id, before any gateway `openai/` prefixing below:
    # these LiteLLM providers can start an interactive device-code login mid
    # completion (a blocking poll loop), and a probe must never trigger that.
    # Prefixing would otherwise turn "chatgpt/x" into "openai/chatgpt/x" and
    # slip it past a check made on the final model id.
    if request.model.startswith(("chatgpt/", "github_copilot/")):
        raise HTTPException(
            status_code=400, detail="This test does not support device-code sign-in models."
        )
    bundle = await run_in_threadpool(resolve_credential_bundle, config.GLOBAL_CONFIG_DIR)
    model_id = litellm_model_id(request.model, gateway=bool(bundle.base_url))

    try:
        await asyncio.wait_for(
            litellm.acompletion(
                model=model_id,
                messages=[{"role": "user", "content": "Reply OK."}],
                max_tokens=16,
                timeout=20,
                num_retries=0,
                caching=False,
                api_key=bundle.api_key,
                base_url=bundle.base_url,
                extra_headers=bundle.extra_headers or None,
            ),
            timeout=20,
        )
    except Exception as exc:
        # Provider exceptions can contain bearer tokens, URLs, or response bodies.
        logger.info("Model connection test failed: %s", type(exc).__name__)
        if isinstance(exc, (litellm.AuthenticationError, litellm.PermissionDeniedError)):
            detail = "The provider rejected the saved credentials or model access."
        elif isinstance(exc, litellm.NotFoundError):
            detail = "The model was not found by the configured endpoint."
        elif isinstance(exc, (asyncio.TimeoutError, litellm.Timeout)):
            detail = "The model did not respond in time."
        elif isinstance(exc, litellm.RateLimitError):
            detail = "The provider is rate limiting requests or the quota is exhausted."
        else:
            detail = "The model request failed. Check the model ID and saved credentials."
        raise HTTPException(status_code=502, detail=detail) from None
    return Response(status_code=204)
