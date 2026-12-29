"""Chain templates from the project brief: start / repeat / cancel for each designation.

`fade='timeout'` means 30 minutes after the last confirmation (fixations, PVO).
`fade='explicit'` means the event lives until an explicit all-clear message.
Each tuple contains alternative phrases — any of them matches the phase.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..schemas import EventSubtype, EventType
from .gazetteer import normalize_text


@dataclass(frozen=True)
class ChainRule:
    key: str
    start: tuple[str, ...]
    repeat: tuple[str, ...]
    cancel: tuple[str, ...]
    event_type: EventType
    subtype: EventSubtype
    fade: str
    defense_target: str = ""


RULES: tuple[ChainRule, ...] = (
    ChainRule("airport_closed", ("аэропорт закрыт", "закрытие аэропорта", "аэропорт.*закрыт",
                                 "введены.*ограничения", "введение ограничений"),
              ("остаётся закрытым", "остается закрытым", "ограничения.*действуют"),
              ("аэропорт открыт", "сняты.*ограничения", "ограничения сняты"),
              EventType.OTHER, EventSubtype.AIRPORT_CLOSED, "explicit"),
    ChainRule("bridge_closed", ("закрытие крымского моста", "крымск.*мост.*закрыт"),
              ("мост перекрыт",), ("мост открыт", "разрешено движение"),
              EventType.OTHER, EventSubtype.BRIDGE_CLOSED, "explicit"),
    ChainRule("neptun_fix", ("пкр.*нептун", "нептун"), ("пкр.*нептун",),
              ("нептун.*не фиксируется",), EventType.MISSILE_THREAT,
              EventSubtype.CRUISE_MISSILE, "timeout", "rocket"),
    ChainRule("bek_fix", ("фиксация бэк", "безэкипажный катер",
                          "опасность по бэк", "тревога по бэк"),
              ("бэк сохраняется", "бэк с фпв"),
              ("бэк.*не фиксируется", "отбой.*бэк"),
              EventType.MARITIME, EventSubtype.BEK, "timeout", "uav"),
    ChainRule("uab_danger", ("опасность уаб", "опасность управляемой авиабомб"),
              ("уаб сохраняется",), ("отбой.*уаб", "отмена.*уаб"),
              EventType.MISSILE_THREAT, EventSubtype.KAB, "explicit", "rocket"),
    ChainRule("uab_fix", ("фиксация уаб",), ("уаб сохраняется", "повторная фиксация уаб"),
              ("уаб.*не фиксируется",), EventType.MISSILE_THREAT, EventSubtype.KAB, "timeout", "rocket"),
    ChainRule("fpv_fix", ("фиксация fpv", "фиксация фпв"), ("fpv сохраняется", "повторная фиксация fpv"),
              ("fpv.*не фиксируется",), EventType.UAV_SIGHTING, EventSubtype.FPV, "timeout", "uav"),
    ChainRule("rocket_fix", ("фиксация ракеты", "фиксация авиации"),
              ("ракета сохраняется", "авиация сохраняется"), ("ракета.*не фиксируется",),
              EventType.MISSILE_THREAT, EventSubtype.CRUISE_MISSILE, "timeout", "rocket"),
    ChainRule("rocket_danger", ("ракетная опасность", "авиационная опасность"), ("сохраняется",),
              ("отбой.*ракет", "отмена.*ракет", "отбой.*авиацион"),
              EventType.MISSILE_THREAT, EventSubtype.CRUISE_MISSILE, "explicit", "rocket"),
    ChainRule("uav_fix", ("фиксация бпла", "фиксация беспилотника", "фиксация дрона"),
              ("бпла сохраняется", "повторная фиксация"), ("бпла.*не фиксируется", "дрон.*не фиксируется"),
              EventType.UAV_SIGHTING, EventSubtype.RECONNAISSANCE, "timeout", "uav"),
    ChainRule("attention_area", ("внимание по бпла",), ("внимание.*сохраняется",),
              ("отмена внимания",), EventType.AIR_RAID_ALERT, EventSubtype.UNKNOWN, "explicit"),
    ChainRule("attention_icon", ("внимание:", "внимание "), ("внимание для",),
              ("отмена внимания",), EventType.AIR_RAID_ALERT, EventSubtype.UNKNOWN, "explicit"),
    ChainRule("uav_district_danger", ("опасность бпла по", "опасность бпла в",
                                      "опасность по бпла", "опасность бпла"), ("сохраняется",),
               ("отбой.*бпла", "отмена.*бпла"), EventType.AIR_RAID_ALERT,
               EventSubtype.UNKNOWN, "explicit"),
    ChainRule("danger_icon", ("опасность:",), ("опасность для",), ("отбой опасности",),
              EventType.AIR_RAID_ALERT, EventSubtype.UNKNOWN, "explicit"),
    ChainRule("uav_area_alert", ("тревога бпла", "тревога по бпла"),
              ("тревога.*сохраняется", "тревога.*подтверждается"), ("отбой тревоги",),
              EventType.AIR_RAID_ALERT, EventSubtype.UNKNOWN, "explicit"),
    ChainRule("pvo", ("сбитие", "работа пво", "перехват"), ("работа пво", "повторное сбитие"),
              ("сбитий нет", "работа пво завершена"), EventType.AIR_DEFENSE,
              EventSubtype.UNKNOWN, "timeout", "uav"),
)


@dataclass
class ChainMatch:
    rule: ChainRule
    phase: str


def match_chain(text: str) -> ChainMatch | None:
    lower = normalize_text(text)
    best: ChainMatch | None = None
    best_len = 0
    for rule in RULES:
        for phase, phrases in (("cancel", rule.cancel), ("repeat", rule.repeat), ("start", rule.start)):
            for phrase in phrases:
                matched = re.search(phrase, lower) is not None
                if matched and len(phrase) > best_len:
                    best, best_len = ChainMatch(rule, phase), len(phrase)
    return best
