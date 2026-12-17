"""Deck and skill API endpoints sharing the app's KB mutation locks."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse

from openkb.api_helpers import _iter_deck, _iter_skill, _resolve_kb, _stream_deck, _stream_skill
from openkb.api_models import (
    DeckListResponse,
    DeckRequest,
    DeckResponse,
    SkillListResponse,
    SkillRequest,
    SkillResponse,
)
from openkb.auth import Principal
from openkb.config import resolve_credential_bundle
from openkb.permissions import require_permission


def generation_router(mutation_lock: Callable[[str], asyncio.Lock]) -> APIRouter:
    router = APIRouter()

    @router.post("/api/v1/deck", response_model=DeckResponse)
    async def deck_endpoint(
        request: DeckRequest,
        fastapi_request: Request,
        _: Principal = Depends(require_permission("generate")),
    ) -> Any:
        kb_dir = _resolve_kb(request.kb)
        bundle = resolve_credential_bundle(kb_dir)
        if request.stream:
            lock = mutation_lock(request.kb)
            return StreamingResponse(
                _stream_deck(request, kb_dir, lock, fastapi_request, bundle=bundle),
                media_type="text/event-stream",
            )
        error_code: int | None = None
        error_message: str | None = None
        result: dict = {}
        async with mutation_lock(request.kb):
            async for event in _iter_deck(request, kb_dir, bundle=bundle):
                name = event.get("event")
                if name == "error":
                    error_code = event.get("code", 500)
                    error_message = event.get("message", "Deck generation failed.")
                elif name == "final":
                    result = event
        if error_code is not None:
            raise HTTPException(status_code=error_code, detail=error_message)
        return DeckResponse(name=result["name"], status=result["status"], path=result["path"])

    @router.get("/api/v1/deck", response_model=DeckListResponse)
    async def deck_list_endpoint(
        kb: str = Query(...),
        _: Principal = Depends(require_permission("kb.read")),
    ) -> DeckListResponse:
        from openkb.deck import decks_root

        kb_dir = _resolve_kb(kb)
        root = decks_root(kb_dir)
        decks = (
            sorted(
                p.name for p in root.iterdir() if p.is_dir() and not p.name.endswith("-workspace")
            )
            if root.is_dir()
            else []
        )
        return DeckListResponse(decks=[{"name": n} for n in decks])

    @router.get("/api/v1/deck/{name}")
    async def deck_download_endpoint(
        name: str,
        kb: str = Query(...),
        _: Principal = Depends(require_permission("kb.read")),
    ) -> Any:
        from openkb.cli import _validate_skill_name
        from openkb.deck import deck_dir, decks_root

        if _validate_skill_name(name):
            raise HTTPException(status_code=400, detail="Invalid deck name.")
        kb_dir = _resolve_kb(kb)
        root = decks_root(kb_dir).resolve()
        target = deck_dir(kb_dir, name).resolve()
        if not target.is_relative_to(root):
            raise HTTPException(status_code=400, detail="Invalid deck name.")
        index = target / "index.html"
        if not index.is_file():
            raise HTTPException(status_code=404, detail=f"Deck not found: {name}")
        return FileResponse(index, media_type="text/html")

    @router.post("/api/v1/skill", response_model=SkillResponse)
    async def skill_endpoint(
        request: SkillRequest,
        fastapi_request: Request,
        _: Principal = Depends(require_permission("generate")),
    ) -> Any:
        kb_dir = _resolve_kb(request.kb)
        bundle = resolve_credential_bundle(kb_dir)
        if request.stream:
            lock = mutation_lock(request.kb)
            return StreamingResponse(
                _stream_skill(request, kb_dir, lock, fastapi_request, bundle=bundle),
                media_type="text/event-stream",
            )
        error_code: int | None = None
        error_message: str | None = None
        result: dict = {}
        async with mutation_lock(request.kb):
            async for event in _iter_skill(request, kb_dir, bundle=bundle):
                name = event.get("event")
                if name == "error":
                    error_code = event.get("code", 500)
                    error_message = event.get("message", "Skill generation failed.")
                elif name == "final":
                    result = event
        if error_code is not None:
            raise HTTPException(status_code=error_code, detail=error_message)
        return SkillResponse(name=result["name"], status=result["status"], path=result["path"])

    @router.get("/api/v1/skill", response_model=SkillListResponse)
    async def skill_list_endpoint(
        kb: str = Query(...),
        _: Principal = Depends(require_permission("kb.read")),
    ) -> SkillListResponse:
        from openkb.skill import skills_root

        kb_dir = _resolve_kb(kb)
        root = skills_root(kb_dir)
        skills = (
            sorted(
                p.name for p in root.iterdir() if p.is_dir() and not p.name.endswith("-workspace")
            )
            if root.is_dir()
            else []
        )
        return SkillListResponse(skills=[{"name": n} for n in skills])

    @router.get("/api/v1/skill/{name}/archive")
    async def skill_archive_endpoint(
        name: str,
        kb: str = Query(...),
        _: Principal = Depends(require_permission("kb.read")),
    ) -> Any:
        import io
        import zipfile

        from openkb.cli import _validate_skill_name
        from openkb.skill import skill_dir, skills_root

        if _validate_skill_name(name):
            raise HTTPException(status_code=400, detail="Invalid skill name.")
        kb_dir = _resolve_kb(kb)
        root = skills_root(kb_dir).resolve()
        target = skill_dir(kb_dir, name).resolve()
        if not target.is_relative_to(root):
            raise HTTPException(status_code=400, detail="Invalid skill name.")
        if not target.is_dir():
            raise HTTPException(status_code=404, detail=f"Skill not found: {name}")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in target.rglob("*"):
                if f.is_file():
                    zf.write(f, f.relative_to(target))
        buf.seek(0)
        return StreamingResponse(buf, media_type="application/zip")

    return router
