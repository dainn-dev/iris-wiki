"""Installation-wide identities and persistent sessions. No process-local auth cache."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Iterator, Literal

import yaml
from portalocker import LockException

from openkb import config
from openkb._auth_password import PasswordHash, hash_password, valid_password, verify_password
from openkb.locks import atomic_write_bytes, flock, funlock

logger = logging.getLogger(__name__)
Role = Literal["viewer", "editor", "admin"]
Mode = Literal["open", "token", "users"]
ROLES: tuple[Role, ...] = ("viewer", "editor", "admin")
ROLE_RANK: dict[str, int] = {role: i for i, role in enumerate(ROLES)}
_EMAIL = re.compile(
    r"[a-z0-9_+%-]+(?:\.[a-z0-9_+%-]+)*@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
)
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_SESSION_TTL = timedelta(days=14)
_REFRESH = timedelta(minutes=5)


class AuthError(Exception):
    """An error with a client-safe message (never include input or credentials)."""

    def __init__(self, code: str, detail: str, status: int = 400) -> None:
        super().__init__(detail)
        self.code = code
        self.status = status


def invalid_credentials() -> AuthError:
    return AuthError("invalid_credentials", "Invalid email or password.", 401)


def normalize_email(value: str) -> str:
    email = value.strip().lower()
    if len(email) > 254 or _EMAIL.fullmatch(email) is None or email.index("@") > 64:
        raise AuthError("invalid_email", "Enter a valid email address.")
    return email


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError
    return parsed.astimezone(timezone.utc)


def _session_ttl() -> timedelta:
    try:
        ttl = timedelta(hours=float(os.environ.get("OPENKB_SESSION_TTL_HOURS", "336")))
        if timedelta(0) < ttl <= datetime.max.replace(tzinfo=timezone.utc) - now_utc():
            return ttl
    except (ValueError, OverflowError):
        pass
    return _SESSION_TTL


@contextmanager
def _auth_lock() -> Iterator[None]:
    directory = config.GLOBAL_CONFIG_DIR
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "auth.lock").open("a+b") as handle:
            flock(handle, exclusive=True)
            try:
                yield
            finally:
                funlock(handle)
    except (OSError, LockException) as exc:
        logger.warning("Auth storage operation failed: %s", type(exc).__name__)
        raise AuthError("error", "Authentication storage is unavailable.", 503) from None


@dataclass(frozen=True)
class User:
    email: str
    role: Role
    password: PasswordHash | None = field(repr=False)
    disabled: bool
    created_at: str | None
    created_by: str
    password_set_at: str | None = None
    source: Literal["file", "env"] = "file"

    def public(self) -> dict[str, str | None]:
        return {
            "email": self.email,
            "role": self.role,
            "status": "disabled"
            if self.disabled
            else "pending"
            if self.password is None
            else "active",
            "created_at": self.created_at,
            "created_by": self.created_by,
            "password_set_at": self.password_set_at,
            "source": self.source,
        }

    def record(self) -> dict:
        data = asdict(self)
        del data["source"]
        data["password"] = self.password.record() if self.password else None
        return data


@dataclass
class _Users:
    file: dict[str, User]
    env: set[str]
    damaged: bool = False
    has_entries: bool = False

    def mode(self, shared_token: str | None) -> Mode:
        if self.has_entries or self.env or self.damaged:
            return "users"
        return "token" if shared_token else "open"

    def get(self, email: str) -> User | None:
        user = self.file.get(email)
        if email in self.env:
            return (
                replace(user, role="admin")
                if user
                else User(email, "admin", None, False, None, "env", source="env")
            )
        return user

    def all(self) -> list[User]:
        return [user for email in sorted(self.file.keys() | self.env) if (user := self.get(email))]

    def check_writable(self) -> None:
        if self.damaged:
            raise AuthError("error", "Repair users.yaml before updating users.", 503)

    def write(self) -> None:
        _write_private(
            "users.yaml",
            yaml.safe_dump(
                {"version": 1, "users": {k: v.record() for k, v in self.file.items()}}
            ).encode("utf-8"),
        )


def _write_private(name: str, content: bytes) -> None:
    # Tighten to 0o600 BEFORE the atomic write (mirrors api_config.py's
    # `_merge_patch_env`): atomic_write_bytes copies the target's CURRENT mode
    # onto its temp file before the rename, so touch+chmod first means the
    # rename lands a 0o600 file with no widen-then-chmod gap.
    path = config.GLOBAL_CONFIG_DIR / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)
    atomic_write_bytes(path, content)


def _env_admins() -> set[str]:
    result = set()
    for part in os.environ.get("OPENKB_ADMIN_EMAILS", "").split(","):
        if part.strip():
            try:
                result.add(normalize_email(part))
            except AuthError:
                logger.warning("Ignoring invalid OPENKB_ADMIN_EMAILS entry.")
    return result


def _parse_user(key: object, raw: object) -> User:
    if not isinstance(key, str) or not isinstance(raw, dict):
        raise ValueError
    email = normalize_email(key)
    if not isinstance(raw.get("email"), str) or normalize_email(raw["email"]) != email:
        raise ValueError
    role, disabled, created_by = raw.get("role"), raw.get("disabled"), raw.get("created_by")
    if role not in ROLES or type(disabled) is not bool or not isinstance(created_by, str):
        raise ValueError
    if created_by not in {"local", "api-token", "cli", "env"}:
        created_by = normalize_email(created_by)
    created_at = _timestamp(raw.get("created_at")).isoformat()
    password = PasswordHash.parse(raw["password"]) if raw["password"] is not None else None
    password_set_at = _timestamp(raw["password_set_at"]).isoformat() if password else None
    if not password and raw["password_set_at"] is not None:
        raise ValueError
    return User(email, role, password, disabled, created_at, created_by, password_set_at)


def _load_users_bytes(data: bytes) -> dict:
    try:
        raw = yaml.safe_load(data.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError, RecursionError):
        raise ValueError("malformed YAML") from None
    if (
        not isinstance(raw, dict)
        or raw.get("version") != 1
        or not isinstance(raw.get("users"), dict)
    ):
        raise ValueError("invalid users.yaml structure")
    return raw


def _parse_users_dict(raw: dict) -> _Users:
    result = _Users({}, _env_admins(), has_entries=bool(raw["users"]))
    duplicates = set()
    for key, entry in raw["users"].items():
        try:
            user = _parse_user(key, entry)
        except (AuthError, ValueError, KeyError, OverflowError):
            logger.warning("Skipping malformed users.yaml entry.")
            continue
        if user.email in result.file:
            duplicates.add(user.email)
        result.file[user.email] = user
    for email in duplicates:
        del result.file[email]
        logger.warning("Skipping duplicate normalized users.yaml entries.")
    # Do not turn invalid file entries for env admins into claimable accounts.
    for key in raw["users"]:
        if isinstance(key, str) and (email := key.strip().lower()) not in result.file:
            result.env.discard(email)
    return result


def validate_users_backup(data: bytes, *, require_admin: bool = False) -> None:
    """Validate an account snapshot; on restore, ensure admin access remains possible."""
    raw = _load_users_bytes(data)
    users: dict[str, User] = {}
    for key, entry in raw["users"].items():
        try:
            user = _parse_user(key, entry)
        except (AuthError, ValueError, KeyError, OverflowError):
            raise ValueError("contains invalid user entry") from None
        if user.email in users:
            raise ValueError("contains duplicate user entries")
        users[user.email] = user
    if require_admin and not any(
        u.role == "admin" and not u.disabled for u in _Users(users, _env_admins()).all()
    ):
        raise ValueError("no enabled admin; configure OPENKB_ADMIN_EMAILS on the destination")


def _load_users() -> _Users:
    """Unlocked reads see a complete snapshot because writers replace atomically."""
    result = _Users({}, _env_admins())
    path = config.GLOBAL_CONFIG_DIR / "users.yaml"
    try:
        raw = _load_users_bytes(path.read_bytes())
    except FileNotFoundError:
        # A dangling link is a damaged file, not a fresh installation.
        if not path.is_symlink():
            return result
        result.damaged = True
    except (ValueError, OSError):
        result.damaged = True
    if result.damaged:
        logger.warning("Cannot read users.yaml; authentication is required (fail closed).")
        return result
    return _parse_users_dict(raw)


def auth_mode() -> Mode:
    return _load_users().mode(os.environ.get("OPENKB_API_TOKEN"))


def list_users() -> list[User]:
    state = _load_users()
    state.check_writable()
    return state.all()


def password_pending(email: str) -> bool:
    state = _load_users()
    user = state.get(email)
    return not state.damaged and user is not None and not user.disabled and user.password is None


def _check_actor(users: _Users, actor: str) -> None:
    # A concurrent request may have authenticated as local just before the
    # first account was created. Re-check under the RMW lock before writing.
    if actor == "local" and users.mode(os.environ.get("OPENKB_API_TOKEN")) != "open":
        raise AuthError("unauthenticated", "Sign in to manage users.", 401)
    if actor not in {"local", "api-token", "cli"}:
        user = users.get(actor)
        if user is None or user.disabled or user.password is None or user.role != "admin":
            raise AuthError("forbidden", "Admin role required.", 403)


def create_user(email: str, role: Role, *, actor: str) -> User:
    email = normalize_email(email)
    with _auth_lock():
        users = _load_users()
        users.check_writable()
        _check_actor(users, actor)
        if users.get(email):
            raise AuthError("conflict", "This user already exists.", 409)
        user = User(email, role, None, False, now_utc().isoformat(), actor)
        if role != "admin" and not any(u.role == "admin" and not u.disabled for u in users.all()):
            raise AuthError(
                "last_admin",
                "Add an admin first, then sign in to the Workbench as that email.",
                409,
            )
        # Prevent stale sessions from a hand-deleted record from being reused.
        _revoke(email)
        users.file[email] = user
        users.write()
        return user


def edit_user(
    email: str,
    *,
    actor: str,
    role: Role | None = None,
    disabled: bool | None = None,
    reset: bool = False,
    remove: bool = False,
) -> User:
    email = normalize_email(email)
    with _auth_lock():
        users = _load_users()
        users.check_writable()
        _check_actor(users, actor)
        user = users.get(email)
        if user is None:
            raise AuthError("not_found", "User not found.", 404)
        if email in users.env and (remove or (role is not None and role != "admin")):
            raise AuthError(
                "conflict",
                "This admin is configured by OPENKB_ADMIN_EMAILS and cannot be removed or demoted.",
                409,
            )
        updated = replace(
            user,
            role=role or user.role,
            disabled=user.disabled if disabled is None else disabled,
            password=None if reset else user.password,
            password_set_at=None if reset else user.password_set_at,
        )
        if not (
            (not remove and updated.role == "admin" and not updated.disabled)
            or any(u.email != email and u.role == "admin" and not u.disabled for u in users.all())
        ):
            raise AuthError("last_admin", "At least one admin must remain enabled.", 409)
        if remove or reset or disabled is True:
            # Revoke first, so a failed second write can log users out but can
            # never leave revoked sessions usable after a reset/enable cycle.
            _revoke(email)
        if remove:
            del users.file[email]
        elif updated != user:
            updated = replace(
                updated, source="file", created_at=updated.created_at or now_utc().isoformat()
            )
            users.file[email] = updated
        else:
            return updated
        users.write()
        return updated


@dataclass(frozen=True)
class Session:
    email: str
    created_at: datetime
    last_seen: datetime
    expires_at: datetime

    def record(self) -> dict[str, str]:
        return {
            "email": self.email,
            "created_at": self.created_at.isoformat(),
            "last_seen": self.last_seen.isoformat(),
            "expires_at": self.expires_at.isoformat(),
        }


@dataclass(frozen=True)
class Login:
    token: str = field(repr=False)
    expires_at: datetime
    user: User


def session_digest(token: str) -> str | None:
    return hashlib.sha256(token.encode("ascii")).hexdigest() if _TOKEN.fullmatch(token) else None


def _sessions() -> dict[str, Session]:
    try:
        raw = json.loads((config.GLOBAL_CONFIG_DIR / "sessions.json").read_text(encoding="utf-8"))
        if (
            not isinstance(raw, dict)
            or raw.get("version") != 1
            or not isinstance(raw.get("sessions"), dict)
        ):
            raise ValueError
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError):
        logger.warning("Ignoring malformed sessions.json; existing sessions are invalid.")
        return {}
    sessions = {}
    for digest, row in raw["sessions"].items():
        if (
            not re.fullmatch(r"[0-9a-f]{64}", digest)
            or not isinstance(row, dict)
            or not isinstance(row.get("email"), str)
        ):
            continue
        try:
            sessions[digest] = Session(
                normalize_email(row["email"]),
                *(_timestamp(row.get(k)) for k in ("created_at", "last_seen", "expires_at")),
            )
        except (AuthError, ValueError, OverflowError):
            logger.warning("Skipping malformed sessions.json entry.")
    return sessions


def _save_sessions(sessions: dict[str, Session]) -> None:
    now = now_utc()
    data = {h: s.record() for h, s in sessions.items() if s.expires_at > now}
    _write_private(
        "sessions.json",
        (json.dumps({"version": 1, "sessions": data}, indent=2) + "\n").encode("utf-8"),
    )


def _revoke(email: str, *, keep: str | None = None) -> None:
    sessions = _sessions()
    remaining = {h: s for h, s in sessions.items() if s.email != email or h == keep}
    if len(remaining) != len(sessions):
        _save_sessions(remaining)


def _new_login(user: User) -> Login:
    token = secrets.token_urlsafe(32)
    digest = session_digest(token)
    assert digest is not None
    now = now_utc()
    expires = now + _session_ttl()
    sessions = _sessions()
    sessions[digest] = Session(user.email, now, now, expires)
    _save_sessions(sessions)
    return Login(token, expires, user)


def login(email: str, password: str) -> Login:
    snapshot = _load_users()
    user = snapshot.get(email) if not snapshot.damaged else None
    verified = verify_password(password, user.password if user and not user.disabled else None)
    if user and not user.disabled and user.password is None:
        raise AuthError("password_not_set", "Set a password for this account first.", 409)
    if not verified or user is None:
        raise invalid_credentials()
    with _auth_lock():
        state = _load_users()
        latest = state.get(email)
        if state.damaged or latest is None or latest.disabled or latest.password != user.password:
            raise invalid_credentials()
        return _new_login(latest)


def _check_pending(users: _Users, email: str) -> User:
    user = users.get(email) if not users.damaged else None
    if user is None or user.disabled:
        raise invalid_credentials()
    if user.password is not None:
        raise AuthError("password_already_set", "A password is already set for this account.", 409)
    return user


def _check_policy(password: str, email: str) -> None:
    if not valid_password(password, email):
        raise AuthError(
            "weak_password", "Use 10–256 characters and do not use your email as your password."
        )


def set_password(email: str, password: str) -> Login:
    _check_pending(_load_users(), email)
    _check_policy(password, email)
    hashed = hash_password(password)
    with _auth_lock():
        users = _load_users()
        user = _check_pending(users, email)
        now = now_utc().isoformat()
        active = replace(
            user,
            password=hashed,
            password_set_at=now,
            created_at=user.created_at or now,
            source="file",
        )
        _revoke(email)
        users.file[email] = active
        users.write()
        return _new_login(active)


def _session_user(users: _Users, session: Session | None, now: datetime) -> User | None:
    if users.damaged or session is None or session.expires_at <= now:
        return None
    user = users.get(session.email)
    return user if user and not user.disabled and user.password is not None else None


def resolve_session(digest: str, *, slide: bool = True) -> User | None:
    with _auth_lock():
        sessions = _sessions()
        entry = sessions.get(digest)
        now = now_utc()
        user = _session_user(_load_users(), entry, now)
        if entry is not None and entry.expires_at <= now:
            _save_sessions(sessions)
        elif slide and user is not None and entry is not None and now - entry.last_seen >= _REFRESH:
            sessions[digest] = replace(entry, last_seen=now, expires_at=now + _session_ttl())
            _save_sessions(sessions)
        return user


def logout(digest: str) -> None:
    with _auth_lock():
        sessions = _sessions()
        if sessions.pop(digest, None) is not None:
            _save_sessions(sessions)


def change_password(email: str, digest: str, current: str, new: str) -> None:
    snapshot = _load_users()
    user = snapshot.get(email) if not snapshot.damaged else None
    if (
        not verify_password(current, user.password if user and not user.disabled else None)
        or user is None
    ):
        raise invalid_credentials()
    _check_policy(new, email)
    hashed = hash_password(new)
    with _auth_lock():
        users = _load_users()
        active = _session_user(users, _sessions().get(digest), now_utc())
        if active is None or active.email != email or active.password != user.password:
            raise AuthError("unauthenticated", "Sign in again to change your password.", 401)
        _revoke(email, keep=digest)
        users.file[email] = replace(active, password=hashed, password_set_at=now_utc().isoformat())
        users.write()


def media_signing_key(*, create: bool = False) -> bytes | None:
    path = config.GLOBAL_CONFIG_DIR / "media_signing.key"
    with _auth_lock():
        try:
            key = path.read_bytes()
        except FileNotFoundError:
            if not create:
                return None
            key = secrets.token_bytes(32)
            _write_private(path.name, key)
        if len(key) != 32:
            raise AuthError("error", "Media signing key is invalid.", 503)
        return key
