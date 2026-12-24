"""Shared HTTP helper for token-free public data sources.

`fetch_changed` avoids reprocessing identical payloads during fast polling.
If a source is unreachable directly, an optional AmneziaWG SOCKS5 proxy is used.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from datetime import datetime, timezone

import httpx

from ..config import get_settings

settings = get_settings()

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; RadarMap/1.0; OSINT aggregator)",
    "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
}

_fingerprints: dict[str, tuple[str, float]] = {}
_last_success: dict[str, datetime] = {}
_vpn_used: dict[str, bool] = {}


_CLIENTS: dict[str | None, httpx.AsyncClient] = {}
_POLL_COUNT = 0


def poll_count() -> int:
    return _POLL_COUNT


async def _request(url: str, headers: dict[str, str], timeout: float, proxy: str | None) -> httpx.Response:
    client = _CLIENTS.get(proxy)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=timeout, follow_redirects=True, proxy=proxy,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        _CLIENTS[proxy] = client
    return await client.get(url, headers=headers)


async def fetch_url(url: str, *, headers: dict[str, str] | None = None, timeout: float = 25) -> httpx.Response:
    global _POLL_COUNT
    _POLL_COUNT += 1
    request_headers = {**DEFAULT_HEADERS, **(headers or {})}
    try:
        response = await _request(url, request_headers, timeout, None)
        if response.status_code == 200:
            _last_success[url] = datetime.now(timezone.utc)
            _vpn_used[url] = False
            return response
        if response.status_code == 503:
            # Upstream rate-limiting (e.g. radar-map.ru nginx) often returns a
            # short burst of 503s; retry with backoff before giving up.
            for delay in (1.0, 2.5, 4.0):
                await asyncio.sleep(delay)
                retry = await _request(url, request_headers, timeout, None)
                if retry.status_code == 200:
                    _last_success[url] = datetime.now(timezone.utc)
                    _vpn_used[url] = False
                    return retry
                response = retry
    except Exception:
        pass

    # Read the proxy URL at call time: the VPN controller may switch ports or
    # configs after settings were first loaded.
    from ..vpnctl import proxy_url as live_proxy_url, rotate_now
    proxy_url = (live_proxy_url() or os.environ.get("VPN_SOCKS_URL")
                 or settings.vpn_socks_url)
    if settings.vpn_enabled or os.environ.get("VPN_ENABLED", "").lower() == "true":
        for attempt in (0, 1):
            try:
                response = await _request(url, request_headers, timeout, proxy_url)
                if response.status_code == 200:
                    _last_success[url] = datetime.now(timezone.utc)
                    _vpn_used[url] = True
                    return response
            except Exception:
                pass
            if attempt == 0 and rotate_now():
                proxy_url = live_proxy_url() or proxy_url
    if "response" in locals():
        return response
    return httpx.Response(503, request=httpx.Request("GET", url))


async def fetch_changed(url: str, *, headers: dict[str, str] | None = None, timeout: float = 25) -> httpx.Response | None:
    """Return the response only when its body changed since the last successful poll."""
    response = await fetch_url(url, headers=headers, timeout=timeout)
    if response.status_code != 200:
        return response
    now = time.time()
    stale = [key for key, (_digest, seen) in _fingerprints.items() if now - seen > 172800]
    for key in stale:
        _fingerprints.pop(key, None)
    fingerprint = hashlib.md5(response.content).hexdigest()
    previous = _fingerprints.get(url)
    if previous and previous[0] == fingerprint:
        return None
    _fingerprints[url] = (fingerprint, time.time())
    return response


def source_health(url: str, interval_seconds: int) -> dict:
    moment = _last_success.get(url) if url else None
    if not moment:
        return {"healthy": False, "last_success": None, "via_vpn": False}
    age = (datetime.now(timezone.utc) - moment).total_seconds()
    return {
        "healthy": age <= max(120, interval_seconds * 3),
        "last_success": moment.isoformat(),
        "via_vpn": _vpn_used.get(url, False),
    }
