from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest
import yaml
from fastapi import Depends, Request
from fastapi.testclient import TestClient

from openkb import auth_store, config
from openkb.api import create_app
from openkb.auth import require_role
from openkb.permissions import ALL_PERMISSIONS

ADMIN = "admin@example.com"
MEMBER = "member@example.com"
PASSWORD = "a private password for tests"
API = "/api/v1"
USERS = f"{API}/admin/users"
AUTH = f"{API}/auth"


@pytest.fixture
def client(auth_config, monkeypatch):
    monkeypatch.setattr("openkb.api.load_dotenv", lambda: None)
    monkeypatch.setattr("openkb.api._mount_web_ui", lambda app: None)
    return TestClient(create_app())


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _error(response, status, code):
    assert response.status_code == status, response.text
    payload = response.json()
    assert set(payload) == {"detail", "code"}
    assert isinstance(payload["detail"], str)
    assert payload["code"] == code
    return payload


def _header(token):
    return {"Authorization": f"Bearer {token}"}


def _add(client, email, role="admin", **kwargs):
    return _ok(client.post(USERS, json={"email": email, "role": role}, **kwargs))


def _password(client, email, *, path="set-password", password=PASSWORD):
    return client.post(f"{AUTH}/{path}", json={"email": email, "password": password})


def _setup(client, email=ADMIN):
    result = _ok(_password(client, email))
    return _header(result["token"])


def test_open_to_users_via_first_admin(client):
    assert _ok(client.get(f"{AUTH}/status")) == {"mode": "open", "login_required": False}
    assert _ok(client.get(f"{AUTH}/me")) == {
        "id": "local",
        "email": None,
        "role": "admin",
        "kind": "local",
        "mode": "open",
        "permissions": list(ALL_PERMISSIONS),
    }
    assert _ok(client.get(USERS)) == {"users": []}
    _error(client.post(USERS, json={"email": MEMBER, "role": "editor"}), 409, "last_admin")
    user = _add(client, "  ADMIN@Example.COM  ")
    assert user == {
        "email": ADMIN,
        "role": "admin",
        "status": "pending",
        "created_at": user["created_at"],
        "created_by": "local",
        "password_set_at": None,
        "source": "file",
    }
    assert datetime.fromisoformat(user["created_at"]).utcoffset() == timedelta(0)
    assert _ok(client.get(f"{AUTH}/status")) == {"mode": "users", "login_required": True}
    _error(client.get(USERS), 401, "unauthenticated")
    response = client.get(f"{API}/meta")
    assert response.status_code == 401
    assert response.json() == {"detail": "Bearer token required."}
    assert _ok(client.get(f"{AUTH}/start".replace("/start", "/status"))) == {
        "mode": "users",
        "login_required": True,
    }


def test_shared_token_remains_admin_in_both_modes(client, monkeypatch):
    monkeypatch.setenv("OPENKB_API_TOKEN", "shared-secret")
    assert _ok(client.get(f"{AUTH}/status")) == {"mode": "token", "login_required": True}
    expected = {
        "id": "api-token",
        "email": None,
        "role": "admin",
        "kind": "token",
        "mode": "token",
        "permissions": list(ALL_PERMISSIONS),
    }
    assert _ok(client.get(f"{AUTH}/me", headers=_header("shared-secret"))) == expected
    _error(client.get(f"{AUTH}/me"), 401, "unauthenticated")
    _error(client.get(f"{API}/backup/plan"), 401, "error")
    # Original shared-token URL fallback also accepts non-GET requests.
    _add(client, ADMIN, params={"token": "shared-secret"})
    assert _ok(client.get(f"{AUTH}/me", params={"token": "shared-secret"})) == {
        **expected,
        "mode": "users",
    }
    assert (
        _ok(client.get(USERS, headers=_header("shared-secret")))["users"][0]["created_by"]
        == "api-token"
    )
    _error(client.get(f"{API}/backup/plan"), 401, "unauthenticated")
    _error(client.post(f"{AUTH}/logout", headers=_header("shared-secret")), 401, "unauthenticated")


def test_start_setup_login_and_logout(client):
    _add(client, ADMIN)
    start = f"{AUTH}/start"
    assert _ok(client.post(start, json={"email": ADMIN})) == {"next": "set_password"}
    _error(_password(client, ADMIN, path="login"), 409, "password_not_set")
    _error(_password(client, ADMIN, password=ADMIN), 400, "weak_password")
    setup = _password(client, " ADMIN@example.COM ")
    result = _ok(setup)
    assert setup.headers["Cache-Control"] == "no-store"
    assert set(result) == {"token", "expires_at", "user"}
    assert result["user"] == {"email": ADMIN, "role": "admin"}
    assert datetime.fromisoformat(result["expires_at"]).utcoffset() == timedelta(0)
    assert (
        _ok(client.post(start, json={"email": ADMIN}))
        == _ok(client.post(start, json={"email": MEMBER}))
        == {"next": "password"}
    )
    _error(_password(client, ADMIN), 409, "password_already_set")
    failed = _error(_password(client, MEMBER, path="login"), 401, "invalid_credentials")
    assert _error(_password(client, MEMBER), 401, "invalid_credentials") == failed
    login = _ok(_password(client, ADMIN, path="login"))
    headers = _header(login["token"])
    restarted = TestClient(create_app())
    assert _ok(restarted.get(f"{AUTH}/me", headers=headers)) == {
        "id": ADMIN,
        "email": ADMIN,
        "role": "admin",
        "kind": "user",
        "mode": "users",
        "permissions": list(ALL_PERMISSIONS),
    }
    assert _ok(client.post(f"{AUTH}/logout", headers=headers)) == {"ok": True}
    _error(restarted.get(f"{AUTH}/me", headers=headers), 401, "unauthenticated")


def test_admin_crud_roles_and_revocation(client):
    _add(client, ADMIN)
    admin = _setup(client)
    assert _add(client, MEMBER, "viewer", headers=admin)["status"] == "pending"
    _error(
        client.post(USERS, headers=admin, json={"email": MEMBER, "role": "viewer"}), 409, "conflict"
    )
    member = _setup(client, MEMBER)
    _error(client.get(USERS, headers=member), 403, "forbidden")
    _ok(client.get(f"{API}/meta", headers=member))  # no Phase 2 role gates
    url = f"{USERS}/{MEMBER}"
    assert _ok(client.patch(url, headers=admin, json={"role": "admin"}))["role"] == "admin"
    assert _ok(client.get(USERS, headers=member))["users"][1]["status"] == "active"
    assert (
        _ok(client.patch(url, headers=admin, json={"role": "editor", "disabled": True}))["status"]
        == "disabled"
    )
    _error(client.get(f"{AUTH}/me", headers=member), 401, "unauthenticated")
    assert _ok(client.post(f"{AUTH}/start", json={"email": MEMBER})) == {"next": "password"}
    _error(_password(client, MEMBER, path="login"), 401, "invalid_credentials")
    _error(_password(client, MEMBER), 401, "invalid_credentials")
    assert _ok(client.patch(url, headers=admin, json={"disabled": False}))["status"] == "active"
    _error(client.get(f"{AUTH}/me", headers=member), 401, "unauthenticated")
    member = _header(_ok(_password(client, MEMBER, path="login"))["token"])
    assert _ok(client.post(f"{url}/reset-password", headers=admin))["status"] == "pending"
    _error(client.get(f"{AUTH}/me", headers=member), 401, "unauthenticated")
    member = _setup(client, MEMBER)
    assert _ok(client.delete(url, headers=admin)) == {"deleted": True}
    _error(client.get(f"{AUTH}/me", headers=member), 401, "unauthenticated")
    _error(client.delete(url, headers=admin), 404, "not_found")


def test_last_admin_guard_and_env_bootstrap(client, monkeypatch):
    _add(client, ADMIN)
    admin = _setup(client)
    url = f"{USERS}/{ADMIN}"
    for change in ({"disabled": True}, {"role": "viewer"}):
        _error(client.patch(url, headers=admin, json=change), 409, "last_admin")
    _error(client.delete(url, headers=admin), 409, "last_admin")
    monkeypatch.setenv("OPENKB_ADMIN_EMAILS", " MEMBER@Example.com, ,broken-address ")
    pending = _ok(client.get(USERS, headers=admin))["users"][1]
    assert pending == {
        "email": MEMBER,
        "role": "admin",
        "status": "pending",
        "created_at": None,
        "created_by": "env",
        "password_set_at": None,
        "source": "env",
    }
    assert _ok(client.patch(url, headers=admin, json={"role": "editor"}))["role"] == "editor"
    env = _setup(client, MEMBER)
    env_url = f"{USERS}/{MEMBER}"
    _error(client.patch(env_url, headers=env, json={"role": "editor"}), 409, "conflict")
    _error(client.delete(env_url, headers=env), 409, "conflict")
    assert _ok(client.get(USERS, headers=env))["users"][1]["source"] == "file"
    monkeypatch.delenv("OPENKB_ADMIN_EMAILS")
    assert _ok(client.get(f"{AUTH}/me", headers=env))["role"] == "admin"


def test_env_only_enable_users_mode_without_a_file(client, monkeypatch, auth_config):
    monkeypatch.setenv("OPENKB_ADMIN_EMAILS", ADMIN)
    assert _ok(client.get(f"{AUTH}/status")) == {"mode": "users", "login_required": True}
    assert not (auth_config / "users.yaml").exists()
    admin = _setup(client)
    assert _ok(client.get(f"{AUTH}/me", headers=admin))["role"] == "admin"


def test_require_role_ordering(client):
    for role in ("viewer", "editor", "admin"):
        client.app.add_api_route(
            f"/test-role/{role}", lambda: {"ok": True}, dependencies=[Depends(require_role(role))]
        )
    _add(client, ADMIN)
    _add(client, MEMBER, "viewer", headers=_setup(client))
    headers = _setup(client, MEMBER)
    for level, allowed in (("viewer", True), ("editor", False), ("admin", False)):
        response = client.get(f"/test-role/{level}", headers=headers)
        _ok(response) if allowed else _error(response, 403, "forbidden")
    auth_store.edit_user(MEMBER, actor="cli", role="editor")
    _ok(client.get("/test-role/viewer", headers=headers))
    _ok(client.get("/test-role/editor", headers=headers))
    _error(client.get("/test-role/admin", headers=headers), 403, "forbidden")


def test_change_password_keeps_only_current_session(client):
    _add(client, ADMIN)
    headers = _setup(client)
    other = _header(_ok(_password(client, ADMIN, path="login"))["token"])
    url = f"{AUTH}/change-password"
    new = "some other private password"
    _error(
        client.post(url, headers=headers, json={"current_password": "wrong", "new_password": new}),
        401,
        "invalid_credentials",
    )
    assert _ok(
        client.post(url, headers=headers, json={"current_password": PASSWORD, "new_password": new})
    ) == {"ok": True}
    _ok(client.get(f"{AUTH}/me", headers=headers))
    _error(client.get(f"{AUTH}/me", headers=other), 401, "unauthenticated")
    _error(_password(client, ADMIN, path="login"), 401, "invalid_credentials")
    _ok(_password(client, ADMIN, path="login", password=new))


def test_media_token_get_only_session_bound_current_role_and_expiry(client, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(auth_store, "now_utc", lambda: now)
    _add(client, ADMIN)
    admin = _setup(client)
    _add(client, MEMBER, "viewer", headers=admin)
    session = _ok(_password(client, MEMBER))["token"]
    member = _header(session)
    media = _ok(client.post(f"{AUTH}/media-token", headers=member))
    assert set(media) == {"token", "expires_in"}
    assert media["expires_in"] == 600
    token = media["token"]
    kb = config.kb_root_dir() / "sample"
    (kb / ".openkb").mkdir(parents=True)
    image = kb / "wiki/sources/images/sample.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"image sample")
    params = {"kb": "sample", "path": "images/sample.png"}
    url = f"{API}/wiki/image"
    assert client.get(url, params={**params, "token": token}).content == b"image sample"
    for invalid in (session, token[:-1] + ("0" if token[-1] != "0" else "1")):
        assert client.get(url, params={**params, "token": invalid}).status_code == 401
    assert client.get(url, params=params, headers=_header(token)).status_code == 401
    _error(client.post(f"{AUTH}/logout", params={"token": token}), 401, "unauthenticated")
    assert _ok(client.get(f"{AUTH}/me", params={"token": token}))["role"] == "viewer"
    _ok(client.patch(f"{USERS}/{MEMBER}", headers=admin, json={"role": "editor"}))
    assert _ok(client.get(f"{AUTH}/me", params={"token": token}))["role"] == "editor"
    now += timedelta(seconds=600)
    _error(client.get(f"{AUTH}/me", params={"token": token}), 401, "unauthenticated")
    token = _ok(client.post(f"{AUTH}/media-token", headers=member))["token"]
    _ok(client.patch(f"{USERS}/{MEMBER}", headers=admin, json={"disabled": True}))
    _error(client.get(f"{AUTH}/me", params={"token": token}), 401, "unauthenticated")
    _ok(client.patch(f"{USERS}/{MEMBER}", headers=admin, json={"disabled": False}))
    _error(client.get(f"{AUTH}/me", params={"token": token}), 401, "unauthenticated")


def test_non_user_media_tokens(client, monkeypatch):
    local = _ok(client.post(f"{AUTH}/media-token"))["token"]
    assert _ok(client.get(f"{AUTH}/me", params={"token": local}))["id"] == "local"
    monkeypatch.setenv("OPENKB_API_TOKEN", "shared-secret")
    _error(client.get(f"{AUTH}/me", params={"token": local}), 401, "unauthenticated")
    token = _ok(client.post(f"{AUTH}/media-token", headers=_header("shared-secret")))["token"]
    assert _ok(client.get(f"{AUTH}/me", params={"token": token}))["id"] == "api-token"
    monkeypatch.setenv("OPENKB_API_TOKEN", "rotated-secret")
    _error(client.get(f"{AUTH}/me", params={"token": token}), 401, "unauthenticated")


def test_rate_limits_email_and_ip(client):
    for index in range(5):
        path = "set-password" if index == 0 else "login"
        _error(_password(client, " Member@Example.COM ", path=path), 401, "invalid_credentials")
    limited = _password(client, MEMBER, path="login")
    _error(limited, 429, "rate_limited")
    assert 0 < int(limited.headers["Retry-After"]) <= 900
    for i in range(120):
        _ok(client.post(f"{AUTH}/start", json={"email": f"user{i}@example.com"}))
    limited = client.post(f"{AUTH}/start", json={"email": ADMIN})
    _error(limited, 429, "rate_limited")
    assert int(limited.headers["Retry-After"]) > 0


def test_malformed_validation_errors_and_audit_do_not_echo_secrets(client, caplog, auth_config):
    caplog.set_level(logging.INFO, logger="openkb.api_auth_router")
    caplog.set_level(logging.INFO, logger="uvicorn.access")
    _add(client, ADMIN)
    setup = _password(client, ADMIN)
    token = _ok(setup)["token"]
    bad_json = client.post(
        f"{AUTH}/login",
        content=f'{{"password":"{PASSWORD}",',
        headers={"Content-Type": "application/json"},
    )
    bad_types = client.post(
        f"{AUTH}/set-password", json={"email": ADMIN, "password": {"secret": PASSWORD}}
    )
    failed = _password(client, ADMIN, path="login", password=token)
    admin = client.get(USERS, headers=_header(token))
    _ok(admin)
    _error(bad_json, 422, "error")
    _error(bad_types, 422, "error")
    _error(failed, 401, "invalid_credentials")
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "test", "GET", f"/image?token={token}", "1.1", 401
    )
    user_row = yaml.safe_load((auth_config / "users.yaml").read_text())["users"][ADMIN]
    combined = caplog.text + (auth_config / "audit.log").read_text(encoding="utf-8")
    combined += "".join(r.text for r in (bad_json, bad_types, failed, admin))
    for secret in (PASSWORD, token, user_row["password"]["salt"], user_row["password"]["key"]):
        assert secret not in combined
    entries = _ok(client.get(f"{API}/admin/audit", headers=_header(token)))["entries"]
    assert {(e["action"], e["outcome"]) for e in entries} == {
        ("user.create", "ok"),
        ("auth.set_password", "ok"),
        ("auth.login", "ok"),
        ("auth.login", "denied"),
    }
    assert f"target={ADMIN} ip=" in caplog.text


@pytest.mark.parametrize(
    "data",
    [b"users: [broken", b"\xff", b"", b"version: 1\nusers: []", b"version: 1\nusers: {broken: 0}"],
)
def test_corrupt_users_file_fails_closed(client, auth_config, caplog, data):
    auth_config.mkdir(parents=True)
    (auth_config / "users.yaml").write_bytes(data)
    assert _ok(client.get(f"{AUTH}/status"))["mode"] == "users"
    assert client.get(f"{API}/meta").status_code == 401
    _error(client.get(USERS), 401, "unauthenticated")
    assert "users.yaml" in caplog.text


def test_invalid_admin_updates(client):
    _error(client.post(USERS, json={"email": "invalid", "role": "admin"}), 400, "invalid_email")
    for payload in ({}, {"role": None}, {"disabled": "true"}):
        _error(client.patch(f"{USERS}/{MEMBER}", json=payload), 422, "error")


def test_session_expiry_returns_unauthenticated(client, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(auth_store, "now_utc", lambda: now)
    monkeypatch.setenv("OPENKB_SESSION_TTL_HOURS", "1")
    _add(client, ADMIN)
    headers = _setup(client)
    now += timedelta(hours=1)
    _error(client.get(f"{AUTH}/me", headers=headers), 401, "unauthenticated")


def test_auth_dependencies_store_principal_on_request(client):
    from openkb.api_helpers import require_bearer_token

    @client.app.get("/principal-test", dependencies=[Depends(require_bearer_token)])
    def check(request: Request):
        return request.state.principal

    assert _ok(client.get("/principal-test")) == {"id": "local", "role": "admin", "kind": "local"}
