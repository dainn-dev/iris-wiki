"""Shared ZIP member naming, validation and streaming for OpenKB backups."""

from __future__ import annotations

import hashlib
import ntpath
import os
import re
import stat
from copy import copy
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import PureWindowsPath
from typing import BinaryIO, Callable, Protocol, TypeGuard
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

from openkb import config

BACKUP_FORMAT_VERSION = 1
BACKUP_SUFFIX = ".okb.zip"
MANIFEST = "manifest.json"
SECRET_ENTRY = "secrets.enc"
SECRET_PATHS = frozenset({".env", ".openkb/connectors/gdrive-sa.json"})
CHUNK_SIZE = 1024 * 1024


class BackupError(ValueError):
    """A backup could not be created, read, verified, or restored."""


class BackupPassphraseRequired(BackupError):
    """Encrypted credentials require a passphrase."""


class BackupPassphraseInvalid(BackupError):
    """The given passphrase could not decrypt the archive's encrypted credentials."""


class BackupPartialRequired(BackupError):
    """Unreadable source data requires explicit consent to omit it."""


class BackupConflict(BackupError):
    """A restore name or target is already in use."""


class BackupSizeLimit(BackupError):
    """The archive exceeds its expansion budget."""


def is_secret(path: str) -> bool:
    # Include case variants so a backup made on POSIX cannot land plaintext
    # credentials on a case-insensitive Windows filesystem.
    return path.lower() in SECRET_PATHS


def _windows_reserved(component: str) -> bool:
    # ntpath is available on POSIX too; isreserved was added in Python 3.13.
    check = getattr(ntpath, "isreserved", None)
    return check(component) if check is not None else PureWindowsPath(component).is_reserved()


def path_parts(value: str, *, windows: bool | None = None) -> tuple[str, ...]:
    """Split a safe relative archive path; ``windows`` defaults to the host OS."""
    parts = tuple(value.split("/"))
    if (
        "\\" in value
        or "\0" in value
        or any(part in ("", ".", "..") or PureWindowsPath(part).drive for part in parts)
    ):
        raise BackupError(f"Unsafe archive path: {value!r}")
    # Names Windows cannot represent are legal on POSIX (e.g. ``What is X?.pdf``)
    # and must still be backed up and restored there; only a Windows host,
    # which cannot create them, refuses the archive.
    if (os.name == "nt" if windows is None else windows) and any(
        part.endswith((" ", "."))
        or any(ch in '<>:"|?*' or ord(ch) < 32 for ch in part)
        or _windows_reserved(part)
        for part in parts
    ):
        raise BackupError(
            f"Archive path cannot be created on Windows: {value!r}. "
            "Rename it on the source machine and back up again, or restore on Linux/macOS."
        )
    return parts


def encode_member(path: str) -> str:
    """Reserve root-level secrets.enc without sacrificing a real file of that name."""
    root = path_parts(path)[0]
    return "~" + path if root.startswith("~") or root.lower() == SECRET_ENTRY else path


def decode_member(path: str) -> str:
    logical = path[1:] if path.startswith("~") else path
    if encode_member(logical) != path:
        raise BackupError(f"Invalid KB member path: {path!r}")
    return logical


def valid_name(name: str) -> str:
    name = config.validate_kb_name(name)
    if _windows_reserved(name):
        raise BackupError(f"KB name is reserved on Windows: {name!r}")
    return name


def nonnegative_int(value: object) -> TypeGuard[int]:
    return type(value) is int and value >= 0


def validate_manifest(manifest: object, *, source_is_absolute: Callable[[str, str], bool]) -> dict:
    if not isinstance(manifest, dict):
        raise BackupError("Invalid backup manifest: expected a JSON object")
    version = manifest.get("format_version")
    if not nonnegative_int(version) or version == 0:
        raise BackupError("Invalid backup manifest format_version")
    if version > BACKUP_FORMAT_VERSION:
        raise BackupError(f"Backup format version {version} is newer than this OpenKB supports")
    name = manifest.get("kb_name")
    if not isinstance(name, str) or valid_name(name) != name:
        raise BackupError("Invalid backup manifest KB name")
    release, created = manifest.get("openkb_version"), manifest.get("created_at")
    if not isinstance(release, str) or not release or not isinstance(created, str):
        raise BackupError("Invalid backup manifest version or creation timestamp")
    if datetime.fromisoformat(created.replace("Z", "+00:00")).utcoffset() != timedelta(0):
        raise BackupError("Backup manifest creation timestamp must be in UTC")
    platform, source = manifest.get("source_platform"), manifest.get("source_kb_dir")
    if (
        platform not in ("nt", "posix")
        or not isinstance(source, str)
        or not source_is_absolute(source, platform)
    ):
        raise BackupError("Invalid backup manifest source platform or directory")

    files = manifest.get("files")
    directories = manifest.get("directories")
    if not isinstance(files, list) or not isinstance(directories, list):
        raise BackupError("Invalid backup manifest files or directories list")
    listed = set()
    total = 0
    for record in files:
        if not isinstance(record, dict):
            raise BackupError("Invalid backup manifest file record")
        path, size, digest = record.get("path"), record.get("size"), record.get("sha256")
        if (
            not isinstance(path, str)
            or path in listed
            or not nonnegative_int(size)
            or not isinstance(digest, str)
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or type(record.get("mtime_ns")) is not int
        ):
            raise BackupError("Invalid backup manifest file record")
        if path != SECRET_ENTRY and is_secret(decode_member(path)):
            raise BackupError("Backup contains a plaintext credential member")
        listed.add(path)
        total += size
    for path in directories:
        if not isinstance(path, str) or path in listed:
            raise BackupError("Invalid backup manifest directory record")
        if is_secret(decode_member(path)):
            raise BackupError("Invalid backup manifest credential path")
        listed.add(path)
    if (
        not nonnegative_int(manifest.get("file_count"))
        or manifest["file_count"] != len(files)
        or not nonnegative_int(manifest.get("total_bytes"))
        or manifest["total_bytes"] != total
    ):
        raise BackupError("Backup manifest file count or byte total does not match its file list")

    included = manifest.get("includes_secrets")
    secrets = manifest.get("secrets")
    if type(included) is not bool or not isinstance(secrets, dict):
        raise BackupError("Invalid backup manifest secrets metadata")
    secret_files = secrets.get("files")
    if (
        secrets.get("included") is not included
        or secrets.get("encrypted") is not included
        or not isinstance(secret_files, list)
        or any(not isinstance(path, str) or not is_secret(path) for path in secret_files)
        or len(set(secret_files)) != len(secret_files)
        or bool(secret_files) != included
        or (SECRET_ENTRY in listed) != included
    ):
        raise BackupError("Invalid backup manifest secrets metadata")
    skipped = manifest.get("skipped")
    if not isinstance(skipped, list) or any(
        not isinstance(record, dict)
        or not isinstance(record.get("path"), str)
        or record.get("reason") not in ("symlink", "unreadable", "secrets excluded")
        for record in skipped
    ):
        raise BackupError("Invalid backup manifest skipped list")
    _check_tree(files, directories, secret_files)
    return manifest


def _check_tree(files: list[dict], directories: list[str], secret_files: list[str]) -> None:
    """Reject file/dir conflicts and Windows case aliases before extraction."""
    seen: dict[tuple[str, ...], tuple[tuple[str, ...], bool]] = {}

    def add(path: str, directory: bool) -> None:
        parts = path_parts(path)
        for end in range(1, len(parts) + 1):
            prefix = parts[:end]
            key = tuple(part.upper() for part in prefix) if os.name == "nt" else prefix
            value = (prefix, directory or end < len(parts))
            if key in seen and seen[key] != value:
                raise BackupError(f"Conflicting archive paths at {path!r}")
            seen[key] = value

    # Secret file records share the same local tree, not the ZIP namespace.
    for path in directories:
        add(decode_member(path), True)
    for record in files:
        if record["path"] != SECRET_ENTRY:
            add(decode_member(record["path"]), False)
    for path in secret_files:
        add(path, False)


def index_members(zf: ZipFile, manifest: dict, *, max_bytes: int | None) -> dict[str, ZipInfo]:
    members = {}
    prefix = f"kbs/{manifest['kb_name']}/"
    for info in zf.infolist():
        name = info.orig_filename  # filename can strip NULs or translate backslashes
        path_parts(name.removesuffix("/"))
        mode = stat.S_IFMT(info.external_attr >> 16)
        expected_mode = stat.S_IFDIR if info.is_dir() else stat.S_IFREG
        if (
            mode not in (0, expected_mode)
            or (info.is_dir() and info.file_size != 0)
            or info.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
            or info.flag_bits & 1
        ):
            raise BackupError(f"Unsupported archive member: {name!r}")
        if name != MANIFEST and not name.startswith(prefix):
            raise BackupError("Backup must contain exactly one KB matching the manifest's kb_name")
        if name in members:
            raise BackupError(f"Duplicate archive member: {name!r}")
        members[name] = info
    _check_limit(sum(info.file_size for info in members.values()), max_bytes)
    expected = {MANIFEST, prefix}
    expected.update(prefix + path + "/" for path in manifest["directories"])
    for record in manifest["files"]:
        name = prefix + record["path"]
        expected.add(name)
        if name in members and members[name].file_size != record["size"]:
            raise BackupError(f"Archive size mismatch for {name!r}")
    if missing := expected - members.keys():
        raise BackupError(f"Missing archive member: {min(missing)!r}")
    if extra := members.keys() - expected:
        raise BackupError(f"Unlisted archive member: {min(extra)!r}")
    return members


def _check_limit(size: int, max_bytes: int | None) -> None:
    if max_bytes is not None and size > max_bytes:
        raise BackupSizeLimit(f"Backup exceeds the uncompressed size limit ({max_bytes} bytes)")


@dataclass
class ByteBudget:
    """Count streamed bytes separately from the preflight ZIP header sizes."""

    limit: int | None
    consumed: int = 0

    def charge(self, size: int) -> None:
        self.consumed += size
        _check_limit(self.consumed, self.limit)


def stream_member(
    zf: ZipFile, info: ZipInfo, budget: ByteBudget, dest: BinaryIO | None = None
) -> str:
    # ZipExtFile otherwise stops when the declared number of bytes is reached,
    # even if there's more data. Give it room for one extra byte so a forged
    # size/CRC matching a prefix fails instead of silently truncating the file.
    readable = copy(info)
    readable.file_size += 1
    digest = hashlib.sha256()
    size = 0
    with zf.open(readable) as source:
        while chunk := source.read(CHUNK_SIZE):
            size += len(chunk)
            budget.charge(len(chunk))
            if size > info.file_size:
                raise BackupError(f"Archive size mismatch for {info.orig_filename!r}")
            digest.update(chunk)
            if dest is not None:
                dest.write(chunk)
    if size != info.file_size:
        raise BackupError(f"Archive size mismatch for {info.orig_filename!r}")
    return digest.hexdigest()


class _ReadableBytes(Protocol):
    def read(self, size: int = ...) -> bytes: ...


def write_member(
    zf: ZipFile,
    name: str,
    source: _ReadableBytes,
    mtime_ns: int,
    *,
    compression: int = ZIP_DEFLATED,
) -> dict:
    """Write a file and hash the exact bytes written, in one pass."""
    info = ZipInfo(name)
    info.compress_type = compression
    info.external_attr = (stat.S_IFREG | 0o600) << 16
    size = 0
    digest = hashlib.sha256()
    with zf.open(info, "w", force_zip64=True) as out:
        while chunk := source.read(CHUNK_SIZE):
            out.write(chunk)
            digest.update(chunk)
            size += len(chunk)
    return {"size": size, "sha256": digest.hexdigest(), "mtime_ns": mtime_ns}
