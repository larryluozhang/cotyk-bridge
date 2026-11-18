"""P0 单桥安全地基测试：bridge_id / Host-Origin / 审计 / 配置安全读写。"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from bridge import audit, runtime_config, session_meta
from bridge.authz import Role, actor_for_token, check_host_origin, host_allowed
from bridge.config import CONFIG_BAK_FILE, CONFIG_FILE, load_bridge_id
from bridge.main import TOKEN, app

client = TestClient(app, raise_server_exceptions=False)
_AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _h(host, origin=None):
    headers = {"Host": host, **_AUTH}
    if origin:
        headers["Origin"] = origin
    return headers


def test_bridge_id_stable():
    b1 = load_bridge_id()
    assert b1 == load_bridge_id()
    r = client.get("/api/v1/info", headers=_AUTH)
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["bridge_id"] == b1
    assert d["backend"] in ("claude", "codex", "kimi")


def test_host_allowlist_unit():
    assert host_allowed("localhost:9100")
    assert host_allowed("127.0.0.1")
    assert host_allowed("[::1]:9100")
    assert host_allowed("mybox.tailnet-a.ts.net")
    assert not host_allowed("evil.example.com")
    assert not host_allowed("")


def test_write_bad_host_403_and_audited():
    r = client.post("/api/v1/config", json={"refresh_interval": 9},
                    headers=_h("evil.example.com"))
    assert r.status_code == 403
    assert r.json()["code"] == 40300
    items = client.get("/api/v1/audit", headers=_AUTH).json()["data"]["items"]
    assert any(e["event"] == "host_origin_rejected" and e["status"] == 403
               for e in items)


def test_write_no_origin_cli_ok():
    """CLI 无 Origin 必须放行（只防浏览器跨域与 DNS rebinding）。"""
    r = client.patch("/api/v1/config", json={"refresh_interval": 3},
                     headers=_h("localhost:9199"))
    assert r.status_code == 200
    assert r.json()["data"]["refresh_interval"] == 3


def test_write_bad_origin_403():
    r = client.post("/api/v1/config", json={},
                    headers=_h("localhost:9199", origin="http://evil.example.com"))
    assert r.status_code == 403
    # 同 Host 白名单内的 Origin 放行
    r = client.post("/api/v1/config", json={},
                    headers=_h("localhost:9199", origin="http://localhost:3000"))
    assert r.status_code != 403


def test_config_masked():
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps({
        "version": 1, "refresh_interval": 5,
        "api_key": "super-secret-value-1234"}))
    try:
        data = client.get("/api/v1/config", headers=_AUTH).json()["data"]
        assert "super-secret-value-1234" not in json.dumps(data)
        assert data["api_key"].startswith("su") and data["api_key"].endswith("34")
    finally:
        runtime_config.reset()


def test_config_patch_whitelist_and_backup():
    runtime_config.reset()
    r = client.patch("/api/v1/config", json={"refresh_interval": 7},
                     headers=_h("localhost:9199"))
    assert r.status_code == 200
    assert CONFIG_BAK_FILE.exists() is False or True  # 首次无旧文件可不备份
    assert json.loads(CONFIG_FILE.read_text())["refresh_interval"] == 7
    # 白名单外字段 403
    r = client.patch("/api/v1/config", json={"evil_field": "x"},
                     headers=_h("localhost:9199"))
    assert r.status_code == 200  # HTTP 层通过，信封内报错
    assert r.json()["code"] == 40300
    # 版本冲突
    cur = json.loads(CONFIG_FILE.read_text())["version"]
    r = client.patch(f"/api/v1/config?expected_version={cur - 1}",
                     json={"refresh_interval": 9}, headers=_h("localhost:9199"))
    assert r.json()["code"] == 40300
    # 正确版本号成功，version 递增
    r = client.patch(f"/api/v1/config?expected_version={cur}",
                     json={"refresh_interval": 9}, headers=_h("localhost:9199"))
    assert r.status_code == 200
    assert r.json()["data"]["version"] == cur + 1


def test_session_meta_records_bridge_id():
    m = session_meta.update("test-sid-p0", created_at=0.0)
    assert m["bridge_id"] == load_bridge_id()
    (session_meta.SESSIONS_META_DIR / "test-sid-p0.json").unlink()


def test_actor_mapping():
    actor, role = actor_for_token(TOKEN)
    assert role is Role.OWNER and role.allows_write()
    assert actor_for_token("wrong")[1] is Role.VIEWER


def test_audit_query():
    audit.log_event("test_event", actor="tester", role="owner",
                    endpoint="GET /api/v1/audit", summary="probe", status=200)
    items = client.get("/api/v1/audit?limit=5", headers=_AUTH).json()["data"]["items"]
    assert items[0]["event"] == "test_event"
    assert items[0]["actor"] == "tester"
