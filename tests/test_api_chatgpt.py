from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from openkb import auth_store
from openkb.api import create_app

ADMIN = "admin@example.com"
ADMIN_TWO = "admin2@example.com"
EDITOR = "editor@example.com"
PASSWORD = "a private password for tests"
BASE = "/api/v1/config/chatgpt"


class _MockTransport:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-8") if request.content else ""
        try:
            parsed: dict[str, Any] = json.loads(body) if body else {}
        except ValueError:
            parsed = {"raw": body}
        self.calls.append((str(request.url), parsed))
        return self.handler(str(request.url), parsed, len(self.calls))


@pytest.fixture
def env(auth_config, tmp_path, monkeypatch):
    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(tmp_path / "chatgpt"))
    monkeypatch.setattr("openkb.api.load_dotenv", lambda: None)
    monkeypatch.setattr("openkb.api._mount_web_ui", lambda app: None)
    return tmp_path / "chatgpt" / "auth.json"


def _users_client(env) -> tuple[TestClient, dict[str, str]]:
    auth_store.create_user(ADMIN, "admin", actor="cli")
    client = TestClient(create_app())
    login = client.post("/api/v1/auth/set-password", json={"email": ADMIN, "password": PASSWORD})
    assert login.status_code == 200
    return client, {"Authorization": f"Bearer {login.json()['token']}"}


def _patch_httpx(monkeypatch, handler):
    transport = _MockTransport(handler)
    real_async_client = httpx.AsyncClient

    class _PatchedClient(real_async_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(transport)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("openkb.api_chatgpt_router.httpx.AsyncClient", _PatchedClient)
    return transport


def test_open_mode_rejects_chatgpt_device_flow(env):
    client = TestClient(create_app())
    r = client.get(f"{BASE}/status")
    assert r.status_code == 403
    assert r.json()["code"] == "chatgpt_admin_required"
    assert client.post(f"{BASE}/device").status_code == 403


def test_non_admin_and_query_token_rejected(env):
    client, admin_headers = _users_client(env)
    auth_store.create_user(EDITOR, "editor", actor="cli")
    editor_login = client.post(
        "/api/v1/auth/set-password", json={"email": EDITOR, "password": PASSWORD}
    )
    editor_headers = {"Authorization": f"Bearer {editor_login.json()['token']}"}
    assert client.get(f"{BASE}/status", headers=editor_headers).status_code == 403
    assert client.post(f"{BASE}/device", headers=editor_headers).status_code == 403

    token = admin_headers["Authorization"].removeprefix("Bearer ")
    assert client.get(f"{BASE}/status?token={token}", headers=admin_headers).status_code == 403


def test_device_flow_lifecycle_saves_tokens_and_masks_them(env, monkeypatch):
    client, headers = _users_client(env)
    now = {"t": 1000.0}
    monkeypatch.setattr("openkb.api_chatgpt_router.time.monotonic", lambda: now["t"])

    def handler(url: str, body: dict[str, Any], step: int) -> httpx.Response:
        if url.endswith("/deviceauth/usercode"):
            return httpx.Response(
                200,
                json={"device_auth_id": "dev-secret-123", "user_code": "ABCD-EFGH", "interval": 0},
            )
        if url.endswith("/deviceauth/token"):
            if step == 2:
                return httpx.Response(403, json={"error": "authorization_pending"})
            return httpx.Response(
                200,
                json={
                    "authorization_code": "auth-code-99",
                    "code_challenge": "chal",
                    "code_verifier": "verif-99",
                },
            )
        if url.endswith("/oauth/token"):
            return httpx.Response(
                200,
                json={
                    "access_token": "acc-secret-tok",
                    "refresh_token": "ref-secret-tok",
                    "id_token": "id-secret-tok",
                },
            )
        raise AssertionError(f"Unexpected URL {url}")

    _patch_httpx(monkeypatch, handler)

    initial = client.get(f"{BASE}/status", headers=headers)
    assert initial.status_code == 200
    assert initial.headers.get("cache-control") == "no-store"
    initial_data = initial.json()
    assert initial_data["models"]  # LiteLLM's static chatgpt/* catalog
    assert all(m.startswith("chatgpt/") for m in initial_data["models"])
    del initial_data["models"]
    assert initial_data == {"configured": False, "pending": None, "busy": False}

    started = client.post(f"{BASE}/device", headers=headers)
    assert started.status_code == 200
    data = started.json()
    assert data["configured"] is False
    assert data["busy"] is False
    assert data["pending"]["user_code"] == "ABCD-EFGH"
    assert "dev-secret-123" not in started.text
    attempt_id = data["pending"]["id"]

    now["t"] += 20
    pending_poll = client.post(f"{BASE}/device/{attempt_id}/poll", headers=headers)
    assert pending_poll.status_code == 200
    assert pending_poll.json()["configured"] is False
    assert pending_poll.json()["pending"]["id"] == attempt_id

    now["t"] += 20
    done = client.post(f"{BASE}/device/{attempt_id}/poll", headers=headers)
    assert done.status_code == 200
    done_data = done.json()
    del done_data["models"]
    assert done_data == {"configured": True, "pending": None, "busy": False}
    assert "acc-secret-tok" not in done.text
    assert "ref-secret-tok" not in done.text
    assert "id-secret-tok" not in done.text

    saved = json.loads(env.read_text(encoding="utf-8"))
    assert saved["access_token"] == "acc-secret-tok"
    assert saved["refresh_token"] == "ref-secret-tok"
    assert saved["id_token"] == "id-secret-tok"
    # 0o600 permission is enforced via chmod; not observable on this Windows
    # filesystem (see the same gap in test_api.py's analogous 0600 assertion).


def test_second_admin_sees_busy_and_cannot_poll_or_cancel(env, monkeypatch):
    client, admin1 = _users_client(env)
    auth_store.create_user(ADMIN_TWO, "admin", actor="cli")
    login2 = client.post(
        "/api/v1/auth/set-password", json={"email": ADMIN_TWO, "password": PASSWORD}
    )
    admin2 = {"Authorization": f"Bearer {login2.json()['token']}"}

    def handler(url: str, body: dict[str, Any], step: int) -> httpx.Response:
        return httpx.Response(200, json={"device_auth_id": "dev-1", "user_code": "CODE-1"})

    _patch_httpx(monkeypatch, handler)
    started = client.post(f"{BASE}/device", headers=admin1)
    attempt_id = started.json()["pending"]["id"]

    status2 = client.get(f"{BASE}/status", headers=admin2)
    assert status2.status_code == 200
    status2_data = status2.json()
    del status2_data["models"]
    assert status2_data == {"configured": False, "pending": None, "busy": True}

    assert client.post(f"{BASE}/device", headers=admin2).status_code == 409
    assert client.post(f"{BASE}/device/{attempt_id}/poll", headers=admin2).status_code == 410
    assert client.delete(f"{BASE}/device/{attempt_id}", headers=admin2).status_code == 410


def test_upstream_failure_clears_attempt_and_sanitizes(env, monkeypatch):
    client, headers = _users_client(env)
    now = {"t": 100.0}
    monkeypatch.setattr("openkb.api_chatgpt_router.time.monotonic", lambda: now["t"])

    def handler(url: str, body: dict[str, Any], step: int) -> httpx.Response:
        if url.endswith("/deviceauth/usercode"):
            return httpx.Response(200, json={"device_auth_id": "dev-1", "user_code": "CODE-1"})
        return httpx.Response(500, text="internal secret upstream text")

    _patch_httpx(monkeypatch, handler)
    started = client.post(f"{BASE}/device", headers=headers)
    attempt_id = started.json()["pending"]["id"]

    now["t"] += 20
    failed = client.post(f"{BASE}/device/{attempt_id}/poll", headers=headers)
    assert failed.status_code == 502
    assert "internal secret" not in failed.text

    status = client.get(f"{BASE}/status", headers=headers).json()
    assert status["pending"] is None
