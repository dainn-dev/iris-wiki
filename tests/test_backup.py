from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path, PurePosixPath, PureWindowsPath
from zipfile import ZIP_STORED, ZipFile, ZipInfo

import pytest
from click.testing import CliRunner
from pageindex.storage.sqlite import SQLiteStorage

from openkb import backup, config
from openkb._backup_archive import path_parts
from openkb._backup_pageindex import convert_path_string, rebase_json_value
from openkb.backup import (
    BACKUP_FORMAT_VERSION,
    BACKUP_SUFFIX,
    BackupError,
    BackupPassphraseRequired,
    create_backup,
    read_manifest,
    restore_backup,
    verify_backup,
)
from openkb.cli import cli
from openkb.connectors import store


@pytest.fixture(autouse=True)
def isolate_registry(monkeypatch, tmp_path):
    cfg = tmp_path / "global-config"
    monkeypatch.setattr(config, "GLOBAL_CONFIG_DIR", cfg)
    monkeypatch.setattr(config, "GLOBAL_CONFIG_PATH", cfg / "global.yaml")
    monkeypatch.setenv("OPENKB_KB_ROOT", str(tmp_path / "restores"))
    monkeypatch.delenv("OPENKB_DIR", raising=False)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def source(tmp_path):
    kb = tmp_path / "source"
    (kb / ".openkb").mkdir(parents=True)
    (kb / "wiki").mkdir()
    return kb


@pytest.fixture
def credentials(source):
    env = source / ".env"
    env.write_bytes(b"LLM_API_KEY=test-llm-key\nGOOGLE_DRIVE_REFRESH_TOKEN=test-token\n")
    sa = store.sa_json_path(source)
    sa.parent.mkdir()
    sa.write_bytes(b'{"private_key":"test-drive-key"}\n')
    store.save_state(source, store.GdriveState(enabled=True, folder_id="folder", auth_mode="oauth"))
    return env, sa


def _archive(source, **kwargs):
    path = source.parent / ("backup" + BACKUP_SUFFIX)
    create_backup(source, path, **kwargs)
    return path


def _write_tree(root, files):
    for relative, data in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _assert_no_restore(name="source"):
    target = config.kb_root_dir() / name
    assert not target.exists()
    assert not list(target.parent.glob("*.restore-*"))
    assert name not in config.load_global_config().get("kb_aliases", {})


def _rewrite(archive, tmp_path, transform):
    changed = tmp_path / "changed.zip"
    with ZipFile(archive) as zf:
        entries = {i.filename: (i, zf.read(i)) for i in zf.infolist()}
    transform(entries)
    with ZipFile(changed, "w") as zf:
        for info, data in entries.values():
            zf.writestr(info, data)
    return changed


def _change_manifest(entries, update):
    info, data = entries["manifest.json"]
    manifest = json.loads(data)
    update(manifest)
    entries["manifest.json"] = (info, json.dumps(manifest).encode())


def test_round_trip_complete_tree_and_registry(source):
    files = {
        "wiki/index.md": b"# Index\r\n",
        "wiki/sources/doc.json": b'[{"images":[{"path":"sources/images/a.png"}]}]',
        "raw/doc.pdf": b"raw document",
        ".openkb/config.yaml": b"model: test\n",
        ".openkb/hashes.json": b'{"a":{"raw_path":"raw/doc.pdf"}}',
        ".openkb/chats/session.json": b'{"turns":[]}',
        ".openkb/chat_history": b"history\n",
        ".openkb/eval-sets/test.json": b"[]",
        ".openkb/future/opaque": b"\0future state\xff",
        "unknown": b"root file",
        "secrets.enc": b"a normal file with a reserved archive name",
        "~secrets.enc": b"a different normal file",
    }
    _write_tree(source, files)
    exclusions = (
        ".openkb/ingest.lock",
        ".openkb/staging/worker/tmp",
        ".openkb/pageindex.db-wal",
        ".openkb/pageindex.db-shm",
        ".openkb/pageindex.db-journal",
        "skills/__pycache__/something.pyc",
        "wiki/.index.md.abc.tmp",
    )
    _write_tree(source, dict.fromkeys(exclusions, b"omitted"))
    (source / ".openkb/journal").mkdir()
    (source / "output/empty/subdir").mkdir(parents=True)
    stamp = 1_700_000_001_123_456_700
    os.utime(source / "wiki/index.md", ns=(stamp, stamp))
    original_mtime = (source / "wiki/index.md").stat().st_mtime_ns
    archive = _archive(source, name="registered-name")
    manifest = read_manifest(archive)
    assert manifest == verify_backup(archive)
    assert manifest["format_version"] == BACKUP_FORMAT_VERSION
    assert manifest["source_kb_dir"] == str(source)
    assert manifest["skipped"] == []
    assert manifest["file_count"] == len(files)
    assert manifest["total_bytes"] == sum(map(len, files.values()))
    assert "output/empty/subdir" in manifest["directories"]
    result = restore_backup(archive)
    assert result.name == "registered-name"
    assert result.kb_dir == config.kb_root_dir() / "registered-name"
    assert config.resolve_kb_alias(result.name) == result.kb_dir
    for relative, data in files.items():
        assert (result.kb_dir / relative).read_bytes() == data
    for relative in (*exclusions, ".openkb/journal"):
        assert not (result.kb_dir / relative).exists()
    assert (result.kb_dir / "output/empty/subdir").is_dir()
    assert (result.kb_dir / "wiki/index.md").stat().st_mtime_ns == original_mtime


def test_secrets_round_trip(source, credentials):
    stamp = 1_600_000_001_000_000_000
    os.utime(credentials[0], ns=(stamp, stamp))
    archive = _archive(source, passphrase="correct-phrase")
    manifest = read_manifest(archive)
    assert manifest["includes_secrets"] is True
    assert manifest["secrets"] == {
        "included": True,
        "encrypted": True,
        "files": [".env", ".openkb/connectors/gdrive-sa.json"],
    }
    with ZipFile(archive) as zf:
        assert "kbs/source/.env" not in zf.namelist()
        assert "kbs/source/.openkb/connectors/gdrive-sa.json" not in zf.namelist()
        for info in zf.infolist():
            data = zf.read(info)
            assert b"test-llm-key" not in data
            assert b"test-token" not in data
            assert b"test-drive-key" not in data
            assert b"correct-phrase" not in data
    assert verify_backup(archive, passphrase="correct-phrase") == manifest
    result = restore_backup(archive, name="renamed", passphrase="correct-phrase")
    assert result.includes_secrets
    assert result.warnings == []
    assert store.load_state(result.kb_dir).enabled
    for original in credentials:
        restored = result.kb_dir / original.relative_to(source)
        assert restored.read_bytes() == original.read_bytes()
        assert restored.stat().st_mtime_ns == original.stat().st_mtime_ns
        if os.name != "nt":
            assert stat.S_IMODE(restored.stat().st_mode) == 0o600


def test_secrets_missing_and_wrong_passphrases(source, credentials):
    with pytest.raises(BackupPassphraseRequired):
        _archive(source)
    assert not list(source.parent.glob("*" + BACKUP_SUFFIX))
    archive = _archive(source, passphrase="correct")
    with pytest.raises(BackupPassphraseRequired):
        restore_backup(archive)
    _assert_no_restore()
    with pytest.raises(BackupError, match="Incorrect backup passphrase"):
        restore_backup(archive, passphrase="wrong")
    _assert_no_restore()
    with pytest.raises(BackupError, match="Incorrect backup passphrase"):
        verify_backup(archive, passphrase="wrong")


@pytest.mark.parametrize("skip", [False, True])
def test_restore_without_secrets(source, credentials, skip):
    archive = _archive(source, include_secrets=skip, passphrase="correct" if skip else None)
    result = restore_backup(archive, skip_secrets=skip)
    assert not result.includes_secrets
    assert not (result.kb_dir / ".env").exists()
    assert not store.sa_json_path(result.kb_dir).exists()
    state = store.load_state(result.kb_dir)
    assert not state.enabled and state.folder_id == "folder"
    assert any("reconnect Drive" in warning for warning in result.warnings)
    assert any("LLM credentials" in warning for warning in result.warnings)
    if not skip:
        assert {item["path"] for item in read_manifest(archive)["skipped"]} == {
            ".env",
            ".openkb/connectors/gdrive-sa.json",
        }


def test_tampered_ciphertext_even_with_refreshed_hash(source, credentials, tmp_path):
    archive = _archive(source, passphrase="correct")

    def tamper(entries):
        info, data = entries["kbs/source/secrets.enc"]
        data = data[:-1] + bytes([data[-1] ^ 1])
        entries[info.filename] = (info, data)

        def rehash(manifest):
            record = next(file for file in manifest["files"] if file["path"] == "secrets.enc")
            record["sha256"] = hashlib.sha256(data).hexdigest()

        _change_manifest(entries, rehash)

    changed = _rewrite(archive, tmp_path, tamper)
    assert verify_backup(changed)["includes_secrets"]
    with pytest.raises(BackupError, match="damaged encrypted credentials"):
        restore_backup(changed, passphrase="correct")
    _assert_no_restore()


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (PureWindowsPath(r"C:\vault\café"), PurePosixPath("/mnt/KB")),
        (PurePosixPath("/srv/kb/café"), PureWindowsPath(r"D:\data\KB")),
    ],
)
def test_cross_platform_path_helpers(old, new):
    old_path = str(old / ".openkb/files/default/a.png")
    new_path = str(new / ".openkb/files/default/a.png")
    external = str(old.with_name(old.name + "-other") / "a.png")
    data = {old_path: [old_path, {"path": old_path}, external, f"see {old_path}", None, 3]}
    assert rebase_json_value(data, old, new) == {
        old_path: [new_path, {"path": new_path}, external, f"see {old_path}", None, 3]
    }
    assert convert_path_string(str(old / ".." / "outside"), old, new) != str(new / "outside")
    if isinstance(old, PureWindowsPath):
        assert convert_path_string(old_path.replace("\\", "/").upper(), old, new).lower() == (
            new_path.lower()
        )


def test_sqlite_online_backup_and_path_rebase(source):
    database = source / ".openkb/pageindex.db"
    blob = ".openkb/files/default/doc.pdf"
    image = ".openkb/files/default/doc/images/fig.png"
    _write_tree(source, {blob: b"pdf", image: b"image"})
    with SQLiteStorage(str(database)) as sdk:
        sdk.get_or_create_collection("default")
        # Keep a committed row in WAL while the backup runs.
        sdk.save_document(
            "default",
            "doc",
            {
                "doc_type": "pdf",
                "file_path": str(source / blob),
                "file_hash": "abc",
                "structure": [
                    {"path": str(source / image), "outside_db": str(source / "raw/a.pdf")}
                ],
                "pages": [{"images": [{"path": str(source / image)}]}],
            },
        )
        sdk.save_document(
            "default",
            "external",
            {
                "doc_type": "pdf",
                "file_path": str(source.parent / "outside.pdf"),
            },
        )
        assert database.with_suffix(".db-wal").is_file()
        stamp = database.stat().st_mtime_ns
        archive = _archive(source)
    result = restore_backup(archive)
    restored_db = result.kb_dir / database.relative_to(source)
    assert restored_db.stat().st_mtime_ns == stamp
    with closing(sqlite3.connect(restored_db)) as conn:
        path, structure, pages = conn.execute(
            "SELECT file_path, structure, pages FROM documents WHERE doc_id = 'doc'"
        ).fetchone()
        assert path == str(result.kb_dir / blob)
        assert json.loads(structure) == [
            {"path": str(result.kb_dir / image), "outside_db": str(result.kb_dir / "raw/a.pdf")}
        ]
        assert json.loads(pages)[0]["images"][0]["path"] == str(result.kb_dir / image)
        assert conn.execute(
            "SELECT file_path FROM documents WHERE doc_id = 'external'"
        ).fetchone() == (str(source.parent / "outside.pdf"),)
    assert (result.kb_dir / image).read_bytes() == b"image"


@pytest.mark.parametrize("platform", ["nt", "posix"])
def test_restore_archive_with_foreign_source_path(source, tmp_path, platform):
    old_root = (
        PureWindowsPath(r"C:\original\source")
        if platform == "nt"
        else PurePosixPath("/original/source")
    )
    blob = ".openkb/files/default/doc.pdf"
    db = source / ".openkb/pageindex.db"
    with SQLiteStorage(str(db)) as sdk:
        sdk.get_or_create_collection("default")
        sdk.save_document("default", "doc", {"doc_type": "pdf", "file_path": str(old_root / blob)})
    _write_tree(
        source,
        {
            ".openkb/hashes.json": json.dumps(
                {
                    "abc": {
                        "path": str(old_root.parent / "external.pdf"),
                        "raw_path": str(old_root / "raw/doc.pdf"),
                    }
                }
            ).encode()
        },
    )
    archive = _archive(source)
    changed = _rewrite(
        archive,
        tmp_path,
        lambda entries: _change_manifest(
            entries, lambda m: m.update(source_platform=platform, source_kb_dir=str(old_root))
        ),
    )
    result = restore_backup(changed)
    with closing(sqlite3.connect(result.kb_dir / db.relative_to(source))) as conn:
        assert conn.execute("SELECT file_path FROM documents").fetchone()[0] == str(
            result.kb_dir / blob
        )
    hashes = json.loads((result.kb_dir / ".openkb/hashes.json").read_bytes())
    assert hashes["abc"]["raw_path"] == "raw/doc.pdf"
    assert hashes["abc"]["path"] == str(old_root.parent / "external.pdf")


@pytest.mark.parametrize(
    "entry",
    [
        "/absolute",
        "C:/absolute",
        "../escape",
        "kbs/source/../../escape",
        "kbs/source/a\\b",
        "kbs/source/dir/C:relative",
        "kbs/source/symlink",
    ],
)
def test_unsafe_zip_members(source, tmp_path, entry):
    archive = _archive(source)

    def tamper(entries):
        info = ZipInfo(entry)
        if entry.endswith("/symlink"):
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
        entries[entry] = (info, b"payload")

    changed = _rewrite(archive, tmp_path, tamper)
    # zipfile.ZipInfo normalizes os.sep ("\\" on Windows) to "/" at construction
    # time, so the a\\b case degrades to an ordinary (but unlisted) path there.
    with pytest.raises(
        BackupError, match="[Uu]nsafe|Unsupported archive member|Unlisted archive member"
    ):
        restore_backup(changed)
    _assert_no_restore()


def test_windows_only_name_rules_do_not_block_posix_hosts():
    # "What is X?.pdf" is a legal POSIX filename: it must back up and restore
    # between POSIX machines; only a Windows host (which cannot create it) refuses.
    assert path_parts("raw/What is X?.pdf", windows=False) == ("raw", "What is X?.pdf")
    with pytest.raises(BackupError, match="cannot be created on Windows"):
        path_parts("raw/What is X?.pdf", windows=True)
    for unsafe in ("../x", "a//b", "a\\b", "C:/x"):
        with pytest.raises(BackupError, match="Unsafe"):
            path_parts(unsafe, windows=False)


@pytest.mark.parametrize("problem", ["tampered", "missing", "extra", "extra-dir", "two-kbs"])
def test_integrity_checks(source, tmp_path, problem):
    _write_tree(source, {"wiki/page.md": b"one"})
    archive = _archive(source)

    def tamper(entries):
        path = "kbs/source/wiki/page.md"
        if problem == "tampered":
            entries[path] = (entries[path][0], b"two")
        elif problem == "missing":
            del entries[path]
        else:
            extra = {
                "extra": "kbs/source/raw/x",
                "extra-dir": "kbs/source/empty/",
                "two-kbs": "kbs/other/",
            }[problem]
            entries[extra] = (ZipInfo(extra), b"" if extra.endswith("/") else b"extra")

    changed = _rewrite(archive, tmp_path, tamper)
    match = "SHA-256 mismatch|Missing archive member|Unlisted archive member|exactly one KB"
    with pytest.raises(BackupError, match=match):
        verify_backup(changed)
    with pytest.raises(BackupError, match=match):
        restore_backup(changed)
    _assert_no_restore()


def test_size_budget_counts_manifest_and_rejects_forged_size(source, tmp_path):
    _write_tree(source, {"wiki/page.md": b"prefix plus extra bytes"})
    archive = _archive(source)
    with ZipFile(archive) as zf:
        total = sum(i.file_size for i in zf.infolist())
    with pytest.raises(BackupError, match="size limit"):
        restore_backup(archive, max_bytes=total - 1)
    _assert_no_restore()
    assert restore_backup(archive, name="fit", max_bytes=total).kb_dir.is_dir()

    def tamper(entries):
        def adjust(manifest):
            record = manifest["files"][0]
            record.update(size=6, sha256=hashlib.sha256(b"prefix").hexdigest())
            manifest["total_bytes"] = 6

        _change_manifest(entries, adjust)
        member = "kbs/source/wiki/page.md"
        entries[member][0].compress_type = ZIP_STORED

    changed = _rewrite(archive, tmp_path, tamper)
    # Forge the central-directory uncompressed size and CRC for the prefix,
    # leaving the real compressed extent unchanged.
    import struct
    import zlib

    data = bytearray(changed.read_bytes())
    with ZipFile(changed) as zf:
        offset = zf.start_dir
        for info in zf.infolist():
            if info.filename == "kbs/source/wiki/page.md":
                struct.pack_into("<I", data, offset + 16, zlib.crc32(b"prefix"))
                struct.pack_into("<I", data, offset + 24, 6)
                break
            name, extra, comment = struct.unpack_from("<HHH", data, offset + 28)
            offset += 46 + name + extra + comment
    changed.write_bytes(data)
    with pytest.raises(BackupError, match="CRC|size mismatch|size limit"):
        restore_backup(changed, max_bytes=total)
    _assert_no_restore()


@pytest.mark.parametrize("contents", [b"not-a-zip", None, b"[", b"null", b'{"format_version":2}'])
def test_invalid_manifest(tmp_path, contents):
    path = tmp_path / "broken.zip"
    if contents == b"not-a-zip":
        path.write_bytes(contents)
    else:
        with ZipFile(path, "w") as zf:
            if contents is not None:
                zf.writestr("manifest.json", contents)
    match = "newer" if contents == b'{"format_version":2}' else "[Mm]anifest|not a zip"
    with pytest.raises(BackupError, match=match):
        read_manifest(path)


def test_existing_target_and_alias_conflicts(source, tmp_path):
    archive = _archive(source)
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep").touch()
    with pytest.raises(BackupError, match="already exists"):
        restore_backup(archive, path=target)
    assert [file.name for file in target.iterdir()] == ["keep"]
    for kind in ("alias", "root-child"):
        name = f"taken-{kind}"
        if kind == "alias":
            config.register_kb_alias(name, source)
        else:
            root_child = config.kb_root_dir() / name
            (root_child / ".openkb").mkdir(parents=True)
            (root_child / "wiki").mkdir()
        with pytest.raises(BackupError, match="already taken"):
            restore_backup(archive, name=name, path=tmp_path / name)
        assert not (tmp_path / name).exists()
    assert not list(tmp_path.glob("*.restore-*"))
    (target / "keep").unlink()
    assert restore_backup(archive, path=target).kb_dir == target


def test_refuses_backup_inside_kb_and_non_kb(source):
    with pytest.raises(BackupError, match="inside its source KB"):
        create_backup(source, source / "backup.zip")
    with pytest.raises(BackupError, match="Not a knowledge base"):
        create_backup(source / "wiki", source.parent / "backup.zip")


def test_registered_backup_name(source):
    config.register_kb_alias("my-kb", source)
    assert read_manifest(_archive(source))["kb_name"] == "my-kb"


def test_partial_backup_reports_unreadable_path(source, monkeypatch):
    path = source / "unreadable.bin"
    path.touch()
    original = Path.open

    def deny(self, *args, **kwargs):
        if self == path:
            raise PermissionError("mock unreadable")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny)
    with pytest.raises(BackupError, match="unreadable.bin"):
        _archive(source)
    assert not list(source.parent.glob("*" + BACKUP_SUFFIX))
    archive = _archive(source, allow_partial=True)
    assert verify_backup(archive)["skipped"] == [{"path": path.name, "reason": "unreadable"}]
    restored = restore_backup(archive)
    assert not (restored.kb_dir / path.name).exists()
    assert any("unreadable.bin" in item for item in restored.warnings)


def test_symlink_is_reported_not_followed(source, tmp_path):
    external = tmp_path / "external"
    external.write_bytes(b"not part of the KB")
    try:
        (source / "link").symlink_to(external)
    except OSError as exc:
        pytest.skip(f"Host does not allow creating symlinks: {exc}")
    archive = _archive(source)
    assert read_manifest(archive)["skipped"] == [{"path": "link", "reason": "symlink"}]
    assert not (restore_backup(archive).kb_dir / "link").exists()


def test_create_verifies_before_replacing_existing_backup(source, monkeypatch):
    dest = source.parent / "existing.zip"
    dest.write_bytes(b"old backup")

    def fail(archive, *, passphrase):
        assert archive != dest and archive.is_file()
        raise BackupError("simulated verification failure")

    monkeypatch.setattr(backup, "verify_backup", fail)
    with pytest.raises(BackupError, match="verification failure"):
        create_backup(source, dest)
    assert dest.read_bytes() == b"old backup"
    assert not list(dest.parent.glob("*.tmp"))


def test_cli_prompt_and_restore_without_kb_in_cwd(source, credentials, tmp_path):
    runner = CliRunner()
    archive = tmp_path / "archive.okb.zip"
    result = runner.invoke(
        cli,
        ["--kb-dir", str(source), "backup", "-o", str(archive)],
        input="test-passphrase\ntest-passphrase\n",
    )
    assert result.exit_code == 0, result.output
    assert "encrypted credentials" in result.output
    assert "test-passphrase" not in result.output
    assert "Repeat for confirmation" in result.output
    result = runner.invoke(cli, ["backup-info", str(archive), "--verify"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["kb_name"] == "source"
    assert "decryption not checked" in result.stderr
    result = runner.invoke(cli, ["restore", str(archive)], input="test-passphrase\n")
    assert result.exit_code == 0, result.output
    assert "test-passphrase" not in result.output
    assert config.resolve_kb_alias("source").joinpath(".env").is_file()


def test_cli_passphrase_env_skip_and_opt_out(source, credentials, tmp_path):
    runner = CliRunner()
    env = {"OPENKB_DIR": str(source), "TEST_BACKUP_PASSPHRASE": "hidden-value"}
    archive = tmp_path / "encrypted.okb.zip"
    result = runner.invoke(
        cli, ["backup", "-o", str(archive), "--passphrase-env", "TEST_BACKUP_PASSPHRASE"], env=env
    )
    assert result.exit_code == 0, result.output
    assert "hidden-value" not in result.output
    result = runner.invoke(cli, ["restore", str(archive), "--skip-secrets"])
    assert result.exit_code == 0, result.output
    assert "reconnect Drive" in result.output and "LLM credentials" in result.output
    result = runner.invoke(cli, ["backup", "--no-secrets"], env=env)
    assert result.exit_code == 0, result.output
    assert "'.env'" in result.output and "'.openkb/connectors/gdrive-sa.json'" in result.output
    assert len(list(tmp_path.glob("source-*" + BACKUP_SUFFIX))) == 1
