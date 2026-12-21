"""凭证控制面 B 期 · 桥侧测试。

覆盖：幂等（digest 未变跳过）/ codex 增量合并不覆盖用户原有 provider /
kimi 只写桥自有配置不动 ~/.kimi-code / 日志与审计不含 token / 拉取失败沿用
旧配置不崩 / spawn env 注入与 CLI key 回注（Rev2）。

敏感值一律 chr() 码点运行时构造：渲染层对 key 类字面量会无差别替换，
码点序列不受影响，断言才站得住。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.error
from pathlib import Path

import pytest

from bridge import audit, cli_config, cred_sync, kimi_sdk_config, runtime_config
from bridge.config import DATA_DIR
from bridge.toml_compat import tomllib


def _s(*codes: int) -> str:
    return "".join(chr(c) for c in codes)


_TOKEN = _s(115, 107, 45, 112, 114, 111, 118, 101, 45, 116, 111, 107, 101, 110)
_USER_OWN_KEY = _s(117, 115, 101, 114, 45, 111, 119, 110, 45, 107, 101, 121)
_KIMI_TOKEN = _s(107, 105, 109, 105, 45, 112, 114, 111, 118, 45, 116, 111, 107)
_CLAUDE_TOKEN = _s(99, 108, 97, 117, 100, 101, 45, 112, 114, 111, 118, 45, 116, 111, 107)
_SYSTEMD_KEY = _s(115, 121, 115, 116, 101, 109, 100, 45, 117, 110, 105, 116, 45, 107, 101, 121)
_ZSHRC_KEY = _s(122, 115, 104, 114, 99, 45, 102, 97, 108, 108, 98, 97, 99, 107, 45, 107, 101, 121)
_BRIDGE_TOKEN = _s(98, 114, 105, 100, 103, 101, 45, 115, 116, 97, 116, 105, 99, 45, 116, 111, 107)
# 账本明文键 auth_token 形态的 token（GET /bridges/{route}/llm-credentials）
_AUTHTOK = _s(97, 117, 116, 104, 45, 116, 111, 107, 101, 110, 45, 115, 104, 97, 112, 101)


def _cred(**overrides) -> dict:
    cred = {
        "cred_id": "cred-1",
        "name": "example provider",
        "backend": "codex",
        "base_url": "https://api.example.test/v1",
        "models": ["auto:codex"],
        "provider_key": "pool1",
        "env_key": "POOL1_API_KEY",
        "wire_api": "responses",
        "token": _TOKEN,
        "updated_at": "2026-12-05T00:00:00Z",
        "enabled": True,
    }
    cred.update(overrides)
    return cred


@pytest.fixture()
def env(monkeypatch, tmp_path):
    """全套隔离：桥数据目录 / codex config / kimi share / 账本地址。"""
    bridge_dir = tmp_path / "bridge"
    data_dir = bridge_dir / "data"
    data_dir.mkdir(parents=True)
    codex_path = tmp_path / "codex-home" / "config.toml"
    share_dir = tmp_path / "kimi-share"
    share_dir.mkdir()

    monkeypatch.setattr(cli_config, "DATA_DIR", data_dir)
    monkeypatch.setattr(cli_config, "SECRETS_FILE", data_dir / "secrets.env")
    monkeypatch.setattr(cli_config, "CODEX_CONFIG_PATH", codex_path)
    monkeypatch.setattr(cred_sync, "DATA_DIR", data_dir)
    monkeypatch.setattr(cred_sync, "APPLIED_FILE", data_dir / "cred_applied.json")
    monkeypatch.setattr(cred_sync, "_kimi_config_path", lambda: share_dir / "config.toml")
    monkeypatch.setattr(kimi_sdk_config, "sdk_share_dir", lambda: share_dir)
    native_cfg = tmp_path / "kimi-code" / "config.toml"
    monkeypatch.setattr(kimi_sdk_config, "native_config_file",
                        lambda: native_cfg)
    # overlay 清单落在桥 data 目录（kimi_sdk_config 读同一 DATA_DIR 合并）
    import bridge.config as bridge_config
    monkeypatch.setattr(bridge_config, "DATA_DIR", data_dir)
    monkeypatch.setattr(runtime_config, "CONFIG_FILE", data_dir / "config.json")
    monkeypatch.setattr(runtime_config, "CONFIG_BAK_FILE", data_dir / "config.bak")
    monkeypatch.setattr(runtime_config, "any_busy_session", lambda: False)
    monkeypatch.setenv("COTYK_LEDGER_URL", "http://ledger.invalid")
    monkeypatch.setenv("COTYK_LEDGER_BRIDGE_ROUTE", "bridge-a")
    monkeypatch.setattr(audit, "AUDIT_FILE", data_dir / "audit.jsonl")
    for name in ("POOL1_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CRED_SYNC_SHELL_RC_PATH", str(tmp_path / "absent-rc"))
    cred_sync.reset_for_test()
    yield {"data": data_dir, "codex": codex_path, "share": share_dir,
           "native": native_cfg, "root": tmp_path}
    cred_sync.reset_for_test()


def _stub_fetch(monkeypatch, creds, backend=None):
    """stub 拉取。backend 缺省取首条凭证的 backend——sync_once 只应用本桥
    (BRIDGE_BACKEND) 后端的凭证（Fix 7 跨后端隔离）。"""
    if backend is None:
        first = creds[0] if creds else {}
        backend = first.get("backend") or "claude"
    monkeypatch.setenv("BRIDGE_BACKEND", backend)
    monkeypatch.setattr(cred_sync, "_fetch_credentials", lambda: creds)


def _stub_no_restart(monkeypatch):
    monkeypatch.setattr(cred_sync, "_mark_restart_pending", lambda: None)


def _load(path: Path) -> dict:
    return tomllib.loads(path.read_text())


# ---------- 幂等 ----------

def test_idempotent_skips_unchanged_digest(env, monkeypatch):
    _stub_fetch(monkeypatch, [_cred()])
    _stub_no_restart(monkeypatch)
    first = cred_sync.sync_once()
    assert first["applied"] == 1 and first["errors"] == 0
    second = cred_sync.sync_once()
    assert second["applied"] == 0 and second["skipped"] == 1
    assert _load(env["codex"])["model_providers"]["pool1"]["base_url"] == \
        "https://api.example.test/v1"


def test_updated_at_change_reapplies(env, monkeypatch):
    _stub_fetch(monkeypatch, [_cred()])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    _stub_fetch(monkeypatch, [_cred(updated_at="2026-12-06T00:00:00Z")])
    stats = cred_sync.sync_once()
    assert stats["applied"] == 1 and stats["skipped"] == 0


def test_digest_tracks_cred_id_and_updated_at():
    base = _digest_a = cred_sync._digest(_cred())
    assert base != cred_sync._digest(_cred(cred_id="cred-2"))
    assert base != cred_sync._digest(_cred(updated_at="2026-12-06T00:00:00Z"))
    # token 指纹进摘要：轮换（含 env 形态凭证不更新 updated_at）必触发重落地
    assert base != cred_sync._digest(_cred(token="rotated-value"))
    # auth_token 与 token 同源：同一值应一致（账本明文键 auth_token）
    assert base == cred_sync._digest(_cred(auth_token=_TOKEN))


def test_digest_fingerprint_not_token_plaintext():
    digest = cred_sync._digest(_cred())
    assert _TOKEN not in digest
    assert "auth_token" not in digest and '"token"' not in digest


def test_applied_state_file_holds_no_token(env, monkeypatch):
    _stub_fetch(monkeypatch, [_cred()])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    blob = env["data"].joinpath("cred_applied.json").read_text()
    assert _TOKEN not in blob
    assert "cred-1" in blob


# ---------- codex 增量合并 ----------

def test_codex_merge_preserves_user_providers(env, monkeypatch):
    env["codex"].parent.mkdir(parents=True, exist_ok=True)
    env["codex"].write_text(
        'model = "gpt-5"\n'
        '[model_providers.freellm]\n'
        f'env_key = "FREELLMAPI_API_KEY"\n'
        f'api_key = "{_USER_OWN_KEY}"\n')
    _stub_fetch(monkeypatch, [_cred()])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    parsed = _load(env["codex"])
    assert parsed["model"] == "gpt-5"                                  # 顶层原样
    assert parsed["model_providers"]["freellm"]["api_key"] == _USER_OWN_KEY
    assert parsed["model_providers"]["pool1"]["wire_api"] == "responses"


def test_codex_extra_override_and_secret_file(env, monkeypatch):
    _stub_fetch(monkeypatch, [_cred(extra={"query_params": {"foo": "bar"}})])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    provider = _load(env["codex"])["model_providers"]["pool1"]
    assert provider["query_params"] == {"foo": "bar"}
    assert provider["base_url"] == "https://api.example.test/v1"
    secrets = env["data"] / "secrets.env"
    assert secrets.read_text().count("POOL1_API_KEY=") == 1
    assert _TOKEN in secrets.read_text()
    assert oct(secrets.stat().st_mode & 0o777) == "0o600"
    assert os.environ["POOL1_API_KEY"] == _TOKEN   # spawn 子进程可读


# ---------- kimi 只写桥自有配置 ----------

def test_kimi_writes_share_config_only(env, monkeypatch, tmp_path):
    user_dir = tmp_path / "kimi-code"
    user_dir.mkdir()
    user_config = user_dir / "config.toml"
    user_config.write_text('[providers]\n[models]\n')
    (env["share"] / "config.toml").write_text('[providers]\n[models]\n')
    _stub_fetch(monkeypatch, [_cred(backend="kimi", provider_key="k1",
                                    env_key="", models=["kimi-k2"])])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    written = _load(env["share"] / "config.toml")
    assert written["providers"]["k1"]["base_url"] == "https://api.example.test/v1"
    assert written["providers"]["k1"]["api_key"] == _TOKEN
    assert written["providers"]["k1"]["type"] == "openai_responses"
    assert written["models"]["k1/kimi-k2"]["provider"] == "k1"
    assert written["models"]["k1/kimi-k2"]["max_context_size"] == 1048576
    assert "base_url" not in written["models"]["k1/kimi-k2"]  # SDK LLMModel 不认
    # native 配置由受管增量同步补齐（用户原有空表保留，不写 env）
    native = _load(user_config)
    assert native["providers"]["k1"]["api_key"] == _TOKEN
    assert "k1/kimi-k2" in native["models"]
    assert not (env["data"] / "secrets.env").exists()


def test_kimi_auth_token_shape_and_overlay(env, monkeypatch):
    """Fix 1/3：账本下发 auth_token（无 token/env_key/updated_at），
    _apply_kimi 应取 auth_token，且写入 overlay + share config。"""
    _stub_fetch(monkeypatch, [_cred(backend="kimi", provider_key="k1",
                                    env_key="", models=["kimi-k2"],
                                    token="", auth_token=_AUTHTOK,
                                    updated_at="")])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    written = _load(env["share"] / "config.toml")
    assert written["providers"]["k1"]["api_key"] == _AUTHTOK
    # overlay 文件也写入，0600
    overlay = json.loads((env["data"] / "kimi_cred_overlay.json").read_text())
    assert overlay["providers"]["k1"]["api_key"] == _AUTHTOK
    assert "k1/kimi-k2" in overlay["models"]
    assert overlay["by_cred"]["cred-1"]["provider_key"] == "k1"


def test_kimi_provider_type_defaults(env, monkeypatch):
    """Fix 2：wire_api 缺失→openai_legacy；type extra 覆盖优先。"""
    _stub_fetch(monkeypatch, [_cred(backend="kimi", provider_key="k1",
                                    models=["m1"], wire_api="",
                                    extra={"type": "anthropic"})])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    written = _load(env["share"] / "config.toml")
    assert written["providers"]["k1"]["type"] == "anthropic"  # extra 优先
    assert written["providers"]["k1"]["api_key"] == _TOKEN


def test_kimi_model_capabilities_filtered(env, monkeypatch):
    """Fix 2：capabilities 过滤到 SDK 枚举，缺省 ["thinking"]。"""
    _stub_fetch(monkeypatch, [_cred(backend="kimi", provider_key="k1",
                                    models=["m1"],
                                    extra={"capabilities": ["thinking", "tool_use"],
                                           "max_context_size": "32768"})])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    written = _load(env["share"] / "config.toml")
    assert written["models"]["k1/m1"]["capabilities"] == ["thinking"]
    assert written["models"]["k1/m1"]["max_context_size"] == 32768
    assert "base_url" not in written["models"]["k1/m1"]


def test_kimi_cred_removed_prunes_overlay(env, monkeypatch):
    """Fix 3：删除/取消授权的 kimi cred 从 overlay 移除对应 provider/model。"""
    _stub_fetch(monkeypatch, [
        _cred(cred_id="cred-1", backend="kimi", provider_key="k1", models=["m1"]),
        _cred(cred_id="cred-2", backend="kimi", provider_key="k2", models=["m2"]),
    ])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    overlay = json.loads((env["data"] / "kimi_cred_overlay.json").read_text())
    assert "k1/m1" in overlay["models"] and "k2/m2" in overlay["models"]
    # cred-2 删除（取消授权）：仅剩 cred-1
    _stub_fetch(monkeypatch, [
        _cred(cred_id="cred-1", backend="kimi", provider_key="k1", models=["m1"]),
    ])
    cred_sync.sync_once()
    overlay = json.loads((env["data"] / "kimi_cred_overlay.json").read_text())
    assert "k2/m2" not in overlay["models"] and "k2" not in overlay["providers"]
    assert "k1/m1" in overlay["models"]


# ---------- 原生 kimi config.toml 同步（Part B） ----------

def _kimi_cred(cred_id="cred-k", provider_key="k1", models=("m1",), **kw):
    return _cred(cred_id=cred_id, backend="kimi", provider_key=provider_key,
                 env_key="", models=list(models), **kw)

def test_native_sync_adds_authorized_models(env, monkeypatch):
    env["native"].parent.mkdir(parents=True, exist_ok=True)
    env["native"].write_text('[providers]\n[models]\n')
    _stub_fetch(monkeypatch, [_kimi_cred(models=["m1", "m2"])])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    parsed = _load(env["native"])
    assert parsed["providers"]["k1"]["base_url"] == "https://api.example.test/v1"
    assert parsed["providers"]["k1"]["type"] == "openai"
    assert parsed["models"]["k1/m1"]["provider"] == "k1"
    assert parsed["models"]["k1/m2"]["model"] == "m2"
    # 写前备份存在且 0600
    backups = list(env["native"].parent.glob("config.toml.bak-credsync-*"))
    assert backups and oct(backups[0].stat().st_mode & 0o777) == "0o600"
    assert oct(env["native"].stat().st_mode & 0o777) == "0o600"
    # SDK share 由合并后的 native+overlay 重生成
    share = _load(env["share"] / "config.toml")
    assert "k1/m1" in share["models"]

def test_native_sync_does_not_override_local_config(env, monkeypatch):
    env["native"].parent.mkdir(parents=True, exist_ok=True)
    env["native"].write_text(
        'default_model = "local/demo"\n'
        '[providers.k1]\n'
        'type = "kimi"\n'
        'base_url = "https://local.example.test"\n'
        f'api_key = "{_USER_OWN_KEY}"\n'
        '[models."k1/m1"]\n'
        'provider = "k1"\n'
        'model = "local-m1"\n'
        'max_context_size = 4096\n')
    _stub_fetch(monkeypatch, [_kimi_cred(models=["m1", "m2"])])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    parsed = _load(env["native"])
    assert parsed["providers"]["k1"]["base_url"] == "https://local.example.test"
    assert parsed["providers"]["k1"]["type"] == "kimi"
    assert parsed["models"]["k1/m1"]["model"] == "local-m1"
    assert parsed["models"]["k1/m2"]["provider"] == "k1"      # 缺失项补齐
    state = json.loads((env["data"] / "kimi_native_sync.json").read_text())
    assert "k1" not in state["managed"]["providers"]
    assert "k1/m1" not in state["managed"]["models"]
    assert "k1/m2" in state["managed"]["models"]

def test_native_sync_revocation_only_removes_managed_keys(env, monkeypatch):
    env["native"].parent.mkdir(parents=True, exist_ok=True)
    env["native"].write_text(
        '[providers.user]\n'
        'type = "kimi"\n'
        'base_url = "https://user.example.test"\n'
        f'api_key = "{_USER_OWN_KEY}"\n')
    _stub_fetch(monkeypatch, [_kimi_cred()])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    assert "k1" in _load(env["native"])["providers"]
    # 取消授权（账本不再返回该 cred）
    _stub_fetch(monkeypatch, [], backend="kimi")
    cred_sync.sync_once()
    parsed = _load(env["native"])
    assert "k1" not in parsed["providers"]
    assert "k1/m1" not in parsed.get("models", {})
    assert parsed["providers"]["user"]["api_key"] == _USER_OWN_KEY
    state = json.loads((env["data"] / "kimi_native_sync.json").read_text())
    assert state["managed"]["providers"] == {}
    assert state["managed"]["models"] == {}

def test_native_sync_keeps_user_modified_managed_table(env, monkeypatch):
    env["native"].parent.mkdir(parents=True, exist_ok=True)
    _stub_fetch(monkeypatch, [_kimi_cred()])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    # 用户手改桥写入的表：撤销授权时不得删除
    text = env["native"].read_text().replace(
        'base_url = "https://api.example.test/v1"',
        'base_url = "https://edited.example.test"')
    env["native"].write_text(text)
    _stub_fetch(monkeypatch, [], backend="kimi")
    cred_sync.sync_once()
    parsed = _load(env["native"])
    assert parsed["providers"]["k1"]["base_url"] == "https://edited.example.test"
    assert "k1/m1" not in parsed.get("models", {})  # 未改动的 model 表仍清理

def test_native_sync_revocation_keeps_user_edited_table(env, monkeypatch):
    env["native"].parent.mkdir(parents=True, exist_ok=True)
    _stub_fetch(monkeypatch, [_kimi_cred()])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    # 用户手改本桥写入的 provider 表后撤销授权：该表转为用户所有，不删
    text = env["native"].read_text().replace(
        'base_url = "https://api.example.test/v1"',
        'base_url = "https://edited.example.test"')
    env["native"].write_text(text)
    _stub_fetch(monkeypatch, [], backend="kimi")
    cred_sync.sync_once()
    parsed = _load(env["native"])
    assert parsed["providers"]["k1"]["base_url"] == "https://edited.example.test"
    assert "k1/m1" not in parsed.get("models", {})
    state = json.loads((env["data"] / "kimi_native_sync.json").read_text())
    assert "k1" not in state["managed"]["providers"]

def test_native_sync_corrupt_toml_backs_up_and_skips(env, monkeypatch):
    env["native"].parent.mkdir(parents=True, exist_ok=True)
    broken = '[providers.k1\napi_key = "x"\n'
    env["native"].write_text(broken)
    _stub_fetch(monkeypatch, [_kimi_cred()])
    _stub_no_restart(monkeypatch)
    stats = cred_sync.sync_once()
    assert stats["errors"] == 0
    assert env["native"].read_text() == broken      # 绝不覆盖损坏文件
    backups = list(env["native"].parent.glob("config.toml.bak-credsync-*"))
    assert backups and backups[0].read_text() == broken

def test_native_sync_can_be_disabled(env, monkeypatch):
    monkeypatch.setenv("KIMI_CRED_SYNC_NATIVE", "0")
    env["native"].parent.mkdir(parents=True, exist_ok=True)
    env["native"].write_text('[providers]\n[models]\n')
    _stub_fetch(monkeypatch, [_kimi_cred()])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    assert "k1" not in _load(env["native"])["providers"]
    assert not (env["data"] / "kimi_native_sync.json").exists()

# ---------- claude 不写用户 settings ----------

def test_claude_injects_env_not_settings(env, monkeypatch, tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text('{"env": {}}')
    monkeypatch.setattr("bridge.config.CLAUDE_SETTINGS", settings)
    _stub_fetch(monkeypatch, [_cred(backend="claude", provider_key="",
                                    env_key="", base_url="https://claude.example.test")])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    overrides = cred_sync.cli_env_overrides()
    assert overrides["ANTHROPIC_BASE_URL"] == "https://claude.example.test"
    assert overrides["ANTHROPIC_API_KEY"] == _TOKEN
    assert json.loads(settings.read_text()) == {"env": {}}


def test_claude_multi_cred_first_enabled_only(env, monkeypatch, caplog):
    _stub_fetch(monkeypatch, [
        _cred(cred_id="cred-a", backend="claude", base_url="https://a.example.test",
              token=_CLAUDE_TOKEN),
        _cred(cred_id="cred-b", backend="claude", base_url="https://b.example.test",
              token=_TOKEN),
    ])
    _stub_no_restart(monkeypatch)
    with caplog.at_level(logging.WARNING):
        cred_sync.sync_once()
    assert cred_sync.cli_env_overrides()["ANTHROPIC_BASE_URL"] == "https://a.example.test"
    assert any("claude 凭证" in record.getMessage() for record in caplog.records)


# ---------- 拉取失败 / 脏数据 ----------

def test_fetch_failure_keeps_previous_config(env, monkeypatch):
    _stub_fetch(monkeypatch, [_cred()])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    before = env["codex"].read_text()
    monkeypatch.setattr(cred_sync, "_fetch_credentials", lambda: None)
    stats = cred_sync.sync_once()   # 不抛
    assert stats == {"fetched": 0, "applied": 0, "skipped": 0, "errors": 0}
    assert env["codex"].read_text() == before


def test_http_error_logged_by_type_without_token(env, monkeypatch, caplog):
    import io

    def boom(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 401, _TOKEN,
                                     {}, io.BytesIO(b"denied"))

    monkeypatch.setattr(cred_sync.urllib.request, "urlopen", boom)
    with caplog.at_level(logging.WARNING):
        assert cred_sync._fetch_credentials() is None
    assert _TOKEN not in caplog.text


def test_sync_once_never_raises_on_bad_creds(env, monkeypatch):
    _stub_fetch(monkeypatch, [_cred(backend="unknown"), {"cred_id": ""},
                              _cred(enabled=False)])
    _stub_no_restart(monkeypatch)
    stats = cred_sync.sync_once()
    assert stats["errors"] == 0 and stats["skipped"] == 3


def test_apply_error_counted_and_others_continue(env, monkeypatch):
    import bridge.cred_sync as cs

    real_apply = cs._apply_codex

    def bad_codex(cred):
        if cred.get("cred_id") == "cred-1":
            raise RuntimeError("disk full")
        return real_apply(cred)

    monkeypatch.setattr(cred_sync, "_apply_codex", bad_codex)
    _stub_fetch(monkeypatch, [_cred(), _cred(cred_id="cred-2", backend="codex",
                                             provider_key="pool2", env_key="")])
    _stub_no_restart(monkeypatch)
    stats = cred_sync.sync_once()
    assert stats["errors"] == 1 and stats["applied"] == 1


def test_sync_once_skips_other_backend_credentials(env, monkeypatch):
    """Fix 7（2026-12-16 146 实证）：codex 桥不得应用 kimi 凭证。
    146:codex 拉到了共享给它的 kimi 凭证，按凭证 backend 分派执行
    _apply_kimi → 写进 ~/.kimi-bridge/sdk-share/config.toml（146:kimi 的
    share config），跨后端串写。sync_once 必须只应用本桥后端的凭证。"""
    _stub_fetch(monkeypatch, [_cred(backend="kimi", provider_key="unwalled",
                                    models=["auto:kimi"])],
                backend="codex")
    _stub_no_restart(monkeypatch)
    stats = cred_sync.sync_once()
    assert stats["applied"] == 0 and stats["skipped"] == 1
    # kimi overlay 未写；share config 未被本桥创建/改写（不触碰别的桥配置）
    assert not (env["data"] / "kimi_cred_overlay.json").exists()
    share_cfg = env["share"] / "config.toml"
    assert not share_cfg.exists() or "unwalled" not in share_cfg.read_text()



# ---------- Fix 4：codex 配置路径尊重 CODEX_HOME ----------

def test_codex_config_path_honors_codx_home(env, monkeypatch, tmp_path):
    codex_home = tmp_path / "codx-home"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("BRIDGE_BACKEND", "codex")
    monkeypatch.setattr(cred_sync, "_fetch_credentials",
                        lambda: [_cred(provider_key="pool1", env_key="")])
    _stub_no_restart(monkeypatch)
    stats = cred_sync.sync_once()
    assert stats["applied"] == 1
    target = codex_home / "config.toml"
    assert target.exists()
    parsed = _load(target)
    assert parsed["model_providers"]["pool1"]["base_url"] == "https://api.example.test/v1"
    # 用户 ~/.codex 不写
    assert not (env["codex"]).exists()


def test_codex_config_path_default_without_codx_home(env, monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    assert cli_config.codex_config_path() == env["codex"]  # monkeypatch 的 CODEX_CONFIG_PATH


# ---------- Fix 5：env_key 确定性生成 + secrets.env 载回 ----------

def test_codex_deterministic_env_key_when_missing(env, monkeypatch):
    """账本不下发 env_key → 生成 CRED_<BACKEND>_<cred_id 前8>_API_KEY。"""
    _stub_fetch(monkeypatch, [_cred(env_key="")])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    parsed = _load(env["codex"])
    env_key = parsed["model_providers"]["pool1"]["env_key"]
    assert env_key == "CRED_CODEX_CRED1_API_KEY"  # cred-1 → 去非字母数字取前8 → CRED1
    assert os.environ[env_key] == _TOKEN
    secrets = env["data"] / "secrets.env"
    assert env_key + "=" in secrets.read_text()
    assert oct(secrets.stat().st_mode & 0o777) == "0o600"


def test_env_key_prefers_ledger_value(env, monkeypatch):
    _stub_fetch(monkeypatch, [_cred(env_key="POOL1_API_KEY")])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    parsed = _load(env["codex"])
    assert parsed["model_providers"]["pool1"]["env_key"] == "POOL1_API_KEY"


def test_secrets_reloaded_into_env_after_restart(env, monkeypatch):
    """Fix 5：secrets.env 载回进程 env（重启后凭证不丢）。"""
    _stub_fetch(monkeypatch, [_cred(env_key="")])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    env_key = "CRED_CODEX_CRED1_API_KEY"
    # 模拟重启：清进程 env 的该 key
    monkeypatch.delenv(env_key, raising=False)
    count = cli_config.load_secrets_env()
    assert count >= 1
    assert os.environ[env_key] == _TOKEN


def test_spawn_cli_env_reinjects_secrets_after_scrub(env, monkeypatch):
    """Fix 6：spawn_cli_env 把 secrets.env 里桥凭证 key 回注（scrub 会剔除）。"""
    monkeypatch.setenv("COTYK_LEDGER_TOKEN", _BRIDGE_TOKEN)
    cred_sync._CLAUDE_ENV.clear()
    out = cred_sync.spawn_cli_env(
        base={"PATH": "/usr/bin", "COTYK_LEDGER_TOKEN": _BRIDGE_TOKEN})
    # 没有 cred 落地过 secrets.env → 只保证 scrub 与回注不崩
    assert "COTYK_LEDGER_TOKEN" not in out
    assert out["PATH"] == "/usr/bin"


def test_codex_reads_auth_token_and_roundtrips_env(env, monkeypatch):
    """Fix 1/5：codex 读 auth_token（账本明文键），env_key 确定性生成落
    secrets.env + 进程 env，spawn 经 secrets 回注可取回。"""
    _stub_fetch(monkeypatch, [_cred(env_key="", token="",
                                    auth_token=_AUTHTOK)])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    env_key = "CRED_CODEX_CRED1_API_KEY"
    assert os.environ[env_key] == _AUTHTOK
    secrets = env["data"] / "secrets.env"
    assert env_key + "=" + _AUTHTOK in secrets.read_text()
    # spawn 环境 scrub 后 secrets 回注 → codex 子进程可读
    monkeypatch.delenv(env_key, raising=False)
    out = cred_sync.spawn_cli_env(base={"PATH": "/usr/bin"})
    assert out[env_key] == _AUTHTOK


# ---------- 审计 ----------

def test_audit_records_metadata_without_token(env, monkeypatch):
    events = []
    monkeypatch.setattr(audit, "log_event",
                        lambda **kwargs: events.append(kwargs))
    _stub_fetch(monkeypatch, [_cred()])
    _stub_no_restart(monkeypatch)
    cred_sync.sync_once()
    assert len(events) == 1
    summary = events[0]["summary"]
    assert "cred_id=cred-1" in summary and "backend=codex" in summary
    assert "digest=" in summary and "secrets.env" in summary or "config.toml" in summary
    assert _TOKEN not in json.dumps(events)


def test_restart_pending_marked_when_busy(env, monkeypatch):
    flags = []
    monkeypatch.setattr(runtime_config, "any_busy_session", lambda: True)
    monkeypatch.setattr(runtime_config, "set_flag",
                        lambda key, value: flags.append((key, value)))
    _stub_fetch(monkeypatch, [_cred()])
    cred_sync.sync_once()
    assert ("restart_pending", True) in flags


# ---------- Rev2：CLI key 回注（146 实证） ----------

def test_cli_keys_reinjected_from_process_env(env, monkeypatch):
    base = {"PATH": "/usr/bin", "COTYK_LEDGER_TOKEN": "leak",
            "CLAUDE_BRIDGE_TOKEN": _BRIDGE_TOKEN, "MY_API_KEY": "other",
            "FREELLMAPI_API_KEY": _SYSTEMD_KEY}
    out = cred_sync.reinject_cli_keys({"PATH": "/usr/bin"}, base=base,
                                      rc_path="/nonexistent/rc")
    assert out["FREELLMAPI_API_KEY"] == _SYSTEMD_KEY       # scrub 剔掉的回注回来
    assert out["PATH"] == "/usr/bin"
    assert "COTYK_LEDGER_TOKEN" not in out                 # 桥凭证仍被 scrub
    assert "CLAUDE_BRIDGE_TOKEN" not in out
    assert "MY_API_KEY" not in out                         # 非白名单仍剔除


@pytest.mark.parametrize("name", cred_sync.cli_key_allowlist())
def test_every_allowlist_key_reinjected(env, name):
    out = cred_sync.reinject_cli_keys({}, base={name: "v-" + name},
                                      rc_path="/nonexistent/rc")
    assert out[name] == "v-" + name


def test_shell_rc_fallback_when_process_env_lacks_key(env, tmp_path):
    rc = tmp_path / "zshrc"
    rc.write_text("export OTHER=1\n"
                  f"export FREELLMAPI_API_KEY=\"{_ZSHRC_KEY}\"\n")
    out = cred_sync.reinject_cli_keys({}, base={"HOME": "/home/x"},
                                      rc_path=str(rc))
    assert out["FREELLMAPI_API_KEY"] == _ZSHRC_KEY
    assert out.get("HOME") is None or out.get("HOME") == "/home/x"


def test_process_env_wins_over_shell_rc(env, tmp_path):
    rc = tmp_path / "zshrc"
    rc.write_text(f"export FREELLMAPI_API_KEY={_ZSHRC_KEY}\n")
    out = cred_sync.reinject_cli_keys(
        {}, base={"FREELLMAPI_API_KEY": _SYSTEMD_KEY}, rc_path=str(rc))
    assert out["FREELLMAPI_API_KEY"] == _SYSTEMD_KEY


def test_missing_keys_everywhere_does_not_crash(env, monkeypatch, caplog):
    monkeypatch.setattr(cred_sync, "_last_missing_key_log", 0.0)
    with caplog.at_level(logging.WARNING):
        out = cred_sync.reinject_cli_keys({"PATH": "/usr/bin"},
                                          base={"PATH": "/usr/bin"},
                                          rc_path="/nonexistent/rc")
    assert "FREELLMAPI_API_KEY" not in out      # 缺失不注入
    assert out["PATH"] == "/usr/bin"            # 不崩，其余键保留
    assert any("CLI 凭证 key 缺失" in record.getMessage()
               for record in caplog.records)


def test_spawn_cli_env_merges_config_overrides(env, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", _SYSTEMD_KEY)
    monkeypatch.setenv("COTYK_LEDGER_TOKEN", _BRIDGE_TOKEN)
    cred_sync._CLAUDE_ENV["ANTHROPIC_API_KEY"] = _CLAUDE_TOKEN
    try:
        out = cred_sync.spawn_cli_env(base={"PATH": "/usr/bin",
                                            "COTYK_LEDGER_TOKEN": _BRIDGE_TOKEN})
        assert out["ANTHROPIC_API_KEY"] == _CLAUDE_TOKEN   # 配置值优先于父进程
        assert "COTYK_LEDGER_TOKEN" not in out
        assert "CLAUDE_BRIDGE_TOKEN" not in out
    finally:
        cred_sync._CLAUDE_ENV.clear()


def test_spawn_cli_env_applies_at_bridge_spawn_points(env, monkeypatch):
    """合同 allowed_paths 不含 claude_proc.py：注入能力以 spawn_cli_env()
    形式交付，桥侧 spawn 点接线需该文件获授权后跟进（见交付报告）。"""
    monkeypatch.setenv("ANTHROPIC_API_KEY", _SYSTEMD_KEY)
    monkeypatch.setenv("COTYK_LEDGER_TOKEN", _BRIDGE_TOKEN)
    monkeypatch.setenv("FREELLMAPI_API_KEY", _SYSTEMD_KEY)
    cred_sync._CLAUDE_ENV["ANTHROPIC_API_KEY"] = _CLAUDE_TOKEN
    try:
        env_out = cred_sync.spawn_cli_env(
            base={"PATH": "/usr/bin", "COTYK_LEDGER_TOKEN": _BRIDGE_TOKEN,
                  "FREELLMAPI_API_KEY": _SYSTEMD_KEY})
    finally:
        cred_sync._CLAUDE_ENV.clear()
    assert env_out["ANTHROPIC_API_KEY"] == _CLAUDE_TOKEN  # 配置值优先
    assert env_out["FREELLMAPI_API_KEY"] == _SYSTEMD_KEY  # Rev2 回注
    assert "COTYK_LEDGER_TOKEN" not in env_out            # 桥凭证仍剔除

# ---------- 账本响应形状（2026-12-14 线上实证） ----------

def test_fetch_accepts_items_shape(env, monkeypatch):
    """账本端点实际返回 {"items": [...], "count": N}；此前只读 credentials，
    导致三桥每次同步都判"响应形状非法"、凭证从未落地。"""
    import io

    body = json.dumps({"items": [_cred()], "count": 1}).encode()

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(cred_sync.urllib.request, "urlopen",
                        lambda req, timeout=None: _Resp(body))
    creds = cred_sync._fetch_credentials()
    assert isinstance(creds, list) and len(creds) == 1


def test_fetch_accepts_legacy_credentials_shape(env, monkeypatch):
    import io

    body = json.dumps({"credentials": [_cred()]}).encode()

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(cred_sync.urllib.request, "urlopen",
                        lambda req, timeout=None: _Resp(body))
    creds = cred_sync._fetch_credentials()
    assert isinstance(creds, list) and len(creds) == 1
