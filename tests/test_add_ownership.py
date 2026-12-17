"""Regression coverage for private upload staging and add/ingestion ownership."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from openkb import audit, auth_store
from openkb.api import create_app
from openkb.cli import (
    _commit_prepared_file,
    _prepare_single_file,
    add_single_file,
    import_from_pageindex_cloud,
)
from openkb.config import register_kb_alias
from openkb.converter import (
    AddOwnershipConflict,
    check_add_ownership,
    resolve_doc_name,
    resolve_doc_name_from_key,
)
from openkb.indexer import CloudImportData
from openkb.state import HashRegistry

PASSWORD = "correct-horse-battery-staple"


def _make_user(email: str, role: auth_store.Role) -> dict[str, str]:
    auth_store.create_user(email, role, actor="cli")
    login = auth_store.set_password(email, PASSWORD)
    return {"Authorization": f"Bearer {login.token}"}


@pytest.fixture
def auth_kb_app(auth_config, kb_dir, monkeypatch):
    register_kb_alias("own-kb", kb_dir)
    monkeypatch.setattr("openkb.cli._setup_llm_key", lambda _kb: None)

    async def fake_compile(*args, **kwargs):
        return None

    monkeypatch.setattr("openkb.agent.compiler.compile_short_doc", fake_compile)
    client = TestClient(create_app())
    return client, kb_dir, "own-kb"


def _upload(
    client: TestClient, kb: str, name: str, content: bytes, headers: dict[str, str] | None = None
):
    return client.post(
        "/api/v1/add",
        data={"kb": kb, "stream": "false"},
        files=[("files", (name, content, "text/markdown"))],
        headers=headers or {},
    )


def test_viewer_forbidden_before_staging_and_allowed_on_active(auth_kb_app):
    client, kb_dir, kb = auth_kb_app
    _make_user("admin@example.com", "admin")
    viewer_headers = _make_user("viewer@example.com", "viewer")

    denied = _upload(client, kb, "note.md", b"# Viewer upload", viewer_headers)
    assert denied.status_code == 403
    assert denied.json()["code"] == "forbidden"
    assert list((kb_dir / "raw").iterdir()) == []
    assert not (kb_dir / ".openkb" / "staging").exists()

    active = client.get("/api/v1/add/active", params={"kb": kb}, headers=viewer_headers)
    assert active.status_code == 200
    assert active.json() is None
    assert client.get("/api/v1/add/active", params={"kb": kb}).status_code == 401


def test_rest_add_records_principal_utc_and_keeps_same_name_separate(auth_kb_app, monkeypatch):
    client, kb_dir, kb = auth_kb_app
    _make_user("admin@example.com", "admin")
    alice = _make_user("alice@example.com", "editor")
    bob = _make_user("bob@example.com", "editor")

    audit_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        audit,
        "record",
        lambda action, **kw: audit_calls.append(kw) if action == "doc.add" else None,
    )

    r1 = _upload(client, kb, "report.md", b"# Alice report", alice)
    r2 = _upload(client, kb, "Report.md", b"# Bob report", bob)

    assert r1.status_code == 200 and r1.json()["added_count"] == 1
    assert r2.status_code == 200 and r2.json()["added_count"] == 1
    saved_1 = Path(r1.json()["files"][0]["saved_path"])
    saved_2 = Path(r2.json()["files"][0]["saved_path"])
    assert saved_1.name == "report.md"
    assert saved_2.name.lower() == "report-1.md"
    assert saved_1.exists() and saved_2.exists()

    entries = HashRegistry(kb_dir / ".openkb" / "hashes.json").all_entries()
    assert len(entries) == 2
    by_name = {meta["raw_path"]: meta for meta in entries.values()}
    m1 = by_name[f"raw/{saved_1.name}"]
    m2 = by_name[f"raw/{saved_2.name}"]
    assert m1["uploaded_by"] == "alice@example.com"
    assert m2["uploaded_by"] == "bob@example.com"
    assert m1["doc_name"] != m2["doc_name"]
    for meta in (m1, m2):
        ts = datetime.fromisoformat(meta["uploaded_at"])
        assert ts.utcoffset() == timedelta(0)

    assert audit_calls == [
        {
            "actor": "alice@example.com",
            "target": "report.md",
            "kb": kb,
            "ip": "testclient",
            "outcome": "ok",
        },
        {
            "actor": "bob@example.com",
            "target": "Report.md",
            "kb": kb,
            "ip": "testclient",
            "outcome": "ok",
        },
    ]


def test_editor_upload_is_protected_through_remove_endpoint(auth_kb_app):
    client, kb_dir, kb = auth_kb_app
    admin = _make_user("admin@example.com", "admin")
    alice = _make_user("alice@example.com", "editor")
    bob = _make_user("bob@example.com", "editor")
    content = b"# Alice's original document"
    uploaded = _upload(client, kb, "note.md", content, alice)
    assert uploaded.status_code == 200 and uploaded.json()["added_count"] == 1
    raw = Path(uploaded.json()["files"][0]["saved_path"])
    registry = kb_dir / ".openkb" / "hashes.json"
    before = registry.read_bytes()

    response = client.post("/api/v1/list", json={"kb": kb}, headers=bob)
    assert response.status_code == 200
    (doc,) = response.json()["documents"]
    assert doc["uploaded_by"] == "alice@example.com" and doc["can_remove"] is False
    remove = {"kb": kb, "identifier": doc["name"]}
    denied = client.post("/api/v1/remove", json=remove, headers=bob)
    assert denied.status_code == 403 and denied.json()["code"] == "forbidden"
    assert raw.read_bytes() == content and registry.read_bytes() == before

    removed = client.post("/api/v1/remove", json=remove, headers=admin)
    assert removed.status_code == 200, removed.text
    assert not raw.exists() and not HashRegistry(registry).all_entries()
    entries = client.get("/api/v1/admin/audit", headers=admin).json()["entries"]
    assert {(row["actor"], row["outcome"]) for row in entries if row["action"] == "doc.remove"} == {
        ("bob@example.com", "denied"),
        ("admin@example.com", "ok"),
    }


def test_identical_foreign_content_skips_without_transferring_ownership(auth_kb_app, monkeypatch):
    client, kb_dir, kb = auth_kb_app
    _make_user("admin@example.com", "admin")
    alice = _make_user("alice@example.com", "editor")
    bob = _make_user("bob@example.com", "editor")

    audit_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        audit,
        "record",
        lambda action, **kw: audit_calls.append(kw) if action == "doc.add" else None,
    )

    first = _upload(client, kb, "shared.md", b"# Identical body", alice)
    assert first.status_code == 200 and first.json()["added_count"] == 1
    before = dict(HashRegistry(kb_dir / ".openkb" / "hashes.json").all_entries())

    second = _upload(client, kb, "shared.md", b"# Identical body", bob)
    assert second.status_code == 200
    body = second.json()
    assert body["skipped_count"] == 1
    assert body["files"][0]["status"] == "skipped"
    assert body["files"][0]["saved_path"] is None
    assert not (kb_dir / "raw" / "shared-1.md").exists()
    assert HashRegistry(kb_dir / ".openkb" / "hashes.json").all_entries() == before
    assert audit_calls[-1]["outcome"] == "ok"
    assert audit_calls[-1]["actor"] == "bob@example.com"


def test_open_mode_and_bearer_mode_use_synthetic_admins_and_can_overwrite(
    auth_config, kb_dir, monkeypatch
):
    register_kb_alias("admin-kb", kb_dir)
    monkeypatch.setattr("openkb.cli._setup_llm_key", lambda _kb: None)

    async def fake_compile(*args, **kwargs):
        return None

    monkeypatch.setattr("openkb.agent.compiler.compile_short_doc", fake_compile)
    client = TestClient(create_app())

    r_open = _upload(client, "admin-kb", "doc.md", b"# Open v1")
    assert r_open.status_code == 200 and r_open.json()["added_count"] == 1
    entries = HashRegistry(kb_dir / ".openkb" / "hashes.json").all_entries()
    only = next(iter(entries.values()))
    assert only["uploaded_by"] == "local"

    monkeypatch.setenv("OPENKB_API_TOKEN", "shared-secret")
    # Seed a foreign editor document and confirm api-token overwrites cleanly.
    registry = HashRegistry(kb_dir / ".openkb" / "hashes.json")
    old_hash = next(iter(entries))
    registry.remove_by_hash(old_hash)
    registry.add(
        "foreign-hash",
        {
            "name": "doc.md",
            "doc_name": "doc",
            "type": "md",
            "path": "raw/doc.md",
            "raw_path": "raw/doc.md",
            "source_path": "wiki/sources/doc.md",
            "uploaded_by": "alice@example.com",
        },
    )
    (kb_dir / "raw" / "doc.md").unlink()

    r_token = _upload(
        client,
        "admin-kb",
        "doc.md",
        b"# Token v2",
        {"Authorization": "Bearer shared-secret"},
    )
    assert r_token.status_code == 200 and r_token.json()["added_count"] == 1
    updated = HashRegistry(kb_dir / ".openkb" / "hashes.json").all_entries()
    assert len(updated) == 1
    assert next(iter(updated.values()))["uploaded_by"] == "api-token"


def test_ownership_conflict_is_per_file_failed_with_denied_audit(auth_kb_app, monkeypatch):
    client, kb_dir, kb = auth_kb_app
    _make_user("admin@example.com", "admin")
    _make_user("alice@example.com", "editor")
    bob = _make_user("bob@example.com", "editor")

    # Alice owns a document whose raw file is missing on disk, so _reserve_upload_path picks doc.md,
    # while the registry still holds doc_name="doc" and source_path="wiki/sources/doc.md".
    registry = HashRegistry(kb_dir / ".openkb" / "hashes.json")
    registry.add(
        "alice-hash",
        {
            "name": "doc.md",
            "doc_name": "doc",
            "type": "md",
            "path": "raw/doc.md",
            "raw_path": "raw/doc.md",
            "source_path": "wiki/sources/doc.md",
            "uploaded_by": "alice@example.com",
        },
    )
    audit_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        audit,
        "record",
        lambda action, **kw: audit_calls.append(kw) if action == "doc.add" else None,
    )

    resp = client.post(
        "/api/v1/add",
        data={"kb": kb, "stream": "false"},
        files=[
            ("files", ("doc.md", b"# Bob conflict", "text/markdown")),
            ("files", ("clean.md", b"# Bob clean", "text/markdown")),
        ],
        headers=bob,
    )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["added_count"] == 1
    assert payload["failed_count"] == 1
    by_orig = {item["original_name"]: item for item in payload["files"]}
    assert by_orig["doc.md"]["status"] == "failed"
    assert "do not own" in by_orig["doc.md"]["message"]
    assert by_orig["clean.md"]["status"] == "added"
    assert "alice-hash" in HashRegistry(kb_dir / ".openkb" / "hashes.json").all_entries()
    staging_root = kb_dir / ".openkb" / "staging"
    assert not staging_root.exists() or list(staging_root.iterdir()) == []

    by_target = {call["target"]: call for call in audit_calls}
    assert by_target["doc.md"]["outcome"] == "denied"
    assert by_target["clean.md"]["outcome"] == "ok"


def test_admin_can_overwrite_foreign_doc(auth_kb_app):
    client, kb_dir, kb = auth_kb_app
    admin = _make_user("admin@example.com", "admin")
    registry = HashRegistry(kb_dir / ".openkb" / "hashes.json")
    registry.add(
        "alice-hash",
        {
            "name": "doc.md",
            "doc_name": "doc",
            "type": "md",
            "path": "raw/doc.md",
            "raw_path": "raw/doc.md",
            "source_path": "wiki/sources/doc.md",
            "uploaded_by": "alice@example.com",
        },
    )

    resp = _upload(client, kb, "doc.md", b"# Admin replacement", admin)
    assert resp.status_code == 200 and resp.json()["added_count"] == 1
    entries = HashRegistry(kb_dir / ".openkb" / "hashes.json").all_entries()
    assert "alice-hash" not in entries
    assert next(iter(entries.values()))["uploaded_by"] == "admin@example.com"


def test_check_add_ownership_and_suffix_probe_cover_case_legacy_and_paths(kb_dir):
    registry = HashRegistry(kb_dir / ".openkb" / "hashes.json")
    registry.add(
        "h1",
        {
            "name": "Legacy.md",
            "type": "md",
            "uploaded_by": "alice@example.com",
        },
    )

    # Legacy missing-doc_name entry blocks non-owner by stem/filename and case-fold.
    with pytest.raises(AddOwnershipConflict):
        check_add_ownership(
            registry, kb_dir, kb_dir / "raw" / "legacy.md", "legacy", "bob@example.com"
        )

    # Deterministic suffix probe avoids already-claimed suffix when picking a new doc_name.
    first_suffix = resolve_doc_name_from_key("legacy", "raw/legacy-1.md", registry)
    assert first_suffix != "legacy"
    registry.add(
        "h2",
        {
            "name": "other.md",
            "doc_name": first_suffix.upper(),
            "type": "md",
            "path": "raw/other.md",
            "uploaded_by": "alice@example.com",
        },
    )
    second_suffix = resolve_doc_name_from_key("legacy", "raw/legacy-1.md", registry)
    assert second_suffix == f"{first_suffix}-1"

    # Explicit path/raw_path/source_path foreign ownership blocks even under a fresh doc_name.
    registry.add(
        "h3",
        {
            "name": "orig.md",
            "doc_name": "orig",
            "type": "md",
            "path": "raw/taken.md",
            "raw_path": "raw/taken.md",
            "source_path": "wiki/sources/orig.md",
            "uploaded_by": "alice@example.com",
        },
    )
    with pytest.raises(AddOwnershipConflict):
        check_add_ownership(
            registry, kb_dir, kb_dir / "raw" / "TAKEN.md", "fresh-name", "bob@example.com"
        )
    # Same owner is permitted.
    check_add_ownership(registry, kb_dir, kb_dir / "raw" / "taken.md", "orig", "alice@example.com")
    # Normal resolve_doc_name preserves existing path owner's doc_name.
    resolved = resolve_doc_name(kb_dir / "raw" / "taken.md", kb_dir, registry, persist_legacy=False)
    assert resolved == "orig"


def test_under_lock_recheck_catches_race_before_publish(kb_dir, monkeypatch):
    monkeypatch.setattr("openkb.cli._setup_llm_key", lambda _kb: None)

    async def fake_compile(*args, **kwargs):
        return None

    monkeypatch.setattr("openkb.agent.compiler.compile_short_doc", fake_compile)

    staged = kb_dir / ".openkb" / "staging" / "upload-test"
    staged.mkdir(parents=True)
    src = staged / "race.md"
    src.write_text("# Bob race", encoding="utf-8")
    upload_path = kb_dir / "raw" / "race.md"

    prep_stage = kb_dir / ".openkb" / "staging" / "add-race"
    prep_stage.mkdir(parents=True)
    prepared = _prepare_single_file(
        src,
        kb_dir,
        prep_stage,
        upload_path=upload_path,
        restrict_owner="bob@example.com",
    )
    assert not isinstance(prepared, Exception)
    assert prepared.conversion.doc_name == "race"

    # Between prepare and commit, Alice registers the same path/doc_name under the lock.
    HashRegistry(kb_dir / ".openkb" / "hashes.json").add(
        "alice-race",
        {
            "name": "race.md",
            "doc_name": "race",
            "type": "md",
            "path": "raw/race.md",
            "raw_path": "raw/race.md",
            "source_path": "wiki/sources/race.md",
            "uploaded_by": "alice@example.com",
        },
    )

    outcome = _commit_prepared_file(
        upload_path,
        kb_dir,
        prep_stage,
        prepared,
        threading.Event(),
        is_upload=True,
        uploaded_by="bob@example.com",
        restrict_owner="bob@example.com",
    )
    assert getattr(outcome, "denied", False) is True
    assert not upload_path.exists()
    assert "alice-race" in HashRegistry(kb_dir / ".openkb" / "hashes.json").all_entries()


def test_trusted_ingestion_labels_cli_watcher_gdrive_cloud(kb_dir, monkeypatch):
    monkeypatch.setattr("openkb.cli._setup_llm_key", lambda _kb: None)

    async def fake_compile(*args, **kwargs):
        return None

    monkeypatch.setattr("openkb.agent.compiler.compile_short_doc", fake_compile)
    monkeypatch.setattr("openkb.cli.compile_long_doc", fake_compile)

    cli_doc = kb_dir / "cli.md"
    cli_doc.write_text("# CLI", encoding="utf-8")
    assert add_single_file(cli_doc, kb_dir) == "added"

    watch_doc = kb_dir / "raw" / "watch.md"
    watch_doc.write_text("# Watcher", encoding="utf-8")
    assert add_single_file(watch_doc, kb_dir, uploaded_by="watcher") == "added"

    drive_doc = kb_dir / "raw" / "drive.md"
    drive_doc.write_text("# Drive", encoding="utf-8")
    from openkb.connectors.sync_service import _default_add

    assert _default_add(drive_doc, kb_dir).status == "added"

    cloud_data = CloudImportData(
        doc_id="cloud-123",
        doc_name="cloud-doc",
        cloud_name="cloud-doc.pdf",
        description="desc",
        tree={"title": "T", "node_id": "n1", "start_index": 1, "end_index": 1},
        all_pages=[{"page_num": 1, "markdown": "hello"}],
    )
    with patch("openkb.cli.prepare_cloud_import", return_value=cloud_data):
        assert import_from_pageindex_cloud("cloud-123", kb_dir) == "added"

    by_name = {
        meta["name"]: meta["uploaded_by"]
        for meta in HashRegistry(kb_dir / ".openkb" / "hashes.json").all_entries().values()
    }
    assert by_name == {
        "cli.md": "cli",
        "watch.md": "watcher",
        "drive.md": "gdrive",
        "cloud-doc.pdf": "cloud",
    }
