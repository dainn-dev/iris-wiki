from __future__ import annotations

import pytest
from click.testing import CliRunner

from openkb import auth_store
from openkb.cli import cli

pytestmark = pytest.mark.usefixtures("auth_config")
ADMIN = "admin@example.com"
MEMBER = "member@example.com"


def _run(*args, code=0):
    result = CliRunner().invoke(cli, ["user", *args])
    assert result.exit_code == code, result.output
    return result.output


def test_manage_installation_users_without_a_kb():
    assert "No users configured" in _run("list")
    assert "Add an admin first" in _run("add", MEMBER, code=1)
    added = _run("add", " ADMIN@EXAMPLE.COM ", "--role", "admin")
    assert ADMIN in added and "Workbench" in added and "choose a password" in added
    _run("add", MEMBER)
    assert f"{MEMBER}\tviewer\tpending\tfile" in _run("list")
    assert "already exists" in _run("add", MEMBER, code=1)
    _run("role", MEMBER, "editor")
    first = auth_store.set_password(MEMBER, "one sample password")
    _run("disable", MEMBER)
    assert f"{MEMBER}\teditor\tdisabled\tfile" in _run("list")
    _run("enable", MEMBER)
    assert auth_store.resolve_session(auth_store.session_digest(first.token)) is None
    subsequent = auth_store.login(MEMBER, "one sample password")
    _run("reset-password", MEMBER)
    assert auth_store.resolve_session(auth_store.session_digest(subsequent.token)) is None
    assert f"{MEMBER}\teditor\tpending\tfile" in _run("list")
    _run("remove", MEMBER)
    assert MEMBER not in _run("list")


@pytest.mark.parametrize("args", [("disable", ADMIN), ("remove", ADMIN), ("role", ADMIN, "viewer")])
def test_cli_refuses_losing_last_admin(args):
    _run("add", ADMIN, "--role", "admin")
    assert "At least one admin" in _run(*args, code=1)


def test_cli_lists_and_counts_env_admin(monkeypatch):
    monkeypatch.setenv("OPENKB_ADMIN_EMAILS", ADMIN)
    assert f"{ADMIN}\tadmin\tpending\tenv" in _run("list")
    _run("add", MEMBER)
    assert "OPENKB_ADMIN_EMAILS" in _run("remove", ADMIN, code=1)
