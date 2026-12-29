"""Bounded exact octet ranges and ordered segments through ordinary pure leaves."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, encode_json

__all__ = ["extract_octets", "concat_octets", "segments_definition",
           "execute_extract", "execute_concat"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_MESSAGE = "Octet segment request rejected"
_OCTETS = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
           "properties": {"kind": {"const": "json"}, "value": {
               "type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 255}}}}
_JSON = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
         "properties": {"kind": {"const": "json"}, "value": {}}}


def _reject(code="invalid_command"):
    raise ApiError(code, _MESSAGE)


def _check_budget(value):
    try:
        encode_json(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        elif error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def _octets(value):
    if type(value) is not list:
        _reject()
    # Inspect every member, including those outside the selected range.
    if any(type(item) is not int or not 0 <= item <= 255 for item in value):
        _reject()
    if len(value) > 16384:
        _reject("size_limit")


def _selector(value):
    if type(value) is not int or value < 0:
        _reject()
    if value.bit_length() > 256:
        _reject("size_limit")


def _concat(parts):
    if type(parts) is not list:
        _reject()
    total = 0
    for part in parts:
        _octets(part)
        total += len(part)
    # Check the combined count before allocating any flattened result.
    if len(parts) > 256 or total > 16384:
        _reject("size_limit")
    return _result([octet for part in parts for octet in part])


def _result(octets):
    result = {"value": {"kind": "json", "value": octets}}
    _check_budget(result)
    return result


def _extract(frame, start, count):
    _octets(frame)
    _selector(start)
    _selector(count)
    if start > len(frame) or count > len(frame) - start:
        _reject("invalid_selection")
    return _result(frame[start:start + count])


def extract_octets(input, start, count):
    """Return the complete requested range, never clamping an impossible range.

    Callers must not mutate arguments during validation. Results are detached.
    """
    _check_budget({"input": input, "start": start, "count": count})
    return _extract(input, start, count)["value"]["value"]


def concat_octets(parts):
    """Concatenate up to 256 complete built-in octet lists in supplied order."""
    _check_budget({"parts": parts})
    return _concat(parts)["value"]["value"]


def segments_definition(code, operation):
    """Declare a detached pure leaf; publication owns source/artifact validation."""
    if type(operation) is not str or operation not in {"extract", "concat"}:
        raise ApiError("invalid_declaration", "Unsupported octet segment operation")
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_" + operation
    incoming = ([("input", _OCTETS, "one"), ("start", _JSON, "one"), ("count", _JSON, "one")]
                if operation == "extract" else [("parts", _OCTETS, "many")])
    return detached({
        "ports": [{"id": name, "direction": "in", "type": schema,
                   "cardinality": cardinality, "mode": "value"}
                  for name, schema, cardinality in incoming] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": _OCTETS,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def _tagged(value):
    if (type(value) is not dict or set(value) != {"kind", "value"}
            or type(value["kind"]) is not str or value["kind"] != "json"):
        _reject()
    return value["value"]


def _inputs(inputs, keys):
    _check_budget(inputs)
    if type(inputs) is not dict or set(inputs) != keys:
        _reject()
    try:
        for observation in inputs.values():
            validate_record("Observation", observation)
    except ApiError:
        raise ApiError("invalid_command", _MESSAGE) from None
    return {key: _tagged(observation["value"]) for key, observation in inputs.items()}


def execute_extract(context, inputs):
    """Consume complete Observations; Runtime owns execution and provenance."""
    values = _inputs(inputs, {"input", "start", "count"})
    return _extract(values["input"], values["start"], values["count"])


def execute_concat(context, inputs):
    """Preserve Runtime's resolved binding order without sorting or deduplication."""
    parts = _inputs(inputs, {"parts"})["parts"]
    if type(parts) is not list:
        _reject()
    return _concat([_tagged(part) for part in parts])
