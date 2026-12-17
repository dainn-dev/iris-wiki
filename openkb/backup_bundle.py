"""Portable whole-installation backups composed of independent v1 KB archives."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from portalocker import LockException

from openkb import __version__, config
from openkb import _backup_global as global_state
from openkb._backup_archive import (
    MANIFEST,
    BackupConflict,
    BackupError,
    BackupPartialRequired,
    BackupPassphraseRequired,
    BackupSizeLimit,
    ByteBudget,
    nonnegative_int,
    path_parts,
    stream_member,
    valid_name,
    write_member,
)
from openkb._backup_global import ENV_FILE, GLOBAL_SECRETS, SETTINGS, SKILLS, USERS_FILE
from openkb._backup_pageindex import PLATFORM_FLAVORS, source_is_absolute
from openkb._backup_secrets import MAX_SECRET_ENTRY_BYTES, SecretFile, decrypt_secrets
from openkb.auth_store import AuthError
from openkb.backup import (
    BACKUP_SUFFIX,
    RestoreResult,
    _check_digest,
    _check_payload,
    _load_archive,
    _open_archive,
    create_backup,
    read_manifest,
    restore_backup,
)

BUNDLE_FORMAT_VERSION = 1
BUNDLE_MANIFEST = "bundle.json"
_MAX_MANIFEST_BYTES = 32 * 1024 * 1024


@dataclass
class FullRestoreResult(global_state.GlobalChanges):
    restored_kbs: list[RestoreResult] = field(default_factory=list)
    skipped_kbs: list[dict[str, str]] = field(default_factory=list)


def _kb_member(name: str) -> str:
    return f"kbs/{name}{BACKUP_SUFFIX}"


def _visibility_candidates(root: Path) -> list[tuple[str, Path]]:
    # Mirror api_kbs._list_knowledge_bases without loading the REST stack.
    # Leave stale registry paths in the candidate list for explicit reporting.
    children = (
        [
            (child.name, child.resolve())
            for child in sorted(root.iterdir())
            if child.is_dir() and config._is_kb_dir(child)
        ]
        if root.is_dir()
        else []
    )
    names = {name for name, _ in children}
    paths = {path for _, path in children}
    return children + [
        (name, path)
        for name, path in config.registered_kbs()
        if name not in names and path not in paths
    ]


def list_backup_kbs() -> list[tuple[str, Path]]:
    """List visible KBs in UI order, including registered entries needing a check."""
    return _visibility_candidates(config.kb_root_dir())


def _registry_paths(settings: dict) -> Iterator[tuple[str, Path]]:
    aliases = settings.get("kb_aliases")
    if isinstance(aliases, dict):
        for name, raw in aliases.items():
            if isinstance(name, str) and isinstance(raw, str):
                yield name, Path(raw).expanduser().resolve()
    known = settings.get("known_kbs")
    if isinstance(known, list):
        for raw in known:
            if isinstance(raw, str):
                path = Path(raw).expanduser().resolve()
                yield path.name, path


def _source_issue(name: str, path: Path) -> str | None:
    try:
        path.stat()
        if not config._is_kb_dir(path):
            return "not a knowledge base directory"
        for directory in (path, path / ".openkb", path / "wiki"):
            list(directory.iterdir())
        if valid_name(name) != name:
            return "name is not portable"
    except FileNotFoundError:
        return "directory is missing"
    except (OSError, ValueError) as exc:
        return f"unreadable or invalid: {exc}"
    return None


def _sources(root: Path, settings: dict) -> tuple[list[tuple[str, Path]], list[dict]]:
    candidates = _visibility_candidates(root)
    included = {path for _, path in candidates}
    good, skipped = [], []
    for name, path in candidates:
        if reason := _source_issue(name, path):
            skipped.append({"name": name, "path": str(path), "reason": reason})
        else:
            good.append((name, path))
    # The UI hides colliding registry entries. Even a hidden ghost must not
    # disappear silently (e.g. a stale alias shadowed by a new root child).
    for name, path in _registry_paths(settings):
        if path not in included:
            included.add(path)
            if reason := _source_issue(name, path):
                skipped.append({"name": name, "path": str(path), "reason": reason})
    return good, skipped


def _default_path(settings: dict) -> Path | None:
    raw = settings.get("default_kb")
    return Path(raw).expanduser().resolve() if isinstance(raw, str) and raw else None


def _describe_skipped(items: list[dict]) -> str:
    return "; ".join(f"{item['name']!r} ({item['path']}): {item['reason']}" for item in items)


def create_full_backup(
    dest: Path,
    *,
    include_secrets: bool = True,
    passphrase: str | None = None,
    allow_partial: bool = False,
    _expected_sources: list[tuple[str, Path]] | None = None,
) -> dict:
    """Snapshot the installation, verify the bundle, and publish it atomically."""
    try:
        dest = dest.absolute()
        settings, secrets, omitted = global_state.snapshot_config(include_secrets=include_secrets)
        root = config.kb_root_dir()
        kbs, skipped = _sources(root, settings or {})
        if _expected_sources is not None and kbs != _expected_sources:
            raise BackupConflict("The backup sources changed while preparing the backup; retry.")
        if skipped and not allow_partial:
            raise BackupPartialRequired(
                f"Cannot back up all KBs; use --allow-partial: {_describe_skipped(skipped)}"
            )
        resolved = dest.resolve()
        if (
            any(resolved.is_relative_to(path) for _, path in kbs)
            or resolved.is_relative_to(global_state.skills_root().resolve())
            or resolved
            in {
                config.GLOBAL_CONFIG_PATH.resolve(),
                (config.GLOBAL_CONFIG_DIR / ENV_FILE).resolve(),
                (config.GLOBAL_CONFIG_DIR / USERS_FILE).resolve(),
                (config.GLOBAL_CONFIG_DIR / "global.lock").resolve(),
            }
        ):
            raise BackupError("Bundle output must be outside all source KBs and global state files")
        default = _default_path(settings or {})
        default_name = next((name for name, path in kbs if path == default), None)
        manifest: dict = {
            "format_version": BUNDLE_FORMAT_VERSION,
            "openkb_version": __version__,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "source_platform": os.name,
            "kb_root": str(root),
            "default_kb": default_name,
            "kbs": [],
            "skipped": skipped,
        }
        with tempfile.TemporaryDirectory(prefix=".openkb-backup-", dir=dest.parent) as temp:
            work = Path(temp)
            bundle = work / "bundle.zip"
            with ZipFile(bundle, "w", compression=ZIP_STORED, allowZip64=True) as zf:
                manifest["global"] = global_state.write_global(
                    zf,
                    work,
                    settings,
                    secrets,
                    omitted,
                    passphrase=passphrase,
                    version=BUNDLE_FORMAT_VERSION,
                    allow_partial=allow_partial,
                )
                inner = work / "inner.zip"
                for name, path in kbs:
                    kb = create_backup(
                        path,
                        inner,
                        name=name,
                        include_secrets=include_secrets,
                        passphrase=passphrase,
                        allow_partial=allow_partial,
                    )
                    member = _kb_member(name)
                    with inner.open("rb") as source:
                        record = write_member(zf, member, source, 0, compression=ZIP_STORED)
                    inner.unlink()
                    manifest["kbs"].append(
                        {
                            "name": name,
                            "path": member,
                            "source_path": str(path),
                            "includes_secrets": kb["includes_secrets"],
                            "skipped": kb["skipped"],
                            **record,
                        }
                    )
                manifest["includes_secrets"] = bool(secrets) or any(
                    kb["includes_secrets"] for kb in manifest["kbs"]
                )
                data = json.dumps(manifest, indent=2).encode("utf-8")
                zf.writestr(BUNDLE_MANIFEST, data)
                # Catch accidental manifest corruption independently of the ZIP CRC.
                # This is not a signature; an attacker can rewrite unkeyed hashes.
                zf.comment = hashlib.sha256(data).hexdigest().encode("ascii")
            verify_full_backup(bundle, passphrase=passphrase)
            os.replace(bundle, dest)
        return manifest
    except BackupError:
        raise
    except (OSError, ValueError, RuntimeError, LockException, RecursionError, AuthError) as exc:
        raise BackupError(f"Could not create installation backup: {exc}") from exc


def _records(value: object) -> list[dict]:
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise BackupError("Invalid bundle manifest record list")
    return value


def _check_skipped(value: object, *, kb: bool = False) -> None:
    fields = ("name", "path", "reason") if kb else ("path", "reason")
    for item in _records(value):
        if any(not isinstance(item.get(key), str) or not item[key] for key in fields):
            raise BackupError("Invalid bundle manifest skipped record")


def _record_path(record: dict) -> str:
    name, digest = record.get("path"), record.get("sha256")
    if (
        not isinstance(name, str)
        or not nonnegative_int(record.get("size"))
        or not isinstance(digest, str)
        or re.fullmatch(r"[a-f0-9]{64}", digest) is None
        or type(record.get("mtime_ns")) is not int
    ):
        raise BackupError("Invalid bundle manifest file record")
    path_parts(name)
    return name


def _name_key(name: str) -> str:
    return name.upper() if os.name == "nt" else name


def _bundle_records(manifest: object) -> tuple[dict, dict[str, int]]:
    if not isinstance(manifest, dict):
        raise BackupError("Invalid bundle manifest: expected a JSON object")
    version = manifest.get("format_version")
    if type(version) is not int or version != BUNDLE_FORMAT_VERSION:
        raise BackupError(f"Unsupported bundle format version: {version!r}")
    platform, root = manifest.get("source_platform"), manifest.get("kb_root")
    release, created = manifest.get("openkb_version"), manifest.get("created_at")
    if (
        not isinstance(platform, str)
        or not isinstance(root, str)
        or not source_is_absolute(root, platform)
        or not isinstance(release, str)
        or not release
        or not isinstance(created, str)
        or datetime.fromisoformat(created.replace("Z", "+00:00")).utcoffset() != timedelta(0)
    ):
        raise BackupError("Invalid bundle manifest metadata")

    expected: dict[str, int] = {}
    normalized: set[str] = set()

    def add(path: str, size: int) -> None:
        key = _name_key(path.rstrip("/"))
        if key in normalized:
            raise BackupError(f"Duplicate or conflicting bundle path {path!r}")
        normalized.add(key)
        expected[path] = size

    kbs = _records(manifest.get("kbs"))
    names = set()
    for kb in kbs:
        name, source = kb.get("name"), kb.get("source_path")
        if (
            not isinstance(name, str)
            or name != valid_name(name)
            or _record_path(kb) != _kb_member(name)
            or not isinstance(source, str)
            or not source_is_absolute(source, platform)
            or type(kb.get("includes_secrets")) is not bool
        ):
            raise BackupError("Invalid bundle KB record")
        _check_skipped(kb.get("skipped"))
        add(kb["path"], kb["size"])
        names.add(name)
    default = manifest.get("default_kb")
    if "default_kb" not in manifest or (
        default is not None and (not isinstance(default, str) or default not in names)
    ):
        raise BackupError("Invalid bundle default_kb name")
    _check_skipped(manifest.get("skipped"), kb=True)

    section = manifest.get("global")
    if not isinstance(section, dict) or not isinstance(section.get("directories"), list):
        raise BackupError("Invalid bundle global section")
    _check_skipped(section.get("skipped"))
    directories = set()
    for path in section["directories"]:
        if not isinstance(path, str) or not path.startswith(SKILLS) or not path.endswith("/"):
            raise BackupError("Invalid bundle global directory record")
        path_parts(path[:-1])
        directories.add(path)
        add(path, 0)
    files = _records(section.get("files"))
    for record in files:
        path = _record_path(record)
        if path == SETTINGS:
            limit = global_state.MAX_SETTINGS_BYTES
        elif path == GLOBAL_SECRETS:
            limit = MAX_SECRET_ENTRY_BYTES
        elif path.startswith(SKILLS):
            limit = record["size"]
        else:
            raise BackupError(f"Invalid bundle global file {path!r}")
        if record["size"] > limit:
            raise BackupError(f"Bundle member exceeds its size limit: {path!r}")
        add(path, record["size"])
    for path in expected:
        if path.startswith(SKILLS) and path != SKILLS:
            if path.rstrip("/").rsplit("/", 1)[0] + "/" not in directories:
                raise BackupError(f"Missing parent directory for bundle member {path!r}")
    global_state.manifest_secret_files(section)
    secrets = GLOBAL_SECRETS in expected or any(kb["includes_secrets"] for kb in kbs)
    if manifest.get("includes_secrets") is not secrets:
        raise BackupError("Invalid bundle secrets metadata")
    return manifest, expected


def _load_bundle(zf: ZipFile, budget: ByteBudget) -> tuple[dict, dict[str, ZipInfo]]:
    members: dict[str, ZipInfo] = {}
    if budget.limit is not None and sum(info.file_size for info in zf.infolist()) > budget.limit:
        raise BackupSizeLimit(f"Backup exceeds the uncompressed size limit ({budget.limit} bytes)")
    for info in zf.infolist():
        name = info.orig_filename
        path_parts(name.removesuffix("/"))
        mode = stat.S_IFMT(info.external_attr >> 16)
        if (
            info.compress_type != ZIP_STORED
            or info.flag_bits & 1
            or mode not in (0, stat.S_IFDIR if info.is_dir() else stat.S_IFREG)
        ):
            raise BackupError(f"Unsupported bundle archive member {name!r}")
        if name in members:
            raise BackupError(f"Duplicate archive member {name!r}")
        members[name] = info
    manifest_info = members.get(BUNDLE_MANIFEST)
    if manifest_info is None or manifest_info.file_size > _MAX_MANIFEST_BYTES:
        raise BackupError("Missing or oversized bundle.json")
    with io.BytesIO() as buffer:
        digest = stream_member(zf, manifest_info, budget, buffer)
        if zf.comment != digest.encode("ascii"):
            raise BackupError("SHA-256 mismatch for bundle.json")
        manifest, expected = _bundle_records(json.loads(buffer.getvalue()))
    expected[BUNDLE_MANIFEST] = manifest_info.file_size
    if missing := expected.keys() - members.keys():
        raise BackupError(f"Missing archive member: {min(missing)!r}")
    if extra := members.keys() - expected.keys():
        raise BackupError(f"Unlisted archive member: {min(extra)!r}")
    for name, size in expected.items():
        if members[name].file_size != size or members[name].compress_size != size:
            raise BackupError(f"Archive size mismatch for {name!r}")
    return manifest, members


def read_backup_info(archive: Path) -> dict:
    """Return {'kind': 'kb' | 'bundle', 'manifest': ...}, without a passphrase."""
    with _open_archive(archive) as zf:
        if BUNDLE_MANIFEST in zf.namelist():
            manifest, _ = _load_bundle(zf, ByteBudget(None))
            return {"kind": "bundle", "manifest": manifest}
        if MANIFEST not in zf.namelist():
            raise BackupError("Missing backup manifest.json or bundle.json")
    return {"kind": "kb", "manifest": read_manifest(archive)}


@dataclass
class _Preflight:
    manifest: dict
    settings: dict | None = None
    secrets: dict[str, SecretFile] = field(default_factory=dict)
    skills: Path | None = None


def _read_global(
    zf: ZipFile,
    members: dict[str, ZipInfo],
    budget: ByteBudget,
    work: Path,
    result: _Preflight,
    *,
    passphrase: str | None,
    extract: bool,
) -> None:
    section = result.manifest["global"]
    for name in section["directories"]:
        stream_member(zf, members[name], budget)
        if extract:
            (work / name).mkdir(parents=True, exist_ok=True)
            result.skills = work / SKILLS
    for record in section["files"]:
        name = record["path"]
        info = members[name]
        if name in (SETTINGS, GLOBAL_SECRETS):
            with io.BytesIO() as data:
                _check_digest(record, stream_member(zf, info, budget, data))
                if name == SETTINGS:
                    result.settings = global_state.load_settings(data.getvalue())
                    if result.settings.keys() & global_state.MACHINE_KEYS:
                        raise BackupError("Bundle settings contain machine-local registry keys")
                elif passphrase:
                    result.secrets = decrypt_secrets(
                        data.getvalue(),
                        passphrase,
                        global_state.GLOBAL_SECRET_SCOPE,
                        BUNDLE_FORMAT_VERSION,
                        global_state.manifest_secret_files(section),
                    )
                    global_state.validate_account_snapshot(result.secrets)
        elif extract:
            target = work / name
            with target.open("xb") as out:
                _check_digest(record, stream_member(zf, info, budget, out))
            os.utime(target, ns=(record["mtime_ns"], record["mtime_ns"]))
        else:
            _check_digest(record, stream_member(zf, info, budget))


@contextmanager
def _preflight(
    archive: Path,
    temp_parent: Path,
    *,
    passphrase: str | None,
    restore: bool = False,
    skip_secrets: bool = False,
    max_bytes: int | None = None,
) -> Iterator[tuple[_Preflight, Path]]:
    budget = ByteBudget(max_bytes)
    try:
        with tempfile.TemporaryDirectory(prefix=".openkb-bundle-", dir=temp_parent) as temp:
            work = Path(temp)
            with _open_archive(archive) as zf:
                manifest, members = _load_bundle(zf, budget)
                if restore and manifest["includes_secrets"] and not (passphrase or skip_secrets):
                    raise BackupPassphraseRequired(
                        "A passphrase is required to restore encrypted credentials"
                    )
                passphrase = None if skip_secrets else passphrase
                result = _Preflight(manifest)
                _read_global(
                    zf, members, budget, work, result, passphrase=passphrase, extract=restore
                )
                for index, kb in enumerate(manifest["kbs"]):
                    path = work / f"{index}{BACKUP_SUFFIX}"
                    with path.open("xb") as out:
                        _check_digest(kb, stream_member(zf, members[kb["path"]], budget, out))
                    with _open_archive(path) as inner:
                        header, entries = _load_archive(inner, budget)
                        if (
                            header["kb_name"] != kb["name"]
                            or header["source_kb_dir"] != kb["source_path"]
                            or header["source_platform"] != manifest["source_platform"]
                            or header["includes_secrets"] != kb["includes_secrets"]
                            or header["skipped"] != kb["skipped"]
                        ):
                            raise BackupError(
                                f"Inner manifest does not match bundle record for {kb['name']!r}"
                            )
                        _check_payload(inner, header, entries, budget, passphrase=passphrase)
                    if not restore:
                        path.unlink()
            yield result, work
    except BackupError:
        raise
    except (OSError, ValueError, RuntimeError, LockException) as exc:
        raise BackupError(f"Could not process installation backup: {exc}") from exc


def verify_full_backup(archive: Path, *, passphrase: str | None = None) -> dict:
    """Verify the outer archive and each inner KB; authenticate secrets if keyed."""
    with _preflight(archive, archive.absolute().parent, passphrase=passphrase) as (result, _):
        return result.manifest


def _temp_parent(root: Path) -> Path:
    # No directory creation before preflight. Stage on the destination volume,
    # using the nearest existing ancestor if the requested root is new.
    for path in (root, *root.parents):
        if path.is_dir():
            return path
        if path.exists():
            raise BackupError(f"Restore root is not a directory: {path}")
    raise BackupError(f"Cannot locate an existing parent of restore root: {root}")


def _target_conflicts(root: Path, kbs: list[dict], settings: dict) -> dict[str, str]:
    occupied = {_name_key(name) for name, _ in list_backup_kbs()}
    occupied.update(_name_key(name) for name, _ in _registry_paths(settings))
    conflicts = {}
    for kb in kbs:
        name = kb["name"]
        target = root / name
        if _name_key(name) in occupied:
            conflicts[name] = "name is already taken"
        elif os.path.lexists(target):
            conflicts[name] = f"target already exists: {target}"
    return conflicts


def _apply(
    preflight: _Preflight,
    work: Path,
    root: Path,
    *,
    passphrase: str | None,
    skip_secrets: bool,
    skip_existing: bool,
    overwrite_global: bool,
) -> FullRestoreResult:
    manifest = preflight.manifest
    settings = config.load_global_config()
    conflicts = _target_conflicts(root, manifest["kbs"], settings)
    if conflicts and not skip_existing:
        details = "; ".join(f"{name!r}: {reason}" for name, reason in conflicts.items())
        raise BackupConflict(f"Restore conflicts; use --skip-existing: {details}")
    global_state.preflight_global(
        preflight.settings, preflight.secrets, preflight.skills, overwrite=overwrite_global
    )
    result = FullRestoreResult(skipped_kbs=list(manifest["skipped"]))
    result.skipped_kbs.extend(
        {"name": kb["name"], "path": kb["source_path"], "reason": conflicts[kb["name"]]}
        for kb in manifest["kbs"]
        if kb["name"] in conflicts
    )
    for item in manifest["global"]["skipped"]:
        result.warnings.append(f"Backup excluded global {item['path']!r}: {item['reason']}")
    if skip_secrets and (names := global_state.manifest_secret_files(manifest["global"])):
        result.warnings.append(f"Global secrets not restored (--skip-secrets): {', '.join(names)}.")
    pending = [kb["name"] for kb in manifest["kbs"] if kb["name"] not in conflicts]
    stage = "KB restore"
    try:
        source_flavor = PLATFORM_FLAVORS[manifest["source_platform"]]
        original_root = source_flavor(manifest["kb_root"])
        for index, kb in enumerate(manifest["kbs"]):
            name = kb["name"]
            if name in conflicts:
                continue
            staged = work / f"{index}{BACKUP_SUFFIX}"
            stage = f"restoring KB {name!r}"
            restored = restore_backup(
                staged, path=root / name, passphrase=passphrase, skip_secrets=skip_secrets
            )
            result.restored_kbs.append(restored)
            pending.remove(name)
            staged.unlink()
            if source_flavor(kb["source_path"]).parent != original_root:
                result.warnings.append(
                    f"KB {name!r} moved from off-root path {kb['source_path']} "
                    f"to {restored.kb_dir}."
                )
        stage = "merging global settings and secrets"
        restored_default = next(
            (kb.kb_dir for kb in result.restored_kbs if kb.name == manifest["default_kb"]), None
        )
        global_state.apply_global_config(
            preflight.settings,
            preflight.secrets,
            restored_default or _default_path(settings),
            update_default=bool(result.restored_kbs),
            overwrite=overwrite_global,
            changes=result,
        )
        stage = "restoring global skills"
        if preflight.skills is not None:
            global_state.apply_skills(preflight.skills, overwrite=overwrite_global, changes=result)
    except (OSError, ValueError, RuntimeError, LockException) as exc:
        raise BackupError(
            f"Installation restore stopped while {stage}: {exc}. "
            f"Restored KBs: {[kb.name for kb in result.restored_kbs]}; not restored: {pending}; "
            f"skipped: {[kb['name'] for kb in result.skipped_kbs]}. "
            f"Global settings applied: {result.global_keys_applied}; "
            f".env keys applied: {result.env_keys_applied}; "
            f"accounts restored: {result.users_applied}; skills applied: {result.skills_applied}."
        ) from exc
    result.warnings.extend(
        f"Kept existing global setting {key!r}." for key in result.global_keys_kept
    )
    result.warnings.extend(
        f"Kept existing global .env key {key!r}." for key in result.env_keys_kept
    )
    result.warnings.extend(
        f"Kept existing global skill entry {name!r}." for name in result.skills_kept
    )
    return result


def restore_full_backup(
    archive: Path,
    *,
    root: Path | None = None,
    passphrase: str | None = None,
    skip_secrets: bool = False,
    skip_existing: bool = False,
    overwrite_global: bool = False,
    max_bytes: int | None = None,
) -> FullRestoreResult:
    """Verify everything before applying complete KBs and merging global state.

    max_bytes limits aggregate streamed bytes (outer files plus expanded inner
    archives), not each KB independently. With no limit, use available disk.
    """
    if max_bytes is not None and not nonnegative_int(max_bytes):
        raise BackupError("max_bytes must be a nonnegative integer")
    try:
        target_root = config.kb_root_dir() if root is None else root.expanduser().resolve()
        parent = _temp_parent(target_root)
    except BackupError:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        raise BackupError(f"Invalid restore root: {exc}") from exc
    with _preflight(
        archive,
        parent,
        passphrase=passphrase,
        restore=True,
        skip_secrets=skip_secrets,
        max_bytes=max_bytes,
    ) as (preflight, work):
        return _apply(
            preflight,
            work,
            target_root,
            passphrase=passphrase,
            skip_secrets=skip_secrets,
            skip_existing=skip_existing,
            overwrite_global=overwrite_global,
        )
