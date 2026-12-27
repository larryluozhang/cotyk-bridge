"""FEAT-UNIFIED-SUBAGENTS：原生 Kimi 子代理 wire 增量监听测试。

覆盖：
1. v1.5 扁平 wire（turn.prompt → context.append_loop_event → usage/step.end →
   turn.ended）增量 tail → subagent.started / event / finished，usage 累积正确。
2. v1.1 包装 wire（{"timestamp", "message": {type, payload}}）+ meta.json。
3. 半行缓冲：半行不丢，下轮补齐换行后只解析一次；字节偏移不重复消费。
4. 启动基线：已结束的历史子代理不刷事件；运行中的子代理补发 started。
5. main 目录忽略、路径穿越/符号链接逃逸拒绝、turn.ended 后幂等不重复 finished。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from bridge.native_subagents import NativeSubagentWatcher, parse_wire_line


def _v15_lines() -> list[str]:
    return [
        json.dumps({"type": "metadata", "protocol_version": "1.5", "created_at": 1796600000000}),
        json.dumps({"type": "profile.bind", "modelAlias": "kimi-code/k3", "time": 1796600000100}),
        json.dumps({"type": "turn.prompt", "turnId": 0, "input": [{"type": "text", "text": "排查子任务"}], "time": 1796600001000}),
        json.dumps({"type": "context.append_loop_event", "event": {
            "type": "content.part", "turnId": "0", "part": {"type": "think", "think": "先看目录"}},
            "time": 1796600002000}),
        json.dumps({"type": "context.append_loop_event", "event": {
            "type": "tool.call", "turnId": "0", "toolCallId": "tc1", "name": "Shell",
            "arguments": {"command": "ls"}}, "time": 1796600003000}),
        json.dumps({"type": "context.append_loop_event", "event": {
            "type": "step.end", "turnId": "0", "step": 1, "finishReason": "tool_use",
            "usage": {"inputOther": 1000, "output": 120, "inputCacheRead": 500, "inputCacheCreation": 0}},
            "time": 1796600004000}),
        json.dumps({"type": "turn.ended", "turnId": 0, "reason": "completed",
                    "durationMs": 3200, "time": 1796600005000}),
    ]


def _make_session(root: Path, sid: str = "session_native_sub") -> Path:
    sdir = root / "wd_proj" / sid
    (sdir / "agents" / "main").mkdir(parents=True)
    (sdir / "agents" / "main" / "wire.jsonl").write_text(
        json.dumps({"type": "turn.ended", "agentId": "main"}) + "\n", encoding="utf-8")
    (sdir / "state.json").write_text(json.dumps({
        "id": sid,
        "agents": {
            "main": {"type": "main"},
            "agent-7": {"type": "sub", "parentAgentId": "main",
                        "labels": {"parentAgentId": "main", "swarmItem": "排查子任务"}},
        },
    }), encoding="utf-8")
    return sdir


def test_parse_wire_line_dialects():
    assert parse_wire_line({"type": "metadata"}) is None
    kind, ev, et = parse_wire_line({"type": "turn.ended", "turnId": 0})
    assert (kind, et) == ("finished", "turn.ended")
    kind, ev, et = parse_wire_line({
        "timestamp": 1796600001.0,
        "message": {"type": "StatusUpdate", "payload": {"context_tokens": 42}}})
    assert (kind, et) == ("event", "StatusUpdate")
    assert ev["type"] == "StatusUpdate"


def test_incremental_v15_wire_and_usage(tmp_path):
    sdir = _make_session(tmp_path)
    adir = sdir / "agents" / "agent-7"
    adir.mkdir()
    wire = adir / "wire.jsonl"
    lines = _v15_lines()
    wire.write_text("\n".join(lines[:3]) + "\n", encoding="utf-8")

    sent: list[tuple[str, list[dict]]] = []
    w = NativeSubagentWatcher(
        roots_fn=lambda: [("session_native_sub", sdir)],
        broadcast_fn=lambda sid, ops: sent.append((sid, ops)),
    )

    # 第 1 轮：新子代理前 3 行 → started + started/loop 事件
    batches1 = w.scan_once()
    assert len(batches1) == 1
    ops1 = batches1[0][1]
    kinds1 = [o["op"] for o in ops1]
    assert kinds1[0] == "subagent.started"
    started = ops1[0]
    assert started["agent_id"] == "agent-7"
    assert started["subagent_type"] == "sub"
    assert "subagent.finished" not in kinds1

    # 无新增 → 零 ops
    assert w.scan_once() == []

    # 追加剩余行（含 usage 与 turn.ended）
    with wire.open("a", encoding="utf-8") as f:
        f.write("\n".join(lines[3:]) + "\n")
    batches2 = w.scan_once()
    ops2 = batches2[0][1]
    kinds2 = [o["op"] for o in ops2]
    assert "subagent.finished" in kinds2
    fin = [o for o in ops2 if o["op"] == "subagent.finished"][0]
    assert fin["agent_id"] == "agent-7"
    assert fin["usage"]["context_tokens"] == 1500
    assert fin["usage"]["token_usage"] == {"input": 1000, "output": 120}
    step_ev = [o for o in ops2 if o.get("event_type") == "step.end"][0]
    assert step_ev["usage"]["context_tokens"] == 1500

    # 幂等：turn.ended 之后再次扫描不再发 finished
    assert w.scan_once() == []


def test_partial_line_buffering_and_v11_dialect(tmp_path):
    sdir = _make_session(tmp_path)
    adir = sdir / "agents" / "ab6a79f00"
    adir.mkdir()
    (adir / "meta.json").write_text(json.dumps({
        "agent_id": "ab6a79f00", "subagent_type": "explore"}), encoding="utf-8")
    wire = adir / "wire.jsonl"
    l1 = json.dumps({"timestamp": 1796600000.0, "message": {"type": "TurnBegin", "payload": {"user_input": "q"}}})
    l2 = json.dumps({"timestamp": 1796600001.0, "message": {"type": "ContentPart", "payload": {"type": "text", "text": "回答"}}})
    l3 = json.dumps({"timestamp": 1796600002.0, "message": {"type": "TurnEnd", "payload": {}}})
    # 先写完整第 1 行 + 第 2 行的一半（无换行）
    wire.write_text(l1 + "\n" + l2[:25], encoding="utf-8")

    w = NativeSubagentWatcher(roots_fn=lambda: [("session_native_sub", sdir)],
                              broadcast_fn=lambda sid, ops: None)
    ops1 = w.scan_once()[0][1]
    assert [o["op"] for o in ops1] == ["subagent.started", "subagent.event"]
    assert ops1[0]["subagent_type"] == "explore"

    # 补齐第 2 行剩余部分 + 第 3 行
    with wire.open("a", encoding="utf-8") as f:
        f.write(l2[25:] + "\n" + l3 + "\n")
    ops2 = w.scan_once()[0][1]
    assert [o["op"] for o in ops2] == ["subagent.event", "subagent.finished"]
    assert ops2[0]["event"]["text"] == "回答"


def test_baseline_skips_finished_history_and_ignores_main(tmp_path):
    sdir = _make_session(tmp_path)
    done_dir = sdir / "agents" / "agent-1"
    done_dir.mkdir()
    (done_dir / "wire.jsonl").write_text("\n".join(_v15_lines()) + "\n", encoding="utf-8")
    live_dir = sdir / "agents" / "agent-2"
    live_dir.mkdir()
    (live_dir / "wire.jsonl").write_text("\n".join(_v15_lines()[:4]) + "\n", encoding="utf-8")

    w = NativeSubagentWatcher(roots_fn=lambda: [("session_native_sub", sdir)],
                              broadcast_fn=lambda sid, ops: None)
    batches = w.scan_once()
    ops = batches[0][1]
    agents = {o["agent_id"] for o in ops}
    assert agents == {"agent-2"}
    assert all(o["op"] != "subagent.finished" for o in ops)
    assert "main" not in agents


def test_safe_child_cached_root_and_escape_boundaries(tmp_path, monkeypatch):
    from bridge.native_subagents import _safe_child, _resolved_root, _interval

    agents = tmp_path / "session" / "agents"
    normal = agents / "agent-1"
    normal.mkdir(parents=True)
    _resolved_root.cache_clear()
    real_resolve = Path.resolve
    resolve_calls = []

    def count_resolve(path, *args, **kwargs):
        resolve_calls.append(path)
        return real_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", count_resolve)
    assert _safe_child(agents, "agent-1") == _resolved_root(agents) / "agent-1"
    assert _safe_child(agents, "../outside") is None
    assert len(resolve_calls) == 1

    outside = tmp_path / "outside"
    outside.mkdir()
    (agents / "agent-link").symlink_to(outside, target_is_directory=True)
    assert _safe_child(agents, "agent-link") is None
    assert len(resolve_calls) == 2

    monkeypatch.setenv("BRIDGE_NATIVE_SUBAGENT_INTERVAL_S", "7.25")
    assert _interval() == 7.25
    monkeypatch.delenv("BRIDGE_NATIVE_SUBAGENT_INTERVAL_S")
    assert _interval() == 5.0


def test_symlink_escape_rejected(tmp_path):
    sdir = _make_session(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "wire.jsonl").write_text("\n".join(_v15_lines()) + "\n", encoding="utf-8")
    (sdir / "agents" / "evil_link").symlink_to(outside)

    w = NativeSubagentWatcher(roots_fn=lambda: [("session_native_sub", sdir)],
                              broadcast_fn=lambda sid, ops: None)
    assert w.scan_once() == []

def test_run_loop_awaits_async_broadcast(tmp_path):
    """回归：_run 用 to_thread 扫盘后必须在事件循环上 await 广播。

    此前 scan_once 在线程里 _dispatch：无运行中 loop → RuntimeError 被吞，
    协程 never awaited，subagent 事件实际丢失（2026-12-25 重启日志实证，
    与 native_turn_events v1.7.20 同源缺陷）。
    """
    import asyncio

    sdir = _make_session(tmp_path)
    adir = sdir / "agents" / "agent-7"
    adir.mkdir()
    wire = adir / "wire.jsonl"
    wire.write_text("", encoding="utf-8")

    sent: list[tuple[str, list[dict]]] = []

    async def async_broadcast(sid, ops):
        sent.append((sid, ops))

    w = NativeSubagentWatcher(
        roots_fn=lambda: [("session_native_sub", sdir)],
        broadcast_fn=async_broadcast,
        sleep_fn=lambda d: asyncio.sleep(0),
    )

    async def scenario():
        w.scan_once()  # 基线
        wire.write_text("\n".join(_v15_lines()) + "\n", encoding="utf-8")
        task = asyncio.create_task(w._run())
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.new_event_loop().run_until_complete(scenario())
    assert sent, "异步广播必须被 await 发出"
    kinds = [o["op"] for o in sent[0][1]]
    assert any(k.startswith("subagent.") for k in kinds)
