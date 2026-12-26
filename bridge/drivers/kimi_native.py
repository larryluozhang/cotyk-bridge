from __future__ import annotations

from .base import ProviderDriver, TurnResult
from ._compat import result_from_response


class KimiNativeDriver(ProviderDriver):
    driver_id = "kimi-native"
    provider_name = "kimi"

    def capabilities(self, session_id: str) -> dict:
        return {
            "compact": "supported",
            "steer": "supported",
            "cancel": "supported",
            "fork": "supported",
            "undo": "supported",
            "contextUsage": "degraded",
            "subagent": "supported",
            "interactions": "supported",
        }

    async def send_prompt(self, session_id: str, body: dict) -> TurnResult:
        from .. import api_sessions as _as

        content = await _as._prepare_prompt_content(body)  # type: ignore[attr-defined]
        if content is None:
            return TurnResult(ok=False, code=40000, msg="empty content")
        routed = await _as._route_native_prompt(session_id, content, body)
        if routed is not None:
            return result_from_response(routed)
        return await _as._send_registry_prompt(
            session_id, body, content=content,
            legacy_kimi=True)

    async def steer(self, session_id: str, body: dict) -> TurnResult:
        from .. import api_sessions as _as

        prompt_ids = body.get("prompt_ids")
        if (not isinstance(prompt_ids, list) or not prompt_ids
                or not all(isinstance(pid, str) and pid for pid in prompt_ids)):
            return TurnResult(ok=False, code=40001,
                              msg="prompt_ids must be a non-empty array of strings")
        routed = await _as._route_native_steer(session_id, prompt_ids)
        if routed is not None:
            return result_from_response(routed)
        return await _as._steer_registry(
            session_id, prompt_ids, queued_hint=True)

    async def cancel(self, session_id: str) -> TurnResult:
        from .. import api_interactions as _ai

        return result_from_response(await _ai._cancel_native(session_id))

    async def undo(self, session_id: str, body: dict) -> TurnResult:
        from .. import api_sessions as _as

        count = int((body or {}).get("count", 1))
        from .. import kimi_native_proxy

        def _undo():
            turns = kimi_native_proxy.list_turns(session_id)
            if count < 1 or count > len(turns):
                err = kimi_native_proxy.NativeProxyError(
                    200, b"",
                    f"可撤销轮数不足（原生现有 {len(turns)} 轮，"
                    f"请求撤销 {count} 轮）")
                err.parsed = {"code": 40911, "msg": err.detail}  # type: ignore[attr-defined]
                raise err
            turn_id = turns[-count].get("turn_id") or ""
            return kimi_native_proxy.run_session_action(
                session_id, "undo", {"turn_id": turn_id})

        parsed, err = await _as._native_action_call(session_id, "undo", _undo)
        if err is not None:
            return result_from_response(err)
        removed = ((parsed.get("data") or {}).get("removed_turn_ids")
                   if isinstance(parsed, dict) else None) or []
        return TurnResult(data={"msg": f"已撤销 {len(removed)} 轮"})

    async def fork(self, session_id: str, body: dict) -> TurnResult:
        from .. import api_sessions as _as
        from .. import kimi_native_proxy

        parsed, err = await _as._native_action_call(
            session_id, "fork",
            lambda: kimi_native_proxy.run_session_action(session_id, "fork"))
        if err is not None:
            return result_from_response(err)
        data = (parsed.get("data") or {}) if isinstance(parsed, dict) else {}
        new_id = data.get("id") or ""
        if not new_id:
            return TurnResult(ok=False, code=50201, msg="原生 fork 未返回新会话 id")
        return TurnResult(data={"id": new_id, "new_session_id": new_id})

    async def compact(self, session_id: str, op: dict, emit) -> object:
        from .. import compact_drivers

        return await compact_drivers.run_kimi_native_compact(session_id, op, emit)

    async def compact_action(self, session_id: str) -> object:
        from .. import api_sessions as _as
        from .. import kimi_native_proxy

        parsed, err = await _as._native_action_call(
            session_id, "compact",
            lambda: kimi_native_proxy.run_session_action(session_id, "compact"))
        return parsed, err


