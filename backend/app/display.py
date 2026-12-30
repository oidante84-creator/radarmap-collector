"""Server-side rendering instructions shipped with every cloud event.

Computed in the GitHub collector so phones/PCs receive ready-to-draw data
(icon kind, ПВО backdrop, shading opacity, route/sea/LБС layers) and do not
need to re-run NLP or styling heuristics on the device.
"""

from __future__ import annotations

from .schemas import Event

LEVEL_STYLE = {
    "critical": 0.75, "high": 0.65, "medium": 0.5, "low": 0.35, "info": 0.0,
}
KIND_LEVEL = {
    "rocket": "critical", "aviation": "critical", "neptun": "critical",
    "uab": "critical", "strike": "critical", "bek": "high",
    "artillery": "high", "fpv": "high", "danger": "medium",
    "boom": "medium", "bpla": "medium", "attention": "low",
    "balloon": "low", "no": "low", "no_entry": "low", "info": "info",
}


def threat_kind(event: Event) -> str:
    meta = event.metadata or {}
    text = f"{event.raw_text or ''} {event.description or ''}".lower()
    if meta.get("informational") or meta.get("threat_type") == "all_clear":
        return "info"
    if event.subtype.value == "bek" or event.event_type.value == "maritime":
        return "bek"
    if "нептун" in text or "neptun" in text:
        return "neptun"
    chain = event.chain_type or ""
    state = str(meta.get("threat") or "") if meta.get("map_state") else ""
    if state == "rocket":
        return "rocket"
    if state == "cab":
        return "uab"
    if state == "air_defense":
        return "boom"
    if state == "balloon":
        return "balloon"
    if state == "attention":
        return "attention"
    if state == "bpla" or (state == "uav" and (event.scope == "district" or meta.get("district"))):
        return "bpla"
    if chain in {"attention_area", "attention_icon"}:
        return "attention"
    if chain in {"uav_area_alert", "uav_district_danger", "danger_icon"}:
        return "danger"
    if chain == "uab_danger":
        return "uab"
    if chain == "rocket_danger":
        return "rocket"
    if event.subtype.value == "airport_closed" or meta.get("threat_type") == "airport":
        return "no"
    if event.subtype.value == "bridge_closed" or meta.get("threat_type") == "bridge":
        return "no_entry"
    if event.subtype.value == "artillery":
        return "artillery"
    if event.subtype.value == "balloon":
        return "balloon"
    if event.subtype.value == "kab":
        return "uab"
    if event.subtype.value == "fpv":
        return "fpv"
    if event.subtype.value == "shahed":
        return "bpla"
    if meta.get("aviation_focus"):
        return "aviation"
    if event.event_type.value == "missile_threat":
        return "rocket"
    if event.event_type.value == "strike":
        return "strike"
    if event.event_type.value == "air_defense":
        return "boom"
    if event.event_type.value == "uav_sighting":
        return "attention" if event.confidence < 0.62 else "bpla"
    return "danger"


def display_of(event: Event) -> dict:
    """Precomputed render instructions attached to metadata on the collector."""
    meta = event.metadata or {}
    kind = threat_kind(event)
    level = KIND_LEVEL[kind]
    defense = bool(meta.get("air_defense")) and (
        bool(meta.get("defense_work")) or kind == "boom"
    )
    alert = kind != "info" and (
        event.chain_type == "uav_area_alert"
        or "тревог" in f"{event.title} {event.raw_text}".lower()
        or "тривог" in f"{event.title} {event.raw_text}".lower()
    )
    return {
        "kind": kind,
        "level": level,
        "defense": defense,
        "defense_target": meta.get("defense_target") or "uav",
        "fill_opacity": 0.0 if level == "info" else (0.75 if alert else LEVEL_STYLE[level]),
        "marker": bool(
            meta.get("map_layer") == "lbs"
            or kind in {"bek", "no", "no_entry", "strike", "rocket", "uab", "neptun"}
            or event.scope != "oblast"
            or kind not in {"danger", "bpla", "attention", "rocket"}
        ),
        "lbs": meta.get("map_layer") == "lbs",
        "route_line": meta.get("route_line"),
        "sea_point": meta.get("sea_point"),
    }
