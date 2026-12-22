"""Pure-stdlib authenticated encryption for the public cloud snapshot.

The public GitHub Pages repository holds only ciphertext. Every app decrypts
the downloaded blob locally with its built-in key; no third-party crypto
package is needed on Linux, Windows or Android/Chaquopy.
"""
from __future__ import annotations

import hashlib
import hmac
import os

MAGIC = b"RM1"
PBKDF2_ROUNDS = 10_000

# Shared app key. Not a secret from someone who reverse-engineers the APK; its
# purpose is to keep the public GitHub data unreadable to casual internet users.
CLOUD_KEY = "RadarMap-Cloud-2026-oidante84-creator"


def _derive(key: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", key.encode("utf-8"), salt, PBKDF2_ROUNDS, 32)


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest())
        counter += 1
    return bytes(out[:length])


def encrypt_bytes(data: bytes, key: str = CLOUD_KEY) -> bytes:
    salt = os.urandom(16)
    nonce = os.urandom(12)
    derived = _derive(key, salt)
    stream = _keystream(derived, nonce, len(data))
    ciphertext = bytes(a ^ b for a, b in zip(data, stream))
    tag = hmac.new(derived, nonce + ciphertext, hashlib.sha256).digest()[:16]
    return MAGIC + salt + nonce + tag + ciphertext


def decrypt_bytes(blob: bytes, key: str = CLOUD_KEY) -> bytes:
    if not blob.startswith(MAGIC) or len(blob) < 3 + 16 + 12 + 16:
        raise ValueError("invalid encrypted payload")
    offset = 3
    salt = blob[offset:offset + 16]; offset += 16
    nonce = blob[offset:offset + 12]; offset += 12
    tag = blob[offset:offset + 16]; offset += 16
    ciphertext = blob[offset:]
    derived = _derive(key, salt)
    expected = hmac.new(derived, nonce + ciphertext, hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(expected, tag):
        raise ValueError("payload authentication failed")
    stream = _keystream(derived, nonce, len(ciphertext))
    return bytes(a ^ b for a, b in zip(ciphertext, stream))
