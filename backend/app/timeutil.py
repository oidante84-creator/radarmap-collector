"""Serialization helpers: the UI shows Moscow time and derived pipeline fields."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .schemas import Event, EventSubtype, EventType

MSK = timezone(timedelta(hours=3))

THREAT_BY_SUBTYPE = {
    EventSubtype.SHAHED: "uav",
    EventSubtype.RECONNAISSANCE: "uav",
    EventSubtype.FPV: "uav",
    EventSubtype.KAB: "cab",
    EventSubtype.CRUISE_MISSILE: "missile",
    EventSubtype.BALLISTIC: "ballistic",
    EventSubtype.BALLOON: "balloon",
    EventSubtype.AIRPORT_CLOSED: "airport",
    EventSubtype.BRIDGE_CLOSED: "bridge",
}
THREAT_BY_TYPE = {
    EventType.STRIKE: "strike",
    EventType.AIR_DEFENSE: "air_defense",
    EventType.AIR_RAID_ALERT: "uav",
    EventType.OTHER: "other",
}
OFFICIAL_SOURCES = ("alerts.com.ua", "radar-map.ru", "radar-russia.ru", "nasa_firms")

RU_SOURCES = ("radar-map.ru", "bplaalert.ru", "radar-russia.ru")
UA_SOURCES = ("uavradar.live", "alerts.com.ua", "neptun.in.ua")
RU_TG_CHANNELS = (
    "vrv_radar", "locatorru", "lpr1_treugolnik", "dpr_channel",
    "krasnodar_nebo_radar", "radar_volgograd", "radarrussiia", "radar_plus_bpla",
)
UA_TG_CHANNELS = (
    "kpszsu", "eRadarrua", "monitor_ukr", "povitryanatrivogaaa",
    "DeepStateUA", "ukrpravda_news", "suspilnenews", "truexanewsua",
)


def source_country(source: str) -> str:
    """Country of the source itself (for marker background), not of the geozone."""
    lowered = source.lower()
    if any(lowered.startswith(prefix.lower()) for prefix in RU_SOURCES):
        return "RU"
    if any(lowered.startswith(prefix.lower()) for prefix in UA_SOURCES):
        return "UA"
    if lowered.startswith("telegram"):
        for channel in UA_TG_CHANNELS:
            if channel.lower() in lowered:
                return "UA"
        for channel in RU_TG_CHANNELS:
            if channel.lower() in lowered:
                return "RU"
    return "OTHER"


def msk_iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(MSK).isoformat()


def threat_type(event: Event) -> str:
    if event.metadata.get("cancellation") or event.metadata.get("informational"):
        return "all_clear"
    # Designations follow the event's own semantics, not its country or source.
    chain = event.chain_type or ""
    state_threat = str(event.metadata.get("threat") or "") if event.metadata.get("map_state") else ""
    if chain == "rocket_danger" or state_threat == "rocket":
        return "missile"
    if chain == "uab_danger" or state_threat == "cab":
        return "cab"
    if chain in {"uav_area_alert", "uav_district_danger", "danger_icon"} or state_threat == "uav":
        return "uav"
    if chain in {"attention_area", "attention_icon"} or state_threat == "attention":
        return "attention"
    if state_threat == "air_defense":
        return "air_defense"
    if event.subtype in THREAT_BY_SUBTYPE:
        return THREAT_BY_SUBTYPE[event.subtype]
    return THREAT_BY_TYPE.get(event.event_type, "other")


def confidence_level(source: str, confidence: float) -> str:
    if source.startswith("telegram"):
        return "unverified"
    if any(source.startswith(prefix) for prefix in OFFICIAL_SOURCES):
        return "official" if confidence >= 0.8 else "verified"
    return "verified"


def serialize(event: Event, compact: bool = False) -> dict:
    payload = event.model_dump(mode="json")
    if compact:
        # Full message history is huge for 2000+ events. The feed only needs
        # the count; the popup can show the last few messages on demand.
        history = payload.get("metadata", {}).get("history")
        if isinstance(history, list):
            payload["metadata"]["history_total"] = len(history)
            payload["metadata"]["history"] = []
    payload["timestamp_msk"] = msk_iso(event.timestamp)
    payload["threat_type"] = threat_type(event)
    payload["source_country"] = source_country(event.source)
    payload["event_status"] = (
        "cleared" if event.status.value == "cancelled"
        else "decaying" if event.opacity < 1
        else "confirmed" if event.confidence >= 0.8
        else "active"
    )
    payload["confidence_level"] = confidence_level(event.source, event.confidence)
    payload["first_seen"] = msk_iso(event.created_at)
    payload["last_seen"] = msk_iso(event.timestamp)
    payload["geo"] = {
        "country": event.country.value,
        "region": event.region,
        "district": event.metadata.get("district", ""),
        "locality": event.metadata.get("locality", ""),
        "lat": event.lat,
        "lon": event.lon,
    }
    if compact:
        payload.pop("description", None)
        payload.pop("geo", None)
        # Classifier debug scores stay in the DB; the map/feed do not use them.
        meta = payload.get("metadata")
        if isinstance(meta, dict):
            meta.pop("nlp", None)
            meta.pop("canonical", None)
    return payload
