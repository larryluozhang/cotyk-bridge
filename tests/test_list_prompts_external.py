"""list_prompts 外部会话回落（claude/codex）：registry 查不到、非 kimi 后端时，
与列表 busy 同源（_registry().busy）判定忙闲，忙则合成 active、闲则空态。

背景（owner 2026-12-07 立项）：桌面/安卓客户端对话页轮询 GET /sessions/{id}/prompts
的 active 字段发现"外部启动的 turn"。claude/codex 外部会话（terminal/VS Code 启动、
或桥重启后 registry 丢失）无 kimi 那种原生状态表可回落，此前直接返回
{queued:[], active:null} → active 恒 null → app"工作中"永假；且 app 轮询会把
列表带入的 busy 误清。修法：与列表对 claude/codex 的 busy 判定同源，忙则合成
active（content text 非空，安卓 Api.kt 认非空才生效），闲则维持空态。

kimi native 分支（NATIVE-TURN-ACTIVE 2026-12-07，ListPromptsNativeTurnTest）：
原生队列只看得见经服务 API 排队的 prompt，TUI/终端触发的 turn 执行期间
activity=turn 但队列 active=null → 对话页不亮、列表带入的 busy 被误清
（owner 实测两信号分叉）。修法与 ccfd6a1 同构：原生队列空且 activity != idle
时合成 active；真值优先（队列有 active/queued 原样透传）。

纯 stdlib unittest 裸跑：python3 tests/test_list_prompts_external.py
直呼路由函数、用假 registry，不启真桥。
"""
from __future__ import annotations

import os
import sys
import types
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _ensure_api_importable():
    try:
        from bridge import api_sessions  # noqa: F401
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

    class Query:
        def __init__(self, default=None, **kwargs):
            self.default = default

    fastapi.APIRouter = APIRouter
    fastapi.Query = Query
    for name in ("WebSocket", "WebSocketDisconnect", "Request", "FastAPI"):
        setattr(fastapi, name, object)
    responses = types.ModuleType("fastapi.responses")
    responses.Response = object
    responses.JSONResponse = object
    fastapi.responses = responses
    sys.modules["fastapi"] = fastapi
    sys.modules["fastapi.responses"] = responses


_ensure_api_importable()

from bridge import api_sessions, backend  # noqa: E402

from bridge import kimi_native_proxy as _knp  # noqa: E402


class FakeRegistry:
    """registry 查不到外部会话：sessions 字典恒空，busy 由外部注入事实源。"""

    def __init__(self):
        self.sessions: dict[str, object] = {}
        self.busy_ids: set[str] = set()

    def busy(self, session_id: str) -> bool:
        return session_id in self.busy_ids


class ListPromptsExternalTest(unittest.TestCase):
    def setUp(self):
        self._old_backend = backend.BACKEND
        self._old_registry = api_sessions._registry
        self.fake = FakeRegistry()
        api_sessions._registry = lambda: self.fake

    def tearDown(self):
        backend.BACKEND = self._old_backend
        api_sessions._registry = self._old_registry

    def _call(self, session_id, status="queued"):
        return api_sessions.list_prompts(session_id, status=status)

    def _active(self, res):
        data = res.get("data") or {}
        return data.get("active")

    # ---------- claude/codex 外部会话 ----------
    def test_external_busy_synthesizes_active(self):
        for b in ("claude", "codex"):
            with self.subTest(backend=b):
                backend.BACKEND = b
                self.fake.busy_ids.add("ext-1")
                res = self._call("ext-1")
                active = self._active(res)
                self.assertIsNotNone(active, "busy 外部会话必须合成 active")
                self.assertEqual(active["status"], "running")
                # 安卓 Api.kt 认非空 text：空 text 等效 active=null
                self.assertIsNotNone(active.get("content"))
                self.assertTrue(active["content"])
                text = active["content"][0].get("text")
                self.assertTrue(text, "合成 active 的 content text 必须非空")
                # busy 时 queued 保持 []
                data = res.get("data") or {}
                self.assertEqual(data.get("queued"), [])
                self.fake.busy_ids.discard("ext-1")

    def test_external_idle_empty_state(self):
        for b in ("claude", "codex"):
            with self.subTest(backend=b):
                backend.BACKEND = b
                self.fake.busy_ids.clear()
                res = self._call("ext-idle")
                self.assertIsNone(self._active(res))
                self.assertEqual((res.get("data") or {}).get("queued"), [])

    def test_non_queued_status_stays_empty(self):
        backend.BACKEND = "claude"
        self.fake.busy_ids.add("ext-1")
        res = self._call("ext-1", status="done")
        # status != queued → 直接空态，不因 busy 合成
        self.assertIsNone(self._active(res))

    # ---------- registry 内会话走 queue_state，不被回落覆盖 ----------
    def test_registry_owned_session_uses_queue_state(self):
        backend.BACKEND = "claude"
        captured = {}

        class FakeSession:
            busy = True

            def queue_state(self):
                captured["called"] = True
                return {"queued": [], "active": {"status": "running", "content": []}}

        self.fake.sessions["owned"] = FakeSession()
        res = self._call("owned")
        self.assertTrue(captured.get("called"), "registry 内会话必须走 queue_state")
        self.assertIsNotNone(self._active(res))

    # ---------- kimi 分支行为不动：走原生回落，不回落 registry busy 合成 ----------
    def test_kimi_branch_untouched(self):
        backend.BACKEND = "kimi"
        self.fake.busy_ids.add("ext-1")  # busy 事实源即便置真也不应影响 kimi 分支
        # stub 原生查询：成功返回原生 active → kimi 分支原样透传，不走 busy 合成
        _knp.get_prompts = lambda sid: (200, {"data": {"queued": [],
                                                       "active": {
                                                           "prompt_id": "p",
                                                           "status": "running",
                                                           "content": [{"type": "text",
                                                                        "text": "原生"}]}}})
        try:
            res = self._call("ext-1")
        finally:
            del _knp.get_prompts
        active = self._active(res)
        # kimi 分支应透传原生 active（非合成的 external-turn），证明分支未被回落覆盖
        self.assertIsNotNone(active)
        self.assertEqual(active.get("prompt_id"), "p")


class ListPromptsNativeTurnTest(unittest.TestCase):
    """kimi native 回落分支 NATIVE-TURN-ACTIVE（2026-12-07）：原生队列空但
    activity != "idle"（TUI/终端直接触发的 turn）时合成 active；真值优先，
    队列已有 active/queued 时原样透传不覆盖。"""

    def setUp(self):
        self._old_backend = backend.BACKEND
        self._old_registry = api_sessions._registry
        self.fake = FakeRegistry()
        api_sessions._registry = lambda: self.fake
        backend.BACKEND = "kimi"

    def tearDown(self):
        backend.BACKEND = self._old_backend
        api_sessions._registry = self._old_registry

    def _call(self, session_id):
        return api_sessions.list_prompts(session_id, status="queued")

    def _active(self, res):
        data = res.get("data") or {}
        return data.get("active")

    @staticmethod
    def _stub_native(prompts_resp, states):
        # create=True：同进程内其他用例若 del 过模块属性也能补桩，
        # 退出时按原状恢复/删除，不污染后续用例
        return (
            mock.patch.object(_knp, "get_prompts",
                              lambda sid: prompts_resp, create=True),
            mock.patch.object(_knp, "list_session_states",
                              lambda: states, create=True),
        )

    def test_native_turn_empty_queue_synthesizes_active(self):
        p1, p2 = self._stub_native(
            (200, {"data": {"queued": [], "active": None}}),
            {"nat-1": {"activity": "turn", "pending_interaction": "none"}})
        with p1, p2:
            res = self._call("nat-1")
        data = res.get("data") or {}
        active = data.get("active")
        self.assertIsNotNone(active, "activity=turn 且队列空必须合成 active")
        self.assertEqual(active["prompt_id"], "native-turn")
        self.assertEqual(active["user_message_id"], "native-turn")
        self.assertEqual(active["status"], "running")
        self.assertTrue(active["content"] and active["content"][0].get("text"),
                        "合成 active 的 content text 必须非空（安卓 Api.kt）")
        self.assertEqual(data.get("queued"), [])

    def test_native_idle_empty_queue_stays_empty(self):
        p1, p2 = self._stub_native(
            (200, {"data": {"queued": [], "active": None}}),
            {"nat-1": {"activity": "idle", "pending_interaction": "none"}})
        with p1, p2:
            res = self._call("nat-1")
        self.assertIsNone(self._active(res), "activity=idle 必须维持空态")
        self.assertEqual((res.get("data") or {}).get("queued"), [])

    def test_native_missing_from_states_stays_empty(self):
        # 状态表查不到该会话（新会话/原生重启）按 idle 处理，不合成
        p1, p2 = self._stub_native(
            (200, {"data": {"queued": [], "active": None}}), {})
        with p1, p2:
            res = self._call("nat-unknown")
        self.assertIsNone(self._active(res))

    def test_native_real_active_not_overwritten(self):
        real = {"prompt_id": "p-real", "status": "running",
                "content": [{"type": "text", "text": "原生真值"}]}
        p1, p2 = self._stub_native(
            (200, {"data": {"queued": [], "active": real}}),
            {"nat-1": {"activity": "turn", "pending_interaction": "none"}})
        with p1, p2:
            res = self._call("nat-1")
        active = self._active(res)
        self.assertEqual(active.get("prompt_id"), "p-real",
                         "队列有真 active 时真值优先，不得覆盖为合成值")

    def test_native_queued_passthrough_no_synthesis(self):
        q = [{"prompt_id": "q1", "status": "queued",
              "content": [{"type": "text", "text": "排队中"}]}]
        p1, p2 = self._stub_native(
            (200, {"data": {"queued": q, "active": None}}),
            {"nat-1": {"activity": "turn", "pending_interaction": "none"}})
        with p1, p2:
            res = self._call("nat-1")
        data = res.get("data") or {}
        self.assertIsNone(self._active(res),
                          "队列有 queued 项时原样透传，不合成 active")
        self.assertEqual(data.get("queued"), q)

    def test_native_states_error_falls_back_to_queue_truth(self):
        def _boom():
            raise RuntimeError("states down")
        with mock.patch.object(_knp, "get_prompts",
                               lambda sid: (200, {"data": {"queued": [],
                                                           "active": None}}),
                               create=True), \
             mock.patch.object(_knp, "list_session_states", _boom,
                               create=True):
            res = self._call("nat-1")
        self.assertIsNone(self._active(res),
                          "状态表异常不得拖垮端点，回落队列真值（空态）")


if __name__ == "__main__":
    unittest.main()
