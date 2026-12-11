"""Bounded ordered URL query encoding through the retained pure leaf ABI."""

from urllib.parse import quote, urlencode

from plaina.api import ApiError, detached
from plaina.serialization import (
    Limits, SerializationError, decode_json, encode_json,
)

__all__ = ["encode_query", "query_definition", "execute_encode"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_UNRESERVED = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_TEXT_OVERHEAD = len(encode_json({"kind": "text", "value": ""}, limits=_LIMITS))


def _reject(code):
    raise ApiError(code, "URL query rejected: " + code)


def encode_query(pairs: list[list[str]]) -> str:
    """Encode strict string pairs in supplied order, without a URL or transport.

    Containers must be built-in lists and members built-in Unicode strings.
    The caller must not mutate the supplied containers concurrently.
    """
    if type(pairs) is not list:
        _reject("invalid_command")
    if len(pairs) > 1024:
        _reject("size_limit")
    for row in pairs:
        if (type(row) is not list or len(row) != 2
                or any(type(member) is not str for member in row)):
            _reject("invalid_command")
    try:
        # Validate and detach the entire envelope before urllib sees any row.
        owned = decode_json(encode_json(pairs, limits=_LIMITS), limits=_LIMITS)
        size = max(0, len(owned) - 1) + len(owned)  # '&' and '='
        for row in owned:
            for member in row:
                data = member.encode("utf-8", "strict")
                size += sum(1 if octet in _UNRESERVED else 3 for octet in data)
        # All emitted characters are ASCII and need no JSON escaping. Include
        # the tagged Text envelope before allocating a percent-expanded result.
        if size > _LIMITS.max_bytes or size + _TEXT_OVERHEAD > _LIMITS.max_bytes:
            _reject("size_limit")
        # urllib requires tuple rows; the public envelope remains strict lists.
        result = urlencode([tuple(row) for row in owned], doseq=False, safe="", encoding="utf-8",
                           errors="strict", quote_via=quote)
        encode_json({"kind": "text", "value": result}, limits=_LIMITS)
    except SerializationError as error:
        _reject("invalid_utf8" if error.code in ("invalid_unicode", "invalid_utf8")
                else "size_limit")
    except UnicodeError:
        _reject("invalid_utf8")
    return result


def query_definition(code):
    """Declare a pure query leaf using a detached retained Code record."""
    code = detached(code)
    code["entrypoint"] = "execute_encode"
    json_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "json"}, "value": {}}}
    text_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    return {
        "ports": [
            {"id": "input", "direction": "in", "type": json_type,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": text_type,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    }


def execute_encode(context, inputs):
    """Transform the resolved JSON Observation; Runtime owns capture and evidence."""
    observation = inputs.get("input") if type(inputs) is dict else None
    value = observation.get("value") if type(observation) is dict else None
    if type(value) is not dict or value.get("kind") != "json" or "value" not in value:
        _reject("invalid_command")
    return {"value": {"kind": "text", "value": encode_query(value["value"])}}
