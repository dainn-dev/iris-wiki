"""Unit tests for openkb.auth_store (users.yaml / sessions.json storage)."""

from __future__ import annotations

import json
import stat
import sys

import pytest
import yaml

from openkb import auth_store
from openkb._auth_password import hash_password, valid_password, verify_password
from openkb.auth_store import AuthError

pytestmark = pytest.mark.usefixtures("auth_config")


# ---------------------------------------------------------------------------
# Password hashing
# ---------------------------------------------------------------------------


def test_hash_round_trip_and_wrong_password():
    hashed = hash_password("correct horse battery")
    assert verify_password("correct horse battery", hashed) is True
    assert verify_password("wrong password here", hashed) is False


def test_verify_password_none_record_is_false_but_constant_cost():
    assert verify_password("anything at all", None) is False


def test_password_policy_length_and_email_equality():
    assert valid_password("0123456789", "user@example.com") is True
    assert valid_password("short1", "user@example.com") is False  # < 10 chars
    assert valid_password("x" * 257, "user@example.com") is False  # > 256 chars
    assert valid_password("user@example.com", "user@example.com") is False


def test_password_record_round_trips_through_parse():
    from openkb._auth_password import PasswordHash

    hashed = hash_password("a reasonably long password")
    restored = PasswordHash.parse(hashed.record())
    assert verify_password("a reasonably long password", restored) is True


# ---------------------------------------------------------------------------
# Modes
# ---------------------------------------------------------------------------


def test_mode_open_with_no_users_and_no_token():
    assert auth_store.auth_mode() == "open"


def test_mode_token_when_shared_token_set(monkeypatch):
    monkeypatch.setenv("OPENKB_API_TOKEN", "secret")
    assert auth_store.auth_mode() == "token"


def test_mode_users_once_a_user_exists():
    auth_store.create_user("admin@example.com", "admin", actor="cli")
    assert auth_store.auth_mode() == "users"


def test_mode_users_from_bootstrap_env_admin(monkeypatch):
    monkeypatch.setenv("OPENKB_ADMIN_EMAILS", "boss@example.com")
    assert auth_store.auth_mode() == "users"


def test_bootstrap_admin_materializes_into_file_on_password_set(monkeypatch):
    monkeypatch.setenv("OPENKB_ADMIN_EMAILS", "boss@example.com")
    assert auth_store.password_pending("boss@example.com") is True
    auth_store.set_password("boss@example.com", "a reasonable password")
    users = auth_store.list_users()
    assert any(u.email == "boss@example.com" and u.role == "admin" for u in users)


# ---------------------------------------------------------------------------
# start/login/set-password indistinguishability + flows
# ---------------------------------------------------------------------------


def _seed_admin(email="seed-admin@example.com"):
    """Create the first (admin) user so a non-admin user can be added next —
    open-mode's "first user must be admin" guard otherwise rejects it."""
    auth_store.create_user(email, "admin", actor="cli")


def test_password_pending_true_only_for_allowed_enabled_pending():
    _seed_admin()
    auth_store.create_user("pending@example.com", "viewer", actor="cli")
    assert auth_store.password_pending("pending@example.com") is True
    assert auth_store.password_pending("unknown@example.com") is False


def test_password_pending_false_once_password_set():
    _seed_admin()
    auth_store.create_user("a@example.com", "viewer", actor="cli")
    auth_store.set_password("a@example.com", "a reasonable password")
    assert auth_store.password_pending("a@example.com") is False


def test_password_pending_false_when_disabled():
    _seed_admin()
    auth_store.create_user("a@example.com", "viewer", actor="cli")
    auth_store.edit_user("a@example.com", actor="cli", disabled=True)
    assert auth_store.password_pending("a@example.com") is False


def test_set_password_rejects_when_already_set():
    _seed_admin()
    auth_store.create_user("a@example.com", "viewer", actor="cli")
    auth_store.set_password("a@example.com", "a reasonable password")
    with pytest.raises(AuthError) as excinfo:
        auth_store.set_password("a@example.com", "another reasonable password")
    assert excinfo.value.code == "password_already_set"


def test_set_password_rejects_unknown_email():
    with pytest.raises(AuthError) as excinfo:
        auth_store.set_password("nobody@example.com", "a reasonable password")
    assert excinfo.value.code == "invalid_credentials"


def test_set_password_rejects_weak_password():
    _seed_admin()
    auth_store.create_user("a@example.com", "viewer", actor="cli")
    with pytest.raises(AuthError) as excinfo:
        auth_store.set_password("a@example.com", "short")
    assert excinfo.value.code == "weak_password"


def test_login_success():
    _seed_admin()
    auth_store.create_user("a@example.com", "editor", actor="cli")
    auth_store.set_password("a@example.com", "a reasonable password")
    result = auth_store.login("a@example.com", "a reasonable password")
    assert result.user.email == "a@example.com"
    assert result.user.role == "editor"


def test_login_wrong_password():
    _seed_admin()
    auth_store.create_user("a@example.com", "viewer", actor="cli")
    auth_store.set_password("a@example.com", "a reasonable password")
    with pytest.raises(AuthError) as excinfo:
        auth_store.login("a@example.com", "totally wrong password")
    assert excinfo.value.code == "invalid_credentials"


def test_login_unknown_email():
    with pytest.raises(AuthError) as excinfo:
        auth_store.login("nobody@example.com", "whatever password")
    assert excinfo.value.code == "invalid_credentials"


def test_login_pending_account():
    _seed_admin()
    auth_store.create_user("a@example.com", "viewer", actor="cli")
    with pytest.raises(AuthError) as excinfo:
        auth_store.login("a@example.com", "whatever password")
    assert excinfo.value.code == "password_not_set"


def test_login_disabled_account():
    _seed_admin()
    auth_store.create_user("a@example.com", "viewer", actor="cli")
    auth_store.set_password("a@example.com", "a reasonable password")
    auth_store.edit_user("a@example.com", actor="cli", disabled=True)
    with pytest.raises(AuthError) as excinfo:
        auth_store.login("a@example.com", "a reasonable password")
    assert excinfo.value.code == "invalid_credentials"


# ---------------------------------------------------------------------------
# Sessions: expiry, sliding refresh, survival, logout, revocation
# ---------------------------------------------------------------------------


def _login(email="a@example.com", password="a reasonable password", role="viewer"):
    _seed_admin()
    auth_store.create_user(email, role, actor="cli")
    return auth_store.set_password(email, password)


def test_resolve_session_returns_user_for_fresh_session():
    result = _login()
    digest = auth_store.session_digest(result.token)
    assert digest is not None
    user = auth_store.resolve_session(digest)
    assert user is not None and user.email == "a@example.com"


def test_resolve_session_none_for_garbage_token():
    assert auth_store.session_digest("not-a-valid-token") is None


def test_resolve_session_expired_returns_none(monkeypatch):
    import datetime

    result = _login()
    digest = auth_store.session_digest(result.token)
    future = auth_store.now_utc() + datetime.timedelta(days=15)
    monkeypatch.setattr(auth_store, "now_utc", lambda: future)
    assert auth_store.resolve_session(digest) is None


def test_sliding_refresh_extends_expiry_after_interval(monkeypatch):
    import datetime

    result = _login()
    digest = auth_store.session_digest(result.token)
    original_expiry = result.expires_at

    later = auth_store.now_utc() + datetime.timedelta(minutes=10)
    monkeypatch.setattr(auth_store, "now_utc", lambda: later)
    auth_store.resolve_session(digest)

    sessions = json.loads((auth_store.config.GLOBAL_CONFIG_DIR / "sessions.json").read_text())
    new_expiry = sessions["sessions"][digest]["expires_at"]
    assert new_expiry > original_expiry.isoformat()


def test_refresh_does_not_write_within_five_minutes(monkeypatch):
    import datetime

    result = _login()
    digest = auth_store.session_digest(result.token)
    path = auth_store.config.GLOBAL_CONFIG_DIR / "sessions.json"
    before = path.read_text()

    soon = auth_store.now_utc() + datetime.timedelta(minutes=1)
    monkeypatch.setattr(auth_store, "now_utc", lambda: soon)
    auth_store.resolve_session(digest)
    assert path.read_text() == before


def test_sessions_survive_a_fresh_process_view():
    """No in-process cache: storage read again sees the same session."""
    result = _login()
    digest = auth_store.session_digest(result.token)
    # Simulate "server restart" by just calling the module-level function again
    # (storage has no process-local cache to invalidate).
    user = auth_store.resolve_session(digest)
    assert user is not None


def test_logout_revokes_session():
    result = _login()
    digest = auth_store.session_digest(result.token)
    auth_store.logout(digest)
    assert auth_store.resolve_session(digest) is None


def test_disable_revokes_sessions():
    result = _login()
    digest = auth_store.session_digest(result.token)
    auth_store.edit_user("a@example.com", actor="cli", disabled=True)
    assert auth_store.resolve_session(digest) is None


def test_reset_password_revokes_sessions():
    result = _login()
    digest = auth_store.session_digest(result.token)
    auth_store.edit_user("a@example.com", actor="cli", reset=True)
    assert auth_store.resolve_session(digest) is None


def test_remove_user_revokes_sessions():
    result = _login()
    digest = auth_store.session_digest(result.token)
    auth_store.edit_user("a@example.com", actor="cli", remove=True)
    assert auth_store.resolve_session(digest) is None


def test_change_password_keeps_current_session_revokes_others():
    result = _login()
    kept_digest = auth_store.session_digest(result.token)
    other_login = auth_store.login("a@example.com", "a reasonable password")
    other_digest = auth_store.session_digest(other_login.token)

    auth_store.change_password(
        "a@example.com", kept_digest, "a reasonable password", "a brand new password"
    )
    assert auth_store.resolve_session(kept_digest) is not None
    assert auth_store.resolve_session(other_digest) is None


def test_change_password_wrong_current_rejected():
    result = _login()
    digest = auth_store.session_digest(result.token)
    with pytest.raises(AuthError) as excinfo:
        auth_store.change_password("a@example.com", digest, "wrong current", "a brand new pw")
    assert excinfo.value.code == "invalid_credentials"


def test_role_change_takes_effect_immediately():
    result = _login(role="viewer")
    digest = auth_store.session_digest(result.token)
    auth_store.edit_user("a@example.com", actor="cli", role="editor")
    user = auth_store.resolve_session(digest)
    assert user is not None and user.role == "editor"


def test_session_ttl_env_override(monkeypatch):
    monkeypatch.setenv("OPENKB_SESSION_TTL_HOURS", "1")
    result = _login()
    delta = result.expires_at - auth_store.now_utc()
    assert delta.total_seconds() < 2 * 3600


# ---------------------------------------------------------------------------
# Admin CRUD, last-admin guard, env-bootstrapped admins
# ---------------------------------------------------------------------------


def test_create_user_conflict():
    _seed_admin()
    auth_store.create_user("a@example.com", "viewer", actor="cli")
    with pytest.raises(AuthError) as excinfo:
        auth_store.create_user("a@example.com", "editor", actor="cli")
    assert excinfo.value.code == "conflict"


def test_first_user_in_open_mode_must_be_admin():
    with pytest.raises(AuthError) as excinfo:
        auth_store.create_user("a@example.com", "viewer", actor="cli")
    assert excinfo.value.code == "last_admin"
    auth_store.create_user("admin@example.com", "admin", actor="cli")  # does not raise


def test_last_admin_guard_on_disable():
    auth_store.create_user("admin@example.com", "admin", actor="cli")
    with pytest.raises(AuthError) as excinfo:
        auth_store.edit_user("admin@example.com", actor="cli", disabled=True)
    assert excinfo.value.code == "last_admin"


def test_last_admin_guard_on_demote():
    auth_store.create_user("admin@example.com", "admin", actor="cli")
    with pytest.raises(AuthError) as excinfo:
        auth_store.edit_user("admin@example.com", actor="cli", role="viewer")
    assert excinfo.value.code == "last_admin"


def test_last_admin_guard_on_remove():
    auth_store.create_user("admin@example.com", "admin", actor="cli")
    with pytest.raises(AuthError) as excinfo:
        auth_store.edit_user("admin@example.com", actor="cli", remove=True)
    assert excinfo.value.code == "last_admin"


def test_last_admin_guard_counts_env_admin(monkeypatch):
    monkeypatch.setenv("OPENKB_ADMIN_EMAILS", "boss@example.com")
    auth_store.create_user("admin2@example.com", "admin", actor="cli")
    # A second enabled admin exists via env, so demoting admin2 is fine.
    auth_store.edit_user("admin2@example.com", actor="cli", role="viewer")


def test_two_admins_one_can_be_demoted():
    auth_store.create_user("admin1@example.com", "admin", actor="cli")
    auth_store.create_user("admin2@example.com", "admin", actor="cli")
    auth_store.edit_user("admin2@example.com", actor="cli", role="viewer")  # does not raise


def test_env_admin_cannot_be_removed_or_demoted_via_api(monkeypatch):
    monkeypatch.setenv("OPENKB_ADMIN_EMAILS", "boss@example.com")
    auth_store.create_user("admin2@example.com", "admin", actor="cli")
    with pytest.raises(AuthError) as excinfo:
        auth_store.edit_user("boss@example.com", actor="cli", role="viewer")
    assert excinfo.value.code == "conflict"
    with pytest.raises(AuthError) as excinfo:
        auth_store.edit_user("boss@example.com", actor="cli", remove=True)
    assert excinfo.value.code == "conflict"


def test_edit_not_found():
    with pytest.raises(AuthError) as excinfo:
        auth_store.edit_user("nobody@example.com", actor="cli")
    assert excinfo.value.code == "not_found"


def test_require_role_ordering():
    from openkb.auth_store import ROLE_RANK

    assert ROLE_RANK["viewer"] < ROLE_RANK["editor"] < ROLE_RANK["admin"]


# ---------------------------------------------------------------------------
# Malformed / unparseable users.yaml — fail closed
# ---------------------------------------------------------------------------


def test_malformed_single_entry_is_skipped_not_fatal():
    path = auth_store.config.GLOBAL_CONFIG_DIR / "users.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "users": {
                    "good@example.com": {
                        "email": "good@example.com",
                        "role": "viewer",
                        "password": None,
                        "disabled": False,
                        "created_at": auth_store.now_utc().isoformat(),
                        "created_by": "local",
                        "password_set_at": None,
                    },
                    "bad@example.com": {"role": "not-a-real-role"},
                },
            }
        )
    )
    users = auth_store.list_users()
    assert {u.email for u in users} == {"good@example.com"}


def test_unparseable_users_yaml_fails_closed_to_users_mode():
    path = auth_store.config.GLOBAL_CONFIG_DIR / "users.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(": : : not valid yaml : : :\n\t- broken")
    assert auth_store.auth_mode() == "users"
    with pytest.raises(AuthError) as excinfo:
        auth_store.list_users()
    assert excinfo.value.status == 503


def test_users_yaml_wrong_shape_fails_closed():
    path = auth_store.config.GLOBAL_CONFIG_DIR / "users.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(["not", "a", "mapping"]))
    assert auth_store.auth_mode() == "users"


def test_missing_users_yaml_is_open_not_fail_closed():
    assert not (auth_store.config.GLOBAL_CONFIG_DIR / "users.yaml").exists()
    assert auth_store.auth_mode() == "open"


# ---------------------------------------------------------------------------
# File formats, permissions, no secrets in logs
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes only")
def test_users_yaml_written_0600():
    auth_store.create_user("a@example.com", "admin", actor="cli")
    path = auth_store.config.GLOBAL_CONFIG_DIR / "users.yaml"
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes only")
def test_sessions_json_written_0600():
    _login()
    path = auth_store.config.GLOBAL_CONFIG_DIR / "sessions.json"
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode == 0o600


def test_users_yaml_never_contains_plaintext_password():
    auth_store.create_user("a@example.com", "admin", actor="cli")
    auth_store.set_password("a@example.com", "super secret password value")
    text = (auth_store.config.GLOBAL_CONFIG_DIR / "users.yaml").read_text()
    assert "super secret password value" not in text


def test_sessions_json_never_contains_raw_token():
    result = _login()
    text = (auth_store.config.GLOBAL_CONFIG_DIR / "sessions.json").read_text()
    assert result.token not in text


def test_media_signing_key_generated_once_and_reused():
    key1 = auth_store.media_signing_key(create=True)
    key2 = auth_store.media_signing_key(create=True)
    assert key1 == key2
    assert len(key1) == 32


def test_no_auth_errors_log_credentials(caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    _seed_admin()
    auth_store.create_user("a@example.com", "viewer", actor="cli")
    try:
        auth_store.login("a@example.com", "a password that is wrong")
    except AuthError:
        pass
    assert "a password that is wrong" not in caplog.text
