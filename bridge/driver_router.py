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


def _meta_dir_provider() -> str:
    """Best-effort provider hint from the bridge meta directory name.

    Kimi 与 Claude 共用同一套 meta schema；无 backend/origin 标记的存量
    Kimi 会话只能靠所在桥目录（~/.kimi-bridge vs ~/.claude-bridge）区分，
    不能直接兜底成 claude-stream-json。
    """
    try:
        parts = [p.lower() for p in Path(session_meta.SESSIONS_META_DIR).parts]
    except Exception:
        return ""
    if any(p in (".kimi-bridge", "kimi-bridge") for p in parts):
        return "kimi"
    if any(p in (".claude-bridge", "claude-bridge") for p in parts):
        return "claude"
    return ""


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
    process = _process_backend_name()
    if (process != "kimi" and _meta_dir_provider() != "kimi"
            and backend != "kimi" and origin != "native"):
        return CODEX_APP_SERVER if process == "codex" else CLAUDE_STREAM_JSON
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
        # 无标存量 Kimi 会话可能只有 wire/sdk 转录，没有 backend/origin。
        wire = _native_wire_path(session_id)
        if wire is not None:
            return KIMI_SDK_LEGACY if _is_sdk_wire(wire) else KIMI_NATIVE
    provider = _meta_dir_provider()
    if provider == "kimi":
        return KIMI_SDK_LEGACY
    if provider == "codex":
        return CODEX_APP_SERVER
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
    return get_driver_by_id(resolve_driver_id(session_id))


def get_driver_by_id(driver_id: str) -> ProviderDriver:
    try:
        driver_class = get_driver_class(driver_id)
    except KeyError:
        raise LookupError(f"no driver registered for {driver_id}") from None
    return driver_class()


def _process_backend_name() -> str:
    from . import backend

    name = str(getattr(backend, "BACKEND", "")).strip().lower()
    return name if name in ("kimi", "codex") else "claude"


def process_backend_name() -> str:
    """Public read-only process backend hint for legacy compatibility shells."""
    return _process_backend_name()


def _driver_provider(driver_id: str) -> str:
    return {
        KIMI_NATIVE: "kimi",
        KIMI_SDK_LEGACY: "kimi",
        KIMI_ACP_LEGACY: "kimi",
        CLAUDE_STREAM_JSON: "claude",
        CODEX_APP_SERVER: "codex",
    }.get(driver_id, "")


def _check_driver_compatible(driver_id: str) -> None:
    provider = _driver_provider(driver_id)
    process = _process_backend_name()
    if provider and provider != process:
        raise ValueError(
            f"driver {driver_id} is not compatible with this bridge ({process})")


def default_create_driver_id(body: dict | None = None,
                             *, allow_native: bool = True) -> str:
    """选择新会话初始 Driver。

    body["driver"] 显式指定时必须是本桥 harness 兼容的已注册 Driver；
    跨 harness 请求明确拒绝，绝不静默绑定。
    未指定时按本桥真实后端解析；Kimi 的 SDK/worktree 创建路径传
    ``allow_native=False``，避免把未走原生创建的会话误绑 kimi-native。
    """
    requested = str((body or {}).get("driver") or "").strip()
    if requested:
        if requested in KNOWN_DRIVER_IDS:
            if requested not in known_driver_ids():
                raise ValueError(f"driver not registered: {requested}")
            _check_driver_compatible(requested)
            if requested == KIMI_NATIVE and not allow_native:
                raise ValueError(
                    "kimi-native requires native session creation")
            return requested
        # Unknown values keep the legacy fallback: they are not a real
        # harness driver and must not be silently bound to a session.

    from . import backend

    process = _process_backend_name()
    if process == "codex":
        return CODEX_APP_SERVER
    if process != "kimi":
        return CLAUDE_STREAM_JSON
    adapter = str(getattr(backend, "_kimi_adapter", lambda: "")()).strip().lower()
    if adapter == "acp":
        return KIMI_ACP_LEGACY
    if not allow_native:
        return KIMI_SDK_LEGACY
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
