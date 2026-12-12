"""Insert one absent literal member into an existing JSON object."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["insert_member", "insert_definition", "execute_insert"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGES = {
    "invalid_command": "JSON insertion requires valid JSON operands, a literal path and key",
    "invalid_selection": "JSON insertion requires an existing object at the selected path",
    "conflict": "JSON insertion requires an absent member",
    "invalid_utf8": "JSON insertion requires strict Unicode",
    "size_limit": "JSON insertion exceeds its resource limits",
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


def insert_member(document, path, key, value):
    """Return a detached complete document with one new member, or refuse it all.

    Validate the complete combined request before selecting an existing object.
    Keys are literal; parents, array elements and existing members are never
    created or replaced. The complete tagged result uses the same budgets.
    """
    if type(path) is not list or type(key) is not str:
        _refuse("invalid_command")
    if len(path) > 32:
        _refuse("size_limit")
    for segment in path:
        if type(segment) is int and segment >= 0:
            if segment.bit_length() > 256:
                _refuse("size_limit")
        elif type(segment) is not str:
            _refuse("invalid_command")

    request = decode_json(_encode({"document": document, "path": path,
                                   "key": key, "value": value}), limits=_LIMITS)
    result = request["document"]
    target = result
    for segment in request["path"]:
        if type(segment) is str:
            if type(target) is not dict or segment not in target:
                _refuse("invalid_selection")
        elif type(target) is not list or segment >= len(target):
            _refuse("invalid_selection")
        target = target[segment]
    if type(target) is not dict:
        _refuse("invalid_selection")
    if request["key"] in target:
        _refuse("conflict")
    target[request["key"]] = request["value"]
    _encode({"kind": "json", "value": result})
    return result


def _tagged(kind, payload):
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": kind}, "value": payload}}


def insert_definition(code):
    """Build a detached pure declaration without reading or publishing source."""
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_insert"
    generic = _tagged("json", {})
    path = _tagged("json", {"type": "array", "items": {"oneOf": [
        {"type": "string"}, {"type": "integer", "minimum": 0}]}})
    key = _tagged("text", {"type": "string"})
    return detached({
        "ports": [
            {"id": name, "direction": "in", "mode": "value", "cardinality": "one",
             "type": schema}
            for name, schema in (("input", generic), ("path", path),
                                 ("key", key), ("member", generic))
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


def execute_insert(context, inputs):
    """Consume Runtime Observations; Runtime owns provenance and retention."""
    return {"value": {"kind": "json", "value": insert_member(
        inputs["input"]["value"]["value"], inputs["path"]["value"]["value"],
        inputs["key"]["value"]["value"], inputs["member"]["value"]["value"])}}
