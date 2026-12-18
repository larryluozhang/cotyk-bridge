"""RFC-001：/api/v1/version 契约测试——响应形状与字段语义冻结。"""
from fastapi.testclient import TestClient

import bridge
import bridge.main as bridge_main
from bridge.config import load_bridge_id
from bridge.main import TOKEN


def test_version_endpoint_contract():
    client = TestClient(bridge_main.app)
    resp = client.get("/api/v1/version", headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 200
    body = resp.json()
    # envelope 包裹（{code, data, msg}）
    assert set(body.keys()) == {"code", "data", "msg"}
    data = body["data"]
    assert set(data.keys()) == {"version", "api_version", "bridge_id"}
    # BACKLOG B1（v1.7.12）：版本号唯一事实源是 pyproject.toml，不得再硬编码 1.0.0
    import pathlib, tomllib
    pp = pathlib.Path(__file__).resolve().parents[2] / "pyproject.toml"
    want = tomllib.load(open(pp, "rb"))["project"]["version"]
    assert data["version"] == bridge.__version__ == want
    assert data["version"] != "1.0.0"
    assert data["api_version"] == "v1"
    assert data["bridge_id"] == load_bridge_id()
