from __future__ import annotations

from .base import ProviderDriver, TurnResult
from .claude_stream_json import _cancel_registry


class KimiSdkDriver(ProviderDriver):
    driver_id = "kimi-sdk-legacy"
    provider_name = "kimi"

    def capabilities(self, session_id: str) -> dict:
        return {
            "compact": "unsupported",
            "steer": "supported",
            "cancel": "supported",
            "fork": "unsupported",
            "undo": "unsupported",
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
                                         queued_hint=True)  # type: ignore[attr-defined]

    async def cancel(self, session_id: str) -> TurnResult:
        return await _cancel_registry(session_id)

    async def undo(self, session_id: str, body: dict) -> TurnResult:
        return TurnResult(ok=False, code=40911, msg="kimi 会话不支持 undo")

    async def fork(self, session_id: str, body: dict) -> TurnResult:
        return TurnResult(ok=False, code=40911, msg="kimi 会话不支持 fork")

    async def compact(self, session_id: str, op: dict, emit) -> object:
        from .. import compact_drivers

        return compact_drivers._sdk_unsupported()  # type: ignore[attr-defined]

    async def compact_action(self, session_id: str) -> object:
        from .. import compact_drivers

        return compact_drivers._sdk_unsupported(), None

    async def read_messages(self, session_id: str, body: dict) -> TurnResult:
        from .. import api_sessions

        return await api_sessions._read_kimi_messages(session_id, body)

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
        from .. import wire_canonical

        directory = wire_canonical.find_session_dir(session_id)
        wire = directory / "agents" / "main" / "wire.jsonl" if directory else None
        if wire is not None and wire.is_file():
            records = await __import__("asyncio").to_thread(
                wire_canonical.parse_native_wire_cached, wire
            )
            return TurnResult(data={"items": records[::-1]})
        from .. import kimi_sdk_backend
        records = kimi_sdk_backend.read_sdk_context(session_id)
        if records is not None:
            return TurnResult(data={"items": records[::-1]})
        return TurnResult(data={"items": []})

    async def read_subagent_turns(self, session_id: str, agent_id: str,
                                  params: dict) -> TurnResult:
        import asyncio
        from .. import kimi_sdk_backend
        result = await asyncio.to_thread(
            kimi_sdk_backend.read_subagent_turns, session_id, agent_id)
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


