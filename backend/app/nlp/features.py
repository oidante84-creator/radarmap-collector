"""Shared feature extraction for the tiny on-device NLP classifier.

The same code is used by the offline trainer and by runtime inference, so
training and prediction can never drift. No third-party dependencies: this
module must run inside Chaquopy and the portable Windows runtime unchanged.
"""
from __future__ import annotations

import re
import zlib

DIM = 1 << 15
MAX_CHARS = 320
NGRAMS = (3, 4)
TOP_K = 192

# Ukrainian/Russian and yo variants are folded together so that a phrase
# learned in one language still matches its other spelling.
_TRANSLIT = str.maketrans({
    "ё": "е", "Ё": "е", "і": "и", "І": "и", "ї": "и", "Ї": "и",
    "є": "е", "Є": "е", "ґ": "г", "Ґ": "г",
})
_WORD = re.compile(r"[a-z0-9]+")


def normalize(text: str) -> str:
    return (text or "").lower().translate(_TRANSLIT)[:MAX_CHARS]


def _hashed(token: str, dim: int) -> tuple[int, float]:
    value = zlib.crc32(token.encode("utf-8"))
    # Signed hashing keeps collisions from systematically biasing a class.
    # The last index is reserved for the intercept, so hashes use dim-1 slots.
    return value % (dim - 1), 1.0 if (value >> 16) & 1 else -1.0


def features(text: str, dim: int = DIM, top_k: int = TOP_K) -> dict[int, float]:
    """Return a sparse signed feature-hashing vector for a source message."""
    normalized = normalize(text)
    # Dedicated intercept slot: without it a linear model cannot represent a
    # class base rate and learns very poorly on imbalanced source messages.
    raw: dict[int, float] = {dim - 1: 1.0}
    for size in NGRAMS:
        for i in range(len(normalized) - size + 1):
            index, sign = _hashed(f"c{size}:{normalized[i:i + size]}", dim)
            raw[index] = raw.get(index, 0.0) + sign * 0.4
    words = _WORD.findall(normalized)
    for word in words:
        index, sign = _hashed(f"w:{word}", dim)
        raw[index] = raw.get(index, 0.0) + sign
    for left, right in zip(words, words[1:]):
        index, sign = _hashed(f"b:{left}_{right}", dim)
        raw[index] = raw.get(index, 0.0) + sign * 0.6
    if len(raw) <= top_k:
        return raw
    # Keep the strongest signals: bounded work at training and inference.
    strongest = sorted(raw, key=lambda key: (-abs(raw[key]), key))[:top_k]
    return {key: raw[key] for key in strongest}
