from __future__ import annotations

from pathlib import Path

from . import session_meta
from .drivers import DRIVERS, get_driver_class, known_driver_ids
from .drivers.base import ProviderDriver


KIMI_NATIVE = "kimi-native"
KIMI_SDK_LEGACY = "kimi-sdk-legacy"
KIMI_ACP_LEGACY = "kimi-acp-legacy"
CLAUDE_STREAM_JSON = "claude-stream-json"
CODEX_APP_SERVER = "codex-app-server"

KNOWN_DRIVER_IDS = {
    KIMI_NATIVE,
    KIMI_SDK_LEGACY,
    KIMI_ACP_LEGACY,
    CLAUDE_STREAM_JSON,
    CODEX_APP_SERVER,
}


def _meta(session_id: str, meta: dict | None) -> dict:
    return meta if meta is not None else session_meta.get(session_id)


def _origin(meta: dict) -> str:
    return str(meta.get("origin") or "")


def _backend(meta: dict) -> str:
    return str(meta.get("backend") or "")


def _kimi_adapter(meta: dict) -> str:
    return str(meta.get("kimi_adapter") or "")


def _native_wire_path(session_id: str) -> Path | None:
    from . import wire_canonical

    return wire_canonical.locate_main_wire(session_id)


def _is_sdk_wire(wire: Path) -> bool:
    from . import wire_canonical

    return not wire_canonical.looks_native(wire)


def resolve_driver_id(session_id: str, meta: dict | None = None) -> str:
    if meta is not None:
        return _resolve_from_meta(session_id, meta)
    data = session_meta.get(session_id)
    if session_meta.exists(session_id):
        return _resolve_from_meta(session_id, data)
    return _legacy_process_driver_id(session_id) or CLAUDE_STREAM_JSON


def _resolve_from_meta(session_id: str, data: dict) -> str:
    bound_driver = str(data.get("driver") or "")
    if bound_driver:
        return bound_driver
    if data.get("origin") == "bridge_native" or data.get("native_id"):
        return KIMI_NATIVE

    backend = _backend(data)
    origin = _origin(data)
    if backend == "codex" or origin == "codex":
        return CODEX_APP_SERVER
    if backend == "claude":
        return CLAUDE_STREAM_JSON
    if backend == "kimi":
        adapter = _kimi_adapter(data)
        if origin == "bridge_owned" or adapter.startswith("kimi-agent-sdk"):
            return KIMI_SDK_LEGACY
        if adapter == "acp":
            return KIMI_ACP_LEGACY
        wire = _native_wire_path(session_id)
        if wire is not None and not _is_sdk_wire(wire):
            return KIMI_NATIVE
        return KIMI_SDK_LEGACY

    if origin == "bridge_owned":
        if _kimi_adapter(data).startswith("kimi-agent-sdk"):
            return KIMI_SDK_LEGACY
        if data.get("native_id"):
            return KIMI_NATIVE
        return KIMI_SDK_LEGACY
    if origin == "native":
        from .api_sessions import is_native_session
        try:
            if is_native_session(session_id):
                return KIMI_NATIVE
        except Exception:
            pass
    if not backend and not origin:
        from .api_sessions import is_native_session
        try:
            if is_native_session(session_id):
                return KIMI_NATIVE
        except Exception:
            pass
        return CLAUDE_STREAM_JSON
    return CLAUDE_STREAM_JSON

def _legacy_process_driver_id(session_id: str) -> str:
    """兼容无 meta 老调用：沿用进程 backend 判定（已打标会话绝不走此路）。"""
    try:
        from . import backend
    except Exception:
        return ""
    try:
        if backend.is_kimi():
            from .api_sessions import is_native_session
            return KIMI_NATIVE if is_native_session(session_id) else KIMI_SDK_LEGACY
        if backend.is_codex():
            return CODEX_APP_SERVER
    except Exception:
        return ""
    return ""


def get_driver(session_id: str) -> ProviderDriver:
    driver_id = resolve_driver_id(session_id)
    try:
        driver_class = get_driver_class(driver_id)
    except KeyError:
        raise LookupError(f"no driver registered for {driver_id}") from None
    return driver_class()


def default_create_driver_id(body: dict | None = None,
                             *, default_driver_id: str | None = None) -> str:
    requested = str((body or {}).get("driver") or "")
    if not requested:
        if default_driver_id is not None:
            return default_driver_id
    if requested in KNOWN_DRIVER_IDS and requested in known_driver_ids():
        return requested
    if requested in KNOWN_DRIVER_IDS:
        raise LookupError(f"no driver registered for {requested}")

    from . import backend

    process_backend = str(getattr(backend, "BACKEND", "")).strip().lower()
    if process_backend == "codex":
        return CODEX_APP_SERVER
    if process_backend != "kimi":
        return CLAUDE_STREAM_JSON
    adapter = str(getattr(backend, "_kimi_adapter", lambda: "")()).strip().lower()
    if adapter == "acp":
        return KIMI_ACP_LEGACY
    try:
        from .runtime_config import kimi_native_first_create
        native_first = kimi_native_first_create()
    except Exception:
        native_first = True
    if native_first:
        return KIMI_NATIVE
    return KIMI_SDK_LEGACY


def bind_new_session_driver(
    session_id: str, driver_id: str, driver_version: str = ""
) -> dict:
    return session_meta.bind_driver(session_id, driver_id, driver_version)
