"""Bounded positional selection from an already supplied JSON array."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["mask_values", "mask_definition", "execute_mask"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON boolean mask rejected the request"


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


def mask_values(values, mask):
    """Return complete members at true positions, detached and in source order.

    Validate both arrays in one request before selection, including every unused
    member. Callers must not mutate inputs during validation. Reference-shaped
    JSON remains opaque data; this operation performs no reads or effects.
    """
    if type(values) is not list or type(mask) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(values) > 1024 or len(mask) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    request = _copy({"values": values, "mask": mask})
    if any(type(decision) is not bool for decision in request["mask"]):
        raise ApiError("invalid_command", _MESSAGE)
    if len(request["values"]) != len(request["mask"]):
        raise ApiError("invalid_selection", _MESSAGE)
    result = [value for value, decision in zip(request["values"], request["mask"])
              if decision]
    return _copy({"kind": "json", "value": result})["value"]


def mask_definition(code):
    """Declare a stateless pure leaf using a detached retained Code record."""
    code = detached(code)
    code["entrypoint"] = "execute_mask"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for name in ("input", "mask")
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


def execute_mask(context, inputs):
    """Consume ordinary Runtime Observations and return one tagged JSON array."""
    if type(inputs) is not dict or set(inputs) != {"input", "mask"}:
        raise ApiError("invalid_command", _MESSAGE)
    values = {}
    for name, observation in inputs.items():
        if type(observation) is not dict:
            raise ApiError("invalid_command", _MESSAGE)
        value = observation.get("value")
        if (type(value) is not dict or set(value) != {"kind", "value"}
                or type(value["kind"]) is not str or value["kind"] != "json"):
            raise ApiError("invalid_command", _MESSAGE)
        values[name] = value["value"]
    return {"value": {"kind": "json", "value": mask_values(values["input"], values["mask"])}}
