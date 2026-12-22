"""Optional OCR for Telegram images with words like «Тревога» / «Отбой».

No disk writes and no logging: the result is returned in memory only, which
keeps the Android build compliant with its "no logs" rule. On Linux/Windows a
bundled RapidOCR engine is used; on Android the Kotlin ML Kit bridge performs
the recognition and Python only normalises the returned words.
"""
from __future__ import annotations

import hashlib
import os
import threading
from typing import Callable

_ENGINE = None
_CACHE: dict[str, str] = {}
_CACHE_LIMIT = 400
_OCR_CALLS = 0
# OCR is CPU-heavy: never let more than two images be recognised at once,
# otherwise the process starves the async HTTP event loop and the UI freezes.
_OCR_SEMAPHORE = threading.BoundedSemaphore(1)

# The default PP-OCR recognition model mixes up Cyrillic letters with Latin
# lookalikes ("ПОВІТРЯНІ" -> "nOBiTpaHi"). Folding them back makes the alert
# keywords match the deterministic parser and the classifier vocabulary.
_FOLD = str.maketrans({
    "a": "а", "b": "б", "c": "с", "d": "д", "e": "е", "f": "ф", "g": "г",
    "h": "н", "i": "і", "j": "й", "k": "к", "l": "л", "m": "м", "n": "п",
    "o": "о", "p": "р", "q": "к", "r": "г", "s": "с", "t": "т", "u": "у",
    "v": "в", "w": "ш", "x": "х", "y": "у", "z": "з",
    "A": "А", "B": "В", "C": "С", "E": "Е", "H": "Н", "I": "І", "J": "Й",
    "K": "К", "M": "М", "N": "П", "O": "О", "P": "Р", "T": "Т", "W": "Ш",
    "X": "Х", "Y": "У", "Z": "З", "0": "О", "1": "І", "3": "З", "6": "Б",
    "7": "Г", "8": "В",
})


def normalize_ocr(text: str) -> str:
    return (text or "").translate(_FOLD)


def android_recognizer():
    """Return the Kotlin OCR bridge callable, regardless of Chaquopy import form."""
    try:
        from ru.radarmap.offline import OcrBridge
        return OcrBridge.recognize
    except Exception:
        from ru.radarmap.offline.OcrBridge import recognize
        return recognize


def available() -> bool:
    if os.environ.get("RADARMAP_ANDROID") == "1":
        return True
    try:
        import rapidocr_onnxruntime  # noqa: F401
        return True
    except Exception:
        return False


def _engine():
    global _ENGINE
    if _ENGINE is None:
        # ONNX otherwise spawns a thread per core and starves the web server.
        os.environ.setdefault("OMP_NUM_THREADS", "1")
        os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
        os.environ.setdefault("MKL_NUM_THREADS", "1")
        from rapidocr_onnxruntime import RapidOCR
        _ENGINE = RapidOCR()
    return _ENGINE


def recognize_bytes(data: bytes) -> str:
    """Recognise text in an image; returns an empty string when unavailable."""
    if not data:
        return ""
    if os.environ.get("RADARMAP_ANDROID") == "1":
        return ""  # Kotlin bridge handles Android images.
    global _OCR_CALLS
    _OCR_CALLS += 1
    try:
        result, _ = _engine()(data)
    except Exception:
        return ""
    words = [str(item[1]) for item in (result or []) if len(item) > 1 and item[1]]
    return normalize_ocr(" ".join(words))


def recognize_url(url: str, downloader: Callable[[str], bytes] | None = None) -> str:
    """Download and OCR one image, with an in-memory cache (never a log file).

    Safe to call from a worker thread: only one recognition runs at once.
    """
    if not url:
        return ""
    key = hashlib.sha1(url.encode("utf-8")).hexdigest()
    if key in _CACHE:
        return _CACHE[key]
    text = ""
    with _OCR_SEMAPHORE:
        if os.environ.get("RADARMAP_ANDROID") == "1":
            try:
                text = normalize_ocr(str(android_recognizer()(url) or ""))
            except Exception:
                text = ""
        elif available():
            try:
                data = downloader(url) if downloader else _download(url)
                text = recognize_bytes(data)
            except Exception:
                text = ""
    if len(_CACHE) >= _CACHE_LIMIT:
        _CACHE.clear()
    _CACHE[key] = text
    return text


def _download(url: str) -> bytes:
    import httpx
    proxy = os.environ.get("VPN_SOCKS_URL") if os.environ.get(
        "VPN_ENABLED", "false").lower() == "true" else None
    with httpx.Client(proxy=proxy, timeout=15, trust_env=False,
                      follow_redirects=True) as client:
        response = client.get(url)
        response.raise_for_status()
        return response.content


def stats() -> dict:
    return {"calls": _OCR_CALLS, "cache_size": len(_CACHE)}
