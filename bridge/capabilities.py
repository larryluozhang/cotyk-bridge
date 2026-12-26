from __future__ import annotations

import threading
import time

from . import driver_router, session_meta


_CAPABILITY_VALUES = {"supported", "degraded", "unsupported"}
_WRITE_CAPABILITIES = ("steer", "cancel", "compact", "fork", "undo")
_DEFAULT_CAPABILITIES = {
    "compact": "unsupported",
    "steer": "unsupported",
    "cancel": "unsupported",
    "fork": "unsupported",
    "undo": "unsupported",
    "contextUsage": "unsupported",
    "subagent": "unsupported",
    "interactions": "unsupported",
}
_VERSION_TTL_S = 300.0
_version_cache: dict[str, tuple[float, str]] = {}
_version_lock = threading.Lock()


def _normalize(value: object) -> str:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in _CAPABILITY_VALUES else "unsupported"


def _driver_version(driver_id: str, session_id: str) -> str:
    now = time.monotonic()
    with _version_lock:
        cached = _version_cache.get(session_id)
        if cached is not None and now - cached[0] < _VERSION_TTL_S:
            return cached[1]
    version = ""
    try:
        meta = session_meta.get(session_id)
        version = str(meta.get("driver_version") or "")
    except Exception:
        version = ""
    with _version_lock:
        _version_cache[session_id] = (time.monotonic(), version)
    return version


def capabilities_for(session_id: str, driver_hint: str | None = None) -> dict:
    driver_id = "unknown"
    provider = ""
    declared = dict(_DEFAULT_CAPABILITIES)
    driver = None
    try:
        resolved = driver_router.resolve_driver_id(session_id)
        driver_id = resolved
        if (driver_hint and driver_hint in driver_router.KNOWN_DRIVER_IDS
                and not session_meta.exists(session_id)):
            driver_id = driver_hint
        driver = driver_router.get_driver_by_id(driver_id)
        provider = str(getattr(driver, "provider_name", "") or "")
        raw = driver.capabilities(session_id)
        if isinstance(raw, dict):
            for key in _DEFAULT_CAPABILITIES:
                if key in raw:
                    declared[key] = _normalize(raw[key])
    except Exception:
        driver = None
    declared["nativeCommands"] = {}
    if driver is not None:
        try:
            import inspect
            extensions = getattr(driver, "extensions", None)
            if callable(extensions) and not inspect.iscoroutinefunction(extensions):
                declared["nativeCommands"] = dict(extensions(session_id) or {})
        except Exception:
            declared["nativeCommands"] = {}
    try:
        if session_meta.get(session_id).get("deleted") is True:
            for key in _WRITE_CAPABILITIES:
                declared[key] = "unsupported"
    except Exception:
        pass
    return {
        "driver": driver_id,
        "provider": provider,
        "harnessVersion": _driver_version(driver_id, session_id),
        "capabilities": declared,
    }
