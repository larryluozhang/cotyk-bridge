"""联邦 P1 测试：cli-config GET 脱敏 / PATCH 白名单 / TOML 回滚 / 密钥不回读。

隔离：CODEX_CONFIG_PATH 指向临时 toml；secrets 文件随 conftest 的临时 CLAUDE_BRIDGE_DIR。
"""
from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bridge import cli_config, runtime_config
from bridge.config import DATA_DIR
from bridge.main import TOKEN, app

client = TestClient(app, raise_server_exceptions=False)
_AUTH = {"Authorization": f"Bearer {TOKEN}", "Host": "localhost:9199"}


@pytest.fixture()
def codex_toml(tmp_path, monkeypatch):
    p = tmp_path / "config.toml"
    p.write_text(
        'model = "gpt-5"\n'
        'sandbox_mode = "workspace-write"\n'
        '[model_providers.freellm]\n'
        'env_key = "FREELLMAPI_API_KEY"\n'
        'api_key = "sk-test1234567890abcdef"\n'
    )
    monkeypatch.setattr(cli_config, "CODEX_CONFIG_PATH", p)
    # 本桥后端钉成 codex：跨后端串台拦截（B1 R3）要求请求后端 == 桥后端
    import bridge.api_misc as _am
    monkeypatch.setattr(_am, "backend_build", lambda: "codex")
    yield p


def test_get_masks_sensitive_fields(codex_toml):
    r = client.get("/api/v1/cli-config?backend=codex", headers=_AUTH)
    assert r.status_code == 200
    cfg = r.json()["data"]["config"]
    assert cfg["model"] == "gpt-5"  # 非敏感字段原样
    prov = cfg["model_providers"]["freellm"]
    assert prov["env_key"] != "FREELLMAPI_API_KEY"  # env_key 引用名掩码
    assert "*" in prov["env_key"]
    assert prov["api_key"] != "sk-test1234567890abcdef"  # api key 掩码
    assert "*" in prov["api_key"]


def test_patch_whitelist_success_and_backup(codex_toml):
    r = client.patch("/api/v1/cli-config?backend=codex",
                     json={"model": "gpt-5.1", "approval_policy": "never"},
                     headers=_AUTH)
    assert r.status_code == 200
    assert r.json()["data"]["config"]["model"] == "gpt-5.1"
    parsed = tomllib.loads(codex_toml.read_text())
    assert parsed["model"] == "gpt-5.1" and parsed["approval_policy"] == "never"
    backups = list(DATA_DIR.glob("config.codex.bak.*"))
    assert backups, "写前应备份"
    assert 'model = "gpt-5"' in backups[0].read_text()


def test_patch_sensitive_and_unknown_path_403(codex_toml):
    before = codex_toml.read_text()
    for body in (
        {"model_providers.freellm.api_key": "x"},
        {"env_key": "EVIL"},
        {"evil_field": "x"},
    ):
        r = client.patch("/api/v1/cli-config?backend=codex", json=body, headers=_AUTH)
        assert r.status_code == 403, body
    assert codex_toml.read_text() == before


def test_patch_corrupt_toml_rolls_back(codex_toml, monkeypatch):
    before = codex_toml.read_text()
    monkeypatch.setattr(cli_config.tomli_w, "dumps", lambda d: "not [ valid toml")
    r = client.patch("/api/v1/cli-config?backend=codex",
                     json={"model": "gpt-5.1"}, headers=_AUTH)
    assert r.status_code == 400
    assert codex_toml.read_text() == before  # 未落盘=回滚


def test_secret_write_never_echoes(codex_toml):
    r = client.put("/api/v1/cli-config/secrets/FREELLMAPI_API_KEY",
                   json={"value": "super-secret-value"}, headers=_AUTH)
    assert r.status_code == 200
    data = r.json()["data"]
    assert data == {"configured": True}  # 连掩码都不回
    assert "super-secret-value" not in r.text
    import os
    assert os.environ.get("FREELLMAPI_API_KEY") == "super-secret-value"
    sec = cli_config.SECRETS_FILE
    assert sec.exists() and sec.stat().st_mode & 0o777 == 0o600
    # 审计不含明文
    audit_text = (DATA_DIR / "audit.jsonl").read_text()
    assert "super-secret-value" not in audit_text
    assert "FREELLMAPI_API_KEY" in audit_text
    # 清理进程内 env，防泄漏到其它用例
    os.environ.pop("FREELLMAPI_API_KEY", None)


def test_secret_wrong_role_403(codex_toml):
    # 唯一 token 即 Owner，错误 token 在 bearer 中间件就被 401 挡下；
    # 角色 403 逻辑直接单测守卫（Viewer 模拟 P1 ACL 接入后的只读角色）
    from bridge import api_misc
    deny, _ = api_misc._cli_config_write_guard(
        type("Req", (), {"headers": {"Authorization": "Bearer viewer-token"}})(),
        "PUT /api/v1/cli-config/secrets/FREELLMAPI_API_KEY")
    assert deny is not None and deny.status_code == 403


def test_busy_session_marks_restart_pending(codex_toml, monkeypatch):
    monkeypatch.setattr(runtime_config, "any_busy_session", lambda: True)
    runtime_config.reset()
    client.patch("/api/v1/cli-config?backend=codex",
                 json={"model": "gpt-5.1"}, headers=_AUTH)
    r = client.get("/api/v1/config", headers=_AUTH)
    assert r.json()["data"]["restart_pending"] is True
    runtime_config.reset()
