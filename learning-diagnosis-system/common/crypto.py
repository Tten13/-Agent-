"""common/crypto.py

AES-256-GCM encryption utilities for the Privacy MVP.

Design goals:
- Encrypt sensitive fields at rest (store ciphertext in DB).
- Keep implementation small and dependency-light.
- Provide a stable "enc:" prefix so we can detect encrypted strings.

Key management:
- Read base64-encoded 32-byte key from env APP_ENC_KEY.
- Missing or invalid keys raise an error; no shared development key is used.

Storage format:
  enc:<base64(iv(12) + ciphertext + tag(16))>
"""

from __future__ import annotations

import base64
import hashlib
import os
from typing import Optional

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


ENC_PREFIX = "enc:"


def get_key() -> bytes:
    """Return the configured key; never silently replace an invalid key."""
    from config import encryption_key
    return encryption_key()


def is_encrypted(s: Optional[str]) -> bool:
    return bool(s) and str(s).startswith(ENC_PREFIX)


def encrypt_str(plain: Optional[str]) -> Optional[str]:
    if plain is None:
        return None
    plain_s = str(plain)
    if plain_s == "":
        return ""
    if is_encrypted(plain_s):
        return plain_s

    key = get_key()
    aes = AESGCM(key)
    iv = os.urandom(12)
    ct = aes.encrypt(iv, plain_s.encode("utf-8"), None)
    token = base64.b64encode(iv + ct).decode("utf-8")
    return ENC_PREFIX + token


def decrypt_str(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    s = str(value)
    if s == "" or not is_encrypted(s):
        return s

    token = s[len(ENC_PREFIX) :]
    raw = base64.b64decode(token)
    if len(raw) < 12 + 16:
        # Not a valid payload, return as-is.
        return s
    iv = raw[:12]
    ct = raw[12:]
    aes = AESGCM(get_key())
    pt = aes.decrypt(iv, ct, None)
    return pt.decode("utf-8")


def sha256_hex(text: str) -> str:
    return hashlib.sha256((text or "").strip().encode("utf-8")).hexdigest()
