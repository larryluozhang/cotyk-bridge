"""native 主 wire turn 终态广播测试（native-turn-events-01）。

覆盖：
1. step.end finishReason=error → 提前广播 llm.failed（不等 600s 重试耗尽）
2. turn.ended reason=failed → llm.failed + turn.upsert{state:failed,error}
3. turn.ended completed/cancelled → turn.upsert 单一状态
4. 启动基线：历史 wire 内容不补发；只跟新增行
5. SDK(bridge_owned) 会话跳过，不重复广播
6. 半行缓冲 / 增量偏移不重复消费
"""
from __future__ import annotations

import json
from pathlib import Path

from bridge.native_turn_events import NativeTurnEventWatcher

def _write(wire: Path, lines: list[dict]) -> None:
    wire.parent.mkdir(parents=True, exist_ok=True)
    with wire.open("a", encoding="utf-8") as f:
        for x in lines:
            f.write(json.dumps(x, ensure_ascii=False) + "\n")

def _step_end_error(turn: str = "0", step: int = 1, uuid: str = "u1") -> dict:
    return {"type": "context.append_loop_event", "agentId": "main",
            "event": {"type": "step.end", "uuid": uuid, "turnId": turn,
                      "step": step, "finishReason": "error"},
            "time": 1798091343485}

def _turn_ended(reason: str, turn: int = 0, **kw) -> dict:
    return {"type": "turn.ended", "agentId": "main", "turnId": turn,
            "reason": reason, "time": 1798092030333, **kw}

def _mk(tmp_path: Path, sid: str = "session_native_x"):
    wire = tmp_path / "wd_proj" / sid / "agents" / "main" / "wire.jsonl"
    wire.parent.mkdir(parents=True)
    wire.write_text("", encoding="utf-8")
    sent: list[tuple[str, list[dict]]] = []
    w = NativeTurnEventWatcher(
        wires_fn=lambda: [(sid, wire)],
        broadcast_fn=lambda s, ops: sent.append((s, ops)),
        sdk_owned_fn=lambda s: False,
    )
    return wire, sent, w

def test_step_end_error_emits_llm_failed_early(tmp_path):
    wire, sent, w = _mk(tmp_path)
    w.scan_once()  # 基线：空文件
    _write(wire, [_step_end_error()])
    batches = w.scan_once(dispatch=True)
    assert len(batches) == 1
    sid, ops = batches[0]
    assert sid == "session_native_x"
    assert [o["op"] for o in ops] == ["llm.failed"]
    assert ops[0]["agent_id"] == "main"
    assert ops[0]["error"]
    assert sent == batches

def test_turn_ended_failed_emits_failed_ops(tmp_path):
    wire, sent, w = _mk(tmp_path)
    w.scan_once()
    _write(wire, [_turn_ended("failed", 1, error={
        "code": "provider.rate_limit",
        "message": "All models rate-limited after 1 attempt.",
        "name": "APIStatusError"})])
    batches = w.scan_once()
    assert batches
    ops = batches[0][1]
    kinds = [o["op"] for o in ops]
    assert "llm.failed" in kinds and "turn.upsert" in kinds
    up = [o for o in ops if o["op"] == "turn.upsert"][0]
    assert up["turn"]["state"] == "failed"
    assert "rate-limited" in up["turn"]["error"]

def test_turn_ended_completed_and_cancelled(tmp_path):
    wire, sent, w = _mk(tmp_path)
    w.scan_once()
    _write(wire, [_turn_ended("completed", 2)])
    ops = w.scan_once(dispatch=True)[0][1]
    assert ops == [{"op": "turn.upsert", "turn": {"state": "completed"}}]
    _write(wire, [_turn_ended("cancelled", 3)])
    ops = w.scan_once(dispatch=True)[0][1]
    assert ops == [{"op": "turn.upsert", "turn": {"state": "cancelled"}}]

def test_baseline_does_not_replay_history(tmp_path):
    wire, sent, w = _mk(tmp_path)
    # 启动前已有历史失败 turn
    _write(wire, [_step_end_error(turn="9"), _turn_ended("failed", 9)])
    w.scan_once()  # 基线：只记偏移
    assert sent == []
    # 新增一条才广播
    _write(wire, [_turn_ended("completed", 10)])
    assert w.scan_once(dispatch=True)
    assert sent[-1][1][0]["op"] == "turn.upsert"

def test_sdk_owned_skipped(tmp_path):
    wire, sent, w2 = _mk(tmp_path, "session_sdk_owned")
    w2._sdk_owned = lambda s: True
    w2.scan_once()
    _write(wire, [_turn_ended("failed", 0)])
    assert w2.scan_once() == []
    assert sent == []

def test_dedup_same_step_end_and_partial_line(tmp_path):
    wire, sent, w = _mk(tmp_path)
    w.scan_once()
    line = json.dumps(_step_end_error())[:40]  # 半行
    with wire.open("a", encoding="utf-8") as f:
        f.write(line)
    assert w.scan_once() == []  # 半行不解析
    with wire.open("a", encoding="utf-8") as f:
        f.write(json.dumps(_step_end_error())[40:] + "\n")
    first = w.scan_once(dispatch=True)
    assert len(first[0][1]) == 1
    # 重复同一 step.end（异常重复写）→ 不重复广播
    _write(wire, [_step_end_error()])
    assert w.scan_once() == []

def test_run_loop_awaits_async_broadcast(tmp_path):
    """回归：_run 用 to_thread 扫盘后必须在事件循环上 await 广播。

    此前 scan_once 在线程里 _dispatch：无运行中 loop → RuntimeError 被吞，
    协程 never awaited，广播实际未发出（2026-12-24 重启日志实证）。
    """
    import asyncio

    wire, _, _ = _mk(tmp_path)
    sent: list[tuple[str, list[dict]]] = []

    async def async_broadcast(sid, ops):
        sent.append((sid, ops))

    w = NativeTurnEventWatcher(
        wires_fn=lambda: [("session_native_x", wire)],
        broadcast_fn=async_broadcast,
        sdk_owned_fn=lambda s: False,
        sleep_fn=lambda d: asyncio.sleep(0),
    )

    async def scenario():
        w.scan_once()  # 基线（同步，建偏移）
        _write(wire, [_turn_ended("failed", 0, error={"message": "boom"})])
        task = asyncio.create_task(w._run())
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.new_event_loop().run_until_complete(scenario())
    assert sent, "异步广播必须被 await 发出"
    ops = sent[0][1]
    assert any(o["op"] == "turn.upsert" for o in ops)


def test_same_session_duplicate_wires_keep_independent_cursors(tmp_path):
    sid = "session_native_duplicate"
    wire_a = tmp_path / "wd_a" / sid / "agents" / "main" / "wire.jsonl"
    wire_b = tmp_path / "wd_b" / sid / "agents" / "main" / "wire.jsonl"
    for wire in (wire_a, wire_b):
        wire.parent.mkdir(parents=True)
        wire.write_text("", encoding="utf-8")
    w = NativeTurnEventWatcher(
        wires_fn=lambda: [(sid, wire_a), (sid, wire_b)],
        broadcast_fn=lambda s, ops: None,
        sdk_owned_fn=lambda s: False,
    )

    assert w.scan_once() == []
    assert len(w._tails) == 2
    tail_a = w._tails[(sid, str(wire_a))]
    tail_b = w._tails[(sid, str(wire_b))]

    _write(wire_a, [_turn_ended("completed", 1)])
    assert w.scan_once() == [
        (sid, [{"op": "turn.upsert", "turn": {"state": "completed"}}])]
    assert tail_a.offset == wire_a.stat().st_size
    assert tail_b.offset == 0

    _write(wire_b, [_turn_ended("cancelled", 2)])
    assert w.scan_once() == [
        (sid, [{"op": "turn.upsert", "turn": {"state": "cancelled"}}])]
    assert tail_a.offset == wire_a.stat().st_size
    assert tail_b.offset == wire_b.stat().st_size

    _write(wire_a, [_step_end_error(turn="3", step=1, uuid="a3")])
    _write(wire_b, [_step_end_error(turn="4", step=1, uuid="b4")])
    batches = w.scan_once()
    assert [o["op"] for _, ops in batches for o in ops] == ["llm.failed", "llm.failed"]
    assert {ops[0]["agent_id"] for _, ops in batches} == {"main"}
    assert tail_a.offset == wire_a.stat().st_size
    assert tail_b.offset == wire_b.stat().st_size
    assert w.scan_once() == []
