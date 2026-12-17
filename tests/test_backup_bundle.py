from __future__ import annotations

import hashlib
import json
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile

import pytest
import yaml
from click.testing import CliRunner
from dotenv import dotenv_values

from openkb import backup_bundle as bundle
from openkb import config
from openkb.backup import BackupError, BackupPassphraseRequired, create_backup, verify_backup
from openkb.cli import cli

PASSWORD = "bundle-test-passphrase"
KB_SECRET = b"kb-test-secret-never-plaintext"
GLOBAL_SECRET = b"global-test-secret-never-plaintext"


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _make_kb(path: Path) -> Path:
    (path / ".openkb").mkdir(parents=True)
    _write(path / "wiki" / "index.md", b"# Index\n")
    return path


@pytest.fixture(autouse=True)
def machine(tmp_path, monkeypatch):
    def switch(name: str) -> Path:
        base = tmp_path / name
        home = base / "home"
        home.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))  # pathlib on Windows
        monkeypatch.delenv("OPENKB_DIR", raising=False)
        monkeypatch.delenv("OPENKB_ADMIN_EMAILS", raising=False)
        monkeypatch.delenv("OPENKB_API_TOKEN", raising=False)
        monkeypatch.delenv("OPENKB_KB_ROOT", raising=False)
        cfg = home / ".config" / "openkb"
        monkeypatch.setattr(config, "GLOBAL_CONFIG_DIR", cfg)
        monkeypatch.setattr(config, "GLOBAL_CONFIG_PATH", cfg / "global.yaml")
        monkeypatch.chdir(base)
        return base

    switch("source")
    return switch


@pytest.fixture
def installation():
    root = Path.cwd() / "source-root"
    alpha = _make_kb(root / "alpha")
    beta = _make_kb(Path.cwd() / "off-root" / "actual-dir")
    config.register_kb_alias("beta", beta)
    settings = config.load_global_config()
    settings.update(
        kb_root=str(root),
        default_kb=str(alpha),
        model="gateway-model",
        language="vi",
        custom_models=[{"display_name": "Test", "requested_model": "gateway-model"}],
    )
    config.save_global_config(settings)
    _write(beta / ".env", b"LLM_API_KEY=" + KB_SECRET + b"\n")
    _write(
        config.GLOBAL_CONFIG_DIR / ".env",
        b"# keep on clean restore\nLLM_API_KEY="
        + GLOBAL_SECRET
        + b"\nOPENAI_API_BASE=https://example.invalid\n",
    )
    home = Path.home()
    _write(home / ".openkb/skills/writer/SKILL.md", b"source skill")
    _write(home / ".openkb/skills/writer/references/example", b"supporting file")
    (home / ".openkb/skills/writer/empty").mkdir()
    _write(home / ".openkb/skills/.notes", b"loose file")
    _write(home / ".claude/skills/foreign/SKILL.md", b"not OpenKB state")
    return alpha, beta


@pytest.fixture
def archive(tmp_path, installation):
    path = tmp_path / "installation.okb.zip"
    bundle.create_full_backup(path, passphrase=PASSWORD)
    return path


def test_round_trip(machine, installation, archive, tmp_path):
    alpha, beta = installation
    source_env = dotenv_values(config.GLOBAL_CONFIG_DIR / ".env")
    assert bundle.list_backup_kbs() == [("alpha", alpha), ("beta", beta)]
    info = bundle.read_backup_info(archive)
    assert info["kind"] == "bundle"
    manifest = info["manifest"]
    assert bundle.verify_full_backup(archive, passphrase=PASSWORD) == manifest
    assert manifest["default_kb"] == "alpha"
    assert manifest["kb_root"] == str(alpha.parent)
    assert manifest["kbs"][1]["source_path"] == str(beta)
    raw = archive.read_bytes()
    assert KB_SECRET not in raw and GLOBAL_SECRET not in raw
    with ZipFile(archive) as zf:
        assert all(info.compress_type == ZIP_STORED for info in zf.infolist())
        settings = yaml.safe_load(zf.read("global/global.yaml"))
        assert {"kb_root", "default_kb", "known_kbs", "kb_aliases"}.isdisjoint(settings)
        assert "global/.env" not in zf.namelist()
        assert all("foreign" not in name for name in zf.namelist())
        nested = _write(tmp_path / "beta.okb.zip", zf.read("kbs/beta.okb.zip"))
    assert verify_backup(nested, passphrase=PASSWORD)["kb_name"] == "beta"
    assert bundle.read_backup_info(nested)["kind"] == "kb"

    machine("destination")
    result = bundle.restore_full_backup(archive, passphrase=PASSWORD)
    root = config.kb_root_dir()
    assert [(kb.name, kb.kb_dir) for kb in result.restored_kbs] == [
        ("alpha", root / "alpha"),
        ("beta", root / "beta"),
    ]
    assert not result.skipped_kbs
    assert any("off-root" in warning and str(beta) in warning for warning in result.warnings)
    target = config.load_global_config()
    assert target["default_kb"] == str(root / "alpha")  # alpha restored before beta
    assert "kb_root" not in target
    assert target["kb_aliases"] == {"alpha": str(root / "alpha"), "beta": str(root / "beta")}
    assert set(target["known_kbs"]) == {str(root / "alpha"), str(root / "beta")}
    assert target["model"] == "gateway-model" and target["language"] == "vi"
    assert target["custom_models"] == settings["custom_models"]
    assert KB_SECRET in (root / "beta/.env").read_bytes()
    assert dotenv_values(config.GLOBAL_CONFIG_DIR / ".env") == source_env
    skills = Path.home() / ".openkb/skills"
    assert (skills / "writer/empty").is_dir()
    assert (skills / "writer/references/example").read_bytes() == b"supporting file"
    assert (skills / ".notes").read_bytes() == b"loose file"


def test_ghost_and_unreadable_kbs_reported(tmp_path, monkeypatch, machine):
    good = _make_kb(config.kb_root_dir() / "good")
    unreadable = _make_kb(tmp_path / "unreadable")
    config.register_kb_alias("unreadable", unreadable)
    config.register_kb_alias("ghost", tmp_path / "missing")
    # A second ghost whose basename happens to collide with the root child "good":
    # registered_kbs()/the UI hide it, but it must still be reported, not dropped.
    config.register_kb_alias("good", tmp_path / "good")
    original = Path.iterdir

    def denied(path):
        if path == unreadable:
            raise PermissionError("denied")
        return original(path)

    monkeypatch.setattr(Path, "iterdir", denied)
    path = tmp_path / "backup.zip"
    with pytest.raises(BackupError, match="allow-partial") as exc:
        bundle.create_full_backup(path)
    assert all(name in str(exc.value) for name in ("ghost", "unreadable"))
    assert str(tmp_path / "good") in str(exc.value)
    assert not path.exists()
    manifest = bundle.create_full_backup(path, allow_partial=True)
    assert [kb["source_path"] for kb in manifest["kbs"]] == [str(good)]
    skipped_paths = {record["path"] for record in manifest["skipped"]}
    assert skipped_paths == {str(tmp_path / "missing"), str(unreadable), str(tmp_path / "good")}
    machine("destination")
    restored = bundle.restore_full_backup(path)
    assert restored.skipped_kbs == manifest["skipped"]
    assert [kb.name for kb in restored.restored_kbs] == ["good"]


def test_conflict_preflight_and_skip_existing(machine, archive):
    machine("destination")
    alpha = _make_kb(config.kb_root_dir() / "alpha")
    marker = _write(alpha / "marker", b"existing data")
    config.register_kb_alias("beta", Path.cwd() / "stale")
    before = config.GLOBAL_CONFIG_PATH.read_bytes()
    root = Path.cwd() / "custom-root"
    with pytest.raises(BackupError, match="conflicts") as exc:
        bundle.restore_full_backup(archive, root=root, passphrase=PASSWORD)
    assert "'alpha'" in str(exc.value) and "'beta'" in str(exc.value)
    assert not root.exists() and marker.read_bytes() == b"existing data"
    assert config.GLOBAL_CONFIG_PATH.read_bytes() == before
    assert not (config.GLOBAL_CONFIG_DIR / ".env").exists()
    assert not (Path.home() / ".openkb").exists()

    config.save_global_config({"default_kb": str(alpha)})
    result = bundle.restore_full_backup(archive, root=root, passphrase=PASSWORD, skip_existing=True)
    assert [kb.name for kb in result.restored_kbs] == ["beta"]
    assert config.resolve_kb_alias("beta") == root / "beta"
    assert [kb["name"] for kb in result.skipped_kbs] == ["alpha"]
    assert not (root / "alpha").exists()
    assert config.load_global_config()["default_kb"] == str(alpha)


@pytest.mark.parametrize("overwrite", [False, True])
def test_global_merge(machine, archive, overwrite):
    base = machine("destination")
    root = base / "destination-root"
    config.save_global_config({"kb_root": str(root), "model": "target-model", "unrelated": 42})
    env = _write(
        config.GLOBAL_CONFIG_DIR / ".env", b"export LLM_API_KEY=target-key\nOTHER=target\n"
    )
    skill = _write(Path.home() / ".openkb/skills/writer/SKILL.md", b"target skill")
    obsolete = _write(skill.parent / "target-only", b"target file")
    result = bundle.restore_full_backup(archive, passphrase=PASSWORD, overwrite_global=overwrite)
    assert config.kb_root_dir() == root
    settings = config.load_global_config()
    assert settings["language"] == "vi" and settings["unrelated"] == 42
    values = dotenv_values(env)
    assert values["OTHER"] == "target" and values["OPENAI_API_BASE"] == "https://example.invalid"
    assert settings["model"] == ("gateway-model" if overwrite else "target-model")
    assert values["LLM_API_KEY"] == (GLOBAL_SECRET.decode() if overwrite else "target-key")
    assert skill.read_bytes() == (b"source skill" if overwrite else b"target skill")
    assert obsolete.exists() != overwrite
    assert result.global_keys_kept == ([] if overwrite else ["model"])
    assert result.env_keys_kept == ([] if overwrite else ["LLM_API_KEY"])
    assert result.skills_kept == ([] if overwrite else ["writer"])
    assert sum("Kept existing" in warning for warning in result.warnings) == (0 if overwrite else 3)


@pytest.mark.parametrize("secret_scope", ["kb", "global"])
def test_passphrase_failure_does_not_restore_earlier_kb(machine, tmp_path, secret_scope):
    _make_kb(config.kb_root_dir() / "alpha")
    beta = _make_kb(config.kb_root_dir() / "beta")
    location = beta if secret_scope == "kb" else config.GLOBAL_CONFIG_DIR
    _write(location / ".env", b"KEY=source-secret\n")
    archive = tmp_path / "backup.zip"
    with pytest.raises(BackupPassphraseRequired):
        bundle.create_full_backup(archive)
    assert not archive.exists()
    bundle.create_full_backup(archive, passphrase=PASSWORD)
    machine("destination")
    for password, error in [(None, BackupPassphraseRequired), ("wrong", BackupError)]:
        with pytest.raises(error, match="passphrase"):
            bundle.restore_full_backup(archive, passphrase=password)
        assert not config.GLOBAL_CONFIG_DIR.exists()
        assert not list(Path.cwd().glob(".openkb-bundle-*"))
    result = bundle.restore_full_backup(archive, skip_secrets=True)
    assert len(result.restored_kbs) == 2
    assert not (config.kb_root_dir() / "beta/.env").exists()
    assert not (config.GLOBAL_CONFIG_DIR / ".env").exists()


@pytest.mark.parametrize(
    "mutation, message",
    [
        ("inner", "SHA-256 mismatch"),
        ("manifest", "SHA-256 mismatch for bundle.json"),
        ("extra", "Unlisted archive member"),
        ("missing", "Missing archive member"),
        ("traversal", "Unsafe archive path"),
        ("mismatch", "Inner manifest does not match"),
    ],
)
def test_tampering_rejected(machine, tmp_path, mutation, message):
    _make_kb(config.kb_root_dir() / "alpha")
    archive = tmp_path / "backup.zip"
    bundle.create_full_backup(archive)
    with ZipFile(archive) as source:
        entries = {info.filename: (info, source.read(info)) for info in source.infolist()}
        comment = source.comment
    if mutation == "inner":
        info, data = entries["kbs/alpha.okb.zip"]
        entries[info.filename] = (info, data[:-1] + bytes([data[-1] ^ 1]))
    elif mutation in {"manifest", "mismatch"}:
        info, data = entries["bundle.json"]
        manifest = json.loads(data)
        manifest["kbs"][0]["source_path"] = str(tmp_path / "changed")
        changed_data = json.dumps(manifest).encode()
        entries[info.filename] = (info, changed_data)
        if mutation == "mismatch":
            comment = hashlib.sha256(changed_data).hexdigest().encode()
    elif mutation == "missing":
        del entries["kbs/alpha.okb.zip"]
    else:
        name = "../escape" if mutation == "traversal" else "global/extra"
        entries[name] = (name, b"extra")
    changed = tmp_path / "tampered.zip"
    with ZipFile(changed, "w") as zf:
        zf.comment = comment
        for info, data in entries.values():
            zf.writestr(info, data)
    machine("destination")
    with pytest.raises(BackupError, match=message):
        bundle.verify_full_backup(changed)
    with pytest.raises(BackupError, match=message):
        bundle.restore_full_backup(changed)
    assert not config.GLOBAL_CONFIG_DIR.exists()


def test_budget_counts_expanded_inner_data(tmp_path, machine):
    kb = _make_kb(config.kb_root_dir() / "alpha")
    _write(kb / "raw/data", b"a" * 500_000)
    archive = tmp_path / "budget.zip"
    bundle.create_full_backup(archive)
    assert archive.stat().st_size < 100_000
    machine("destination")
    with pytest.raises(BackupError, match="size limit"):
        bundle.restore_full_backup(archive, max_bytes=100_000)
    assert not config.GLOBAL_CONFIG_DIR.exists()


def test_midway_error_reports_completed_and_pending(machine, archive, monkeypatch):
    machine("destination")
    restore = bundle.restore_backup

    def fail_second(archive, *, path, **kwargs):
        if path.name == "beta":
            raise BackupError("simulated failure")
        return restore(archive, path=path, **kwargs)

    monkeypatch.setattr(bundle, "restore_backup", fail_second)
    with pytest.raises(BackupError, match=r"Restored KBs: \['alpha'\]; not restored: \['beta'\]"):
        bundle.restore_full_backup(archive, passphrase=PASSWORD)
    assert config.resolve_kb_alias("alpha") == config.kb_root_dir() / "alpha"
    assert (config.kb_root_dir() / "alpha/wiki/index.md").is_file()
    assert not (config.kb_root_dir() / "beta").exists()
    assert not (config.GLOBAL_CONFIG_DIR / ".env").exists()
    assert not list(Path.cwd().glob(".openkb-bundle-*"))


def test_cli_flows(machine, installation, tmp_path):
    runner = CliRunner()
    single = tmp_path / "single.okb.zip"
    create_backup(installation[0], single)
    # Default filename, no KB in cwd, and no passphrase requested with opt-out.
    output = runner.invoke(cli, ["backup", "--all", "--no-secrets"])
    assert output.exit_code == 0, output.output
    assert "global '.env': secrets excluded" in output.stderr
    assert "KB 'beta' '.env': secrets excluded" in output.stderr
    (archive,) = Path.cwd().glob("openkb-full-*.okb.zip")
    assert GLOBAL_SECRET not in archive.read_bytes()
    output = runner.invoke(cli, ["backup-info", str(archive), "--verify"])
    assert output.exit_code == 0, output.output
    assert json.loads(output.stdout)["includes_secrets"] is False
    assert "Backup verified" in output.stderr
    machine("destination")
    for source, options, message in [
        (archive, ["--name", "renamed"], "only for single-KB"),
        (archive, ["--path", "dest"], "only for single-KB"),
        (single, ["--root", "dest"], "require a bundle"),
        (single, ["--skip-existing"], "require a bundle"),
        (single, ["--overwrite-global"], "require a bundle"),
    ]:
        output = runner.invoke(cli, ["restore", str(source), *options])
        assert output.exit_code == 2 and message in output.output
    output = runner.invoke(cli, ["restore", str(archive), "--root", "custom"])
    assert output.exit_code == 0, output.output
    assert "2 KB(s) restored" in output.stdout
    assert "moved from off-root" in output.stderr
    output = runner.invoke(cli, ["restore", str(archive), "--root", "custom", "--skip-existing"])
    assert output.exit_code == 0, output.output
    assert "2 skipped" in output.stdout


def test_cli_bundle_passphrase_prompt_and_verify(machine, tmp_path):
    _write(config.GLOBAL_CONFIG_DIR / ".env", b"KEY=global-secret\n")
    runner = CliRunner()
    archive = tmp_path / "backup.zip"
    output = runner.invoke(
        cli, ["backup", "--all", "-o", str(archive)], input=f"{PASSWORD}\n{PASSWORD}\n"
    )
    assert output.exit_code == 0, output.output
    assert PASSWORD not in output.output
    output = runner.invoke(cli, ["backup-info", str(archive), "--verify"])
    assert output.exit_code == 0 and "decryption not checked" in output.stderr
    output = runner.invoke(
        cli,
        ["backup-info", str(archive), "--verify", "--passphrase-env", "TEST_PW"],
        env={"TEST_PW": PASSWORD},
    )
    assert output.exit_code == 0 and "decryption not checked" not in output.stderr
    machine("destination")
    output = runner.invoke(cli, ["restore", str(archive)], input=f"{PASSWORD}\n")
    assert output.exit_code == 0, output.output
    assert "Global .env keys restored: KEY" in output.stdout


def test_users_backup_migration_round_trip(machine, tmp_path):
    from openkb import auth_store

    _make_kb(config.kb_root_dir() / "alpha")
    admin_pw = "backup-admin-secret-pw"
    editor_pw = "backup-editor-secret-pw"
    auth_store.create_user("admin@example.com", "admin", actor="cli")
    source_admin = auth_store.set_password("admin@example.com", admin_pw)
    auth_store.create_user("editor@example.com", "editor", actor="admin@example.com")
    auth_store.create_user("pending@example.com", "viewer", actor="admin@example.com")
    source_digest = auth_store.session_digest(source_admin.token)
    auth_store.set_password("editor@example.com", editor_pw)
    assert source_digest is not None and auth_store.resolve_session(source_digest) is not None

    archive = tmp_path / "accounts-only.okb.zip"
    with pytest.raises(BackupPassphraseRequired):
        bundle.create_full_backup(archive)
    assert not archive.exists()
    manifest = bundle.create_full_backup(archive, passphrase=PASSWORD)
    assert manifest["includes_secrets"] is True
    assert manifest["global"]["secret_files"] == ["users.yaml"]
    raw = archive.read_bytes()
    assert b"admin@example.com" not in raw and admin_pw.encode() not in raw

    # Destination already has its own account & active session: default keeps it.
    machine("destination")
    dest_pw = "destination-admin-secret-pw"
    auth_store.create_user("admin@example.com", "admin", actor="cli")
    dest_login = auth_store.set_password("admin@example.com", dest_pw)
    dest_digest = auth_store.session_digest(dest_login.token)
    assert dest_digest is not None

    kept = bundle.restore_full_backup(archive, passphrase=PASSWORD)
    assert kept.users_applied is False
    assert any("Kept existing users.yaml" in warning for warning in kept.warnings)
    assert auth_store.resolve_session(dest_digest) == dest_login.user
    assert auth_store.login("admin@example.com", dest_pw).user.role == "admin"

    # With overwrite_global=True on a fresh/skip-existing target, accounts replace
    # destination users and all pre-existing destination sessions are logged out.
    replaced = bundle.restore_full_backup(
        archive, passphrase=PASSWORD, skip_existing=True, overwrite_global=True
    )
    assert replaced.users_applied is True
    assert auth_store.resolve_session(dest_digest) is None
    assert auth_store.resolve_session(source_digest) is None
    assert auth_store.login("admin@example.com", admin_pw).user.role == "admin"
    assert auth_store.login("editor@example.com", editor_pw).user.role == "editor"
    assert auth_store.password_pending("pending@example.com") is True


def test_users_backup_rejects_bad_archive_and_respects_skip_secrets(machine, tmp_path):
    from openkb import auth_store

    _make_kb(config.kb_root_dir() / "alpha")
    auth_store.create_user("admin@example.com", "admin", actor="cli")
    auth_store.set_password("admin@example.com", "backup-admin-secret-pw")

    no_secrets = tmp_path / "no-secrets.okb.zip"
    no_secret_manifest = bundle.create_full_backup(no_secrets, include_secrets=False)
    assert no_secret_manifest["includes_secrets"] is False
    assert {"path": "users.yaml", "reason": "secrets excluded"} in no_secret_manifest["global"][
        "skipped"
    ]

    encrypted = tmp_path / "encrypted.okb.zip"
    bundle.create_full_backup(encrypted, passphrase=PASSWORD)

    machine("destination")
    skipped = bundle.restore_full_backup(encrypted, skip_secrets=True)
    assert skipped.users_applied is False
    assert not (config.GLOBAL_CONFIG_DIR / "users.yaml").exists()
    assert any("users.yaml" in warning for warning in skipped.warnings)

    without = bundle.restore_full_backup(no_secrets, skip_existing=True)
    assert not without.users_applied and not (config.GLOBAL_CONFIG_DIR / "users.yaml").exists()


def test_env_admin_must_be_configured_before_restoring_accounts(machine, tmp_path, monkeypatch):
    from openkb import auth_store

    _make_kb(config.kb_root_dir() / "alpha")
    monkeypatch.setenv("OPENKB_ADMIN_EMAILS", "admin@example.com")
    auth_store.create_user("editor@example.com", "editor", actor="cli")
    archive = tmp_path / "requires-env-admin.okb.zip"
    bundle.create_full_backup(archive, passphrase=PASSWORD)

    machine("destination")
    with pytest.raises(BackupError, match="no enabled admin"):
        bundle.restore_full_backup(archive, passphrase=PASSWORD)
    assert not config.GLOBAL_CONFIG_DIR.exists()
    monkeypatch.setenv("OPENKB_ADMIN_EMAILS", "admin@example.com")
    assert bundle.restore_full_backup(archive, passphrase=PASSWORD).users_applied
    assert auth_store.password_pending("admin@example.com")


def test_restore_old_bundle_without_global_secret_file_list(machine, archive, tmp_path):
    legacy = tmp_path / "legacy.okb.zip"
    with ZipFile(archive) as source, ZipFile(legacy, "w") as target:
        manifest = json.loads(source.read("bundle.json"))
        del manifest["global"]["secret_files"]
        data = json.dumps(manifest).encode("utf-8")
        target.writestr("bundle.json", data)
        target.comment = hashlib.sha256(data).hexdigest().encode("ascii")
        for info in source.infolist():
            if info.filename != "bundle.json":
                target.writestr(info, source.read(info))
    machine("destination")
    result = bundle.restore_full_backup(legacy, passphrase=PASSWORD)
    assert not result.users_applied
    assert dotenv_values(config.GLOBAL_CONFIG_DIR / ".env")["LLM_API_KEY"] == GLOBAL_SECRET.decode()
