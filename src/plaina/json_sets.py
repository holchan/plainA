"""Stable structural intersection and left difference of bounded JSON arrays."""

from plaina.api import ApiError, detached, validate_record
from plaina.json_distinct import distinct_values
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["intersect_values", "difference_values", "set_definition",
           "execute_intersection", "execute_difference"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Structural JSON set operation rejected the request"


def _refuse(code):
    raise ApiError(code, _MESSAGE)


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def _key(value):
    """Hash detached built-in values without Python's cross-type numeric equality."""
    kind = type(value)
    if kind is dict:
        return (kind, frozenset((key, _key(child)) for key, child in value.items()))
    if kind is list:
        return (kind, tuple(_key(child) for child in value))
    if kind is float:
        return (kind, value.hex())
    return (kind, value)


def _compare(left, right, intersection):
    for operand in (left, right):
        if type(operand) is not list:
            _refuse("invalid_command")
        if len(operand) > 1024:
            _refuse("size_limit")
    # Validate both complete arrays together before uniqueness or membership.
    request = _copy({"left": left, "right": right})
    members = {_key(value) for value in request["right"]}
    result = [value for value in distinct_values(request["left"])
              if (_key(value) in members) == intersection]
    return _copy({"kind": "json", "value": result})["value"]


def intersect_values(left, right):
    """Return distinct left members also in right, in first-left-occurrence order."""
    return _compare(left, right, True)


def difference_values(left, right):
    """Return distinct left members absent from right, preserving left order."""
    return _compare(left, right, False)


def set_definition(code, operation):
    """Declare an ordinary pure leaf for exactly intersection or difference."""
    if type(operation) is not str or operation not in {"intersection", "difference"}:
        _refuse("invalid_selection")
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_" + operation
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for name in ("left", "right")
        ] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": schema,
             "cardinality": "one", "mode": "value"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_intersection(context, inputs):
    """Consume resolved Observations; Runtime owns retained occurrence evidence."""
    return {"value": {"kind": "json", "value": intersect_values(
        inputs["left"]["value"]["value"], inputs["right"]["value"]["value"])}}


def execute_difference(context, inputs):
    """Consume resolved Observations; Runtime owns retained occurrence evidence."""
    return {"value": {"kind": "json", "value": difference_values(
        inputs["left"]["value"]["value"], inputs["right"]["value"]["value"])}}
