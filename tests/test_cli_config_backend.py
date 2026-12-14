"""E2-B1：cli-config 后端事实源入 provider。

根因两层（owner 2026-12-12 实证）：
1. 路由形参名 `backend_name`，桌面端发 `backend` → FastAPI 静默忽略、恒回落 codex；
2. 路由只认 codex，`cli_config.CODEX_CONFIG_PATH` 写死 ~/.codex/config.toml。
E2 微内核已有 `bridge/provider/` 但配置面无契约，本单补 `config_path()` /
`config_supported()` / `capabilities.cli_config`，读写按后端分派。
"""
from __future__ import annotations

import json

import pytest

from bridge import cli_config
from bridge.provider import base
from bridge.provider.claude import ClaudeProvider
from bridge.provider.codex import CodexProvider
from bridge.provider.kimi import KimiProvider


class TestCapabilities:
    def test_all_backends_declare_cli_config(self):
        assert base.all()["codex"].capabilities.cli_config is True
        assert base.all()["kimi"].capabilities.cli_config is True
        assert base.all()["claude"].capabilities.cli_config is True

    def test_config_paths_point_to_real_backends(self, tmp_path, monkeypatch):
        codex_toml = tmp_path / "codex.toml"
        monkeypatch.setattr(cli_config, "CODEX_CONFIG_PATH", codex_toml)
        assert CodexProvider().config_path() == codex_toml

        kimi_toml = tmp_path / "kimi.toml"
        import bridge.kimi_sdk_config as ksc
        monkeypatch.setattr(ksc, "native_config_file", lambda: kimi_toml)
        assert KimiProvider().config_path() == kimi_toml

        assert str(ClaudeProvider().config_path()).endswith("settings.json")


class TestBackendAlias:
    def test_alias_equivalence(self):
        assert cli_config.resolve_backend("kimi", None) == ("kimi", "")
        assert cli_config.resolve_backend(None, "kimi") == ("kimi", "")
        assert cli_config.resolve_backend("kimi", "kimi") == ("kimi", "")

    def test_conflict_is_400(self):
        name, err = cli_config.resolve_backend("kimi", "codex")
        assert name == ""
        assert "conflicting" in err

    def test_unknown_backend_not_fallback_codex(self):
        assert cli_config.supported("zcode") is False
        assert cli_config.config_path_for("zcode") is None


class TestKimiConfig:
    @pytest.fixture
    def kimi_toml(self, tmp_path, monkeypatch):
        p = tmp_path / "config.toml"
        p.write_text(
            "# 用户手写的模型段，别动这行注释\n"
            'model = "auto:kimi"\n'
            'model_provider = "unwalled"\n'
            "\n"
            "# 下面是 provider 表\n"
            "[model_providers.unwalled]\n"
            'base_url = "https://example.invalid/v1"\n'
        )
        import bridge.kimi_sdk_config as ksc
        monkeypatch.setattr(ksc, "native_config_file", lambda: p)
        monkeypatch.setattr(cli_config, "DATA_DIR", tmp_path / "data")
        (tmp_path / "data").mkdir()
        return p

    def test_read_dispatches_to_kimi_file(self, kimi_toml):
        cfg = cli_config.get_masked("kimi")
        assert cfg["model"] == "auto:kimi"
        assert cfg["model_provider"] == "unwalled"

    def test_patch_keeps_comments(self, kimi_toml):
        before = kimi_toml.read_text()
        cfg, err = cli_config.patch({"model": "auto:kimi-2"}, "kimi")
        assert err == "", err
        after = kimi_toml.read_text()
        # 注释行数不变 = 定点替换生效（整体重写会丢掉全部注释）
        assert sum(1 for l in after.splitlines() if l.startswith("#")) == \
            sum(1 for l in before.splitlines() if l.startswith("#"))
        assert "# 用户手写的模型段，别动这行注释" in after
        assert 'model = "auto:kimi-2"' in after
        assert cfg.get("fallback_rewrite") is None

    def test_codex_only_fields_rejected(self, kimi_toml):
        for field, value in (("sandbox_mode", "read-only"),
                             ("approval_policy", "never")):
            _cfg, err = cli_config.patch({field: value}, "kimi")
            assert err.startswith("not_allowed:"), (field, err)

    def test_sensitive_still_rejected(self, kimi_toml):
        _cfg, err = cli_config.patch({"api_key": "x"}, "kimi")
        assert err.startswith("not_allowed:")

    def test_fallback_rewrite_flagged(self, tmp_path, monkeypatch):
        """顶层无目标键（需要新增）且有注释 → 整体重写并显式标 fallback_rewrite。"""
        p = tmp_path / "k.toml"
        p.write_text('# 注释\nmodel = "auto:kimi"\n')
        import bridge.kimi_sdk_config as ksc
        monkeypatch.setattr(ksc, "native_config_file", lambda: p)
        monkeypatch.setattr(cli_config, "DATA_DIR", tmp_path / "d")
        (tmp_path / "d").mkdir()

        cfg, err = cli_config.patch({"model_provider": "unwalled"}, "kimi")
        assert err == "", err
        assert cfg.get("fallback_rewrite") is True
        assert 'model_provider = "unwalled"' in p.read_text()


class TestClaudeConfig:
    @pytest.fixture
    def settings(self, tmp_path, monkeypatch):
        p = tmp_path / "settings.json"
        p.write_text(json.dumps({"theme": "dark", "env": {
            "ANTHROPIC_MODEL": "auto:cc-main",
            "ANTHROPIC_BASE_URL": "https://api.anthropic.com",
            "OTHER": "keep-me"}}, indent=1))
        # provider.config_path() 在调用时从 bridge.config 取 CLAUDE_SETTINGS，
        # 故必须打在 config 模块上（打在 cli_config 命名空间上会静默落到真实文件）
        import bridge.config as bridge_config
        monkeypatch.setattr(bridge_config, "CLAUDE_SETTINGS", p)
        monkeypatch.setattr(cli_config, "DATA_DIR", tmp_path / "d")
        (tmp_path / "d").mkdir()
        return p

    def test_read_projects_env_keys(self, settings):
        cfg = cli_config.get_masked("claude")
        assert cfg == {"model": "auto:cc-main",
                       "model_provider": "https://api.anthropic.com"}

    def test_patch_writes_env_keeps_rest(self, settings):
        _cfg, err = cli_config.patch({"model": "auto:cc-2"}, "claude")
        assert err == "", err
        data = json.loads(settings.read_text())
        assert data["env"]["ANTHROPIC_MODEL"] == "auto:cc-2"
        assert data["env"]["OTHER"] == "keep-me"   # 其它 env 原样
        assert data["theme"] == "dark"             # 顶层结构原样

    def test_codex_only_fields_rejected(self, settings):
        _cfg, err = cli_config.patch({"sandbox_mode": "read-only"}, "claude")
        assert err.startswith("not_allowed:")

class TestBackendMismatch:
    """9100(claude 桥) 实测 ?backend=codex 返回了 codex 配置——跨后端串台。"""

    def test_other_backend_rejected(self, monkeypatch):
        from bridge import api_misc
        monkeypatch.setattr(api_misc, "backend_build", lambda: "claude")
        body = api_misc.get_cli_config(backend="codex", backend_name=None)
        assert body["code"] == 40001
        assert "backend mismatch" in body["msg"]
        assert "requested=codex" in body["msg"]
        assert "bridge backend=claude" in body["msg"]

    def test_same_backend_passes(self, monkeypatch, tmp_path):
        from bridge import api_misc
        import bridge.config as bridge_config
        p = tmp_path / "s.json"
        p.write_text(json.dumps({"env": {"ANTHROPIC_MODEL": "m"}}))
        monkeypatch.setattr(bridge_config, "CLAUDE_SETTINGS", p)
        monkeypatch.setattr(api_misc, "backend_build", lambda: "claude")
        body = api_misc.get_cli_config(backend="claude", backend_name=None)
        assert body["code"] == 0
        assert body["data"]["backend"] == "claude"
