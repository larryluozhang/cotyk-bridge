"""pool-ledger 桥侧 v1.6.0：池缓存 revision/policy_version 比对 /
三态校验（OPEN/ALLOWLIST/Deny 优先）/ version 变化即刷新 /
账本不可达回落（宽容过渡）/ runner 能力上报（带 backend 字段）/
/models 合并清单（池 + CLI 原生回落）。"""
from __future__ import annotations

import asyncio
import json
import urllib.error

import pytest

from bridge import api_misc, model_pool_cache
from bridge.model_pool_cache import (
    _reset_for_test,
    check_model_allowed,
    pool_models,
    refresh_if_due,
    report_capabilities,
)


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return json.dumps(self._payload).encode()


def _pool_payload(revision=1, models=("m-a", "m-b"), default="m-a",
                  policy_mode=None, policy_version="", grants=None):
    d = {"revision": revision,
         "realm_id": "default",
         "default_model": default,
         "backend": "kimi",
         "models": [{"model_id": m, "display_name": m, "cost_tier": 1}
                    for m in models]}
    if policy_mode is not None:
        d["policy_mode"] = policy_mode
    if policy_version:
        d["policy_version"] = policy_version
    if grants is not None:
        d["grants"] = grants
    return d


def _grant(model, decision="allow", enabled=True):
    return {"model_id": model, "decision": decision, "enabled": enabled}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    _reset_for_test()
    monkeypatch.setattr(model_pool_cache, "ledger_url",
                        lambda: "http://ledger:9300")
    yield
    _reset_for_test()


class _Fetcher:
    """可编程假 HTTP：behavior 每次调用弹出一个 payload 或 Exception。"""

    def __init__(self, behavior):
        self.behavior = list(behavior)
        self.calls = []  # (method, url, body)

    def __call__(self, method, url, headers, body=None, timeout=10.0):
        self.calls.append((method, url, body))
        if self.behavior:
            item = self.behavior.pop(0)
            if isinstance(item, Exception):
                self._last_exc = item
            else:
                self._last_payload = item
        else:
            # 队列耗尽：若最后一帧是异常则持续抛（模拟持续不可达），
            # 否则重复最后一份 payload（policy_version TTL 内 cheap 对账
            # 会多次取同一份策略）
            if getattr(self, "_last_exc", None) is not None:
                item = self._last_exc
            elif getattr(self, "_last_payload", None) is not None:
                return self._last_payload
            else:
                raise AssertionError("假 fetcher 意外多取")
        if isinstance(item, Exception):
            raise item
        return item


def test_revision_unchanged_skips_refetch(monkeypatch):
    f = _Fetcher([_pool_payload(revision=7), _pool_payload(revision=7)])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    snap1 = refresh_if_due(max_age=0)
    assert snap1["revision"] == 7
    # revision 未变：缓存储留（同一 dict 对象），仅续期
    snap2 = refresh_if_due(max_age=0)
    assert snap2 is snap1
    assert len(f.calls) == 2  # 两次都发起了拉取（省流量靠 revision 比对保留旧集）


def test_revision_changed_updates_cache(monkeypatch):
    f = _Fetcher([_pool_payload(revision=7), _pool_payload(revision=9,
                                                            models=("m-a",))])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    refresh_if_due(max_age=0)
    snap = refresh_if_due(max_age=0)
    assert snap is not None and snap["revision"] == 9
    assert snap["allowed"] == {"m-a"}


def test_check_rejects_out_of_pool(monkeypatch):
    f = _Fetcher([_pool_payload()])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    allowed, msg = check_model_allowed("m-evil")
    assert not allowed
    assert "MODEL_NOT_ALLOWED" in msg


def test_check_allows_in_pool_and_empty(monkeypatch):
    f = _Fetcher([_pool_payload()])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    assert check_model_allowed("m-a") == (True, "")
    assert check_model_allowed("") == (True, "")  # 空 model 不干预


def test_unreachable_falls_back_to_cache(monkeypatch):
    f = _Fetcher([_pool_payload(),
                  urllib.error.URLError("boom"),
                  urllib.error.URLError("boom")])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    assert check_model_allowed("m-b") == (True, "")
    # 账本不可达 → 用最后缓存，池内仍放行、池外仍拒
    allowed, msg = check_model_allowed("m-b")
    assert allowed
    allowed, msg = check_model_allowed("m-x")
    assert not allowed
    assert pool_models() is not None


def test_unreachable_no_cache_lenient_allow(monkeypatch):
    # tighten-later：无缓存且账本不可达 → 放行（过渡期宽松）
    f = _Fetcher([urllib.error.URLError("boom")])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    assert check_model_allowed("anything") == (True, "")
    assert pool_models() is None


def test_no_ledger_configured_silent_allow(monkeypatch):
    monkeypatch.setattr(model_pool_cache, "ledger_url", lambda: "")
    assert check_model_allowed("anything") == (True, "")
    assert pool_models() is None


def test_report_capabilities_posts_declared(monkeypatch):
    f = _Fetcher([{"ok": True, "runner_id": "deck-kimi", "recorded": 1}])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    monkeypatch.setattr(model_pool_cache, "declared_models",
                        lambda: [{"model_id": "m-a", "available": True,
                                  "source": "declared"}])
    monkeypatch.setattr(model_pool_cache.ledger_token,
                        "get_ledger_token_manager",
                        lambda: type("M", (), {"route": "deck-kimi", "ledger_headers": lambda self: {}})())
    assert report_capabilities() is True
    method, url, body = f.calls[0]
    assert method == "POST"
    assert "/api/v1/runners/deck-kimi/model-capabilities" in url
    assert body["models"][0]["source"] == "declared"
    assert model_pool_cache.capability_report_due() is False


def test_report_capabilities_failure_returns_false(monkeypatch):
    f = _Fetcher([urllib.error.URLError("boom")])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    monkeypatch.setattr(model_pool_cache, "declared_models",
                        lambda: [{"model_id": "m-a", "available": True,
                                  "source": "declared"}])
    monkeypatch.setattr(model_pool_cache.ledger_token,
                        "get_ledger_token_manager",
                        lambda: type("M", (), {"route": "deck-kimi", "ledger_headers": lambda self: {}})())
    assert report_capabilities() is False


def test_models_endpoint_merges_pool_and_native(monkeypatch):
    """ALLOWLIST：池 allow 集置顶标 policy_mode；CLI 原生项仅在 allow 集内并入。"""
    import asyncio
    from bridge import api_misc
    monkeypatch.setattr(model_pool_cache, "pool_policy",
                        lambda: {"policy_mode": "ALLOWLIST",
                                 "policy_version": "v9",
                                 "allowed": ["m-a"], "denied": []})
    monkeypatch.setattr(api_misc, "_cli_native_models",
                        lambda: [{"provider": "kimi", "model": "m-a",
                                  "display_name": "甲", "max_context_size": 1},
                                 {"provider": "kimi", "model": "m-out",
                                  "display_name": "池外", "max_context_size": 1}])
    monkeypatch.setattr(api_misc.backend, "is_codex", lambda: False)
    resp = asyncio.run(api_misc.list_models())
    items = resp["data"]["items"]
    # 池外 CLI 项不并入；池内项标 policy_mode=ALLOWLIST
    assert [i["model"] for i in items] == ["m-a"]
    assert items[0]["policy_mode"] == "ALLOWLIST"
    assert items[0]["pool"] == "allow"
    assert resp["data"]["policy_version"] == "v9"


def test_models_endpoint_falls_back_when_pool_unreachable(monkeypatch):
    """池不可得（未配置/不可达）→ 纯 CLI 原生清单（v1.5.1 前现状）。"""
    import asyncio
    from bridge import api_misc, model_pool_cache
    monkeypatch.setattr(model_pool_cache, "pool_policy", lambda: None)
    monkeypatch.setattr(api_misc, "_settings_env", lambda: {})
    monkeypatch.setattr(api_misc.jsonl_store, "context_limit", lambda: 200000)
    monkeypatch.setattr(api_misc.backend, "is_codex", lambda: False)
    monkeypatch.delenv("CLAUDE_BRIDGE_MAIN_MODEL", raising=False)
    resp = asyncio.run(api_misc.list_models())
    assert resp["code"] == 0
    assert isinstance(resp["data"]["items"], list)
    assert "policy_mode" not in resp["data"]


def test_models_endpoint_open_empty_pool_prefers_native(monkeypatch):
    """空池/OPEN 未配置：以 CLI 原生清单为主，policy_mode=OPEN 标注。"""
    import asyncio
    from bridge import api_misc, model_pool_cache
    monkeypatch.setattr(model_pool_cache, "pool_policy",
                        lambda: {"policy_mode": "OPEN",
                                 "policy_version": "v1",
                                 "allowed": [], "denied": []})
    monkeypatch.setattr(api_misc, "_cli_native_models",
                        lambda: [{"provider": "kimi", "model": "m-x",
                                  "display_name": "x", "max_context_size": 1}])
    monkeypatch.setattr(api_misc.backend, "is_codex", lambda: False)
    resp = asyncio.run(api_misc.list_models())
    items = resp["data"]["items"]
    assert [i["model"] for i in items] == ["m-x"]
    assert items[0]["pool"] == "cli_native"
    assert items[0]["policy_mode"] == "OPEN"
    assert resp["data"]["policy_mode"] == "OPEN"


def test_models_endpoint_open_excludes_denied(monkeypatch):
    """OPEN 有 grants：Deny 项不下发（app 无可选项），其余 CLI 项并入。"""
    import asyncio
    from bridge import api_misc, model_pool_cache
    monkeypatch.setattr(model_pool_cache, "pool_policy",
                        lambda: {"policy_mode": "OPEN",
                                 "policy_version": "v2",
                                 "allowed": [], "denied": ["m-bad"]})
    monkeypatch.setattr(api_misc, "_cli_native_models",
                        lambda: [{"provider": "kimi", "model": "m-ok",
                                  "display_name": "ok", "max_context_size": 1},
                                 {"provider": "kimi", "model": "m-bad",
                                  "display_name": "bad", "max_context_size": 1}])
    monkeypatch.setattr(api_misc.backend, "is_codex", lambda: False)
    resp = asyncio.run(api_misc.list_models())
    assert [i["model"] for i in resp["data"]["items"]] == ["m-ok"]


def test_model_gate_rejects_out_of_pool(monkeypatch):
    import asyncio
    from bridge import api_sessions, model_pool_cache
    monkeypatch.setattr(model_pool_cache, "check_model_allowed",
                        lambda m: (False, "MODEL_NOT_ALLOWED: m-evil"))
    resp = asyncio.run(api_sessions._model_gate("m-evil"))
    assert resp.status_code == 400
    body = json.loads(resp.body)
    assert body["code"] == 40001
    assert "MODEL_NOT_ALLOWED" in body["msg"]


def test_model_gate_passes_empty_and_allowed(monkeypatch):
    import asyncio
    from bridge import api_sessions, model_pool_cache
    monkeypatch.setattr(model_pool_cache, "check_model_allowed",
                        lambda m: (True, ""))
    assert asyncio.run(api_sessions._model_gate("")) is None
    assert asyncio.run(api_sessions._model_gate("m-a")) is None


# ---------- v1.6.0：三态校验 / Deny 优先 / policy_version 即刷新 ----------

def test_open_mode_allows_any_model(monkeypatch):
    """OPEN：放行任意非 Deny 模型（即使不在 grants allow 集内）。"""
    f = _Fetcher([_pool_payload(policy_mode="OPEN", policy_version="v1",
                                 grants=[_grant("m-a"), _grant("m-b")])])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    assert check_model_allowed("m-anything") == (True, "")
    assert check_model_allowed("m-a") == (True, "")


def test_deny_wins_in_open_mode(monkeypatch):
    """Deny 优先：OPEN 下显式 Deny 仍拒，拒绝码 MODEL_DENIED。"""
    f = _Fetcher([_pool_payload(policy_mode="OPEN",
                                 grants=[_grant("m-a"),
                                         _grant("m-bad", "deny")])])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    allowed, msg = check_model_allowed("m-bad")
    assert not allowed
    assert "MODEL_DENIED" in msg
    assert check_model_allowed("m-ok") == (True, "")


def test_deny_wins_in_allowlist_mode(monkeypatch):
    """Deny 优先：ALLOWLIST 下同一模型 allow+deny 并存时 deny 生效。"""
    f = _Fetcher([_pool_payload(
        policy_mode="ALLOWLIST",
        grants=[_grant("m-a"), _grant("m-a", "deny")])])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    # 同名 allow+deny：allowed/denied 集合都含 m-a，deny 先判 → 拒
    allowed, msg = check_model_allowed("m-a")
    assert not allowed
    assert "MODEL_DENIED" in msg


def test_allowlist_rejects_out_of_set(monkeypatch):
    """ALLOWLIST：model ∉ enabled allow 集 → MODEL_NOT_ALLOWED。"""
    f = _Fetcher([_pool_payload(policy_mode="ALLOWLIST",
                                 grants=[_grant("m-a")])])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    allowed, msg = check_model_allowed("m-out")
    assert not allowed
    assert "MODEL_NOT_ALLOWED" in msg
    assert check_model_allowed("m-a") == (True, "")


def test_disabled_grant_not_counted(monkeypatch):
    """enabled=false 的 grant 既不算 allow 也不算 deny。"""
    f = _Fetcher([_pool_payload(
        policy_mode="ALLOWLIST",
        grants=[_grant("m-a"),
                _grant("m-off", "allow", enabled=False),
                _grant("m-off2", "deny", enabled=False)])])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    allowed, _ = check_model_allowed("m-off")
    assert not allowed  # disabled allow 不计 → ALLOWLIST 拒
    # disabled deny 不拦：OPEN 模式下 m-off2 放行
    f2 = _Fetcher([_pool_payload(policy_mode="OPEN",
                                  grants=[_grant("m-off2", "deny",
                                                 enabled=False)])])
    monkeypatch.setattr(model_pool_cache, "_http_json", f2)
    model_pool_cache._reset_for_test()
    assert check_model_allowed("m-off2") == (True, "")


def test_legacy_payload_synthesizes_allowlist(monkeypatch):
    """旧账本（无 policy_mode/grants）：models 列表合成 allow 集，
    按 ALLOWLIST 校验（v1.5.0 语义兼容）。"""
    f = _Fetcher([_pool_payload(models=("m-a",))])  # 无 policy 字段
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    snap = refresh_if_due(max_age=0)
    assert snap["policy_mode"] == "ALLOWLIST"
    assert snap["policy_version"] == ""
    assert check_model_allowed("m-a") == (True, "")
    allowed, msg = check_model_allowed("m-x")
    assert not allowed and "MODEL_NOT_ALLOWED" in msg


def test_policy_version_change_refreshes_within_ttl(monkeypatch):
    """version 触发刷新：TTL 窗口内 policy_version 变化即重拉生效，
    不等 60s 周期。"""
    f = _Fetcher([
        _pool_payload(policy_mode="OPEN", policy_version="v1",
                      grants=[_grant("m-a")]),
        # TTL 内第二次校验：version 变 → 立刻换 ALLOWLIST 新策略
        _pool_payload(policy_mode="ALLOWLIST", policy_version="v2",
                      grants=[_grant("m-a")]),
    ])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    assert check_model_allowed("m-anything") == (True, "")   # OPEN
    # 不人为过期（max_age 默认 60s）：version v1→v2 即刷新为 ALLOWLIST
    allowed, msg = check_model_allowed("m-anything")
    assert not allowed and "MODEL_NOT_ALLOWED" in msg
    assert check_model_allowed("m-a") == (True, "")


def test_same_version_within_ttl_keeps_cache(monkeypatch):
    """version 未变：TTL 内沿用缓存，不整池重建。"""
    f = _Fetcher([
        _pool_payload(policy_mode="ALLOWLIST", policy_version="v1",
                      grants=[_grant("m-a")]),
        _pool_payload(policy_mode="ALLOWLIST", policy_version="v1",
                      grants=[_grant("m-a")]),
    ])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    assert check_model_allowed("m-a") == (True, "")
    assert check_model_allowed("m-a") == (True, "")
    assert len(f.calls) == 2  # 第二次仅 cheap 对账


def test_grant_change_same_policy_version_refreshes(monkeypatch):
    """2026-12-24 实证：新增/撤销授权只改 revision，不改 policy_version。

    TTL 窗口内后台新授模型后，桥必须立刻拿到新 allow 集，否则一直报
    MODEL_NOT_ALLOWED 直到进程重启（owner 遇 deepseek-aideepseek-v4.1-
    flash-1214 被拒即此因）。"""
    f = _Fetcher([
        _pool_payload(revision=100, policy_mode="ALLOWLIST",
                      policy_version="3", grants=[_grant("m-a")]),
        # 同一 policy_version=3，仅 revision 前进（新授 m-new）
        _pool_payload(revision=200, policy_mode="ALLOWLIST",
                      policy_version="3", grants=[_grant("m-a"),
                                                   _grant("m-new")]),
    ])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    allowed, msg = check_model_allowed("m-new")
    assert not allowed and "MODEL_NOT_ALLOWED" in msg
    # 不人为过期：revision 变化即刷新，新授权立刻可发
    assert check_model_allowed("m-new") == (True, "")
    assert check_model_allowed("m-a") == (True, "")


def test_version_probe_failure_keeps_cache(monkeypatch):
    """TTL 内 version 对账失败：静默沿用缓存（不锁聊天）。"""
    f = _Fetcher([
        _pool_payload(policy_mode="ALLOWLIST", policy_version="v1",
                      grants=[_grant("m-a")]),
        urllib.error.URLError("boom"),
    ])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    assert check_model_allowed("m-a") == (True, "")
    assert check_model_allowed("m-a") == (True, "")  # 对账失败沿用缓存
    allowed, _ = check_model_allowed("m-x")
    assert not allowed  # 缓存的 ALLOWLIST 仍生效


def test_report_capabilities_includes_backend_field(monkeypatch):
    """能力上报 payload 带 backend 字段（各后端分别上报）。"""
    f = _Fetcher([{"ok": True}])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    monkeypatch.setattr(model_pool_cache, "declared_models",
                        lambda: [{"model_id": "m-a", "available": True,
                                  "source": "declared"}])
    monkeypatch.setattr(model_pool_cache, "backend_name", lambda: "kimi")
    monkeypatch.setattr(model_pool_cache.ledger_token,
                        "get_ledger_token_manager",
                        lambda: type("M", (), {"route": "deck-kimi", "ledger_headers": lambda self: {}})())
    assert report_capabilities() is True
    _, _, body = f.calls[0]
    assert body["backend"] == "kimi"
    assert body["models"][0]["model_id"] == "m-a"


def test_model_gate_maps_deny_code(monkeypatch):
    """_model_gate：Deny 拒绝时 msg 透传 MODEL_DENIED 给 app。"""
    import asyncio
    from bridge import api_sessions, model_pool_cache
    monkeypatch.setattr(model_pool_cache, "check_model_allowed",
                        lambda m: (False, "MODEL_DENIED: m-bad"))
    resp = asyncio.run(api_sessions._model_gate("m-bad"))
    assert resp.status_code == 400
    body = json.loads(resp.body)
    assert body["code"] == 40001
    assert "MODEL_DENIED" in body["msg"]


# ---------- 2026-12-01：declared_models 按后端分派 / 失败日志限流 ----------

def test_declared_models_kimi_reads_native_config(monkeypatch, tmp_path):
    """kimi 后端：declared = native config.toml [models] 键全量，
    键名原样（含 kimi-code/ 前缀，CLI 原生字符串）。"""
    import bridge.backend as backend_mod
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'default_model = "kimi-code/kimi-for-coding"\n'
        "\n"
        "[models]\n"
        '"kimi-code/kimi-for-coding" = { provider = "kimi-code" }\n'
        '"kimi-code/k3" = { provider = "kimi-code" }\n'
        '"kimi-code/k2-thinking" = { provider = "kimi-code" }\n'
        '"custom/local-llm" = { provider = "local" }\n',
        encoding="utf-8")
    monkeypatch.setattr(backend_mod, "is_codex", lambda: False)
    monkeypatch.setattr(backend_mod, "is_kimi", lambda: True)
    monkeypatch.setenv("KIMI_CODE_CONFIG", str(cfg))
    items = model_pool_cache.declared_models()
    assert [i["model_id"] for i in items] == [
        "kimi-code/kimi-for-coding", "kimi-code/k3",
        "kimi-code/k2-thinking", "custom/local-llm"]
    assert all(i["source"] == "declared" and i["available"] for i in items)


def test_declared_models_kimi_missing_config_warns_not_crash(
        monkeypatch, tmp_path, caplog):
    """kimi 后端：native config 缺失 → 空清单 + 告警，不崩。"""
    import logging
    import bridge.backend as backend_mod
    monkeypatch.setattr(backend_mod, "is_codex", lambda: False)
    monkeypatch.setattr(backend_mod, "is_kimi", lambda: True)
    monkeypatch.setenv("KIMI_CODE_CONFIG",
                       str(tmp_path / "no-such-config.toml"))
    with caplog.at_level(logging.WARNING, logger="uvicorn"):
        items = model_pool_cache.declared_models()
    assert items == []
    assert any("kimi declared 清单为空" in r.message for r in caplog.records)


def test_declared_models_kimi_unparseable_config_warns_not_crash(
        monkeypatch, tmp_path, caplog):
    """kimi 后端：native config 解析失败 → 空清单 + 告警，不崩。"""
    import logging
    import bridge.backend as backend_mod
    cfg = tmp_path / "config.toml"
    cfg.write_text("not [valid toml ===", encoding="utf-8")
    monkeypatch.setattr(backend_mod, "is_codex", lambda: False)
    monkeypatch.setattr(backend_mod, "is_kimi", lambda: True)
    monkeypatch.setenv("KIMI_CODE_CONFIG", str(cfg))
    with caplog.at_level(logging.WARNING, logger="uvicorn"):
        items = model_pool_cache.declared_models()
    assert items == []
    assert any("kimi declared 清单为空" in r.message for r in caplog.records)


def test_declared_models_claude_empty_warns(monkeypatch, tmp_path, caplog):
    """claude 后端：settings env 无 ANTHROPIC_MODEL* 且未设
    CLAUDE_BRIDGE_MAIN_MODEL → 空清单 + 显式告警（不静默）。"""
    import logging
    import bridge.backend as backend_mod
    import bridge.config as bridge_config
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"env": {}}), encoding="utf-8")
    monkeypatch.setattr(bridge_config, "CLAUDE_SETTINGS", settings)
    monkeypatch.setattr(backend_mod, "is_codex", lambda: False)
    monkeypatch.setattr(backend_mod, "is_kimi", lambda: False)
    monkeypatch.delenv("CLAUDE_BRIDGE_MAIN_MODEL", raising=False)
    with caplog.at_level(logging.WARNING, logger="uvicorn"):
        items = model_pool_cache.declared_models()
    assert items == []
    assert any("能力上报清单为空" in r.message for r in caplog.records)


def test_declared_models_claude_env_restored_no_warning(
        monkeypatch, tmp_path, caplog):
    """claude 后端：settings env 有 ANTHROPIC_MODEL* → 正常还原、无空清单告警。"""
    import logging
    import bridge.backend as backend_mod
    import bridge.config as bridge_config
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps(
        {"env": {"ANTHROPIC_MODEL": "claude-sonnet-4-6",
                 "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-4-6"}}),
        encoding="utf-8")
    monkeypatch.setattr(bridge_config, "CLAUDE_SETTINGS", settings)
    monkeypatch.setattr(backend_mod, "is_codex", lambda: False)
    monkeypatch.setattr(backend_mod, "is_kimi", lambda: False)
    monkeypatch.delenv("CLAUDE_BRIDGE_MAIN_MODEL", raising=False)
    with caplog.at_level(logging.WARNING, logger="uvicorn"):
        items = model_pool_cache.declared_models()
    assert [i["model_id"] for i in items] == [
        "claude-sonnet-4-6", "claude-opus-4-6"]
    assert not any("能力上报清单为空" in r.message for r in caplog.records)


def test_declared_models_codex_regression(monkeypatch):
    """codex 后端：走 async list_models（回归，不受分派改动影响）。"""
    import bridge.backend as backend_mod
    async def _fake_list_models():
        return [{"provider": "freellmapi", "model": "auto:codex",
                 "display_name": "auto:codex", "max_context_size": 1}]
    monkeypatch.setattr(backend_mod, "is_codex", lambda: True)
    monkeypatch.setattr(backend_mod, "list_models", _fake_list_models)
    items = model_pool_cache.declared_models()
    assert [i["model_id"] for i in items] == ["auto:codex"]


def test_capability_failure_log_throttled(monkeypatch, caplog):
    """上报失败日志限流：前 N 次逐条打，之后每小时至多一条（带抑制计数）。"""
    import logging
    f = _Fetcher([urllib.error.URLError("boom")])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    monkeypatch.setattr(model_pool_cache, "declared_models",
                        lambda: [{"model_id": "m-a", "available": True,
                                  "source": "declared"}])
    monkeypatch.setattr(model_pool_cache.ledger_token,
                        "get_ledger_token_manager",
                        lambda: type("M", (), {"route": "deck-kimi", "ledger_headers": lambda self: {}})())
    # 受控时钟：前 N 次逐条打，窗口内后续失败被抑制
    clock = [1_000.0]
    monkeypatch.setattr(model_pool_cache.time, "time", lambda: clock[0])
    with caplog.at_level(logging.WARNING, logger="uvicorn"):
        for _ in range(model_pool_cache.CAPABILITY_FAILURE_LOG_FIRST + 3):
            assert report_capabilities() is False
    failures = [r for r in caplog.records if "能力上报失败" in r.message]
    assert len(failures) == model_pool_cache.CAPABILITY_FAILURE_LOG_FIRST
    # 时钟推进超过限流窗口 → 再打一条，并带抑制计数
    clock[0] += model_pool_cache.CAPABILITY_FAILURE_LOG_INTERVAL + 1
    with caplog.at_level(logging.WARNING, logger="uvicorn"):
        assert report_capabilities() is False
    failures = [r for r in caplog.records if "能力上报失败" in r.message]
    assert len(failures) == model_pool_cache.CAPABILITY_FAILURE_LOG_FIRST + 1
    assert "已抑制" in failures[-1].message


def test_capability_failure_count_resets_on_success(monkeypatch):
    """上报成功后连续失败计数归零（恢复后再次失败重新逐条打）。"""
    f = _Fetcher([urllib.error.URLError("boom"), {"ok": True}])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    monkeypatch.setattr(model_pool_cache, "declared_models",
                        lambda: [{"model_id": "m-a", "available": True,
                                  "source": "declared"}])
    monkeypatch.setattr(model_pool_cache.ledger_token,
                        "get_ledger_token_manager",
                        lambda: type("M", (), {"route": "deck-kimi", "ledger_headers": lambda self: {}})())
    assert report_capabilities() is False
    assert model_pool_cache._CAPABILITY_FAILURES == 1
    assert report_capabilities() is True
    assert model_pool_cache._CAPABILITY_FAILURES == 0


# ---------- 账本 grants[] 真实形态：只有 model_key（2026-12-12 实证） ----------

def test_grants_with_model_key_only_are_parsed(monkeypatch):
    """账本 /model-pool 的 grants[] 下发 {realm_id, model_key, decision,
    enabled}，没有 model_id。桥侧此前只读 model_id/model → 每行丢弃 →
    ALLOWLIST 读到空 allow 集 → 池内已授权模型全被判 MODEL_NOT_ALLOWED
    （客户端表现为「模型池里没有 Auto Kimi」）。

    回归锚点：model_key 去 backend 前缀得到裸 model_id。"""
    payload = _pool_payload(
        models=("unwalled/auto:kimi", "kimi-code/kimi-for-coding"),
        policy_mode="ALLOWLIST", policy_version="3",
        grants=[
            {"realm_id": "r", "model_key": "kimi:unwalled/auto:kimi",
             "decision": "allow", "enabled": True},
            {"realm_id": "r", "model_key": "kimi:kimi-code/kimi-for-coding",
             "decision": "allow", "enabled": True},
        ])
    f = _Fetcher([payload])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    monkeypatch.setattr(model_pool_cache, "backend_name", lambda: "kimi")
    snap = refresh_if_due(max_age=0)
    assert snap["allowed"] == {"unwalled/auto:kimi",
                               "kimi-code/kimi-for-coding"}
    assert check_model_allowed("unwalled/auto:kimi") == (True, "")
    assert check_model_allowed("kimi-code/kimi-for-coding") == (True, "")


def test_grants_model_key_deny_is_honored(monkeypatch):
    """model_key 形态的 deny 同样生效（不能只修 allow 半边）。"""
    payload = _pool_payload(
        models=("m-a", "m-bad"), policy_mode="ALLOWLIST",
        grants=[
            {"model_key": "kimi:m-a", "decision": "allow", "enabled": True},
            {"model_key": "kimi:m-bad", "decision": "deny", "enabled": True},
        ])
    f = _Fetcher([payload])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    monkeypatch.setattr(model_pool_cache, "backend_name", lambda: "kimi")
    allowed, msg = check_model_allowed("m-bad")
    assert not allowed and "MODEL_DENIED" in msg
    assert check_model_allowed("m-a") == (True, "")


def test_grant_model_id_field_still_wins(monkeypatch):
    """兼容旧格式：model_id/model 字段存在时优先，不被 model_key 覆盖。"""
    mid = model_pool_cache._grant_model_id(
        {"model_id": "explicit", "model_key": "kimi:from-key"})
    assert mid == "explicit"
    assert model_pool_cache._grant_model_id({"model_key": "kimi:x:y"}) == "x:y"


# ---------- 按桥后端过滤（2026-12-12 实证：mac:kimi 下拉冒出 claude 别名） ----------

def test_pool_entries_filtered_by_bridge_backend(monkeypatch):
    """账本 /model-pool 是 realm 全量视图（kimi/claude/codex 混发）。桥若
    不过滤，mac:kimi 的下拉会出现 claude 的 auto:cc-main（选中 502），
    同名模型还会因别的后端授权而误放行。"""
    payload = {
        "revision": 1, "policy_mode": "ALLOWLIST", "policy_version": "3",
        "models": [
            {"model_id": "kimi-code/k3.1-pro", "backend": "kimi"},
            {"model_id": "auto:cc-main", "backend": "claude"},
            {"model_id": "glm-5.3-flash", "backend": "codex"},
        ],
        "grants": [
            {"model_key": "kimi:kimi-code/k3.1-pro", "decision": "allow",
             "enabled": True},
            {"model_key": "claude:auto:cc-main", "decision": "allow",
             "enabled": True},
            {"model_key": "codex:glm-5.3-flash", "decision": "allow",
             "enabled": True},
        ],
    }
    f = _Fetcher([payload])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    monkeypatch.setattr(model_pool_cache, "backend_name", lambda: "kimi")
    snap = refresh_if_due(max_age=0)
    assert [m["model_id"] for m in snap["models"]] == ["kimi-code/k3.1-pro"]
    assert snap["allowed"] == {"kimi-code/k3.1-pro"}
    # 别的后端的模型即使同名也不能凭对方授权放行
    assert check_model_allowed("auto:cc-main")[0] is False


def test_filter_keeps_legacy_entries_without_backend(monkeypatch):
    """旧账本条目无 backend 字段：保留（宽松兼容，不因升级静默清空）。"""
    payload = {
        "revision": 1, "policy_mode": "ALLOWLIST",
        "models": [{"model_id": "m-legacy"}],
        "grants": [{"model_id": "m-legacy", "decision": "allow"}],
    }
    f = _Fetcher([payload])
    monkeypatch.setattr(model_pool_cache, "_http_json", f)
    monkeypatch.setattr(model_pool_cache, "backend_name", lambda: "kimi")
    snap = refresh_if_due(max_age=0)
    assert [m["model_id"] for m in snap["models"]] == ["m-legacy"]
    assert snap["allowed"] == {"m-legacy"}


def test_models_endpoint_uses_catalog_display_name(monkeypatch):
    """池条目展示名取 catalog.display_name（人工别名，如「Auto Kimi」）；
    此前一律用模型名，账本里配好的别名到不了客户端下拉。"""
    monkeypatch.setattr(api_misc, "jsonl_store",
                        type("S", (), {"context_limit": staticmethod(lambda: 1)}))
    monkeypatch.setattr(model_pool_cache, "pool_policy",
                        lambda: {"policy_mode": "ALLOWLIST",
                                 "policy_version": "3",
                                 "allowed": ["unwalled/auto:kimi"],
                                 "denied": [],
                                 "models": [{"model_id": "unwalled/auto:kimi",
                                             "display_name": "Auto Kimi"}]})
    monkeypatch.setattr(api_misc, "_cli_native_models", lambda: [])
    resp = asyncio.run(api_misc.list_models())
    item = resp["data"]["items"][0]
    assert item["model"] == "unwalled/auto:kimi"
    assert item["display_name"] == "Auto Kimi"


def test_models_endpoint_display_name_falls_back_to_model(monkeypatch):
    """catalog display_name 为空 → 回落模型名（旧账本行为不变）。"""
    monkeypatch.setattr(api_misc, "jsonl_store",
                        type("S", (), {"context_limit": staticmethod(lambda: 1)}))
    monkeypatch.setattr(model_pool_cache, "pool_policy",
                        lambda: {"policy_mode": "ALLOWLIST",
                                 "policy_version": "3",
                                 "allowed": ["m-a"], "denied": [],
                                 "models": [{"model_id": "m-a",
                                             "display_name": ""}]})
    monkeypatch.setattr(api_misc, "_cli_native_models", lambda: [])
    resp = asyncio.run(api_misc.list_models())
    assert resp["data"]["items"][0]["display_name"] == "m-a"
