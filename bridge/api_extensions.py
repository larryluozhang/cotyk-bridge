from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse

from . import authz, driver_router, extensions
from . import grants as grants_mod
from .audit import log_event
from .config import envelope


router = APIRouter(prefix="/api/v1/sessions")
log = logging.getLogger("uvicorn")
_TOKEN_PATTERN = re.compile(
    r"(?i)(token|secret|password|api[_-]?key|authorization|cookie|private[_-]?key)"
    r"\s*=\s*[^&\s]+")


def _response(status: int, code: int, msg: str) -> JSONResponse:
    return JSONResponse(envelope({}, code=code, msg=msg), status)


def _audit(actor: str, role: authz.Role, provider: str, extension_name: str,
           session_id: str, ok: bool, status: int) -> None:
    log_event(
        event="provider_extension",
        actor=actor,
        role=role.value,
        endpoint=f"{provider}:{extension_name}",
        summary=f"sid={session_id} ok={ok}",
        status=status,
    )


def _clean_error(exc: Exception) -> str:
    message = re.sub(r"(?i)bearer\s+\S+", "Bearer ***", str(exc))
    message = _TOKEN_PATTERN.sub(r"\1=***", message)
    return f"extension execution failed: {type(exc).__name__}: {message[:200]}"


@router.get("/{session_id}/extensions")
async def list_extensions(session_id: str):
    driver = driver_router.get_driver(session_id)
    provider = str(getattr(driver, "provider_name", "") or "")
    result: dict[str, dict] = {}
    for name, spec in driver.extensions(session_id).items():
        try:
            valid = extensions.validate_spec(spec, provider)
            if name != valid.name or name != spec.name:
                continue
            result[name] = extensions.spec_public_dict(valid)
        except Exception:
            continue
    return envelope(result, code=0, msg="")


@router.post("/{session_id}/extensions/{extension_name}")
async def run_extension(
    session_id: str,
    extension_name: str,
    request: Request,
    body: Any = Body(default_factory=dict),
):
    actor, role = authz.actor_from_request(request)
    try:
        driver = driver_router.get_driver(session_id)
        provider = str(getattr(driver, "provider_name", "") or "")
    except Exception:
        _audit(actor, role, "", extension_name, session_id, False, 404)
        return _response(404, 40420, "extension not supported by this session")
    try:
        spec = extensions.validate_spec(
            driver.extensions(session_id).get(extension_name), provider)
        if extension_name != spec.name:
            raise ValueError("extension declaration key mismatch")
    except Exception:
        _audit(actor, role, provider, extension_name, session_id, False, 404)
        return _response(404, 40420, "extension not supported by this session")

    if role.rank < authz.Role(spec.min_role).rank:
        _audit(actor, role, provider, extension_name, session_id, False, 403)
        return _response(403, 40300, "forbidden: requires extension role")

    payload = authz.capability_payload_from_request(request)
    if payload is not None and role is not authz.Role.OWNER:
        scopes = payload.get("scopes") or []
        if "session.extension" not in scopes and f"ext:{extension_name}" not in scopes:
            _audit(actor, role, provider, extension_name, session_id, False, 403)
            return _response(403, 40300, "forbidden: extension capability required")

    device = authz.device_from_request(request)
    if device and device.get("role") != "owner":
        authz_for_driver = grants_mod.effective_authz(
            device["device_id"], provider)
        has_any_grant = False
        if authz_for_driver is None:
            grants = grants_mod.load_grants()
            has_any_grant = any(
                grant.get("device_id") == device["device_id"]
                for grant in grants
            )
        if (authz_for_driver is not None
                and (authz_for_driver.get("role") is None
                     or authz.Role(authz_for_driver["role"]).rank
                     < authz.Role(spec.min_role).rank)):
            _audit(actor, role, provider, extension_name, session_id, False, 403)
            return _response(403, 40300, "forbidden: no grant for this backend")
        if authz_for_driver is None and has_any_grant:
            _audit(actor, role, provider, extension_name, session_id, False, 403)
            return _response(403, 40300, "forbidden: no grant for this backend")

    if not isinstance(body, dict):
        _audit(actor, role, provider, extension_name, session_id, False, 400)
        return _response(400, 40020, "invalid extension params: params must be object")
    params_error = extensions.validate_params(spec.params_schema, body)
    if params_error is not None:
        _audit(actor, role, provider, extension_name, session_id, False, 400)
        return _response(400, 40020, f"invalid extension params: {params_error}")

    try:
        result = await asyncio.wait_for(
            driver.execute_extension(session_id, extension_name, body),
            timeout=spec.timeout_ms / 1000.0)
    except asyncio.TimeoutError:
        _audit(actor, role, provider, extension_name, session_id, False, 504)
        return _response(504, 50420, "extension execution timed out")
    except LookupError:
        _audit(actor, role, provider, extension_name, session_id, False, 404)
        return _response(404, 40420, "extension not supported by this session")
    except Exception as exc:
        log.exception("extension execution failed: %s", extension_name)
        _audit(actor, role, provider, extension_name, session_id, False, 502)
        return _response(502, 50220, _clean_error(exc))

    _audit(actor, role, provider, extension_name, session_id, True, 200)
    return envelope({
        "extension": extension_name,
        "result": extensions.redact_secrets(result),
    })
