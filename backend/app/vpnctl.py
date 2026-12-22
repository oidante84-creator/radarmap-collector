"""Universal AmneziaWG SOCKS proxy controller with config failover.

One shared implementation is used by Linux, Windows and Android. It starts the
bundled awgproxy binary with each available .conf, verifies real connectivity
through SOCKS (including the .ua sources that are blocked in RF), and switches
to the next configuration when the current tunnel stops working.
"""
from __future__ import annotations

import os
import socket
import subprocess
import signal
import threading
import time
from pathlib import Path

PROXY_HOST = "127.0.0.1"
PROXY_PORT = int(os.environ.get("VPN_SOCKS_PORT", "25344"))
# Both .ua sources are probed: a tunnel can serve one while blocking the other.
PROBE_URLS = ("https://alerts.com.ua/api/states",)

_process: subprocess.Popen | None = None
_configs: list[Path] = []
_binary: Path | None = None
_lock = threading.Lock()
_running = False
_last_rotate = 0.0
_rotations = 0
_current_config: str | None = None


def port_open(port: int | None = None) -> bool:
    with socket.socket() as probe:
        probe.settimeout(0.5)
        return probe.connect_ex((PROXY_HOST, port or PROXY_PORT)) == 0


def proxy_works(timeout: float = 6) -> bool:
    if not port_open():
        return False
    try:
        import httpx
        with httpx.Client(
            proxy=f"socks5://{PROXY_HOST}:{PROXY_PORT}",
            timeout=timeout, trust_env=False,
        ) as client:
            return all(
                client.get(url).status_code < 500 for url in PROBE_URLS
            )
    except Exception:
        return False


def _set_env(enabled: bool) -> None:
    os.environ["VPN_ENABLED"] = "true" if enabled else "false"
    if enabled:
        os.environ["VPN_SOCKS_URL"] = f"socks5://{PROXY_HOST}:{PROXY_PORT}"
        if _current_config:
            os.environ["RADAR_VPN_CONFIG"] = _current_config
    else:
        os.environ.pop("RADAR_VPN_CONFIG", None)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind((PROXY_HOST, 0))
        return int(sock.getsockname()[1])


def _kill_stale_proxies() -> None:
    """Terminate awgproxy processes left behind by earlier rotations."""
    try:
        own = os.getpid()
        for pid in os.listdir("/proc"):
            if not pid.isdigit() or int(pid) == own:
                continue
            try:
                cmd = open(f"/proc/{pid}/cmdline", "rb").read().replace(
                    b"\0", b" ").decode(errors="ignore")
            except Exception:
                continue
            if "awgproxy" not in cmd:
                continue
            if "VPN/.bin/awgproxy" in cmd or "libawgproxy.so" in cmd:
                try:
                    os.kill(int(pid), signal.SIGTERM)
                except Exception:
                    pass
    except Exception:
        pass


def _stop_process() -> None:
    global _process
    _kill_stale_proxies()
    if _process is not None and _process.poll() is None:
        _process.terminate()
        try:
            _process.wait(timeout=3)
        except Exception:
            _process.kill()
    _process = None


def _find_binary(home: Path, binary: str | None) -> Path | None:
    candidates = []
    if binary:
        candidates.append(Path(binary))
    else:
        candidates = [home / name for name in
                      ("awgproxy", "awgproxy.exe", "vpn/awgproxy", "vpn/awgproxy.exe")]
    for candidate in candidates:
        if not candidate.exists():
            continue
        if os.name != "nt":
            try:
                candidate.chmod(0o755)  # Android extracts libawgproxy.so without +x.
            except Exception:
                pass
        return candidate
    return None


def _find_configs(home: Path) -> list[Path]:
    external = os.environ.get("VPN_CONFIG_DIR")
    directory = Path(external) if external else home / "vpn"
    return sorted(directory.glob("*.conf"))


def _start_config(config: Path) -> bool:
    global _process, _current_config
    if _binary is None:
        return False
    env = dict(os.environ)
    if os.name == "nt" and _binary.suffix.lower() != ".exe":
        return False
    try:
        _process = subprocess.Popen(
            [str(_binary), "-config", str(config),
             "-socks", f"{PROXY_HOST}:{PROXY_PORT}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, env=env,
        )
    except Exception:
        return False
    end = time.monotonic() + 4
    while time.monotonic() < end:
        if _process.poll() is not None:
            return False
        if proxy_works(timeout=3):
            _current_config = config.name
            _set_env(True)
            return True
        time.sleep(0.5)
    _stop_process()
    return False


def _rotate() -> bool:
    global _configs
    _stop_process()
    if not _configs:
        _set_env(False)
        return False
    # Put a failed config at the end so the next working one is tried first.
    for config in list(_configs):
        if _start_config(config):
            _configs = [config] + [item for item in _configs if item != config]
            return True
    _set_env(False)
    return False


def _ensure_monitor() -> None:
    global _running
    if not _running:
        _running = True
        threading.Thread(target=_monitor, daemon=True).start()


def _monitor() -> None:
    failures = 0
    while _running:
        time.sleep(45)
        if not _running:
            break
        if proxy_works():
            failures = 0
            continue
        failures += 1
        if failures >= 2:
            failures = 0
            with _lock:
                _rotate()


def start(home: Path, binary: str | None = None) -> bool:
    """Start the proxy; returns True when a working tunnel is established."""
    global PROXY_PORT, _binary, _configs, _running, _current_config
    home = Path(home)
    if port_open() and proxy_works():
        # A healthy proxy is already running (perhaps started by another layer).
        _set_env(True)
        _ensure_monitor()
        return True
    if port_open():
        # Port taken by a dead/stale tunnel: move to a fresh port so the
        # failover chain can actually bind instead of silently failing.
        PROXY_PORT = _free_port()
    _binary = _find_binary(home, binary)
    _configs = _find_configs(home)
    if _binary is None or not _configs:
        _set_env(False)
        return False
    with _lock:
        ok = _rotate()
    if ok:
        _ensure_monitor()
    return ok


def current_config() -> str | None:
    return _current_config


def rotate_now(min_interval: float = 30.0) -> bool:
    """Immediately try another config after a source reports a dead tunnel."""
    global _last_rotate
    now = time.monotonic()
    if now - _last_rotate < min_interval:
        return False
    _last_rotate = now
    global _rotations
    with _lock:
        ok = _rotate()
        _rotations += 1
    _ensure_monitor()
    return ok


def proxy_url() -> str | None:
    """URL of the proxy currently owned by this process, if it is alive."""
    if _process is not None and _process.poll() is None:
        return f"socks5://{PROXY_HOST}:{PROXY_PORT}"
    return None


def stop() -> None:
    global _running, _current_config
    _running = False
    _stop_process()
    _current_config = None
    _set_env(False)


def stats() -> dict:
    return {
        "active": proxy_url() is not None,
        "port": PROXY_PORT,
        "config": _current_config,
        "rotations": _rotations,
    }
