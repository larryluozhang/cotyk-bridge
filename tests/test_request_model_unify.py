"""Kimi-bridge-unify: request model resolution and per-turn echo.

- Priority is fixed at body.model > body.metadata.model > stored session model
  > caller default, never trimming namespace segments on the way to Claude/Codex.
- The registry send_prompt path uses the same resolver and echoes the adopted
  model in its response data without dropping the existing status field.
"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge import request_model

def _run_async(coro):
    return asyncio.run(coro)


class TestResolveRequestModel(unittest.TestCase):
    def test_body_model_beats_metadata_model(self):
        body = {"model": "  top-model ", "metadata": {"model": "meta-model"}}
        self.assertEqual(request_model.resolve_request_model(body), "top-model")

    def test_metadata_model_used_when_body_model_empty(self):
        body = {"metadata": {"model": "meta-model"}}
        self.assertEqual(request_model.resolve_request_model(body), "meta-model")

    def test_stored_session_model_used_when_no_request_model(self):
        body = {}
        meta = {"model": "stored-model", "last_model": "last-model"}
        self.assertEqual(
            request_model.resolve_request_model(body, meta), "stored-model")

    def test_last_model_used_when_no_top_level_model(self):
        body = {}
        meta = {"model": "", "last_model": "last-model"}
        self.assertEqual(request_model.resolve_request_model(body, meta), "last-model")

    def test_default_model_as_last_resort(self):
        self.assertEqual(
            request_model.resolve_request_model({}, None, "default-model"),
            "default-model")

    def test_metadata_non_dict_is_ignored(self):
        body = {"metadata": "not-a-dict"}
        meta = {"last_model": "last-model"}
        self.assertEqual(request_model.resolve_request_model(body, meta), "last-model")

    def test_whitespace_models_are_empty(self):
        self.assertEqual(request_model.resolve_request_model({"model": "  "}), "")


class TestModelEcho(unittest.TestCase):
    def test_echo_adds_model_fields_and_keeps_status(self):
        data = request_model.add_model_echo({"status": "running"}, "gw/ns-model-a")
        self.assertEqual(data["status"], "running")
        self.assertEqual(data["model"], "gw/ns-model-a")
        self.assertEqual(data["effective_model"], "gw/ns-model-a")

    def test_echo_none_when_no_model(self):
        data = request_model.add_model_echo({"status": "queued"}, "")
        self.assertEqual(data["status"], "queued")
        self.assertIsNone(data["model"])
        self.assertIsNone(data["effective_model"])

    def test_echo_keeps_caller_model(self):
        data = request_model.add_model_echo(
            {"status": "running", "model": "existing"}, "gw/ns-model-a")
        self.assertEqual(data["model"], "existing")
        self.assertEqual(data["effective_model"], "gw/ns-model-a")

    def test_echo_preserves_additional_fields(self):
        data = request_model.add_model_echo({"status": "running", "extra": 1}, "m")
        self.assertEqual(data["extra"], 1)
        self.assertEqual(data["status"], "running")


class TestRegistryPrompt(unittest.TestCase):
    """send_prompt uses the shared resolver and echoes model fields."""

    def setUp(self):
        import tempfile
        from bridge import session_meta

        self._tmp = tempfile.TemporaryDirectory()
        self._old_meta_dir = session_meta.SESSIONS_META_DIR
        session_meta.SESSIONS_META_DIR = Path(self._tmp.name)

    def tearDown(self):
        from bridge import session_meta

        session_meta.SESSIONS_META_DIR = self._old_meta_dir
        self._tmp.cleanup()

    def _run_send(self, body):
        from bridge import api_sessions

        sess = mock.MagicMock()
        registry = mock.MagicMock()
        registry.get.return_value = sess
        content = [{"type": "text", "text": "hi"}]

        async def _send():
            fut = asyncio.Future()
            fut.set_result("running")
            sess.send.return_value = fut
            with mock.patch.object(api_sessions, "_registry", return_value=registry), \
                 mock.patch.object(api_sessions, "_prepare_prompt_content",
                                   return_value=content), \
                 mock.patch.object(api_sessions, "_model_gate", return_value=None):
                return await api_sessions._send_registry_prompt("sid-echo", body)

        return _run_async(_send()), sess

    def test_metadata_model_is_used_when_no_body_model(self):
        result, sess = self._run_send(
            {"metadata": {"model": "gw/ns-model-a"}})
        self.assertEqual(sess.send.call_args.kwargs["model"], "gw/ns-model-a")
        self.assertEqual(result.data["status"], "running")
        self.assertEqual(result.data["model"], "gw/ns-model-a")
        self.assertEqual(result.data["effective_model"], "gw/ns-model-a")

    def test_body_model_beats_metadata_model(self):
        result, sess = self._run_send({
            "model": "top-model", "metadata": {"model": "meta-model"}})
        self.assertEqual(sess.send.call_args.kwargs["model"], "top-model")
        self.assertEqual(result.data["model"], "top-model")
        self.assertEqual(result.data["effective_model"], "top-model")

    def test_no_model_stays_empty(self):
        result, sess = self._run_send({})
        self.assertEqual(sess.send.call_args.kwargs["model"], "")
        self.assertIsNone(result.data["model"])
        self.assertIsNone(result.data["effective_model"])


class TestClaudeCodexNamespacePreservation(unittest.TestCase):
    """Models with a slash must reach Claude --model / Codex turn/start intact."""

    def test_claude_keeps_full_namespace_model(self):
        import asyncio
        import bridge.claude_proc as cp
        import bridge.cred_sync as cred_sync

        created = {}

        async def fake_spawn(*args, **kwargs):
            created["args"] = list(args)
            proc = mock.MagicMock()
            proc.returncode = None
            proc.stdin = mock.AsyncMock()
            proc.stdout = mock.AsyncMock()
            proc.stderr = mock.AsyncMock()

            async def wait():
                return 0

            proc.wait = wait
            return proc

        sess = cp.ClaudeSession("sid-c", mock.MagicMock())
        with mock.patch.object(asyncio, "create_subprocess_exec", new=fake_spawn), \
             mock.patch.object(cred_sync, "spawn_cli_env", return_value={}):
            _run_async(sess.ensure_proc(
                model="gw/ns-model-a", permission_mode="auto", plan_mode=False))
        self.assertIn("gw/ns-model-a", created["args"])
        self.assertIn("--model", created["args"])
        if sess._stderr_task:
            sess._stderr_task.cancel()

    def test_codex_keeps_full_namespace_model(self):
        import bridge.codex_backend as cb

        sess = cb.CodexSession("tid-x")
        rpc_call = mock.AsyncMock(return_value={"turn": {"id": "t1"}})
        params_holder = {}

        async def record_call(method, params=None, **kw):
            params_holder["params"] = params
            return {"turn": {"id": "t1"}}

        with mock.patch.object(cb.rpc, "start", new=mock.AsyncMock()), \
             mock.patch.object(cb.rpc, "call", new=record_call), \
             mock.patch.object(cb, "_effective_model",
                               side_effect=lambda m: m):
            _run_async(sess._start_turn(
                [{"type": "text", "text": "hi"}], "gw/ns-model-a", "manual"))
        self.assertEqual(params_holder["params"].get("model"), "gw/ns-model-a")


if __name__ == "__main__":
    unittest.main()
