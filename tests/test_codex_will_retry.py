"""B-fix：codex `error` 通知的 `willRetry` 语义。

codex 在 error 通知上带 `willRetry`：
- willRetry=True：codex 当前 turn 内自动重试（turn_id 不变），不发 turn/completed，
  也不重发 turn/started。桥此前不看 willRetry 一律终结 turn，导致
  CodexSession.busy 被误置 False 并广播失败终态 —— 必须保持 turn running。
- willRetry=False / 缺省（老版本 codex）：确为不可恢复错误，终结当前 turn（原行为）。

覆盖：
1. CodexTranslator：turn/started → error(willRetry=True) → item/completed → turn/completed
2. CodexTranslator：error(willRetry=False) 终结 turn
3. CodexTranslator：error(不带 willRetry 键) 仍终结 turn（兼容老版本）
4. _on_notification 消费链：error(willRetry=True) 后 sess.busy 保持 True、不调 _turn_done、
   不广播终结性 turn.upsert(failed)、不广播 work_changed(False)
"""
from __future__ import annotations

import asyncio
import pytest

from bridge import codex_backend
from bridge.codex_backend import CodexRegistry
from bridge.codex_translate import CodexTranslator

MAIN_TID = "01a28bad-1111-7000-8000-0000000000aa"


def _turn_started() -> dict:
    return {"threadId": MAIN_TID, "turn": {"id": "t1", "status": "inProgress"}}


def _error(will_retry) -> dict:
    p = {"threadId": MAIN_TID, "error": {"message": "model upstream 503"}}
    if will_retry is not None:
        p["willRetry"] = will_retry
    return p


def _agent_done(text: str = "final answer") -> dict:
    return {"threadId": MAIN_TID, "turnId": "t1",
            "item": {"type": "agentMessage", "id": "m1", "text": text}}


def _turn_completed(status: str = "completed") -> dict:
    return {"threadId": MAIN_TID, "turn": {"id": "t1", "status": status}}


# ---------- CodexTranslator 语义 ----------


def test_translator_error_will_retry_true_keeps_turn_running():
    tr = CodexTranslator()
    _, _, done1 = tr.handle("turn/started", _turn_started())
    assert not done1 and tr.turn_open is True
    tr.busy_changed.clear()  # _on_notification 每次通知后都会清空，单测直调需同步消费

    ops, metas, done2 = tr.handle("error", _error(will_retry=True))
    # 终结性事件不得产生；turn 保持 running
    assert not done2
    assert tr.turn_open is True
    assert not tr.busy_changed  # 未写 busy=False
    assert not any(o["op"] == "turn.upsert" for o in ops)
    assert not any(o["op"].endswith("failed") for o in ops)
    assert not any("ended" == (m.get("phase") or {}).get("kind") for m in metas)

    # 随后的 item/started + item/completed 仍能正常处理
    tr.handle("item/started", {"threadId": MAIN_TID, "turnId": "t1",
                               "item": {"type": "agentMessage", "id": "m1", "text": ""}})
    ops3, _, done3 = tr.handle("item/completed", _agent_done())
    assert not done3
    assert any(o["op"] == "frame.upsert" for o in ops3)

    # 最终 turn/completed 才正常终结
    ops4, _, done4 = tr.handle("turn/completed", _turn_completed())
    assert done4
    assert tr.turn_open is False
    assert tr.busy_changed[-1] is False


def test_translator_error_will_retry_false_ends_turn():
    tr = CodexTranslator()
    tr.handle("turn/started", _turn_started())
    ops, _, done = tr.handle("error", _error(will_retry=False))
    assert done
    assert tr.turn_open is False
    assert tr.busy_changed[-1] is False
    fail = [o for o in ops if o["op"] == "turn.upsert"][0]
    assert fail["turn"]["state"] == "failed"


def test_translator_error_without_will_retry_still_ends_turn():
    tr = CodexTranslator()
    tr.handle("turn/started", _turn_started())
    ops, _, done = tr.handle("error", _error(will_retry=None))  # 不带 willRetry 键
    assert done
    assert tr.turn_open is False
    assert tr.busy_changed[-1] is False
    fail = [o for o in ops if o["op"] == "turn.upsert"][0]
    assert fail["turn"]["state"] == "failed"


def test_translator_error_will_retry_true_when_no_turn_open_is_noop():
    # turn 未开时的 willRetry=True error：同样不动 turn 状态
    tr = CodexTranslator()
    ops, _, done = tr.handle("error", _error(will_retry=True))
    assert not done
    assert tr.turn_open is False
    assert not ops


# ---------- _on_notification 消费链：willRetry=True 不清 busy ----------


async def _test_on_notification_will_retry_true_keeps_busy(monkeypatch):
    reg = CodexRegistry()
    monkeypatch.setattr(codex_backend, "registry", reg)
    monkeypatch.setattr(codex_backend, "_discover_child_from_rollout", lambda tid: ("", {}))
    monkeypatch.setattr(codex_backend, "_notify_activity", lambda *a, **k: None)

    work_events: list[bool] = []
    ops_broadcast: list[list[dict]] = []

    async def fake_work(tid, b):
        work_events.append(bool(b))

    async def fake_broadcast(tid, ops):
        ops_broadcast.extend(ops)

    async def fake_meta(tid, m):
        pass

    monkeypatch.setattr(codex_backend.hub, "work_changed", fake_work)
    monkeypatch.setattr(codex_backend.hub, "broadcast_ops", fake_broadcast)
    monkeypatch.setattr(codex_backend.hub, "broadcast_meta", fake_meta)

    sess = reg.get(MAIN_TID)
    sess.busy = True
    sess.translator.handle("turn/started", _turn_started())
    assert sess.busy is True
    sess.translator.busy_changed.clear()

    await codex_backend._on_notification("error", _error(will_retry=True))

    # busy 必须保持 True，_turn_done 不得被触发（无 work_changed(False)、无失败终态）
    assert sess.busy is True
    assert True not in work_events and False not in work_events  # 本轮无 busy 变化
    fail_upserts = [o for o in ops_broadcast
                    if o["op"] == "turn.upsert" and o["turn"].get("state") == "failed"]
    assert not fail_upserts

    # 后续 item/completed 正常、turn/completed 正常终结 busy
    await codex_backend._on_notification("item/completed", _agent_done())
    assert sess.busy is True
    await codex_backend._on_notification("turn/completed", _turn_completed())
    assert sess.busy is False
    assert work_events and work_events[-1] is False


async def _test_on_notification_will_retry_false_clears_busy(monkeypatch):
    reg = CodexRegistry()
    monkeypatch.setattr(codex_backend, "registry", reg)
    monkeypatch.setattr(codex_backend, "_discover_child_from_rollout", lambda tid: ("", {}))
    monkeypatch.setattr(codex_backend, "_notify_activity", lambda *a, **k: None)

    work_events: list[bool] = []

    async def fake_work(tid, b):
        work_events.append(bool(b))

    async def fake_broadcast(tid, ops):
        pass

    async def fake_meta(tid, m):
        pass

    monkeypatch.setattr(codex_backend.hub, "work_changed", fake_work)
    monkeypatch.setattr(codex_backend.hub, "broadcast_ops", fake_broadcast)
    monkeypatch.setattr(codex_backend.hub, "broadcast_meta", fake_meta)

    sess = reg.get(MAIN_TID)
    sess.busy = True
    sess.translator.handle("turn/started", _turn_started())

    await codex_backend._on_notification("error", _error(will_retry=False))

    # 不可恢复错误 → 终结 turn → busy 清 False
    assert sess.busy is False
    assert work_events and work_events[-1] is False


def test_on_notification_will_retry_true_keeps_busy(monkeypatch):
    asyncio.run(_test_on_notification_will_retry_true_keeps_busy(monkeypatch))


def test_on_notification_will_retry_false_clears_busy(monkeypatch):
    asyncio.run(_test_on_notification_will_retry_false_clears_busy(monkeypatch))
