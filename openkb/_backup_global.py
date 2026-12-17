"""Snapshot and restore the files shared by an OpenKB installation.

Covers what Phase 1 explicitly left outside a single-KB archive: the global
settings registry (``~/.config/openkb/global.yaml``), the global LLM
credentials (``~/.config/openkb/.env``), and user-global skills
(``~/.openkb/skills/``). Used by :mod:`openkb.backup_bundle`.
"""

from __future__ import annotations

import io
import os
import shutil
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile

import yaml
from dotenv import dotenv_values

from openkb import config
from openkb._backup_archive import (
    BackupError,
    BackupPartialRequired,
    BackupPassphraseRequired,
    path_parts,
    write_member,
)
from openkb._backup_secrets import MAX_SECRET_ENTRY_BYTES, SecretFile, encrypt_secrets
from openkb.auth_store import (
    AuthError,
    _auth_lock,
    _save_sessions,
    _write_private,
    validate_users_backup,
)
from openkb.backup import _linked

SETTINGS = "global/global.yaml"
GLOBAL_SECRETS = "global/secrets.enc"
SKILLS = "global/skills/"
ENV_FILE = ".env"
USERS_FILE = "users.yaml"
SECRET_FILES = (ENV_FILE, USERS_FILE)
# Outside the valid KB-name namespace (KB names never contain '/'), so the
# derived AES-GCM key/AAD can never collide with a real per-KB secrets.enc.
GLOBAL_SECRET_SCOPE = "openkb-installation/global"
# Registry/machine-local keys a bundle must never carry onto another machine
# (see config.registered_kbs / kb_root_dir): paths from the old install.
MACHINE_KEYS = frozenset({"known_kbs", "kb_aliases", "default_kb", "kb_root"})
MAX_SETTINGS_BYTES = 32 * 1024 * 1024


def skills_root() -> Path:
    """``~/.openkb/skills`` — same home-relative root as ``agent.skills``."""
    return Path("~/.openkb/skills").expanduser()


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _check_type(path: Path, *, directory: bool) -> os.stat_result | None:
    info = _lstat(path)
    check = stat.S_ISDIR if directory else stat.S_ISREG
    if info is not None and (_linked(info) or not check(info.st_mode)):
        kind = "directory" if directory else "file"
        raise BackupError(f"Expected a regular {kind}, found something else: {path}")
    return info


def load_settings(data: bytes) -> dict:
    try:
        value = yaml.safe_load(data)
    except (yaml.YAMLError, RecursionError):
        raise BackupError("Invalid global settings YAML") from None
    if value is None:
        return {}
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise BackupError("Invalid global settings: expected a mapping with string keys")
    return value


def _read_bounded(path: Path, limit: int) -> bytes:
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise BackupError(f"File exceeds the backup size limit: {path.name}")
    return data


def snapshot_config(
    *, include_secrets: bool
) -> tuple[dict | None, dict[str, SecretFile], list[dict]]:
    """Read global.yaml + (optionally) .env and users.yaml under locks."""
    with config._with_global_config_lock(), _auth_lock():
        settings = None
        if _check_type(config.GLOBAL_CONFIG_PATH, directory=False) is not None:
            settings = load_settings(_read_bounded(config.GLOBAL_CONFIG_PATH, MAX_SETTINGS_BYTES))
        secrets: dict[str, SecretFile] = {}
        skipped: list[dict] = []
        for filename in SECRET_FILES:
            path = config.GLOBAL_CONFIG_DIR / filename
            if not include_secrets:
                if _lstat(path) is not None:
                    skipped.append({"path": filename, "reason": "secrets excluded"})
                continue
            if (info := _check_type(path, directory=False)) is not None:
                data = _read_bounded(path, MAX_SECRET_ENTRY_BYTES)
                if filename == USERS_FILE:
                    try:
                        validate_users_backup(data)
                    except ValueError as exc:
                        raise BackupError(f"Cannot back up {USERS_FILE}: {exc}") from None
                secrets[filename] = SecretFile(data, info.st_mtime_ns)
        return settings, secrets, skipped


def write_global(
    zf: ZipFile,
    work: Path,
    settings: dict | None,
    secrets: dict[str, SecretFile],
    skipped: list[dict],
    *,
    passphrase: str | None,
    version: int,
    allow_partial: bool,
) -> dict:
    """Write the global section's members; returns its manifest fragment."""
    files: list[dict] = []
    directories: list[str] = []

    def write_bytes(name: str, data: bytes) -> None:
        files.append(
            {"path": name, **write_member(zf, name, io.BytesIO(data), 0, compression=ZIP_STORED)}
        )

    if settings is not None:
        portable = {key: value for key, value in settings.items() if key not in MACHINE_KEYS}
        write_bytes(SETTINGS, yaml.safe_dump(portable, allow_unicode=True).encode("utf-8"))
    if secrets:
        if not passphrase:
            raise BackupPassphraseRequired("A passphrase is required to back up global credentials")
        write_bytes(
            GLOBAL_SECRETS,
            encrypt_secrets(secrets, passphrase, GLOBAL_SECRET_SCOPE, version),
        )

    def omit(name: str, exc: Exception) -> None:
        if not allow_partial:
            raise BackupPartialRequired(
                f"Cannot archive global skill path {name!r}: {exc}"
            ) from exc
        skipped.append({"path": name, "reason": "unreadable or unsupported skill path"})

    def visit(path: Path, name: str) -> None:
        try:
            path_parts(name.rstrip("/"))
            info = path.lstat()
            if _linked(info):
                raise BackupError("symlinks and junctions are not backed up")
            is_dir = stat.S_ISDIR(info.st_mode)
            if is_dir:
                children = sorted(path.iterdir())
            elif not stat.S_ISREG(info.st_mode):
                raise BackupError("not a regular file or directory")
        except (OSError, BackupError) as exc:
            omit(name, exc)
            return
        if is_dir:
            directory = name.rstrip("/") + "/"
            zf.writestr(directory, b"")
            directories.append(directory)
            for child in children:
                visit(child, directory + child.name)
        else:
            # An archive writer cannot retract a partial ZIP member on read
            # failure, so stage the read fully before opening the member.
            with tempfile.TemporaryFile(dir=work) as staged:
                try:
                    with path.open("rb") as source:
                        shutil.copyfileobj(source, staged)
                except OSError as exc:
                    omit(name, exc)
                    return
                staged.seek(0)
                files.append(
                    {
                        "path": name,
                        **write_member(zf, name, staged, info.st_mtime_ns, compression=ZIP_STORED),
                    }
                )

    root = skills_root()
    if _lstat(root) is not None:
        visit(root, SKILLS)
    return {
        "files": files,
        "directories": directories,
        "skipped": skipped,
        "secret_files": sorted(secrets),
    }


def manifest_secret_files(section: dict) -> list[str]:
    """Old v1 bundles declared only the encrypted member, which held .env."""
    encrypted = any(record["path"] == GLOBAL_SECRETS for record in section["files"])
    names = section.get("secret_files", [ENV_FILE] if encrypted else [])
    if (
        not isinstance(names, list)
        or any(name not in SECRET_FILES for name in names)
        or len(set(names)) != len(names)
        or bool(names) != encrypted
    ):
        raise BackupError("Invalid global secret file metadata")
    return names


@dataclass
class GlobalChanges:
    users_applied: bool = False
    warnings: list[str] = field(default_factory=list)
    global_keys_applied: list[str] = field(default_factory=list)
    global_keys_kept: list[str] = field(default_factory=list)
    env_keys_applied: list[str] = field(default_factory=list)
    env_keys_kept: list[str] = field(default_factory=list)
    skills_applied: list[str] = field(default_factory=list)
    skills_kept: list[str] = field(default_factory=list)


def _env_values(data: bytes) -> dict[str, str | None]:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise BackupError("Global .env is not UTF-8") from None
    return dict(dotenv_values(stream=io.StringIO(text)))


def _env_plan(
    path: Path, secret: SecretFile, overwrite: bool
) -> tuple[dict[str, str], list[str], list[str]]:
    """Which backup .env keys are new/overwritten vs kept, target untouched until applied."""
    incoming = _env_values(secret.data)
    target = (
        _env_values(_read_bounded(path, MAX_SECRET_ENTRY_BYTES))
        if _check_type(path, directory=False) is not None
        else {}
    )
    keys = sorted(incoming)
    applied = [key for key in keys if overwrite or key not in target]
    kept = [key for key in keys if key not in applied]
    # A bare `KEY` (no `=value`) parses to None; store it as empty rather than
    # as a delete instruction for the shared merge writer below.
    values = {key: incoming[key] or "" for key in applied}
    return values, applied, kept


def validate_account_snapshot(
    secrets: dict[str, SecretFile], *, require_admin: bool = False
) -> None:
    if USERS_FILE in secrets:
        try:
            validate_users_backup(secrets[USERS_FILE].data, require_admin=require_admin)
        except ValueError as exc:
            raise BackupError(f"Invalid users.yaml in backup: {exc}") from None


def preflight_global(
    settings: dict | None,
    secrets: dict[str, SecretFile],
    staged_skills: Path | None,
    *,
    overwrite: bool,
) -> None:
    """Validate shapes and permissions WITHOUT writing anything."""
    if settings is not None:
        path = config.GLOBAL_CONFIG_PATH
        if _check_type(path, directory=False) is not None:
            load_settings(_read_bounded(path, MAX_SETTINGS_BYTES))
    if ENV_FILE in secrets:
        _env_plan(config.GLOBAL_CONFIG_DIR / ENV_FILE, secrets[ENV_FILE], overwrite)
    if USERS_FILE in secrets:
        existing = _check_type(config.GLOBAL_CONFIG_DIR / USERS_FILE, directory=False)
        if existing is None or overwrite:
            validate_account_snapshot(secrets, require_admin=True)
    if staged_skills is not None:
        root = skills_root()
        _check_type(root.parent, directory=True)
        _check_type(root, directory=True)
        if overwrite:
            for item in staged_skills.iterdir():
                info = _lstat(root / item.name)
                if info is not None and _linked(info):
                    raise BackupError(f"Refusing to overwrite linked global skill: {item.name!r}")


def _apply_env(secret: SecretFile, overwrite: bool, changes: GlobalChanges) -> None:
    # Module import (not by-name) so a test-monkeypatched GLOBAL_CONFIG_DIR is
    # honored by both this call site and the writer it invokes.
    from openkb import api_config

    path = config.GLOBAL_CONFIG_DIR / ENV_FILE
    values, applied, kept = _env_plan(path, secret, overwrite)
    if applied:
        api_config._merge_patch_env(path, dict(values))
    changes.env_keys_applied.extend(applied)
    changes.env_keys_kept.extend(kept)


def _apply_users(secret: SecretFile, overwrite: bool, result: GlobalChanges) -> None:
    path = config.GLOBAL_CONFIG_DIR / USERS_FILE
    try:
        with _auth_lock():
            if _lstat(path) is not None and not overwrite:
                result.warnings.append(
                    "Kept existing users.yaml; pass --overwrite-global to replace user accounts."
                )
                return
            _check_type(path, directory=False)
            # Clear existing sessions first so a crash before writing users.yaml
            # logs everyone out rather than letting pre-restore sessions hit new roles.
            if _check_type(config.GLOBAL_CONFIG_DIR / "sessions.json", directory=False) is not None:
                _save_sessions({})
            _write_private(USERS_FILE, secret.data)
    except AuthError as exc:
        raise BackupError(str(exc)) from None
    result.users_applied = True


def apply_global_config(
    settings: dict | None,
    secrets: dict[str, SecretFile],
    default: Path | None,
    *,
    update_default: bool,
    overwrite: bool,
    changes: GlobalChanges,
) -> None:
    """Merge global settings while preserving the destination's registry."""
    if not settings and not secrets and not update_default:
        return
    with config._with_global_config_lock():
        if settings or update_default:
            current = config._load_global_config_unlocked()
            applied = {
                key: value
                for key, value in (settings or {}).items()
                if overwrite or key not in current
            }
            kept = sorted((settings or {}).keys() - applied.keys())
            current.update(applied)
            if update_default:
                if default is None:
                    current.pop("default_kb", None)
                else:
                    current["default_kb"] = str(default)
            if applied or update_default:
                config._atomic_yaml_dump(config.GLOBAL_CONFIG_PATH, current)
            changes.global_keys_applied.extend(sorted(applied))
            changes.global_keys_kept.extend(kept)
        if ENV_FILE in secrets:
            _apply_env(secrets[ENV_FILE], overwrite, changes)
        if USERS_FILE in secrets:
            _apply_users(secrets[USERS_FILE], overwrite, changes)


def apply_skills(staged: Path, *, overwrite: bool, changes: GlobalChanges) -> None:
    """Copy restored global skill entries into place; kept ones are untouched."""
    root = skills_root()
    _check_type(root.parent, directory=True)
    _check_type(root, directory=True)
    root.mkdir(parents=True, exist_ok=True)
    for source in sorted(staged.iterdir()):
        target = root / source.name
        try:
            info = _lstat(target)
            if info is not None and not overwrite:
                changes.skills_kept.append(source.name)
                continue
            if info is not None and _linked(info):
                raise BackupError("refusing to overwrite a symlink or junction")
            with tempfile.TemporaryDirectory(prefix=".restore-skill-", dir=root) as work:
                staged_new = Path(work) / "new"
                if source.is_dir():
                    shutil.copytree(source, staged_new)
                else:
                    shutil.copy2(source, staged_new)
                if info is not None and info.st_mode & stat.S_IFMT(info.st_mode) == stat.S_IFDIR:
                    shutil.rmtree(target)
                elif info is not None:
                    target.unlink()
                os.replace(staged_new, target)
            changes.skills_applied.append(source.name)
        except (BackupError, OSError) as exc:
            raise BackupError(
                f"Could not restore global skill entry {source.name!r}: {exc}"
            ) from exc
