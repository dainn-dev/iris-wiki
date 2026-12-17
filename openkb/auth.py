"""API principals, authentication dependencies and short-lived URL credentials."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Annotated, Callable, Literal

from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from openkb import auth_store
from openkb.auth_store import ROLE_RANK, AuthError, Role

security = HTTPBearer(auto_error=False)
MEDIA_TTL_SECONDS = 600
_MEDIA_FORMAT = re.compile(r"m1\.([A-Za-z0-9_-]{1,256})\.([0-9a-f]{64})")


@dataclass(frozen=True)
class Principal:
    id: str
    role: Role
    kind: Literal["user", "token", "local"]


_LOCAL = Principal("local", "admin", "local")
_SHARED = Principal("api-token", "admin", "token")


def _user_principal(user: auth_store.User) -> Principal:
    return Principal(user.email, user.role, "user")


def _sign(key: bytes, payload: str) -> str:
    return hmac.new(key, f"m1.{payload}".encode("ascii"), hashlib.sha256).hexdigest()


def _signing_key(key: bytes, binding: str, shared: str | None) -> bytes:
    # Shared-token URL credentials stop working on rotation, even if a new
    # shared token is configured. Never encode the shared token in the payload.
    if binding == "api-token" and shared:
        return hmac.digest(key, shared.encode("utf-8"), "sha256")
    return key


def create_media_token(request: Request, principal: Principal) -> str:
    binding = session_for(request) if principal.kind == "user" else principal.id
    key = auth_store.media_signing_key(create=True)
    assert key is not None
    expires = int(auth_store.now_utc().timestamp()) + MEDIA_TTL_SECONDS
    payload = base64.urlsafe_b64encode(json.dumps([binding, expires]).encode("ascii"))
    encoded = payload.decode("ascii").rstrip("=")
    signature = _sign(_signing_key(key, binding, os.environ.get("OPENKB_API_TOKEN")), encoded)
    return f"m1.{encoded}.{signature}"


def _resolve_media(token: str, shared: str | None) -> Principal | None:
    match = _MEDIA_FORMAT.fullmatch(token)
    if match is None:
        return None
    encoded, signature = match.groups()
    try:
        binding, expires = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    except (ValueError, TypeError):
        return None
    if (
        not isinstance(binding, str)
        or type(expires) is not int
        or expires <= auth_store.now_utc().timestamp()
    ):
        return None
    key = auth_store.media_signing_key()
    if key is None or not hmac.compare_digest(
        signature, _sign(_signing_key(key, binding, shared), encoded)
    ):
        return None
    if binding == "api-token":
        return _SHARED if shared else None
    if re.fullmatch(r"[0-9a-f]{64}", binding):
        user = auth_store.resolve_session(binding, slide=False)
        if user is not None:
            return _user_principal(user)
    return None


def require_bearer_token(
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    token: str | None = Query(default=None),
    *,
    request: Request,
) -> None:
    """Authenticate existing routes without changing their role requirements."""
    shared = os.environ.get("OPENKB_API_TOKEN")
    mode = request.state.auth_mode = auth_store.auth_mode()
    if mode == "open":
        request.state.principal = _LOCAL
        return
    bearer = (
        credentials.credentials if credentials and credentials.scheme.lower() == "bearer" else None
    )
    expected = shared.encode("utf-8") if shared else None
    if bearer and expected and hmac.compare_digest(bearer.encode("utf-8"), expected):
        request.state.principal = _SHARED
        return
    if mode == "users" and bearer and (digest := auth_store.session_digest(bearer)):
        if user := auth_store.resolve_session(digest):
            request.state.principal = _user_principal(user)
            request.state.auth_session = digest
            return
    # The original shared-token fallback works on every method. Media tokens
    # are GET-only and never confer the session-only capability.
    if token is not None:
        if expected and hmac.compare_digest(token.encode("utf-8"), expected):
            request.state.principal = _SHARED
            return
        if request.method == "GET" and (principal := _resolve_media(token, shared)):
            request.state.principal = principal
            return
    raise HTTPException(401, "Bearer token required.")


def get_principal(request: Request, _: Annotated[None, Depends(require_bearer_token)]) -> Principal:
    principal: Principal = request.state.principal
    return principal


def require_role(minimum: str) -> Callable[..., Principal]:
    rank = ROLE_RANK[minimum]

    def dependency(principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
        if ROLE_RANK[principal.role] < rank:
            raise AuthError("forbidden", "Your role does not allow this action.", 403)
        return principal

    return dependency


def session_for(request: Request) -> str:
    digest: str | None = getattr(request.state, "auth_session", None)
    if digest is None:
        raise AuthError("unauthenticated", "A user session is required.", 401)
    return digest


async def auth_error_response(request: Request, exc: AuthError) -> JSONResponse:
    return JSONResponse(
        {"detail": str(exc), "code": exc.code},
        status_code=exc.status,
        headers={"Cache-Control": "no-store"},
    )


class _AccessLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn's h11 and httptools access records pass the request target
        # as arg 2. Omit query strings so even rejected credentials aren't logged.
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            record.args = (*args[:2], args[2].partition("?")[0], *args[3:])
        return True


_access_filter = _AccessLogFilter()


def protect_access_log() -> None:
    logging.getLogger("uvicorn.access").addFilter(_access_filter)
