"""Read/patch helpers for the ``GET``/``PATCH /api/v1/kb/config`` endpoints.

Kept out of ``api.py`` so that module stays under the per-file line limit
(``tests/test_file_size.py``). ``apply_kb_config_patch`` performs a
read-modify-write over both ``config.yaml`` and ``.env``; its caller (the PATCH
endpoint) MUST hold the per-KB mutation lock.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from pathlib import Path

import yaml
from fastapi import HTTPException
from pydantic import ValidationError

from openkb import config as _config_module
from openkb.api_models import (
    _KB_CONFIG_WRITABLE_KEYS,
    CustomModel,
    GlobalConfigPatchRequest,
    GlobalConfigResponse,
    GlobalConfigValues,
    KbConfigPatchRequest,
    KbConfigResponse,
    ModelListResponse,
    _KbConfigWritable,
)
from openkb.config import (
    DEFAULT_CONFIG,
    _atomic_yaml_dump,
    _load_global_config_unlocked,
    _with_global_config_lock,
    load_global_config,
    resolve_credential_bundle,
    resolve_effective_config,
    resolve_entity_types,
    save_config,
)
from openkb.locks import atomic_write_text

logger = logging.getLogger(__name__)


def _has_line_separator(value: str) -> bool:
    """Whether ``value`` contains ANY character ``str.splitlines()`` treats as a
    line boundary — the exact splitter :func:`_merge_patch_env` uses to parse
    ``.env``.

    This is a strict superset of ``\\r``/``\\n``: ``str.splitlines()`` also
    breaks on ``\\v \\f \\x1c \\x1d \\x1e \\x85 \\u2028 \\u2029``. Guarding only
    CR/LF would let one of those smuggle a second ``KEY=VALUE`` line past the
    guard and into ``.env`` (the parser splits on it even though the naive guard
    doesn't see it). ``value != "".join(value.splitlines())`` is true iff at
    least one such separator is present.
    """
    return value != "".join(value.splitlines())


def _reject_credential_newlines(
    request: KbConfigPatchRequest | GlobalConfigPatchRequest,
) -> None:
    """Reject a line separator in a credential value BEFORE it reaches ``.env``.

    ``.env`` is line-oriented (``KEY=VALUE\\n``), so an ``api_key`` or
    ``openai_api_base`` containing any character the ``.env`` parser splits on
    (see :func:`_has_line_separator`) would inject extra KEY=VALUE lines. Raise a
    400 naming the offending field (the value is never logged). Merge-patch
    semantics: only fields the client actually sent are checked
    (``model_fields_set``); an explicit ``null`` (clear) carries no value.
    """
    fields_set = request.model_fields_set
    if (
        "api_key" in fields_set
        and request.api_key is not None
        and _has_line_separator(request.api_key.get_secret_value())
    ):
        raise HTTPException(
            status_code=400,
            detail="api_key must not contain newline characters",
        )
    if (
        "openai_api_base" in fields_set
        and request.openai_api_base is not None
        and _has_line_separator(request.openai_api_base)
    ):
        raise HTTPException(
            status_code=400,
            detail="openai_api_base must not contain newline characters",
        )


def _merge_patch_env(env_path: Path, updates: dict[str, str | None]) -> None:
    """Securely merge-patch a ``.env`` credential file (shared KB/global writer).

    Parses existing ``KEY=VALUE`` lines, tolerating a leading ``export `` so the
    key normalizes: ``export LLM_API_KEY=x`` is stored under ``LLM_API_KEY``,
    exactly what python-dotenv strips on read-back. Without this an ``export ``-
    prefixed line would be keyed ``"export LLM_API_KEY"``, so a later
    ``pop("LLM_API_KEY")`` (RFC 7386 clear) would MISS it and leave a live
    credential on disk. Applies ``updates`` (a ``None`` value REMOVES the key,
    else sets it), then writes atomically.

    The file is tightened to 0o600 BEFORE the atomic write so the LLM key is
    never world-readable — not even briefly: atomic_write_text copies the
    target's *current* mode onto its private temp file before the rename (see
    locks._target_mode), so touch(0o600)+chmod(0o600) makes os.replace land a
    0o600 ``.env`` with no widen-then-chmod gap. Callers MUST hold the relevant
    write lock (the per-KB mutation lock or the global-config lock): this is a
    read-modify-write. Credential VALUES are never logged.
    """
    env_lines: dict[str, str] = {}
    if env_path.exists():
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            # Strip a leading ``export `` (shell-style .env) BEFORE partition so
            # the key normalizes and a later removal matches; python-dotenv
            # strips it too when it reads the file back.
            if line.startswith("export ") or line.startswith("export\t"):
                line = line[len("export") :].lstrip()
            if "=" not in line:
                continue
            k, _eq, v = line.partition("=")
            env_lines[k.strip()] = v
    for key, value in updates.items():
        if value is None:
            env_lines.pop(key, None)
        else:
            env_lines[key] = value
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.touch(mode=0o600, exist_ok=True)
    env_path.chmod(0o600)
    atomic_write_text(env_path, "".join(f"{k}={v}\n" for k, v in env_lines.items()))


def read_kb_config(kb_dir: Path) -> KbConfigResponse:
    """Build the config response for a KB.

    Reports the EFFECTIVE scalar values (DEFAULT -> global.yaml -> KB config.yaml
    via resolve_effective_config), plus per-field ``sources`` and the raw
    ``global_values`` so the UI can render 继承(全局/默认) vs 本库覆盖. Credentials
    (openai_api_base plaintext + has_api_key presence flag) are bundle-resolved
    and unchanged; the API key value is NEVER exposed.
    """
    effective, sources = resolve_effective_config(kb_dir)
    bundle = resolve_credential_bundle(kb_dir)
    global_config = load_global_config()
    return KbConfigResponse(
        model=effective["model"],
        language=effective["language"],
        pageindex_threshold=effective["pageindex_threshold"],
        # Cleaned effective list (what the compiler will use), not the raw stored
        # value — resolve_entity_types defaults + dedupes + ensures "other".
        entity_types=resolve_entity_types(effective, warn=False),
        images_enabled=bool(effective["images_enabled"]),
        openai_api_base=bundle.base_url,
        has_api_key=bundle.api_key is not None,
        sources=sources,
        global_values=GlobalConfigValues(
            model=global_config.get("model"),
            language=global_config.get("language"),
            pageindex_threshold=global_config.get("pageindex_threshold"),
            entity_types=global_config.get("entity_types"),
            images_enabled=global_config.get("images_enabled"),
        ),
    )


def apply_kb_config_patch(kb_dir: Path, request: KbConfigPatchRequest) -> None:
    """Apply a JSON Merge Patch (RFC 7386) to a KB's ``config.yaml`` and ``.env``.

    The caller MUST hold the per-KB mutation lock: this is a read-modify-write
    over both files, so two concurrent patches without the lock would silently
    drop one's fields. Merge-patch semantics rely on ``model_fields_set`` so an
    ABSENT field is left unchanged while an explicit ``null`` CLEARS it — a plain
    ``is None`` check cannot tell the two apart. An unknown ``config`` key is a
    400 (not a silent no-op). Credential values are never logged.
    """
    fields_set = request.model_fields_set

    if request.config is not None:
        unknown = set(request.config) - _KB_CONFIG_WRITABLE_KEYS
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown config field(s): {', '.join(sorted(unknown))}",
            )
        # Validate VALUE types before touching disk: a wrong-typed value is a
        # client error (400), and persisting it would 500 every future GET.
        try:
            validated = _KbConfigWritable.model_validate(request.config)
        except ValidationError as exc:
            first = exc.errors()[0]
            field = ".".join(str(p) for p in first.get("loc", ())) or "config"
            raise HTTPException(
                status_code=400,
                detail=f"Invalid type for config field '{field}': {first['msg']}",
            ) from exc
        config_path = kb_dir / ".openkb" / "config.yaml"
        # RAW read of the KB's own config.yaml — NOT load_config(), which
        # merges in DEFAULT_CONFIG. Merging defaults here would materialize
        # every default key (model/language/pageindex_threshold/...) into
        # config.yaml on the very next save_config() below, permanently
        # KB-pinning them to their default values and breaking
        # resolve_effective_config's global/default inheritance for every
        # scalar the client didn't ask to change (see resolve_effective_config
        # in config.py, which does the same raw read for its null-inherit gate).
        if config_path.exists():
            with config_path.open("r", encoding="utf-8") as fh:
                config = yaml.safe_load(fh) or {}
        else:
            config = {}
        # Persist the VALIDATED/coerced values (e.g. "20"→20), not the raw dict:
        # a coercible-but-wrong-typed value (numeric string, bool) would otherwise
        # land on disk verbatim and crash downstream int comparisons. exclude_unset
        # keeps merge-patch semantics — only the keys the client sent get touched.
        # RFC 7386: an explicit null REMOVES the key (revert to inherited),
        # while an absent field is left unchanged. model_fields_set (via
        # exclude_unset) distinguishes the two; a None value = explicit null.
        dumped = validated.model_dump(exclude_unset=True)
        for key, value in dumped.items():
            if value is None:
                config.pop(key, None)
            else:
                config[key] = value
        save_config(config_path, config)

    if "api_key" in fields_set or "openai_api_base" in fields_set:
        # Reject newline/CR injection in credential VALUES before touching disk:
        # a value with \n/\r would inject extra KEY=VALUE lines into .env (400,
        # never persisted). The shared writer does the secure atomic 0o600 write.
        _reject_credential_newlines(request)
        updates: dict[str, str | None] = {}
        if "api_key" in fields_set:
            updates["LLM_API_KEY"] = (
                None if request.api_key is None else request.api_key.get_secret_value()
            )
        if "openai_api_base" in fields_set:
            updates["OPENAI_API_BASE"] = request.openai_api_base
        _merge_patch_env(kb_dir / ".env", updates)
        logger.info(
            "kb/config credential rotation: kb=%s fields=%s",
            request.kb,
            sorted(f for f in ("api_key", "openai_api_base") if f in fields_set),
        )


def read_global_config() -> GlobalConfigResponse:
    """The global default scalars, DEFAULT_CONFIG-filled where global.yaml is
    silent, plus the global-default credentials read from the global ``.env``.

    Credentials come from ``GLOBAL_CONFIG_DIR / ".env"`` (the lowest-precedence
    source in ``resolve_credential_bundle``): ``openai_api_base`` is reported
    plaintext, ``has_api_key`` is a presence flag only — the key value is NEVER
    exposed. An empty string in the ``.env`` counts as unset.
    """
    from dotenv import dotenv_values

    gc = load_global_config()
    # GLOBAL_CONFIG_DIR is read through the module object (not imported by name)
    # because tests monkeypatch openkb.config.GLOBAL_CONFIG_DIR per test.
    env_path = _config_module.GLOBAL_CONFIG_DIR / ".env"
    env_values: dict[str, str | None] = {}
    if env_path.exists():
        env_values = dict(dotenv_values(str(env_path)))
    custom_models: dict[str, CustomModel] = {}
    raw_custom_models = gc.get("custom_models")
    if isinstance(raw_custom_models, list):
        for entry in raw_custom_models:
            try:
                item = CustomModel.model_validate(entry)
            except ValidationError:
                logger.warning("Ignoring invalid custom model in global config")
                continue
            custom_models[item.requested_model] = item
    return GlobalConfigResponse(
        model=gc.get("model", DEFAULT_CONFIG["model"]),
        custom_models=list(custom_models.values()),
        language=gc.get("language", DEFAULT_CONFIG["language"]),
        pageindex_threshold=gc.get("pageindex_threshold", DEFAULT_CONFIG["pageindex_threshold"]),
        # Effective global vocabulary (cleaned; defaults to DEFAULT_ENTITY_TYPES).
        entity_types=resolve_entity_types(gc, warn=False),
        # Effective global image capability (defaults to enabled).
        images_enabled=bool(gc.get("images_enabled", DEFAULT_CONFIG["images_enabled"])),
        # Report the EFFECTIVE root (env > global.yaml kb_root > default) via the
        # module object so a test-monkeypatched GLOBAL_CONFIG_DIR is honored.
        kb_root=str(_config_module.kb_root_dir()),
        kb_root_env_pinned=bool(os.environ.get("OPENKB_KB_ROOT")),
        openai_api_base=(env_values.get("OPENAI_API_BASE") or None),
        has_api_key=bool(env_values.get("LLM_API_KEY")),
    )


def apply_global_config_patch(request: GlobalConfigPatchRequest) -> None:
    """Apply an RFC 7386 merge-patch to the whitelisted scalar keys of
    global.yaml. Reuses _KbConfigWritable for VALUE-type validation (a wrong
    type is a 400, never persisted) and MUST preserve the non-scalar global keys
    (known_kbs / kb_aliases / default_kb) by merging into the loaded dict.

    The read-modify-write is done under config._with_global_config_lock() held
    across the ENTIRE section — not just the write — mirroring exactly how
    config.register_kb/register_kb_alias mutate global.yaml: load via the
    UNLOCKED _load_global_config_unlocked() and write DIRECTLY with
    _atomic_yaml_dump while still holding the lock. Without this, a concurrent
    registry mutation (e.g. ``openkb kb add`` -> register_kb, or another PATCH)
    landing between an unlocked read and a separately-locked save would be
    silently clobbered by this endpoint's stale in-memory dict, wiping the KB
    registry. This deliberately does NOT call load_global_config()/
    save_global_config() here: save_global_config() re-acquires the same
    (non-reentrant, flock-based) lock internally, which would deadlock if
    invoked from inside a lock we're already holding.

    The optional top-level ``kb_root`` field is merged into the SAME global.yaml
    write (it is a plain registry-style key, not a scalar in ``config`` and not a
    credential): a string sets it, an explicit null removes it (revert to the
    default root), an absent field leaves it unchanged.

    Credentials (``api_key`` / ``openai_api_base``) are written to the global
    ``.env`` (``GLOBAL_CONFIG_DIR / ".env"``) with the SAME secure, atomic,
    0o600 read-modify-write ``apply_kb_config_patch`` uses for a KB's ``.env``,
    also under the global lock so a concurrent registry mutation cannot race.
    The api_key value is never returned or logged.

    Validation happens BEFORE the lock is touched, so a bad request still
    returns 400 without acquiring the lock or reading/writing disk.
    """
    fields_set = request.model_fields_set
    write_env = "api_key" in fields_set or "openai_api_base" in fields_set
    write_kb_root = "kb_root" in fields_set

    # Reject newline/CR injection in credential VALUES before the lock is touched
    # (a bad value is a 400 that never acquires the lock or writes disk).
    if write_env:
        _reject_credential_newlines(request)

    # A non-empty kb_root MUST be absolute — mirrors resolve_init_kb_dir / the
    # /init `path` guard. A relative root would resolve against the server's cwd
    # (unstable), so reject it with a 400 before the lock. Empty/whitespace (and
    # explicit null) still clear it (handled in the write section below).
    if write_kb_root and request.kb_root is not None and request.kb_root.strip():
        if not Path(request.kb_root).expanduser().is_absolute():
            raise HTTPException(
                status_code=400,
                detail="kb_root must be an absolute directory",
            )

    # Validate scalar VALUE types before touching disk (a wrong type is a 400,
    # never persisted). Done outside the lock.
    dumped: dict[str, object] | None = None
    if request.config is not None:
        unknown = set(request.config) - _KB_CONFIG_WRITABLE_KEYS
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown config field(s): {', '.join(sorted(unknown))}",
            )
        try:
            validated = _KbConfigWritable.model_validate(request.config)
        except ValidationError as exc:
            first = exc.errors()[0]
            field = ".".join(str(p) for p in first.get("loc", ())) or "config"
            raise HTTPException(
                status_code=400,
                detail=f"Invalid type for config field '{field}': {first['msg']}",
            ) from exc
        dumped = validated.model_dump(exclude_unset=True)

    write_custom_models = "custom_models" in fields_set
    if dumped is None and not write_env and not write_kb_root and not write_custom_models:
        return

    with _with_global_config_lock():
        if dumped is not None or write_kb_root or write_custom_models:
            gc = _load_global_config_unlocked()
            if write_custom_models:
                if request.custom_models is None:
                    gc.pop("custom_models", None)
                else:
                    gc["custom_models"] = [m.model_dump() for m in request.custom_models]
            if dumped is not None:
                for key, value in dumped.items():
                    if value is None:
                        gc.pop(key, None)  # RFC 7386 removal -> back to DEFAULT_CONFIG
                    else:
                        gc[key] = value
            if write_kb_root:
                # kb_root is a plain global.yaml key (like known_kbs), NOT a
                # scalar in `config` and NOT a credential — it is merged directly
                # into the loaded dict, never routed to the .env. RFC 7386:
                # explicit null (or an empty/whitespace string) removes it
                # (revert to the default root), a non-empty absolute string sets
                # it. Env OPENKB_KB_ROOT still overrides it at runtime.
                if request.kb_root is None or not request.kb_root.strip():
                    gc.pop("kb_root", None)
                else:
                    gc["kb_root"] = request.kb_root
            # GLOBAL_CONFIG_PATH is read through the module object (not imported
            # by name) because tests monkeypatch openkb.config.GLOBAL_CONFIG_PATH
            # per test; a `from openkb.config import GLOBAL_CONFIG_PATH` would
            # freeze a stale Path captured at first import.
            _atomic_yaml_dump(_config_module.GLOBAL_CONFIG_PATH, gc)
        if write_env:
            _write_global_env(request, fields_set)


def list_available_models(kb: str | None) -> ModelListResponse:
    """Fetch model ids from ``{OPENAI_API_BASE}/models`` for auto-suggest.

    Credential resolution mirrors every other LLM call: with ``kb`` the KB's
    own ``.env``/``config.yaml`` wins (per-KB base URL + extra_headers like the
    gateway-required ``User-Agent``); without it, the process env then the
    global ``~/.config/openkb/.env`` are used — ``GLOBAL_CONFIG_DIR`` doubles as
    the "kb_dir" so the same resolver reads the global ``.env`` directly.

    The endpoint is advisory: a missing base URL yields ``configured: false``
    (the UI falls back to a plain free-text field) rather than an error.
    Upstream failures are 502 with a sanitized message — the API key is never
    logged or returned, and the base URL stays out of the error text.
    """
    if kb is not None:
        try:
            from openkb.config import resolve_kb_alias

            kb_dir = resolve_kb_alias(kb)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        kb_dir = _config_module.GLOBAL_CONFIG_DIR
    bundle = resolve_credential_bundle(kb_dir)
    if not bundle.base_url:
        return ModelListResponse(configured=False, models=[])

    url = bundle.base_url.rstrip("/") + "/models"
    # Default UA first so a KB/gateway-required override in extra_headers wins.
    headers = {"User-Agent": "python-urllib/3.12", **bundle.extra_headers}
    if bundle.api_key:
        headers["Authorization"] = f"Bearer {bundle.api_key}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        logger.info("model list request failed: HTTP %s", exc.code)
        raise HTTPException(
            status_code=502,
            detail=f"Model list request failed (HTTP {exc.code}).",
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        logger.info("model list request failed: %s", type(exc).__name__)
        raise HTTPException(
            status_code=502,
            detail="Could not reach the configured API base to list models.",
        ) from exc

    data = payload.get("data") if isinstance(payload, dict) else None
    ids = (
        sorted({m["id"] for m in data if isinstance(m, dict) and isinstance(m.get("id"), str)})
        if isinstance(data, list)
        else []
    )
    # OPENAI_API_BASE is always an OpenAI-compatible endpoint, so LiteLLM needs
    # the ``openai/`` provider prefix (e.g. the gateway returns ``cx/...`` ids
    # and the working config is ``openai/cx/gpt-5.6-terra``). The gateway's own
    # routing namespaces (``openrouter/...``) are part of the id, not LiteLLM
    # providers, so prefix unconditionally unless already prefixed.
    ids = [mid if mid.startswith("openai/") else f"openai/{mid}" for mid in ids]
    return ModelListResponse(configured=True, models=ids)


def _write_global_env(request: GlobalConfigPatchRequest, fields_set: set[str]) -> None:
    """Read-modify-write the global ``.env`` credential file, mirroring the
    per-KB ``.env`` write in ``apply_kb_config_patch``.

    MUST be called while holding ``_with_global_config_lock()`` (a
    read-modify-write). RFC 7386: an explicit ``null`` removes the key while an
    absent field is left unchanged (``model_fields_set`` distinguishes them).
    Newline rejection has already happened at the request-validation layer
    (:func:`_reject_credential_newlines`, before the lock). The shared writer
    does the secure atomic 0o600 write; the key VALUE is never logged.
    """
    updates: dict[str, str | None] = {}
    if "api_key" in fields_set:
        updates["LLM_API_KEY"] = (
            None if request.api_key is None else request.api_key.get_secret_value()
        )
    if "openai_api_base" in fields_set:
        updates["OPENAI_API_BASE"] = request.openai_api_base
    # Module object, not a by-name import: tests monkeypatch GLOBAL_CONFIG_DIR.
    _merge_patch_env(_config_module.GLOBAL_CONFIG_DIR / ".env", updates)
    logger.info(
        "global/config credential rotation: fields=%s",
        sorted(f for f in ("api_key", "openai_api_base") if f in fields_set),
    )
