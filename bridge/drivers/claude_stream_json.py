from __future__ import annotations

from .base import ProviderDriver, TurnResult


class ClaudeStreamJsonDriver(ProviderDriver):
    driver_id = "claude-stream-json"
    provider_name = "claude"

    def capabilities(self, session_id: str) -> dict:
        return {
            "compact": "degraded",
            "steer": "unsupported",
            "cancel": "supported",
            "fork": "supported",
            "undo": "supported",
            "contextUsage": "supported",
            "subagent": "supported",
            "interactions": "supported",
        }

    async def send_prompt(self, session_id: str, body: dict) -> TurnResult:
        from .. import api_sessions as _as

        return await _as._send_sdk_prompt(session_id, body)  # type: ignore[attr-defined]

    async def steer(self, session_id: str, body: dict) -> TurnResult:
        from .. import api_sessions as _as

        prompt_ids = body.get("prompt_ids")
        if (not isinstance(prompt_ids, list) or not prompt_ids
                or not all(isinstance(pid, str) and pid for pid in prompt_ids)):
            return TurnResult(ok=False, code=40001,
                              msg="prompt_ids must be a non-empty array of strings")
        return await _as._steer_registry(session_id, prompt_ids,
                                         queued_hint=False)  # type: ignore[attr-defined]

    async def cancel(self, session_id: str) -> TurnResult:
        return await _cancel_registry(session_id)

    async def undo(self, session_id: str, body: dict) -> TurnResult:
        from .. import api_sessions as _as

        return await _as._undo_claude(session_id, body)  # type: ignore[attr-defined]

    async def fork(self, session_id: str, body: dict) -> TurnResult:
        from .. import api_sessions as _as

        return await _as._fork_claude(session_id)  # type: ignore[attr-defined]

    async def compact(self, session_id: str, op: dict, emit) -> object:
        from .. import compact_drivers

        return await compact_drivers.run_claude_compact(session_id, op, emit)

    async def read_messages(self, session_id: str, body: dict) -> TurnResult:
        from .. import jsonl_store

        items, raw = jsonl_store.read_messages(
            session_id, int(body.get("page_size") or 100), body.get("before_id")
        )
        return TurnResult(data={"items": items, "raw_count": raw})

    def list_approvals(self, session_id: str, status: str) -> list[dict] | None:
        from .. import api_interact
        return api_interact._list_registry_interactions(session_id, status, "approval")

    def respond_approval(self, session_id: str, approval_id: str, body: dict) -> bool:
        from .. import api_interact
        return api_interact._respond_registry_one(
            session_id, approval_id, body, "approval")

    def list_questions(self, session_id: str, status: str) -> list[dict] | None:
        from .. import api_interact
        return api_interact._list_registry_interactions(session_id, status, "question")

    def respond_question(self, session_id: str, question_id: str, body: dict) -> bool:
        from .. import api_interact
        return api_interact._respond_registry_one(
            session_id, question_id, body, "question")

    async def read_turns(self, session_id: str, params: dict) -> TurnResult:
        from .. import jsonl_store

        items, _ = jsonl_store.read_messages(
            session_id, int((params or {}).get("limit") or 10000), None
        )
        return TurnResult(data={"items": items})

    async def read_subagent_turns(self, session_id: str, agent_id: str,
                                  params: dict) -> TurnResult:
        import asyncio
        from .. import claude_subagents
        result = await asyncio.to_thread(
            claude_subagents.read_subagent_records, session_id, agent_id)
        if result is None:
            return TurnResult(ok=False, code=40404, msg="子代理转录不存在")
        _sdir, records, meta = result
        return TurnResult(data={"records": records, "meta": meta})

    def list_interactions(self, session_id: str, status: str) -> list[dict]:
        from .. import api_interactions

        sess = api_interactions._registry().sessions.get(session_id)
        if not sess or status != "pending":
            return []
        return api_interactions._registry_interactions(sess)

    def respond_interaction(
        self, session_id: str, interaction_id: str, body: dict
    ) -> TurnResult | None:
        from .. import api_interactions

        sess = api_interactions._registry().sessions.get(session_id)
        if sess is None:
            return None
        from ._compat import result_from_response

        return result_from_response(
            api_interactions._respond_registry_interaction(
                session_id, interaction_id, body))


async def _cancel_registry(session_id: str) -> TurnResult:
    from .. import api_interactions

    reg = api_interactions._registry()
    sess = reg.sessions.get(session_id)
    if sess and getattr(sess, "busy", False):
        await sess.interrupt()
        return TurnResult(data={"ok": True})
    return TurnResult(data={"ok": False})


