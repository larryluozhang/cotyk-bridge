"""FIX-SUBAGENT-TURNS（v1.7.11）：

1. 真实 kimi_cli.wire.types.SubagentEvent（kimi-agent-sdk 0.0.6 同构 pydantic
   模型，含无 type 的裸 payload field_serializer）→ started + event + finished。
2. GET /sessions/{sid}/agents/{agent_id}/turns 读取 subagents/<aid>/wire.jsonl
   （native wire 协议帧 + context.jsonl 回退）→ 含 user/assistant/tool 的 turns，
   主会话历史不被污染。
3. agent_id 路径穿越拒绝（400/404），不读目录外文件。
4. 不存在的 agent_id → code=40404。
5. /agents/main/turns 回归：与改动前一致。
6. native 会话代理分支（mock kimi_native_proxy.list_agent_turns）。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import api_interactions, api_sessions, backend, kimi_native_proxy
from bridge import session_meta
from bridge.claude_subagents import SubagentOpsTracker
from bridge import kimi_sdk_backend as ksb
from bridge import wire_canonical
from bridge.kimi_native_proxy import NativeProxyError


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ---------- 1. 真实 SubagentEvent 模型（与 kimi-agent-sdk 0.0.6 同构） ----------

def _load_real_wire_types():
    """优先用 ~/.venvs/kimi-sdk 内真实 kimi_cli.wire.types；缺失时用与
    0.0.6 源码逐字同构的 pydantic 模型（含 field_serializer 裸 payload）。"""
    sdk_types = Path.home() / ".venvs/kimi-sdk/lib/python3.12/site-packages/kimi_cli/wire/types.py"
    if sdk_types.is_file() and sys.version_info >= (3, 12):
        spec = importlib.util.spec_from_file_location("_real_kimi_wire_types", sdk_types)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        return mod
    return None


def _build_wire_types():
    real = _load_real_wire_types()
    if real is not None:
        return real
    # 桥 venv（py3.11）无 kimi_cli：用 pydantic v2 复刻 0.0.6 SubagentEvent
    # 的 field_serializer（model_dump 输出无 type 的裸 payload）。
    from pydantic import BaseModel, ConfigDict, field_serializer

    class _StatusUpdate(BaseModel):
        model_config = ConfigDict(extra="allow")
        context_usage: float | None = None
        context_tokens: int | None = None
        max_context_tokens: int | None = None
        token_usage: dict | None = None

    _StatusUpdate.__name__ = "StatusUpdate"

    class _TurnEnd(BaseModel):
        pass

    _TurnEnd.__name__ = "TurnEnd"

    class _TextPart(BaseModel):
        text: str

    _TextPart.__name__ = "TextPart"

    class _SubagentEvent(BaseModel):
        parent_tool_call_id: str | None = None
        agent_id: str | None = None
        subagent_type: str | None = None
        event: object

        @field_serializer("event", when_used="json")
        def _ser(self, ev):
            if hasattr(ev, "model_dump"):
                return ev.model_dump()
            return {}

    _SubagentEvent.__name__ = "SubagentEvent"
    return SimpleNamespace(SubagentEvent=_SubagentEvent, StatusUpdate=_StatusUpdate,
                           TurnEnd=_TurnEnd, TextPart=_TextPart)


WT = _build_wire_types()


def test_real_subagent_status_update_and_turn_end():
    agg = ksb._MessageAggregator(SimpleNamespace(session_id="session_s-sub"))
    ev1 = WT.SubagentEvent(
        agent_id="ab6a79f00", subagent_type="explore", parent_tool_call_id="tc1",
        event=WT.StatusUpdate(
            context_usage=12.5, context_tokens=131072, max_context_tokens=262144,
            token_usage={"input_other": 100, "output": 20,
                         "input_cache_read": 5, "input_cache_creation": 0}))
    # 确认复现前提：dump 出的裸 payload 确实没有 type 字段
    assert "type" not in ev1.model_dump()["event"]

    ops1 = agg.feed(ev1)
    kinds1 = [o["op"] for o in ops1 if o["op"].startswith("subagent.")]
    assert kinds1 == ["subagent.started", "subagent.event"], ops1
    ev_ops1 = [o for o in ops1 if o["op"] == "subagent.event"]
    assert ev_ops1[0]["event_type"] == "StatusUpdate"
    assert ev_ops1[0]["event"]["type"] == "StatusUpdate"
    usage = ev_ops1[0]["usage"]
    assert usage["context_tokens"] == 131072
    assert usage["max_context_tokens"] == 262144
    assert usage["context_usage"] == 12.5
    assert usage["token_usage"] == {"input": 100, "output": 20}

    ev2 = WT.SubagentEvent(
        agent_id="ab6a79f00", subagent_type="explore", parent_tool_call_id="tc1",
        event=WT.TurnEnd())
    ops2 = agg.feed(ev2)
    kinds2 = [o["op"] for o in ops2 if o["op"].startswith("subagent.")]
    assert kinds2 == ["subagent.finished"], ops2
    assert ops2[-1]["usage"]["context_tokens"] == 131072
    assert ops2[-1]["agent_id"] == "ab6a79f00"
    # finished 后 flush_subagents 不重复发
    assert agg.flush_subagents() == []


def test_real_subagent_first_turn_end_emits_started_then_finished():
    agg = ksb._MessageAggregator(SimpleNamespace(session_id="session_s-sub"))
    ev = WT.SubagentEvent(agent_id="a_first", subagent_type="worker",
                          parent_tool_call_id="tc2", event=WT.TurnEnd())
    ops = agg.feed(ev)
    kinds = [o["op"] for o in ops if o["op"].startswith("subagent.")]
    assert kinds == ["subagent.started", "subagent.finished"]
    assert agg.flush_subagents() == []


def test_subagent_ops_tracker_model_propagates_and_defaults_empty():
    tracker = SubagentOpsTracker()
    ops = tracker.ensure_started("a_model", "worker", "p1", model="test/model-x")
    assert ops[0]["model"] == "test/model-x"
    ev = tracker.event("a_model", "text", {"text": "hi"}, "worker", "p1",
                       model="test/model-x")
    assert ev[0]["model"] == "test/model-x"
    fin = tracker.finish("a_model", "worker", "p1")
    assert fin[0]["model"] == "test/model-x"

    tracker2 = SubagentOpsTracker()
    ops2 = tracker2.ensure_started("a_no_model")
    assert ops2[0]["model"] == ""
    ev2 = tracker2.event("a_no_model", "text", {"text": "hi"})
    assert ev2[0]["model"] == ""
    fin2 = tracker2.finish("a_no_model")
    assert fin2[0]["model"] == ""


def test_subagents_rest_list_with_model(tmp_path, monkeypatch):
    sessions_root = tmp_path / "sessions"
    sdir = sessions_root / "wd_hash" / "session_s-subagents"
    agents_dir = sdir / "agents" / "a1"
    agents_dir.mkdir(parents=True)
    (agents_dir / "state.json").write_text("{}", encoding="utf-8")
    (agents_dir / "wire.jsonl").write_text(
        json.dumps({"type": "metadata", "model": "test/model-x"}) + "\n", encoding="utf-8")
    monkeypatch.setattr(ksb, "_sdk_sessions_root", lambda: sessions_root)
    monkeypatch.setattr(wire_canonical, "SESSIONS_ROOT", sessions_root)
    from bridge import session_meta
    old_meta_dir = session_meta.SESSIONS_META_DIR
    session_meta.SESSIONS_META_DIR = tmp_path / "bridge-meta"
    session_meta.SESSIONS_META_DIR.mkdir(parents=True, exist_ok=True)
    try:
        session_meta.update("session_s-subagents", backend="kimi",
                            origin="bridge_owned", driver="kimi-sdk-legacy")
        app = FastAPI()
        app.include_router(api_sessions.router)
        client = TestClient(app)
        resp = client.get("/api/v1/sessions/session_s-subagents/subagents")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["code"] == 0, body
        items = body["data"]["subagents"]
        assert isinstance(items, list)
        assert any(it["agent_id"] == "a1" and it["model"] == "test/model-x" for it in items)
        for it in items:
            assert set(it.keys()) == {"agent_id", "subagent_type", "description",
                                      "model", "model_source", "status", "usage"}
    finally:
        session_meta.SESSIONS_META_DIR = old_meta_dir


def test_subagents_rest_empty_for_no_subagents(tmp_path, monkeypatch):
    sessions_root = tmp_path / "sessions"
    sdir = sessions_root / "wd_hash" / "session_s-no-sub"
    (sdir / "agents" / "main").mkdir(parents=True)
    (sdir / "agents" / "main" / "wire.jsonl").write_text("", encoding="utf-8")
    monkeypatch.setattr(ksb, "_sdk_sessions_root", lambda: sessions_root)
    monkeypatch.setattr(wire_canonical, "SESSIONS_ROOT", sessions_root)
    from bridge import session_meta
    old_meta_dir = session_meta.SESSIONS_META_DIR
    session_meta.SESSIONS_META_DIR = tmp_path / "bridge-meta"
    session_meta.SESSIONS_META_DIR.mkdir(parents=True, exist_ok=True)
    try:
        session_meta.update("session_s-no-sub", backend="kimi",
                            origin="bridge_owned", driver="kimi-sdk-legacy")
        app = FastAPI()
        app.include_router(api_sessions.router)
        client = TestClient(app)
        resp = client.get("/api/v1/sessions/session_s-no-sub/subagents")
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["subagents"] == []
    finally:
        session_meta.SESSIONS_META_DIR = old_meta_dir


def _priority_model_sdir(tmp_path: Path, session_id: str) -> Path:
    sdir = tmp_path / "sdk-sessions" / "wd_hash" / session_id
    subs = sdir / "subagents"
    subs.mkdir(parents=True)
    specs = {
        "a_override_eff": {"effective_model": "prov/model-eff",
                           "model_override": "prov/model-ovr"},
        "a_override_only": {"effective_model": None,
                            "model_override": "prov/model-only-ovr"},
        "a_parent": {"effective_model": None, "model_override": None},
        "a_top": {"effective_model": "prov/from-spec", "model_override": None},
        "a_unknown": {"effective_model": None, "model_override": None},
    }
    top_models = {"a_top": "prov/from-top"}
    for aid, launch_spec in specs.items():
        adir = subs / aid
        adir.mkdir()
        (adir / "wire.jsonl").write_text(
            _wire_line(1796600000.0, "TurnBegin", {"user_input": aid}) + "\n"
            + _wire_line(1796600001.0, "TurnEnd", {}), encoding="utf-8")
        (adir / "meta.json").write_text(json.dumps({
            "agent_id": aid, "subagent_type": "explore",
            "status": "idle", "description": aid,
            "model": top_models.get(aid, ""), "launch_spec": launch_spec,
        }), encoding="utf-8")
    return sdir


def _priority_model_app(monkeypatch, sdir: Path, parent_model="parent/model-default",
                        parent_last_model="parent/model-old"):
    monkeypatch.setattr(
        session_meta, "get",
        lambda sid: {"model": parent_model,
                     "last_model": parent_last_model,
                     "origin": "bridge_owned", "backend": "kimi",
                     "driver": "kimi-sdk-legacy"})
    monkeypatch.setattr(session_meta, "exists", lambda sid: True)
    registry = SimpleNamespace(sessions={}, get=lambda sid: None)
    monkeypatch.setattr(backend, "registry", lambda: registry)
    app = FastAPI()
    app.include_router(api_sessions.router)
    app.include_router(api_interactions.router)
    return TestClient(app, base_url="http://127.0.0.1")


def test_subagent_model_priority_launch_spec_and_parent(tmp_path, monkeypatch):
    session_id = "session_s-priority"
    sdir = _priority_model_sdir(tmp_path, session_id)
    monkeypatch.setattr(ksb, "find_sdk_session_dir", lambda sid: sdir)
    client = _priority_model_app(monkeypatch, sdir)

    body = client.get(f"/api/v1/sessions/{session_id}/subagents").json()
    assert body["code"] == 0, body
    items = {it["agent_id"]: it for it in body["data"]["subagents"]}
    assert items["a_override_eff"]["model"] == "prov/model-eff"
    assert items["a_override_eff"]["model_source"] == "override"
    assert items["a_override_only"]["model"] == "prov/model-only-ovr"
    assert items["a_override_only"]["model_source"] == "override"
    assert items["a_top"]["model"] == "prov/from-spec"
    assert items["a_top"]["model_source"] == "override"
    assert items["a_parent"]["model"] == "parent/model-default"
    assert items["a_parent"]["model_source"] == "parent"

    turns = client.get(
        f"/api/v1/sessions/{session_id}/agents/a_parent/turns?page_size=1")
    assert turns.status_code == 200, turns.text
    data = turns.json()["data"]
    assert data["meta"]["model"] == "parent/model-default"
    assert data["meta"]["model_source"] == "parent"


def test_subagent_model_unknown_parent_returns_empty(tmp_path, monkeypatch):
    session_id = "session_s-unknown-parent"
    sdir = _priority_model_sdir(tmp_path, session_id)
    monkeypatch.setattr(ksb, "find_sdk_session_dir", lambda sid: sdir)
    client = _priority_model_app(monkeypatch, sdir, parent_model="",
                                 parent_last_model="")

    body = client.get(f"/api/v1/sessions/{session_id}/subagents").json()
    assert body["code"] == 0, body
    items = {it["agent_id"]: it for it in body["data"]["subagents"]}
    assert items["a_unknown"]["model"] == ""
    assert items["a_unknown"]["model_source"] == ""
    turns = client.get(
        f"/api/v1/sessions/{session_id}/agents/a_unknown/turns?page_size=1")
    assert turns.status_code == 200, turns.text
    data = turns.json()["data"]
    assert data["meta"]["model"] == ""
    assert data["meta"]["model_source"] == ""


def test_subagent_turns_meta_matches_subagents_list(tmp_path, monkeypatch):
    session_id = "session_s-meta-match"
    sdir = _priority_model_sdir(tmp_path, session_id)
    monkeypatch.setattr(ksb, "find_sdk_session_dir", lambda sid: sdir)
    client = _priority_model_app(monkeypatch, sdir)

    items = {it["agent_id"]: it for it in client.get(
        f"/api/v1/sessions/{session_id}/subagents").json()["data"]["subagents"]}
    for aid in ("a_override_eff", "a_parent"):
        resp = client.get(
            f"/api/v1/sessions/{session_id}/agents/{aid}/turns?page_size=1")
        assert resp.status_code == 200, resp.text
        meta = resp.json()["data"]["meta"]
        assert meta["model"] == items[aid]["model"]
        assert meta["model_source"] == items[aid]["model_source"]


def test_driver_get_agent_turns_meta_backfilled(tmp_path, monkeypatch):
    session_id = "session_s-driver-meta"
    sdir = _priority_model_sdir(tmp_path, session_id)
    monkeypatch.setattr(ksb, "find_sdk_session_dir", lambda sid: sdir)
    client = _priority_model_app(monkeypatch, sdir)

    called = {}
    class FakeDriver:
        async def read_subagent_turns(self, sid, aid, params):
            called["args"] = (sid, aid, params)
            return SimpleNamespace(
                http_status=200, code=0,
                data={"turns": [], "has_more": False,
                      "meta": {"model": "", "subagent_type": "explore"}})

    from bridge import driver_router
    monkeypatch.setattr(driver_router, "get_driver", lambda sid: FakeDriver())
    resp = client.get(
        f"/api/v1/sessions/{session_id}/agents/a_parent/turns?page_size=1")
    assert resp.status_code == 200, resp.text
    assert called["args"][0] == session_id
    data = resp.json()["data"]
    assert data["meta"]["model"] == "parent/model-default"
    assert data["meta"]["model_source"] == "parent"


def test_subagent_ws_lazy_model_fallback(tmp_path, monkeypatch):
    session_id = "session_s-ws-model"
    sdir = tmp_path / "sdk-sessions" / "wd_hash" / session_id
    for aid, model in (("a_ws_first", "prov/ws-first"),
                       ("a_ws_second", "prov/ws-second")):
        adir = sdir / "subagents" / aid
        adir.mkdir(parents=True)
        (adir / "meta.json").write_text(json.dumps({
            "agent_id": aid, "subagent_type": "explore",
            "launch_spec": {"effective_model": model},
        }), encoding="utf-8")
    calls = []
    def counting_find(sid):
        calls.append(sid)
        return sdir
    monkeypatch.setattr(ksb, "find_sdk_session_dir", counting_find)
    agg = ksb._MessageAggregator(SimpleNamespace(session_id=session_id))

    def _feed(aid, model, expect_started=True):
        ev = WT.SubagentEvent(
            agent_id=aid, subagent_type="explore", parent_tool_call_id="tc",
            event=WT.StatusUpdate())
        ops = agg.feed(ev)
        if expect_started:
            started = [op for op in ops if op["op"] == "subagent.started"][0]
            assert started["model"] == model
        event = [op for op in ops if op["op"] == "subagent.event"][0]
        assert event["model"] == model
        return event

    _feed("a_ws_first", "prov/ws-first")
    first_call_count = len(calls)
    assert first_call_count >= 1
    _feed("a_ws_first", "prov/ws-first", expect_started=False)
    _feed("a_ws_first", "prov/ws-first", expect_started=False)
    assert len(calls) == first_call_count
    st_first = agg._subagent_state["a_ws_first"]
    assert st_first["model"] == "prov/ws-first"
    assert st_first.get("model_resolved_tried") is True

    _feed("a_ws_second", "prov/ws-second")
    st_second = agg._subagent_state["a_ws_second"]
    assert st_second["model"] == "prov/ws-second"
    assert st_second.get("model_resolved_tried") is True


def test_subagent_ws_fallback_empty_then_event_model_wins(tmp_path, monkeypatch):
    session_id = "session_s-ws-event-model"
    sdir = tmp_path / "sdk-sessions" / "wd_hash" / session_id
    adir = sdir / "subagents" / "a_ws_empty"
    adir.mkdir(parents=True)
    (adir / "meta.json").write_text(json.dumps({
        "agent_id": "a_ws_empty", "subagent_type": "explore",
        "launch_spec": {"effective_model": None, "model_override": None},
    }), encoding="utf-8")
    calls = []
    real_find = ksb.find_sdk_session_dir
    def counting_find(sid):
        calls.append(sid)
        return real_find(sid)
    monkeypatch.setattr(ksb, "find_sdk_session_dir", counting_find)
    registry = SimpleNamespace(sessions={}, get=lambda sid: None)
    monkeypatch.setattr(backend, "registry", lambda: registry)
    monkeypatch.setattr(session_meta, "get",
                        lambda sid: {"model": "", "last_model": ""})
    agg = ksb._MessageAggregator(SimpleNamespace(session_id=session_id))
    ev = WT.SubagentEvent(
        agent_id="a_ws_empty", subagent_type="explore",
        parent_tool_call_id="tc", event=WT.StatusUpdate())
    ops1 = agg.feed(ev)
    assert [op["model"] for op in ops1 if op["op"] == "subagent.event"] == [""]
    first_call_count = len(calls)
    assert first_call_count >= 1
    assert agg._subagent_state["a_ws_empty"].get("model_resolved_tried") is True

    ev2 = WT.SubagentEvent(
        agent_id="a_ws_empty", subagent_type="explore",
        parent_tool_call_id="tc", event=WT.StatusUpdate())
    ev2.event.model = "prov/from-event"
    ops2 = agg.feed(ev2)
    assert [op["model"] for op in ops2 if op["op"] == "subagent.event"] == [
        "prov/from-event"]
    assert len(calls) == first_call_count


# ---------- 路由夹具 ----------

def _wire_line(ts: float, mtype: str, payload: dict) -> str:
    return json.dumps({"timestamp": ts, "message": {"type": mtype, "payload": payload}},
                      ensure_ascii=False)


def _sample_subagent_wire() -> str:
    lines = [
        json.dumps({"type": "metadata", "protocol_version": "1.1"}),
        _wire_line(1796600000.0, "TurnBegin", {"user_input": "只读排查子代理任务"}),
        _wire_line(1796600001.0, "StepBegin", {"n": 1}),
        _wire_line(1796600002.0, "ContentPart", {"type": "think", "think": "先查文件"}),
        _wire_line(1796600003.0, "ContentPart", {"type": "text", "text": "正在查看"}),
        _wire_line(1796600004.0, "ToolCall", {
            "type": "function", "id": "call_1",
            "function": {"name": "Shell", "arguments": '{"command": "ls"}'}}),
        _wire_line(1796600005.0, "ToolResult", {
            "tool_call_id": "call_1",
            "return_value": {"is_error": False, "output": "a.txt\nb.txt"}}),
        _wire_line(1796600006.0, "StatusUpdate", {
            "context_usage": 8.0, "context_tokens": 8000, "max_context_tokens": 100000}),
        _wire_line(1796600007.0, "TurnEnd", {}),
    ]
    return "\n".join(lines) + "\n"


@pytest.fixture
def subagent_env(tmp_path, monkeypatch):
    """构造隔离的 SDK 会话目录（含主会话 + 子代理 wire/context/meta）。"""
    sessions_root = tmp_path / "sessions"
    sdir = sessions_root / "wd_hash" / "session_s-sub"
    sdir.mkdir(parents=True)
    (sdir / "context.jsonl").write_text(
        json.dumps({"role": "user", "content": "主会话问题"}) + "\n"
        + json.dumps({"role": "assistant", "content": [{"type": "text", "text": "主会话回答"}]}) + "\n",
        encoding="utf-8")
    share_root = tmp_path / "sdk-share"
    share_root.mkdir()
    (share_root / "sessions").symlink_to(sessions_root.resolve())
    monkeypatch.setenv("KIMI_SDK_SHARE_DIR", str(share_root))
    monkeypatch.delenv("KIMI_NATIVE_SESSIONS_ROOT", raising=False)
    monkeypatch.setattr(wire_canonical, "SESSIONS_ROOT", sessions_root)
    monkeypatch.setattr(ksb, "_sdk_sessions_root", lambda: sessions_root)
    monkeypatch.setattr(backend, "is_kimi", lambda: True)
    monkeypatch.setattr(api_sessions, "is_native_session", lambda sid: False)
    # SDK 会话注册表键为裸 id（无 read_messages 的占位 → 走 _ksb.read_sdk_context
    # 读盘回退）；同时避免 _canon_sid 把裸 id 误归一成 session_<id>。
    _sessions = {"session_s-sub": object()}
    monkeypatch.setattr(api_interactions, "_registry",
                        lambda: SimpleNamespace(sessions=_sessions,
                                                get=lambda sid: _sessions.get(sid)))

    sub_dir = sdir / "subagents" / "ab6a79f00"
    sub_dir.mkdir(parents=True)
    (sub_dir / "prompt.txt").write_text("只读排查子代理任务", encoding="utf-8")
    (sub_dir / "wire.jsonl").write_text(_sample_subagent_wire(), encoding="utf-8")
    (sub_dir / "meta.json").write_text(json.dumps({
        "agent_id": "ab6a79f00", "subagent_type": "explore",
        "status": "idle", "description": "Finalize facts summary"}), encoding="utf-8")

    app = FastAPI()
    app.include_router(api_interactions.router)
    client = TestClient(app, base_url="http://127.0.0.1")
    return SimpleNamespace(client=client, sdir=sdir, sub_dir=sub_dir)


# ---------- 2. 读取子代理 turns（不污染主会话） ----------

def test_subagent_turns_from_wire(subagent_env):
    resp = subagent_env.client.get(
        "/api/v1/sessions/session_s-sub/agents/ab6a79f00/turns?page_size=50")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["code"] == 0, body
    data = body["data"]
    assert data["has_more"] is False
    assert data["meta"]["subagent_type"] == "explore"
    assert data["meta"]["status"] == "idle"
    assert len(data["turns"]) == 1
    turn = data["turns"][0]
    assert turn["agent_id"] == "ab6a79f00"
    assert turn["readonly"] is True
    types_seen = [it["type"] for it in turn["items"]]
    assert types_seen == ["user_message", "thinking", "assistant_message", "tool_call"], types_seen
    assert turn["items"][0]["text"] == "只读排查子代理任务"
    assert turn["items"][-1]["tool_name"] == "Shell"
    assert turn["items"][-1]["tool_done"] is True
    assert "a.txt" in turn["items"][-1]["text"]


def test_subagent_turns_meta_model(subagent_env):
    (subagent_env.sub_dir / "wire.jsonl").write_text(
        json.dumps({"type": "metadata", "model": "test/model-x"}) + "\n", encoding="utf-8")
    body = subagent_env.client.get(
        "/api/v1/sessions/session_s-sub/agents/ab6a79f00/turns").json()
    assert body["code"] == 0, body
    meta = body["data"].get("meta") or {}
    assert meta.get("model") == "test/model-x"
    assert meta.get("status")

    # 主会话 turns 不受子代理 wire 污染
    main_resp = subagent_env.client.get(
        "/api/v1/sessions/session_s-sub/agents/main/turns?page_size=50")
    main_body = main_resp.json()
    assert main_body["code"] == 0
    main_texts = [it["text"] for t in main_body["data"]["turns"] for it in t["items"]]
    assert "主会话问题" in main_texts and "主会话回答" in main_texts
    assert "只读排查子代理任务" not in main_texts


def test_subagent_turns_context_fallback(subagent_env):
    # 只有 context.jsonl（无 wire.jsonl）的子代理
    ctx_dir = subagent_env.sdir / "subagents" / "ctxOnly1"
    ctx_dir.mkdir(parents=True)
    (ctx_dir / "context.jsonl").write_text(
        json.dumps({"role": "_system_prompt", "content": "sys"}) + "\n"
        + json.dumps({"role": "user", "content": "ctx 问题"}) + "\n"
        + json.dumps({"role": "assistant", "content": "ctx 回答",
                      "tool_calls": [{"id": "tc9", "type": "function",
                                      "function": {"name": "Read", "arguments": '{"path": "a"}'}}]}) + "\n"
        + json.dumps({"role": "tool", "tool_call_id": "tc9", "content": "file body"}) + "\n",
        encoding="utf-8")
    body = subagent_env.client.get(
        "/api/v1/sessions/session_s-sub/agents/ctxOnly1/turns").json()
    assert body["code"] == 0, body
    items = body["data"]["turns"][0]["items"]
    assert [it["type"] for it in items] == ["user_message", "assistant_message", "tool_call"]
    assert items[0]["text"] == "ctx 问题"
    assert items[-1]["tool_name"] == "Read"
    assert "file body" in items[-1]["text"]


def test_subagent_turns_pagination(subagent_env):
    lines = []
    for i in range(1, 5):
        lines.append(_wire_line(1796600000 + i * 10, "TurnBegin", {"user_input": f"q{i}"}))
        lines.append(_wire_line(1796600001 + i * 10, "ContentPart", {"type": "text", "text": f"a{i}"}))
    (subagent_env.sub_dir / "wire.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    p1 = subagent_env.client.get(
        "/api/v1/sessions/session_s-sub/agents/ab6a79f00/turns?page_size=2").json()["data"]
    assert [t["ordinal"] for t in p1["turns"]] == [3, 4]
    assert p1["has_more"] is True
    p2 = subagent_env.client.get(
        "/api/v1/sessions/session_s-sub/agents/ab6a79f00/turns?page_size=2&before_ordinal=3").json()["data"]
    assert [t["ordinal"] for t in p2["turns"]] == [1, 2]
    assert p2["has_more"] is False


# ---------- 3. 路径穿越拒绝 ----------

@pytest.mark.parametrize("bad_id", ["%2E%2E", "..%2Fab6a79f00", "..%5Cab6a79f00",
                                    "%2E%2E%2F%2E%2E%2Fsecret",
                                    "a%2Fb", "a\\b", "a" * 65, ".hidden"])
def test_agent_id_traversal_rejected(subagent_env, bad_id):
    secret = subagent_env.sdir / "secret.txt"
    secret.write_text("TOP_SECRET", encoding="utf-8")
    resp = subagent_env.client.get(
        f"/api/v1/sessions/session_s-sub/agents/{bad_id}/turns")
    assert resp.status_code in (400, 404, 422), resp.text
    if resp.status_code == 200:
        assert resp.json()["code"] != 0
    assert "TOP_SECRET" not in resp.text


def test_agent_id_symlink_escape_rejected(subagent_env, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "wire.jsonl").write_text(_sample_subagent_wire(), encoding="utf-8")
    (subagent_env.sdir / "subagents" / "evil_link").symlink_to(outside)
    resp = subagent_env.client.get("/api/v1/sessions/session_s-sub/agents/evil_link/turns")
    assert resp.json()["code"] == 40404


# ---------- 4. 不存在的 agent_id → 40404 ----------

def test_missing_agent_returns_40404(subagent_env):
    resp = subagent_env.client.get("/api/v1/sessions/session_s-sub/agents/nope123/turns")
    assert resp.status_code == 200
    assert resp.json()["code"] == 40404
    assert resp.json()["msg"] == "子代理转录不存在"


# ---------- 5. /agents/main/turns 回归 ----------

def test_main_turns_unchanged(subagent_env):
    resp = subagent_env.client.get("/api/v1/sessions/session_s-sub/agents/main/turns")
    body = resp.json()
    assert body["code"] == 0
    assert body["data"]["has_more"] is False
    assert len(body["data"]["turns"]) == 1
    turn = body["data"]["turns"][0]
    assert "agent_id" not in turn and "readonly" not in turn
    assert [it["text"] for it in turn["items"]] == ["主会话问题", "主会话回答"]


# ---------- 6. native 会话代理分支 ----------

def test_native_session_proxies_agent_turns(subagent_env, monkeypatch):
    calls = []

    def fake_list(sid, aid, page_size=50, before_ordinal=0):
        calls.append((sid, aid, page_size, before_ordinal))
        return {"turns": [{"ordinal": 0, "items": [
            {"item_id": "m1", "type": "user_message", "text": "native 子任务"}]}],
            "has_more": False}

    monkeypatch.setattr(api_sessions, "is_native_session", lambda sid: True)
    monkeypatch.setattr(kimi_native_proxy, "list_agent_turns", fake_list)
    resp = subagent_env.client.get(
        "/api/v1/sessions/session_native1/agents/agent-13/turns?page_size=10&before_ordinal=4")
    body = resp.json()
    assert body["code"] == 0, body
    assert calls == [("session_native1", "agent-13", 10, 4)]
    assert body["data"]["turns"][0]["readonly"] is True
    assert body["data"]["turns"][0]["agent_id"] == "agent-13"


def test_native_session_unreachable_falls_back_to_local_wire(subagent_env, monkeypatch):
    def down(*a, **kw):
        raise NativeProxyError(None, detail="原生服务不可达")

    monkeypatch.setattr(api_sessions, "is_native_session", lambda sid: True)
    monkeypatch.setattr(kimi_native_proxy, "list_agent_turns", down)
    resp = subagent_env.client.get("/api/v1/sessions/session_s-sub/agents/ab6a79f00/turns")
    body = resp.json()
    assert body["code"] == 0, body
    assert body["data"]["turns"][0]["agent_id"] == "ab6a79f00"
