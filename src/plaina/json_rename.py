"""Simultaneous literal object-field renaming through an ordinary pure leaf."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["rename_fields", "rename_definition", "execute_rename"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Literal JSON field renaming rejected the request"


def _refuse(code):
    raise ApiError(code, _MESSAGE)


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


def rename_fields(value, names):
    """Return a detached complete object with simultaneous literal key replacements.

    Validate both complete operands before selection. Every source must exist and
    final names must be unique, including names of retained, unlisted fields.
    Replacing a name preserves its original member position in this direct helper.
    """
    if type(value) is not dict or type(names) is not dict:
        _refuse("invalid_command")
    if len(value) > 1024 or len(names) > 1024:
        _refuse("size_limit")
    request = _copy({"input": value, "names": names})
    value, names = request["input"], request["names"]
    if any(type(destination) is not str for destination in names.values()):
        _refuse("invalid_command")
    if any(source not in value for source in names):
        _refuse("invalid_selection")
    final_names = [names.get(source, source) for source in value]
    if len(set(final_names)) != len(final_names):
        _refuse("invalid_selection")
    result = dict(zip(final_names, value.values()))
    return _copy({"kind": "json", "value": result})["value"]


def rename_definition(code):
    """Declare a stateless pure leaf using detached retained source identity."""
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_rename"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": name, "direction": "in", "mode": "value", "cardinality": "one",
             "type": schema} for name in ("input", "names")
        ] + [
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": schema}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_rename(context, inputs):
    """Consume Runtime Observations; Runtime owns explicit occurrence retention."""
    return {"value": {"kind": "json", "value": rename_fields(
        inputs["input"]["value"]["value"], inputs["names"]["value"]["value"])}}
