"""Document conversion pipeline for OpenKB."""

from __future__ import annotations

import hashlib
import logging
import re
import shutil
import unicodedata
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pymupdf

from openkb.config import resolve_effective_config
from openkb.images import (
    PDF_LOCK,
    convert_pdf_with_images,
    copy_relative_images,
    extract_base64_images,
)
from openkb.locks import atomic_write_text, kb_ingest_lock
from openkb.state import HashRegistry

logger = logging.getLogger(__name__)


@dataclass
class ConvertResult:
    """Result returned by :func:`convert_document`."""

    raw_path: Path | None = None
    source_path: Path | None = None
    is_long_doc: bool = False
    skipped: bool = False
    file_hash: str | None = None  # For deferred hash registration
    doc_name: str | None = None  # Stable wiki name (collision-resistant)


def _registry_path(path: Path, kb_dir: Path) -> str:
    """Portable path string used as the registry's identity key.

    Relative-to-KB posix when the file lives inside the KB (stable across
    machines/checkouts), absolute posix otherwise. Both paths are fully
    resolved (symlinks followed) before comparison.
    """
    resolved_path = path.resolve()
    resolved_kb = kb_dir.resolve()
    if resolved_path.is_relative_to(resolved_kb):
        return resolved_path.relative_to(resolved_kb).as_posix()
    return resolved_path.as_posix()


_SAFE_STEM_RE = re.compile(r"[^\w\-]+")
_SUFFIX_LEN = 8


def _sanitize_stem(stem: str) -> str:
    normalized = unicodedata.normalize("NFKC", stem)
    return _SAFE_STEM_RE.sub("-", normalized).strip("-") or "document"


def artifact_name_key(name: str) -> str:
    """Compare artifacts portably across case- and normalization-insensitive filesystems."""
    return unicodedata.normalize("NFKC", name).casefold()


def raw_name_taken(path: Path) -> bool:
    # Check the filesystem itself as well (e.g. a Windows short-name alias).
    if path.exists() or path.is_symlink():
        return True
    try:
        key = artifact_name_key(path.name)
        return any(artifact_name_key(entry.name) == key for entry in path.parent.iterdir())
    except FileNotFoundError:
        return False


def _name_taken(candidate: str, registry: HashRegistry) -> bool:
    """True when ``candidate`` is claimed by another registered document.

    The registry is the single authority on ownership: artifacts on disk
    without a registry entry are either leftovers of a failed ingest of
    this same source (must be adoptable so a retry keeps its clean name)
    or out-of-contract manual drops — both are overwritten, matching
    pre-collision-fix behaviour for unclaimed files.
    """
    key = artifact_name_key(candidate)
    return any(
        artifact_name_key(meta.get("doc_name") or Path(meta.get("name", "")).stem) == key
        for meta in registry.all_entries().values()
    )


class AddOwnershipConflict(Exception):
    """The ingest would replace or adopt an existing foreign document."""


def check_add_ownership(
    registry: HashRegistry, kb_dir: Path, upload_path: Path, doc_name: str, owner: str
) -> None:
    """Guard the union of path adoption, artifact writes and registry removal.

    Check all entries, not just the first match returned by path/stem lookup:
    older registries may reference shared paths or have duplicate names.
    """
    path_keys = {
        artifact_name_key(_registry_path(path, kb_dir))
        for path in (
            upload_path,
            kb_dir / "wiki" / "summaries" / f"{doc_name}.md",
            kb_dir / "wiki" / "sources" / f"{doc_name}.md",
            kb_dir / "wiki" / "sources" / f"{doc_name}.json",
            kb_dir / "wiki" / "sources" / "images" / doc_name,
        )
    }
    doc_key = artifact_name_key(doc_name)
    filename_key = artifact_name_key(upload_path.name)
    for meta in registry.all_entries().values():
        if meta.get("uploaded_by") == owner:
            continue
        name = meta.get("name", "")
        stored_doc = meta.get("doc_name")
        entry_doc = stored_doc or Path(name).stem
        paths = [meta.get(field) for field in ("path", "raw_path", "source_path")]
        if not meta.get("raw_path") and name and meta.get("origin") != "cloud":
            paths.append(f"raw/{name}")
        if (
            artifact_name_key(entry_doc) == doc_key
            # _publish_add also deletes old entries by filename when doc_name is missing.
            or (not stored_doc and artifact_name_key(name) == filename_key)
            or any(artifact_name_key(path) in path_keys for path in paths if path)
        ):
            raise AddOwnershipConflict(
                "This upload would replace a document you do not own. "
                "Rename the file or ask an admin."
            )


def upload_metadata(uploaded_by: str) -> dict[str, str]:
    return {"uploaded_by": uploaded_by, "uploaded_at": datetime.now(timezone.utc).isoformat()}


def resolve_doc_name(
    src: Path,
    kb_dir: Path,
    registry: HashRegistry,
    *,
    persist_legacy: bool = True,
) -> str:
    """Resolve the stable wiki name for ``src`` (Scheme A).

    Identity is keyed by path: a source we've seen before (same path, even
    with new content) keeps its name so re-ingest overwrites in place.
    Legacy registry entries (written before the path index) are matched by
    stem and backfilled with the path. A brand-new source keeps the clean
    sanitized stem unless another document already owns that name, in which
    case it gets a deterministic ``-{sha256(path)[:8]}`` suffix.
    """
    path_key = _registry_path(src, kb_dir)

    known = registry.get_by_path(path_key)
    if known is not None:
        stored = known.get("doc_name") or Path(known.get("name", "")).stem
        if stored:
            return stored

    legacy = registry.find_legacy_by_stem(src.stem)
    if legacy is not None:
        file_hash, meta = legacy
        meta = dict(meta)
        name = meta.get("doc_name") or Path(meta.get("name", "")).stem
        if persist_legacy:
            meta["doc_name"] = name
            meta["path"] = path_key
            registry.add(file_hash, meta)  # backfill + persist
        return name

    return resolve_doc_name_from_key(src.stem, path_key, registry)


def resolve_doc_name_from_key(stem: str, path_key: str, registry: HashRegistry) -> str:
    """Collision-resistant wiki name for a synthetic identity ``path_key``.

    Same rules as :func:`resolve_doc_name` minus the legacy-by-stem
    backfill (a filesystem-migration concern that must not fire for sources
    with no real path, e.g. cloud imports). A source already registered
    under ``path_key`` keeps its stored ``doc_name``; otherwise the
    sanitized ``stem`` is used, with a deterministic
    ``-{sha256(path_key)[:8]}`` suffix when another document owns it.
    """
    known = registry.get_by_path(path_key)
    if known is not None:
        stored = known.get("doc_name") or Path(known.get("name", "")).stem
        if stored:
            return stored

    base = _sanitize_stem(stem)
    if not _name_taken(base, registry):
        return base
    digest = hashlib.sha256(path_key.encode("utf-8")).hexdigest()[:_SUFFIX_LEN]
    candidate = f"{base}-{digest}"
    counter = 1
    while _name_taken(candidate, registry):
        candidate = f"{base}-{digest}-{counter}"
        counter += 1
    return candidate


def get_pdf_page_count(path: Path) -> int:
    """Return the number of pages in the PDF at *path* using pymupdf."""
    with PDF_LOCK, pymupdf.open(str(path)) as doc:
        return doc.page_count


def convert_document(
    src: Path,
    kb_dir: Path,
    *,
    staging_dir: Path | None = None,
    upload_path: Path | None = None,
) -> ConvertResult:
    """Convert a document and integrate it into the knowledge base.

    Steps:
    1. Hash-check — skip if already known.
    2. Copy source to ``raw/``.
    3. If PDF and page count >= threshold → return :attr:`ConvertResult.is_long_doc`.
    4. If ``.md`` — read, process relative images, save to ``wiki/sources/``.
    5. Otherwise — run MarkItDown, extract base64 images, save to ``wiki/sources/``.
    The caller registers the hash after successfully compiling and publishing.
    REST uploads read bytes from private staging; ``upload_path`` is their
    reserved live raw path and provides the stable document identity.
    """
    # Staged conversion never mutates live files or backfills registry entries.
    with kb_ingest_lock(kb_dir / ".openkb") if staging_dir is None else nullcontext():
        # ------------------------------------------------------------------
        # Load config & state
        # ------------------------------------------------------------------
        openkb_dir = kb_dir / ".openkb"
        config = resolve_effective_config(kb_dir)[0]
        threshold: int = config.get("pageindex_threshold", 20)
        artifact_root = staging_dir if staging_dir is not None else kb_dir
        registry = HashRegistry(openkb_dir / "hashes.json")

        # ------------------------------------------------------------------
        # 1. Hash check + identity resolution
        # ------------------------------------------------------------------
        file_hash = HashRegistry.hash_file(src)
        if registry.is_known(file_hash):
            logger.info("Skipping already-known file: %s", src.name)
            stored = registry.get(file_hash) or {}
            return ConvertResult(
                skipped=True,
                file_hash=file_hash,
                doc_name=stored.get("doc_name") or Path(stored.get("name", src.name)).stem,
            )
        identity_path = upload_path if upload_path is not None else src
        doc_name = resolve_doc_name(
            identity_path,
            kb_dir,
            registry,
            persist_legacy=staging_dir is None,
        )

        # ------------------------------------------------------------------
        # 2. Copy to raw/
        # ------------------------------------------------------------------
        raw_dir = artifact_root / "raw"
        raw_dir.mkdir(parents=True, exist_ok=True)
        if staging_dir is None and src.resolve().is_relative_to(raw_dir.resolve()):
            # Watch mode: the file already lives in raw/ — don't copy/rename.
            raw_dest = src
        else:
            raw_name = (
                upload_path.name if upload_path is not None else f"{doc_name}{src.suffix.lower()}"
            )
            raw_dest = raw_dir / raw_name
            shutil.copy2(src, raw_dest)

        # ------------------------------------------------------------------
        # 3. PDF long-doc detection
        # ------------------------------------------------------------------
        if src.suffix.lower() == ".pdf":
            page_count = get_pdf_page_count(src)
            if page_count >= threshold:
                logger.info(
                    "Long PDF detected (%d pages >= %d threshold): %s",
                    page_count,
                    threshold,
                    src.name,
                )
                return ConvertResult(
                    raw_path=raw_dest,
                    is_long_doc=True,
                    file_hash=file_hash,
                    doc_name=doc_name,
                )

        # ------------------------------------------------------------------
        # 4/5. Convert to Markdown
        # ------------------------------------------------------------------
        sources_dir = artifact_root / "wiki" / "sources"
        sources_dir.mkdir(parents=True, exist_ok=True)
        images_dir = artifact_root / "wiki" / "sources" / "images" / doc_name
        images_dir.mkdir(parents=True, exist_ok=True)

        if src.suffix.lower() == ".md":
            markdown = src.read_text(encoding="utf-8")
            markdown = copy_relative_images(markdown, src.parent, doc_name, images_dir)
        elif src.suffix.lower() == ".pdf":
            # Use pymupdf dict-mode for PDFs: text + images inline at correct positions
            markdown = convert_pdf_with_images(src, doc_name, images_dir)
        else:
            # Non-PDF, non-MD: use markitdown (docx, pptx, html, etc.).
            # Imported lazily: markitdown pulls in magika → onnxruntime (tens
            # of MB, slow to import) that only this branch needs. Keeping it
            # out of module import makes `import openkb` cheap and lets a
            # packaged build drop those deps when Office-format ingest isn't
            # required. markitdown appends warning filters on import but leaves
            # the CLI's front "ignore" filter in place, so no re-suppress here.
            from markitdown import MarkItDown

            mid = MarkItDown()
            result = mid.convert(str(src), keep_data_uris=True)
            markdown = result.text_content
            markdown = extract_base64_images(markdown, doc_name, images_dir)

        dest_md = sources_dir / f"{doc_name}.md"
        atomic_write_text(dest_md, markdown)

        return ConvertResult(
            raw_path=raw_dest,
            source_path=dest_md,
            file_hash=file_hash,
            doc_name=doc_name,
        )
