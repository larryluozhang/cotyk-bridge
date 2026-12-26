from __future__ import annotations

from .base import TurnResult


def result_from_response(resp) -> TurnResult:
    if hasattr(resp, "status_code"):
        content = getattr(resp, "content", None)
        if isinstance(content, dict):
            return TurnResult(
                ok=(content.get("code", 0) == 0),
                data=content.get("data") or {},
                http_status=int(resp.status_code),
                code=int(content.get("code") or 0),
                msg=str(content.get("msg") or ""))
        body = getattr(resp, "body", None)
        if body:
            try:
                import json
                content = json.loads(bytes(body).decode())
            except Exception:
                content = None
            if isinstance(content, dict):
                return TurnResult(
                    ok=(content.get("code", 0) == 0),
                    data=content.get("data") or {},
                    http_status=int(resp.status_code),
                    code=int(content.get("code") or 0),
                    msg=str(content.get("msg") or ""))
        return TurnResult(ok=False, http_status=int(resp.status_code))
    if isinstance(resp, dict):
        return TurnResult(
            ok=(resp.get("code", 0) == 0),
            data=resp.get("data") if isinstance(resp.get("data"), dict) else {},
            code=int(resp.get("code") or 0),
            msg=str(resp.get("msg") or ""))
    return TurnResult()
