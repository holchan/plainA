"""A bounded literal substring decision over supplied text, without I/O."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["contains_text", "contains_definition", "execute_contains"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def contains_text(value: str, needle: str) -> bool:
    """Match exact contiguous code points, case-sensitively; refuse empty needles.

    Validate and detach both operands together before deciding, even for empty
    text. The compact JSON request, including keys and escaping, has a 65536-byte
    budget. This also bounds each operand's raw UTF-8 to at most 65536 bytes.
    """
    try:
        request = decode_json(
            encode_json({"value": value, "needle": needle}, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            raise ApiError("invalid_utf8", "Contains requires strict Unicode text") from None
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            raise ApiError("size_limit", "Contains request exceeds serialization limits") from None
        raise ApiError("invalid_command", "Contains requires built-in text operands") from None
    value, needle = request["value"], request["needle"]
    if type(value) is not str or type(needle) is not str:
        raise ApiError("invalid_command", "Contains requires built-in text operands")
    if not needle:
        raise ApiError("invalid_command", "Contains requires a nonempty needle")
    return needle in value


def execute_contains(context, inputs):
    """Transform resolved Runtime Observations through the ordinary leaf ABI."""
    result = contains_text(inputs["input"]["value"]["value"],
                           inputs["needle"]["value"]["value"])
    return {"value": {"kind": "json", "value": result}}


def _value_type(kind, payload):
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": kind}, "value": {"type": payload}}}


def contains_definition(code: dict) -> dict:
    """Declare a pure leaf using caller-retained source, digest and artifact pins.

    Only the detached Code entrypoint changes. Construction neither publishes
    the declaration nor reads sources, evaluates text or submits an occurrence.
    Runtime owns publication validation, current evaluation and retained runs.
    """
    code = detached(code)
    code["entrypoint"] = "execute_contains"
    return {
        "ports": [
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            *[{"id": name, "direction": "in", "mode": "value", "cardinality": "one",
               "type": _value_type("text", "string")} for name in ("input", "needle")],
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": _value_type("json", "boolean")},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    }
