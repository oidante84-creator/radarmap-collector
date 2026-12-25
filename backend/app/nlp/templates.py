"""Reusable slot-templates for the tiny classifier.

A message is reduced to a cheap structural pattern: regions, localities,
numbers, times and @channels become slots. The resulting hash is looked up in
`nlp_templates`; on a hit the stored labels are reused and the classifier is
never called. Regions/localities are still extracted from the *original* text
by the deterministic parser, so multi-territory reports keep every marker.
"""

from __future__ import annotations

import hashlib
import random
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, select

from ..database import SessionLocal
from ..models import NlpTemplateRow
from .features import features
from .gazetteer import (
    LOCALITIES,
    REGION_ALIASES,
    RU_REGION_CENTRES,
    normalize_text,
)

_CACHE: dict[str, dict[str, Any]] = {}
_CACHE_LIMIT = 3000
_STATS = {"hits": 0, "misses": 0, "stored": 0, "deterministic": 0, "model_calls": 0}

_TOKEN_RE = re.compile(
    r"<[A-Z]+>|@[A-Za-z0-9_]+|[А-Яа-яЁёІіЇїЄєA-Za-z0-9]+(?:[.:/-][А-Яа-яЁёІіЇїЄєA-Za-z0-9]+)*"
)
_NUMBER_RE = re.compile(r"^\d")
_REGION_PHRASES: tuple[str, ...] | None = None
_NAME_SET: set[str] | None = None


def _build_indexes() -> None:
    global _REGION_PHRASES, _NAME_SET
    if _REGION_PHRASES is not None:
        return
    phrases = set()
    endings = ("ая", "ый", "ое", "ые", "ой", "ем", "им", "ых", "ого", "ому")
    for name in RU_REGION_CENTRES:
        phrases.add(normalize_text(name))
        first = normalize_text(name.split(" область")[0])
        phrases.add(first)
        for ending in endings:
            if first.endswith(ending) and len(first) - len(ending) >= 4:
                base = first[:-len(ending)]
                phrases.add(base)
                for form in endings:
                    phrases.add(base + form)
                break
    for alias, canonical in REGION_ALIASES.items():
        phrases.add(normalize_text(alias))
        phrases.add(normalize_text(canonical))
    _REGION_PHRASES = tuple(sorted(phrases, key=len, reverse=True))
    names: set[str] = set()
    for locality in LOCALITIES:
        for alias in locality.aliases:
            names.add(normalize_text(alias))
        names.add(normalize_text(locality.name))
    # Also slot settlement names from the GeoNames index so direction reports
    # about different villages share one template instead of flooding the cache.
    try:
        from .gazetteer import _settlement_index
        by_name, _ = _settlement_index()
        names.update(by_name)
    except Exception:
        pass
    _NAME_SET = names


def slot_text(text: str) -> str:
    """Replace volatile parts with slots, keeping list structure and order."""
    _build_indexes()
    lowered = normalize_text(text or "")
    for phrase in _REGION_PHRASES or ():
        if phrase and phrase in lowered:
            lowered = lowered.replace(phrase, " <REG> ")
    tokens: list[str] = []
    for token in _TOKEN_RE.findall(lowered):
        if token.startswith("@"):
            tokens.append("<CHAN>")
        elif _NUMBER_RE.match(token):
            tokens.append("<NUM>")
        elif token in (_NAME_SET or ()):
            tokens.append("<LOC>")
        else:
            tokens.append(token)
    return " ".join(tokens)


def template_key(text: str) -> str:
    return hashlib.sha1(slot_text(text).encode("utf-8")).hexdigest()


def _remember(key: str, value: dict[str, Any]) -> None:
    if len(_CACHE) >= _CACHE_LIMIT:
        _CACHE.clear()
    _CACHE[key] = value


def lookup(key: str) -> dict[str, Any] | None:
    """Return cached labels or None; a miss is counted once."""
    cached = _CACHE.get(key)
    if cached is not None:
        _STATS["hits"] += 1
        cached = dict(cached)
        cached["hits"] = int(cached.get("hits", 0)) + 1
        _remember(key, cached)
        return cached
    _STATS["misses"] += 1
    try:
        with SessionLocal() as db:
            row = db.scalars(
                select(NlpTemplateRow).where(
                    NlpTemplateRow.template_hash == key
                )
            ).first()
            if row is None:
                return None
            value = dict(row.labels or {})
            value["hits"] = int(row.hits or 0) + 1
            value["source"] = row.source or ""
            _remember(key, value)
            return value
    except Exception:
        return None


def store(key: str, text: str, labels: dict[str, Any], confidence: float,
          source: str = "") -> None:
    """Persist a newly learned template; repeated hits only bump the counter."""
    value = dict(labels)
    value["hits"] = 1
    value["source"] = source
    _remember(key, value)
    try:
        with SessionLocal() as db:
            row = db.scalars(
                select(NlpTemplateRow).where(
                    NlpTemplateRow.template_hash == key
                )
            ).first()
            if random.random() < 0.005:
                cutoff = datetime.now(timezone.utc) - timedelta(days=7)
                db.execute(
                    delete(NlpTemplateRow).where(
                        NlpTemplateRow.hits <= 2, NlpTemplateRow.updated_at < cutoff
                    )
                )
            if row is None:
                vector = [[int(index), float(value)]
                          for index, value in sorted(features(text).items())]
                db.add(NlpTemplateRow(
                    template_hash=key, pattern=slot_text(text), labels=dict(labels),
                    vector=vector, confidence=float(confidence),
                    source=source or "", hits=1,
                ))
            else:
                row.hits = int(row.hits or 0) + 1
            db.commit()
        _STATS["stored"] += 1
    except Exception:
        pass


def bump(counter: str) -> None:
    if counter in _STATS:
        _STATS[counter] += 1


def stats() -> dict[str, Any]:
    return {**_STATS, "cache_size": len(_CACHE)}
