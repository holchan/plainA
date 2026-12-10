"""Bounded, detached selection from an already supplied JSON array."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["window_values", "window_definition", "execute_window"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON window request rejected"


def _copy(value):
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


def window_values(values, *, start, count):
    """Return up to count consecutive members, after validating the whole request.

    Inputs and returned JSON containers are independent. No references are resolved.
    Callers must not mutate inputs during validation.
    """
    if (type(values) is not list or type(start) is not int or start < 0
            or type(count) is not int or count < 0):
        raise ApiError("invalid_command", _MESSAGE)
    if len(values) > 1024 or start.bit_length() > 256 or count > 1024:
        raise ApiError("size_limit", _MESSAGE)
    request = _copy({"values": values, "start": start, "count": count})
    # Compare arbitrary-precision starts before using any bounded array index.
    if start >= len(request["values"]):
        result = []
    else:
        result = request["values"][start:start + count]
    return _copy(result)


def window_definition(code):
    """Declare a pure leaf using caller-supplied retained Python Code evidence.

    Construction performs no reads, registration or evaluation. definition.put
    owns validation of the source capture and its digest/artifact identity.
    """
    def tagged(payload):
        return {"type": "object", "required": ["kind", "value"],
                "additionalProperties": False,
                "properties": {"kind": {"const": "json"}, "value": payload}}

    code = detached(code)
    code["entrypoint"] = "execute_window"
    ports = [{"id": key, "direction": "in", "type": tagged(payload),
              "cardinality": "one", "mode": "value"}
             for key, payload in (
                 ("input", {}), ("start", {"type": "integer", "minimum": 0}),
                 ("count", {"type": "integer", "minimum": 0, "maximum": 1024}))]
    ports += [
        {"id": "run", "direction": "in", "type": {"type": "null"},
         "cardinality": "one", "mode": "action"},
        {"id": "value", "direction": "out", "type": tagged({}),
         "cardinality": "one", "mode": "value"}]
    return detached({
        "ports": ports, "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_window(context, inputs):
    """Runtime leaf ABI; explicit run retention remains owned by Runtime."""
    if type(inputs) is not dict or set(inputs) != {"input", "start", "count"}:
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
    return {"value": {"kind": "json", "value": window_values(
        values["input"], start=values["start"], count=values["count"])}}
