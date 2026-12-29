"""Shared model resolution for session creation and prompt turns.

Model identifiers are intentionally kept verbatim. Values may contain
provider, backend, or gateway namespace segments, so trimming at ``/`` would
discard routing information. Backend-specific model canonicalization remains
at the backend dispatch boundary.
"""
from __future__ import annotations


def _nonempty_model(value: object) -> str:
    return str(value or "").strip()


def resolve_request_model(body: dict, session_meta: dict | None = None,
                          default_model: str = "") -> str:
    """Resolve a model with one fixed bridge-wide priority.

    ``body.model`` > ``body.metadata.model`` > stored session model >
    caller-provided default. Empty values are treated as unset.
    """
    for source in (body.get("model"),
                   (body.get("metadata") or {}).get("model")
                   if isinstance(body.get("metadata"), dict) else "",
                   (session_meta or {}).get("model"),
                   (session_meta or {}).get("last_model")):
        model = _nonempty_model(source)
        if model:
            return model
    return _nonempty_model(default_model)


def add_model_echo(data: dict, model: str) -> dict:
    """Add response model fields without replacing a caller-provided value."""
    result = dict(data or {})
    effective = model or None
    result.setdefault("model", effective)
    result.setdefault("effective_model", effective)
    return result
