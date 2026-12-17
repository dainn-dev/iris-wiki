"""HTTP helpers and SSE streams used by :mod:`openkb.api`."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool
from starlette.staticfiles import StaticFiles

from openkb import audit
from openkb.agent.chat import build_chat_session_agent, iter_chat_turn_events
from openkb.agent.chat_session import ChatSession, load_session
from openkb.agent.query import (
    build_query_agent,
    build_run_config_from_bundle,
    iter_agent_response_events,
)
from openkb.api_models import (
    ChatRequest,
    DeckRequest,
    QueryRequest,
    RecompileRequest,
    RemoveRequest,
    SkillRequest,
)
from openkb.auth import Principal
from openkb.auth import require_bearer_token as require_bearer_token
from openkb.cli import (
    initialize_kb,
    iter_recompile,
    run_remove_for_api,
    save_exploration,
)
from openkb.config import (
    DEFAULT_CONFIG,
    register_kb_alias,
    resolve_effective_config,
    resolve_kb_alias,
)
from openkb.log import append_log
from openkb.permissions import can_remove_document
from openkb.watch_service import WatchRegistry


def _configure_cors(app: FastAPI) -> None:
    """Allow browser frontends to call the API (configurable via env)."""
    raw = os.environ.get("OPENKB_CORS_ORIGINS", "")
    wildcard = raw.strip() == "*"
    if wildcard:
        origins = ["*"]
    else:
        origins = [o.strip() for o in raw.split(",") if o.strip()] or [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:7566",
            "http://127.0.0.1:7566",
        ]
    # A wildcard origin with credentials is insecure: any site can issue
    # credentialed cross-origin requests. Reject this combination by forcing
    # credentials off for wildcards, which still allows unauthenticated
    # cross-origin GETs but blocks cookie/token-bearing requests.
    allow_credentials = not wildcard
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=allow_credentials,
        allow_methods=["*"],
        allow_headers=["*"],
    )


def _mount_web_ui(app: FastAPI) -> None:
    """Serve the bundled web UI at ``/`` when the ``web/`` bundle exists.

    The Vite build outputs to ``openkb/web`` (shipped inside the wheel via
    hatchling ``artifacts``), so the bundle sits next to this module for both
    installed packages and source checkouts. Absent (API-only install / UI not
    built) the mount is simply skipped. Mounting under the API origin avoids
    cross-origin fetch from ``file://`` so the SPA can call the REST endpoints.
    """
    web_dir = Path(__file__).resolve().parent / "web"
    if web_dir.is_dir():
        app.mount("/", StaticFiles(directory=str(web_dir), html=True), name="web-ui")


def _resolve_kb(value: str) -> Path:
    try:
        kb_dir = resolve_kb_alias(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    if not _is_kb_dir(kb_dir):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Not a knowledge base: {value}",
        )
    return kb_dir


def _is_kb_dir(kb_dir: Path) -> bool:
    """A directory counts as a KB when it has both ``.openkb`` and ``wiki``."""
    return (kb_dir / ".openkb").is_dir() and (kb_dir / "wiki").is_dir()


def _init_kb_for_api(
    kb_dir: Path,
    kb_name: str,
    *,
    model: str | None,
    api_key: str | None,
    openai_api_base: str | None,
) -> dict:
    """Run ``initialize_kb`` + ``register_kb_alias`` off the event loop.

    Both touch file locks (``register_kb_alias`` holds the global-config
    lock); running them in a threadpool gives each request its own
    ``threading.local`` so ``kb_ingest_lock``'s reentrancy bookkeeping is
    correct, and avoids blocking the event loop.
    """
    result = initialize_kb(
        kb_dir,
        model=model,
        api_key=api_key,
        openai_api_base=openai_api_base,
    )
    register_kb_alias(kb_name, kb_dir)
    return result


def _save_query_answer(kb_dir: Path, question: str, answer: str) -> Path | None:
    return save_exploration(kb_dir, question, answer)


def _load_or_create_session(
    kb_dir: Path, session_id: str | None, *, owner: str | None = None
) -> ChatSession:
    if session_id:
        try:
            return load_session(kb_dir, session_id)
        except ValueError as exc:
            raise HTTPException(400, "Invalid chat session ID.") from exc
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Chat session not found: {session_id}",
            ) from exc

    config = resolve_effective_config(kb_dir)[0]
    model = config.get("model", DEFAULT_CONFIG["model"])
    language = config.get("language", "en")
    return ChatSession.new(kb_dir, model, language, owner=owner)


def _sse(event: str, data: dict[str, Any]) -> str:
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n"


async def _stream_query(
    request: QueryRequest,
    kb_dir: Path,
    model: str,
    fastapi_request: Request,
    *,
    bundle=None,
) -> AsyncIterator[str]:
    yield _sse("start", {"endpoint": "query"})
    run_config = build_run_config_from_bundle(model, bundle)
    try:
        config = resolve_effective_config(kb_dir)[0]
        language = config.get("language", "en")
        images_enabled = bool(config.get("images_enabled", True))
        agent = build_query_agent(
            str(kb_dir / "wiki"),
            model,
            language=language,
            bundle=bundle,
            images_enabled=images_enabled,
        )
        final_answer = ""
        async for event in iter_agent_response_events(
            agent, request.question, run_config=run_config
        ):
            data = event["data"]
            if event["event"] == "final":
                # Persist the fully-computed answer *before* checking for a
                # disconnect: the caller asked to save it, so a client that
                # drops at the last moment must not lose the write. Only the
                # client-facing SSE frame is skipped when disconnected.
                final_answer = data["answer"]
                saved_path = (
                    _save_query_answer(kb_dir, request.question, final_answer)
                    if request.save
                    else None
                )
                append_log(kb_dir / "wiki", "query", request.question)
                if await fastapi_request.is_disconnected():
                    break
                yield _sse(
                    "final",
                    {
                        "answer": final_answer,
                        "saved_path": str(saved_path) if saved_path else None,
                    },
                )
            else:
                if await fastapi_request.is_disconnected():
                    break
                yield _sse(event["event"], data)
    except Exception as exc:
        yield _sse("error", {"message": f"Query failed: {exc}"})
    yield _sse("done", {})


async def _stream_chat(
    request: ChatRequest,
    kb_dir: Path,
    session: ChatSession,
    fastapi_request: Request,
    *,
    bundle=None,
    read_only: bool = False,
) -> AsyncIterator[str]:
    yield _sse("start", {"endpoint": "chat", "session_id": session.id})
    run_config = build_run_config_from_bundle(session.model, bundle)
    try:
        append_log(kb_dir / "wiki", "query", request.message)
        agent = build_chat_session_agent(kb_dir, session, bundle=bundle, read_only=read_only)
        async for event in iter_chat_turn_events(
            agent, session, request.message, run_config=run_config
        ):
            if await fastapi_request.is_disconnected():
                break
            yield _sse(event["event"], event["data"])
    except Exception as exc:
        yield _sse("error", {"message": f"Chat failed: {exc}"})
    yield _sse("done", {})


def document_owner_check(principal: Principal) -> Callable[[dict], bool]:
    return lambda metadata: can_remove_document(principal, metadata.get("uploaded_by"))


def audit_remove(
    request: RemoveRequest, principal: Principal, ip: str | None, result: dict
) -> str | None:
    result_status: str | None = result.get("status")
    if result_status in {"forbidden", "removed", "partial"}:
        audit.record(
            "doc.remove",
            actor=principal.id,
            kb=request.kb,
            ip=ip,
            target=result.get("doc_name"),
            outcome={"forbidden": "denied", "removed": "ok", "partial": "partial"}[result_status],
        )
    return result_status


async def audit_recompile(
    request: RecompileRequest, raw_request: Request, principal: Principal, error_code: int | None
) -> None:
    if request.dry_run and error_code != 403:
        return
    await run_in_threadpool(
        audit.record,
        "doc.recompile_all" if request.all_docs else "doc.recompile",
        actor=principal.id,
        kb=request.kb,
        ip=raw_request.client.host if raw_request.client else None,
        outcome="denied" if error_code == 403 else "failed" if error_code else "ok",
    )


async def _stream_remove(
    request: RemoveRequest,
    kb_dir: Path,
    *,
    principal: Principal,
    ip: str | None,
) -> AsyncIterator[str]:
    """SSE view of remove: start, plan, per-stage progress, final, done.

    Maps ``run_remove_for_api``'s status codes to events so a streaming
    client can react to ``not_found`` / ``multiple`` / ``partial`` without
    waiting on an HTTP error.
    """
    yield _sse("start", {"endpoint": "remove", "identifier": request.identifier})
    try:
        result = await run_in_threadpool(
            run_remove_for_api,
            kb_dir,
            request.identifier,
            keep_raw=request.keep_raw,
            keep_empty=request.keep_empty,
            dry_run=request.dry_run,
            can_remove=document_owner_check(principal),
        )
        status_value = await run_in_threadpool(audit_remove, request, principal, ip, result)
        if status_value == "forbidden":
            yield _sse("error", {"code": 403, "message": result["message"]})
        elif status_value == "not_found":
            yield _sse("error", {"code": 404, "message": "Document not found."})
        elif status_value == "multiple":
            yield _sse(
                "error",
                {
                    "code": 409,
                    "message": "Identifier matches multiple documents.",
                    "candidates": result.get("candidates", []),
                },
            )
        else:
            yield _sse(
                "plan",
                {
                    "name": result.get("name"),
                    "doc_name": result.get("doc_name"),
                    "actions": result.get("actions", []),
                },
            )
            if status_value == "dry_run":
                yield _sse("final", {"status": "dry_run", **result})
            else:
                yield _sse("progress", {"stage": "wiki_cleanup"})
                yield _sse("final", {"status": status_value, **result})
    except Exception as exc:
        yield _sse("error", {"message": f"Remove failed: {exc}"})
    yield _sse("done", {})


async def _stream_recompile(
    request: RecompileRequest,
    kb_dir: Path,
    mutation_lock: asyncio.Lock,
    fastapi_request: Request,
    *,
    bundle=None,
    principal: Principal,
) -> AsyncIterator[str]:
    """SSE view of recompile: start, per-doc progress, final, done.

    Maps ``iter_recompile``'s events to SSE so a streaming client can react
    to ``doc`` (ok/skipped/error) and terminal ``error`` (404/409/etc.) as
    they happen, without waiting on an HTTP error.
    """
    yield _sse("start", {"endpoint": "recompile"})
    # Hold the per-KB asyncio.Lock for the entire stream so concurrent
    # same-KB recompiles are serialized before kb_ingest_lock (which uses
    # threading.local and miscounts reentrancy on the event-loop thread).
    async with mutation_lock:
        try:
            async for event in iter_recompile(
                kb_dir,
                request.doc_name,
                all_docs=request.all_docs,
                dry_run=request.dry_run,
                refresh_schema=request.refresh_schema,
                bundle=bundle,
                can_recompile=document_owner_check(principal),
            ):
                # Cooperative stop: an aborting client (Stop / navigate-away)
                # must let the generator exit so ``async with mutation_lock``
                # releases the per-KB lock instead of holding it for the whole
                # (unwatched) LLM recompile.
                if await fastapi_request.is_disconnected():
                    break
                name = event.get("event")
                if name == "error":
                    await audit_recompile(
                        request, fastapi_request, principal, event.get("code", 500)
                    )
                    yield _sse(
                        "error",
                        {
                            "code": event.get("code", 500),
                            "message": event.get("message", "Recompile failed."),
                            **(
                                {"candidates": event["candidates"]} if "candidates" in event else {}
                            ),
                        },
                    )
                elif name == "plan":
                    yield _sse("plan", {"targets": event.get("targets", [])})
                elif name == "doc":
                    yield _sse("doc", {k: v for k, v in event.items() if k != "event"})
                elif name == "final":
                    await audit_recompile(request, fastapi_request, principal, None)
                    yield _sse("final", {k: v for k, v in event.items() if k != "event"})
        except Exception as exc:
            yield _sse("error", {"message": f"Recompile failed: {exc}"})
    yield _sse("done", {})


async def _iter_deck(
    request: DeckRequest,
    kb_dir: Path,
    *,
    bundle=None,
) -> AsyncIterator[dict[str, Any]]:
    """Raw event generator for deck generation.

    Yields plain dicts (``start`` / ``error`` / ``final``); both
    ``_stream_deck`` (SSE) and ``deck_endpoint``'s non-stream branch consume
    this directly. Mirrors ``iter_recompile``'s split so the SSE formatting
    lives only in the thin ``_stream_deck`` wrapper, never here.
    """
    from openkb.cli import _preflight_skill_new
    from openkb.skill.generator import Generator

    yield {"event": "start", "endpoint": "deck"}
    err = _preflight_skill_new(kb_dir, request.name)
    if err:
        yield {"event": "error", "code": 400, "message": err}
        return
    config = resolve_effective_config(kb_dir)[0]
    model = config.get("model", DEFAULT_CONFIG["model"])
    gen = Generator(
        target_type="deck",
        name=request.name,
        intent=request.intent,
        kb_dir=kb_dir,
        model=model,
        bundle=bundle,
    )
    try:
        await gen.run()
    except Exception as exc:
        yield {"event": "error", "code": 500, "message": f"Deck generation failed: {exc}"}
        return
    yield {
        "event": "final",
        "name": request.name,
        "status": "done",
        "path": str(gen.output_dir),
    }


async def _stream_deck(
    request: DeckRequest,
    kb_dir: Path,
    mutation_lock: asyncio.Lock,
    fastapi_request: Request,
    *,
    bundle=None,
) -> AsyncIterator[str]:
    """SSE-formatted view of ``_iter_deck``, for the ``stream=true`` branch."""
    # Hold the per-KB asyncio.Lock for the entire stream so concurrent
    # same-KB deck generations are serialized (mirrors ``_stream_recompile``);
    # ``_preflight_skill_new`` does not gate overwrite, so unlocked concurrent
    # streams would race on the same ``output_dir`` bytes.
    async with mutation_lock:
        async for event in _iter_deck(request, kb_dir, bundle=bundle):
            # Cooperative stop on client abort so the lock is released rather
            # than held for the whole unwatched generation (see recompile).
            if await fastapi_request.is_disconnected():
                break
            name = event.pop("event")
            yield _sse(name, event)
    yield _sse("done", {})


async def _iter_skill(
    request: SkillRequest,
    kb_dir: Path,
    *,
    bundle=None,
) -> AsyncIterator[dict[str, Any]]:
    """Raw event generator for skill generation — same shape as ``_iter_deck``."""
    from openkb.cli import _preflight_skill_new
    from openkb.skill.generator import Generator

    yield {"event": "start", "endpoint": "skill"}
    err = _preflight_skill_new(kb_dir, request.name)
    if err:
        yield {"event": "error", "code": 400, "message": err}
        return
    config = resolve_effective_config(kb_dir)[0]
    model = config.get("model", DEFAULT_CONFIG["model"])
    gen = Generator(
        target_type="skill",
        name=request.name,
        intent=request.intent,
        kb_dir=kb_dir,
        model=model,
        bundle=bundle,
    )
    try:
        await gen.run()
    except Exception as exc:
        yield {"event": "error", "code": 500, "message": f"Skill generation failed: {exc}"}
        return
    yield {
        "event": "final",
        "name": request.name,
        "status": "done",
        "path": str(gen.output_dir),
    }


async def _stream_skill(
    request: SkillRequest,
    kb_dir: Path,
    mutation_lock: asyncio.Lock,
    fastapi_request: Request,
    *,
    bundle=None,
) -> AsyncIterator[str]:
    """SSE-formatted view of ``_iter_skill``, for the ``stream=true`` branch."""
    # Hold the per-KB asyncio.Lock for the entire stream so concurrent
    # same-KB skill generations are serialized (mirrors ``_stream_recompile``);
    # ``_preflight_skill_new`` does not gate overwrite, so unlocked concurrent
    # streams would race on the same ``output_dir`` bytes.
    async with mutation_lock:
        async for event in _iter_skill(request, kb_dir, bundle=bundle):
            # Cooperative stop on client abort so the lock is released rather
            # than held for the whole unwatched generation (see recompile).
            if await fastapi_request.is_disconnected():
                break
            name = event.pop("event")
            yield _sse(name, event)
    yield _sse("done", {})


# Default cap for /watch/events SSE so abandoned clients do not poll forever.
_WATCH_SSE_TIMEOUT = float(os.environ.get("OPENKB_WATCH_SSE_TIMEOUT", "300"))


async def _stream_watch_events(
    registry: WatchRegistry,
    kb: str,
    max_events: int | None,
    timeout_seconds: float | None,
    request: Request,
) -> AsyncIterator[str]:
    """Tail a KB's watch event ring buffer as an SSE stream.

    Replays existing events then polls for new ones. Terminates when the
    watcher stops, or when ``max_events``/``timeout_seconds`` is reached (so
    bounded clients and tests can drain without hanging). With both unset the
    stream is capped by a default timeout when none is given.
    """
    state = registry.get(kb)
    yield _sse("start", {"endpoint": "watch", "kb": kb, "active": state is not None})
    if state is None:
        yield _sse("error", {"message": f"No active watcher for KB: {kb}"})
        yield _sse("done", {})
        return
    if timeout_seconds is None:
        timeout_seconds = _WATCH_SSE_TIMEOUT
    next_seq = 0
    emitted = 0
    started = time.monotonic()
    try:
        while True:
            if await request.is_disconnected():
                return
            for ev in list(state.events):
                if ev["seq"] < next_seq:
                    continue
                next_seq = ev["seq"] + 1
                yield _sse(ev["event"], ev["data"])
                emitted += 1
                if ev["event"] == "watcher_stopped":
                    yield _sse("done", {})
                    return
                if max_events is not None and emitted >= max_events:
                    yield _sse("done", {})
                    return
            if timeout_seconds is not None and (time.monotonic() - started) >= timeout_seconds:
                yield _sse("done", {})
                return
            await asyncio.sleep(0.5)
    except Exception as exc:
        yield _sse("error", {"message": f"Watch events stream failed: {exc}"})
    yield _sse("done", {})
