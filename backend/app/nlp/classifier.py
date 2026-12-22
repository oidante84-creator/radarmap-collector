"""Tiny discriminative classifier distilled from the project's own messages.

It never invents events and never writes files: it only returns probabilities
and a canonical template choice that the deterministic parser may use. The
original source text stays authoritative and is always stored unchanged.
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path

from .features import DIM, features

_MODEL: dict | None = None
_MODEL_PATH: Path | None = None


def _candidate_paths() -> list[Path]:
    paths = []
    override = os.environ.get("RADARMAP_NLP_MODEL")
    if override:
        paths.append(Path(override))
    here = Path(__file__).resolve().parent
    paths += [
        here / "data" / "nlp_model.json",
        here.parent / "data" / "nlp_model.json",
        Path.cwd() / "nlp_model.json",
    ]
    return paths


def model_path() -> Path | None:
    for path in _candidate_paths():
        if path.is_file():
            return path
    return None


def _load() -> dict | None:
    global _MODEL, _MODEL_PATH
    if _MODEL is not None:
        return _MODEL
    path = model_path()
    if path is None:
        return None
    try:
        model = json.loads(path.read_text(encoding="utf-8"))
        if model.get("version") != 1 or model.get("features", {}).get("dim") != DIM:
            return None
        for name, weights in model["weights"].items():
            if isinstance(weights, list):
                model["weights"][name] = [
                    {int(k): v for k, v in part.items()} for part in weights
                ]
            else:
                model["weights"][name] = {int(k): v for k, v in weights.items()}
        _MODEL, _MODEL_PATH = model, path
        return _MODEL
    except Exception:
        return None


def available() -> bool:
    return _load() is not None


def model_info() -> dict:
    model = _load()
    if model is None:
        return {"available": False}
    return {
        "available": True,
        "version": model.get("version"),
        "created_at": model.get("created_at"),
        "source": model.get("source"),
        "path": str(_MODEL_PATH) if _MODEL_PATH else None,
    }


def _dot(weights: dict[int, float], vector: dict[int, float]) -> float:
    return sum(weights.get(key, 0.0) * value for key, value in vector.items())


def _sigmoid(score: float) -> float:
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, score))))


@dataclass(frozen=True)
class Prediction:
    kind: str
    kind_scores: dict[str, float] = field(default_factory=dict)
    informational: bool = False
    informational_score: float = 0.0
    cancellation: bool = False
    cancellation_score: float = 0.0
    country: str = "UA"
    country_score: float = 0.5

    def as_metadata(self) -> dict:
        return {
            "model": "distilled-linear-v1",
            "kind": self.kind,
            "kind_confidence": round(max(self.kind_scores.values(), default=0.0), 4),
            "informational": self.informational,
            "informational_score": round(self.informational_score, 4),
            "cancellation": self.cancellation,
            "cancellation_score": round(self.cancellation_score, 4),
            "country": self.country,
            "country_score": round(self.country_score, 4),
        }


def predict(text: str) -> Prediction | None:
    """Classify a source message; returns None when no model is bundled."""
    model = _load()
    if model is None or not text or not text.strip():
        return None
    vector = features(text)
    weights = model["weights"]
    labels = model["labels"]

    kind_parts = weights["kind"]
    scores = [_dot(part, vector) for part in kind_parts]
    peak = max(scores)
    exponentials = [math.exp(score - peak) for score in scores]
    total = sum(exponentials)
    kind_probs = {
        label: exponentials[i] / total for i, label in enumerate(labels["kind"])
    }
    kind = max(kind_probs, key=kind_probs.__getitem__)

    info_score = _sigmoid(_dot(weights["informational"], vector))
    cancel_score = _sigmoid(_dot(weights["cancellation"], vector))
    country_score = _sigmoid(_dot(weights["country"], vector))
    country = labels["country"][1] if country_score >= 0.5 else labels["country"][0]
    return Prediction(
        kind=kind,
        kind_scores=kind_probs,
        informational=info_score >= 0.95,
        informational_score=info_score,
        cancellation=cancel_score >= 0.95,
        cancellation_score=cancel_score,
        country=country,
        country_score=max(country_score, 1 - country_score),
    )


def prediction_labels(prediction: Prediction) -> dict:
    """Serializable labels stored in the template cache."""
    return {
        "kind": prediction.kind,
        "kind_scores": prediction.kind_scores,
        "informational": prediction.informational,
        "informational_score": prediction.informational_score,
        "cancellation": prediction.cancellation,
        "cancellation_score": prediction.cancellation_score,
        "country": prediction.country,
        "country_score": prediction.country_score,
    }


def prediction_from_labels(labels: dict) -> Prediction:
    """Rebuild a Prediction from cached labels without running the model."""
    return Prediction(
        kind=labels.get("kind") or "other",
        kind_scores=labels.get("kind_scores") or {},
        informational=bool(labels.get("informational")),
        informational_score=float(labels.get("informational_score") or 0.0),
        cancellation=bool(labels.get("cancellation")),
        cancellation_score=float(labels.get("cancellation_score") or 0.0),
        country=labels.get("country") or "UA",
        country_score=float(labels.get("country_score") or 0.5),
    )


def suggested_informational(text: str) -> bool:
    """High-precision hint only: never used to clear an existing alert."""
    prediction = predict(text)
    return bool(prediction and prediction.informational)


def suggested_cancellation(text: str) -> bool:
    """High-precision hint for an explicit all-clear report."""
    prediction = predict(text)
    return bool(prediction and prediction.cancellation)


def similarity(left: str, right: str) -> float:
    """Cosine similarity of two messages in the model's feature space."""
    a, b = features(left), features(right)
    if not a or not b:
        return 0.0
    shared = set(a) & set(b)
    numerator = sum(a[key] * b[key] for key in shared)
    norm_a = math.sqrt(sum(value * value for value in a.values()))
    norm_b = math.sqrt(sum(value * value for value in b.values()))
    return numerator / (norm_a * norm_b) if norm_a and norm_b else 0.0


# Canonical templates keep the model's output inside a fixed vocabulary. The
# strings are only a normalised representation: raw_text is never replaced.
_TEMPLATES = {
    "UA": {
        "ru": {
            "air_raid_alert": "Воздушная тревога: {region}",
            "uav_sighting": "Опасность по БПЛА: {region}",
            "missile_threat": "Ракетная угроза: {region}",
        },
        "uk": {
            "air_raid_alert": "Повітряна тривога: {region}",
            "uav_sighting": "Небезпека по БпАК: {region}",
            "missile_threat": "Ракетна загроза: {region}",
        },
    },
    "RU": {
        "ru": {
            "air_raid_alert": "Воздушная тревога: {region}",
            "uav_sighting": "Опасность по БПЛА: {region}",
            "missile_threat": "Ракетная угроза: {region}",
        },
        "uk": {
            "air_raid_alert": "Повітряна тривога: {region}",
            "uav_sighting": "Небезпека по БпАК: {region}",
            "missile_threat": "Ракетна загроза: {region}",
        },
    },
}
_ALL_CLEAR = {
    "ru": "Отмена тревоги: {region}",
    "uk": "Відбій тривоги: {region}",
}


def canonical_message(kind: str, country: str, region: str,
                      language: str = "ru", cancellation: bool = False) -> str:
    """Return a fixed-vocabulary message for DB/metadata, never free text."""
    language = "uk" if language.lower().startswith("uk") else "ru"
    if cancellation:
        return _ALL_CLEAR[language].format(region=region or "неизвестный район")
    template = _TEMPLATES.get(country, _TEMPLATES["UA"]).get(language, {}).get(kind)
    if template is None:
        return ""
    return template.format(region=region or "неизвестный район")
