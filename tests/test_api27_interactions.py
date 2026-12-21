"""API27 共享端点测试：/interactions pending 过滤、/turns 聚合、/cancel 幂等。"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from bridge import api_interactions, backend


def text(value: str) -> list[dict]:
    return [{"type": "text", "text": value}]


def msg(mid: str, role: str, value: str, created: str) -> dict:
    return {"id": mid, "role": role, "content": text(value),
            "created_at": created}


class FakeSession:
    def __init__(self, busy: bool = False):
        self.busy = busy
        self.pending_approvals: dict = {}
        self.pending_questions: dict = {}
        self.interrupted = False

    async def interrupt(self) -> None:
        self.interrupted = True


class Registry:
    def __init__(self, *sessions):
        self.sessions = {getattr(s, "session_id", "s1"): s for s in sessions}


def _patch(registry):
    return patch.object(api_interactions, "_registry", return_value=registry)


def _patch_history(items):
    async def fake_read(session_id):
        return items
    return patch.object(api_interactions, "_read_history", fake_read)


class AggregateTurnsTests(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(api_interactions.aggregate_turns([]), [])

    def test_single_message(self):
        turns = api_interactions.aggregate_turns([msg("a", "user", "hi", "t1")])
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["ordinal"], 1)
        self.assertEqual(turns[0]["items"][0]["type"], "user_message")
        self.assertEqual(turns[0]["items"][0]["origin"]["kind"], "user")

    def test_cross_turn(self):
        items = [  # 最新在前
            msg("d", "assistant", "ok2", "t4"),
            msg("c", "user", "q2", "t3"),
            msg("b", "assistant", "ok1", "t2"),
            msg("a", "user", "q1", "t1"),
        ]
        turns = api_interactions.aggregate_turns(items)
        self.assertEqual([t["ordinal"] for t in turns], [1, 2])
        self.assertEqual([i["item_id"] for i in turns[0]["items"]], ["a", "b"])
        self.assertEqual([i["item_id"] for i in turns[1]["items"]], ["c", "d"])
        self.assertEqual(turns[1]["items"][0]["type"], "user_message")

    def test_hook_result_stripped_and_pure_injection_skipped(self):
        hook = '<hook_result hook_event="UserPromptSubmit">\nHANDOFF 内容\n</hook_result>\n'
        items = [
            msg("c", "assistant", "ok", "t3"),
            msg("b", "user", hook + "用户指令", "t2"),
            msg("a", "user", '<notification id="task:x:completed">done</notification>', "t1"),
        ]
        turns = api_interactions.aggregate_turns(items)
        self.assertEqual(len(turns), 1)
        self.assertEqual([i["text"] for i in turns[0]["items"]], ["用户指令", "ok"])

    def test_leading_assistant_opens_first_turn(self):
        turns = api_interactions.aggregate_turns(
            [msg("b", "user", "hi", "t2"), msg("a", "assistant", "preamble", "t1")])
        # 孤儿 assistant（历史无前置 user）独占 ordinal 1，user b 开新 turn
        self.assertEqual([t["ordinal"] for t in turns], [1, 2])
        self.assertEqual([i["item_id"] for i in turns[0]["items"]], ["a"])
        self.assertEqual([i["item_id"] for i in turns[1]["items"]], ["b"])

    def test_image_attachment(self):
        item = {"id": "x", "role": "user",
                "content": [{"type": "image", "source": {"kind": "file", "file_id": "f1"}},
                            {"type": "text", "text": "看图"}],
                "created_at": "t"}
        turns = api_interactions.aggregate_turns([item])
        it = turns[0]["items"][0]
        self.assertEqual(it["attachments"], [{"kind": "image", "file_id": "f1"}])
        self.assertEqual(it["text"], "看图")


class TurnRouteTests(unittest.IsolatedAsyncioTestCase):
    # get_turns 的 Query 默认值由 FastAPI 注入，单测传显式参数
    async def test_full_history_no_paging(self):
        items = [msg("d", "assistant", "ok2", "t4"), msg("c", "user", "q2", "t3")]
        with _patch_history(items), _patch(Registry()):
            data = await api_interactions.get_turns("s1", 200, 0)
        self.assertEqual(data["code"], 0)
        self.assertFalse(data["data"]["has_more"])
        self.assertEqual([t["ordinal"] for t in data["data"]["turns"]], [1])
        self.assertEqual([i["item_id"] for i in data["data"]["turns"][0]["items"]],
                         ["c", "d"])

    async def test_before_ordinal_and_has_more(self):
        # 产品契约（2026-11-29 字节预算分页 v2 / api_interactions.get_turns）：
        # turns 最新在前（page = reversed(picked)），page_size 取最新一页，
        # before_ordinal 过滤更旧一页。旧断言按时间序写反（[6,5] → 实际 [5,6]）——
        # 时间线：[m6..m1] 为最新在前序列，聚合后 ordinal 1..6 对应 m6..m1
        # 的反序，故最新两 turn ordinal 是 5、6（升序输出）。
        items = [msg(f"m{i}", "user", f"m{i}", f"t{i}") for i in range(6, 0, -1)]
        with _patch_history(items), _patch(Registry()):
            data = await api_interactions.get_turns("s1", 2, 0)
        turns = data["data"]["turns"]
        assert sorted(t["ordinal"] for t in turns) == [5, 6]
        assert turns[-1]["ordinal"] > turns[0]["ordinal"]  # 最新在前→列表内升序
        self.assertTrue(data["data"]["has_more"])
        with _patch_history(items), _patch(Registry()):
            data = await api_interactions.get_turns("s1", 200, 5)
        assert sorted(t["ordinal"] for t in data["data"]["turns"]) == [1, 2, 3, 4]
        self.assertFalse(data["data"]["has_more"])


class InteractionsTests(unittest.TestCase):
    def _sess(self):
        s = FakeSession()
        s.pending_approvals["ap1"] = {
            "fut": object(), "tool_input": {"command": "ls"},
            "approval_id": "ap1", "tool_name": "Bash", "action": "execute",
            "tool_input_display": {"summary": "ls"},
            "created_at": "2026-11-21T00:00:00+08:00",
        }
        s.pending_questions["q1"] = {
            "fut": object(), "tool_input": {},
            "question_id": "q1",
            "questions": [{"id": "q", "question": "选哪个", "header": "h",
                           "options": [{"id": "a", "label": "A", "description": ""}],
                           "allow_other": False}],
            "created_at": "2026-11-21T00:00:00+08:00",
        }
        s.session_id = "s1"
        return s

    def test_pending_filter_and_fields(self):
        s = self._sess()
        with _patch(Registry(s)):
            data = api_interactions.list_interactions("s1", status="pending")["data"]
            self.assertEqual(len(data["items"]), 2)
            by_kind = {i["kind"]: i for i in data["items"]}
            ap = by_kind["approval"]
            self.assertEqual(ap["interaction_id"], "ap1")
            self.assertEqual(ap["request"]["tool_name"], "Bash")
            self.assertEqual(ap["request"]["tool_input_display"], {"summary": "ls"})
            self.assertNotIn("fut", ap["request"])
            self.assertNotIn("tool_input", ap["request"])
            q = by_kind["question"]
            self.assertEqual(q["interaction_id"], "q1")
            self.assertEqual(q["request"]["questions"][0]["id"], "q")
        # 非 pending → 空
        with _patch(Registry(s)):
            self.assertEqual(
                api_interactions.list_interactions("s1", status="")["data"]["items"], [])

    def test_respond_dispatch(self):
        s = self._sess()
        decided = []
        s.decide_approval = lambda i, ok: decided.append(("a", i, ok)) or True
        s.decide_question = lambda i, ans: decided.append(("q", i, ans)) or True
        with _patch(Registry(s)):
            resp = api_interactions.respond_interaction("s1", "ap1",
                                                        {"kind": "approval",
                                                         "decision": "approved"})
            self.assertEqual(resp["code"], 0)
            resp = api_interactions.respond_interaction(
                "s1", "q1", {"kind": "question", "answers": {"q": {"kind": "single", "option_id": "a"}}})
            self.assertEqual(resp["code"], 0)
        self.assertEqual(decided, [("a", "ap1", True), ("q", "q1", {"q": {"kind": "single", "option_id": "a"}})])

    def test_respond_unknown_id_40404(self):
        with _patch(Registry(FakeSession())):
            resp = api_interactions.respond_interaction("s1", "nope",
                                                        {"kind": "approval", "decision": "approved"})
            self.assertEqual(resp["code"], 40404)


class CancelTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_busy(self):
        s = FakeSession(busy=True)
        s.session_id = "s1"
        with _patch(Registry(s)):
            data = (await api_interactions.cancel_turn("s1"))["data"]
        self.assertTrue(data["ok"])
        self.assertTrue(s.interrupted)

    async def test_cancel_idle_idempotent(self):
        s = FakeSession(busy=False)
        s.session_id = "s1"
        with _patch(Registry(s)):
            data = (await api_interactions.cancel_turn("s1"))["data"]
        self.assertFalse(data["ok"])
        self.assertFalse(s.interrupted)

    async def test_cancel_unknown_session(self):
        with _patch(Registry()):
            data = (await api_interactions.cancel_turn("ghost"))["data"]
        self.assertFalse(data["ok"])

    def test_router_registered(self):
        paths = {r.path for r in api_interactions.router.routes}
        self.assertIn("/api/v1/sessions/{session_id}/interactions", paths)
        self.assertIn("/api/v1/sessions/{session_id}/agents/main/turns", paths)
        self.assertIn("/api/v1/sessions/{session_id}/turns", paths)
        self.assertIn("/api/v1/sessions/{session_id}/cancel", paths)


if __name__ == "__main__":
    unittest.main()
