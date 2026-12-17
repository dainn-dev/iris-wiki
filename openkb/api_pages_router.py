"""Wiki-page REST endpoints: read / delete a page.

An APIRouter (sibling of api_graph.py / api_config_router.py / api_kbs_router.py)
so api.py stays under the per-file line gate (tests/test_file_size.py). All
endpoints depend only on module-level helpers (_resolve_kb, require_bearer_token)
and page_ops — no create_app closure — so they extract cleanly. Page mutations
serialize via page_ops' own KB ingest lock, not the app's per-KB asyncio lock.
"""

from __future__ import annotations

import mimetypes

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from openkb.api_helpers import _resolve_kb
from openkb.api_models import (
    PageDeleteRequest,
    PageDeleteResponse,
    PageEditRequest,
    PageEditResponse,
    PageLinksRequest,
    PageLinksResponse,
    PageRequest,
    PageResponse,
)
from openkb.auth import Principal
from openkb.page_ops import delete_wiki_page, edit_wiki_page, page_link_context
from openkb.permissions import require_permission

pages_router = APIRouter()


@pages_router.post("/api/v1/page", response_model=PageResponse)
async def page_endpoint(
    request: PageRequest,
    _: Principal = Depends(require_permission("kb.read")),
) -> PageResponse:
    kb_dir = _resolve_kb(request.kb)
    wiki_dir = (kb_dir / "wiki").resolve()
    rel = request.path if request.path.endswith(".md") else f"{request.path}.md"
    target = (wiki_dir / rel).resolve()
    if not target.is_relative_to(wiki_dir):
        raise HTTPException(status_code=400, detail="Invalid page path.")
    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"Page not found: {request.path}")
    content = await run_in_threadpool(target.read_text, encoding="utf-8")
    return PageResponse(path=request.path, content=content)


@pages_router.get("/api/v1/wiki/image")
async def wiki_image_endpoint(
    kb: str = Query(...),
    path: str = Query(...),
    _: Principal = Depends(require_permission("kb.read")),
) -> FileResponse:
    """Serve one extracted wiki image (`wiki/sources/images/...`).

    ``path`` accepts BOTH forms wiki markdown uses:
      * note-relative, as short-doc source pages embed it:
        ``images/<doc>/<file>`` → resolved under ``wiki/sources/``.
      * wiki-root-relative, as long-doc JSON metadata lists it:
        ``sources/images/<doc>/<file>`` → resolved under ``wiki/``.

    Both resolve to the same files under ``wiki/sources/images/``. The path is
    containment-checked against the wiki root so traversal can't escape it.
    """
    kb_dir = _resolve_kb(kb)
    wiki_dir = (kb_dir / "wiki").resolve()

    stripped = path.lstrip("/")
    # Normalize the two accepted prefixes to the on-disk location.
    if stripped.startswith("sources/"):
        rel = stripped
        base = wiki_dir
    elif stripped.startswith("images/"):
        rel = f"sources/{stripped}"
        base = wiki_dir
    else:
        raise HTTPException(
            status_code=400, detail="Image path must start with 'sources/' or 'images/'."
        )

    target = (base / rel).resolve()
    if not target.is_relative_to(wiki_dir):
        raise HTTPException(status_code=400, detail="Invalid image path.")
    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"Image not found: {path}")

    media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return FileResponse(target, media_type=media_type)


@pages_router.post("/api/v1/page/delete", response_model=PageDeleteResponse)
async def delete_page_endpoint(
    request: PageDeleteRequest,
    _: Principal = Depends(require_permission("page.delete")),
) -> PageDeleteResponse:
    kb_dir = _resolve_kb(request.kb)
    try:
        result = await run_in_threadpool(
            delete_wiki_page, kb_dir, request.path, dry_run=request.dry_run
        )
    except ValueError as exc:  # invalid/traversal-unsafe page ref
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if result["status"] == "not_found":
        raise HTTPException(status_code=404, detail=f"Page not found: {request.path}")
    return PageDeleteResponse(**result)


@pages_router.post("/api/v1/page/links", response_model=PageLinksResponse)
async def page_links_endpoint(
    request: PageLinksRequest,
    _: Principal = Depends(require_permission("kb.read")),
) -> PageLinksResponse:
    kb_dir = _resolve_kb(request.kb)
    try:
        result = await run_in_threadpool(page_link_context, kb_dir, request.path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if result["status"] == "not_found":
        raise HTTPException(status_code=404, detail=f"Page not found: {request.path}")
    return PageLinksResponse(**result)


@pages_router.put("/api/v1/page", response_model=PageEditResponse)
async def edit_page_endpoint(
    request: PageEditRequest,
    _: Principal = Depends(require_permission("page.edit")),
) -> PageEditResponse:
    kb_dir = _resolve_kb(request.kb)
    try:
        result = await run_in_threadpool(edit_wiki_page, kb_dir, request.path, request.content)
    except ValueError as exc:  # invalid/traversal-unsafe page ref
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if result["status"] == "not_found":
        raise HTTPException(status_code=404, detail=f"Page not found: {request.path}")
    return PageEditResponse(**result)
