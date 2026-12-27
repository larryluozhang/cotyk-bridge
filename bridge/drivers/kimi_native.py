from __future__ import annotations

import asyncio
import json
from urllib.parse import quote

from ..extensions import ExtensionSpec, redact_secrets
from .base import ProviderDriver, TurnResult
from ._compat import result_from_response


class KimiNativeDriver(ProviderDriver):
    driver_id = "kimi-native"
    provider_name = "kimi"

    _RAW_STATE_EXTENSION = ExtensionSpec(
        name="kimi.session.get_raw_state",
        title="获取原生会话状态",
        description="只读返回 Kimi 原生服务当前会话状态（已脱敏）",
        params_schema={"type": "object", "properties": {}, "additionalProperties": False},
        min_role="operator",
        confirm=False,
        timeout_ms=10000,
    )

    def extensions(self, session_id: str) -> dict[str, ExtensionSpec]:
        return {self._RAW_STATE_EXTENSION.name: self._RAW_STATE_EXTENSION}

    async def execute_extension(self, session_id: str, name: str, params: dict) -> dict:
        if name != self._RAW_STATE_EXTENSION.name:
            raise LookupError(name)
        from .. import kimi_native_proxy

        state = await asyncio.to_thread(self._read_raw_state, session_id)
        return redact_secrets(state)

    @staticmethod
    def _read_raw_state(session_id: str) -> dict:
        """只读原生会话详情；连接异常保留给 API 层映射 502/503。"""
        from .. import kimi_native_proxy

        status, body = kimi_native_proxy._request(
            "GET", f"/api/v1/sessions/{quote(session_id, safe='')}", timeout=5.0)
        if status == 404:
            raise LookupError(session_id)
        if status != 200:
            try:
                parsed = json.loads(body) if body else {}
            except json.JSONDecodeError:
                parsed = {}
            detail = parsed.get("msg") if isinstance(parsed, dict) else ""
            raise kimi_native_proxy.NativeProxyError(
                status, body, str(detail or f"native session status={status}"))
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError as exc:
            raise kimi_native_proxy.NativeProxyError(
                502, body, "原生会话状态响应不是 JSON") from exc
        data = parsed.get("data") if isinstance(parsed, dict) else None
        if not isinstance(data, dict) or not data.get("id"):
            raise LookupError(session_id)
        return data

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

    def rename_title(self, session_id: str, title: str) -> TurnResult:
        """把非空标题同步到原生 POST /sessions/{id}/profile（原生 schema minLength=1）。"""
        title = (title or "").strip()
        if not title:
            return TurnResult(ok=True, data={"title": title})
        from urllib.parse import quote
        from .. import kimi_native_proxy

        status, body = kimi_native_proxy._request(
            "POST", f"/api/v1/sessions/{quote(session_id, safe='')}/profile",
            payload={"title": title}, timeout=8.0)
        if status < 200 or status >= 300:
            return TurnResult(
                ok=False, http_status=502, code=50201,
                msg=f"原生重命名返回 HTTP {status}: {body[:200].decode('utf-8', 'replace')}")
        try:
            parsed = json.loads(body) if body else {}
        except Exception:
            parsed = {}
        if isinstance(parsed, dict) and parsed.get("code") not in (0, None):
            return TurnResult(
                ok=False, http_status=502, code=50201,
                msg=f"原生重命名失败: {parsed.get('msg') or parsed.get('code')}")
        return TurnResult(ok=True, data={"title": title})

    def read_context_usage(self, session_id: str) -> tuple[int, int]:
        """优先 WS 实时用量缓存，缺失时读原生 context/summary。"""
        from urllib.parse import quote
        from .. import api_sessions as _as, kimi_native_proxy

        cached = _as._cached_context_usage(session_id)
        if cached[0] > 0:
            return cached

        status, body = kimi_native_proxy._request(
            "GET",
            f"/api/v1/sessions/{quote(session_id, safe='')}/context/summary",
            timeout=4.0)
        if status != 200:
            return 0, 0
        try:
            parsed = json.loads(body)
            tk = ((parsed.get("data") or {}).get("tokens") or {})
            used, max_t = int(tk.get("used") or 0), int(tk.get("max") or 0)
        except Exception:
            return 0, 0
        return (used, max_t) if used > 0 else (0, 0)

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

    async def read_messages(self, session_id: str, body: dict) -> TurnResult:
        from .. import api_sessions

        return await api_sessions._read_native_messages(session_id, body)

    def list_approvals(self, session_id: str, status: str) -> list[dict] | None:
        from .. import api_interact
        return api_interact._list_native_interactions(session_id, status, "approval")

    def respond_approval(self, session_id: str, approval_id: str, body: dict) -> bool:
        from .. import api_interact
        return api_interact._respond_native_interaction(
            session_id, approval_id, body, "approval")

    def list_questions(self, session_id: str, status: str) -> list[dict] | None:
        from .. import api_interact
        return api_interact._list_native_interactions(session_id, status, "question")

    def respond_question(self, session_id: str, question_id: str, body: dict) -> bool:
        from .. import api_interact
        return api_interact._respond_native_interaction(
            session_id, question_id, body, "question")

    @staticmethod
    def _native_records(session_id: str) -> list[dict]:
        from .. import wire_canonical

        directory = wire_canonical.find_session_dir(session_id)
        wire = directory / "agents" / "main" / "wire.jsonl" if directory else None
        if wire is None or not wire.is_file():
            return []
        return wire_canonical.parse_native_wire_cached(wire)[::-1]

    async def read_turns(self, session_id: str, params: dict) -> TurnResult:
        import asyncio

        records = await asyncio.to_thread(self._native_records, session_id)
        return TurnResult(data={"items": records})

    async def read_subagent_turns(self, session_id: str, agent_id: str,
                                  params: dict) -> TurnResult:
        import asyncio
        from .. import kimi_native_proxy
        try:
            data = await asyncio.to_thread(
                kimi_native_proxy.list_agent_turns, session_id, agent_id,
                int((params or {}).get("page_size") or 50),
                int((params or {}).get("before_ordinal") or 0))
            return TurnResult(data={"turns": data.get("turns") or [],
                                    "has_more": bool(data.get("has_more")),
                                    "meta": data.get("meta")})
        except kimi_native_proxy.NativeProxyError as exc:
            if exc.status is not None:
                parsed = getattr(exc, "parsed", None) or {}
                code = parsed.get("code")
                msg = parsed.get("msg") or parsed.get("message") or exc.detail
                return TurnResult(ok=False,
                                  code=code if isinstance(code, int) and code else 40404,
                                  msg=str(msg))
            try:
                from .. import kimi_sdk_backend
                local = await asyncio.to_thread(
                    kimi_sdk_backend.read_subagent_turns,
                    session_id, agent_id)
                if local is not None:
                    _sdir, records, meta = local
                    return TurnResult(data={"records": records, "meta": meta})
            except Exception:
                pass
            return TurnResult(ok=False, code=40404, msg="子代理转录不存在")

    def list_interactions(self, session_id: str, status: str) -> list[dict]:
        from .. import api_interactions

        items = api_interactions._list_native_interactions(session_id, status)
        return [{
            "interaction_id": item.get("interaction_id", ""),
            "kind": item.get("kind", "approval"),
            "request": item.get("request") or {},
            "created_at": item.get("created_at", ""),
        } for item in items]

    def respond_interaction(
        self, session_id: str, interaction_id: str, body: dict
    ) -> TurnResult:
        from .. import api_interactions
        from ._compat import result_from_response

        return result_from_response(
            api_interactions._respond_native_interaction(
                session_id, interaction_id, body))


