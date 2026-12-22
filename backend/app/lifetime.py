"""Single source of truth for marker lifetime and threat classification.

Mirrors the frontend `threatKindOf` so the same icon gets the same TTL on the
backend, regardless of the source country.
"""

from __future__ import annotations

# Minutes. `None` means "until an explicit cancellation" (handled by the ledger).
TTL_MINUTES: dict[str, float] = {
    "attention": 90,
    "danger": 90,
    "bpla": 90,
    "fpv": 30,
    "uab": 40,
    "rocket": 120,
    "boom": 30,
    "balloon": 90,
    "artillery": 30,
    "strike": 30,
    "no": 720,
    "no_entry": 720,
    "bek": 40,
    "neptun": 40,
}


def threat_kind(
    event_type: str,
    subtype: str = "",
    chain_type: str = "",
    confidence: float = 1.0,
    source: str = "",
    metadata: dict | None = None,
    text: str = "",
) -> str:
    metadata = metadata or {}
    if metadata.get("informational"):
        return "info"
    lowered_text = f"{text} {metadata.get('description', '')}".lower()
    if "нептун" in lowered_text or "neptun" in lowered_text:
        return "neptun"
    if chain_type in {"attention_area", "attention_icon"}:
        return "attention"
    if chain_type in {"uav_area_alert", "uav_district_danger", "danger_icon"}:
        return "danger"
    if chain_type == "uab_danger":
        return "uab"
    if chain_type == "rocket_danger":
        return "rocket"
    if subtype == "airport_closed":
        return "no"
    if subtype == "bridge_closed":
        return "no_entry"
    if subtype == "artillery":
        return "artillery"
    if subtype == "balloon":
        return "balloon"
    if subtype == "kab":
        return "uab"
    if subtype == "fpv":
        return "fpv"
    if event_type == "missile_threat":
        return "rocket"
    if event_type == "strike":
        return "strike"
    if event_type == "air_defense":
        return "boom"
    if "nasa_firms" in source.lower():
        return "satellite"
    if event_type == "uav_sighting":
        return "attention" if confidence < 0.62 else "bpla"
    return "danger"


def ttl_minutes(
    event_type: str,
    subtype: str = "",
    chain_type: str = "",
    confidence: float = 1.0,
    source: str = "",
    metadata: dict | None = None,
    fallback: float | None = None,
    text: str = "",
) -> float:
    """Lifetime for this marker kind; source hints are used only as fallback."""
    if (metadata or {}).get("map_layer") == "lbs":
        # The front line is a map layer, not a fading event. It is refreshed
        # by its own ingestor, not cleared by an all-clear message.
        return 0
    kind = threat_kind(event_type, subtype, chain_type, confidence, source, metadata, text)
    if kind in TTL_MINUTES:
        return TTL_MINUTES[kind]
    return float(fallback or 90)
