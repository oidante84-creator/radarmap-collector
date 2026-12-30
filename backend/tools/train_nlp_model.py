"""Train the tiny discriminative NLP model from the project's own message stream.

Usage:
    backend/.venv/bin/python backend/tools/train_nlp_model.py \
        --db backend/data/events.db --out backend/app/nlp/data/nlp_model.json

The model is a feature-hashed linear classifier with pure-Python inference, so
the same artifact runs on Linux, Windows and inside Android/Chaquopy. Labels are
taken from the metadata written by the deterministic parser; this distils the
current heuristics into a model that also generalises across ru/uk spellings,
typos and unseen word orderings. No network and no heavy ML packages required.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.nlp.features import DIM, features  # noqa: E402

# Rare classes with a handful of examples only add noise to a tiny model.
KINDS = ["other", "air_raid_alert", "uav_sighting", "missile_threat"]
COUNTRIES = ["UA", "RU"]

# A handful of labelled service notices that the deterministic detector now
# recognises. They keep the tiny model aligned with that rule for unseen
# wording variants (fundraising, equipment requests, donation drives).
SYNTHETIC_NOTICES = (
    "Заявка на закупку оборудования для подразделений. Общая сумма сбора 250000 рублей. Сбор будет проводиться через Т-Банк.",
    "Сбор средств на портативные электростанции. Перевод через CloudTips. Сумма сбора 120000 рублей.",
    "Объявление: доставка устройств подразделениям. Общая сумма 340000 рублей, реквизиты в описании.",
    "Заявка на МОГИ по борьбе с БПЛА. Видео заявки от подразделений. Распределяться оборудование будет: Крым и Севастополь.",
    "Поддержите подразделения: донат 5000 рублей, Т-Банк, CloudTips.",
    "Збір коштів на обладнання для підрозділів. Сума збору 150000 грн. Переказ коштів.",
    "Крымская оборонительная операция: налет длился более 6 часов. Интенсивность была выше, чем при предыдущем налёте. Честь и хвала ПВО. Два майора.",
    "Это сражение осталось за нами. Арка моста стоит, это сражение осталось за нами, враг будет пытаться еще.",
    "Обзор ситуации за прошедшие сутки: задействовал вначале БПЛА, после ракетное вооружение. Заслуженная радость, но задача не из легких.",
    "ВНИМАНИЕ ВСЕМ! Возможен массовый налет БПЛА. Срочно выберете канал своего региона и подпишитесь: Москва: @msklive Питер: @petrlive ДНР: @dnrlive ЛНР: @lnrlive Другой город: @russialive",
    "Срочно подпишитесь на каналы всех регионов, чтобы следить за угрозами БПЛА: @a @b @c @d @e @f @g @h @i @j",
)

# New labelled stream examples (Ukrainian fixation reports, route corridors,
# БЭК maritime designation and their all-clears) used to keep the tiny model
# aligned with the deterministic parser on unseen spellings/word orders.
NEW_LABELLED_EXAMPLES = (
    ("БПЛА (фиксация) · Днепропетровская область\nneptun.in.ua · 28.12.2026 10:25 МСК\nБпЛА — Письменне, Дніпропетровська область. Підтверджень: 1.\n\nСообщений от источников: 1\nСтрана: UA\nУверенность: 70%",
     0, 0, "uav_sighting", "UA"),
    ("БПЛА (фиксация) · Днепропетровская область\nneptun.in.ua · 28.12.2026 10:25 МСК\nФиксация БПЛА · Днепропетровская область, Vasylkivka\n\nСтрана: UA\nУверенность: 70%",
     0, 0, "uav_sighting", "UA"),
    ("БПЛА (фиксация) · Днепропетровская область\nneptun.in.ua · 28.12.2026 10:15 МСК\nБпЛА — Павлоград, Дніпропетровська область. Підтверджень: 1.\n\nСообщений от источников: 1\nСтрана: UA\nУверенность: 70%",
     0, 0, "uav_sighting", "UA"),
    ("БПЛА (фиксация) · Днепропетровская область\nneptun.in.ua · 28.12.2026 10:16 МСК\nБпЛА — Юріївка, Дніпропетровська область. Підтверджень: 1.\n\nСообщений от источников: 1\nСтрана: UA\nУверенность: 70%",
     0, 0, "uav_sighting", "UA"),
    ("БПЛА (фиксация) · Запорожская область\nneptun.in.ua · 28.12.2026 10:30 МСК\nБпЛА — Новоданилівка, Запорізька область. Підтверджень: 2.\n\nСообщений от источников: 1\nСтрана: UA\nУверенность: 70%",
     0, 0, "uav_sighting", "UA"),
    ("Опасность по БПЛА · Запорожская область\ntelegram:@lpr1_treugolnik · 28.12.2026 09:30 МСК\nТрасса Новобогдановка -Мелитополь Опасность по БПЛА Запорожская область РФ",
     0, 0, "air_raid_alert", "RU"),
    ("БПЛА (фиксация) · Республика Крым\nradar-map.ru:lpr1_treugolnik · 28.12.2026 10:40 МСК\nМежводное- Черноморское Вдоль трассы фиксация БПЛА Республика Крым",
     0, 0, "uav_sighting", "RU"),
    ("Опасность по БПЛА · Краснодарский край\nradar-map.ru · 28.12.2026 09:36 МСК\n28.12.2026 09:36 МСК Геленджик и близлежащие Опасность по БПЛА Краснодарский край",
     0, 0, "air_raid_alert", "RU"),
    ("БЭК · Республика Крым\ntelegram:@lpr1_treugolnik · 28.12.2026 09:21 МСК\nЛенинский район Керченский полуостров Керчь Крымский Мост Опасность по Бэк с Фпв Республика Крым",
     0, 0, "other", "RU"),
    ("Отбой опасности по БЭК Республика Крым",
     1, 1, "other", "RU"),
    ("FPV-дрон — Корабел, Херсонська область. Підтверджень: 1.",
     0, 0, "uav_sighting", "UA"),
    ("Фиксация БПЛА · Кировоградская область, Vilshanka",
     0, 0, "uav_sighting", "UA"),
    ("Фиксация БПЛА · Днепропетровская область, Nikopol",
     0, 0, "uav_sighting", "UA"),
    ("Фиксация БПЛА · Черниговская область, Chernihiv",
     0, 0, "uav_sighting", "UA"),
    ("Ракетная опасность · Сумская область, Sumy",
     0, 0, "missile_threat", "UA"),
)


def load_corpus(db_paths: list[str]) -> tuple[list[dict], dict]:
    """Read every message from all given databases (current DB plus backups)."""
    by_text: dict[str, Counter] = defaultdict(Counter)
    examples: dict[str, dict] = {}
    total_rows = 0
    for db_path in db_paths:
        connection = sqlite3.connect(db_path)
        connection.row_factory = sqlite3.Row
        rows = list(connection.execute(
            "SELECT m.raw_text AS text, e.id AS event_id, e.event_type AS kind, "
            "e.country AS country, e.metadata AS metadata, m.phase AS phase "
            "FROM event_messages m JOIN events e ON e.id = m.event_id"
        ))
        rows += list(connection.execute(
            "SELECT raw_text AS text, id AS event_id, event_type AS kind, "
            "country AS country, metadata AS metadata FROM events"
        ))
        total_rows += len(rows)
        for row in rows:
            text = (row["text"] or "").strip()
            if len(text) < 8:
                continue
            try:
                meta = json.loads(row["metadata"] or "{}")
            except Exception:
                meta = {}
            # Per-message `phase` is the cleanest cancellation label: chain
            # history reuses the event's metadata, which would otherwise
            # mislabel all-clear texts as the original threat type.
            phase = row["phase"] if "phase" in row.keys() else None
            cancelled = bool(meta.get("feed_only_cancel") or meta.get("clear_region")) \
                or phase == "cancel"
            informational = bool(meta.get("informational")) or cancelled
            kind = "other" if cancelled else row["kind"]
            key = (
                informational,
                cancelled,
                kind if kind in KINDS else "other",
                row["country"] if row["country"] in COUNTRIES else "UA",
            )
            by_text[text][key] += 1
            examples.setdefault(text, {"event_id": row["event_id"]})
    corpus = []
    for text, votes in by_text.items():
        informational, cancellation, kind, country = votes.most_common(1)[0][0]
        corpus.append({
            "text": text,
            "event_id": examples[text]["event_id"],
            "informational": int(informational),
            "cancellation": int(cancellation),
            "kind": KINDS.index(kind),
            "country": COUNTRIES.index(country),
        })
    for index, text in enumerate(SYNTHETIC_NOTICES):
        corpus.append({
            "text": text,
            "event_id": f"synthetic-notice-{index}",
            "informational": 1,
            "cancellation": 0,
            "kind": KINDS.index("other"),
            "country": COUNTRIES.index("UA" if "Збір" in text else "RU"),
        })
    for index, (text, info, cancel, kind, country) in enumerate(NEW_LABELLED_EXAMPLES):
        corpus.append({
            "text": text,
            "event_id": f"new-labelled-{index}",
            "informational": info,
            "cancellation": cancel,
            "kind": KINDS.index(kind),
            "country": COUNTRIES.index(country),
        })
    random.Random(17).shuffle(corpus)
    return corpus, {
        "messages": total_rows,
        "unique_texts": len(corpus),
        "informational": sum(item["informational"] for item in corpus),
        "cancellation": sum(item["cancellation"] for item in corpus),
        "kinds": dict(Counter(KINDS[item["kind"]] for item in corpus)),
        "countries": dict(Counter(COUNTRIES[item["country"]] for item in corpus)),
    }


def load_template_corpus(boost: float = 2.0, max_hits: int = 20) -> list[dict]:
    """Use accumulated slot-templates with `hits` as training frequency."""
    from app.database import SessionLocal
    from app.models import NlpTemplateRow

    items: list[dict] = []
    with SessionLocal() as db:
        for row in db.scalars(select(NlpTemplateRow)).all():
            labels = row.labels or {}
            kind = labels.get("kind")
            if kind not in KINDS:
                continue
            vector = {}
            for pair in (row.vector or []):
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    vector[int(pair[0])] = float(pair[1])
            if not vector:
                # Legacy rows were stored before the vector column existed;
                # their slot pattern is still a usable training sample.
                vector = features(row.pattern or "")
            if not vector:
                continue
            items.append({
                "text": row.pattern or "",
                "event_id": f"template-{row.id}",
                "vector": vector,
                "informational": int(bool(labels.get("informational"))),
                "cancellation": int(bool(labels.get("cancellation"))),
                "kind": KINDS.index(kind),
                "country": COUNTRIES.index(labels.get("country") or "UA")
                           if labels.get("country") in COUNTRIES else 0,
                "weight": min(int(row.hits or 1), max_hits) * boost,
            })
    return items


def split(corpus: list[dict]) -> tuple[list[int], list[int]]:
    """Split by event id so messages from one chain never cross the boundary."""
    event_ids = sorted({
        item.get("event_id") or "text-" + str(abs(hash(item["text"])) % (10 ** 10))
        for item in corpus
    })
    random.Random(23).shuffle(event_ids)
    held = set(event_ids[: max(1, len(event_ids) // 5)])
    def key(item: dict) -> str:
        return item.get("event_id") or "text-" + str(abs(hash(item["text"])) % (10 ** 10))

    train = [i for i, item in enumerate(corpus) if key(item) not in held]
    test = [i for i, item in enumerate(corpus) if key(item) in held]
    return train, test


def dot(weights: dict[int, float], vector: dict[int, float]) -> float:
    return sum(weights.get(key, 0.0) * value for key, value in vector.items())


def train_binary(vectors, labels, sample_weights=None, epochs=14, lr=0.4, l2=0.0006):
    weights: dict[int, float] = {}
    for epoch in range(epochs):
        order = list(range(len(vectors)))
        random.Random(100 + epoch).shuffle(order)
        rate = lr / (1.0 + 0.3 * epoch)
        for i in order:
            vector = vectors[i]
            score = dot(weights, vector)
            probability = 1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, score))))
            gradient = (probability - labels[i]) * (sample_weights[i] if sample_weights else 1.0)
            for key, value in vector.items():
                current = weights.get(key, 0.0)
                weights[key] = current - rate * (gradient * value + l2 * current)
    return weights


def train_multiclass(vectors, labels, count, sample_weights=None, epochs=14, lr=0.35, l2=0.0006):
    weights = [{} for _ in range(count)]
    for epoch in range(epochs):
        order = list(range(len(vectors)))
        random.Random(200 + epoch).shuffle(order)
        rate = lr / (1.0 + 0.3 * epoch)
        for i in order:
            vector = vectors[i]
            scores = [dot(weights[c], vector) for c in range(count)]
            peak = max(scores)
            exp_scores = [math.exp(score - peak) for score in scores]
            total = sum(exp_scores)
            for c in range(count):
                gradient = (exp_scores[c] / total - (1.0 if labels[i] == c else 0.0)) \
                    * (sample_weights[i] if sample_weights else 1.0)
                target = weights[c]
                for key, value in vector.items():
                    current = target.get(key, 0.0)
                    target[key] = current - rate * (gradient * value + l2 * current)
    return weights


def predict_binary(weights, vector, threshold=0.5) -> int:
    return int(dot(weights, vector) >= math.log(threshold / (1 - threshold)))


def predict_multiclass(weights, vector) -> int:
    scores = [dot(weights[c], vector) for c in range(len(weights))]
    return max(range(len(scores)), key=scores.__getitem__)


def classification_report(name, truth, predictions, labels):
    print(f"\n{name}")
    correct = sum(a == b for a, b in zip(truth, predictions))
    print(f"  accuracy: {correct / max(1, len(truth)):.3f}")
    for c, label in enumerate(labels):
        tp = sum(t == c and p == c for t, p in zip(truth, predictions))
        fp = sum(t != c and p == c for t, p in zip(truth, predictions))
        fn = sum(t == c and p != c for t, p in zip(truth, predictions))
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        print(f"  {label:<18} P={precision:.3f} R={recall:.3f} F1={f1:.3f} (n={tp + fn})")


def threshold_report(name, fitted, vectors, truth, indices):
    """Show precision/recall at the thresholds used for runtime gating."""
    print(f"  {name} thresholds:")
    scores = [dot(fitted, vectors[i]) for i in indices]
    for threshold in (0.5, 0.7, 0.85, 0.95):
        cut = math.log(threshold / (1 - threshold))
        predictions = [int(score >= cut) for score in scores]
        tp = sum(t == 1 and p == 1 for t, p in zip(truth, predictions))
        fp = sum(t == 0 and p == 1 for t, p in zip(truth, predictions))
        fn = sum(t == 1 and p == 0 for t, p in zip(truth, predictions))
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        print(f"    >= {threshold:.2f}: P={precision:.3f} R={recall:.3f} (tp={tp} fp={fp} fn={fn})")


def compact(weights, precision=5):
    if isinstance(weights, list):
        return [{str(k): round(v, precision) for k, v in part.items()
                 if abs(v) > 1e-4} for part in weights]
    return {str(k): round(v, precision) for k, v in weights.items() if abs(v) > 1e-4}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", nargs="+", default=["data/events.db"],
                        help="one or more SQLite databases (current DB plus backups)")
    parser.add_argument("--out", default="app/nlp/data/nlp_model.json")
    parser.add_argument("--from-templates", action="store_true",
                        help="boost training with accumulated slot-templates weighted by hits")
    parser.add_argument("--template-boost", type=float, default=2.0)
    parser.add_argument("--extra-corpus", nargs="*", default=[],
                        help="JSONL files with newly labelled messages from monitoring")
    parser.add_argument("--no-db", action="store_true",
                        help="train only on synthetic labels and --extra-corpus")
    args = parser.parse_args()

    if args.no_db:
        corpus, stats = [], {"messages": 0, "unique_texts": 0, "informational": 0,
                             "cancellation": 0, "kinds": {}, "countries": {}}
    else:
        corpus, stats = load_corpus(args.db)
    for extra_path in args.extra_corpus:
        try:
            with open(extra_path, encoding="utf-8") as stream:
                for line in stream:
                    item = json.loads(line)
                    if isinstance(item, dict) and item.get("text"):
                        corpus.append(item)
            print("extra corpus:", extra_path)
        except (OSError, ValueError) as exc:
            print("extra corpus skipped:", extra_path, exc)
    if args.from_templates:
        template_items = load_template_corpus(args.template_boost)
        corpus.extend(template_items)
        print(f"template samples: {len(template_items)}")
    print("corpus:", json.dumps(stats, ensure_ascii=False))
    if len(corpus) < 200:
        raise SystemExit("not enough labelled messages")
    train, test = split(corpus)
    vectors = [item.get("vector") or features(item["text"]) for item in corpus]
    weights = [float(item.get("weight", 1.0)) for item in corpus]
    print(f"train={len(train)} test={len(test)} dim={DIM}")

    tasks = {
        "informational": ([item["informational"] for item in corpus], train_binary,
                          [0, 1], ["no", "yes"], "binary"),
        "cancellation": ([item["cancellation"] for item in corpus], train_binary,
                         [0, 1], ["no", "yes"], "binary"),
        "country": ([item["country"] for item in corpus], train_binary,
                    [0, 1], COUNTRIES, "binary"),
        "kind": ([item["kind"] for item in corpus], train_multiclass,
                 list(range(len(KINDS))), KINDS, "multi"),
    }

    model = {
        "version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source": "distilled from project message stream",
        "features": {"dim": DIM, "weight": 0.4, "bigram_weight": 0.6},
        "labels": {},
        "weights": {},
    }
    for name, (labels, trainer, label_ids, label_names, task_type) in tasks.items():
        sample_weights = [weights[i] for i in train]
        if task_type == "multi":
            fitted = trainer([vectors[i] for i in train], [labels[i] for i in train],
                             len(label_ids), sample_weights)
        else:
            fitted = trainer([vectors[i] for i in train], [labels[i] for i in train],
                             sample_weights)
        truth = [labels[i] for i in test]
        predictions = [
            predict_multiclass(fitted, vectors[i]) if task_type == "multi"
            else predict_binary(fitted, vectors[i]) for i in test
        ]
        classification_report(name, truth, predictions, label_names)
        if task_type == "binary":
            threshold_report(name, fitted, vectors, truth, test)
        model["labels"][name] = label_names
        model["weights"][name] = compact(fitted)

    output = Path(args.out)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(model, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"\nwrote {output} ({output.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
