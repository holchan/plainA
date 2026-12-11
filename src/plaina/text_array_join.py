"""Pure joining of one decoded JSON string array.

The existing :func:`plaina.text.join` leaf accepts many tagged Text inputs.  This
leaf keeps a decoded JSON collection together, validates it at the consumption
boundary, and then delegates the actual ordering and separator semantics to that
public text operation.
"""

from __future__ import annotations

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json
from plaina import text

__all__ = ["join_array", "array_join_definition", "execute_join"]


_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_TEXT_LIMIT = 65536


def _size_error(error: SerializationError) -> ApiError:
    if error.code == "invalid_unicode":
        return ApiError("invalid_utf8", "Array Join requires strict UTF-8 text")
    return ApiError("size_limit", "Array Join input exceeds its bounded serialization")


def _invalid(message: str = "Array Join requires a built-in string array and separator") -> ApiError:
    return ApiError("invalid_command", message)


def _text_bytes(value: str) -> int:
    if type(value) is not str:
        raise _invalid()
    try:
        size = len(value.encode("utf-8", "strict"))
    except UnicodeEncodeError:
        raise ApiError("invalid_utf8", "Array Join requires strict UTF-8 text") from None
    if size > _TEXT_LIMIT:
        raise ApiError("size_limit", "Array Join text exceeds the bounded byte limit")
    return size


def _detach_request(values: object, separator: object) -> tuple[list[str], str, list[int], int]:
    """Validate all members, retain detached built-ins, and preflight output."""
    if type(values) is not list or type(separator) is not str:
        raise _invalid()
    if len(values) > 1024:
        raise ApiError("size_limit", "Array Join accepts at most 1024 members")

    lengths = []
    for value in values:
        # Validate every member, including members after an otherwise unusable
        # value.  No conversion or implicit parsing is allowed at this boundary.
        lengths.append(_text_bytes(value))
    separator_bytes = _text_bytes(separator)

    request = {"values": values, "separator": separator}
    try:
        encoded = encode_json(request, limits=_LIMITS)
        detached_request = decode_json(encoded, limits=_LIMITS)
    except SerializationError as error:
        raise _size_error(error) from None
    detached_values = detached_request["values"]
    detached_separator = detached_request["separator"]

    # The preflight uses validated UTF-8 sizes, so an oversized expansion is
    # refused before the join operation can allocate its result.
    output_bytes = sum(lengths) + separator_bytes * max(0, len(values) - 1)
    if output_bytes > _TEXT_LIMIT:
        raise ApiError("size_limit", "Array Join output exceeds the bounded byte limit")
    return detached_values, detached_separator, lengths, output_bytes


def join_array(values: list[str], separator: str) -> str:
    """Join a bounded built-in list of strict-Unicode strings exactly once."""
    detached_values, detached_separator, _lengths, _output_bytes = _detach_request(values, separator)
    try:
        result = text.join(detached_values, detached_separator)
    except (TypeError, ValueError):
        # The request was validated above; this protects the public leaf boundary
        # if the retained text implementation is changed incompatibly.
        raise ApiError("invalid_result", "Array Join text operation failed") from None
    if type(result) is not str:
        raise ApiError("invalid_result", "Array Join text operation returned invalid text")
    _text_bytes(result)
    try:
        # Bound the complete tagged Value before Runtime adds its Observation
        # sources and retained execution envelope.
        encode_json({"kind": "text", "value": result}, limits=_LIMITS)
    except SerializationError as error:
        raise _size_error(error) from None
    return result


def execute_join(context, inputs):
    """Retained Runtime ABI entrypoint for the Array Join definition."""
    if type(inputs) is not dict or set(inputs) != {"input", "separator"}:
        raise _invalid("Array Join requires input and separator")
    observations = (inputs["input"], inputs["separator"])
    if any(type(observation) is not dict or set(observation) != {"value", "sources"}
           or type(observation["sources"]) is not list for observation in observations):
        raise _invalid("Array Join inputs must be Runtime observations")
    tagged_input = observations[0]["value"]
    tagged_separator = observations[1]["value"]
    if (type(tagged_input) is not dict or set(tagged_input) != {"kind", "value"}
            or type(tagged_input["kind"]) is not str or tagged_input["kind"] != "json"):
        raise _invalid("Array Join input must be tagged JSON")
    if (type(tagged_separator) is not dict or set(tagged_separator) != {"kind", "value"}
            or type(tagged_separator["kind"]) is not str or tagged_separator["kind"] != "text"):
        raise _invalid("Array Join separator must be tagged Text")
    return {"value": {"kind": "text",
                       "value": join_array(tagged_input["value"], tagged_separator["value"])}}


def _value_type(kind: str, payload: dict) -> dict:
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": kind}, "value": payload}}


def array_join_definition(code: dict) -> dict:
    """Build a detached pure leaf declaration backed by retained ``execute_join``."""
    code = detached(code)
    code["entrypoint"] = "execute_join"
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "mode": "value", "cardinality": "one",
             "type": _value_type("json", {})},
            {"id": "separator", "direction": "in", "mode": "value", "cardinality": "one",
             "type": _value_type("text", {"type": "string"})},
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": _value_type("text", {"type": "string"})},
        ],
        "defaults": {},
        "execution": {"behavior": "pure", "effects": []},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "implementation": {"kind": "python", "code": code},
    })
