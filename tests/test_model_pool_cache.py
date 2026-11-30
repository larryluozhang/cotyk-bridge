"""pool-ledger 桥侧：池缓存 revision 比对 / MODEL_NOT_ALLOWED 校验 /
账本不可达回落（宽容过渡）/ runner 能力上报 / /models 优先池。"""
from __future__ import annotations

import json
import urllib.error

import pytest

from bridge import model_pool_cache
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


def _pool_payload(revision=1, models=("m-a", "m-b"), default="m-a"):
    return {"revision": revision,
            "realm_id": "default",
            "default_model": default,
            "backend": "kimi",
            "models": [{"model_id": m, "display_name": m, "cost_tier": 1}
                       for m in models]}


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
            item = getattr(self, "_last_exc", None)
            if item is None:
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


def test_models_endpoint_prefers_pool(monkeypatch):
    import asyncio
    from bridge import api_misc
    monkeypatch.setattr(model_pool_cache, "pool_models",
                        lambda: [{"model_id": "m-a", "display_name": "甲"}])
    resp = asyncio.get_event_loop().run_until_complete(api_misc.list_models()) \
        if False else asyncio.run(api_misc.list_models())
    items = resp["data"]["items"]
    assert [i["model"] for i in items] == ["m-a"]
    assert items[0]["display_name"] == "甲"


def test_models_endpoint_falls_back_when_pool_unreachable(monkeypatch):
    import asyncio
    from bridge import api_misc, model_pool_cache
    monkeypatch.setattr(model_pool_cache, "pool_models", lambda: None)
    monkeypatch.setattr(api_misc, "_settings_env", lambda: {})
    monkeypatch.setattr(api_misc.jsonl_store, "context_limit", lambda: 200000)
    monkeypatch.delenv("CLAUDE_BRIDGE_MAIN_MODEL", raising=False)
    resp = asyncio.run(api_misc.list_models())
    assert resp["code"] == 0
    assert isinstance(resp["data"]["items"], list)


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
