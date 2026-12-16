"""Rebase absolute paths recorded by the pinned PageIndex SDK and by OpenKB's
own registry, so a backup restored onto a different machine/user/OS still
resolves.

The pinned ``pageindex==0.3.0.dev3`` SDK (``.venv/Lib/site-packages/pageindex/
backend/local.py``'s ``add_document``) writes ABSOLUTE paths of the indexing
machine into ``.openkb/pageindex.db``'s ``documents`` table: the plain
``file_path`` column, and — inside the ``structure``/``pages`` JSON-text
columns — any per-image path the installed parser embeds under that same
managed-files tree. :func:`rebase_pageindex_db` rewrites every one of those.

``openkb/converter.py``'s ``_registry_path`` can likewise persist an absolute
path into ``.openkb/hashes.json`` when a source file was added from outside
the KB tree (see ``tests/test_converter.py::TestRegistryPath::
test_outside_kb_is_absolute_posix``); :func:`normalize_registry_paths`
degrades those entries to the current relative form when they happen to lie
under the backed-up KB (the common case — an add from, say,
``~/Downloads/<file>`` inside the user's home, with the KB itself elsewhere,
stays absolute both before and after this call: it never pointed inside the
KB and the file is never archived anyway).

This is DELIBERATELY independent of ``indexer.publish_staged_index``'s own
``rebase()`` closure, which does a narrower same-machine, same-OS
staging-to-live JSON-escaped substring replace — reusing one helper for both
risked changing that in-process behavior, so it is left untouched (see the
Phase 1 report).
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any

from openkb._backup_archive import path_parts
from openkb.locks import atomic_write_json

PLATFORM_FLAVORS: dict[str, type[PurePath]] = {"nt": PureWindowsPath, "posix": PurePosixPath}


def source_is_absolute(value: str, platform: str) -> bool:
    """Whether ``value`` is a plausible absolute KB directory for ``platform``."""
    if platform not in PLATFORM_FLAVORS or "\x00" in value:
        return False
    source = PLATFORM_FLAVORS[platform](value)
    return source.is_absolute() and ".." not in source.parts


def _relative_parts(value: str, old_root: PurePath) -> tuple[str, ...] | None:
    """``value``'s path parts under ``old_root``, or ``None`` if not a descendant."""
    if "\x00" in value:
        return None
    candidate = type(old_root)(value)
    if not candidate.is_absolute() or ".." in candidate.parts:
        return None
    try:
        return candidate.relative_to(old_root).parts
    except ValueError:
        return None


def convert_path_string(value: str, old_root: PurePath, new_root: PurePath) -> str:
    """Rebase ``value`` under ``new_root`` if it is a descendant of ``old_root``.

    ``old_root``/``new_root`` are already instances of the source/target path
    flavor (e.g. ``PureWindowsPath(source_kb_dir)`` vs. a real ``Path`` on the
    restoring OS), so the backslash/forward-slash and drive-letter conversion
    falls out of parsing with ``type(old_root)`` and rendering with
    ``type(new_root)``. Any other string (ordinary text, a path outside
    ``old_root``) is returned unchanged.
    """
    parts = _relative_parts(value, old_root)
    if parts is None:
        return value
    if parts and isinstance(new_root, PureWindowsPath):
        try:
            path_parts("/".join(parts), windows=True)
        except ValueError:
            return value  # This is not a representable path on the target OS.
    return str(new_root.joinpath(*parts))


def rebase_json_value(data: Any, old_root: PurePath, new_root: PurePath) -> Any:
    """Recursively rebase path-like JSON string VALUES (never dict keys)."""
    if isinstance(data, str):
        return convert_path_string(data, old_root, new_root)
    if isinstance(data, list):
        return [rebase_json_value(item, old_root, new_root) for item in data]
    if isinstance(data, dict):
        return {key: rebase_json_value(value, old_root, new_root) for key, value in data.items()}
    return data


def rebase_json_text(text: str | None, old_root: PurePath, new_root: PurePath) -> str | None:
    """Rebase every path-like string inside a JSON-encoded text column."""
    if text is None:
        return None
    data = json.loads(text)
    updated = rebase_json_value(data, old_root, new_root)
    return text if updated == data else json.dumps(updated, ensure_ascii=False)


def rebase_pageindex_db(db_path: Path, old_root: PurePath, new_root: PurePath) -> None:
    """Rewrite every row's ``file_path``/``structure``/``pages`` in-place.

    A no-op when ``db_path`` does not exist (a short-doc-only KB never
    creates one). Opens and closes its own connection so no handle is left
    open on the file — required on Windows before the restore's final
    ``os.replace``.
    """
    if not db_path.is_file():
        return
    with closing(sqlite3.connect(db_path)) as conn, conn:
        rows = conn.execute("SELECT doc_id, file_path, structure, pages FROM documents").fetchall()
        for doc_id, path, structure, pages in rows:
            updated = (
                convert_path_string(path, old_root, new_root) if path is not None else None,
                rebase_json_text(structure, old_root, new_root),
                rebase_json_text(pages, old_root, new_root),
            )
            if updated != (path, structure, pages):
                conn.execute(
                    "UPDATE documents SET file_path = ?, structure = ?, pages = ? WHERE doc_id = ?",
                    (*updated, doc_id),
                )


_REGISTRY_PATH_KEYS = ("path", "raw_path", "source_path")


def normalize_registry_paths(path: Path, old_root: PurePath) -> None:
    """Degrade stale absolute ``hashes.json`` path fields to the relative form.

    Only entries whose recorded path is an actual descendant of the backed-up
    KB are touched (see module docstring); everything else is round-tripped
    byte-for-byte when unchanged, so an unrecognized/future registry shape is
    preserved rather than reformatted.
    """
    if not path.is_file():
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return
    changed = False
    for record in data.values():
        if not isinstance(record, dict):
            continue
        for key in _REGISTRY_PATH_KEYS:
            value = record.get(key)
            if isinstance(value, str):
                parts = _relative_parts(value, old_root)
                if parts is not None:
                    record[key] = PurePosixPath(*parts).as_posix()
                    changed = True
    if changed:
        atomic_write_json(path, data)
