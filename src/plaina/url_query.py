"""Bounded ordered URL query and form encoding through retained pure leaves."""

from urllib.parse import quote, quote_plus, urlencode

from plaina.api import ApiError, detached
from plaina.serialization import (
    Limits, SerializationError, decode_json, encode_json,
)

__all__ = ["encode_query", "query_definition", "execute_encode",
           "encode_form", "form_definition", "execute_form"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_UNRESERVED = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_TEXT_OVERHEAD = len(encode_json({"kind": "text", "value": ""}, limits=_LIMITS))


def _reject(code):
    raise ApiError(code, "URL query rejected: " + code)


def _reject_form(code):
    raise ApiError(code, "URL form rejected: " + code)


def _detach_pairs(pairs, reject):
    """Validate the public pair envelope before handing it to urllib."""
    if type(pairs) is not list:
        reject("invalid_command")
    if len(pairs) > 1024:
        reject("size_limit")
    for row in pairs:
        if (type(row) is not list or len(row) != 2
                or any(type(member) is not str for member in row)):
            reject("invalid_command")
    try:
        # Validate and detach the entire envelope before urllib sees any row.
        return decode_json(encode_json(pairs, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            reject("invalid_utf8")
        reject("size_limit")


def _encoded_size(owned, *, spaces_are_plus):
    size = max(0, len(owned) - 1) + len(owned)  # '&' and '='
    for row in owned:
        for member in row:
            data = member.encode("utf-8", "strict")
            size += sum(1 if octet in _UNRESERVED
                        or (spaces_are_plus and octet == 0x20) else 3
                        for octet in data)
    return size


def encode_query(pairs: list[list[str]]) -> str:
    """Encode strict string pairs in supplied order, without a URL or transport.

    Containers must be built-in lists and members built-in Unicode strings.
    The caller must not mutate the supplied containers concurrently.
    """
    try:
        owned = _detach_pairs(pairs, _reject)
        size = _encoded_size(owned, spaces_are_plus=False)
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


def encode_form(pairs: list[list[str]]) -> str:
    """Encode strict ordered pairs as an application/x-www-form-urlencoded body.

    This prepares text only. It does not add a media-type header, URL
    punctuation or a transport operation. Containers and strings must be
    built-in types; the caller must not mutate them concurrently. The complete
    input and tagged Text result each have an inclusive 65536-byte JSON bound.
    """
    try:
        owned = _detach_pairs(pairs, _reject_form)
        # quote_plus emits one byte for spaces (``+``), one for unreserved
        # bytes and three for every percent-escaped byte. Check both the raw
        # body and its complete tagged Text envelope before allocating it.
        size = _encoded_size(owned, spaces_are_plus=True)
        if size > _LIMITS.max_bytes or size + _TEXT_OVERHEAD > _LIMITS.max_bytes:
            _reject_form("size_limit")
        result = urlencode([tuple(row) for row in owned], doseq=False, safe="",
                           encoding="utf-8", errors="strict",
                           quote_via=quote_plus)
        encode_json({"kind": "text", "value": result}, limits=_LIMITS)
    except SerializationError as error:
        _reject_form("invalid_utf8" if error.code in ("invalid_unicode", "invalid_utf8")
                     else "size_limit")
    except UnicodeError:
        _reject_form("invalid_utf8")
    return result


def _definition(code, entrypoint):
    code = detached(code)
    code["entrypoint"] = entrypoint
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


def query_definition(code):
    """Declare a pure query leaf using a detached retained Code record."""
    return _definition(code, "execute_encode")


def form_definition(code):
    """Declare a pure form-body leaf using a detached retained Code record."""
    return _definition(code, "execute_form")


def execute_encode(context, inputs):
    """Transform the resolved JSON Observation; Runtime owns capture and evidence."""
    observation = inputs.get("input") if type(inputs) is dict else None
    value = observation.get("value") if type(observation) is dict else None
    if type(value) is not dict or value.get("kind") != "json" or "value" not in value:
        _reject("invalid_command")
    return {"value": {"kind": "text", "value": encode_query(value["value"])}}


def execute_form(context, inputs):
    """Transform the resolved JSON Observation; Runtime owns capture and evidence."""
    observation = inputs.get("input") if type(inputs) is dict else None
    value = observation.get("value") if type(observation) is dict else None
    if type(value) is not dict or value.get("kind") != "json" or "value" not in value:
        _reject_form("invalid_command")
    return {"value": {"kind": "text", "value": encode_form(value["value"])}}
