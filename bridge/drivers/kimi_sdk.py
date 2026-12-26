from __future__ import annotations

from .base import ProviderDriver, TurnResult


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


async def _cancel_registry(session_id: str) -> TurnResult:
    from .. import api_interactions

    reg = api_interactions._registry()
    sess = reg.sessions.get(session_id)
    if sess and getattr(sess, "busy", False):
        await sess.interrupt()
        return TurnResult(data={"ok": True})
    return TurnResult(data={"ok": False})


