"""Detection of past-event reports that must not paint the live map.

Sources publish summaries of completed overnight activity in Russian, Ukrainian
and English ("сегодня ночью сбито N БПЛА", "ЗБИТО/ПОДАВЛЕНО 76 ЦІЛЕЙ",
"shot down 40 drones overnight"). They stay in the feed but must not appear on
the map as if the danger were still active.
"""

from __future__ import annotations

import re

_HIGH = [re.compile(p, re.IGNORECASE | re.UNICODE) for p in (
    # Russian
    r"\bсегодня\s+ночью\b",
    r"\bпрошедш\w*\s+ноч",
    r"\bминувш\w*\s+ноч",
    r"\bв\s+течени[еи]\s+ночи\b",
    r"\bночью\s+(?:был|было|произошл|зафиксир)",
    r"\bза\s+ночь\b",
    r"\bза\s+прошедш\w+\s+(?:сутки|ноч)",
    r"\bза\s+минувш\w+\s+(?:сутки|ноч)",
    r"\b\d{2,}\s+(?:бпла|дрон\w*|ракет\w*|беспилотник\w*)",
    r"\b(?:уничтожен\w*|сбит\w*)\s+\d{2,}",
    r"\bсбито\s*[/\-–]\s*подавлено\b",
    r"\bпо\s+предварительным\s+данным\b",
    r"\bитог\w*\s+(?:за|по)\b",
    r"\bсводк[аи]\b",
    # Ukrainian
    r"\bу\s+ніч\s+на\b",
    r"\bпротягом\s+ночі\b",
    r"\bза\s+ніч\b",
    r"\bза\s+попередніми\s+даними\b",
    r"\bзбито\s*[/\-–]\s*подавлено\b",
    r"\b(?:збито|подавлено|знищено)\s+\d{2,}\b",
    r"\b(?:атакував|атакували)\s+\d{2,}\b",
    r"\b\d{2,}\s+(?:ворож\w*|ударн\w*)?\s*"
    r"(?:бпла|дрон\w*|ціл\w*|ракет\w*)\b",
    r"\bповітряний\s+напад\s+відбивали\b",
    r"\bпідсумк\w*",
    # English / other countries
    r"\bshot\s+down\b",
    r"\bneutrali[sz]ed\b",
    r"\bintercepted\s+\d{2,}\b",
    r"\b(?:overnight|last\s+night)\b",
    r"\bпісля\s+(?:\w+\s+){0,3}обстріл",
    r"\bвнаслідок\s+(?:\w+\s+){0,3}обстріл",
    r"\bпісля\s+(?:\w+\s+){0,3}удар\w*",
)]

_LOW = [re.compile(p, re.IGNORECASE | re.UNICODE) for p in (
    r"\bбыл[оаи]?\s+(?:уничтожен\w*|сбит\w*)",
    r"\bуничтожен[оаы]?\b",
    r"\bсбит[оаы]?\b",
    r"\bпострадавших\s+(?:и\s+повреждений\s+)?нет\b",
    r"\bбез\s+пострадавших\b",
    r"\bповреждени[йя]\s+нет\b",
)]

_NEG = [re.compile(p, re.IGNORECASE | re.UNICODE) for p in (
    # Russian live alerts
    r"\bопасность\b",
    r"\bтревог\w*\b",
    r"\bугроза\b",
    r"\bатака\s+продолжается\b",
    r"\bобъявлен\w*\b",
    r"\bбпла\s+(?:летит|движется|курсом|замечен|на\s+подлёте)",
    r"\bракет\w*\s+(?:летит|движется|курсом)",
    # Ukrainian live alerts
    r"\bнебезпека\b",
    r"\bзагроз\w*\b",
    r"\bоголошено\b",
    r"\bбпла\s+(?:летить|рухається|курсом|наближається)\b",
    r"\bракет\w*\s+(?:летить|рухається|курсом)\b",
    # English live alerts
    r"\bair\s+raid\s+alert\b",
    r"\bdrone\w*\s+(?:inbound|approaching)\b",
)]


def is_past_report(text: str) -> bool:
    """True if the text is a summary of past events, not an active threat."""
    if not text or len(text) < 20:
        return False
    if any(p.search(text) for p in _NEG):
        return False
    if any(p.search(text) for p in _HIGH):
        return True
    low = sum(1 for p in _LOW if p.search(text))
    return low >= 2
