"""Stable ordering of complete JSON members by one literal field."""

from operator import itemgetter

from plaina.api import ApiError, validate_record
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["sort_values", "sort_definition", "execute_sort"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _refuse(code):
    raise ApiError(code, "JSON sort rejected: " + code)


def _encode(value):
    try:
        return encode_json(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            code = "size_limit"
        elif error.code in ("invalid_unicode", "invalid_utf8"):
            code = "invalid_utf8"
        else:
            code = "invalid_command"
        _refuse(code)


def sort_values(values, path, *, descending=False):
    """Validate/detach a whole request, then stably order its complete members.

    Keys must all be strings or all finite built-in numbers. Path segments are
    literal object keys or array indices, never expressions or references.
    Refusal is atomic and payload-free; no input is mutated.
    """
    if type(values) is not list or type(path) is not list or type(descending) is not bool:
        _refuse("invalid_command")
    if len(values) > 1024 or len(path) > 32:
        _refuse("size_limit")
    for segment in path:
        if type(segment) is int:
            if segment < 0:
                _refuse("invalid_command")
            if segment.bit_length() > 256:
                _refuse("size_limit")
        elif type(segment) is not str:
            _refuse("invalid_command")

    # One combined budget includes selectors and every unselected/later field.
    # The public codec round trip detaches without converting integers to floats
    # or losing the sign of floating zero.
    request = decode_json(_encode({"values": values, "path": path,
                                   "descending": descending}), limits=_LIMITS)
    keyed = []
    family = None
    for member in request["values"]:
        key = member
        for segment in request["path"]:
            if type(segment) is str:
                if type(key) is not dict or segment not in key:
                    _refuse("invalid_selection")
            elif type(key) is not list or segment >= len(key):
                _refuse("invalid_selection")
            key = key[segment]
        if type(key) is str:
            current = "text"
        elif type(key) in (int, float):
            current = "number"
        else:
            _refuse("invalid_selection")
        if family is not None and family != current:
            _refuse("invalid_selection")
        family = current
        keyed.append((key, member))

    # Python's reverse sort preserves ties too; reversing an ascending result
    # would reverse equal-key members. Numeric comparisons remain exact.
    keyed.sort(key=itemgetter(0), reverse=request["descending"])
    result = [member for _, member in keyed]
    _encode(result)
    validate_record("Observation", {"value": {"kind": "json", "value": result}, "sources": []})
    return result


def sort_definition(code):
    """Declare a pure leaf using the public generic JSON and path contracts.

    Construction detaches Code and performs no source access or publication.
    Runtime verifies its source/digest/artifact when the caller publishes it.
    """
    body = node_definition(code, "select")
    body["implementation"]["code"]["entrypoint"] = "execute_sort"
    body["ports"].insert(2, {
        "id": "descending", "direction": "in", "cardinality": "one", "mode": "value",
        "type": {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "json"}, "value": {"type": "boolean"}}},
    })
    return body


def execute_sort(context, inputs):
    """Consume Runtime Observations; Runtime owns capture and inherited sources."""
    result = sort_values(inputs["input"]["value"]["value"],
                         inputs["path"]["value"]["value"],
                         descending=inputs["descending"]["value"]["value"])
    return {"value": {"kind": "json", "value": result}}
