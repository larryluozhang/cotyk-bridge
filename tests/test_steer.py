from __future__ import annotations

import copy
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

from bridge import api_sessions, codex_backend
from bridge.claude_proc import ClaudeSession
from bridge.codex_backend import CodexSession


def text(value: str) -> list[dict]:
    return [{"type": "text", "text": value}]


class Hub:
    async def work_changed(self, session_id: str, busy: bool) -> None:
        pass


class SteerTests(unittest.IsolatedAsyncioTestCase):
    def claude_session(self) -> ClaudeSession:
        sess = ClaudeSession("claude-session", Hub())
        sess.busy = True
        sess.active = {"content": text("active"), "created_at": "now"}
        sess.proc = SimpleNamespace(returncode=None, stdin=SimpleNamespace())
        return sess

    def codex_session(self) -> CodexSession:
        sess = CodexSession("codex-session")
        sess.busy = True
        sess.active = {"content": text("active"), "created_at": "now"}
        sess.active_turn_id = "turn-active"
        return sess

    async def queue_prompts(self, sess, *values: str) -> list[str]:
        for value in values:
            status = await sess.send(text(value), "", False, "manual")
            self.assertEqual(status, "queued")
        return [item["prompt_id"] for item in sess.queue]

    async def test_claude_queue_state_and_steer_route(self):
        sess = self.claude_session()
        first, second, third = await self.queue_prompts(sess, "first", "second", "third")
        self.assertEqual(len({first, second, third}), 3)
        self.assertEqual(
            [item["prompt_id"] for item in sess.queue_state()["queued"]],
            [first, second, third],
        )

        registry = SimpleNamespace(sessions={sess.session_id: sess})
        with patch.object(api_sessions, "_registry", return_value=registry):
            listed = api_sessions.list_prompts(sess.session_id, status="queued")
            self.assertEqual(
                [item["prompt_id"] for item in listed["data"]["queued"]],
                [first, second, third],
            )

            active_before = copy.deepcopy(sess.active)
            inject = AsyncMock()
            sess._inject = inject
            response = await api_sessions.steer_prompts(
                sess.session_id, {"prompt_ids": [third, first]}
            )

        self.assertEqual(response["code"], 0)
        self.assertEqual(
            response["data"], {"steered": True, "prompt_ids": [third, first]}
        )
        self.assertEqual(
            [item["prompt_id"] for item in sess.queue], [second]
        )
        self.assertEqual(sess.active, active_before)
        self.assertEqual(
            [args.args[0]["message"]["content"] for args in inject.await_args_list],
            [text("third"), text("first")],
        )

    async def test_claude_steer_errors_do_not_inject_or_dequeue(self):
        sess = self.claude_session()
        prompt_id = (await self.queue_prompts(sess, "queued"))[0]
        inject = AsyncMock()
        sess._inject = inject
        registry = SimpleNamespace(sessions={sess.session_id: sess})

        with patch.object(api_sessions, "_registry", return_value=registry):
            response = await api_sessions.steer_prompts(
                sess.session_id, {"prompt_ids": [prompt_id, "missing"]}
            )
        self.assertEqual(response["code"], 40001)
        self.assertIn("missing", response["msg"])
        inject.assert_not_awaited()
        self.assertEqual([item["prompt_id"] for item in sess.queue], [prompt_id])

        sess.busy = False
        sess.active = None
        with patch.object(api_sessions, "_registry", return_value=registry):
            response = await api_sessions.steer_prompts(
                sess.session_id, {"prompt_ids": [prompt_id]}
            )
        self.assertEqual(response["code"], 40001)
        self.assertIn("no active turn", response["msg"])
        self.assertEqual([item["prompt_id"] for item in sess.queue], [prompt_id])

    async def test_steer_route_rejects_invalid_ids_and_unknown_session(self):
        response = await api_sessions.steer_prompts("missing", {"prompt_ids": []})
        self.assertEqual(response["code"], 40001)

        registry = SimpleNamespace(sessions={})
        with patch.object(api_sessions, "_registry", return_value=registry):
            response = await api_sessions.steer_prompts(
                "missing", {"prompt_ids": ["prompt"]}
            )
        self.assertEqual(response["code"], 40001)
        self.assertIn("no active turn", response["msg"])

    async def test_codex_start_captures_turn_id(self):
        sess = CodexSession("codex-session")
        sess._resumed = True
        rpc_call = AsyncMock(return_value={"turn": {"id": "turn-from-start"}})
        with (
            patch.object(codex_backend.rpc, "start", new=AsyncMock()),
            patch.object(codex_backend.rpc, "call", new=rpc_call),
            patch.object(codex_backend.hub, "work_changed", new=AsyncMock()),
        ):
            await sess._start_turn(text("active"), "", "manual")

        self.assertEqual(sess.active_turn_id, "turn-from-start")
        # 权限档线程策略未同步时会先补发 thread/resume，故只断言 turn/start 调用
        (turn_call,) = [
            c for c in rpc_call.await_args_list if c.args[0] == "turn/start"
        ]
        self.assertEqual(turn_call.args[0], "turn/start")
        params = turn_call.args[1]
        self.assertEqual(params["threadId"], "codex-session")
        self.assertEqual(params["input"], text("active"))

    async def test_codex_steer_uses_native_turn_steer_in_request_order(self):
        sess = self.codex_session()
        first, second = await self.queue_prompts(sess, "first", "second")
        rpc_call = AsyncMock(return_value={"turnId": "turn-active"})
        with patch.object(codex_backend.rpc, "call", new=rpc_call):
            steered, msg = await sess.steer([second, first])

        self.assertEqual(msg, "")
        self.assertEqual(steered, [second, first])
        self.assertEqual(sess.queue, [])
        self.assertEqual(
            rpc_call.await_args_list,
            [
                call(
                    "turn/steer",
                    {
                        "threadId": "codex-session",
                        "expectedTurnId": "turn-active",
                        "input": text("second"),
                        "clientUserMessageId": second,
                    },
                ),
                call(
                    "turn/steer",
                    {
                        "threadId": "codex-session",
                        "expectedTurnId": "turn-active",
                        "input": text("first"),
                        "clientUserMessageId": first,
                    },
                ),
            ],
        )

    async def test_codex_steer_failure_returns_40001_and_keeps_prompt(self):
        sess = self.codex_session()
        prompt_id = (await self.queue_prompts(sess, "queued"))[0]
        registry = SimpleNamespace(sessions={sess.thread_id: sess})
        rpc_call = AsyncMock(side_effect=RuntimeError("method not found"))
        with (
            patch.object(codex_backend.rpc, "call", new=rpc_call),
            patch.object(api_sessions, "_registry", return_value=registry),
        ):
            response = await api_sessions.steer_prompts(
                sess.thread_id, {"prompt_ids": [prompt_id]}
            )

        self.assertEqual(response["code"], 40001)
        self.assertIn("method not found", response["msg"])
        self.assertEqual(
            [item["prompt_id"] for item in sess.queue], [prompt_id]
        )


if __name__ == "__main__":
    unittest.main()
