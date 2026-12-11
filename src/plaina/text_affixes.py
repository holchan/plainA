"""Bounded, exact prefix and suffix predicates for supplied Text values."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, encode_json

__all__ = [
    "starts_with",
    "ends_with",
    "affix_definition",
    "execute_starts",
    "execute_ends",
]


# The predicate admits the complete request through the same public bounded
# codec used by Runtime.  This keeps the pure helper and its retained leaf on
# one serialization boundary, including JSON punctuation and escaped text.
_LIMITS = Limits(max_bytes=65_536, max_depth=16, max_values=16_384)
_INVALID = "Text affix requires built-in strings"
_UNICODE = "Text affix requires strict Unicode"
_SIZE = "Text affix request exceeds its limits"


def _request(value, affix):
    if type(value) is not str or type(affix) is not str:
        raise ApiError("invalid_command", _INVALID)
    try:
        encode_json([value, affix], limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            raise ApiError("size_limit", _SIZE) from None
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            raise ApiError("invalid_utf8", _UNICODE) from None
        raise ApiError("invalid_command", _INVALID) from None
    return value, affix


def _result(value):
    """Apply the result-side public serialization bound before returning it."""
    try:
        encode_json({"value": {"kind": "json", "value": value}}, limits=_LIMITS)
    except SerializationError as error:  # pragma: no cover - bool is bounded
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            raise ApiError("size_limit", _SIZE) from None
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            raise ApiError("invalid_utf8", _UNICODE) from None
        raise ApiError("invalid_command", _INVALID) from None
    return value


def starts_with(value: str, prefix: str) -> bool:
    """Return whether *value* begins with the exact supplied *prefix*.

    Both operands must be built-in strings containing Unicode scalar values.
    Empty prefixes are true; matching is case-sensitive and code-point exact.
    """
    value, prefix = _request(value, prefix)
    return _result(value.startswith(prefix))


def ends_with(value: str, suffix: str) -> bool:
    """Return whether *value* ends with the exact supplied *suffix*.

    Empty suffixes are true. No trimming, normalization, case folding, regex
    interpretation or implicit conversion is performed.
    """
    value, suffix = _request(value, suffix)
    return _result(value.endswith(suffix))


def _text_input(inputs, name):
    if type(inputs) is not dict or set(inputs) != {"input", name}:
        raise ApiError("invalid_command", _INVALID)
    values = {}
    for key in ("input", name):
        observation = inputs.get(key)
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            raise ApiError("invalid_command", _INVALID)
        tagged = observation["value"]
        if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
                or tagged.get("kind") != "text"):
            raise ApiError("invalid_command", _INVALID)
        values[key] = tagged.get("value")
    return values["input"], values[name]


def execute_starts(context, inputs):
    """Evaluate a retained ``starts`` leaf using Runtime observations."""
    value, prefix = _text_input(inputs, "prefix")
    return {"value": {"kind": "json", "value": starts_with(value, prefix)}}


def execute_ends(context, inputs):
    """Evaluate a retained ``ends`` leaf using Runtime observations."""
    value, suffix = _text_input(inputs, "suffix")
    return {"value": {"kind": "json", "value": ends_with(value, suffix)}}


def _text_type():
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}


def _json_boolean_type():
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "json"}, "value": {"type": "boolean"}}}


def affix_definition(code: dict, operation: str) -> dict:
    """Declare one stateless pure anchored predicate.

    ``operation`` is ``"starts"`` or ``"ends"``.  The detached Code record
    identifies a retained copy of this module; Runtime verifies that capture
    and the installed artifact when the definition is explicitly published.
    """
    if type(operation) is not str or operation not in {"starts", "ends"}:
        raise ApiError("invalid_declaration", "Unknown text affix operation")
    code = detached(code)
    code["entrypoint"] = "execute_" + operation
    affix = "prefix" if operation == "starts" else "suffix"
    text = _text_type()
    return detached({
        "ports": [
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "input", "direction": "in", "mode": "value",
             "cardinality": "one", "type": text},
            {"id": affix, "direction": "in", "mode": "value",
             "cardinality": "one", "type": text},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": _json_boolean_type()},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })
