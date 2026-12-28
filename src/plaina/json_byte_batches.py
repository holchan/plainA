"""Prepare complete contiguous batches bounded by compact JSON array bytes."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["batch_by_bytes", "byte_batches_definition", "execute_batch",
           "batch_fit", "batch_fit_definition", "execute_batch_fit"]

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


def _measured(values, max_bytes):
    if (type(values) is not list or type(max_bytes) is not int
            or not 2 <= max_bytes <= 65536):
        raise ApiError("invalid_command", _MESSAGE)
    if len(values) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    request = _copy({"values": values, "max_bytes": max_bytes})
    for member in request["values"]:
        yield member, len(_codec(encode_json, member)) + 2


def _build(measured, max_bytes):
    batches, batch = [], []
    batch_bytes = 2  # Each array's opening and closing brackets.
    for member, required in measured:
        if required > max_bytes:
            raise ApiError("size_limit", _MESSAGE)
        member_bytes = required - 2
        if batch and batch_bytes + 1 + member_bytes > max_bytes:
            batches.append(batch)
            batch, batch_bytes = [], 2
        batch_bytes += member_bytes + int(bool(batch))
        batch.append(member)
    if batch:
        batches.append(batch)
    return _copy({"kind": "json", "value": batches})["value"]


def batch_by_bytes(values, max_bytes):
    """Return all maximal nonempty contiguous batches, or reject the whole call.

    Each batch includes its own brackets and commas in its byte limit. The
    complete combined request and tagged result also have aggregate budgets.
    Returned containers are detached; do not mutate inputs during validation.
    """
    return _build(_measured(values, max_bytes), max_bytes)


def _review(values, max_bytes):
    measured = list(_measured(values, max_bytes))
    problems = [{"position": position, "required_bytes": required}
                for position, (_, required) in enumerate(measured) if required > max_bytes]
    if not problems:
        _build(measured, max_bytes)
    return _copy({"value": {"kind": "json", "value": problems},
                  "fits": {"kind": "json", "value": not problems}})


def batch_fit(values, max_bytes):
    """List every oversized singleton, or verify the complete build fits."""
    return _review(values, max_bytes)["value"]["value"]


def byte_batches_definition(code):
    """Declare an ordinary stateless pure leaf without reading source storage."""
    return _definition(code, "execute_batch", {"value": {}})


def batch_fit_definition(code):
    """Declare a pure review with a boolean gate and no partial batch output."""
    return _definition(code, "execute_batch_fit", {"value": {}, "fits": {"type": "boolean"}})


def _definition(code, entrypoint, outputs):
    code = detached(code)
    code["entrypoint"] = entrypoint

    def schema(payload):
        return {"type": "object", "required": ["kind", "value"],
                "additionalProperties": False,
                "properties": {"kind": {"const": "json"}, "value": payload}}

    return detached({
        "ports": [
            {"id": key, "direction": "in", "type": schema({}),
             "cardinality": "one", "mode": "value"}
            for key in ("input", "max_bytes")
        ] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
        ] + [
            {"id": key, "direction": "out", "type": schema(payload),
             "cardinality": "one", "mode": "value"} for key, payload in outputs.items()
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def _arguments(inputs):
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
    return values["input"], values["max_bytes"]


def execute_batch(context, inputs):
    """Consume two resolved tagged JSON Observations through the leaf ABI."""
    return {"value": {"kind": "json", "value": batch_by_bytes(*_arguments(inputs))}}


def execute_batch_fit(context, inputs):
    """Report every oversized member without returning any partial batches."""
    return _review(*_arguments(inputs))
