"""RFC-001：/api/v1/version 契约测试——响应形状与字段语义冻结。"""
from fastapi.testclient import TestClient

import bridge
import bridge.main as bridge_main
from bridge.config import load_bridge_id


def test_version_endpoint_contract():
    client = TestClient(bridge_main.app)
    resp = client.get("/api/v1/version")
    assert resp.status_code == 200
    body = resp.json()
    # envelope 包裹
    assert set(body.keys()) == {"ok", "data"}
    data = body["data"]
    assert set(data.keys()) == {"version", "api_version", "bridge_id"}
    assert data["version"] == bridge.__version__ == "1.0.0"
    assert data["api_version"] == "v1"
    assert data["bridge_id"] == load_bridge_id()
