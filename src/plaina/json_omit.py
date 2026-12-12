"""Bounded omission of literal top-level JSON object members."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["omit_fields", "omission_definition", "execute_omit"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Literal JSON field omission rejected the request"


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_utf8", "invalid_unicode"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def omit_fields(value, keys):
    """Return a detached object without exactly the selected existing members.

    Validate both complete operands together, including discarded data, before
    removal. Keys are literal names. Validate the complete tagged output too.
    Surviving helper keys retain their input order; Runtime may reorder objects.
    """
    if type(value) is not dict or type(keys) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(value) > 1024 or len(keys) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    if any(type(key) is not str for key in keys):
        raise ApiError("invalid_command", _MESSAGE)
    request = _copy({"input": value, "keys": keys})
    selected = set()
    for key in request["keys"]:
        if key in selected or key not in request["input"]:
            raise ApiError("invalid_selection", _MESSAGE)
        selected.add(key)
    result = {key: child for key, child in request["input"].items() if key not in selected}
    return _copy({"kind": "json", "value": result})["value"]


def omission_definition(code):
    """Declare a stateless pure leaf from a detached retained Code record."""
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_omit"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for name in ("input", "keys")
        ] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": schema,
             "cardinality": "one", "mode": "value"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_omit(context, inputs):
    """Consume Runtime Observations; Runtime owns explicit occurrence retention."""
    return {"value": {"kind": "json", "value": omit_fields(
        inputs["input"]["value"]["value"], inputs["keys"]["value"]["value"])}}
