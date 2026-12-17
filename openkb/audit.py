"""Bounded JSON-lines audit trail for administrator review."""

from __future__ import annotations

import json
import logging
import os
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from portalocker import LockException

from openkb import config
from openkb.auth_store import now_utc
from openkb.locks import flock, funlock

logger = logging.getLogger(__name__)
_MAX_BYTES = 2 * 1024 * 1024


@contextmanager
def _locked() -> Iterator[Path]:
    directory = config.GLOBAL_CONFIG_DIR
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / "audit.lock", os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+b") as handle:
        flock(handle, exclusive=True)
        try:
            yield directory / "audit.log"
        finally:
            funlock(handle)


def record(
    action: str,
    *,
    actor: str | None = None,
    target: str | None = None,
    kb: str | None = None,
    ip: str | None = None,
    outcome: str = "ok",
) -> None:
    """Record an explicit action and metadata only, never bodies or credentials."""
    fields = {
        "action": action,
        "actor": actor,
        "target": target,
        "kb": kb,
        "ip": ip,
        "outcome": outcome,
    }
    entry = {key: value[:512] for key, value in fields.items() if value is not None}
    entry["timestamp"] = now_utc().isoformat()
    line = (json.dumps(entry, ensure_ascii=True) + "\n").encode("ascii")
    try:
        with _locked() as path:
            if path.exists() and path.stat().st_size + len(line) > _MAX_BYTES:
                path.replace(path.with_suffix(".log.1"))
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "ab") as handle:
                handle.write(line)
    except (OSError, LockException) as exc:
        # Reporting a mutation as failed after it committed would invite retries.
        logger.warning("Could not append to the audit trail: %s", type(exc).__name__)


def recent(limit: int) -> list[dict[str, str]]:
    """Return newest entries first, including the previous segment if needed."""
    entries: deque[dict[str, str]] = deque(maxlen=limit)
    with _locked() as path:
        for segment in (path.with_suffix(".log.1"), path):
            if not segment.exists():
                continue
            with segment.open("rb") as handle:
                for line in handle:
                    try:
                        entry = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if isinstance(entry, dict) and all(isinstance(v, str) for v in entry.values()):
                        entries.append(entry)
    return list(reversed(entries))
