"""SPLIT-2：openapi.yaml 与 FastAPI 实际路由的防漂移契约测试。

spec 声明的 (path, method) 集合必须与 app 注册的完全一致：
- spec 多声明 → 实现缺失端点（文档吹牛）
- 实现多端点 → spec 漏声明（契约缺口）
"""
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

import bridge.main as bridge_main

SPEC = Path(__file__).resolve().parents[2] / "contracts" / "openapi.yaml"


def _spec_ops():
    doc = yaml.safe_load(SPEC.read_text())
    ops = set()
    for path, item in doc["paths"].items():
        for method in item:
            if method in ("get", "post", "put", "patch", "delete"):
                ops.add((path, method))
    return doc, ops


WS_PATH = "/api/v1/ws"  # websocket 路由不进 app.openapi()，单独断言


def _app_ops():
    # FastAPI 自生成的 openapi 文档即 app 实际路由清单（_IncludedRouter 包装下
    # 遍历 app.routes 取不到 APIRoute，故走 app.openapi()）
    doc = bridge_main.app.openapi()
    return {(path, method) for path, item in doc["paths"].items()
            for method in item}


def test_spec_declares_api_version_1():
    doc, _ = _spec_ops()
    assert doc["openapi"] == "3.1.0"
    assert doc["info"]["version"] == "1.0.0"
    assert doc["x-cotyk-api-major"] == "v1"


def test_spec_paths_match_app_routes_exactly():
    _, spec = _spec_ops()
    spec = spec - {("/api/v1/ws", "get")}  # ws 由 test_websocket_route_exists 覆盖
    app = _app_ops()
    missing_in_spec = app - spec
    phantom_in_spec = spec - app
    assert not missing_in_spec, f"实现有但 spec 漏声明: {sorted(missing_in_spec)}"
    assert not phantom_in_spec, f"spec 声明但实现不存在: {sorted(phantom_in_spec)}"


def test_websocket_route_exists():
    from fastapi.routing import APIWebSocketRoute

    def _walk(routes):
        for r in routes:
            if isinstance(r, APIWebSocketRoute):
                yield r
            nested = getattr(r, "routes", None)
            if nested is None:
                orig = getattr(r, "original_router", None)  # fastapi _IncludedRouter
                nested = getattr(orig, "routes", [])
            yield from _walk(nested)

    assert any(r.path == WS_PATH for r in _walk(bridge_main.app.routes)), \
        "spec 声明的 /api/v1/ws websocket 路由不存在"


def test_every_spec_operation_has_tag_and_responses():
    doc, _ = _spec_ops()
    for path, item in doc["paths"].items():
        for method, op in item.items():
            if method not in ("get", "post", "put", "patch", "delete"):
                continue
            assert op.get("tags"), f"{method.upper()} {path} 缺 tag"
            assert op.get("responses"), f"{method.upper()} {path} 缺 responses"


def test_envelope_schema_is_declared():
    doc, _ = _spec_ops()
    envelope = doc["components"]["schemas"]["Envelope"]
    assert set(envelope["required"]) == {"code", "msg", "data"}


def test_websocket_endpoint_declared():
    doc, _ = _spec_ops()
    assert "/api/v1/ws" in doc["paths"]
    assert "get" in doc["paths"]["/api/v1/ws"]


def test_ws_handshake_contract():
    """WS 握手序契约：Bearer → server_hello → client_hello → ack → subscribe_v2 → ack → transcript.reset。"""
    client = TestClient(bridge_main.app)
    with client.websocket_connect(
            "/api/v1/ws",
            headers={"Authorization": f"Bearer {bridge_main.TOKEN}"}) as ws:
        hello = ws.receive_json()
        assert hello["type"] == "server_hello"
        ws.send_json({"type": "client_hello", "id": "c1"})
        ack = ws.receive_json()
        assert ack["type"] == "ack" and ack["id"] == "c1" and ack["code"] == 0
        ws.send_json({"type": "subscribe_v2", "id": "c2",
                      "payload": {"session_id": "ws-contract-sess"}})
        ack2 = ws.receive_json()
        assert ack2["type"] == "ack" and ack2["id"] == "c2" and ack2["code"] == 0
        reset = ws.receive_json()
        assert reset["type"] == "transcript.reset"
        assert reset["payload"]["agent_id"] == "main"
        assert "frames" in reset["payload"]["snapshot"]
