from __future__ import annotations

import errno
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient

from openkb import api_backup_router, backup_service, config
from openkb.api import create_app
from openkb.backup import create_backup, read_manifest
from openkb.backup_bundle import create_full_backup
from openkb.connectors import store, sync_service

AUTH = {"Authorization": "Bearer test-api-token"}
PASSWORD = "backup-api-test-passphrase"
SECRET = "credential-not-for-an-api-response"


@pytest.fixture
def machine(tmp_path, monkeypatch):
    def switch(name):
        base = tmp_path / name
        home = base / "home"
        home.mkdir(parents=True)
        monkeypatch.chdir(base)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setenv("OPENKB_API_TOKEN", "test-api-token")
        monkeypatch.setenv("OPENKB_KB_ROOT", str(base / "kbs"))
        monkeypatch.delenv("OPENKB_DIR", raising=False)
        monkeypatch.delenv("OPENKB_MAX_RESTORE_BYTES", raising=False)
        monkeypatch.delenv("OPENKB_MAX_RESTORE_UNCOMPRESSED_BYTES", raising=False)
        cfg = home / ".config" / "openkb"
        monkeypatch.setattr(config, "GLOBAL_CONFIG_DIR", cfg)
        monkeypatch.setattr(config, "GLOBAL_CONFIG_PATH", cfg / "global.yaml")
        return base

    switch("source")
    return switch


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _kb(name="alpha"):
    path = config.kb_root_dir() / name
    (path / ".openkb").mkdir(parents=True)
    _write(path / "wiki/index.md", "# Wiki")
    return path


def _client():
    return TestClient(create_app())


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _error(response, status, code):
    assert response.status_code == status, response.text
    assert set(response.json()) == {"detail", "code"}
    assert isinstance(response.json()["detail"], str)
    assert response.json()["code"] == code


def _upload(client, path, filename=None):
    with path.open("rb") as archive:
        return client.post(
            "/api/v1/restore/upload", headers=AUTH, files={"file": (filename or path.name, archive)}
        )


def _apply(client, upload, **kwargs):
    return client.post(
        "/api/v1/restore", headers=AUTH, json={"upload_id": upload["upload_id"], **kwargs}
    )


def test_plan_and_partial_backup(machine):
    kb = _kb()
    _write(kb / ".env", f"OPENAI_API_KEY={SECRET}")
    _kb("beta")
    _write(config.GLOBAL_CONFIG_DIR / ".env", f"OPENAI_API_KEY={SECRET}")
    missing = config.kb_root_dir() / "missing"
    config.register_kb_alias("missing", missing)
    with _client() as client:
        one = _ok(client.get("/api/v1/backup/plan?kb=alpha", headers=AUTH))
        assert one == {
            "scope": "kb",
            "kbs": [{"name": "alpha", "path": str(kb), "has_secrets": True, "issue": None}],
            "global_has_secrets": True,
            "needs_passphrase": True,
        }
        all_kbs = _ok(client.get("/api/v1/backup/plan", headers=AUTH))
        assert all_kbs["scope"] == "all" and all_kbs["needs_passphrase"] is True
        assert [row["name"] for row in all_kbs["kbs"]] == ["alpha", "beta", "missing"]
        assert all_kbs["kbs"][2]["issue"] == "directory is missing"
        assert SECRET not in str(one) + str(all_kbs)
        assert not _ok(client.get("/api/v1/backup/plan?kb=beta", headers=AUTH))["needs_passphrase"]
        _error(client.get("/api/v1/backup/plan?kb=missing", headers=AUTH), 404, "not_found")
        _error(client.post("/api/v1/backup", headers=AUTH, json={}), 400, "partial_required")
        bundle = _ok(
            client.post(
                "/api/v1/backup",
                headers=AUTH,
                json={"allow_partial": True, "include_secrets": False},
            )
        )
        assert bundle["kind"] == "bundle" and bundle["kbs"] == ["alpha", "beta"]
        assert re.fullmatch(r"openkb-full-\d{8}-\d{6}\.okb\.zip", bundle["filename"])
        assert {item["name"] for item in bundle["skipped"]} == {"missing", "alpha", None}
        assert client.get(f"/api/v1/backup/download/{bundle['ticket']}").status_code == 200


def test_download_round_trip_and_bearer_contract(machine, tmp_path):
    _kb()
    with _client() as client:
        for method, url, kwargs in [
            ("GET", "/api/v1/backup/plan", {}),
            ("POST", "/api/v1/backup", {"json": {}}),
            ("POST", "/api/v1/restore/upload", {"files": {"file": ("backup.zip", b"zip")}}),
            ("POST", "/api/v1/restore", {"json": {"upload_id": "missing"}}),
            ("DELETE", "/api/v1/restore/upload/missing", {}),
        ]:
            _error(client.request(method, url, **kwargs), 401, "error")
        result = _ok(client.post("/api/v1/backup", headers=AUTH, json={"kb": "alpha"}))
        assert re.fullmatch(r"alpha-\d{8}-\d{6}\.okb\.zip", result["filename"])
        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", result["ticket"])
        assert result["expires_in"] == 600
        assert result["kind"] == "kb" and result["kbs"] == ["alpha"]
        directory = backup_service.transfers_dir()
        assert len(list(directory.iterdir())) == 1
        url = f"/api/v1/backup/download/{result['ticket']}"
        response = client.get(url)
        assert response.status_code == 200
        assert (
            response.headers["content-disposition"]
            == f'attachment; filename="{result["filename"]}"'
        )
        assert response.headers["cache-control"] == "no-store"
        assert len(response.content) == result["size"]
        archive = tmp_path / "download.zip"
        archive.write_bytes(response.content)
        assert read_manifest(archive)["kb_name"] == "alpha"
        assert not list(directory.iterdir())
        _error(client.get(url), 404, "not_found")
        _error(client.get("/api/v1/backup/download/unknown"), 404, "not_found")
        _error(client.get("/api/v1/backup/download/%C3%A9"), 404, "not_found")
        # The unknown-route catch-all has a different 404 body.
        assert client.get("/api/v1/made-up").json() == {"detail": "Not found"}


def test_expiry_and_startup_sweep(machine, monkeypatch):
    _kb()
    stale = backup_service.transfers_dir() / "openkb-transfer-abandoned"
    _write(stale / "archive.zip", "partial")
    old = time.time() - 2000
    os.utime(stale, (old, old))
    with _client() as client:
        assert not stale.exists()
        monkeypatch.setattr(backup_service, "TICKET_TTL_SECONDS", -1)
        backup = _ok(client.post("/api/v1/backup", headers=AUTH, json={"kb": "alpha"}))
        _error(client.get(f"/api/v1/backup/download/{backup['ticket']}"), 404, "not_found")
        archive = Path.cwd() / "staged.zip"
        create_backup(config.kb_root_dir() / "alpha", archive)
        monkeypatch.setattr(backup_service, "UPLOAD_TTL_SECONDS", -1)
        upload = _ok(_upload(client, archive))
        _error(_apply(client, upload), 404, "not_found")
        assert not list(backup_service.transfers_dir().iterdir())


def test_single_restore_conflict_listing_and_cancel(machine, tmp_path):
    kb = _kb()
    archive = tmp_path / "source.zip"
    create_backup(kb, archive)
    with _client() as client:
        upload = _ok(_upload(client, archive, "../display.zip"))
        assert upload["filename"] == "display.zip" and upload["size"] == archive.stat().st_size
        assert upload["kind"] == "kb" and upload["global"] is None and upload["expires_in"] == 1800
        assert (
            upload["created_at"]
            and upload["openkb_version"]
            and upload["source_platform"] == os.name
        )
        assert upload["kbs"][0] == {
            "name": "alpha",
            "source_path": str(kb),
            "includes_secrets": False,
            "conflict": "name is already taken",
        }
        _error(_apply(client, upload, skip_existing=True), 400, "error")
        _error(_apply(client, upload), 400, "conflict")
        result = _ok(_apply(client, upload, name="restored"))
        target = config.kb_root_dir() / "restored"
        assert set(result) == {"kind", "restored", "skipped", "global", "warnings"}
        assert result["global"] is None and result["restored"][0]["path"] == str(target)
        assert (target / "wiki/index.md").read_text(encoding="utf-8") == "# Wiki"
        listed = _ok(client.get("/api/v1/kbs", headers=AUTH))
        assert {item["name"] for item in listed["knowledge_bases"]} == {"alpha", "restored"}
        _error(_apply(client, upload), 404, "not_found")
        upload = _ok(_upload(client, archive))
        url = f"/api/v1/restore/upload/{upload['upload_id']}"
        assert _ok(client.delete(url, headers=AUTH)) == {"deleted": True}
        _error(client.delete(url, headers=AUTH), 404, "not_found")
        assert not list(backup_service.transfers_dir().iterdir())


def test_credentials_retry_skip_and_resume(machine, monkeypatch, caplog, tmp_path):
    kb = _kb()
    _write(kb / ".env", f"GOOGLE_DRIVE_REFRESH_TOKEN={SECRET}\n")
    store.save_state(kb, store.GdriveState(enabled=True, auth_mode="oauth", folder_id="folder"))
    starts = []

    def start(self, name, path, *, persist_enabled):
        assert not persist_enabled
        starts.append((name, path))

    monkeypatch.setattr(sync_service.GDriveSyncRegistry, "start", start)
    with _client() as client:
        responses = []
        responses.append(client.post("/api/v1/backup", headers=AUTH, json={"kb": "alpha"}))
        _error(responses[-1], 400, "passphrase_required")
        responses.append(
            client.post(
                "/api/v1/backup",
                headers=AUTH,
                json={"kb": "alpha", "passphrase": {"private": PASSWORD}},
            )
        )
        _error(responses[-1], 400, "error")
        responses.append(
            client.post(
                "/api/v1/backup", headers=AUTH, json={"kb": "alpha", "passphrase": PASSWORD}
            )
        )
        backup = _ok(responses[-1])
        assert backup["includes_secrets"]
        response = client.get(f"/api/v1/backup/download/{backup['ticket']}")
        assert response.status_code == 200
        archive = tmp_path / "encrypted.zip"
        archive.write_bytes(response.content)
        with ZipFile(archive) as zf:
            assert all(SECRET.encode() not in zf.read(member) for member in zf.namelist())
    machine("destination")
    with _client() as client:
        starts.clear()
        responses.append(_upload(client, archive))
        upload = _ok(responses[-1])
        responses.append(_apply(client, upload))
        _error(responses[-1], 400, "passphrase_required")
        responses.append(_apply(client, upload, passphrase="wrong-phrase"))
        _error(responses[-1], 400, "passphrase_invalid")
        responses.append(_apply(client, upload, passphrase=PASSWORD))
        restored = _ok(responses[-1])["restored"][0]
        assert restored["includes_secrets"] and starts == [("alpha", Path(restored["path"]))]
        assert store.get_refresh_token(Path(restored["path"])) == SECRET
        upload = _ok(_upload(client, archive))
        responses.append(_apply(client, upload, name="without", skip_secrets=True))
        restored = _ok(responses[-1])["restored"][0]
        assert not restored["includes_secrets"] and not (Path(restored["path"]) / ".env").exists()
        assert len(starts) == 1 and not store.load_state(Path(restored["path"])).enabled
        for value in (SECRET, PASSWORD, "wrong-phrase"):
            assert value not in caplog.text and all(value not in r.text for r in responses)


@pytest.mark.parametrize("overwrite", [False, True])
def test_bundle_inspection_and_restore(machine, tmp_path, overwrite):
    alpha, beta = _kb(), _kb("beta")
    config.save_global_config({"model": "source-model", "language": "vi"})
    _write(config.GLOBAL_CONFIG_DIR / ".env", f"OPENAI_API_KEY={SECRET}")
    _write(Path.home() / ".openkb/skills/writer/SKILL.md", "source")
    _write(Path.home() / ".openkb/skills/notes", "loose skill entry")
    archive = tmp_path / "bundle.zip"
    create_full_backup(archive, passphrase=PASSWORD)
    machine("destination")
    _kb()
    config.save_global_config({"model": "local-model"})
    _write(config.GLOBAL_CONFIG_DIR / ".env", "OPENAI_API_KEY=local-secret\n")
    _write(Path.home() / ".openkb/skills/writer/SKILL.md", "local")
    with _client() as client:
        upload = _ok(_upload(client, archive))
        assert upload["kind"] == "bundle" and upload["includes_secrets"]
        assert upload["global"] == {
            "settings_keys": ["language", "model"],
            "has_env": True,
            "has_users": False,
            "skills": ["notes", "writer"],
        }
        assert [item["source_path"] for item in upload["kbs"]] == [str(alpha), str(beta)]
        assert upload["kbs"][0]["conflict"] and upload["kbs"][1]["conflict"] is None
        _error(_apply(client, upload, name="invalid"), 400, "error")
        _error(_apply(client, upload, passphrase=PASSWORD), 400, "conflict")
        result = _ok(
            _apply(
                client, upload, passphrase=PASSWORD, skip_existing=True, overwrite_global=overwrite
            )
        )
        assert result["kind"] == "bundle" and [item["name"] for item in result["restored"]] == [
            "beta"
        ]
        assert [item["name"] for item in result["skipped"]] == ["alpha"]
        assert result["global"] == {
            "users_applied": False,
            "settings_applied": ["language", "model"] if overwrite else ["language"],
            "settings_kept": [] if overwrite else ["model"],
            "env_keys_applied": ["OPENAI_API_KEY"] if overwrite else [],
            "env_keys_kept": [] if overwrite else ["OPENAI_API_KEY"],
            "skills_applied": ["notes", "writer"] if overwrite else ["notes"],
            "skills_kept": [] if overwrite else ["writer"],
        }
        assert SECRET not in str(result) + str(upload) and "local-secret" not in str(result)
        assert config.load_global_config()["model"] == (
            "source-model" if overwrite else "local-model"
        )


def test_invalid_archive_and_streaming_size_limits(machine, monkeypatch, tmp_path):
    kb = _kb()
    archive = tmp_path / "kb.zip"
    create_backup(kb, archive)
    with _client() as client:
        _error(
            client.post(
                "/api/v1/restore/upload", headers=AUTH, files={"file": ("bad.zip", b"not zip")}
            ),
            400,
            "invalid_archive",
        )
        monkeypatch.setenv("OPENKB_MAX_RESTORE_BYTES", "10")
        _error(_upload(client, archive), 413, "too_large")
        _error(
            client.post(
                "/api/v1/restore/upload", headers=AUTH, files={"other": ("bad.zip", b"bad")}
            ),
            400,
            "error",
        )
        assert not list(backup_service.transfers_dir().iterdir())
        monkeypatch.delenv("OPENKB_MAX_RESTORE_BYTES")
        upload = _ok(_upload(client, archive))
        monkeypatch.setenv("OPENKB_MAX_RESTORE_UNCOMPRESSED_BYTES", "1")
        _error(_apply(client, upload, name="restored"), 413, "too_large")
        monkeypatch.delenv("OPENKB_MAX_RESTORE_UNCOMPRESSED_BYTES")
        assert _ok(_apply(client, upload, name="restored"))["restored"][0]["name"] == "restored"


@pytest.mark.parametrize("bundle", [False, True])
@pytest.mark.parametrize("fail", [False, True])
def test_pauses_drive_and_uploads_even_on_error(machine, monkeypatch, caplog, bundle, fail):
    paths = [_kb(), _kb("beta")] if bundle else [_kb()]
    events = []
    active = {paths[0]}
    store.save_state(paths[0], store.GdriveState(enabled=True))

    class FakeDrive:
        @contextmanager
        def pause_for_backup(self, path):
            events.append(("pause", path))
            was_active = path in active
            active.discard(path)
            try:
                yield
            finally:
                if was_active:
                    active.add(path)
                events.append(("resume", path))

    with _client() as client:
        client.app.state.gdrive_registry = FakeDrive()
        uploads = client.app.state.upload_registry
        attr = "create_full_backup" if bundle else "create_backup"
        create = getattr(api_backup_router, attr)

        def build(*args, **kwargs):
            assert not active and uploads._blocked == set(paths)
            assert store.load_state(paths[0]).enabled
            if fail:
                raise OSError(errno.ENOSPC, SECRET)
            return create(*args, **kwargs)

        monkeypatch.setattr(api_backup_router, attr, build)
        response = client.post(
            "/api/v1/backup", headers=AUTH, json={"kb": None if bundle else "alpha"}
        )
        if fail:
            _error(response, 500, "error")
            assert "disk space" in response.json()["detail"]
            assert not list(backup_service.transfers_dir().iterdir())
        else:
            assert (
                client.get(f"/api/v1/backup/download/{_ok(response)['ticket']}").status_code == 200
            )
        assert events == [("pause", path) for path in paths] + [
            ("resume", path) for path in reversed(paths)
        ]
        assert (
            active == {paths[0]}
            and uploads._blocked == set()
            and store.load_state(paths[0]).enabled
        )
        assert SECRET not in response.text + caplog.text


def test_busy_and_manual_sync_drained(machine, monkeypatch):
    kb = _kb()
    entered, release, started = (threading.Event() for _ in range(3))
    original = api_backup_router.create_backup

    def sync(path, **kwargs):
        started.set()
        assert release.wait(8)
        _write(path / "raw/doc.txt", "finished manual sync")
        return {"added": 1}

    def build(*args, **kwargs):
        assert (kb / "raw/doc.txt").is_file()
        return original(*args, **kwargs)

    monkeypatch.setattr(sync_service, "sync_once", sync)
    monkeypatch.setattr(api_backup_router, "create_backup", build)
    pause = sync_service.GDriveSyncRegistry.pause_for_backup

    @contextmanager
    def mark_entered(self, path):
        entered.set()
        with pause(self, path):
            yield

    monkeypatch.setattr(sync_service.GDriveSyncRegistry, "pause_for_backup", mark_entered)
    with _client() as client, ThreadPoolExecutor() as pool:
        drive = client.app.state.gdrive_registry
        manual = pool.submit(drive.sync_now, "different-alias", kb)
        assert started.wait(5)
        backup = pool.submit(client.post, "/api/v1/backup", headers=AUTH, json={"kb": "alpha"})
        try:
            assert entered.wait(5)
            assert not backup.done()
            _error(client.post("/api/v1/backup", headers=AUTH, json={"kb": "alpha"}), 409, "busy")
            _error(
                client.post("/api/v1/restore", headers=AUTH, json={"upload_id": "unused"}),
                409,
                "busy",
            )
        finally:
            release.set()
        assert manual.result(timeout=5)["added"] == 1
        result = _ok(backup.result(timeout=5))
        assert client.get(f"/api/v1/backup/download/{result['ticket']}").status_code == 200
