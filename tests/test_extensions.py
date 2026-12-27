"""W4-A 受控 Native Extension：白名单、Schema、权限复核、审计与脱敏。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bridge import audit, authz, capabilities, grants, session_meta
from bridge.drivers.kimi_native import KimiNativeDriver
from bridge.extensions import (
    ExtensionSpec, redact_secrets, spec_public_dict, validate_params, validate_spec,
)
from bridge.main import TOKEN, app


@pytest.fixture
def isolated_meta(monkeypatch, tmp_path):
    monkeypatch.setattr(session_meta, "SESSIONS_META_DIR", tmp_path)
    monkeypatch.setattr(session_meta, "ensure_dirs", lambda: None)
    monkeypatch.setattr(session_meta, "load_bridge_id", lambda: "test-bridge")
    capabilities._version_cache.clear()
    return tmp_path


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(authz, "check_permission", lambda request: None)
    return TestClient(app, raise_server_exceptions=False)


def _write_meta(tmp_path: Path, session_id: str, fields: dict) -> None:
    (tmp_path / f"{session_id}.json").write_text(
        json.dumps(fields, ensure_ascii=False))


def _headers() -> dict:
    return {"Authorization": f"Bearer {TOKEN}", "Host": "localhost:9199"}


def _native_session(tmp_path: Path, sid: str = "s-ext-native") -> str:
    _write_meta(tmp_path, sid, {"driver": "kimi-native"})
    return sid


def test_w4_validate_spec_roles_prefix_and_timeout():
    with pytest.raises(ValueError):
        validate_spec(ExtensionSpec(name="kimi.x", title="x", min_role="viewer"), "kimi")
    with pytest.raises(ValueError):
        validate_spec(ExtensionSpec(name="kimi.x", title="x"), "claude")
    with pytest.raises(ValueError):
        validate_spec(ExtensionSpec(name="kimi.x", title="x", timeout_ms=999), "kimi")
    with pytest.raises(ValueError):
        validate_spec(ExtensionSpec(name="kimi.x", title="x", timeout_ms=120001), "kimi")

    sensitive = validate_spec(
        ExtensionSpec(name="kimi.session.delete", title="x", min_role="operator"), "kimi")
    assert sensitive.min_role == "owner"
    public = spec_public_dict(sensitive)
    assert public["minRole"] == "owner"
    assert "name" not in public


def test_w4_validate_params_schema_subset():
    schema = {
        "type": "object",
        "properties": {
            "confirm": {"type": "boolean"},
            "count": {"type": "integer", "minimum": 1, "maximum": 3},
            "labels": {"type": "array", "items": {"type": "string", "maxLength": 4}},
            "optional": {"type": ["string", "null"]},
        },
        "required": ["confirm"],
        "additionalProperties": False,
    }
    assert validate_params(schema, {"confirm": True, "count": 2}) is None
    assert validate_params(schema, {}) == "params requires confirm"
    assert "unexpected property" in validate_params(schema, {"confirm": True, "extra": 1})
    assert "count" in validate_params(schema, {"confirm": True, "count": True})
    assert "count" in validate_params(schema, {"confirm": True, "count": 4})
    assert "labels[1]" in validate_params(schema, {"confirm": True, "labels": ["ok", "toolong"]})
    assert validate_params({"type": "object", "additionalProperties": False}, {}) is None


def test_w4_redact_secrets_recurses():
    source = {
        "title": "plain",
        "api_key": "sk-secret",
        "nested": {"Authorization": "Bearer x", "token_count": 3, "safe": "keep"},
        "items": [{"password": "p"}, {"cookie": "c", "value": "ok"}],
    }
    redacted = redact_secrets(source)
    assert redacted["title"] == "plain"
    assert redacted["api_key"] == "***"
    assert redacted["nested"]["Authorization"] == "***"
    assert redacted["nested"]["token_count"] == "***"
    assert redacted["nested"]["safe"] == "keep"
    assert redacted["items"][0]["password"] == "***"
    assert redacted["items"][1]["cookie"] == "***"
    assert redacted["items"][1]["value"] == "ok"


def _install_driver(monkeypatch, driver):
    monkeypatch.setattr(
        "bridge.api_extensions.driver_router.get_driver", lambda sid: driver)


def test_w4_api_unknown_extension_404(client, isolated_meta, monkeypatch):
    _native_session(isolated_meta)
    response = client.post(
        "/api/v1/sessions/s-ext-native/extensions/unknown.command",
        json={}, headers=_headers())
    assert response.status_code == 404
    assert response.json()["code"] == 40420


def test_w4_api_invalid_params_400_without_execute(client, isolated_meta, monkeypatch):
    class Driver(KimiNativeDriver):
        called = 0

        def extensions(self, session_id):
            return {"kimi.test.params": ExtensionSpec(
                name="kimi.test.params",
                title="params",
                params_schema={
                    "type": "object",
                    "properties": {"count": {"type": "integer"}},
                    "required": ["count"],
                    "additionalProperties": False,
                })}

        async def execute_extension(self, session_id, name, params):
            self.called += 1
            return {"ok": True}

    driver = Driver()
    _install_driver(monkeypatch, driver)
    response = client.post(
        "/api/v1/sessions/s-ext-native/extensions/kimi.test.params",
        json={"count": 1, "extra": True}, headers=_headers())
    assert response.status_code == 400
    assert response.json()["code"] == 40020
    assert driver.called == 0


def test_w4_api_operator_cannot_call_owner_extension(tmp_path, monkeypatch):
    from bridge import main as bridge_main

    calls = []

    class Driver(KimiNativeDriver):
        def extensions(self, session_id):
            return {"kimi.owner_only": ExtensionSpec(
                name="kimi.owner_only", title="owner", min_role="owner")}

        async def execute_extension(self, session_id, name, params):
            calls.append(name)
            return {}

    _install_driver(monkeypatch, Driver())
    monkeypatch.setattr(
        "bridge.authz.capability_payload_from_request", lambda request: None)
    monkeypatch.setattr(
        "bridge.authz.device_from_request", lambda request: None)
    monkeypatch.setattr(
        "bridge.authz.check_permission", lambda request: None)
    monkeypatch.setattr(
        "bridge.authz.actor_from_request",
        lambda request: ("device:op", authz.Role.OPERATOR))
    c = TestClient(bridge_main.app, raise_server_exceptions=False)
    response = c.post(
        "/api/v1/sessions/s-ext-native/extensions/kimi.owner_only",
        json={}, headers=_headers())
    assert response.status_code == 403
    assert response.json()["code"] == 40300
    assert calls == []
    events = [
        item for item in audit.recent(50)
        if item.get("event") == "provider_extension"
        and item.get("endpoint") == "kimi:kimi.owner_only"
        and item.get("status") == 403
    ]
    assert events


def test_w4_middleware_rejects_viewer_before_handler(monkeypatch):
    from bridge import main as bridge_main

    def check(request):
        _, role = bridge_main.authz.actor_from_request(request)
        if role.rank < bridge_main.authz.Role.OPERATOR.rank:
            return json_response_403()
        return None

    def json_response_403():
        from fastapi.responses import JSONResponse
        return JSONResponse({"code": 40300, "msg": "forbidden", "data": {}}, 403)

    monkeypatch.setattr(bridge_main.authz, "actor_from_request",
                        lambda request: ("device:viewer", bridge_main.authz.Role.VIEWER))
    monkeypatch.setattr(bridge_main.authz, "check_permission", check)
    c = TestClient(bridge_main.app, raise_server_exceptions=False)
    response = c.post(
        "/api/v1/sessions/s-ext-native/extensions/kimi.session.get_raw_state",
        json={}, headers={"Authorization": "Bearer viewer", "Host": "localhost:9199"})
    assert response.status_code == 403
    assert response.json()["code"] == 40300


def test_w4_api_capability_scope_narrows_extension(client, isolated_meta, monkeypatch):
    class Driver(KimiNativeDriver):
        async def execute_extension(self, session_id, name, params):
            return {"executed": True}

    _install_driver(monkeypatch, Driver())
    monkeypatch.setattr(
        authz, "actor_from_request",
        lambda request: ("device:op", authz.Role.OPERATOR))
    monkeypatch.setattr(
        authz, "capability_payload_from_request",
        lambda request: {"scopes": ["session.prompt"]})
    url = "/api/v1/sessions/s-ext-native/extensions/kimi.session.get_raw_state"
    denied = client.post(url, json={}, headers=_headers())
    assert denied.status_code == 403
    assert denied.json()["code"] == 40300

    monkeypatch.setattr(
        authz, "capability_payload_from_request",
        lambda request: {"scopes": ["ext:kimi.session.get_raw_state"]})
    allowed = client.post(url, json={}, headers=_headers())
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["data"]["result"] == {"executed": True}


def test_w4_api_cross_backend_grant_denied(client, isolated_meta, monkeypatch):
    class Driver(KimiNativeDriver):
        async def execute_extension(self, session_id, name, params):
            raise AssertionError("must not execute")

    _install_driver(monkeypatch, Driver())
    monkeypatch.setattr(
        authz, "actor_from_request",
        lambda request: ("device:op", authz.Role.OPERATOR))
    monkeypatch.setattr(
        authz, "capability_payload_from_request", lambda request: None)
    monkeypatch.setattr(
        authz, "device_from_request",
        lambda request: {"device_id": "dev-x", "role": "operator"})
    monkeypatch.setattr(
        grants, "effective_authz",
        lambda device_id, provider: (
            {"role": None, "capabilities": []} if provider == "kimi" else None))
    monkeypatch.setattr(grants, "load_grants", lambda: [
        {"device_id": "dev-x", "bridge_id": "claude", "role": "operator"}])
    response = client.post(
        "/api/v1/sessions/s-ext-native/extensions/kimi.session.get_raw_state",
        json={}, headers=_headers())
    assert response.status_code == 403
    assert response.json()["code"] == 40300


def test_w4_api_success_redacts_result_and_advertises_command(
        isolated_meta, monkeypatch):
    sid = _native_session(isolated_meta, "s-ext-success")
    from bridge import kimi_native_proxy
    monkeypatch.setattr(
        kimi_native_proxy, "_request",
        lambda method, path, timeout=5.0: (
            200,
            json.dumps({"code": 0, "data": {
                "id": sid, "api_key": "sk-secret", "title": "raw"}}).encode(),
        ))
    # 真实 authz 中间件：Bearer 桥 token 兼容期按 Owner 放行。
    from bridge import main as bridge_main
    c = TestClient(bridge_main.app, raise_server_exceptions=False)

    response = c.post(
        f"/api/v1/sessions/{sid}/extensions/kimi.session.get_raw_state",
        json={}, headers=_headers())
    assert response.status_code == 200, response.text
    result = response.json()["data"]["result"]
    assert result["api_key"] == "***"
    assert result["title"] == "raw"

    listed = c.get(f"/api/v1/sessions/{sid}/extensions", headers=_headers())
    assert listed.status_code == 200
    assert "kimi.session.get_raw_state" in listed.json()["data"]
    caps = capabilities.capabilities_for(sid)["capabilities"]["nativeCommands"]
    assert "kimi.session.get_raw_state" in caps
    assert caps["kimi.session.get_raw_state"]["minRole"] == "operator"

    events = [
        item for item in audit.recent(50)
        if item.get("event") == "provider_extension"
        and item.get("summary") == f"sid={sid} ok=True"
    ]
    assert events and events[0]["status"] == 200


def test_w4_api_execution_timeout_maps_504(client, isolated_meta, monkeypatch):
    class Driver(KimiNativeDriver):
        def extensions(self, session_id):
            return {"kimi.test.slow": ExtensionSpec(
                name="kimi.test.slow", title="slow", timeout_ms=1000)}

        async def execute_extension(self, session_id, name, params):
            await asyncio.sleep(2)
            return {}

    _install_driver(monkeypatch, Driver())
    monkeypatch.setattr(
        authz, "actor_from_request",
        lambda request: ("token:owner", authz.Role.OWNER))
    monkeypatch.setattr(
        authz, "capability_payload_from_request", lambda request: None)
    response = client.post(
        "/api/v1/sessions/s-ext-native/extensions/kimi.test.slow",
        json={}, headers=_headers())
    assert response.status_code == 504
    assert response.json()["code"] == 50420


def test_w4_native_driver_rejects_unknown_and_redacts(monkeypatch):
    from bridge import kimi_native_proxy

    driver = KimiNativeDriver()
    with pytest.raises(LookupError):
        asyncio.run(driver.execute_extension("s", "kimi.other", {}))

    monkeypatch.setattr(
        kimi_native_proxy, "_request",
        lambda method, path, timeout=5.0: (
            200, json.dumps({"code": 0, "data": {
                "id": "s", "token": "abc", "keep": 1}}).encode()))
    result = asyncio.run(driver.execute_extension(
        "s", "kimi.session.get_raw_state", {}))
    assert result == {"id": "s", "token": "***", "keep": 1}


def test_w4_capabilities_skips_bad_declaration(isolated_meta, monkeypatch):
    sid = "s-ext-bad-decl"
    _write_meta(isolated_meta, sid, {"driver": "kimi-native"})

    class Driver(KimiNativeDriver):
        def extensions(self, session_id):
            return {
                "kimi.good": ExtensionSpec(name="kimi.good", title="good"),
                "claude.bad": ExtensionSpec(name="claude.bad", title="bad"),
            }

    monkeypatch.setattr(
        "bridge.capabilities.driver_router.get_driver_by_id", lambda did: Driver())
    caps = capabilities.capabilities_for(sid)["capabilities"]["nativeCommands"]
    assert "kimi.good" in caps
    assert "claude.bad" not in caps
