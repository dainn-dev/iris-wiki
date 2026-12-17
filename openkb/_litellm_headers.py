"""Process-wide header injection for direct LiteLLM callers."""

from __future__ import annotations

import functools

# Global header injection for *every* LiteLLM request in the process. Needed because some
# gateway/providers block the default OpenAI SDK User-Agent, and external
# callers that use LiteLLM directly (e.g. PageIndex's internal completion
# calls) never receive OpenKB's per-request `extra_headers`. We patch the
# module-level litellm.* callables so any accessor — OpenKB's own calls or a
# third-party `litellm.completion(...)` — carries the configured headers.
_GLOBAL_LLM_HEADERS: dict[str, str] = {}
_LITELLM_ENTRY_POINTS = (
    "completion",
    "acompletion",
    "async_completion",
    "text_completion",
    "embedding",
    "aembedding",
    "async_embedding",
    "abatch_completion",
)


def install_global_litellm_headers(headers: dict[str, str]) -> None:
    """Make ``headers`` apply to every litellm request process-wide.

    Wraps litellm's public callable module attributes so that callers who use
    ``litellm.completion``/``litellm.acompletion``/etc. directly (such as
    PageIndex during long-document indexing) also send ``headers``.
    Caller-supplied ``extra_headers`` still win on a per-call basis (merged under the
    global set).
    """
    global _GLOBAL_LLM_HEADERS
    _GLOBAL_LLM_HEADERS = dict(headers or {})
    if not _GLOBAL_LLM_HEADERS:
        return
    try:
        import litellm
    except Exception:  # pragma: no cover - litellm is a hard dependency
        return
    for name in _LITELLM_ENTRY_POINTS:
        fn = getattr(litellm, name, None)
        if fn is None or getattr(fn, "_openkb_headers_wrapped", False):
            continue

        # Preserve the original signature/metadata so LiteLLM's own reflection
        # (inspect.signature, docstrings) keeps working underneath.
        @functools.wraps(fn)
        def wrapper(*args, _openkb__name=name, _openkb__orig_fn=fn, **kwargs):
            kwargs["extra_headers"] = {
                **_GLOBAL_LLM_HEADERS,
                **(kwargs.get("extra_headers") or {}),
            }
            return _openkb__orig_fn(*args, **kwargs)

        setattr(wrapper, "_openkb_headers_wrapped", True)
        setattr(litellm, name, wrapper)
