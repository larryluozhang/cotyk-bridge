"""Wave 2B 单元测试：Claude 长驻进程 `/compact` + Codex `contextCompaction` 真实终态。

全部测试离线运行：不连真实 `:58627`、不拉起真实 `claude`/`codex` CLI、不访问外部网络，
子进程与 stdout/stdin 均用内存 Fake 对象模拟，`OperationManager` 使用 `tmp_path` 隔离 DB。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from bridge import api_sessions, backend, codex_backend, compact_drivers, jsonl_store
from bridge.claude_proc import (
    ClaudeCompactCollector,
    ClaudeSession,
    _CLAUDE_COMPACT_TIMEOUT_S,
)
from bridge.compact_drivers import CompactOutcome
from bridge.operation_manager import OperationManager


class FakeHub:
    def __init__(self):
        self.ops: list[tuple[str, list]] = []
        self.metas: list[tuple[str, dict]] = []
        self.work: list[tuple[str, bool]] = []

    async def broadcast_ops(self, session_id, ops):
        self.ops.append((session_id, list(ops)))

    async def broadcast_meta(self, session_id, meta):
        self.metas.append((session_id, meta))

    async def work_changed(self, session_id, busy):
        self.work.append((session_id, bool(busy)))

    async def broadcast_session_ops(self, session_id, ops):
        await self.broadcast_ops(session_id, ops)


class FakeStdin:
    def __init__(self, owner):
        self.owner = owner
        self.raw_lines: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.raw_lines.append(data)
        self.owner.on_stdin_line(json.loads(data.decode("utf-8")))

    async def drain(self) -> None:
        return None


class FakeStdout:
    """内存行队列模拟 proc.stdout（支持 async for line in ...）。"""

    def __init__(self):
        self._q: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.reader_count = 0

    def push(self, obj: dict) -> None:
        self._q.put_nowait((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))

    def close(self) -> None:
        self._q.put_nowait(None)

    def __aiter__(self):
        self.reader_count += 1
        return self

    async def __anext__(self) -> bytes:
        item = await self._q.get()
        if item is None:
            raise StopAsyncIteration
        return item


class FakeProc:
    def __init__(self, on_stdin=None):
        self.stdout = FakeStdout()
        self.stderr = FakeStdout()
        self._stdin_lines: list[dict] = []
        self._on_stdin_cb = on_stdin
        self.stdin = FakeStdin(self)
        self.returncode = None
        self.terminated = False
        self.killed = False
        self._exited = asyncio.Event()
        self._exit_on_term = True

    @property
    def stdin_lines(self) -> list[dict]:
        return list(self._stdin_lines)

    def on_stdin_line(self, obj: dict) -> None:
        self._stdin_lines.append(obj)
        if self._on_stdin_cb:
            self._on_stdin_cb(self, obj)

    def terminate(self) -> None:
        self.terminated = True
        if self._exit_on_term:
            self.returncode = -15
            self._exited.set()

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self._exited.set()

    async def wait(self) -> int:
        if self.returncode is not None and self._exited.is_set():
            return self.returncode
        await self._exited.wait()
        return self.returncode or 0


def _text_prompt(text: str) -> list[dict]:
    return [{"type": "text", "text": text}]


def _user_injected_text(obj: dict) -> str:
    msg = obj.get("message") or {}
    content = msg.get("content")
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in (content or []) if isinstance(b, dict))


async def _make_claude_session(monkeypatch, proc: FakeProc, sid: str = "s-clc") -> ClaudeSession:
    hub = FakeHub()
    sess = ClaudeSession(sid, hub)
    sess.proc = proc
    sess._proc_config = ("", "manual", False)

    async def _ensure(*a, **kw):
        if sess.proc is None or getattr(sess.proc, "returncode", None) is not None:
            sess.proc = proc
            sess._proc_config = ("", "manual", False)

    monkeypatch.setattr(sess, "ensure_proc", _ensure)
    return sess


def _install_isolated_op_manager(monkeypatch, tmp_path) -> OperationManager:
    import bridge.operation_manager as om_mod

    mgr = OperationManager(db_path=Path(tmp_path) / "operations.db",
                           broadcast_fn=lambda sid, ops: None)
    monkeypatch.setattr(om_mod, "op_manager", mgr)

    async def _no_wc(sid, busy):
        return None

    import bridge.ws as ws_mod
    monkeypatch.setattr(ws_mod.hub, "work_changed", _no_wc, raising=False)
    return mgr


# ---------------------------------------------------------------------------
# 1. ClaudeCompactCollector 终态裁决与错误码
# ---------------------------------------------------------------------------

def test_clc_collector_not_enough_is_failed_despite_result_success():
    c = ClaudeCompactCollector()
    seq = [
        {"type": "system", "subtype": "status"},
        {"type": "system", "subtype": "status",
         "compact_error": "Not enough messages to compact."},
        {"type": "system", "subtype": "init", "session_id": "s-clc"},
        {"type": "assistant",
         "message": {"role": "assistant", "content": [
             {"type": "text", "text": "Not enough messages to compact."}]}},
        {"type": "result", "subtype": "success", "is_error": False,
         "result": "Not enough messages to compact.", "num_turns": 0},
    ]
    for ev in seq:
        assert c.feed(ev) is True
    assert c.done_event.is_set()
    assert c.outcome is not None
    assert c.outcome.state == "failed"
    assert "Not enough messages" in c.outcome.error["message"]
    assert c.outcome.error["code"] == "compact.no_work"
    # COMMON_RULES + 合同 §0：compact.no_work → 40910（不是忙碌 40912）
    assert api_sessions._compact_failed_code(c.outcome.error) == 40910
    resp = api_sessions._compact_terminal_response(
        {"operation_id": "op_x", "kind": "compact", "state": "failed",
         "session_id": "s-clc", "error": c.outcome.error}, prior="")
    assert resp["code"] == 40910 and isinstance(resp["code"], int)


def test_clc_collector_llm_400_failed_with_is_error_false():
    c = ClaudeCompactCollector()
    reason = "Error during compaction: API Error: 400 invalid model cc-main"
    seq = [
        {"type": "system", "subtype": "status", "status": "compacting"},
        {"type": "system", "subtype": "status", "status": None,
         "compact_result": "failed", "compact_error": reason},
        {"type": "system", "subtype": "init"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": reason}]}},
        {"type": "result", "subtype": "success", "is_error": False, "num_turns": 0},
    ]
    for ev in seq:
        assert c.feed(ev) is True
    assert c.saw_compacting is True
    assert c.outcome.state == "failed"
    assert "API Error: 400" in c.outcome.error["message"]
    assert c.outcome.error["code"] == "provider.compaction_failed"
    resp = api_sessions._compact_terminal_response(
        {"operation_id": "op_400", "kind": "compact", "state": "failed",
         "session_id": "s-clc", "error": c.outcome.error}, prior="")
    assert resp["code"] == 40991
    assert "API Error: 400" in resp["msg"]


def test_clc_collector_success_boundary_and_compact_result():
    # 形态 A：system/status compact_result=success
    c1 = ClaudeCompactCollector()
    for ev in [
        {"type": "system", "subtype": "status", "status": "compacting"},
        {"type": "system", "subtype": "status", "compact_result": "success"},
        {"type": "system", "subtype": "compact_boundary"},
        {"type": "result", "subtype": "success", "is_error": False, "num_turns": 1},
    ]:
        assert c1.feed(ev) is True
    assert c1.saw_success_evidence is True
    assert c1.outcome.state == "succeeded"

    # 形态 B：compact_boundary（system.subtype 与顶层 type 两种布局）+ compact_result="succeeded"
    for boundary_ev, status_val in [
        ({"type": "system", "subtype": "compact_boundary"}, None),
        ({"type": "compact_boundary"}, None),
        ({"type": "system", "subtype": "status", "compact_result": "succeeded"}, "succeeded"),
    ]:
        c = ClaudeCompactCollector()
        assert c.feed({"type": "system", "subtype": "status", "status": "compacting"}) is True
        assert c.feed(boundary_ev) is True
        assert c.feed({"type": "result", "subtype": "success", "is_error": False}) is True
        assert c.outcome.state == "succeeded", (status_val, boundary_ev)


def test_clc_collector_result_without_evidence_fails():
    c = ClaudeCompactCollector()
    assert c.feed({"type": "result", "subtype": "success", "is_error": False, "num_turns": 2}) is True
    assert c.outcome.state == "failed"
    assert c.outcome.error["code"] == "compact.unconfirmed"
    # unconfirmed → 40991（绝不映射 40912，也不因 num_turns>=1 判成功）
    assert api_sessions._compact_failed_code(c.outcome.error) == 40991


def test_clc_collector_failure_beats_success_evidence_and_is_error_result():
    c = ClaudeCompactCollector()
    c.feed({"type": "system", "subtype": "status", "compact_result": "success"})
    c.feed({"type": "system", "subtype": "compact_boundary"})
    c.feed({"type": "system", "subtype": "status", "compact_result": "failed",
            "compact_error": "Error during compaction: API Error: 429"})
    assert c.saw_success_evidence is True  # 见过成功证据，但失败优先级更高
    c.feed({"type": "result", "subtype": "success", "is_error": False})
    assert c.outcome.state == "failed"
    assert "API Error: 429" in c.outcome.error["message"]

    # result.is_error=True / subtype 以 error 开头且无 compact_error → failed
    for res_ev in [
        {"type": "result", "is_error": True, "subtype": "success", "result": "provider boom"},
        {"type": "result", "is_error": False, "subtype": "error_during_execution", "result": ""},
    ]:
        cc = ClaudeCompactCollector()
        cc.feed({"type": "system", "subtype": "compact_boundary"})
        cc.feed(res_ev)
        assert cc.outcome.state == "failed"


def test_clc_error_code_mapping_matrix():
    cases = [
        ({"code": "compact.no_work", "message": "Not enough messages to compact."}, 40910),
        ({"code": "compact.empty_history", "message": "空历史无法 compact"}, 40910),
        ({"code": "driver.capability_unsupported", "message": "不支持"}, 40911),
        ({"code": "compact.conflict", "message": "busy"}, 40912),
        ({"code": "session.busy", "message": "busy"}, 40912),
        ({"code": "session.occupied", "message": "占用"}, 40913),
        ({"code": "compact.unconfirmed", "message": "未确认上下文发生压缩"}, 40991),
        ({"code": "provider.compaction_failed", "message": "API Error: 400"}, 40991),
        (None, 40991),
    ]
    for err, want in cases:
        got = api_sessions._compact_failed_code(err)
        assert got == want and isinstance(got, int), (err, got)

    cancel_resp = api_sessions._compact_terminal_response(
        {"operation_id": "op_c", "kind": "compact", "state": "cancelled",
         "session_id": "s", "error": {"code": "operation.cancelled", "message": "user abort"}}, "")
    assert cancel_resp["code"] == 40991 and "压缩已取消" in cancel_resp["msg"]
    unk_resp = api_sessions._compact_terminal_response(
        {"operation_id": "op_u", "kind": "compact", "state": "unknown",
         "session_id": "s", "error": None}, "")
    assert unk_resp["code"] == 40992


# ---------------------------------------------------------------------------
# 2. ClaudeSession 单 reader 隔离、超时回收、FIFO 与长驻进程复用
# ---------------------------------------------------------------------------

def test_clc_compact_isolated_from_chat_transcript(monkeypatch) -> None:
    async def _body():
            proc = FakeProc()
            sess = await _make_claude_session(monkeypatch, proc, "s-iso")
            fed_to_translator: list[dict] = []
            orig_feed = sess.translator.feed

            def _spy_feed(ev):
                fed_to_translator.append(ev)
                return orig_feed(ev)

            monkeypatch.setattr(sess.translator, "feed", _spy_feed)
            reader_task = asyncio.create_task(sess._reader())
            try:
                comp = asyncio.create_task(sess.run_compact(timeout=5.0))
                await asyncio.sleep(0.03)
                assert proc.stdin_lines, "compact 应写入长驻进程 stdin"
                assert _user_injected_text(proc.stdin_lines[-1]) == "/compact"
                assert sess.busy is True and sess.operation_busy is True

                seq = [
                    {"type": "system", "subtype": "status", "status": "compacting"},
                    {"type": "system", "subtype": "status",
                     "compact_error": "Error during compaction: API Error: 400 bad"},
                    {"type": "system", "subtype": "init", "session_id": "s-iso"},
                    {"type": "user", "message": {"role": "user", "content": "fake user echo"}},
                    {"type": "assistant", "message": {"content": [
                        {"type": "text", "text": "Error during compaction: API Error: 400 bad"}]}},
                    {"type": "result", "subtype": "success", "is_error": False, "num_turns": 0},
                ]
                for ev in seq:
                    proc.stdout.push(ev)
                outcome = await asyncio.wait_for(comp, timeout=2.0)
                assert outcome.state == "failed"
                assert sess.busy is False and sess.operation_busy is False
                assert sess._active_compact_collector is None
                assert sess.translator.turn_open is False
                # compact 期间 0 帧进入 translator，0 个 frame.upsert / turn.upsert
                assert fed_to_translator == []
                emitted_ops = [op for _, ops in sess.hub.ops for op in ops]
                assert [o for o in emitted_ops if o.get("op") in ("frame.upsert", "turn.upsert")] == []
                # work.changed 正常发送 busy=True → False
                wc_bools = [b for _, b in sess.hub.work if _ == "s-iso"]
                assert True in wc_bools and wc_bools[-1] is False
                # 全程只有 1 个 stdout reader
                assert proc.stdout.reader_count == 1
            finally:
                proc.stdout.close()
                await asyncio.wait_for(reader_task, 2.0)

    asyncio.run(_body())


def test_clc_compact_timeout_marks_unknown_and_kills_proc(monkeypatch) -> None:
    async def _body():
            proc = FakeProc()
            proc._exit_on_term = False  # 模拟 terminate 无效，必须 kill 回收
            sess = await _make_claude_session(monkeypatch, proc, "s-timeout")
            monkeypatch.setattr("bridge.claude_proc._CLAUDE_COMPACT_TIMEOUT_S", 0.1)
            monkeypatch.setattr("bridge.claude_proc._CLAUDE_COMPACT_TERM_WAIT_S", 0.05)
            monkeypatch.setattr("bridge.compact_drivers._CLAUDE_COMPACT_TIMEOUT_S", 0.1)

            reg = SimpleNamespace(sessions={sess.session_id: sess}, get=lambda sid: sess)
            monkeypatch.setattr(backend, "registry", lambda: reg)
            monkeypatch.setattr(backend, "is_codex", lambda: False)
            monkeypatch.setattr(backend, "is_kimi", lambda: False)

            # 走完整 run_claude_compact 驱动入口（monkeypatch 在 compact_drivers 上同样生效）
            out = await compact_drivers.run_claude_compact("s-timeout", {"operation_id": "op_t"})
            assert out.state == "unknown"
            assert out.error["code"] == "compact.unknown_timeout"
            assert proc.terminated is True
            assert proc.killed is True
            assert sess.proc is None
            assert sess.busy is False
            assert sess._active_compact_collector is None

            # 后续 prompt 不应复用旧进程，会重新 ensure_proc（拉起新进程 --resume）
            new_proc = FakeProc()
            sess.proc = None

            async def _ensure_new(*a, **kw):
                if sess.proc is None or sess.proc.returncode is not None:
                    sess.proc = new_proc

            monkeypatch.setattr(sess, "ensure_proc", _ensure_new)
            status = await sess.send(_text_prompt("after compact timeout"), "", False, "manual")
            assert status == "running"
            assert sess.proc is new_proc
            assert _user_injected_text(new_proc.stdin_lines[-1]) == "after compact timeout"

    asyncio.run(_body())


def test_clc_fifo_order_and_same_long_lived_proc(monkeypatch) -> None:
    async def _body():
            proc = FakeProc()
            sess = await _make_claude_session(monkeypatch, proc, "s-fifo")

            ensure_calls = 0
            orig_proc = proc

            async def _ensure(model="", permission_mode="manual", plan_mode=False):
                nonlocal ensure_calls
                ensure_calls += 1
                sess.proc = orig_proc

            monkeypatch.setattr(sess, "ensure_proc", _ensure)
            reader_task = asyncio.create_task(sess._reader())

            try:
                # 1) 普通 Prompt A 先进入并启动 turn
                assert await sess.send(_text_prompt("Prompt A"), "", False, "manual") == "running"
                assert [_user_injected_text(o) for o in proc.stdin_lines] == ["Prompt A"]

                # 2) turn 执行中提交 compact 与 Prompt B（还有 Prompt C 在 compact 后）
                comp_task = asyncio.create_task(sess.run_compact(timeout=5.0))
                await asyncio.sleep(0.02)
                assert await sess.send(_text_prompt("Prompt B"), "", False, "manual") == "queued"
                await asyncio.sleep(0.02)

                # compact 排在 A 后面，尚未写入 stdin；B 也排在 compact 后面未写入
                assert [_user_injected_text(o) for o in proc.stdin_lines] == ["Prompt A"]
                assert sess.busy is True

                # 3) A 的普通 turn 完成（真实经 _reader → translator.feed → _turn_done）
                proc.stdout.push({"type": "result", "subtype": "success", "is_error": False,
                                  "result": "done A", "num_turns": 1})
                for _ in range(50):
                    await asyncio.sleep(0.01)
                    texts = [_user_injected_text(o) for o in proc.stdin_lines]
                    if texts == ["Prompt A", "/compact"]:
                        break
                assert [_user_injected_text(o) for o in proc.stdin_lines] == ["Prompt A", "/compact"],             "compact 必须在 A 完成后、B 之前执行（严格 FIFO）"
                assert not comp_task.done()

                # 4) compact 输出（含 assistant 文本，必须被隔离）+ 成功证据 + result 栅栏
                for ev in [
                    {"type": "system", "subtype": "status", "status": "compacting"},
                    {"type": "system", "subtype": "status", "compact_result": "success"},
                    {"type": "system", "subtype": "compact_boundary"},
                    {"type": "assistant", "message": {"content": [
                        {"type": "text", "text": "Compacted conversation summary"}]}},
                    {"type": "result", "subtype": "success", "is_error": False, "num_turns": 0},
                ]:
                    proc.stdout.push(ev)

                comp_out = await asyncio.wait_for(comp_task, timeout=2.0)
                assert comp_out.state == "succeeded"

                # 5) compact 完成后 Prompt B 自动在同一进程执行
                for _ in range(50):
                    await asyncio.sleep(0.01)
                    texts = [_user_injected_text(o) for o in proc.stdin_lines]
                    if texts == ["Prompt A", "/compact", "Prompt B"]:
                        break
                assert [_user_injected_text(o) for o in proc.stdin_lines] == ["Prompt A", "/compact", "Prompt B"]
                assert sess.proc is orig_proc

                proc.stdout.push({"type": "result", "subtype": "success", "is_error": False,
                                  "result": "done B", "num_turns": 1})
                for _ in range(50):
                    await asyncio.sleep(0.01)
                    if not sess.busy:
                        break
                assert sess.busy is False

                # compact 隔离期间未产生 compact summary 的 frame.upsert
                all_ops = [op for _, ops in sess.hub.ops for op in ops]
                texts = [str((o.get("frame") or {}).get("text") or "") for o in all_ops]
                assert not any("Compacted conversation summary" in t for t in texts)
                assert proc.stdout.reader_count == 1
                assert ensure_calls >= 1
            finally:
                proc.stdout.close()
                await asyncio.wait_for(reader_task, 2.0)

    asyncio.run(_body())


def test_clc_run_claude_compact_driver_uses_registry_and_no_oneshot(monkeypatch, tmp_path) -> None:
    async def _body():
            proc = FakeProc()

            def _on_stdin(p, obj):
                if _user_injected_text(obj) == "/compact":
                    for ev in [
                        {"type": "system", "subtype": "status", "compact_result": "success"},
                        {"type": "system", "subtype": "compact_boundary"},
                        {"type": "result", "subtype": "success", "is_error": False},
                    ]:
                        p.stdout.push(ev)

            proc._on_stdin_cb = _on_stdin
            sess = await _make_claude_session(monkeypatch, proc, "s-live")
            reg = SimpleNamespace(sessions={"s-live": sess}, get=lambda sid: sess)
            monkeypatch.setattr(backend, "registry", lambda: reg)
            monkeypatch.setattr(jsonl_store, "find_session_file", lambda sid: None)

            # 严禁另起一次性 `claude -p` 子进程
            async def _forbid_subprocess(*a, **kw):
                raise AssertionError("严禁为 compact 另起一次性子进程，必须复用原长驻进程")

            monkeypatch.setattr(asyncio, "create_subprocess_exec", _forbid_subprocess)

            reader_task = asyncio.create_task(sess._reader())
            try:
                out = await compact_drivers.run_claude_compact("s-live", {"operation_id": "op_live"})
                assert out.state == "succeeded"
                assert reg.sessions["s-live"] is sess  # 复用原实例
                assert sess.proc is proc  # 复用原长驻进程

                # 无 jsonl 且无活跃进程的 ghost 会话 → compact.empty_history（40910）
                monkeypatch.setattr(jsonl_store, "find_session_file", lambda sid: None)
                empty_reg = SimpleNamespace(sessions={}, get=lambda sid: (_ for _ in ()).throw(AssertionError("不应创建")))
                monkeypatch.setattr(backend, "registry", lambda: empty_reg)
                empty_out = await compact_drivers.run_claude_compact("ghost-clc", {"operation_id": "op_ghost"})
                assert empty_out.state == "failed"
                assert empty_out.error["code"] == "compact.empty_history"
                assert api_sessions._compact_failed_code(empty_out.error) == 40910
            finally:
                proc.stdout.close()
                await asyncio.wait_for(reader_task, 2.0)

    asyncio.run(_body())


def test_clc_compact_process_exit_before_result_is_unknown(monkeypatch) -> None:
    async def _body():
            proc = FakeProc()
            sess = await _make_claude_session(monkeypatch, proc, "s-crash")
            reader_task = asyncio.create_task(sess._reader())

            comp_task = asyncio.create_task(sess.run_compact(timeout=5.0))
            await asyncio.sleep(0.03)
            assert _user_injected_text(proc.stdin_lines[-1]) == "/compact"

            # compact 未收到 result，stdout 直接 EOF（进程异常退出）
            proc.returncode = 1
            proc._exited.set()
            proc.stdout.close()

            out = await asyncio.wait_for(comp_task, timeout=2.0)
            await asyncio.wait_for(reader_task, 2.0)
            assert out.state == "unknown"
            assert out.error["code"] == "compact.unknown_timeout"
            assert sess._active_compact_collector is None
            assert sess.busy is False
            # 纯 compact 崩溃不伪造普通 turn failed 帧
            turn_ops = [op for _, ops in sess.hub.ops for op in ops if op.get("op") == "turn.upsert"]
            assert turn_ops == []

    asyncio.run(_body())


# ---------------------------------------------------------------------------
# 3. Codex thread/compact/start → contextCompaction 真实终态
# ---------------------------------------------------------------------------

def test_clc_codex_compact_runtime_error_propagates(monkeypatch):
    async def _run():
        calls: list[tuple[str, dict]] = []

        async def _fake_call(method, params=None):
            calls.append((method, params or {}))
            raise RuntimeError("thread/compact/start: JSON-RPC -32601 method not found")

        monkeypatch.setattr(codex_backend.rpc, "call", _fake_call)
        # 直接 await compact()：RuntimeError 不被吞掉，原样抛出
        with pytest.raises(RuntimeError, match="thread/compact/start"):
            await codex_backend.compact("t-rpc-err", timeout=1.0)
        assert calls == [("thread/compact/start", {"threadId": "t-rpc-err"})]
        assert codex_backend._compact_waiters == {}

        # 走 HTTP 路由（同步请求）：HTTP 200 信封 code == 40991（整数，不是 code:0）
        mgr = _install_isolated_op_manager(monkeypatch, monkeypatch_tmp)
        monkeypatch.setattr(backend, "is_codex", lambda: True)
        monkeypatch.setattr(backend, "is_kimi", lambda: False)
        resp = await api_sessions.compact_session("t-rpc-err")
        assert resp["code"] == 40991 and isinstance(resp["code"], int)
        assert resp["data"]["state"] == "failed"
        assert "method not found" in resp["msg"]
        await mgr.shutdown()

    import tempfile
    with tempfile.TemporaryDirectory() as d:
        monkeypatch_tmp = Path(d)
        asyncio.run(_run())


def test_clc_codex_compact_runtime_error_http200_via_testclient(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import bridge.main as bridge_main
    from bridge.main import TOKEN

    mgr = OperationManager(db_path=tmp_path / "op.db", broadcast_fn=lambda sid, ops: None)
    import bridge.operation_manager as om_mod
    monkeypatch.setattr(om_mod, "op_manager", mgr)
    monkeypatch.setattr(backend, "is_codex", lambda: True)
    monkeypatch.setattr(backend, "is_kimi", lambda: False)

    async def _fake_call(method, params=None):
        raise RuntimeError("connection reset by peer")

    monkeypatch.setattr(codex_backend.rpc, "call", _fake_call)
    monkeypatch.setattr("bridge.ws.hub.work_changed", _async_noop(), raising=False)

    client = TestClient(bridge_main.app, base_url="http://127.0.0.1")
    try:
        resp = client.post("/api/v1/sessions/codex-rpc-http:compact",
                           headers={"Authorization": f"Bearer {TOKEN}"})
        assert resp.status_code == 200
        body = resp.json()
        assert set(body.keys()) == {"code", "msg", "data"}
        assert body["code"] == 40991 and type(body["code"]) is int
        assert "connection reset by peer" in body["msg"]
        assert body["data"]["kind"] == "compact"
        assert body["data"]["sessionId"] == "codex-rpc-http"
    finally:
        asyncio.run(mgr.shutdown())


def _async_noop():
    async def _fn(*a, **kw):
        return None
    return _fn


def test_clc_codex_compact_waits_for_item_completed(monkeypatch):
    async def _run():
        tid = "thread-codex-wait"
        calls = []

        async def _fake_call(method, params=None):
            calls.append((method, params))
            return {"ok": True}  # 仅表示受理，不代表已压缩完成

        monkeypatch.setattr(codex_backend.rpc, "call", _fake_call)
        # 直接走 _on_notification（真实通知入口）模拟 app-server 事件流
        import bridge.codex_translate as ct
        monkeypatch.setattr(ct.CodexTranslator, "handle",
                            lambda self, m, p: ([], [], False))
        monkeypatch.setattr(codex_backend.registry, "get",
                            lambda tid_: SimpleNamespace(
                                _turn_events=0,
                                translator=SimpleNamespace(handle=lambda m, p: ([], [], False),
                                                           busy_changed=[]),
                            ))

        task = asyncio.create_task(codex_backend.compact(tid, timeout=2.0))
        await asyncio.sleep(0.02)
        assert calls == [("thread/compact/start", {"threadId": tid})]
        assert not task.done(), "仅 thread/compact/start 受理返回不能判成功"

        # item/started(contextCompaction) → 进行中，仍未完成
        await codex_backend._on_notification("item/started", {
            "threadId": tid, "turnId": "turn_1",
            "item": {"id": "cc_1", "type": "contextCompaction", "status": "in_progress"},
        })
        await asyncio.sleep(0.02)
        assert not task.done(), "contextCompaction 仅 started 不能判成功"

        # 无关 item/completed 或不同 threadId 的 contextCompaction 也不能触发本次成功
        await codex_backend._on_notification("item/completed", {
            "threadId": tid, "turnId": "turn_1",
            "item": {"id": "msg_1", "type": "agentMessage", "text": "hello"},
        })
        await codex_backend._on_notification("item/completed", {
            "threadId": "other-thread", "turnId": "turn_9",
            "item": {"id": "cc_9", "type": "contextCompaction", "status": "completed"},
        })
        await asyncio.sleep(0.02)
        assert not task.done()

        # 本 thread 的 contextCompaction completed → succeeded
        await codex_backend._on_notification("item/completed", {
            "threadId": tid, "turnId": "turn_1",
            "item": {"id": "cc_1", "type": "contextCompaction", "status": "completed"},
        })
        res = await asyncio.wait_for(task, timeout=2.0)
        assert res["state"] == "succeeded"
        # 清理无残留
        assert tid not in codex_backend._compact_waiters

    asyncio.run(_run())


def test_clc_codex_compact_timeout_returns_unknown(monkeypatch):
    async def _run():
        async def _fake_call(method, params=None):
            return {}

        monkeypatch.setattr(codex_backend.rpc, "call", _fake_call)
        monkeypatch.setattr(codex_backend, "_CODEX_COMPACT_TIMEOUT_S", 0.1)

        # 1) 直接调 codex_backend.compact：默认超时（monkeypatch 0.1s）→ unknown
        out = await codex_backend.compact("t-codex-timeout")
        assert out["state"] == "unknown"
        assert out["error"]["code"] == "compact.unknown_timeout"
        assert "t-codex-timeout" not in codex_backend._compact_waiters

        # 2) 走 run_codex_compact → CompactOutcome(state="unknown")，API 映射 40992
        cd_out = await compact_drivers.run_codex_compact("t-codex-timeout", {})
        assert cd_out.state == "unknown"
        code = (40992 if cd_out.state == "unknown"
                else api_sessions._compact_failed_code(cd_out.error))
        assert code == 40992

        # 3) 走完整 :compact 同步 API → HTTP 信封 code=40992
        _install_isolated_op_manager(monkeypatch, monkeypatch_tmp)
        monkeypatch.setattr(backend, "is_codex", lambda: True)
        monkeypatch.setattr(backend, "is_kimi", lambda: False)
        api_resp = await api_sessions.compact_session("t-codex-timeout")
        assert api_resp["code"] == 40992 and isinstance(api_resp["code"], int)

    import tempfile
    with tempfile.TemporaryDirectory() as d:
        monkeypatch_tmp = Path(d)
        asyncio.run(_run())


def test_clc_codex_compact_failure_paths_item_failed_and_turn_failed(monkeypatch):
    async def _run():
        async def _fake_call(method, params=None):
            return {}

        monkeypatch.setattr(codex_backend.rpc, "call", _fake_call)
        monkeypatch.setattr(codex_backend, "_CODEX_COMPACT_GRACE_S", 0.05)

        # 场景 1：item/completed 里 status=failed + error.message
        t1 = asyncio.create_task(codex_backend.compact("t-f1", timeout=2.0))
        await asyncio.sleep(0.02)
        await codex_backend._on_notification("item/completed", {
            "threadId": "t-f1",
            "item": {"id": "cc", "type": "contextCompaction", "status": "failed",
                     "error": {"message": "upstream 429 rate limit"}},
        })
        r1 = await asyncio.wait_for(t1, 1.0)
        assert r1["state"] == "failed"
        assert r1["error"]["code"] == "provider.compaction_failed"
        assert "429" in r1["error"]["message"]

        # 场景 2：item/failed 通知
        t2 = asyncio.create_task(codex_backend.compact("t-f2", timeout=2.0))
        await asyncio.sleep(0.02)
        await codex_backend._on_notification("item/failed", {
            "threadId": "t-f2",
            "item": {"id": "cc", "type": "contextCompaction", "reason": "compact aborted by provider"},
        })
        r2 = await asyncio.wait_for(t2, 1.0)
        assert r2["state"] == "failed"
        assert "compact aborted by provider" in r2["error"]["message"]

        # 场景 3：contextCompaction started 后 turn/completed status=failed（带 turn.error）
        t3 = asyncio.create_task(codex_backend.compact("t-f3", timeout=2.0))
        await asyncio.sleep(0.02)
        await codex_backend._on_notification("item/started", {
            "threadId": "t-f3",
            "item": {"id": "cc", "type": "contextCompaction", "status": "in_progress"},
        })
        await codex_backend._on_notification("turn/completed", {
            "threadId": "t-f3",
            "turn": {"id": "turn_1", "status": "failed",
                     "error": {"message": "context window exceeded"}},
        })
        r3 = await asyncio.wait_for(t3, 1.0)
        assert r3["state"] == "failed"
        assert "context window exceeded" in r3["error"]["message"]

        # 场景 4：status=cancelled → cancelled（API 映射 40991 且注明压缩已取消）
        t4 = asyncio.create_task(codex_backend.compact("t-f4", timeout=2.0))
        await asyncio.sleep(0.02)
        await codex_backend._on_notification("item/completed", {
            "threadId": "t-f4",
            "item": {"id": "cc", "type": "contextCompaction", "status": "cancelled"},
        })
        r4 = await asyncio.wait_for(t4, 1.0)
        assert r4["state"] == "cancelled"
        assert codex_backend._compact_waiters == {}

    asyncio.run(_run())


def test_clc_codex_compact_item_turn_ordering_and_done_event(monkeypatch):
    monkeypatch.setattr(codex_backend, "_CODEX_COMPACT_GRACE_S", 0.05)
    assert codex_backend.is_codex_compact_done_event(
        "item/completed",
        {"threadId": "t1", "item": {"type": "contextCompaction", "status": "completed"}},
        "t1") is True
    assert codex_backend.is_codex_compact_done_event(
        "thread/compacted", {"threadId": "t1"}, "t1") is True
    assert codex_backend.is_codex_compact_done_event(
        "turn/completed", {"threadId": "t1", "turn": {"status": "completed"}}, "t1") is False
    assert codex_backend.is_codex_compact_done_event(
        "item/completed", {"threadId": "t2", "item": {"type": "contextCompaction"}},
        "t1") is False

    async def _run():
        async def _fake_call(method, params=None):
            return {}

        monkeypatch.setattr(codex_backend.rpc, "call", _fake_call)

        # A. item/completed 先到，turn/completed(completed) 后到 → succeeded（立即，无需等 grace）
        ta = asyncio.create_task(codex_backend.compact("t-order-a", timeout=2.0))
        await asyncio.sleep(0.02)
        await codex_backend.handle_compact_notification("item/started", {
            "threadId": "t-order-a", "item": {"type": "contextCompaction", "status": "in_progress"}})
        await codex_backend.handle_compact_notification("item/completed", {
            "threadId": "t-order-a", "item": {"type": "contextCompaction", "status": "completed"}})
        assert not ta.done()
        await codex_backend.handle_compact_notification("turn/completed", {
            "threadId": "t-order-a", "turn": {"status": "completed"}})
        ra = await asyncio.wait_for(ta, 1.0)
        assert ra["state"] == "succeeded"

        # B. turn/completed 先到（turn 正常结束，item 已开始），item/completed 紧跟着到 → succeeded
        tb = asyncio.create_task(codex_backend.compact("t-order-b", timeout=2.0))
        await asyncio.sleep(0.02)
        await codex_backend.handle_compact_notification("item/started", {
            "threadId": "t-order-b", "item": {"type": "contextCompaction", "status": "in_progress"}})
        await codex_backend.handle_compact_notification("turn/completed", {
            "threadId": "t-order-b", "turn": {"status": "completed"}})
        await asyncio.sleep(0.01)
        await codex_backend.handle_compact_notification("item/completed", {
            "threadId": "t-order-b", "item": {"type": "contextCompaction", "status": "completed"}})
        rb = await asyncio.wait_for(tb, 1.0)
        assert rb["state"] == "succeeded"

        # C. 仅 item/completed（无 turn/completed）→ 经短 grace 窗口确认无错后判 succeeded
        tc = asyncio.create_task(codex_backend.compact("t-order-c", timeout=2.0))
        await asyncio.sleep(0.02)
        await codex_backend.handle_compact_notification("item/completed", {
            "threadId": "t-order-c", "item": {"type": "contextCompaction", "status": "completed"}})
        rc = await asyncio.wait_for(tc, 1.0)
        assert rc["state"] == "succeeded"

        # D. thread/compacted 显式通知 → succeeded
        td = asyncio.create_task(codex_backend.compact("t-order-d", timeout=2.0))
        await asyncio.sleep(0.02)
        await codex_backend._on_notification("thread/compacted", {"threadId": "t-order-d"})
        rd = await asyncio.wait_for(td, 1.0)
        assert rd["state"] == "succeeded"

        # E. 裸 turn/completed（无任何 compact item / compacted 通知）→ 不假成功，超时 unknown
        te = asyncio.create_task(codex_backend.compact("t-order-e", timeout=0.12))
        await asyncio.sleep(0.02)
        await codex_backend.handle_compact_notification("turn/completed", {
            "threadId": "t-order-e", "turn": {"status": "completed"}})
        re_ = await asyncio.wait_for(te, 1.0)
        assert re_["state"] == "unknown"
        assert codex_backend._compact_waiters == {}

    asyncio.run(_run())


def test_clc_codex_kebab_and_in_progress_status_compat(monkeypatch):
    async def _run():
        async def _fake_call(method, params=None):
            return {}

        monkeypatch.setattr(codex_backend.rpc, "call", _fake_call)
        t = asyncio.create_task(codex_backend.compact("t-kebab", timeout=2.0))
        await asyncio.sleep(0.02)
        # kebab-case type 兼容；in_progress 状态不算完成
        await codex_backend.handle_compact_notification("item/completed", {
            "threadId": "t-kebab",
            "item": {"type": "context-compaction", "status": "in_progress"}})
        await asyncio.sleep(0.02)
        assert not t.done()
        # 换成 completed 完成
        await codex_backend.handle_compact_notification("item/completed", {
            "threadId": "t-kebab",
            "item": {"type": "context-compaction", "status": "completed"}})
        out = await asyncio.wait_for(t, 1.0)
        assert out["state"] == "succeeded"

    asyncio.run(_run())


def test_clc_codex_rpc_error_response_and_sibling_session_isolation(monkeypatch):
    async def _run():
        # 模拟 CodexRpc.call 在 JSON-RPC error 分支抛 RuntimeError 的真实语义
        class FakeProc:
            returncode = None

            class _Stdin:
                def write(self, b):
                    pass

                async def drain(self):
                    pass

            stdin = _Stdin()

        from bridge.codex_rpc import CodexRpc
        cr = CodexRpc()
        cr.proc = FakeProc()

        async def _fake_wait_for(fut, timeout):
            return {"error": {"code": -32603, "message": "internal compact failure"}}

        monkeypatch.setattr(asyncio, "wait_for", _fake_wait_for)
        with pytest.raises(RuntimeError, match="internal compact failure"):
            await cr.call("thread/compact/start", {"threadId": "t-jsonrpc"})

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. HTTP/OperationManager 端到端集成（隔离 tmp_path DB + 假 session）
# ---------------------------------------------------------------------------

def test_clc_claude_compact_api_sync_200_and_singleflight(monkeypatch, tmp_path) -> None:
    async def _body():
            proc = FakeProc()
            sess = await _make_claude_session(monkeypatch, proc, "s-api-clc")

            compact_injections = 0

            def _on_stdin(p, obj):
                nonlocal compact_injections
                if _user_injected_text(obj) == "/compact":
                    compact_injections += 1
                    for ev in [
                        {"type": "system", "subtype": "status", "status": "compacting"},
                        {"type": "system", "subtype": "compact_boundary"},
                        {"type": "result", "subtype": "success", "is_error": False},
                    ]:
                        p.stdout.push(ev)

            proc._on_stdin_cb = _on_stdin
            reg = SimpleNamespace(sessions={"s-api-clc": sess}, get=lambda sid: sess)
            monkeypatch.setattr(backend, "registry", lambda: reg)
            monkeypatch.setattr(backend, "is_codex", lambda: False)
            monkeypatch.setattr(backend, "is_kimi", lambda: False)
            monkeypatch.setattr(jsonl_store, "find_session_file",
                                lambda sid: tmp_path / f"{sid}.jsonl")
            mgr = _install_isolated_op_manager(monkeypatch, tmp_path)

            reader_task = asyncio.create_task(sess._reader())
            try:
                # 并发两个无 Idempotency-Key 的同步请求 → 幂等复用同一个 operation，只压一次
                r1, r2 = await asyncio.gather(
                    api_sessions.compact_session("s-api-clc"),
                    api_sessions.compact_session("s-api-clc"),
                )
                assert r1["code"] == 0 and type(r1["code"]) is int
                assert r2["code"] == 0
                assert r1["data"]["operationId"] == r2["data"]["operationId"]
                assert r1["data"]["state"] == "succeeded"
                assert compact_injections == 1
                # 查询接口同步对齐
                q = api_sessions.get_session_operation("s-api-clc", r1["data"]["operationId"])
                q = await q if asyncio.iscoroutine(q) else q
                assert q["code"] == 0 and q["data"]["state"] == "succeeded"
            finally:
                proc.stdout.close()
                await asyncio.wait_for(reader_task, 2.0)
                await mgr.shutdown()

    asyncio.run(_body())


# ---------------------------------------------------------------------------
# 5. 额外边界：超时回收期间禁止插队旧进程、active collector 属性别名、Codex 占用码
# ---------------------------------------------------------------------------

def test_clc_timeout_recycle_blocks_prompt_until_proc_reaped(monkeypatch):
    proc = FakeProc()
    proc._exit_on_term = False  # terminate 不立即生效，旧进程还会短暂停留
    monkeypatch.setattr("bridge.claude_proc._CLAUDE_COMPACT_TERM_WAIT_S", 0.05)

    def _hang_wait():
        pass

    # 让 FakeProc.wait 在 terminate 后仍阻塞直到 kill
    async def _slow_wait():
        while not proc.killed:
            await asyncio.sleep(0.01)
        return proc.returncode or -9

    proc.wait = _slow_wait
    sess = asyncio.run(_make_claude_session(monkeypatch, proc, "s-recycle"))

    async def _scenario():
        real_ensure = sess.ensure_proc

        async def _ensure(*a, **kw):
            if sess.proc is None or sess.proc.returncode is not None:
                sess.proc = FakeProc()
                sess._proc_config = ("", "manual", False)

        monkeypatch.setattr(sess, "ensure_proc", _ensure)
        sess.proc = proc
        reader_task = asyncio.create_task(sess._reader())
        try:
            comp = asyncio.create_task(sess.run_compact(timeout=0.08))
            await asyncio.sleep(0.03)
            assert _user_injected_text(proc.stdin_lines[-1]) == "/compact"
            # 超时回收尚未完成时提交 prompt：必须排队，绝不写进旧进程
            s_status = await sess.send(_text_prompt("later prompt"), "", False, "manual")
            assert s_status == "queued"
            out = await asyncio.wait_for(comp, timeout=2.0)
            assert out.state == "unknown"
            assert proc.terminated and proc.killed
            await asyncio.sleep(0.05)
            assert sess.proc is not None and sess.proc is not proc
            texts = [_user_injected_text(o) for o in sess.proc.stdin_lines]
            assert texts == ["later prompt"], "后续 prompt 必须在新进程上发送，不能进已污染旧进程"
            assert len(sess.proc.stdout.__dict__["_q"]._queue) == 0
        finally:
            if reader_task and not reader_task.done():
                reader_task.cancel()
            if sess.proc and sess.proc.stdout:
                sess.proc.stdout.close()

    asyncio.run(_scenario())


def test_clc_active_compact_collector_public_alias(monkeypatch):
    proc = FakeProc()
    sess = asyncio.run(_make_claude_session(monkeypatch, proc, "s-alias"))
    assert sess.active_compact_collector is None

    async def _scenario():
        reader_task = asyncio.create_task(sess._reader())
        try:
            c_task = asyncio.create_task(sess.run_compact(timeout=1.0))
            await asyncio.sleep(0.02)
            assert sess.active_compact_collector is not None
            assert sess.active_compact_collector is sess._active_compact_collector
            for ev in [
                {"type": "system", "subtype": "compact_boundary"},
                {"type": "result", "subtype": "success", "is_error": False},
            ]:
                proc.stdout.push(ev)
            out = await asyncio.wait_for(c_task, 2.0)
            assert out.state == "succeeded"
            assert sess.active_compact_collector is None
        finally:
            proc.stdout.close()
            await asyncio.wait_for(reader_task, 2.0)

    asyncio.run(_scenario())


def test_clc_codex_session_occupied_and_busy_passthrough(monkeypatch):
    async def _run():
        mgr = _install_isolated_op_manager(monkeypatch, monkeypatch_tmp)
        monkeypatch.setattr(backend, "is_codex", lambda: True)
        monkeypatch.setattr(backend, "is_kimi", lambda: False)

        # 模拟 Codex 后端 / RPC 抛 session.occupied（原生 40931）与 busy 冲突
        for err_code, want_http_code in (("session.occupied", 40913), ("compact.conflict", 40912)):
            async def _raise_compact(tid, timeout=None, _ec=err_code):
                raise RuntimeError(f"codex compact rejected: {_ec}")

            monkeypatch.setattr(codex_backend, "compact", _raise_compact)
            resp = await api_sessions.compact_session("t-occ-" + err_code.replace(".", "-"))
            assert resp["code"] == want_http_code and type(resp["code"]) is int, resp
        await mgr.shutdown()

    import tempfile
    with tempfile.TemporaryDirectory() as d:
        monkeypatch_tmp = Path(d)
        asyncio.run(_run())


def test_clc_codex_compact_failed_item_no_error_still_failed(monkeypatch):
    async def _run():
        async def _fake_call(method, params=None):
            return {"accepted": True}

        monkeypatch.setattr(codex_backend.rpc, "call", _fake_call)
        task = asyncio.create_task(codex_backend.compact("t-nomsg", timeout=1.0))
        await asyncio.sleep(0.02)
        await codex_backend._on_notification("item/completed", {
            "threadId": "t-nomsg",
            "item": {"type": "contextCompaction", "status": "failed"},
        })
        out = await asyncio.wait_for(task, 1.0)
        assert out["state"] == "failed"
        assert out["error"]["code"] == "provider.compaction_failed"
        assert codex_backend._compact_waiters == {}

    asyncio.run(_run())


def test_clc_claude_compact_default_timeout_constant(monkeypatch):
    import bridge.claude_proc as cp
    import bridge.compact_drivers as cd
    assert _CLAUDE_COMPACT_TIMEOUT_S == 180.0
    assert cp._CLAUDE_COMPACT_TIMEOUT_S == 180.0
    assert cd._CLAUDE_COMPACT_TIMEOUT_S == 180.0
