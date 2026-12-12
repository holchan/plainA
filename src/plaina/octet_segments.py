"""Bounded exact octet ranges and ordered segments through ordinary pure leaves."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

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


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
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


def _parts(parts):
    if type(parts) is not list:
        _reject()
    total = 0
    for part in parts:
        _octets(part)
        total += len(part)
    # Check the combined count before allocating any flattened result.
    if len(parts) > 256 or total > 16384:
        _reject("size_limit")


def _result(octets):
    return _copy({"value": {"kind": "json", "value": octets}})


def extract_octets(input, start, count):
    """Return the complete requested range, never clamping an impossible range.

    Callers must not mutate arguments during validation. Results are detached.
    """
    _octets(input)
    _selector(start)
    _selector(count)
    request = _copy({"input": input, "start": start, "count": count})
    supplied = request["input"]
    if start > len(supplied) or count > len(supplied) - start:
        _reject("invalid_selection")
    return _result(supplied[start:start + count])["value"]["value"]


def concat_octets(parts):
    """Concatenate up to 256 complete built-in octet lists in supplied order."""
    _parts(parts)
    supplied = _copy({"parts": parts})["parts"]
    return _result([octet for part in supplied for octet in part])["value"]["value"]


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


def _inputs(inputs, operation):
    keys = {"input", "start", "count"} if operation == "extract" else {"parts"}
    if type(inputs) is not dict or set(inputs) != keys:
        _reject()
    values = {}
    for key, observation in inputs.items():
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            _reject()
        values[key] = _tagged(observation["value"])
    if operation == "extract":
        _octets(values["input"])
        _selector(values["start"])
        _selector(values["count"])
    else:
        # Runtime wraps a many port's ordered tagged Values in one Observation.
        if type(values["parts"]) is not list:
            _reject()
        _parts([_tagged(part) for part in values["parts"]])
    request = _copy(inputs)
    try:
        for observation in request.values():
            validate_record("Observation", observation)
    except ApiError:
        raise ApiError("invalid_command", _MESSAGE) from None
    return {key: observation["value"]["value"] for key, observation in request.items()}


def execute_extract(context, inputs):
    """Consume complete Observations; Runtime owns execution and provenance."""
    values = _inputs(inputs, "extract")
    return _result(extract_octets(values["input"], values["start"], values["count"]))


def execute_concat(context, inputs):
    """Preserve Runtime's resolved binding order without sorting or deduplication."""
    values = _inputs(inputs, "concat")
    return _result(concat_octets([part["value"] for part in values["parts"]]))
