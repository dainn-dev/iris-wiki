"""FastAPI REST service for OpenKB query and chat."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import Any

import litellm
from agents import set_tracing_disabled
from dotenv import load_dotenv
from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    status,
)
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from openkb.add_service import UploadRegistry
from openkb.agent.chat import build_chat_session_agent, iter_chat_turn_events
from openkb.agent.chat_session import delete_session, list_sessions, load_session
from openkb.agent.query import build_run_config_from_bundle, run_query
from openkb.api_add_router import add_router
from openkb.api_auth_router import AuthRateLimiter, auth_router
from openkb.api_backup_router import backup_router
from openkb.api_chatgpt_router import ChatGPTConnection, chatgpt_router
from openkb.api_config import apply_kb_config_patch, read_kb_config
from openkb.api_config_router import config_router
from openkb.api_connectors_router import connectors_router
from openkb.api_documents_router import documents_router
from openkb.api_generation_router import generation_router
from openkb.api_graph import graph_router
from openkb.api_helpers import (
    _configure_cors,
    _init_kb_for_api,
    _load_or_create_session,
    _mount_web_ui,
    _resolve_kb,
    _save_query_answer,
    _stream_chat,
    _stream_query,
    _stream_recompile,
    _stream_remove,
    _stream_watch_events,
    audit_recompile,
    audit_remove,
    document_owner_check,
)
from openkb.api_kbs import _list_knowledge_bases
from openkb.api_kbs_router import kbs_router
from openkb.api_models import (
    ChatRequest,
    ChatResponse,
    ChatSessionDeleteRequest,
    ChatSessionDeleteResponse,
    ChatSessionListResponse,
    ChatSessionLoadRequest,
    ChatSessionLoadResponse,
    EnvWritten,
    InitRequest,
    InitResponse,
    KbConfigPatchRequest,
    KbConfigResponse,
    KbListResponse,
    KbRequest,
    LintRequest,
    LintResponse,
    ListResponse,
    MetaResponse,
    QueryRequest,
    QueryResponse,
    RecompileRequest,
    RecompileResponse,
    RemoveRequest,
    RemoveResponse,
    StatusResponse,
    WatchStartRequest,
    WatchStatusResponse,
)
from openkb.api_output import output_router
from openkb.api_pages_router import pages_router
from openkb.auth import Principal, auth_error_response, protect_access_log
from openkb.auth_store import AuthError, auth_mode
from openkb.backup_service import TransferRegistry
from openkb.cli import (
    get_kb_list,
    get_kb_status,
    iter_recompile,
    run_lint_report,
    run_remove_for_api,
)
from openkb.config import (
    DEFAULT_CONFIG,
    resolve_credential_bundle,
    resolve_effective_config,
    resolve_init_kb_dir,
    validate_kb_name,
)
from openkb.connectors.sync_service import GDriveSyncRegistry
from openkb.log import append_log
from openkb.permissions import (
    can_remove_document,
    enforce_permission,
    has_permission,
    require_permission,
)
from openkb.watch_service import WatchRegistry

logger = logging.getLogger(__name__)


def create_app() -> FastAPI:
    # One registry per app instance so each TestClient is isolated.
    # Keep process-wide setup inside create_app() so importing the module
    # does not mutate global state for tests or library consumers.
    set_tracing_disabled(True)
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    litellm.suppress_debug_info = True
    load_dotenv()

    registry = WatchRegistry()
    gdrive_registry = GDriveSyncRegistry()
    upload_registry = UploadRegistry()
    backup_registry = TransferRegistry()
    protect_access_log()

    # Per-KB asyncio locks for async mutation endpoints (lint/recompile).
    # kb_ingest_lock tracks reentrancy in threading.local, but the event loop
    # runs all requests on one thread, so concurrent same-KB mutations are
    # mis-counted as re-entrant and bypass mutual exclusion. An asyncio.Lock
    # serializes same-KB mutations *before* they enter the threading lock,
    # eliminating the hazard without touching locks.py.
    kb_mutation_locks: dict[str, asyncio.Lock] = {}

    def _kb_mutation_lock(kb: str) -> asyncio.Lock:
        lock = kb_mutation_locks.get(kb)
        if lock is None:
            lock = asyncio.Lock()
            kb_mutation_locks[kb] = lock
        return lock

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Factory launches do not expose the bind host. Warn only in open mode.
        if await run_in_threadpool(auth_mode) == "open":
            logger.warning(
                "The REST API is unauthenticated. Before exposing it, configure "
                "an admin user or set OPENKB_API_TOKEN."
            )
        await run_in_threadpool(backup_registry.sweep_startup)
        gdrive_registry.resume_all()
        try:
            yield
        finally:
            registry.stop_all()
            gdrive_registry.stop_all()
            await upload_registry.wait_for_jobs()

    app = FastAPI(title="OpenKB API", lifespan=lifespan)
    app.state.gdrive_registry = gdrive_registry
    app.state.upload_registry = upload_registry
    app.state.backup_registry = backup_registry
    app.state.chatgpt_connection = ChatGPTConnection()
    # Rate limiting is in-memory and therefore per PROCESS: a multi-worker
    # deployment (e.g. multiple uvicorn workers) gets one independent bucket
    # per worker rather than one shared bucket. Acceptable for this phase —
    # cross-worker limiting would need a shared store (e.g. a file or a cache
    # server) this module deliberately does not add.
    app.state.auth_limiter = AuthRateLimiter()

    _configure_cors(app)
    app.add_exception_handler(AuthError, auth_error_response)
    app.include_router(add_router)
    app.include_router(auth_router)
    app.include_router(backup_router)
    app.include_router(chatgpt_router)
    app.include_router(graph_router)
    app.include_router(output_router)
    app.include_router(config_router)
    app.include_router(kbs_router)
    app.include_router(pages_router)
    app.include_router(documents_router)
    app.include_router(connectors_router)

    @app.get("/api/v1/kbs", response_model=KbListResponse)
    async def list_kbs_endpoint(
        _: Principal = Depends(require_permission("kb.read")),
    ) -> KbListResponse:
        return KbListResponse(**_list_knowledge_bases())

    @app.get("/api/v1/meta", response_model=MetaResponse)
    async def meta_endpoint(
        _: Principal = Depends(require_permission("kb.read")),
    ) -> MetaResponse:
        from openkb import __version__

        return MetaResponse(version=__version__)

    @app.get("/api/v1/kb/config", response_model=KbConfigResponse)
    async def kb_config_get_endpoint(
        kb: str = Query(...),
        _: Principal = Depends(require_permission("kb.read")),
    ) -> KbConfigResponse:
        return read_kb_config(_resolve_kb(kb))

    @app.patch("/api/v1/kb/config", response_model=KbConfigResponse)
    async def kb_config_patch_endpoint(
        request: KbConfigPatchRequest,
        _: Principal = Depends(require_permission("kb.config")),
    ) -> KbConfigResponse:
        # The merge-PATCH is a read-modify-write over config.yaml + .env; hold
        # the per-KB mutation lock so two concurrent patches cannot drop fields.
        kb_dir = _resolve_kb(request.kb)
        async with _kb_mutation_lock(request.kb):
            apply_kb_config_patch(kb_dir, request)
        return read_kb_config(kb_dir)

    @app.post("/api/v1/init", response_model=InitResponse)
    async def init_endpoint(
        request: InitRequest,
        _: Principal = Depends(require_permission("kb.create")),
    ) -> InitResponse:
        try:
            kb_name = validate_kb_name(request.kb)
            kb_dir = resolve_init_kb_dir(kb_name, request.path)
            # Run lock-holding work in a threadpool so each request gets its
            # own threading.local (kb_ingest_lock reentrancy is per-thread)
            # and the event loop is not blocked by file I/O / flock.
            result = await run_in_threadpool(
                _init_kb_for_api,
                kb_dir,
                kb_name,
                model=request.model,
                api_key=request.api_key,
                openai_api_base=request.openai_api_base,
            )
        except (ValueError, FileExistsError) as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Init failed: {exc}",
            ) from exc

        return InitResponse(
            kb=kb_name,
            created=bool(result["created"]),
            env_written=EnvWritten(**result["env_written"]),
            message=str(result["message"]),
        )

    @app.post("/api/v1/query", response_model=QueryResponse)
    async def query_endpoint(
        request: QueryRequest,
        fastapi_request: Request,
        principal: Principal = Depends(require_permission("chat")),
    ) -> Any:
        if request.save:
            enforce_permission(principal, "page.edit")
        kb_dir = _resolve_kb(request.kb)
        bundle = resolve_credential_bundle(kb_dir)
        config = resolve_effective_config(kb_dir)[0]
        model = config.get("model", DEFAULT_CONFIG["model"])
        run_config = build_run_config_from_bundle(model, bundle)

        if request.stream:
            return StreamingResponse(
                _stream_query(request, kb_dir, model, fastapi_request, bundle=bundle),
                media_type="text/event-stream",
            )

        try:
            answer = await run_query(
                request.question,
                kb_dir,
                model,
                stream=False,
                run_config=run_config,
                bundle=bundle,
            )
            append_log(kb_dir / "wiki", "query", request.question)
            saved_path = (
                _save_query_answer(kb_dir, request.question, answer) if request.save else None
            )
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Query failed: {exc}",
            ) from exc
        return QueryResponse(
            answer=answer,
            saved_path=str(saved_path) if saved_path else None,
        )

    @app.post("/api/v1/chat", response_model=ChatResponse)
    async def chat_endpoint(
        request: ChatRequest,
        fastapi_request: Request,
        principal: Principal = Depends(require_permission("chat")),
    ) -> Any:
        kb_dir = _resolve_kb(request.kb)
        bundle = resolve_credential_bundle(kb_dir)
        session = _load_or_create_session(kb_dir, request.session_id, owner=principal.id)
        read_only = not has_permission(principal, "page.edit")
        # A per-request model override switches this session's model before the
        # run_config/agent are built; save() persists the choice immediately so
        # it survives a failed turn and is returned by /chat/sessions/load.
        if request.model and request.model.strip() and request.model.strip() != session.model:
            session.model = request.model.strip()
            session.save()
        run_config = build_run_config_from_bundle(session.model, bundle)

        if request.stream:
            return StreamingResponse(
                _stream_chat(
                    request, kb_dir, session, fastapi_request, bundle=bundle, read_only=read_only
                ),
                media_type="text/event-stream",
            )

        try:
            answer = ""
            append_log(kb_dir / "wiki", "query", request.message)
            agent = build_chat_session_agent(kb_dir, session, bundle=bundle, read_only=read_only)
            async for event in iter_chat_turn_events(
                agent, session, request.message, run_config=run_config
            ):
                if event["event"] == "final":
                    answer = event["data"]["answer"]
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Chat failed: {exc}",
            ) from exc
        return ChatResponse(
            session_id=session.id,
            answer=answer,
            turn_count=session.turn_count,
        )

    @app.post("/api/v1/chat/sessions", response_model=ChatSessionListResponse)
    async def chat_sessions_endpoint(
        request: KbRequest,
        _: Principal = Depends(require_permission("chat")),
    ) -> ChatSessionListResponse:
        kb_dir = _resolve_kb(request.kb)
        try:
            sessions = list_sessions(kb_dir)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"List sessions failed: {exc}",
            ) from exc
        return ChatSessionListResponse(kb=request.kb, sessions=sessions)

    @app.post("/api/v1/chat/sessions/load", response_model=ChatSessionLoadResponse)
    async def chat_session_load_endpoint(
        request: ChatSessionLoadRequest,
        _: Principal = Depends(require_permission("chat")),
    ) -> ChatSessionLoadResponse:
        kb_dir = _resolve_kb(request.kb)
        try:
            session = load_session(kb_dir, request.session_id)
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Chat session not found: {request.session_id}",
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Load session failed: {exc}",
            ) from exc
        return ChatSessionLoadResponse(
            session_id=session.id,
            title=session.title,
            turn_count=session.turn_count,
            model=session.model,
            user_turns=session.user_turns,
            assistant_texts=session.assistant_texts,
            assistant_traces=session.assistant_traces,
        )

    @app.post("/api/v1/chat/sessions/delete", response_model=ChatSessionDeleteResponse)
    async def chat_session_delete_endpoint(
        request: ChatSessionDeleteRequest,
        principal: Principal = Depends(require_permission("chat")),
    ) -> ChatSessionDeleteResponse:
        kb_dir = _resolve_kb(request.kb)
        try:
            if not has_permission(principal, "users.manage"):
                session = load_session(kb_dir, request.session_id)
                if session.owner != principal.id:
                    raise AuthError("forbidden", "You can only delete your own chat sessions.", 403)
            deleted = delete_session(kb_dir, request.session_id)
        except AuthError:
            raise
        except FileNotFoundError:
            deleted = False
        except ValueError as exc:
            raise HTTPException(400, "Invalid chat session ID.") from exc
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Delete session failed: {exc}",
            ) from exc
        if not deleted:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Chat session not found: {request.session_id}",
            )
        return ChatSessionDeleteResponse(deleted=True)

    @app.post("/api/v1/list", response_model=ListResponse)
    async def list_endpoint(
        request: KbRequest,
        principal: Principal = Depends(require_permission("kb.read")),
    ) -> ListResponse:
        kb_dir = _resolve_kb(request.kb)
        try:
            inventory = get_kb_list(kb_dir)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"List failed: {exc}",
            ) from exc
        for doc in inventory["documents"]:
            doc["can_remove"] = can_remove_document(principal, doc.get("uploaded_by"))
        return ListResponse(**inventory)

    @app.post("/api/v1/status", response_model=StatusResponse)
    async def status_endpoint(
        request: KbRequest,
        _: Principal = Depends(require_permission("kb.read")),
    ) -> StatusResponse:
        kb_dir = _resolve_kb(request.kb)
        try:
            return StatusResponse(**get_kb_status(kb_dir))
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Status failed: {exc}",
            ) from exc

    @app.post("/api/v1/lint", response_model=LintResponse)
    async def lint_endpoint(
        request: LintRequest,
        principal: Principal = Depends(require_permission("lint")),
    ) -> LintResponse:
        if request.fix:
            enforce_permission(principal, "lint.fix")
        kb_dir = _resolve_kb(request.kb)
        bundle = resolve_credential_bundle(kb_dir)
        try:
            # Only fix=True mutations need serialization; read-only lint
            # (fix=False) is a report and may run concurrently.
            if request.fix:
                async with _kb_mutation_lock(request.kb):
                    return LintResponse(**await run_lint_report(kb_dir, fix=True, bundle=bundle))
            return LintResponse(**await run_lint_report(kb_dir, fix=False, bundle=bundle))
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Lint failed: {exc}",
            ) from exc

    @app.post("/api/v1/remove", response_model=RemoveResponse)
    async def remove_endpoint(
        request: RemoveRequest,
        fastapi_request: Request,
        principal: Principal = Depends(require_permission("doc.remove_own")),
    ) -> Any:
        kb_dir = _resolve_kb(request.kb)
        ip = fastapi_request.client.host if fastapi_request.client else None
        if request.stream:
            return StreamingResponse(
                _stream_remove(request, kb_dir, principal=principal, ip=ip),
                media_type="text/event-stream",
            )
        result = await run_in_threadpool(
            run_remove_for_api,
            kb_dir,
            request.identifier,
            keep_raw=request.keep_raw,
            keep_empty=request.keep_empty,
            dry_run=request.dry_run,
            can_remove=document_owner_check(principal),
        )
        status_value = audit_remove(request, principal, ip, result)
        if status_value == "forbidden":
            raise AuthError("forbidden", result["message"], 403)
        if status_value == "not_found":
            raise HTTPException(
                status_code=404, detail=result.get("message", "Document not found.")
            )
        if status_value == "multiple":
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "Identifier matches multiple documents.",
                    "candidates": result.get("candidates", []),
                },
            )
        return RemoveResponse(**result)

    @app.post("/api/v1/recompile", response_model=RecompileResponse)
    async def recompile_endpoint(
        request: RecompileRequest,
        fastapi_request: Request,
        principal: Principal = Depends(require_permission("doc.remove_own")),
    ) -> Any:
        if request.all_docs:
            enforce_permission(principal, "doc.recompile_all")
        if request.refresh_schema:
            enforce_permission(principal, "kb.config")
        kb_dir = _resolve_kb(request.kb)
        bundle = resolve_credential_bundle(kb_dir)
        if request.stream:
            lock = _kb_mutation_lock(request.kb)
            return StreamingResponse(
                _stream_recompile(
                    request, kb_dir, lock, fastapi_request, bundle=bundle, principal=principal
                ),
                media_type="text/event-stream",
            )
        # Aggregate the async generator into a single JSON response. Terminal
        # errors map to HTTP codes; the final event carries the aggregate.
        targets: list[dict] | None = None
        candidates: list[dict[str, str]] | None = None
        error_code: int | None = None
        error_message: str | None = None
        result: dict = {}
        async with _kb_mutation_lock(request.kb):
            async for event in iter_recompile(
                kb_dir,
                request.doc_name,
                all_docs=request.all_docs,
                dry_run=request.dry_run,
                refresh_schema=request.refresh_schema,
                bundle=bundle,
                can_recompile=document_owner_check(principal),
            ):
                name = event.get("event")
                if name == "plan":
                    targets = event.get("targets", [])
                elif name == "error":
                    error_code = event.get("code", 500)
                    error_message = event.get("message", "Recompile failed.")
                    candidates = event.get("candidates")
                elif name == "final":
                    result = event
        await audit_recompile(request, fastapi_request, principal, error_code)
        if error_code is not None:
            if error_code == 403:
                raise AuthError("forbidden", error_message or "Recompile denied.", 403)
            if error_code == 409 and candidates is not None:
                raise HTTPException(
                    status_code=409,
                    detail={"message": error_message, "candidates": candidates},
                )
            raise HTTPException(status_code=error_code, detail=error_message)
        return RecompileResponse(
            status=result.get("status", "done"),
            total=result.get("total", 0),
            recompiled=result.get("recompiled", 0),
            skipped=result.get("skipped", 0),
            docs=result.get("docs", []),
            targets=targets,
            candidates=candidates,
        )

    @app.post("/api/v1/watch/start", response_model=WatchStatusResponse)
    async def watch_start_endpoint(
        request: WatchStartRequest,
        _: Principal = Depends(require_permission("watch")),
    ) -> WatchStatusResponse:
        kb_dir = _resolve_kb(request.kb)
        try:
            registry.start(request.kb, kb_dir, debounce=request.debounce)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Watch start failed: {exc}",
            ) from exc
        return WatchStatusResponse(**registry.status(request.kb))

    @app.post("/api/v1/watch/stop", response_model=WatchStatusResponse)
    async def watch_stop_endpoint(
        request: KbRequest,
        _: Principal = Depends(require_permission("watch")),
    ) -> WatchStatusResponse:
        _resolve_kb(request.kb)
        if not registry.stop(request.kb):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No active watcher for KB: {request.kb}",
            )
        # Return the real post-stop status. If the worker was mid-compile and
        # entered draining mode, status() reports active=True; otherwise it
        # reports active=False after the watcher has been removed.
        return WatchStatusResponse(**registry.status(request.kb))

    @app.post("/api/v1/watch/status", response_model=WatchStatusResponse)
    async def watch_status_endpoint(
        request: KbRequest,
        _: Principal = Depends(require_permission("kb.read")),
    ) -> WatchStatusResponse:
        _resolve_kb(request.kb)
        return WatchStatusResponse(**registry.status(request.kb))

    @app.get("/api/v1/watch/events")
    async def watch_events_endpoint(
        request: Request,
        kb: str = Query(..., min_length=1),
        max_events: int | None = Query(default=None, ge=1),
        timeout_seconds: float | None = Query(default=None, ge=0),
        _: Principal = Depends(require_permission("kb.read")),
    ) -> Any:
        _resolve_kb(kb)
        return StreamingResponse(
            _stream_watch_events(registry, kb, max_events, timeout_seconds, request),
            media_type="text/event-stream",
        )

    app.include_router(generation_router(_kb_mutation_lock))

    # Catch-all for unknown API paths so they return JSON 404 instead of being
    # swallowed by the StaticFiles mount below (which serves index.html for SPA
    # routing and would turn API 404s into HTML 200s).
    @app.api_route(
        "/api/{path:path}",
        methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
    )
    async def api_not_found(path: str) -> Any:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Not found",
        )

    _mount_web_ui(app)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the OpenKB REST API.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7566)
    parser.add_argument("--reload", action="store_true")
    args = parser.parse_args()

    import uvicorn

    # Use the factory so uvicorn can reload a fresh app instance and so the
    # module can be imported without triggering global side effects.
    uvicorn.run(
        "openkb.api:create_app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        factory=True,
    )


if __name__ == "__main__":
    main()
