"""Complete overlapping JSON array windows with bounded expansion."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["window_batches", "windows_definition", "execute_windows"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON windows request rejected"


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


def window_batches(values, size, step):
    """Return complete windows at starts 0, step, ...; omit incomplete tails.

    Validate the combined request even when no window fits. The complete tagged
    result is validated and detached, including aliases between overlapping
    windows. Callers must not mutate inputs during validation.
    """
    if (type(values) is not list or type(size) is not int or type(step) is not int
            or size < 1 or step < 1):
        raise ApiError("invalid_command", _MESSAGE)
    if len(values) > 1024 or size > 1024 or step > 1024:
        raise ApiError("size_limit", _MESSAGE)
    request = _copy({"values": values, "size": size, "step": step})
    source = request["values"]
    count = max(0, (len(source) - size) // step + 1)
    # Check expansion before allocating any slices, including overlapping ones.
    if count * size > 4096:
        raise ApiError("size_limit", _MESSAGE)
    windows = [source[start:start + size] for start in range(0, count * step, step)]
    return _copy({"kind": "json", "value": windows})["value"]


def windows_definition(code):
    """Declare an ordinary stateless pure leaf without reading or publishing code."""
    code = detached(code)
    code["entrypoint"] = "execute_windows"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    ports = [{"id": key, "direction": "in", "type": schema,
              "cardinality": "one", "mode": "value"}
             for key in ("input", "size", "step")]
    ports += [
        {"id": "run", "direction": "in", "type": {"type": "null"},
         "cardinality": "one", "mode": "action"},
        {"id": "value", "direction": "out", "type": schema,
         "cardinality": "one", "mode": "value"}]
    return detached({
        "ports": ports, "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_windows(context, inputs):
    """Consume three tagged JSON Observations; Runtime owns run retention."""
    if type(inputs) is not dict or set(inputs) != {"input", "size", "step"}:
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
    return {"value": {"kind": "json", "value": window_batches(
        values["input"], values["size"], values["step"])}}
