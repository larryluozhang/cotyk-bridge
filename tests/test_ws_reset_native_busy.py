"""transcript.reset 快照 phase 的 NATIVE-BUSY 回落（kimi native 会话）。

背景（owner 2026-12-07 主控会话实测）：kimi native 会话非桥启动，不在
hub.sessions——_send_reset 旧逻辑 busy=sess.busy if sess else False 恒
False → reset 快照 phase=ended → 客户端 onPhase 把侧栏带入的 busy 误清，
进入已在运行的 native 会话「工作中」永不亮；native watcher 只广播
idle↔busy 翻面，订阅前已在跑的 turn 无翻面事件可补救。

修法：sess 缺失（非桥会话）且桥为 kimi 后端时，与列表端点/session_info/
list_prompts 同源读原生 activity（list_session_states 自带 2s TTL 缓存），
activity != idle 即 phase=running。

纯 stdlib unittest 裸跑：python3 tests/test_ws_reset_native_busy.py
"""
from __future__ import annotations

import asyncio
import json
import sys
import types
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _ensure_ws_importable():
    try:
        from bridge import ws  # noqa: F401
        return
    except Exception:
        pass
    fastapi = types.ModuleType("fastapi")

    class APIRouter:
        def __init__(self, *args, **kwargs):
            pass

        def get(self, *args, **kwargs):
            return lambda fn: fn

        def post(self, *args, **kwargs):
            return lambda fn: fn

        def websocket(self, *args, **kwargs):
            return lambda fn: fn

    fastapi.APIRouter = APIRouter
    fastapi.WebSocket = object
    fastapi.WebSocketDisconnect = type("WebSocketDisconnect", (Exception,), {})
    sys.modules.setdefault("fastapi", fastapi)
    from bridge import ws  # noqa: F401


_ensure_ws_importable()
from bridge import ws  # noqa: E402


class _FakeWs:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_text(self, payload: str):
        self.sent.append(json.loads(payload))


def _reset_phase(fake: _FakeWs) -> str:
    resets = [m for m in fake.sent if m.get("type") == "transcript.reset"]
    assert len(resets) == 1, f"应恰有一条 transcript.reset，实收 {len(resets)}"
    return resets[0]["payload"]["snapshot"]["meta"]["agent"]["phase"]["kind"]


class WsResetNativeBusyTest(unittest.TestCase):
    SID = "session_native_busy_test"

    def setUp(self):
        ws.hub.sessions.pop(self.SID, None)
        ws.hub.logs.pop(self.SID, None)

    def tearDown(self):
        ws.hub.sessions.pop(self.SID, None)
        ws.hub.logs.pop(self.SID, None)

    def _run_reset(self, states):
        fake = _FakeWs()
        with mock.patch("bridge.backend.is_kimi", return_value=True), \
             mock.patch("bridge.kimi_native_proxy.list_session_states",
                        return_value=states):
            asyncio.run(ws._send_reset(fake, self.SID))
        return _reset_phase(fake)

    def test_native_turn_activity_yields_running(self):
        """原生 activity=turn（TUI/他端触发的在跑 turn）→ phase=running。"""
        phase = self._run_reset({self.SID: {"activity": "turn"}})
        self.assertEqual(phase, "running")

    def test_native_idle_yields_ended(self):
        """原生 activity=idle → phase=ended（不误亮）。"""
        phase = self._run_reset({self.SID: {"activity": "idle"}})
        self.assertEqual(phase, "ended")

    def test_native_unknown_session_yields_ended(self):
        """原生状态表查无此会话（SDK/外部会话）→ 维持 ended，不崩。"""
        phase = self._run_reset({})
        self.assertEqual(phase, "ended")

    def test_native_lookup_failure_yields_ended(self):
        """原生快照异常 → 回落 ended，不拖垮订阅。"""
        fake = _FakeWs()
        with mock.patch("bridge.backend.is_kimi", return_value=True), \
             mock.patch("bridge.kimi_native_proxy.list_session_states",
                        side_effect=RuntimeError("native down")):
            asyncio.run(ws._send_reset(fake, self.SID))
        self.assertEqual(_reset_phase(fake), "ended")

    def test_hub_session_busy_still_running(self):
        """桥内会话（hub.sessions 有记录）busy=True → running，不走原生回落。"""
        sess = types.SimpleNamespace(busy=True, translator=None)
        # translator 只需 snapshot_frames()；SimpleNamespace 补一个
        sess.translator = types.SimpleNamespace(snapshot_frames=lambda: [])
        ws.hub.sessions[self.SID] = sess
        fake = _FakeWs()
        with mock.patch("bridge.kimi_native_proxy.list_session_states",
                        side_effect=AssertionError("不应触达原生快照")):
            asyncio.run(ws._send_reset(fake, self.SID))
        self.assertEqual(_reset_phase(fake), "running")


if __name__ == "__main__":
    unittest.main()
