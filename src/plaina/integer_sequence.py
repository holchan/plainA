"""Finite exact integer sequences for ordinary pure value composition."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["sequence_values", "sequence_definition", "execute_sequence"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Integer sequence request rejected"
_JSON = {"type": "object", "required": ["kind", "value"],
         "additionalProperties": False,
         "properties": {"kind": {"const": "json"}, "value": {}}}


def _copy(value):
    """Validate and detach the complete boundary, including unused data."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            code = "invalid_utf8"
        elif error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def sequence_values(start, count, step):
    """Return start + i*step for 0 <= i < count, or refuse the whole request.

    Only exact built-in integers are admitted. Signed magnitudes are bounded to
    256 bits, count to 1024, and the complete tagged result to the JSON budget.
    """
    request = _copy({"start": start, "count": count, "step": step})
    start, count, step = (request[key] for key in ("start", "count", "step"))
    if (any(type(value) is not int for value in (start, count, step))
            or count < 0 or step == 0):
        raise ApiError("invalid_command", _MESSAGE)
    if count > 1024 or start.bit_length() > 256 or step.bit_length() > 256:
        raise ApiError("size_limit", _MESSAGE)
    # The sequence is monotone: bounding both endpoints bounds every member.
    # Check before allocating, even when only the last member would overflow.
    if count and (start + (count - 1) * step).bit_length() > 256:
        raise ApiError("size_limit", _MESSAGE)
    result = [start + index * step for index in range(count)]
    return _copy({"kind": "json", "value": result})["value"]


def sequence_definition(code):
    """Declare a detached pure leaf backed by caller-supplied retained Code."""
    code = detached(code)
    code["entrypoint"] = "execute_sequence"
    return detached({
        "ports": [
            {"id": key, "direction": "in", "type": _JSON,
             "cardinality": "one", "mode": "value"}
            for key in ("start", "count", "step")] + [
                {"id": "run", "direction": "in", "type": {"type": "null"},
                 "cardinality": "one", "mode": "action"},
                {"id": "value", "direction": "out", "type": _JSON,
                 "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_sequence(context, inputs):
    """Runtime leaf ABI; Runtime owns explicit occurrence retention."""
    inputs = _copy(inputs)
    if type(inputs) is not dict or set(inputs) != {"start", "count", "step"}:
        raise ApiError("invalid_command", _MESSAGE)
    values = {}
    for key, observation in inputs.items():
        if type(observation) is not dict:
            raise ApiError("invalid_command", _MESSAGE)
        value = observation.get("value")
        if (type(value) is not dict or set(value) != {"kind", "value"}
                or type(value["kind"]) is not str or value["kind"] != "json"):
            raise ApiError("invalid_command", _MESSAGE)
        values[key] = value["value"]
    return {"value": {"kind": "json", "value": sequence_values(**values)}}
