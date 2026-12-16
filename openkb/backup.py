"""Create, inspect, verify and restore a portable single-KB OpenKB archive."""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import uuid
import zlib
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile, ZipInfo

from portalocker import LockException

from openkb import __version__, config
from openkb._backup_archive import (
    BACKUP_FORMAT_VERSION as BACKUP_FORMAT_VERSION,
)
from openkb._backup_archive import (
    BACKUP_SUFFIX as BACKUP_SUFFIX,
)
from openkb._backup_archive import (
    MANIFEST,
    SECRET_ENTRY,
    BackupConflict,
    BackupPartialRequired,
    BackupSizeLimit,
    ByteBudget,
    decode_member,
    encode_member,
    index_members,
    is_secret,
    nonnegative_int,
    stream_member,
    valid_name,
    validate_manifest,
    write_member,
)
from openkb._backup_archive import (
    BackupError as BackupError,
)
from openkb._backup_archive import (
    BackupPassphraseRequired as BackupPassphraseRequired,
)
from openkb._backup_pageindex import (
    PLATFORM_FLAVORS,
    normalize_registry_paths,
    rebase_pageindex_db,
    source_is_absolute,
)
from openkb._backup_secrets import (
    MAX_SECRET_ENTRY_BYTES,
    SecretFile,
    decrypt_secrets,
    encrypt_secrets,
)
from openkb.connectors import store
from openkb.locks import atomic_write_bytes, kb_ingest_lock

_DB_PATH = ".openkb/pageindex.db"
_TRANSIENT = {
    ".openkb/ingest.lock",
    ".openkb/staging",
    ".openkb/journal",
    *(_DB_PATH + suffix for suffix in ("-wal", "-shm", "-journal")),
}
_ARCHIVE_ERRORS = (
    OSError,
    ValueError,
    BadZipFile,
    EOFError,
    RuntimeError,
    zlib.error,
    OverflowError,
)


@dataclass
class RestoreResult:
    name: str
    kb_dir: Path
    includes_secrets: bool
    warnings: list[str]


def _transient(path: str) -> bool:
    parts = path.lower().split("/")
    return (
        "/".join(parts[:2]) in _TRANSIENT
        or "__pycache__" in parts
        or any(part.startswith(".") and part.endswith(".tmp") for part in parts)
    )


def _backup_name(kb_dir: Path) -> str:
    kb_dir = kb_dir.resolve()
    aliases = config.load_global_config().get("kb_aliases")
    if isinstance(aliases, dict):
        for name, path in aliases.items():
            if isinstance(name, str) and isinstance(path, str) and Path(path).resolve() == kb_dir:
                return valid_name(name)
    return valid_name(
        next((name for name, path in config.registered_kbs() if path == kb_dir), kb_dir.name)
    )


def _linked(info: os.stat_result) -> bool:
    # Junctions (and other Windows reparse points) can redirect traversal,
    # but on Python 3.10 Path.is_symlink() doesn't recognize junctions.
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _refuse_link(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if _linked(info):
        raise BackupError(f"Refusing to use a symlink or junction for KB locking: {path}")


def _snapshot_database(source: Path, snapshot: Path) -> None:
    with (
        closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as live,
        closing(sqlite3.connect(snapshot)) as copy,
    ):
        live.backup(copy)
        copy.execute("PRAGMA journal_mode=DELETE")


class _BackupWriter:
    def __init__(
        self,
        zf: ZipFile,
        prefix: str,
        work_dir: Path,
        *,
        allow_partial: bool,
        include_secrets: bool,
        passphrase: str | None,
    ) -> None:
        self.zf = zf
        self.prefix = prefix
        self.work_dir = work_dir
        self.allow_partial = allow_partial
        self.include_secrets = include_secrets
        self.passphrase = passphrase
        self.files: list[dict] = []
        self.directories: list[str] = []
        self.skipped: list[dict] = []
        self.secrets: dict[str, SecretFile] = {}

    def _unreadable(self, path: str, exc: Exception) -> None:
        if not self.allow_partial:
            raise BackupPartialRequired(
                f"Cannot read KB path {path!r}; use --allow-partial to skip it"
            ) from exc
        self.skipped.append({"path": path, "reason": "unreadable"})

    def _file(self, source: Path, relative: str, mtime_ns: int) -> None:
        if is_secret(relative):
            if not self.include_secrets:
                self.skipped.append({"path": relative, "reason": "secrets excluded"})
                return
            if not self.passphrase:
                raise BackupPassphraseRequired("A passphrase is required to back up credentials")
            try:
                with source.open("rb") as fh:
                    data = fh.read(MAX_SECRET_ENTRY_BYTES + 1)
            except OSError as exc:
                self._unreadable(relative, exc)
                return
            if len(data) > MAX_SECRET_ENTRY_BYTES:
                raise BackupError("Credential files are too large for the encrypted backup entry")
            self.secrets[relative] = SecretFile(data, mtime_ns)
            return

        member = encode_member(relative)
        if relative == _DB_PATH:
            snapshot = self.work_dir / "pageindex.db"
            try:
                _snapshot_database(source, snapshot)
            except (OSError, sqlite3.Error) as exc:
                self._unreadable(relative, exc)
                return
            source = snapshot
        if self.allow_partial:
            # Stage input before opening a ZIP member: an input read can fail
            # halfway through, and ZIP writers cannot retract a partial entry.
            with tempfile.TemporaryFile(dir=self.work_dir) as staged:
                try:
                    with source.open("rb") as inp:
                        shutil.copyfileobj(inp, staged)
                except OSError as exc:
                    self._unreadable(relative, exc)
                    return
                staged.seek(0)
                record = write_member(self.zf, self.prefix + member, staged, mtime_ns)
        else:
            try:
                with source.open("rb") as inp:
                    record = write_member(self.zf, self.prefix + member, inp, mtime_ns)
            except OSError as exc:
                raise BackupPartialRequired(f"Cannot archive KB file {relative!r}: {exc}") from exc
        self.files.append({"path": member, **record})

    def walk(self, root: Path, parts: tuple[str, ...] = ()) -> None:
        relative = "/".join(parts)
        try:
            children = sorted(root.joinpath(*parts).iterdir())
        except OSError as exc:
            self._unreadable(relative or ".", exc)
            return
        if relative:
            member = encode_member(relative)
            self.zf.writestr(self.prefix + member + "/", b"")
            self.directories.append(member)
        for child in children:
            child_parts = (*parts, child.name)
            rel = "/".join(child_parts)
            if _transient(rel):
                continue
            try:
                info = child.lstat()
            except OSError as exc:
                self._unreadable(rel, exc)
                continue
            if _linked(info):
                self.skipped.append({"path": rel, "reason": "symlink"})
            elif stat.S_ISDIR(info.st_mode) and not is_secret(rel):
                self.walk(root, child_parts)
            elif stat.S_ISREG(info.st_mode):
                self._file(child, rel, info.st_mtime_ns)
            else:
                self._unreadable(rel, OSError("not a regular file or directory"))

    def write_secrets(self, manifest: dict) -> None:
        if self.secrets:
            assert self.passphrase
            encrypted = encrypt_secrets(
                self.secrets, self.passphrase, manifest["kb_name"], manifest["format_version"]
            )
            record = write_member(self.zf, self.prefix + SECRET_ENTRY, io.BytesIO(encrypted), 0)
            self.files.append({"path": SECRET_ENTRY, **record})


def create_backup(
    kb_dir: Path,
    dest: Path,
    *,
    name: str | None = None,
    include_secrets: bool = True,
    passphrase: str | None = None,
    allow_partial: bool = False,
) -> dict:
    """Snapshot a KB, verify the archive, then atomically publish it at dest."""
    try:
        kb_dir = kb_dir.resolve()
        dest = dest.absolute()
        if dest.resolve().is_relative_to(kb_dir):
            raise BackupError(
                "Backup output cannot be inside its source KB; choose another output path"
            )
        if not config._is_kb_dir(kb_dir):
            raise BackupError(f"Not a knowledge base directory: {kb_dir}")
        openkb = kb_dir / ".openkb"
        for path in (openkb, openkb / "ingest.lock", openkb / "journal", openkb / "staging"):
            _refuse_link(path)
        for path in (openkb / "journal").glob("*.json"):
            _refuse_link(path)
        name = _backup_name(kb_dir) if name is None else valid_name(name)
        prefix = f"kbs/{name}/"
        with kb_ingest_lock(openkb):
            fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=dest.parent)
            tmp = Path(tmp_name)
            os.close(fd)
            try:
                with (
                    tempfile.TemporaryDirectory(dir=dest.parent) as work,
                    ZipFile(tmp, "w", compression=ZIP_DEFLATED, allowZip64=True) as zf,
                ):
                    writer = _BackupWriter(
                        zf,
                        prefix,
                        Path(work),
                        allow_partial=allow_partial,
                        include_secrets=include_secrets,
                        passphrase=passphrase,
                    )
                    zf.writestr(prefix, b"")
                    writer.walk(kb_dir)
                    manifest = {
                        "format_version": BACKUP_FORMAT_VERSION,
                        "openkb_version": __version__,
                        "kb_name": name,
                        "created_at": datetime.now(timezone.utc).isoformat(),
                        "source_platform": os.name,
                        "source_kb_dir": str(kb_dir),
                    }
                    writer.write_secrets(manifest)
                    included = bool(writer.secrets)
                    manifest.update(
                        includes_secrets=included,
                        secrets={
                            "included": included,
                            "encrypted": included,
                            "files": sorted(writer.secrets),
                        },
                        files=writer.files,
                        directories=writer.directories,
                        skipped=writer.skipped,
                        file_count=len(writer.files),
                        total_bytes=sum(record["size"] for record in writer.files),
                    )
                    zf.writestr(MANIFEST, json.dumps(manifest, indent=2))
                verify_backup(tmp, passphrase=passphrase)
                os.replace(tmp, dest)
            finally:
                tmp.unlink(missing_ok=True)
        return manifest
    except BackupError:
        raise
    except (OSError, ValueError, LockException, sqlite3.Error, RuntimeError) as exc:
        raise BackupError(f"Could not create backup: {exc}") from exc


def _load_archive(zf: ZipFile, budget: ByteBudget) -> tuple[dict, dict[str, ZipInfo]]:
    if budget.limit is not None and sum(info.file_size for info in zf.infolist()) > budget.limit:
        raise BackupSizeLimit(f"Backup exceeds the uncompressed size limit ({budget.limit} bytes)")
    try:
        info = zf.getinfo(MANIFEST)
    except KeyError:
        raise BackupError("Missing backup manifest.json") from None
    if info.file_size > 32 * 1024**2:
        raise BackupError("Oversized backup manifest.json")
    with io.BytesIO() as buffer:
        stream_member(zf, info, budget, buffer)
        try:
            raw_manifest = json.loads(buffer.getvalue())
        except ValueError as exc:
            raise BackupError(f"Invalid backup manifest JSON: {exc}") from exc
        manifest = validate_manifest(raw_manifest, source_is_absolute=source_is_absolute)
    members = index_members(zf, manifest, max_bytes=budget.limit)
    for path in [*manifest["directories"], *(file["path"] for file in manifest["files"])]:
        if path != SECRET_ENTRY and _transient(decode_member(path)):
            raise BackupError(f"Backup contains a transient KB path: {path!r}")
    if (
        manifest["includes_secrets"]
        and members[f"kbs/{manifest['kb_name']}/{SECRET_ENTRY}"].file_size > MAX_SECRET_ENTRY_BYTES
    ):
        raise BackupError("Encrypted backup credentials are too large")
    return manifest, members


@contextmanager
def _open_archive(archive: Path) -> Iterator[ZipFile]:
    try:
        with ZipFile(archive) as zf:
            yield zf
    except BackupError:
        raise
    except _ARCHIVE_ERRORS as exc:
        raise BackupError(f"Invalid backup or I/O error: {exc}") from exc


def read_manifest(archive: Path) -> dict:
    """Read a v1 manifest and validate its shape and single-KB member list."""
    with _open_archive(archive) as zf:
        manifest, _ = _load_archive(zf, ByteBudget(None))
    return manifest


def _check_payload(
    zf: ZipFile,
    manifest: dict,
    members: dict[str, ZipInfo],
    budget: ByteBudget,
    *,
    dest: Path | None = None,
    passphrase: str | None = None,
) -> None:
    """Verify every data member (including when not extracting credentials)."""
    prefix = f"kbs/{manifest['kb_name']}/"
    stream_member(zf, members[prefix], budget)
    for directory in manifest["directories"]:
        stream_member(zf, members[prefix + directory + "/"], budget)
        if dest is not None:
            (dest / decode_member(directory)).mkdir(parents=True, exist_ok=True)
    for record in manifest["files"]:
        path = record["path"]
        info = members[prefix + path]
        if path == SECRET_ENTRY:
            with io.BytesIO() as buffer:
                digest = stream_member(zf, info, budget, buffer if passphrase else None)
                _check_digest(record, digest)
                if passphrase:
                    files = decrypt_secrets(
                        buffer.getvalue(),
                        passphrase,
                        manifest["kb_name"],
                        manifest["format_version"],
                        manifest["secrets"]["files"],
                    )
                    if dest is not None:
                        for secret_path, secret in files.items():
                            file = dest / secret_path
                            if file.exists():
                                raise BackupError(f"Conflicting archive paths at {secret_path!r}")
                            atomic_write_bytes(file, secret.data)
                            file.chmod(0o600)
                            _mtime(file, secret.mtime_ns)
        elif dest is None:
            _check_digest(record, stream_member(zf, info, budget))
        else:
            file = dest / decode_member(path)
            file.parent.mkdir(parents=True, exist_ok=True)
            # The entire tree is private and unpublished until verification succeeds.
            with file.open("xb") as out:
                _check_digest(record, stream_member(zf, info, budget, out))


def _check_digest(record: dict, digest: str) -> None:
    if record["sha256"] != digest:
        raise BackupError(f"SHA-256 mismatch for {record['path']!r}")


def verify_backup(archive: Path, *, passphrase: str | None = None) -> dict:
    """Check ZIP CRCs and manifest hashes; also authenticate secrets if a key is given."""
    budget = ByteBudget(None)
    with _open_archive(archive) as zf:
        manifest, members = _load_archive(zf, budget)
        _check_payload(zf, manifest, members, budget, passphrase=passphrase)
    return manifest


def _check_target_directory(target: Path) -> None:
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise BackupConflict(
            f"Restore target already exists and is not an empty directory: {target}"
        )


def _check_target(name: str, target: Path) -> None:
    _check_target_directory(target)
    root_child = config.resolve_init_kb_dir(name)
    registered = config.resolve_kb_alias(name)
    if (registered != target and registered != root_child) or (
        root_child != target and config._is_kb_dir(root_child)
    ):
        raise BackupConflict(f"Knowledge base name {name!r} is already taken")
    # resolve_kb_alias's unclaimed fallback is also root_child, which may
    # separately be registered (even if the registry entry is stale).
    if registered != target and (name, registered) in config.registered_kbs():
        raise BackupConflict(f"Knowledge base name {name!r} is already taken")


def _mtime(path: Path, mtime_ns: int) -> None:
    os.utime(path, ns=(mtime_ns, mtime_ns))


def _prepare_restored_tree(
    staged: Path, target: Path, manifest: dict, includes_secrets: bool, warnings: list[str]
) -> None:
    (staged / ".openkb").mkdir(exist_ok=True)
    (staged / "wiki").mkdir(exist_ok=True)
    old_root = PLATFORM_FLAVORS[manifest["source_platform"]](manifest["source_kb_dir"])
    rebase_pageindex_db(staged / _DB_PATH, old_root, target)
    normalize_registry_paths(staged / ".openkb" / "hashes.json", old_root)
    if not includes_secrets:
        warnings.append("LLM credentials were not restored; re-enter them on this machine.")
        if store.state_path(staged).is_file():
            state = store.load_state(staged)
            state.enabled = False
            store.save_state(staged, state)
            warnings.append("Google Drive sync is disabled; reconnect Drive to resume syncing.")
    for record in manifest["files"]:
        if record["path"] != SECRET_ENTRY:
            _mtime(staged / decode_member(record["path"]), record["mtime_ns"])


def restore_backup(
    archive: Path,
    *,
    name: str | None = None,
    path: Path | None = None,
    max_bytes: int | None = None,
    passphrase: str | None = None,
    skip_secrets: bool = False,
) -> RestoreResult:
    """Verify and prepare a KB in private staging before publishing and registering it."""
    if max_bytes is not None and not nonnegative_int(max_bytes):
        raise BackupError("max_bytes must be a nonnegative integer")
    budget = ByteBudget(max_bytes)
    try:
        with _open_archive(archive) as zf:
            manifest, members = _load_archive(zf, budget)
            includes_secrets = manifest["includes_secrets"] and not skip_secrets
            if includes_secrets and not passphrase:
                raise BackupPassphraseRequired(
                    "A passphrase is required to restore encrypted credentials"
                )
            name = valid_name(manifest["kb_name"] if name is None else name)
            target = config.resolve_init_kb_dir(name, None if path is None else os.fspath(path))
            _check_target(name, target)
            target.parent.mkdir(parents=True, exist_ok=True)
            staged = target.with_name(f"{target.name}.restore-{uuid.uuid4().hex}")
            staged.mkdir(mode=0o700)
            try:
                _check_payload(
                    zf,
                    manifest,
                    members,
                    budget,
                    dest=staged,
                    passphrase=passphrase if includes_secrets else None,
                )
                warnings = [
                    f"Backup skipped {item['path']!r}: {item['reason']}"
                    for item in manifest["skipped"]
                ]
                _prepare_restored_tree(staged, target, manifest, includes_secrets, warnings)
                _check_target(name, target)
                existed = target.is_dir()
                # Windows cannot os.replace onto an existing directory, even empty.
                if existed:
                    target.rmdir()
                try:
                    os.replace(staged, target)
                    try:
                        config.register_kb_alias(name, target)
                    except Exception:
                        shutil.rmtree(target)
                        raise
                except Exception:
                    if existed:
                        target.mkdir(exist_ok=True)
                    raise
            finally:
                if staged.exists():
                    shutil.rmtree(staged)
        return RestoreResult(name, target, includes_secrets, warnings)
    except BackupError:
        raise
    except (OSError, ValueError, sqlite3.Error, LockException) as exc:
        raise BackupError(f"Could not restore backup: {exc}") from exc
