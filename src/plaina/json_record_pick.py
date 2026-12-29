"""Check or select literal fields across a complete, bounded JSON record list."""

from plaina.api import ApiError, detached
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["pick_records", "record_pick_definition", "execute_pick_records",
           "incomplete_records", "record_check_definition", "execute_check_records"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Literal JSON record selection rejected the request"


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_utf8", "invalid_unicode"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def _validated_operands(records, keys):
    if type(records) is not list or type(keys) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(records) > 1024 or len(keys) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    if any(type(key) is not str for key in keys):
        raise ApiError("invalid_command", _MESSAGE)
    request = _copy({"records": records, "keys": keys})
    records, keys = request["records"], request["keys"]
    if any(type(record) is not dict for record in records):
        raise ApiError("invalid_command", _MESSAGE)
    if len(set(keys)) != len(keys):
        raise ApiError("invalid_selection", _MESSAGE)
    return records, keys


def pick_records(records, keys):
    """Return detached selected rows, refusing any missing or duplicate name."""
    records, keys = _validated_operands(records, keys)
    if any(key not in record for record in records for key in keys):
        raise ApiError("invalid_selection", _MESSAGE)
    result = [{key: record[key] for key in keys} for record in records]
    return _copy({"kind": "json", "value": result})["value"]


def incomplete_records(records, keys):
    """Report incomplete rows by zero-based index, in row and requested key order."""
    records, keys = _validated_operands(records, keys)
    issues = []
    missing_count = 0
    for index, record in enumerate(records):
        missing = [key for key in keys if key not in record]
        if missing:
            missing_count += len(missing)
            if missing_count > _LIMITS.max_values:
                raise ApiError("size_limit", _MESSAGE)
            issues.append({"index": index, "missing": missing})
    return _copy({"kind": "json", "value": issues})["value"]


def record_pick_definition(code):
    """Declare a detached, stateless pure leaf using ordinary generic JSON ports."""
    body = node_definition(code, "encode_json")
    schema = body["ports"][0]["type"]
    body["ports"].insert(1, {
        "id": "keys", "direction": "in", "type": schema,
        "cardinality": "one", "mode": "value"})
    body["ports"][-1]["type"] = schema
    body["implementation"]["code"]["entrypoint"] = "execute_pick_records"
    return body


def execute_pick_records(context, inputs):
    """Consume Runtime Observations and return one complete tagged JSON list."""
    return {"value": {"kind": "json", "value": pick_records(
        inputs["input"]["value"]["value"], inputs["keys"]["value"]["value"])}}


def record_check_definition(code):
    """Use Record Pick's operands with a report and a typed readiness output."""
    body = record_pick_definition(code)
    ready = detached(body["ports"][-1])
    ready["id"] = "ready"
    ready["type"]["properties"]["value"] = {"type": "boolean"}
    body["ports"].append(ready)
    body["implementation"]["code"]["entrypoint"] = "execute_check_records"
    return body


def execute_check_records(context, inputs):
    """Emit both outputs only after validating the complete tagged report."""
    issues = incomplete_records(inputs["input"]["value"]["value"], inputs["keys"]["value"]["value"])
    return {"value": {"kind": "json", "value": issues},
            "ready": {"kind": "json", "value": not issues}}
