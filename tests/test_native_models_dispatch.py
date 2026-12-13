"""/models 原生清单按后端分派（E2-B2）：

- kimi 后端走 kimi-code config.toml [models]（此前恒走 claude settings
  env 解析 → 真空清单 → 客户端假警告「该值不在可用清单」）；
- provider 取 model_id 前缀，模型名不做裸名归一；
- 默认模型在清单内置顶并标「默认」；
- 配置不可用/清单为空一律降级为空清单，不抛 500。
"""
from __future__ import annotations

import asyncio

import pytest

from bridge import api_misc, kimi_sdk_config


def _run(coro):
    return asyncio.run(coro)


class TestKimiNativeModels:
    def test_uses_declared_keys_raw(self, monkeypatch):
        monkeypatch.setattr(kimi_sdk_config, "kimi_declared_model_keys",
                            lambda: ["kimi-code/kimi-for-coding",
                                     "unwalled/auto:kimi"])
        monkeypatch.setattr(kimi_sdk_config, "default_sdk_model",
                            lambda declared=None: "kimi-code/kimi-for-coding")
        monkeypatch.setattr(api_misc.jsonl_store, "context_limit", lambda: 200000)

        items = _run(api_misc._native_models_for("kimi"))

        # 默认模型置顶且标「默认」
        assert items[0]["model"] == "kimi-code/kimi-for-coding"
        assert items[0]["display_name"] == "默认"
        # 原生名不做裸名归一
        models = [i["model"] for i in items]
        assert "unwalled/auto:kimi" in models
        assert all("/" in m for m in models)

    def test_provider_from_prefix_with_kimi_fallback(self, monkeypatch):
        monkeypatch.setattr(kimi_sdk_config, "kimi_declared_model_keys",
                            lambda: ["unwalled/auto:kimi", "bare-model"])
        monkeypatch.setattr(kimi_sdk_config, "default_sdk_model",
                            lambda declared=None: "")
        monkeypatch.setattr(api_misc.jsonl_store, "context_limit", lambda: 128000)

        items = {i["model"]: i for i in _run(api_misc._native_models_for("kimi"))}

        assert items["unwalled/auto:kimi"]["provider"] == "unwalled"
        assert items["bare-model"]["provider"] == "kimi"
        assert items["bare-model"]["max_context_size"] == 128000

    def test_config_unavailable_degrades_to_empty(self, monkeypatch):
        monkeypatch.setattr(kimi_sdk_config, "kimi_declared_model_keys",
                            lambda: None)
        assert _run(api_misc._native_models_for("kimi")) == []

    def test_empty_models_table_is_empty_not_error(self, monkeypatch):
        monkeypatch.setattr(kimi_sdk_config, "kimi_declared_model_keys",
                            lambda: [])
        monkeypatch.setattr(kimi_sdk_config, "default_sdk_model",
                            lambda declared=None: "")
        assert _run(api_misc._native_models_for("kimi")) == []


class TestDispatch:
    def test_claude_branch_unchanged(self, monkeypatch):
        sentinel = [{"model": "auto:cc-main", "provider": "cc"}]
        monkeypatch.setattr(api_misc, "_cli_native_models", lambda: sentinel)
        assert _run(api_misc._native_models_for("claude")) == sentinel

    def test_codex_uses_async_model_list(self, monkeypatch):
        sentinel = [{"model": "gpt-x", "provider": "openai"}]

        class _B:
            @staticmethod
            async def list_models():
                return sentinel

        monkeypatch.setattr(api_misc, "backend", _B)
        assert _run(api_misc._native_models_for("codex")) == sentinel

    def test_models_response_shape_unchanged(self, monkeypatch):
        """/models 响应键集合不得新增（契约测试锁死 {"items"}）。"""
        monkeypatch.setattr(api_misc, "_cli_native_models", lambda: [])
        monkeypatch.setattr(api_misc.backend, "provider_cls",
                            lambda: type("P", (), {"name": "claude"}))

        async def _no_pool():
            return None

        monkeypatch.setattr(api_misc.model_pool_cache if hasattr(api_misc, "model_pool_cache") else api_misc,
                            "pool_policy", lambda: None, raising=False)
        import bridge.model_pool_cache as mpc
        monkeypatch.setattr(mpc, "pool_policy", lambda: None)

        resp = _run(api_misc.list_models())
        assert set(resp["data"].keys()) == {"items"}
