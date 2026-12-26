from __future__ import annotations

from .base import ProviderDriver, TurnResult
from .claude_stream_json import _cancel_registry
from .kimi_sdk import KimiSdkDriver


class KimiAcpDriver(ProviderDriver):
    driver_id = "kimi-acp-legacy"
    provider_name = "kimi"

    def capabilities(self, session_id: str) -> dict:
        return {
            "compact": "unsupported",
            "steer": "supported",
            "cancel": "supported",
            "fork": "unsupported",
            "undo": "unsupported",
            "contextUsage": "unsupported",
            "subagent": "unsupported",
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
        return await KimiSdkDriver().read_messages(session_id, body)

    def list_approvals(self, session_id: str, status: str) -> list[dict] | None:
        return KimiSdkDriver().list_approvals(session_id, status)

    def respond_approval(self, session_id: str, approval_id: str, body: dict) -> bool:
        return KimiSdkDriver().respond_approval(session_id, approval_id, body)

    def list_questions(self, session_id: str, status: str) -> list[dict] | None:
        return KimiSdkDriver().list_questions(session_id, status)

    def respond_question(self, session_id: str, question_id: str, body: dict) -> bool:
        return KimiSdkDriver().respond_question(session_id, question_id, body)

    async def read_turns(self, session_id: str, params: dict) -> TurnResult:
        return await KimiSdkDriver().read_turns(session_id, params)

    async def read_subagent_turns(self, session_id: str, agent_id: str,
                                  params: dict) -> TurnResult:
        return await KimiSdkDriver().read_subagent_turns(
            session_id, agent_id, params)

    def list_interactions(self, session_id: str, status: str) -> list[dict]:
        return KimiSdkDriver().list_interactions(session_id, status)

    def respond_interaction(
        self, session_id: str, interaction_id: str, body: dict
    ) -> TurnResult:
        return KimiSdkDriver().respond_interaction(
            session_id, interaction_id, body
        )


