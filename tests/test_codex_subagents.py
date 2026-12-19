"""FEAT-UNIFIED-SUBAGENTS：Codex collabAgentToolCall / subAgentActivity 与子线程隔离。

覆盖：
1. CodexTranslator 处理 item/started + item/completed 的 collabAgentToolCall：
   主对话出 Agent 工具帧，subagent.started 发出，spawnAgent 完成时工具帧仍 running。
2. _on_notification 子线程隔离：子 threadId 的 turn/*、item/* 只发父会话的
   subagent.event / subagent.finished，绝不进主对话帧流，也不更新主会话窗口。
3. thread/started（含 parentThreadId/agentRole）自动建立父子映射。
4. _item_to_message 补全 commandExecution / collabAgentToolCall 映射。
5. REST /agents/{aid}/turns 经 thread/items/list 返回子代理 turns；无转录 40404。
"""
from __future__ import annotations

import asyncio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from bridge import api_interactions, backend, codex_backend, codex_subagents
from bridge.codex_backend import CodexRegistry, _item_to_message
from bridge.codex_subagents import CodexSubagentTracker, agent_id_for_thread
from bridge.codex_translate import CodexTranslator

MAIN_TID = "01a28bad-1111-7000-8000-000000000001"
CHILD_TID = "01a28bad-2222-7000-8000-000000000002"
AID = agent_id_for_thread(CHILD_TID)


def _collab_item(status: str = "inProgress") -> dict:
    return {
        "type": "collabAgentToolCall",
        "id": "call_spawn_1",
        "tool": "spawnAgent",
        "senderThreadId": MAIN_TID,
        "receiverThreadIds": [CHILD_TID],
        "prompt": "只读排查认证模块\n详细要求...",
        "status": status,
        # spawnAgent 工具调用完成 ≠ 子代理跑完：agentsStates 仍为 running
        "agentsStates": {CHILD_TID: {"status": "running", "message": None}},
    }


def test_translator_collab_tool_call_and_spawn_frame():
    tracker = CodexSubagentTracker(MAIN_TID)
    tr = CodexTranslator(subagent_tracker=tracker)
    ops1, _, done1 = tr.handle("item/started", {"threadId": MAIN_TID, "item": _collab_item()})
    assert not done1
    frame1 = [o for o in ops1 if o["op"] == "frame.upsert"][0]["frame"]
    assert frame1["kind"] == "tool"
    assert frame1["name"] == "Agent"
    assert frame1["state"] == "running"
    assert "只读排查认证模块" in frame1["display"]["summary"]
    started = [o for o in ops1 if o["op"] == "subagent.started"]
    assert len(started) == 1
    assert started[0]["agent_id"] == AID
    assert started[0]["parent_tool_call_id"] == "call_spawn_1"

    # spawnAgent RPC 返回 completed，但子代理仍在跑 → 主对话工具帧仍 running，不重复 started
    ops2, _, _ = tr.handle("item/completed", {"threadId": MAIN_TID, "item": _collab_item("completed")})
    frame2 = [o for o in ops2 if o["op"] == "frame.upsert"][0]["frame"]
    assert frame2["state"] == "running"
    assert not [o for o in ops2 if o["op"] == "subagent.started"]


def test_child_thread_isolated_from_main(monkeypatch):
    asyncio.run(_test_child_thread_isolated_from_main(monkeypatch))


async def _test_child_thread_isolated_from_main(monkeypatch):
    reg = CodexRegistry()
    monkeypatch.setattr(codex_backend, "registry", reg)
    monkeypatch.setattr(codex_backend, "_discover_child_from_rollout", lambda tid: ("", {}))
    reg.register_child(MAIN_TID, CHILD_TID, subagent_type="reviewer",
                       parent_tool_call_id="call_spawn_1")
    main_sess = reg.get(MAIN_TID)
    main_sess.busy = True
    # 主会话已有一个 spawnAgent 工具帧
    main_sess.translator.handle("item/started", {"threadId": MAIN_TID, "item": _collab_item()})

    broadcast: list[tuple[str, list[dict]]] = []

    async def fake_broadcast(sid, ops):
        broadcast.append((sid, ops))

    async def fake_meta(sid, m):
        pass

    monkeypatch.setattr(codex_backend.hub, "broadcast_ops", fake_broadcast)
    monkeypatch.setattr(codex_backend.hub, "broadcast_meta", fake_meta)

    await codex_backend._on_notification("turn/started", {
        "threadId": CHILD_TID, "turn": {"id": "t_child", "status": "inProgress"}})
    await codex_backend._on_notification("item/started", {
        "threadId": CHILD_TID, "turnId": "t_child",
        "item": {"type": "agentMessage", "id": "msg_c1", "text": ""}})
    await codex_backend._on_notification("item/agentMessage/delta", {
        "threadId": CHILD_TID, "turnId": "t_child", "itemId": "msg_c1", "delta": "子代理结论"})
    await codex_backend._on_notification("thread/tokenUsage/updated", {
        "threadId": CHILD_TID, "tokenUsage": {"last": {"totalTokens": 4096}, "modelContextWindow": 258400}})
    await codex_backend._on_notification("turn/completed", {
        "threadId": CHILD_TID, "turn": {"id": "t_child", "status": "completed"}})

    assert broadcast, "子代理事件必须广播"
    assert all(sid == MAIN_TID for sid, _ in broadcast), "子线程事件只能发到主会话频道"
    all_ops = [op for _, ops in broadcast for op in ops]
    # 除主会话自身 spawnAgent 工具帧收尾（frameId=tool:call_spawn_1）外，
    # 其余必须全部是 subagent.*；绝不允许子线程内容变成主对话 text/thinking/Bash 帧
    non_sub = [op for op in all_ops if not op["op"].startswith("subagent.")]
    assert all(op.get("frame", {}).get("frameId") == "tool:call_spawn_1"
               and op["op"] == "frame.upsert" for op in non_sub), \
        f"子线程内容不得广播成主对话帧: {all_ops}"
    kinds = [op["op"] for op in all_ops]
    assert "subagent.finished" in kinds
    fin = [op for op in all_ops if op["op"] == "subagent.finished"][0]
    assert fin["agent_id"] == AID
    assert fin["subagent_type"] == "reviewer"
    # 子代理 tokenUsage 不覆盖主会话 context_window
    assert main_sess.context_window == 0
    # 主会话原有 spawnAgent 工具帧被同步置为 done
    assert main_sess.translator.frames["tool:call_spawn_1"]["state"] == "done"
    # 子线程未因 turn/started 触发主会话 _turn_done
    assert main_sess.busy is True


def test_thread_started_registers_parent(monkeypatch):
    asyncio.run(_test_thread_started_registers_parent(monkeypatch))


async def _test_thread_started_registers_parent(monkeypatch):
    reg = CodexRegistry()
    monkeypatch.setattr(codex_backend, "registry", reg)
    monkeypatch.setattr(codex_backend, "_discover_child_from_rollout", lambda tid: ("", {}))
    monkeypatch.setattr(codex_backend.hub, "broadcast_ops", lambda sid, ops: _noop())
    await codex_backend._on_notification("thread/started", {
        "thread": {"id": CHILD_TID, "parentThreadId": MAIN_TID,
                   "agentRole": "explorer", "agentNickname": "swift-fox"}})
    assert reg.resolve_parent(CHILD_TID) == MAIN_TID
    parent = reg.get(MAIN_TID)
    assert parent.subagent_tracker.agent_threads[AID] == CHILD_TID
    assert parent.subagent_tracker.agent_meta[AID]["subagent_type"] == "explorer"


async def _noop():
    return None


def test_subagent_activity_item():
    tracker = CodexSubagentTracker(MAIN_TID)
    ops1 = tracker.handle_collab_item("item/started", {
        "type": "subAgentActivity", "id": "act1", "kind": "started",
        "agentThreadId": CHILD_TID, "agentPath": "/root/worker"})
    assert ops1[0]["op"] == "subagent.started"
    assert ops1[0]["agent_id"] == AID
    ops2 = tracker.handle_collab_item("item/completed", {
        "type": "subAgentActivity", "id": "act2", "kind": "completed",
        "agentThreadId": CHILD_TID, "agentPath": "/root/worker"})
    assert ops2[-1]["op"] == "subagent.finished"


def test_item_to_message_tool_history():
    m1 = _item_to_message({
        "type": "commandExecution", "id": "cmd1", "command": "pytest -q",
        "aggregatedOutput": "3 passed", "status": "completed"})
    assert m1 is not None
    assert m1["role"] == "tool"
    assert m1["tool_name"] == "Bash"
    assert m1["tool_done"] is True
    assert "$ pytest -q" in m1["content"][0]["text"]
    assert "3 passed" in m1["content"][0]["text"]

    m2 = _item_to_message(_collab_item("completed"))
    assert m2 is not None
    assert m2["role"] == "tool"
    assert m2["tool_name"] == "Agent"
    assert "只读排查认证模块" in m2["content"][0]["text"]


def test_main_turn_completed_keeps_subagent_running(monkeypatch):
    """缺陷 2 回归：主线程 turn/completed(completed) 不终结异步子代理，
    后续子线程 turn/started、item/*、turn/completed 正常发出事件与 finished。"""
    asyncio.run(_test_main_turn_completed_keeps_subagent_running(monkeypatch))


async def _test_main_turn_completed_keeps_subagent_running(monkeypatch):
    reg = CodexRegistry()
    monkeypatch.setattr(codex_backend, "registry", reg)
    monkeypatch.setattr(codex_backend, "_discover_child_from_rollout", lambda tid: ("", {}))
    reg.register_child(MAIN_TID, CHILD_TID, subagent_type="reviewer",
                       parent_tool_call_id="call_spawn_1")
    main_sess = reg.get(MAIN_TID)
    main_sess.busy = True
    main_sess.translator.handle("turn/started", {"threadId": MAIN_TID, "turn": {"id": "t_main"}})
    main_sess.translator.handle("item/started", {"threadId": MAIN_TID, "item": _collab_item()})
    main_sess.translator.handle("item/completed", {"threadId": MAIN_TID, "item": _collab_item("completed")})

    broadcast: list[tuple[str, list[dict]]] = []

    async def fake_broadcast(sid, ops):
        broadcast.append((sid, ops))

    async def fake_meta(sid, m):
        pass

    async def fake_work(sid, b):
        pass

    monkeypatch.setattr(codex_backend.hub, "broadcast_ops", fake_broadcast)
    monkeypatch.setattr(codex_backend.hub, "broadcast_meta", fake_meta)
    monkeypatch.setattr(codex_backend.hub, "work_changed", fake_work)
    monkeypatch.setattr(main_sess, "_turn_done", _noop)

    # 主线程正常完成：不得发 subagent.finished
    await codex_backend._on_notification("turn/completed", {
        "threadId": MAIN_TID, "turn": {"id": "t_main", "status": "completed"}})
    ops_main_done = [op for _, ops in broadcast for op in ops]
    assert not [op for op in ops_main_done if op["op"] == "subagent.finished"], ops_main_done
    assert AID not in reg.resolve_parent(CHILD_TID)
    assert MAIN_TID not in reg.child_to_parent  # 主线程不是任何人的子线程

    # 子线程随后执行并自行完成：事件必须完整送达且不被 finished 吞掉
    broadcast.clear()
    await codex_backend._on_notification("turn/started", {
        "threadId": CHILD_TID, "turn": {"id": "t_c1", "status": "inProgress"}})
    await codex_backend._on_notification("item/completed", {
        "threadId": CHILD_TID, "turnId": "t_c1",
        "item": {"type": "agentMessage", "id": "m_c1", "text": "子代理完成"}})
    await codex_backend._on_notification("turn/completed", {
        "threadId": CHILD_TID, "turn": {"id": "t_c1", "status": "completed"}})
    ops_child = [op for _, ops in broadcast for op in ops]
    kinds = [op["op"] for op in ops_child]
    assert "subagent.event" in kinds
    assert "subagent.finished" in kinds
    assert kinds.index("subagent.event") < kinds.index("subagent.finished")
    # 除子代理自身事件与主会话 spawnAgent 工具帧闭合外，无其他主对话帧
    non_sub = [op for op in ops_child if not op["op"].startswith("subagent.")]
    assert all(op["op"] == "frame.upsert"
               and op["frame"]["frameId"] == "tool:call_spawn_1"
               and op["frame"]["state"] == "done" for op in non_sub), ops_child
    assert [op for op in ops_child if op["op"] == "subagent.event"][0]["event"]["text"] == "子代理完成"


def test_child_multi_turn_resume_and_parent_id_preserved():
    """缺陷 3+4 回归：第 1 轮 finished 后，sendInput / 新 turn/started 触发第 2 轮
    重新 started 并继续收事件；嵌套 wait/sendInput 不覆盖原始 spawn parent id。"""
    tracker = CodexSubagentTracker(MAIN_TID)
    # 主会话 spawnAgent 启动子代理
    tracker.handle_collab_item("item/started", _collab_item())
    tracker.handle_collab_item("item/completed", _collab_item("completed"))

    # 第 1 轮执行并完成
    ops_t1, _ = tracker.handle_child_notification(CHILD_TID, "turn/started", {"turn": {"id": "t1"}})
    assert [o["op"] for o in ops_t1] == []  # 已 started，不重复
    tracker.handle_child_notification(CHILD_TID, "item/completed", {
        "item": {"type": "agentMessage", "id": "m1", "text": "第一轮结论"}})
    ops_done1, _ = tracker.handle_child_notification(CHILD_TID, "turn/completed", {"turn": {"id": "t1", "status": "completed"}})
    assert ops_done1[-1]["op"] == "subagent.finished"
    assert tracker.ops.states[AID]["finished"] is True

    # 子线程内部嵌套 wait/sendInput：不得覆盖主会话原始 spawn 的 parent_tool_call_id
    tracker.handle_child_notification(CHILD_TID, "item/started", {
        "item": {"type": "collabAgentToolCall", "id": "inner_wait_1", "tool": "wait",
                 "senderThreadId": CHILD_TID, "receiverThreadIds": [CHILD_TID],
                 "agentsStates": {}, "status": "inProgress"}})
    assert tracker.agent_meta[AID]["parent_tool_call_id"] == "call_spawn_1"

    # 主会话发起 sendInput 续跑 → 重新发 subagent.started
    resume_item = {
        "type": "collabAgentToolCall", "id": "call_send_2", "tool": "sendInput",
        "senderThreadId": MAIN_TID, "receiverThreadIds": [CHILD_TID],
        "prompt": "继续深入排查", "status": "inProgress",
        "agentsStates": {CHILD_TID: {"status": "running", "message": None}},
    }
    ops_resume = tracker.handle_collab_item("item/started", resume_item)
    assert [o["op"] for o in ops_resume] == ["subagent.started"]
    assert ops_resume[0]["agent_id"] == AID
    assert ops_resume[0]["parent_tool_call_id"] == "call_spawn_1"
    assert tracker.ops.states[AID]["finished"] is False
    assert CHILD_TID not in tracker._finished_children

    # 第 2 轮 turn/started（即使未走 sendInput、直接子线程 turn/started 也要重启）
    tracker.ops.finish(AID)
    ops_t2, _ = tracker.handle_child_notification(CHILD_TID, "turn/started", {"turn": {"id": "t2"}})
    assert [o["op"] for o in ops_t2] == ["subagent.started"]
    ops_t2_ev, _ = tracker.handle_child_notification(CHILD_TID, "item/completed", {
        "item": {"type": "agentMessage", "id": "m2", "text": "第二轮结论"}})
    assert len(ops_t2_ev) == 1 and ops_t2_ev[0]["event"]["text"] == "第二轮结论"

    # 迟到的第 1 轮 turn/completed 不得终结第 2 轮
    ops_late, _ = tracker.handle_child_notification(CHILD_TID, "turn/completed", {"turn": {"id": "t1", "status": "completed"}})
    assert ops_late == []
    assert tracker.ops.states[AID]["finished"] is False

    # 第 2 轮正常完成：主会话原始 spawnAgent 工具帧可闭合
    ops_done2, _ = tracker.handle_child_notification(CHILD_TID, "turn/completed", {"turn": {"id": "t2", "status": "completed"}})
    assert ops_done2[-1]["op"] == "subagent.finished"
    frames = {"tool:call_spawn_1": {"frameId": "tool:call_spawn_1", "kind": "tool", "state": "running"}}
    sync_ops = tracker.sync_tool_frames(frames, ["tool:call_spawn_1"])
    assert len(sync_ops) == 1 and frames["tool:call_spawn_1"]["state"] == "done"


def test_rest_agent_turns_codex(monkeypatch):
    asyncio.run(_test_rest_agent_turns_codex(monkeypatch))


async def _test_rest_agent_turns_codex(monkeypatch):
    reg = CodexRegistry()
    reg.register_child(MAIN_TID, CHILD_TID, subagent_type="reviewer",
                       parent_tool_call_id="call_spawn_1")
    monkeypatch.setattr(codex_backend, "registry", reg)
    monkeypatch.setattr(backend, "is_codex", lambda: True)

    class FakeRpc:
        async def call(self, method, params):
            assert method == "thread/items/list"
            assert params["threadId"] == CHILD_TID
            return {"data": [
                {"turnId": "t1", "item": {"type": "userMessage", "id": "u1",
                                          "content": [{"type": "text", "text": "审查 diff"}]}},
                {"turnId": "t1", "item": {"type": "agentMessage", "id": "a1", "text": "无阻断问题"}},
            ]}

    monkeypatch.setattr(codex_backend, "rpc", FakeRpc())
    app = FastAPI()
    app.include_router(api_interactions.router)
    client = TestClient(app, base_url="http://127.0.0.1")
    body = client.get(f"/api/v1/sessions/{MAIN_TID}/agents/{AID}/turns").json()
    assert body["code"] == 0, body
    turns = body["data"]["turns"]
    assert len(turns) == 1
    assert turns[0]["agent_id"] == AID
    assert turns[0]["readonly"] is True
    assert [it["text"] for it in turns[0]["items"]] == ["审查 diff", "无阻断问题"]

    # 未知子代理 → 40404
    miss = client.get(f"/api/v1/sessions/{MAIN_TID}/agents/unknown123/turns").json()
    assert miss["code"] == 40404
