"""End-to-end RBAC tests across permissions, ownership, chat and audit."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from openkb import auth_store
from openkb.api import create_app
from openkb.auth import get_principal
from openkb.config import register_kb_alias
from openkb.permissions import ALL_PERMISSIONS, permissions_for
from openkb.state import HashRegistry

PASSWORD = "a private password for tests"
API = "/api/v1"


def _add_user(email: str, role: auth_store.Role) -> dict[str, str]:
    auth_store.create_user(email, role, actor="cli")
    token = auth_store.set_password(email, PASSWORD).token
    return {"Authorization": f"Bearer {token}"}


def _seed_doc(kb_dir: Path, name: str, owner: str | None) -> str:
    stem = Path(name).stem
    (kb_dir / "raw" / name).write_text(f"# {name}\n", encoding="utf-8")
    (kb_dir / "wiki" / "summaries" / f"{stem}.md").write_text(
        f"---\ndoc_name: {stem}\n---\nSummary\n", encoding="utf-8"
    )
    (kb_dir / "wiki" / "sources" / f"{stem}.md").write_text("Source\n", encoding="utf-8")
    file_hash = f"hash-{stem}"
    meta = {
        "name": name,
        "doc_name": stem,
        "type": "md",
        "path": f"raw/{name}",
        "raw_path": f"raw/{name}",
        "source_path": f"wiki/sources/{stem}.md",
    }
    if owner is not None:
        meta["uploaded_by"] = owner
        meta["uploaded_at"] = "2026-12-17T00:00:00+00:00"
    HashRegistry(kb_dir / ".openkb" / "hashes.json").add(file_hash, meta)
    return file_hash


@pytest.fixture
def rbac_app(auth_config, kb_dir, monkeypatch):
    register_kb_alias("demo", kb_dir)
    monkeypatch.setattr("openkb.api.load_dotenv", lambda: None)
    monkeypatch.setattr("openkb.api._mount_web_ui", lambda app: None)
    monkeypatch.setattr("openkb.cli._setup_llm_key", lambda _kb: None)
    client = TestClient(create_app())
    return client, kb_dir, "demo", auth_config


def test_every_api_route_declares_auth_and_permission_matrix(rbac_app):
    client, _, _, _ = rbac_app
    public = {
        "/api/v1/auth/status",
        "/api/v1/auth/start",
        "/api/v1/auth/set-password",
        "/api/v1/auth/login",
        "/api/v1/backup/download/{ticket}",
        "/api/v1/connectors/gdrive/oauth/callback",
        "/api/{path:path}",
    }
    session_only = {
        "/api/v1/auth/logout",
        "/api/v1/auth/me",
        "/api/v1/auth/change-password",
        "/api/v1/auth/media-token",
    }
    for route in client.app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/") or path in public:
            continue
        deps = [d.call for d in route.dependant.dependencies]
        for child in route.dependant.dependencies:
            deps.extend(c.call for c in child.dependencies)
        if path in session_only:
            assert get_principal in deps, f"{path} missing get_principal"
            continue
        assert any(getattr(d, "__module__", "") == "openkb.permissions" for d in deps), (
            f"{path} is missing require_permission(...)"
        )

    assert set(permissions_for("viewer")) == {"kb.read", "chat"}
    assert "doc.add" in permissions_for("editor")
    assert "doc.remove_any" not in permissions_for("editor")
    assert set(permissions_for("admin")) == set(ALL_PERMISSIONS)


def test_editor_can_remove_own_not_others_or_legacy_and_admin_can(rbac_app, monkeypatch):
    client, kb_dir, kb, auth_config = rbac_app
    monkeypatch.setattr("openkb.cli._refresh_schema", lambda _w: None)
    admin = _add_user("admin@example.com", "admin")
    alice = _add_user("alice@example.com", "editor")
    bob = _add_user("bob@example.com", "editor")
    viewer = _add_user("viewer@example.com", "viewer")

    _seed_doc(kb_dir, "alice.md", "alice@example.com")
    _seed_doc(kb_dir, "legacy.md", None)
    _seed_doc(kb_dir, "gdrive.md", "gdrive")

    docs = {
        d["name"]: d
        for d in client.post(f"{API}/list", json={"kb": kb}, headers=bob).json()["documents"]
    }
    assert docs["alice.md"]["uploaded_by"] == "alice@example.com"
    assert docs["alice.md"]["can_remove"] is False
    assert docs["legacy.md"]["can_remove"] is False
    assert docs["gdrive.md"]["can_remove"] is False

    alice_docs = {
        d["name"]: d
        for d in client.post(f"{API}/list", json={"kb": kb}, headers=alice).json()["documents"]
    }
    assert alice_docs["alice.md"]["can_remove"] is True

    # Bob cannot remove or recompile Alice's or legacy/gdrive docs (dry_run, JSON, or SSE).
    for payload in (
        {"kb": kb, "identifier": "alice.md"},
        {"kb": kb, "identifier": "alice.md", "dry_run": True},
        {"kb": kb, "identifier": "legacy.md"},
        {"kb": kb, "identifier": "gdrive.md"},
    ):
        denied = client.post(f"{API}/remove", json=payload, headers=bob)
        assert denied.status_code == 403
        assert denied.json()["code"] == "forbidden"
    assert (kb_dir / "raw" / "alice.md").exists()

    sse_denied = client.post(
        f"{API}/remove", json={"kb": kb, "identifier": "alice.md", "stream": True}, headers=bob
    )
    assert sse_denied.status_code == 200
    assert '"code": 403' in sse_denied.text

    # Recompile: Bob denied on Alice's doc and on all_docs; Viewer denied outright.
    assert (
        client.post(
            f"{API}/recompile", json={"kb": kb, "doc_name": "alice"}, headers=bob
        ).status_code
        == 403
    )
    assert (
        client.post(f"{API}/recompile", json={"kb": kb, "all_docs": True}, headers=bob).status_code
        == 403
    )
    assert (
        client.post(
            f"{API}/recompile",
            json={"kb": kb, "doc_name": "alice", "refresh_schema": True},
            headers=alice,
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"{API}/remove", json={"kb": kb, "identifier": "alice.md"}, headers=viewer
        ).status_code
        == 403
    )

    # Alice can remove her own document; Admin can remove legacy/gdrive documents.
    assert (
        client.post(
            f"{API}/remove", json={"kb": kb, "identifier": "alice.md"}, headers=alice
        ).status_code
        == 200
    )
    assert not (kb_dir / "raw" / "alice.md").exists()
    assert (
        client.post(
            f"{API}/remove", json={"kb": kb, "identifier": "legacy.md"}, headers=admin
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"{API}/remove", json={"kb": kb, "identifier": "gdrive.md"}, headers=admin
        ).status_code
        == 200
    )

    entries = client.get(f"{API}/admin/audit", headers=admin).json()["entries"]
    actions = [(e["action"], e["actor"], e.get("outcome")) for e in entries]
    assert ("doc.remove", "bob@example.com", "denied") in actions
    assert ("doc.remove", "alice@example.com", "ok") in actions
    assert ("doc.remove", "admin@example.com", "ok") in actions
    assert client.get(f"{API}/admin/audit", headers=bob).status_code == 403


def test_viewer_read_only_routes_and_chat_session_ownership(rbac_app, monkeypatch):
    client, kb_dir, kb, _ = rbac_app
    admin = _add_user("admin@example.com", "admin")
    alice = _add_user("alice@example.com", "editor")
    bob = _add_user("bob@example.com", "editor")
    viewer = _add_user("viewer@example.com", "viewer")

    # Viewer can read config & models & graph & list, cannot mutate anything.
    assert client.get(f"{API}/config", headers=viewer).status_code == 200
    assert client.post(f"{API}/list", json={"kb": kb}, headers=viewer).status_code == 200
    assert (
        client.post(
            f"{API}/query",
            json={"kb": kb, "question": "hi", "save": True, "stream": False},
            headers=viewer,
        ).status_code
        == 403
    )
    assert (
        client.post(f"{API}/lint", json={"kb": kb, "fix": True}, headers=viewer).status_code == 403
    )
    assert (
        client.patch(f"{API}/config", json={"default_model": "x"}, headers=viewer).status_code
        == 403
    )
    assert client.post(f"{API}/init", json={"kb": "newkb"}, headers=viewer).status_code == 403
    assert client.get(f"{API}/backup/plan", headers=viewer).status_code == 403
    assert (
        client.post(
            f"{API}/page/delete", json={"kb": kb, "path": "concepts/x"}, headers=viewer
        ).status_code
        == 403
    )

    # Chat for viewer passes read_only=True so write_file is absent.
    seen: dict[str, object] = {}

    def fake_build(kb_arg, session, *, bundle=None, read_only=False):
        seen["read_only"] = read_only
        return object()

    async def fake_events(agent, session, msg, *, run_config=None):
        session.record_turn(msg, "ok", [])
        yield {"event": "final", "data": {"answer": "ok"}}

    monkeypatch.setattr("openkb.api.build_chat_session_agent", fake_build)
    monkeypatch.setattr("openkb.api.iter_chat_turn_events", fake_events)
    monkeypatch.setattr("openkb.api_helpers.build_chat_session_agent", fake_build)
    monkeypatch.setattr("openkb.api_helpers.iter_chat_turn_events", fake_events)

    viewer_chat = client.post(
        f"{API}/chat", json={"kb": kb, "message": "hello", "stream": False}, headers=viewer
    )
    assert viewer_chat.status_code == 200
    assert seen["read_only"] is True

    # Editor A creates a chat session; Editor B cannot delete it; Admin can.
    alice_chat = client.post(
        f"{API}/chat", json={"kb": kb, "message": "hi", "stream": False}, headers=alice
    )
    sid = alice_chat.json()["session_id"]
    assert (
        client.post(
            f"{API}/chat/sessions/delete", json={"kb": kb, "session_id": sid}, headers=bob
        ).status_code
        == 403
    )
    assert (kb_dir / ".openkb" / "chats" / f"{sid}.json").exists()
    assert (
        client.post(
            f"{API}/chat/sessions/delete", json={"kb": kb, "session_id": sid}, headers=admin
        ).status_code
        == 200
    )
    assert not (kb_dir / ".openkb" / "chats" / f"{sid}.json").exists()


def test_audit_log_rotates(auth_config, monkeypatch):
    from openkb import audit

    monkeypatch.setattr(audit, "_MAX_BYTES", 900)
    for i in range(5):
        audit.record("doc.add", actor=f"user{i}@example.com", target="x" * 200, kb="k")
    lines = audit.recent(200)
    assert len(lines) == 3
    assert lines[0]["actor"] == "user4@example.com"
    assert (auth_config / "audit.log").exists()
    assert (auth_config / "audit.log.1").exists()
