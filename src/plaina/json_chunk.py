"""Prepare complete, bounded JSON array batches through the pure leaf ABI."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["chunk_values", "chunk_definition", "execute_chunk"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON chunk request rejected"


def _copy(value):
    """Validate and detach a complete request or tagged result."""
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


def chunk_values(values, size):
    """Return every contiguous batch, preserving cells and source order.

    Both the combined request and the complete tagged output must fit the
    serialization budget. Returned containers are independent of the input;
    callers must not mutate the input during validation.
    """
    if type(values) is not list or type(size) is not int or not 1 <= size <= 1024:
        raise ApiError("invalid_command", _MESSAGE)
    if len(values) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    request = _copy({"values": values, "size": size})
    cells = request["values"]
    result = [cells[start:start + request["size"]]
              for start in range(0, len(cells), request["size"])]
    return _copy({"kind": "json", "value": result})["value"]


def chunk_definition(code):
    """Declare an ordinary retained pure leaf without accessing source storage."""
    code = detached(code)
    code["entrypoint"] = "execute_chunk"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": key, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for key in ("input", "size")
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


def execute_chunk(context, inputs):
    """Consume resolved Observations; Runtime owns admission and retention."""
    if type(inputs) is not dict or set(inputs) != {"input", "size"}:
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
    return {"value": {"kind": "json", "value": chunk_values(
        values["input"], values["size"])}}
