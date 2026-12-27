from __future__ import annotations

import re
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass, field, replace
from typing import Any


_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*\.[a-zA-Z0-9_.]{1,64}$")
_OWNER_TERMS = ("delete", "reset", "rotate", "revoke", "secret")
_SENSITIVE_TERMS = (
    "token", "secret", "password", "api_key", "apikey",
    "authorization", "cookie", "private_key",
)


@dataclass(frozen=True)
class ExtensionSpec:
    name: str
    title: str
    description: str = ""
    params_schema: dict = field(
        default_factory=lambda: {"type": "object", "additionalProperties": False})
    min_role: str = "operator"
    confirm: bool = False
    timeout_ms: int = 15000


def validate_spec(spec: ExtensionSpec, provider_name: str) -> ExtensionSpec:
    if not isinstance(spec, ExtensionSpec):
        raise ValueError("extension spec must be ExtensionSpec")
    if not isinstance(spec.name, str) or not _NAME_PATTERN.fullmatch(spec.name):
        raise ValueError("extension name is invalid")
    if not spec.name.startswith(f"{provider_name}."):
        raise ValueError(f"extension name must be scoped to {provider_name}")
    if spec.min_role not in ("operator", "owner"):
        raise ValueError("extension min_role must be operator or owner")
    if (isinstance(spec.timeout_ms, bool)
            or not isinstance(spec.timeout_ms, int)
            or spec.timeout_ms < 1000
            or spec.timeout_ms > 120000):
        raise ValueError("extension timeout_ms must be between 1000 and 120000")
    lowered = spec.name.lower()
    if any(term in lowered for term in _OWNER_TERMS):
        return replace(spec, min_role="owner")
    return spec


def spec_public_dict(spec: ExtensionSpec) -> dict:
    return {
        "title": spec.title,
        "description": spec.description,
        "paramsSchema": spec.params_schema,
        "minRole": spec.min_role,
        "confirm": spec.confirm,
        "timeoutMs": spec.timeout_ms,
    }


def _type_matches(value: Any, expected: str | list[str]) -> bool:
    types = expected if isinstance(expected, list) else [expected]
    for type_name in types:
        if type_name == "object" and isinstance(value, dict):
            return True
        if type_name == "string" and isinstance(value, str):
            return True
        if type_name == "boolean" and isinstance(value, bool):
            return True
        if type_name == "integer" and isinstance(value, int) and not isinstance(value, bool):
            return True
        if type_name == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
            return True
        if type_name == "array" and isinstance(value, list):
            return True
    return False


def _validate_value(schema: Mapping[str, Any], value: Any, path: str) -> str | None:
    label = path or "params"
    expected = schema.get("type")
    if expected and not _type_matches(value, expected):
        types = expected if isinstance(expected, list) else [expected]
        return f"{label} must be {'/'.join(map(str, types))}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{label} is not allowed"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            return f"{label} is below minimum"
        if "maximum" in schema and value > schema["maximum"]:
            return f"{label} is above maximum"
    if isinstance(value, str) and "maxLength" in schema and len(value) > schema["maxLength"]:
        return f"{label} is too long"
    if isinstance(value, dict):
        properties = schema.get("properties")
        if not isinstance(properties, dict):
            properties = {}
        for key in schema.get("required") or []:
            if key not in value:
                return f"{label} requires {key}"
        if schema.get("additionalProperties") is False and any(
                key not in properties for key in value):
            return f"{label} has unexpected property"
        for key, item in value.items():
            child_schema = properties.get(key)
            if isinstance(child_schema, dict):
                error = _validate_value(child_schema, item, key)
                if error is not None:
                    return error
    if isinstance(value, list):
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                error = _validate_value(item_schema, item, f"{label}[{index}]")
                if error is not None:
                    return error
    return None


def validate_params(schema: Mapping[str, Any], params: Any) -> str | None:
    return _validate_value(schema, params, "")


def redact_secrets(obj: Any) -> Any:
    if isinstance(obj, list):
        return [redact_secrets(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(redact_secrets(item) for item in obj)
    if isinstance(obj, dict):
        result: MutableMapping[str, Any] = {}
        for key, value in obj.items():
            lowered = str(key).lower()
            result[str(key)] = (
                "***"
                if any(term in lowered for term in _SENSITIVE_TERMS)
                else redact_secrets(value)
            )
        return result
    return obj
