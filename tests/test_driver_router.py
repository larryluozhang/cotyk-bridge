from __future__ import annotations

import json
import threading

import pytest

from bridge import backend, compact_drivers, driver_router, operation_manager
from bridge import session_meta
from bridge import runtime_config, wire_canonical
from bridge.drivers import DRIVERS, get_driver_class, known_driver_ids, register_driver
from bridge.drivers.base import ProviderDriver, TurnResult


@pytest.fixture
def isolated_meta(monkeypatch, tmp_path):
    monkeypatch.setattr(session_meta, "SESSIONS_META_DIR", tmp_path)
    monkeypatch.setattr(session_meta, "ensure_dirs", lambda: None)
    monkeypatch.setattr(session_meta, "load_bridge_id", lambda: "test-bridge")
    return tmp_path


def _write_meta(tmp_path, session_id: str, fields: dict | None = None) -> None:
    data = {"title": "", **(fields or {})}
    (tmp_path / f"{session_id}.json").write_text(json.dumps(data))


def test_w1_bind_driver_first_write_and_idempotent(isolated_meta):
    first = session_meta.bind_driver("s-bind", "kimi-native", "2.11.0")
    assert first["driver"] == "kimi-native"
    assert first["driver_version"] == "2.11.0"

    again = session_meta.bind_driver("s-bind", "kimi-native")
    assert again["driver"] == "kimi-native"
    assert again["driver_version"] == "2.11.0"


def test_w1_bind_driver_conflict_keeps_existing(isolated_meta):
    session_meta.bind_driver("s-conflict", "kimi-native")
    with pytest.raises(session_meta.DriverConflictError) as exc:
        session_meta.bind_driver("s-conflict", "claude-stream-json")
    assert exc.value.existing == "kimi-native"
    assert exc.value.requested == "claude-stream-json"
    assert session_meta.get("s-conflict")["driver"] == "kimi-native"


def test_w1_update_cannot_override_bound_driver(isolated_meta):
    session_meta.bind_driver("s-update", "kimi-native")
    with pytest.raises(session_meta.DriverConflictError):
        session_meta.update("s-update", driver="claude-stream-json")
    assert session_meta.get("s-update")["driver"] == "kimi-native"

    session_meta.update("s-update", driver="")
    assert session_meta.get("s-update")["driver"] == "kimi-native"


def test_w1_driver_persists_across_fresh_read(isolated_meta):
    session_meta.bind_driver("s-persist", "codex-app-server", "0.51.0")
    raw = json.loads((isolated_meta / "s-persist.json").read_text())
    assert raw["driver"] == "codex-app-server"
    assert session_meta.get("s-persist")["driver_version"] == "0.51.0"


def test_w1_bind_driver_concurrent_only_one_wins(isolated_meta):
    results: list[str] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def bind(driver: str) -> None:
        barrier.wait()
        try:
            session_meta.bind_driver("s-race", driver)
            results.append(driver)
        except Exception as exc:  # noqa: BLE001 - test captures conflict only
            errors.append(exc)

    threads = [
        threading.Thread(target=bind, args=("kimi-native",)),
        threading.Thread(target=bind, args=("claude-stream-json",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert len(results) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], session_meta.DriverConflictError)
    assert session_meta.get("s-race")["driver"] == results[0]


@pytest.mark.parametrize(
    ("meta", "expected"),
    [
        ({"driver": "codex-app-server", "backend": "kimi"}, "codex-app-server"),
        ({"origin": "bridge_native"}, "kimi-native"),
        ({"backend": "codex", "origin": "bridge_owned"}, "codex-app-server"),
        ({"backend": "claude"}, "claude-stream-json"),
        ({"backend": "kimi", "origin": "bridge_owned"}, "kimi-sdk-legacy"),
        ({"backend": "kimi", "kimi_adapter": "acp"}, "kimi-acp-legacy"),
        ({"backend": "", "origin": ""}, "claude-stream-json"),
    ],
)
def test_w1_resolve_driver_id_matrix(isolated_meta, meta, expected):
    assert driver_router.resolve_driver_id("s-matrix", meta) == expected


def test_w1_resolve_driver_id_reads_meta_file(isolated_meta):
    _write_meta(
        isolated_meta,
        "s-from-disk",
        {"backend": "codex", "origin": "bridge_owned"},
    )
    assert driver_router.resolve_driver_id("s-from-disk") == "codex-app-server"


def test_w1_kimi_wire_probe_prefers_native(isolated_meta, monkeypatch):
    native_root = isolated_meta / "kimi-native"
    sdk_root = isolated_meta / "kimi-sdk"
    native_dir = native_root / "session_s-wire" / "agents" / "main"
    native_dir.mkdir(parents=True)
    (native_dir / "wire.jsonl").write_text(
        '{"type": "context.append_message"}\n'
    )
    monkeypatch.setattr(wire_canonical, "SESSIONS_ROOT", native_root)
    monkeypatch.setattr(
        wire_canonical,
        "locate_main_wire",
        lambda session_id: native_dir / "wire.jsonl",
    )
    monkeypatch.setattr(wire_canonical, "looks_native", lambda path: True)
    assert driver_router.resolve_driver_id(
        "s-wire", {"backend": "kimi"}
    ) == "kimi-native"

    monkeypatch.setattr(wire_canonical, "SESSIONS_ROOT", sdk_root)
    monkeypatch.setattr(
        wire_canonical,
        "locate_main_wire",
        lambda session_id: None,
    )
    assert driver_router.resolve_driver_id(
        "s-wire", {"backend": "kimi"}
    ) == "kimi-sdk-legacy"


class FakeDriver(ProviderDriver):
    driver_id = "fake-driver"
    provider_name = "fake"

    def capabilities(self, session_id: str) -> dict:
        return {}

    async def send_prompt(self, session_id: str, body: dict) -> TurnResult:
        return TurnResult()

    async def steer(self, session_id: str, body: dict) -> TurnResult:
        return TurnResult()

    async def cancel(self, session_id: str) -> TurnResult:
        return TurnResult()

    async def compact(self, session_id: str, op: dict, emit) -> object:
        return {"state": "succeeded"}

    async def undo(self, session_id: str, body: dict) -> TurnResult:
        return TurnResult()

    async def fork(self, session_id: str, body: dict) -> TurnResult:
        return TurnResult()


def test_w1_get_driver_registered_and_unregistered(monkeypatch):
    register_driver(FakeDriver)
    try:
        assert "fake-driver" in known_driver_ids()
        assert get_driver_class("fake-driver") is FakeDriver
        monkeypatch.setattr(driver_router, "resolve_driver_id", lambda sid: "fake-driver")
        assert isinstance(driver_router.get_driver("s-fake"), FakeDriver)

        monkeypatch.setattr(driver_router, "resolve_driver_id", lambda sid: "missing-driver")
        with pytest.raises(LookupError, match="no driver registered for missing-driver"):
            driver_router.get_driver("s-missing")
    finally:
        DRIVERS.pop("fake-driver", None)


def test_w1_describe_driver_prefers_bound_meta(monkeypatch):
    monkeypatch.setattr(session_meta, "get", lambda sid: {"driver": "codex-app-server"})
    monkeypatch.setattr(backend, "BACKEND", "kimi")
    assert compact_drivers.describe_driver("s-bound") == "codex-app-server"


def test_w1_describe_driver_falls_back_on_unknown(monkeypatch):
    monkeypatch.setattr(session_meta, "get", lambda sid: {"driver": ""})
    monkeypatch.setattr(
        driver_router, "resolve_driver_id", lambda session_id, meta=None: ""
    )
    monkeypatch.setattr(backend, "BACKEND", "kimi")
    from bridge import api_sessions
    monkeypatch.setattr(api_sessions, "is_native_session", lambda session_id: True)
    assert compact_drivers.describe_driver("s-unknown") == "kimi-native"


def test_w1_default_create_driver_selects_configured_driver(monkeypatch):
    monkeypatch.setattr(backend, "BACKEND", "claude")
    assert driver_router.default_create_driver_id() == "claude-stream-json"

    monkeypatch.setattr(backend, "BACKEND", "codex")
    assert driver_router.default_create_driver_id() == "codex-app-server"

    monkeypatch.setattr(backend, "BACKEND", "kimi")
    monkeypatch.setattr(backend, "_kimi_adapter", lambda: "acp")
    assert driver_router.default_create_driver_id() == "kimi-acp-legacy"

    monkeypatch.setattr(backend, "_kimi_adapter", lambda: "sdk")
    monkeypatch.setattr(
        runtime_config, "kimi_native_first_create", lambda: False
    )
    assert driver_router.default_create_driver_id() == "kimi-sdk-legacy"
    monkeypatch.setattr(
        runtime_config, "kimi_native_first_create", lambda: True
    )
    assert driver_router.default_create_driver_id() == "kimi-native"


def test_w1_default_create_driver_ignores_unknown_request(monkeypatch):
    monkeypatch.setattr(backend, "BACKEND", "claude")
    assert (
        driver_router.default_create_driver_id({"driver": "fake-driver"})
        == "claude-stream-json"
    )


def test_w1_operation_driver_cache_refreshes_from_meta(monkeypatch):
    manager = operation_manager.OperationManager()
    manager._driver_cache["s-cache"] = "kimi-sdk-legacy"
    monkeypatch.setattr(session_meta, "get", lambda sid: {"driver": "codex-app-server"})
    assert manager._driver_for("s-cache") == "codex-app-server"
    assert manager._driver_cache["s-cache"] == "codex-app-server"


def test_hotfix_claude_bridge_unmarked_meta_skips_native_probe(
        isolated_meta, monkeypatch):
    from bridge import api_sessions, kimi_native_proxy, wire_canonical

    monkeypatch.setattr(driver_router, "_process_backend_name", lambda: "claude")
    monkeypatch.setattr(driver_router, "_meta_dir_provider", lambda: "claude")

    def _forbidden(*_a, **_k):
        raise AssertionError("Claude bridge must not probe Kimi native")

    monkeypatch.setattr(api_sessions, "is_native_session", _forbidden)
    monkeypatch.setattr(kimi_native_proxy, "get_session", _forbidden)
    monkeypatch.setattr(wire_canonical, "find_session_dir", _forbidden)

    assert driver_router.resolve_driver_id(
        "s-unmarked", {"backend": "", "origin": ""}) == "claude-stream-json"
    assert driver_router.resolve_driver_id(
        "s-claude-no-origin", {"backend": "claude", "origin": ""}) == "claude-stream-json"
    # Explicit native tag still respects is_native_session outcome (mock returns native here)
    monkeypatch.setattr(api_sessions, "is_native_session", lambda _sid: True)
    assert driver_router.resolve_driver_id(
        "s-explicit-native", {"origin": "native"}) == "kimi-native"


def test_hotfix_codex_bridge_unmarked_meta_skips_native_probe(
        isolated_meta, monkeypatch):
    from bridge import api_sessions

    monkeypatch.setattr(driver_router, "_process_backend_name", lambda: "codex")
    monkeypatch.setattr(driver_router, "_meta_dir_provider", lambda: "codex")
    monkeypatch.setattr(
        api_sessions, "is_native_session",
        lambda _sid: (_ for _ in ()).throw(AssertionError("unexpected native probe")))
    assert driver_router.resolve_driver_id(
        "s-codex-unmarked", {"backend": "", "origin": ""}) == "codex-app-server"


def test_hotfix_kimi_bridge_unmarked_meta_keeps_native_probe(
        isolated_meta, monkeypatch):
    from bridge import api_sessions

    monkeypatch.setattr(driver_router, "_process_backend_name", lambda: "kimi")
    monkeypatch.setattr(api_sessions, "is_native_session", lambda _sid: True)
    assert driver_router.resolve_driver_id(
        "s-kimi-native-unmarked", {"backend": "", "origin": ""}) == "kimi-native"


def test_hotfix_is_native_session_short_circuits_claude_and_bridge_owned(
        isolated_meta, monkeypatch):
    from bridge import api_sessions, kimi_native_lock, kimi_native_proxy

    def _forbidden(*_a, **_k):
        raise AssertionError("must not probe native HTTP/locks")

    monkeypatch.setattr(kimi_native_lock, "native_holder", lambda _sid: None)
    monkeypatch.setattr(kimi_native_proxy, "get_session", _forbidden)
    from bridge import wire_canonical
    monkeypatch.setattr(wire_canonical, "find_session_dir", _forbidden)

    monkeypatch.setattr(
        session_meta, "get",
        lambda _sid: {"backend": "claude", "origin": ""})
    assert api_sessions.is_native_session("s-claude-meta") is False

    monkeypatch.setattr(
        session_meta, "get",
        lambda _sid: {"backend": "kimi", "origin": "bridge_owned"})
    assert api_sessions.is_native_session("s-bridge-owned") is False
