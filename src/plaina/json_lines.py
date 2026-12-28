"""Bounded LF framing of strict JSON values through ordinary pure leaves."""

from plaina.api import ApiError, check_schema, detached, validate_record
from plaina.serialization import (
    Limits, SerializationError, decode_json, encode_json, encode_text,
)

__all__ = ["decode_lines", "encode_lines", "json_lines_definition",
           "ordered_json_lines_definition", "execute_decode", "execute_encode",
           "execute_ordered"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MAX_RECORDS = 1024
_RESOURCE_ERRORS = frozenset({"byte_limit", "depth_limit", "value_limit", "number_limit"})


def _reject(code):
    raise ApiError(code, "JSON Lines resource limit exceeded" if code == "size_limit"
                   else "Invalid JSON Lines value") from None


def _codec(function, value, *, limits=_LIMITS):
    try:
        return function(value, limits=limits)
    except SerializationError as error:
        _reject("size_limit" if error.code in _RESOURCE_ERRORS else "invalid_command")


def _value_count(value):
    # Count the codec's value occurrences, including object keys. The decoded
    # record already passed its remaining-value budget before this traversal.
    if type(value) is list:
        return 1 + sum(_value_count(child) for child in value)
    if type(value) is dict:
        return 1 + len(value) + sum(_value_count(child) for child in value.values())
    return 1


def decode_lines(text: str) -> list:
    """Decode physical LF records; an optional final LF is a terminator.

    Empty text has no records. Blank records, duplicate keys and malformed later
    records reject the entire call. CR is JSON whitespace, never a separator.
    """
    _codec(encode_text, text)  # Bound strict UTF-8 before framing or allocation.
    records = []
    start = 0
    values = 1  # The complete result is itself an aggregate JSON list.
    aggregate_bytes = 2  # Opening and closing brackets.
    while start < len(text):
        if len(records) == _MAX_RECORDS:
            _reject("size_limit")
        separator_bytes = int(bool(records))
        available_bytes = _LIMITS.max_bytes - aggregate_bytes - separator_bytes
        if available_bytes < 1:
            _reject("size_limit")
        end = text.find("\n", start)
        if end == -1:
            end = len(text)
        record = _codec(decode_json, text[start:end], limits=Limits(
            max_bytes=_LIMITS.max_bytes, max_depth=_LIMITS.max_depth - 1,
            max_values=_LIMITS.max_values - values))
        encoded = _codec(encode_json, record, limits=Limits(
            max_bytes=available_bytes,
            max_depth=_LIMITS.max_depth - 1, max_values=_LIMITS.max_values - values))
        aggregate_bytes += separator_bytes + len(encoded)
        values += _value_count(record)
        records.append(record)
        start = end + 1
    _codec(encode_json, records)  # Validate the complete aggregate, including syntax bytes.
    return records


def encode_lines(records: list) -> str:
    """Detach a complete JSON list and encode each record with one final LF."""
    if type(records) is not list:
        _reject("invalid_command")
    if len(records) > _MAX_RECORDS:
        _reject("size_limit")
    records = _codec(decode_json, _codec(encode_json, records))
    output = bytearray()
    for record in records:
        data = _codec(encode_json, record)
        if len(output) + len(data) + 1 > _LIMITS.max_bytes:
            _reject("size_limit")
        output.extend(data)
        output.append(10)
    return output.decode("utf-8")


def _tagged(kind, schema):
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": kind}, "value": schema}}


def json_lines_definition(code: dict, operation: str) -> dict:
    """Declare decode or encode using a detached retained Code, without I/O.

    Runtime owns source/artifact validation, input observations and occurrences.
    Pure previews do not activate producers or consumers.
    """
    if type(operation) is not str or operation not in ("decode", "encode"):
        raise ApiError("invalid_declaration", "Unsupported JSON Lines operation")
    code = detached(code)
    code["entrypoint"] = "execute_" + operation
    text = _tagged("text", {"type": "string"})
    return {
        "ports": [
            {"id": "input", "direction": "in", "mode": "value", "cardinality": "one",
             # Runtime graph compatibility requires exact schema equality.
             # Keep the envelope generic here so a Decode lines
             # output can feed Encode lines directly; encode_lines enforces
             # the array payload at the transformation boundary.
             "type": text if operation == "decode" else _tagged("json", {})},
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": _tagged("json", {}) if operation == "decode" else text},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    }


def ordered_json_lines_definition(code: dict, *, value_schema: dict) -> dict:
    """Encode ordered bindings of one exact tagged JSON Value type as Text."""
    schema = detached(value_schema)
    check_schema(schema)
    if (type(schema) is not dict or schema.get("type") != "object"
            or schema.get("additionalProperties") is not False
            or set(schema.get("required", ())) != {"kind", "value"}
            or set(schema.get("properties", {})) != {"kind", "value"}):
        raise ApiError("invalid_declaration", "Expected a closed tagged JSON Value schema")
    tag = schema["properties"]["kind"]
    if type(tag) is not dict or tag.get("const") != "json":
        raise ApiError("invalid_declaration", "Records must declare kind as constant json")
    definition = json_lines_definition(code, "encode")
    definition["ports"][0].update(id="records", cardinality="many", type=schema)
    definition["implementation"]["code"]["entrypoint"] = "execute_ordered"
    return definition


def execute_ordered(context, inputs):
    """Unwrap the Runtime's many Observation without changing binding order."""
    if type(inputs) is not dict or set(inputs) != {"records"}:
        _reject("invalid_command")
    observation = validate_record("Observation", inputs["records"])
    envelope = observation["value"]
    if envelope["kind"] != "json" or type(envelope["value"]) is not list:
        _reject("invalid_command")
    if len(envelope["value"]) > _MAX_RECORDS:
        _reject("size_limit")
    records = []
    for member in envelope["value"]:
        validate_record("Value", member)
        if member["kind"] != "json":
            _reject("invalid_command")
        records.append(member["value"])
    return {"value": {"kind": "text", "value": encode_lines(records)}}


def execute_decode(context, inputs):
    """Transform one resolved tagged-text observation using the leaf ABI."""
    return {"value": {"kind": "json", "value": decode_lines(inputs["input"]["value"]["value"])}}


def execute_encode(context, inputs):
    """Validate the array payload of a resolved generic tagged-JSON observation."""
    return {"value": {"kind": "text", "value": encode_lines(inputs["input"]["value"]["value"])}}
