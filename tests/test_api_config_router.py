from __future__ import annotations

import litellm
import pytest
from fastapi.testclient import TestClient

from openkb import auth_store
from openkb.api import create_app

ADMIN = "admin@example.com"
EDITOR = "editor@example.com"
PASSWORD = "a private password for tests"
BASE = "/api/v1/config/models/test"


@pytest.fixture(autouse=True)
def env(auth_config, monkeypatch):
    async def unexpected_completion(**kwargs):
        pytest.fail("The test must mock any provider call")

    monkeypatch.setattr("openkb.api_config_router.litellm.acompletion", unexpected_completion)
    monkeypatch.setattr("openkb.api.load_dotenv", lambda: None)
    monkeypatch.setattr("openkb.api._mount_web_ui", lambda app: None)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)


def _users_client(role: str) -> tuple[TestClient, dict[str, str]]:
    auth_store.create_user(ADMIN, "admin", actor="cli")
    email = ADMIN
    if role == "editor":
        auth_store.create_user(EDITOR, "editor", actor="cli")
        email = EDITOR
    client = TestClient(create_app())
    login = client.post("/api/v1/auth/set-password", json={"email": email, "password": PASSWORD})
    assert login.status_code == 200
    return client, {"Authorization": f"Bearer {login.json()['token']}"}


def test_requires_settings_permission(env):
    client, headers = _users_client("editor")
    r = client.post(BASE, json={"model": "gpt-5.4"}, headers=headers)
    assert r.status_code == 403


def test_rejects_blank_model(env):
    client, headers = _users_client("admin")
    r = client.post(BASE, json={"model": "   "}, headers=headers)
    assert r.status_code == 422


@pytest.mark.parametrize("base_url", [None, "https://gateway.example.test/v1"])
def test_success_returns_204(monkeypatch, base_url):
    monkeypatch.setenv("LLM_API_KEY", "saved-test-key")
    if base_url:
        monkeypatch.setenv("OPENAI_API_BASE", base_url)
    client, headers = _users_client("admin")
    calls = []

    async def fake_acompletion(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr("openkb.api_config_router.litellm.acompletion", fake_acompletion)
    r = client.post(BASE, json={"model": " gpt-5.4 "}, headers=headers)
    assert r.status_code == 204
    assert len(calls) == 1
    call = calls[0]
    assert call["model"] == ("openai/gpt-5.4" if base_url else "gpt-5.4")
    assert call["base_url"] == base_url
    assert call["api_key"] == "saved-test-key"
    assert call["messages"] == [{"role": "user", "content": "Reply OK."}]
    assert call["max_tokens"] == 16
    assert call["num_retries"] == 0


@pytest.mark.parametrize("model", ["chatgpt/gpt-5.6-luna", "github_copilot/gpt-5.4"])
def test_rejects_device_code_login_models(model):
    """These providers can start an interactive device-code login mid-completion
    (a blocking poll loop) — a probe endpoint must never trigger that."""
    client, headers = _users_client("admin")
    r = client.post(BASE, json={"model": model}, headers=headers)
    assert r.status_code == 400


def test_upstream_auth_failure_is_sanitized(env, monkeypatch):
    client, headers = _users_client("admin")

    async def fake_acompletion(**kwargs):
        raise litellm.exceptions.AuthenticationError(
            "super secret upstream text with the raw api key abc123",
            model=kwargs["model"],
            llm_provider="openai",
        )

    monkeypatch.setattr("openkb.api_config_router.litellm.acompletion", fake_acompletion)
    r = client.post(BASE, json={"model": "gpt-5.4"}, headers=headers)
    assert r.status_code == 502
    assert "abc123" not in r.text
    assert "secret" not in r.text
