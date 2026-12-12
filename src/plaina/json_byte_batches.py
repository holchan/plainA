"""Prepare complete contiguous batches bounded by compact JSON array bytes."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["batch_by_bytes", "byte_batches_definition", "execute_batch"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON byte batches request rejected"


def _codec(function, value):
    try:
        return function(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            code = "invalid_utf8"
        elif error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def _copy(value):
    return _codec(decode_json, _codec(encode_json, value))


def batch_by_bytes(values, max_bytes):
    """Return all maximal nonempty contiguous batches, or reject the whole call.

    Each batch includes its own brackets and commas in its byte limit. The
    complete combined request and tagged result also have aggregate budgets.
    Returned containers are detached; do not mutate inputs during validation.
    """
    if (type(values) is not list or type(max_bytes) is not int
            or not 2 <= max_bytes <= 65536):
        raise ApiError("invalid_command", _MESSAGE)
    if len(values) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    request = _copy({"values": values, "max_bytes": max_bytes})
    batches, batch = [], []
    batch_bytes = 2  # Each array's opening and closing brackets.
    for member in request["values"]:
        member_bytes = len(_codec(encode_json, member))
        if member_bytes + 2 > max_bytes:
            raise ApiError("size_limit", _MESSAGE)
        if batch and batch_bytes + 1 + member_bytes > max_bytes:
            batches.append(batch)
            batch, batch_bytes = [], 2
        batch_bytes += member_bytes + int(bool(batch))
        batch.append(member)
    if batch:
        batches.append(batch)
    return _copy({"kind": "json", "value": batches})["value"]


def byte_batches_definition(code):
    """Declare an ordinary stateless pure leaf without reading source storage."""
    code = detached(code)
    code["entrypoint"] = "execute_batch"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": key, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for key in ("input", "max_bytes")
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


def execute_batch(context, inputs):
    """Consume two resolved tagged JSON Observations through the leaf ABI."""
    if type(inputs) is not dict or set(inputs) != {"input", "max_bytes"}:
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
    return {"value": {"kind": "json", "value": batch_by_bytes(
        values["input"], values["max_bytes"])}}
