"""Edit one existing literal JSON path through ordinary pure leaves."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["replace_value", "update_definition", "execute_update",
           "remove_value", "removal_definition", "execute_remove"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGES = {
    "invalid_command": "JSON update requires valid JSON operands and a literal path",
    "invalid_selection": "JSON update requires an existing value at the selected path",
    "invalid_utf8": "JSON update requires strict Unicode",
    "size_limit": "JSON update exceeds its resource limits",
}


def _refuse(code):
    raise ApiError(code, _MESSAGES[code])


def _encode(value):
    try:
        return encode_json(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code == "invalid_unicode":
            code = "invalid_utf8"
        elif error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGES[code]) from None


def _validate_path(path):
    if type(path) is not list:
        _refuse("invalid_command")
    if len(path) > 32:
        _refuse("size_limit")
    for segment in path:
        if type(segment) is int and segment >= 0:
            if segment.bit_length() > 256:
                _refuse("size_limit")
        elif type(segment) is not str:
            _refuse("invalid_command")


def replace_value(document, path, replacement):
    """Return a detached complete document with exactly one existing value replaced.

    The combined document/path/replacement envelope is validated before traversal,
    even when an empty path replaces the root. Keys are literal; no parents or
    array members are created. The assembled result must fit the same budgets.
    """
    _validate_path(path)
    request = decode_json(_encode({"document": document, "path": path,
                                   "replacement": replacement}), limits=_LIMITS)
    result = request["document"]
    path = request["path"]
    replacement = request["replacement"]
    if not path:
        result = replacement
    else:
        parent = result
        for index, segment in enumerate(path):
            if type(segment) is str:
                if type(parent) is not dict or segment not in parent:
                    _refuse("invalid_selection")
            elif type(parent) is not list or segment >= len(parent):
                _refuse("invalid_selection")
            if index == len(path) - 1:
                # Assignment to an existing entry preserves detached helper key order.
                parent[segment] = replacement
            else:
                parent = parent[segment]
    _encode(result)
    return result


def remove_value(document, path):
    """Return a detached document with one existing object/array member deleted.

    Validate the whole request, including removed values, before traversal. An
    empty path cannot remove the root. Array deletion shifts later members once.
    The complete tagged result must fit the same budgets as the request.
    """
    _validate_path(path)
    request = decode_json(_encode({"document": document, "path": path}), limits=_LIMITS)
    result, path = request["document"], request["path"]
    if not path:
        _refuse("invalid_selection")
    parent = result
    for index, segment in enumerate(path):
        if type(segment) is str:
            if type(parent) is not dict or segment not in parent:
                _refuse("invalid_selection")
        elif type(parent) is not list or segment >= len(parent):
            _refuse("invalid_selection")
        if index == len(path) - 1:
            del parent[segment]
        else:
            parent = parent[segment]
    _encode({"kind": "json", "value": result})
    return result


def _tagged(payload):
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "json"}, "value": payload}}


def update_definition(code):
    """Build a detached declaration; the caller owns source capture/publication."""
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_update"
    generic = _tagged({})
    path = _tagged({"type": "array", "items": {"oneOf": [
        {"type": "string"}, {"type": "integer", "minimum": 0}]}})
    return detached({
        "ports": [
            {"id": key, "direction": "in", "mode": "value", "cardinality": "one",
             "type": schema}
            for key, schema in (("input", generic), ("path", path), ("replacement", generic))
        ] + [
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": generic}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_update(context, inputs):
    """Consume Runtime Observations; Runtime owns explicit occurrence retention."""
    return {"value": {"kind": "json", "value": replace_value(
        inputs["input"]["value"]["value"], inputs["path"]["value"]["value"],
        inputs["replacement"]["value"]["value"])}}


def removal_definition(code):
    """Build a detached pure removal declaration without reading or running code."""
    body = update_definition(code)
    body["implementation"]["code"]["entrypoint"] = "execute_remove"
    body["ports"] = [port for port in body["ports"] if port["id"] != "replacement"]
    return body


def execute_remove(context, inputs):
    """Consume Runtime Observations; Runtime owns explicit occurrence retention."""
    return {"value": {"kind": "json", "value": remove_value(
        inputs["input"]["value"]["value"], inputs["path"]["value"]["value"])}}
