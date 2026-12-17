"""Login, sessions and global user management for the Workbench."""

from __future__ import annotations

import logging
import math
import time
from collections import deque
from contextlib import contextmanager
from threading import Lock
from typing import Annotated, Iterator

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException

from openkb import audit, auth_store
from openkb.api_auth_models import (
    AdminCreateUserRequest,
    AdminDeleteResponse,
    AdminUpdateUserRequest,
    AdminUserItem,
    AdminUserListResponse,
    AuditEntry,
    AuditListResponse,
    AuthErrorResponse,
    ChangePasswordRequest,
    EmailRequest,
    LoginResponse,
    LoginUser,
    MediaTokenResponse,
    MeResponse,
    OkResponse,
    PasswordRequest,
    StartResponse,
    StatusResponse,
)
from openkb.auth import (
    MEDIA_TTL_SECONDS,
    Principal,
    create_media_token,
    get_principal,
    session_for,
)
from openkb.auth_store import AuthError
from openkb.permissions import permissions_for, require_permission

logger = logging.getLogger(__name__)
_WINDOW = 15 * 60


class _RateLimited(AuthError):
    def __init__(self, seconds: int) -> None:
        super().__init__("rate_limited", "Too many attempts. Try again later.", 429)
        self.seconds = seconds


class AuthRateLimiter:
    """In-memory, per-process limit (one instance per server app/worker)."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._hits: dict[tuple[bool, str, str], deque[float]] = {}
        self._next_cleanup = 0.0

    @contextmanager
    def attempt(self, email: str, ip: str, *, start: bool = False) -> Iterator[None]:
        # Reserve capacity before hashing; concurrent requests count too.
        # Start always counts. Login/setup share failure limits; refund successes.
        keys = ((start, "email", email), (start, "ip", ip))
        caps = (20, 120) if start else (5, 50)
        with self._lock:
            now = time.monotonic()
            cutoff = now - _WINDOW
            if now >= self._next_cleanup:
                for key, entries in list(self._hits.items()):
                    if not entries or entries[-1] <= cutoff:
                        del self._hits[key]
                self._next_cleanup = now + 60
            retries = []
            for key, cap in zip(keys, caps):
                hits = self._hits.get(key)
                if hits is None:
                    continue
                while hits and hits[0] <= cutoff:
                    hits.popleft()
                if len(hits) >= cap:
                    retries.append(math.ceil(hits[0] - cutoff))
            if retries:
                raise _RateLimited(max(retries))
            for key in keys:
                self._hits.setdefault(key, deque()).append(now)
        yield
        if not start:
            with self._lock:
                for key in keys:
                    hits = self._hits.get(key)
                    if hits is not None and now in hits:
                        hits.remove(now)
                        if not hits:
                            del self._hits[key]


class _AuthRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def safe_handler(request: Request) -> Response:
            headers = {"Cache-Control": "no-store"}
            try:
                response = await handle(request)
                response.headers.update(headers)
                return response
            except _RateLimited as exc:
                headers["Retry-After"] = str(exc.seconds)
                error: AuthError = exc
            except AuthError as exc:
                error = exc
            except RequestValidationError:
                # Default validation errors echo input, including credentials.
                error = AuthError("error", "Invalid authentication request.", 422)
            except HTTPException as exc:
                if exc.status_code == 401:
                    error = AuthError("unauthenticated", "Bearer token required.", 401)
                else:
                    error = AuthError("error", "Invalid authentication request.", exc.status_code)
            except Exception as exc:
                logger.warning("Authentication request failed: %s", type(exc).__name__)
                error = AuthError("error", "Could not complete the authentication request.", 500)
            return JSONResponse(
                {"detail": str(error), "code": error.code},
                status_code=error.status,
                headers=headers,
            )

        return safe_handler


auth_router = APIRouter(
    prefix="/api/v1",
    route_class=_AuthRoute,
    responses={
        status: {"model": AuthErrorResponse}
        for status in (400, 401, 403, 404, 409, 422, 429, 500, 503)
    },
)
_Principal = Annotated[Principal, Depends(get_principal)]
_UsersAdmin = Annotated[Principal, Depends(require_permission("users.manage"))]


def _ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _audit(request: Request, action: str, actor: str, target: str, *, outcome: str = "ok") -> None:
    logger.info(
        "Auth %s actor=%s target=%s ip=%s outcome=%s", action, actor, target, _ip(request), outcome
    )
    audit.record(action, actor=actor, target=target, ip=_ip(request), outcome=outcome)


def _rate_limiter(request: Request) -> AuthRateLimiter:
    limiter: AuthRateLimiter = request.app.state.auth_limiter
    return limiter


def _valid_email(raw: str) -> str:
    try:
        return auth_store.normalize_email(raw)
    except AuthError:
        return ""  # One rate-limit bucket; never log or echo malformed raw input.


@auth_router.get("/auth/status")
def status() -> StatusResponse:
    mode = auth_store.auth_mode()
    return StatusResponse(mode=mode, login_required=mode != "open")


@auth_router.post("/auth/start")
def start(body: EmailRequest, request: Request) -> StartResponse:
    email = _valid_email(body.email)
    with _rate_limiter(request).attempt(email, _ip(request), start=True):
        return StartResponse(
            next="set_password" if auth_store.password_pending(email) else "password"
        )


def _login_result(result: auth_store.Login) -> LoginResponse:
    return LoginResponse(
        token=result.token,
        expires_at=result.expires_at.isoformat(),
        user=LoginUser(email=result.user.email, role=result.user.role),
    )


@auth_router.post("/auth/login")
def login(body: PasswordRequest, request: Request) -> LoginResponse:
    email = _valid_email(body.email)
    try:
        with _rate_limiter(request).attempt(email, _ip(request)):
            result = auth_store.login(email, body.password.get_secret_value())
    except AuthError:
        _audit(request, "auth.login", "anonymous", email or "invalid-email", outcome="denied")
        raise
    _audit(request, "auth.login", email, email)
    return _login_result(result)


@auth_router.post("/auth/set-password")
def set_password(body: PasswordRequest, request: Request) -> LoginResponse:
    email = _valid_email(body.email)
    try:
        with _rate_limiter(request).attempt(email, _ip(request)):
            if not email:
                raise AuthError("invalid_email", "Enter a valid email address.")
            result = auth_store.set_password(email, body.password.get_secret_value())
    except AuthError:
        _audit(
            request, "auth.set_password", "anonymous", email or "invalid-email", outcome="denied"
        )
        raise
    _audit(request, "auth.set_password", email, email)
    _audit(request, "auth.login", email, email)
    return _login_result(result)


@auth_router.post("/auth/logout", dependencies=[Depends(get_principal)])
def logout(request: Request) -> OkResponse:
    auth_store.logout(session_for(request))
    return OkResponse()


@auth_router.get("/auth/me")
def me(request: Request, principal: _Principal) -> MeResponse:
    return MeResponse(
        id=principal.id,
        email=principal.id if principal.kind == "user" else None,
        role=principal.role,
        kind=principal.kind,
        mode=request.state.auth_mode,
        permissions=permissions_for(principal.role),
    )


@auth_router.post("/auth/change-password")
def change_password(
    request: Request, body: ChangePasswordRequest, principal: _Principal
) -> OkResponse:
    auth_store.change_password(
        principal.id,
        session_for(request),
        body.current_password.get_secret_value(),
        body.new_password.get_secret_value(),
    )
    _audit(request, "auth.change_password", principal.id, principal.id)
    return OkResponse()


@auth_router.post("/auth/media-token")
def media_token(request: Request, principal: _Principal) -> MediaTokenResponse:
    return MediaTokenResponse(
        token=create_media_token(request, principal), expires_in=MEDIA_TTL_SECONDS
    )


def _public(user: auth_store.User) -> AdminUserItem:
    return AdminUserItem.model_validate(user.public())


@auth_router.get("/admin/users", dependencies=[Depends(require_permission("users.manage"))])
def list_users() -> AdminUserListResponse:
    return AdminUserListResponse(users=[_public(user) for user in auth_store.list_users()])


@auth_router.post("/admin/users")
def create_user(
    body: AdminCreateUserRequest, request: Request, actor: _UsersAdmin
) -> AdminUserItem:
    user = auth_store.create_user(body.email, body.role, actor=actor.id)
    _audit(request, "user.create", actor.id, user.email)
    return _public(user)


@auth_router.patch("/admin/users/{email}")
def update_user(
    email: str, body: AdminUpdateUserRequest, request: Request, actor: _UsersAdmin
) -> AdminUserItem:
    user = auth_store.edit_user(email, actor=actor.id, role=body.role, disabled=body.disabled)
    _audit(request, "user.update", actor.id, user.email)
    return _public(user)


@auth_router.post("/admin/users/{email}/reset-password")
def reset_password(email: str, request: Request, actor: _UsersAdmin) -> AdminUserItem:
    user = auth_store.edit_user(email, actor=actor.id, reset=True)
    _audit(request, "user.reset_password", actor.id, user.email)
    return _public(user)


@auth_router.delete("/admin/users/{email}")
def delete_user(email: str, request: Request, actor: _UsersAdmin) -> AdminDeleteResponse:
    user = auth_store.edit_user(email, actor=actor.id, remove=True)
    _audit(request, "user.delete", actor.id, user.email)
    return AdminDeleteResponse()


@auth_router.get("/admin/audit", dependencies=[Depends(require_permission("users.manage"))])
def list_audit(limit: int = Query(default=100, ge=1, le=500)) -> AuditListResponse:
    return AuditListResponse(entries=[AuditEntry(**entry) for entry in audit.recent(limit)])
