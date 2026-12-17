"""Bounded scrypt password records; no web or config dependencies."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass, field
from threading import BoundedSemaphore

_N, _R, _P = 2**15, 8, 1
_MAXMEM = 64 * 1024 * 1024  # OpenSSL's default 32 MiB is too low, including overhead.
_SCRYPT_SLOTS = BoundedSemaphore(4)  # Bound concurrent memory usage per worker.
_MIN_LENGTH, _MAX_LENGTH = 10, 256


@dataclass(frozen=True)
class PasswordHash:
    n: int
    r: int
    p: int
    salt: bytes = field(repr=False)
    key: bytes = field(repr=False)

    def record(self) -> dict[str, str | int]:
        return {
            "algorithm": "scrypt",
            "n": self.n,
            "r": self.r,
            "p": self.p,
            "salt": self.salt.hex(),
            "key": self.key.hex(),
        }

    @classmethod
    def parse(cls, raw: object) -> PasswordHash:
        if not isinstance(raw, dict) or raw.get("algorithm") != "scrypt":
            raise ValueError("Invalid password hash record")
        n, r, p = (raw.get(k) for k in ("n", "r", "p"))
        if (
            type(n) is not int
            or type(r) is not int
            or type(p) is not int
            or not 2 <= n <= 2**18
            or n & (n - 1)
            or not 1 <= r <= 32
            or not 1 <= p <= 8
            or 128 * n * r + 128 * r * p + 256 * r >= _MAXMEM
            or n * r * p > 2 * _N * _R * _P
        ):
            raise ValueError("Invalid scrypt parameters")
        salt, key = raw.get("salt"), raw.get("key")
        if (
            not isinstance(salt, str)
            or not isinstance(key, str)
            or not re.fullmatch(r"[0-9a-f]{32}", salt)
            or not re.fullmatch(r"[0-9a-f]{64}", key)
        ):
            raise ValueError("Invalid scrypt salt or key")
        return cls(n, r, p, bytes.fromhex(salt), bytes.fromhex(key))


_DUMMY_HASH = PasswordHash(_N, _R, _P, secrets.token_bytes(16), secrets.token_bytes(32))


def valid_password(password: str, email: str) -> bool:
    return _MIN_LENGTH <= len(password) <= _MAX_LENGTH and password != email


def _derive(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    with _SCRYPT_SLOTS:
        return hashlib.scrypt(
            password.encode("utf-8", errors="surrogatepass"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            maxmem=_MAXMEM,
            dklen=32,
        )


def hash_password(password: str) -> PasswordHash:
    salt = secrets.token_bytes(16)
    return PasswordHash(_N, _R, _P, salt, _derive(password, salt, _N, _R, _P))


def verify_password(password: str, record: PasswordHash | None) -> bool:
    # Missing/pending/disabled accounts still do one real, usual-cost KDF.
    # Oversized input is bounded, not truncated to a possibly valid password.
    usable = len(password) <= _MAX_LENGTH
    candidate = record if usable and record is not None else _DUMMY_HASH
    key = _derive(password if usable else "", candidate.salt, candidate.n, candidate.r, candidate.p)
    matches = hmac.compare_digest(candidate.key, key)
    return usable and record is not None and matches
