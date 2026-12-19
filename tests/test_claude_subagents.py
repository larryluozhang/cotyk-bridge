"""FEAT-UNIFIED-SUBAGENTS：Claude Code Task/Agent 翻译、异步轮询与 /turns 读取。

覆盖：
1. Agent/Task tool_use 摘要取 input.description（不截断原始 JSON）。
2. 同步 completed toolUseResult → subagent.started + event + finished，工具帧 done。
3. 异步 async_launched toolUseResult → subagent.started，工具帧保持 running；
   poll() 读到 meta.finished:true / 末行 end_turn 后发 subagent.finished。
4. read_subagent_records 归一 user/thinking/text/tool 记录；REST 路由返回
   data={turns, has_more}，缺失子代理返回 code=40404，主会话不受污染。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from bridge import api_interactions, backend, claude_subagents
from bridge.claude_subagents import ClaudeSubagentTracker, read_subagent_records
from bridge.translate import Translator, summarize_input

SID = "11111111-2222-3333-4444-555555555555"
AID = "a1234567890abcdef"


def _seed_claude_session(root: Path) -> Path:
    proj = root / "-tmp-demo"
    sdir = proj / SID
    (sdir / "subagents").mkdir(parents=True)
    (proj / f"{SID}.jsonl").write_text(
        json.dumps({"type": "user", "uuid": "m1", "timestamp": "2026-12-19T04:00:00Z",
                    "message": {"role": "user", "content": "主会话问题"}}) + "\n",
        encoding="utf-8")
    return sdir


def _write_agent_files(sdir: Path, aid: str = AID, finished: bool = False) -> Path:
    sub = sdir / "subagents"
    meta = {"agentType": "Explore", "description": "只读排查布局",
            "toolUseId": "tool_1", "spawnDepth": 1}
    if finished:
        meta["finished"] = True
    (sub / f"agent-{aid}.meta.json").write_text(json.dumps(meta), encoding="utf-8")
    lines = [
        {"type": "user", "uuid": "u1", "agentId": aid, "isSidechain": True,
         "timestamp": "2026-12-19T04:00:01Z",
         "message": {"role": "user", "content": "排查目录结构"}},
        {"type": "assistant", "uuid": "a1", "agentId": aid, "isSidechain": True,
         "timestamp": "2026-12-19T04:00:02Z",
         "message": {"role": "assistant", "stop_reason": "tool_use",
                     "usage": {"input_tokens": 100, "cache_read_input_tokens": 50, "output_tokens": 20},
                     "content": [
                         {"type": "thinking", "thinking": "先列目录"},
                         {"type": "tool_use", "id": "t_bash", "name": "Bash",
                          "input": {"command": "ls"}},
                     ]}},
        {"type": "user", "uuid": "u2", "agentId": aid, "isSidechain": True,
         "timestamp": "2026-12-19T04:00:03Z",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "t_bash", "content": "bridge/\ntests/"}]}},
    ]
    if finished:
        lines.append({
            "type": "assistant", "uuid": "a2", "agentId": aid, "isSidechain": True,
            "timestamp": "2026-12-19T04:00:04Z",
            "message": {"role": "assistant", "stop_reason": "end_turn",
                        "usage": {"input_tokens": 200, "output_tokens": 40},
                        "content": [{"type": "text", "text": "排查完成：两个目录"}]}})
    p = sub / f"agent-{aid}.jsonl"
    p.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    return p


def test_summarize_agent_uses_description_not_raw_json():
    s = summarize_input("Agent", {"description": "调研协议", "subagent_type": "Explore",
                                  "prompt": "很长很长的提示词" * 50})
    assert s == "调研协议"
    s2 = summarize_input("Task", {"subagent_type": "coder", "prompt": "第一行任务\n第二行"})
    assert s2 == "[coder] 第一行任务"
    assert "{" not in s2


def test_sync_agent_completed_emits_lifecycle():
    tr = Translator(subagent_tracker=ClaudeSubagentTracker(SID))
    ops1, _ = tr.feed({"type": "assistant", "message": {"id": "m1", "content": [
        {"type": "tool_use", "id": "tool_1", "name": "Agent",
         "input": {"description": "同步排查", "subagent_type": "Explore", "prompt": "..."}}]}})
    tool_frame = [o for o in ops1 if o["op"] == "frame.upsert"][0]["frame"]
    assert tool_frame["display"]["summary"] == "同步排查"
    assert tool_frame["state"] == "running"

    ops2, _ = tr.feed({"type": "user",
                       "message": {"role": "user", "content": [
                           {"type": "tool_result", "tool_use_id": "tool_1", "content": "结论"}]},
                       "toolUseResult": {
                           "status": "completed", "agentId": AID, "agentType": "Explore",
                           "content": [{"type": "text", "text": "结论"}],
                           "usage": {"input_tokens": 300, "output_tokens": 60}}})
    kinds = [o["op"] for o in ops2]
    assert "subagent.started" in kinds
    assert "subagent.finished" in kinds
    fin = [o for o in ops2 if o["op"] == "subagent.finished"][0]
    assert fin["agent_id"] == AID
    assert fin["subagent_type"] == "Explore"
    assert fin["parent_tool_call_id"] == "tool_1"
    assert fin["usage"]["context_tokens"] == 300
    tf2 = [o for o in ops2 if o["op"] == "frame.upsert"][0]["frame"]
    assert tf2["state"] == "done"


def test_async_agent_keeps_tool_running_then_poll_finishes(tmp_path):
    root = tmp_path / "projects"
    sdir = _seed_claude_session(root)
    p = _write_agent_files(sdir, finished=False)

    tracker = ClaudeSubagentTracker(SID, projects_root=root)
    tr = Translator(subagent_tracker=tracker)
    tr.feed({"type": "assistant", "message": {"id": "m1", "content": [
        {"type": "tool_use", "id": "tool_1", "name": "Agent",
         "input": {"description": "后台排查", "subagent_type": "Explore", "prompt": "..."}}]}})
    ops2, _ = tr.feed({"type": "user",
                       "message": {"role": "user", "content": [
                           {"type": "tool_result", "tool_use_id": "tool_1",
                            "content": "Async agent launched: " + AID}]},
                       "toolUseResult": {"status": "async_launched", "isAsync": True,
                                         "agentId": AID}})
    kinds2 = [o["op"] for o in ops2]
    assert "subagent.started" in kinds2
    assert "subagent.finished" not in kinds2
    tf = [o for o in ops2 if o["op"] == "frame.upsert"][0]["frame"]
    assert tf["state"] == "running"
    assert "后台排查" in tf["display"]["summary"]

    # 后台运行中：poll 出 thinking / tool_use，但不 finished
    ops3 = tracker.poll()
    kinds3 = [o["op"] for o in ops3]
    assert "subagent.event" in kinds3
    assert "subagent.finished" not in kinds3
    assert tracker.has_running()

    # 子代理完成：追加 end_turn 行 + meta.finished=true
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps({
            "type": "assistant", "uuid": "a9", "agentId": AID,
            "message": {"role": "assistant", "stop_reason": "end_turn",
                        "usage": {"input_tokens": 500, "output_tokens": 90},
                        "content": [{"type": "text", "text": "最终报告"}]}}) + "\n")
    meta_path = sdir / "subagents" / f"agent-{AID}.meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["finished"] = True
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    ops4 = tracker.poll()
    kinds4 = [o["op"] for o in ops4]
    assert kinds4 == ["subagent.event", "subagent.finished"]
    assert ops4[-1]["usage"]["context_tokens"] == 500
    assert not tracker.has_running()
    assert tracker.poll() == []


def test_translator_auto_binds_session_and_polls_async(tmp_path, monkeypatch):
    """无外部注入（ClaudeSession 原样 Translator()）：feed 自动绑定 session_id，
    result 帧后自起后台轮询并广播 subagent.finished。"""
    import asyncio
    from bridge.ws import hub

    root = tmp_path / "projects"
    sdir = _seed_claude_session(root)
    p = _write_agent_files(sdir, finished=False)
    monkeypatch.setattr(claude_subagents, "CLAUDE_PROJECTS", root)

    broadcast: list[tuple[str, list[dict]]] = []
    busy: list[tuple[str, bool]] = []

    async def fake_ops(sid, ops):
        broadcast.append((sid, ops))

    async def fake_busy(sid, b):
        busy.append((sid, b))

    async def scenario():
        monkeypatch.setattr(hub, "broadcast_ops", fake_ops)
        monkeypatch.setattr(hub, "work_changed", fake_busy)
        tr = Translator()  # 与 bridge/claude_proc.py 生产实例化完全一致
        tr.feed({"type": "assistant", "session_id": SID,
                 "message": {"id": "m1", "content": [
                     {"type": "tool_use", "id": "tool_1", "name": "Agent",
                      "input": {"description": "后台排查", "subagent_type": "Explore"}}]}})
        tr.feed({"type": "user", "session_id": SID,
                 "message": {"role": "user", "content": [
                     {"type": "tool_result", "tool_use_id": "tool_1", "content": "launched"}]},
                 "toolUseResult": {"status": "async_launched", "agentId": AID}})
        assert tr.subagent_tracker is not None
        ops_res, _ = tr.feed({"type": "result", "session_id": SID, "subtype": "success"})
        assert any(o["op"] == "turn.upsert" for o in ops_res)
        assert tr._subagent_poll_task is not None

        # 子代理落盘完成 → 后台轮询捕获并广播 finished
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps({
                "type": "assistant", "uuid": "a9", "agentId": AID,
                "message": {"role": "assistant", "stop_reason": "end_turn",
                            "usage": {"input_tokens": 500, "output_tokens": 90},
                            "content": [{"type": "text", "text": "最终报告"}]}}) + "\n")
        meta_path = sdir / "subagents" / f"agent-{AID}.meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["finished"] = True
        meta_path.write_text(json.dumps(meta), encoding="utf-8")

        for _ in range(40):
            if any(op["op"] == "subagent.finished"
                   for _, ops in broadcast for op in ops):
                break
            await asyncio.sleep(0.1)
        if tr._subagent_poll_task is not None:
            await tr._subagent_poll_task

        flat = [op for _, ops in broadcast for op in ops]
        assert any(op["op"] == "subagent.finished" and op["agent_id"] == AID
                   for op in flat), flat
        assert all(sid == SID for sid, _ in broadcast)
        assert (SID, False) in busy

    asyncio.run(scenario())


def test_read_subagent_records_and_rest_route(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    sdir = _seed_claude_session(root)
    _write_agent_files(sdir, finished=True)
    monkeypatch.setattr(claude_subagents, "CLAUDE_PROJECTS", root)
    monkeypatch.setattr(backend, "is_codex", lambda: False)
    monkeypatch.setattr(backend, "is_kimi", lambda: False)

    res = read_subagent_records(SID, AID)
    assert res is not None
    _, records, meta = res
    assert meta["subagent_type"] == "Explore"
    assert meta["usage"]["context_tokens"] == 200
    roles = [r["role"] for r in records]
    assert roles == ["user", "thinking", "tool", "assistant"]
    assert records[2]["tool_done"] is True
    assert "bridge/" in records[2]["content"][0]["text"]

    app = FastAPI()
    app.include_router(api_interactions.router)
    client = TestClient(app, base_url="http://127.0.0.1")
    resp = client.get(f"/api/v1/sessions/{SID}/agents/{AID}/turns")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    turns = body["data"]["turns"]
    assert len(turns) == 1
    assert turns[0]["readonly"] is True
    assert turns[0]["agent_id"] == AID
    types_seen = [it["type"] for it in turns[0]["items"]]
    assert types_seen == ["user_message", "thinking", "tool_call", "assistant_message"]

    # 缺失子代理 → 40404
    miss = client.get(f"/api/v1/sessions/{SID}/agents/nope123/turns").json()
    assert miss["code"] == 40404

    # 主会话历史不被子代理污染
    from bridge import jsonl_store
    monkeypatch.setattr(jsonl_store, "CLAUDE_PROJECTS", root)
    main_resp = client.get(f"/api/v1/sessions/{SID}/agents/main/turns").json()
    texts = [it["text"] for t in main_resp["data"]["turns"] for it in t["items"]]
    assert "主会话问题" in texts
    assert "排查目录结构" not in texts
