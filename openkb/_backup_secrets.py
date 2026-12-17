"""Versioned authenticated encryption for the small backup credential payload."""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Iterable
from dataclasses import dataclass

from openkb._backup_archive import BackupError, BackupPassphraseInvalid

_KDF = {"name": "scrypt", "n": 2**15, "r": 8, "p": 1}
# Bound in-memory reads (AES-GCM authenticates the small payload as a unit).
MAX_SECRET_ENTRY_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class SecretFile:
    data: bytes
    mtime_ns: int


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _decode(value: str) -> bytes:
    return base64.b64decode(value, validate=True)


def _aad(kb_name: str, format_version: int, header: bytes) -> bytes:
    return json.dumps([kb_name, format_version]).encode("utf-8") + b"\n" + header


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    return Scrypt(salt=salt, length=32, n=_KDF["n"], r=_KDF["r"], p=_KDF["p"]).derive(
        passphrase.encode("utf-8")
    )


def encrypt_secrets(
    files: dict[str, SecretFile], passphrase: str, kb_name: str, format_version: int
) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    salt, nonce = os.urandom(16), os.urandom(12)
    header = json.dumps(
        {"version": 1, "kdf": _KDF, "salt": _b64(salt), "nonce": _b64(nonce)}
    ).encode("ascii")
    plaintext = json.dumps(
        {path: {"data": _b64(file.data), "mtime_ns": file.mtime_ns} for path, file in files.items()}
    ).encode("utf-8")
    payload = AESGCM(_derive_key(passphrase, salt)).encrypt(
        nonce, plaintext, _aad(kb_name, format_version, header)
    )
    result = header + b"\n" + payload
    if len(result) > MAX_SECRET_ENTRY_BYTES:
        raise BackupError("Credential files are too large for the encrypted backup entry")
    return result


def decrypt_secrets(
    entry: bytes, passphrase: str, kb_name: str, format_version: int, paths: Iterable[str]
) -> dict[str, SecretFile]:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    header, separator, ciphertext = entry.partition(b"\n")
    try:
        if not separator or len(header) > 1024:
            raise ValueError
        info = json.loads(header)
        if (
            not isinstance(info, dict)
            or type(info.get("version")) is not int
            or info["version"] != 1
            or info.get("kdf") != _KDF
        ):
            raise ValueError
        salt, nonce = _decode(info["salt"]), _decode(info["nonce"])
        if len(salt) != 16 or len(nonce) != 12:
            raise ValueError
    except (ValueError, TypeError, KeyError, RecursionError):
        raise BackupError("Invalid or unsupported encrypted credential header") from None

    try:
        plaintext = AESGCM(_derive_key(passphrase, salt)).decrypt(
            nonce, ciphertext, _aad(kb_name, format_version, header)
        )
    except InvalidTag:
        raise BackupPassphraseInvalid(
            "Incorrect backup passphrase or damaged encrypted credentials"
        ) from None

    try:
        raw = json.loads(plaintext)
        if not isinstance(raw, dict) or not raw or raw.keys() != set(paths):
            raise ValueError
        result = {}
        for path, file in raw.items():
            if not isinstance(file, dict) or type(file.get("mtime_ns")) is not int:
                raise ValueError
            result[path] = SecretFile(_decode(file["data"]), file["mtime_ns"])
        return result
    except (ValueError, TypeError, KeyError, RecursionError):
        # Parsing exceptions can contain plaintext excerpts. Do not chain them.
        raise BackupError("Invalid decrypted credential payload") from None
