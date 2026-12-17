"""Admin-only device sign-in for the server's shared LiteLLM ChatGPT provider."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID, uuid4

import httpx
import litellm
from fastapi import APIRouter, Depends, Request, Response
from litellm.llms.chatgpt.authenticator import (
    DEVICE_CODE_POLL_SLEEP_SECONDS,
    DEVICE_CODE_TIMEOUT_SECONDS,
    Authenticator,
)
from litellm.llms.chatgpt.common_utils import (
    CHATGPT_AUTH_BASE,
    CHATGPT_CLIENT_ID,
    CHATGPT_DEVICE_CODE_URL,
    CHATGPT_DEVICE_TOKEN_URL,
    CHATGPT_DEVICE_VERIFY_URL,
    CHATGPT_OAUTH_TOKEN_URL,
)
from pydantic import BaseModel

from openkb.auth import Principal, session_for
from openkb.auth_store import AuthError
from openkb.locks import atomic_write_json
from openkb.permissions import require_permission

logger = logging.getLogger(__name__)


class DevicePrompt(BaseModel):
    id: UUID
    user_code: str
    verification_url: str = CHATGPT_DEVICE_VERIFY_URL


class ConnectionStatus(BaseModel):
    configured: bool
    pending: DevicePrompt | None = None
    busy: bool = False
    # Model ids usable once connected — each needs the `chatgpt/` prefix, or
    # LiteLLM treats it as plain OpenAI and demands an API key. Sourced from
    # LiteLLM's own provider map (no network call); not an entitlement check,
    # so the connected account may not have access to every model listed.
    models: list[str] = []


@dataclass
class _Attempt:
    owner: str
    prompt: DevicePrompt
    device_auth_id: str = field(repr=False)
    expires: float
    interval: float
    next_poll: float


class ChatGPTConnection:
    """One pending attempt per server worker. Only the initiating session can poll it."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.attempt: _Attempt | None = None
        self.next_start = 0.0

    def _active(self) -> _Attempt | None:
        if self.attempt and self.attempt.expires <= time.monotonic():
            self.attempt = None
        return self.attempt

    def status(self, owner: str) -> ConnectionStatus:
        active = self._active()
        try:
            record = json.loads(Path(Authenticator().auth_file).read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            record = None  # Allow sign-in to replace a malformed cache.
        except OSError:
            raise _error(500, "chatgpt_storage", "Could not read ChatGPT credentials.") from None
        return ConnectionStatus(
            configured=isinstance(record, dict)
            and any(
                isinstance(record.get(key), str) and record[key]
                for key in ("access_token", "refresh_token")
            ),
            pending=active.prompt if active and active.owner == owner else None,
            busy=bool(active and active.owner != owner),
            models=sorted(litellm.models_by_provider.get("chatgpt", [])),
        )

    async def start(self, owner: str) -> ConnectionStatus:
        async with self.lock:
            if active := self._active():
                if active.owner != owner:
                    raise _error(
                        409, "chatgpt_busy", "Another administrator is connecting ChatGPT."
                    )
                return self.status(owner)
            now = time.monotonic()
            if now < self.next_start:
                raise _error(429, "chatgpt_retry", "Wait a few seconds before trying again.")
            self.next_start = now + 10
            response = await _post(CHATGPT_DEVICE_CODE_URL, json={"client_id": CHATGPT_CLIENT_ID})
            if response.status_code in (401, 403, 404):
                raise _error(
                    502,
                    "chatgpt_device_disabled",
                    "Check that device-code sign-in is enabled in ChatGPT.",
                )
            if response.status_code == 429:
                self.next_start = time.monotonic() + 60
                raise _error(
                    429,
                    "chatgpt_rate_limited",
                    "ChatGPT is limiting sign-in attempts. Try again in a minute.",
                )
            data = _object(response)
            code = _required_text(data.get("user_code") or data.get("usercode"), max_length=128)
            device_id = _required_text(data.get("device_auth_id"), max_length=4096)
            interval = _seconds(data.get("interval"), DEVICE_CODE_POLL_SLEEP_SECONDS)
            ttl = min(
                _seconds(data.get("expires_in"), DEVICE_CODE_TIMEOUT_SECONDS),
                DEVICE_CODE_TIMEOUT_SECONDS,
            )
            now = time.monotonic()
            self.attempt = _Attempt(
                owner,
                DevicePrompt(id=uuid4(), user_code=code),
                device_id,
                now + ttl,
                interval,
                now + interval,
            )
            return self.status(owner)

    async def poll(self, owner: str, attempt_id: UUID) -> ConnectionStatus:
        async with self.lock:
            active = self._owned(owner, attempt_id)
            if time.monotonic() < active.next_poll:
                return self.status(owner)
            active.next_poll = time.monotonic() + active.interval
            try:
                response = await _post(
                    CHATGPT_DEVICE_TOKEN_URL,
                    json={
                        "device_auth_id": active.device_auth_id,
                        "user_code": active.prompt.user_code,
                    },
                )
                if response.status_code in (403, 404, 429):
                    # Pending responses are 403/404 in the pinned LiteLLM flow.
                    if response.status_code == 429:
                        active.interval += 5
                    active.next_poll = time.monotonic() + active.interval
                    return self.status(owner)
                data = _object(response)
                response = await _post(
                    CHATGPT_OAUTH_TOKEN_URL,
                    data={
                        "grant_type": "authorization_code",
                        "client_id": CHATGPT_CLIENT_ID,
                        "redirect_uri": f"{CHATGPT_AUTH_BASE}/deviceauth/callback",
                        "code": _required_text(data.get("authorization_code")),
                        "code_verifier": _required_text(data.get("code_verifier")),
                    },
                )
                tokens = _object(response)
                self._owned(owner, attempt_id)  # A late response must not write after expiry.
                _save_tokens(
                    {
                        key: _required_text(tokens.get(key))
                        for key in ("access_token", "refresh_token", "id_token")
                    }
                )
            except AuthError:
                self.attempt = None
                raise
            except OSError:
                self.attempt = None
                logger.warning("Could not save the ChatGPT device sign-in credentials")
                raise _error(
                    500, "chatgpt_storage", "Could not save ChatGPT credentials."
                ) from None
            self.attempt = None
            return self.status(owner)

    async def cancel(self, owner: str, attempt_id: UUID) -> ConnectionStatus:
        async with self.lock:
            self._owned(owner, attempt_id)
            self.attempt = None
            return self.status(owner)

    def _owned(self, owner: str, attempt_id: UUID) -> _Attempt:
        if (active := self._active()) and active.owner == owner and active.prompt.id == attempt_id:
            return active
        raise _error(
            410, "chatgpt_inactive", "This ChatGPT sign-in attempt is no longer available."
        )


def _error(status: int, code: str, message: str) -> AuthError:
    return AuthError(code, message, status)


def _upstream_error() -> AuthError:
    return _error(502, "chatgpt_upstream", "Unable to complete device sign-in with ChatGPT.")


async def _post(url: str, **kwargs: Any) -> httpx.Response:
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
            return await client.post(url, **kwargs)
    except httpx.HTTPError:
        raise _upstream_error() from None


def _object(response: httpx.Response) -> dict[str, Any]:
    if response.is_success:
        try:
            data = response.json()
        except ValueError:
            pass
        else:
            if isinstance(data, dict):
                return data
    raise _upstream_error()


def _required_text(value: Any, *, max_length: int = 16384) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise _upstream_error()
    return value


def _seconds(value: Any, fallback: int) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return fallback
    return (
        max(fallback if fallback == DEVICE_CODE_POLL_SLEEP_SECONDS else 1, seconds)
        if math.isfinite(seconds)
        else fallback
    )


def _save_tokens(tokens: dict[str, str]) -> None:
    # Match the pinned LiteLLM provider's auth file so its normal refresh and
    # completion paths can read it without passing secrets through OpenKB config.
    auth = Authenticator()
    path = Path(auth.auth_file)
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)
    atomic_write_json(path, auth._build_auth_record(tokens))


_Admin = Annotated[Principal, Depends(require_permission("settings"))]


def _owner(request: Request, principal: _Admin) -> str:
    # Open mode's synthetic admin and GET-only media credentials are not an
    # authenticated administrator session for purposes of device sign-in.
    if principal.kind == "local" or "token" in request.query_params:
        raise _error(403, "chatgpt_admin_required", "Sign in as an OpenKB administrator first.")
    return session_for(request) if principal.kind == "user" else principal.id


_Owner = Annotated[str, Depends(_owner)]
chatgpt_router = APIRouter(prefix="/api/v1/config/chatgpt")


def _connection(request: Request, response: Response) -> ChatGPTConnection:
    response.headers["Cache-Control"] = "no-store"
    connection: ChatGPTConnection = request.app.state.chatgpt_connection
    return connection


_Connection = Annotated[ChatGPTConnection, Depends(_connection)]


@chatgpt_router.get("/status")
async def status(owner: _Owner, connection: _Connection) -> ConnectionStatus:
    async with connection.lock:
        return connection.status(owner)


@chatgpt_router.post("/device")
async def start(owner: _Owner, connection: _Connection) -> ConnectionStatus:
    return await connection.start(owner)


@chatgpt_router.post("/device/{attempt_id}/poll")
async def poll(attempt_id: UUID, owner: _Owner, connection: _Connection) -> ConnectionStatus:
    return await connection.poll(owner, attempt_id)


@chatgpt_router.delete("/device/{attempt_id}")
async def cancel(attempt_id: UUID, owner: _Owner, connection: _Connection) -> ConnectionStatus:
    return await connection.cancel(owner, attempt_id)
