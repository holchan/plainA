"""Convert supplied tables and named records through pure retained leaves."""

from plaina.api import ApiError, detached, validate_record, validate_schema
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["records_from_table", "records_definition", "execute_records",
           "table_from_records", "table_definition", "execute_table"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_JSON = {"type": "object", "required": ["kind", "value"],
         "additionalProperties": False,
         "properties": {"kind": {"const": "json"}, "value": {}}}


def _copy_json(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        code = {"byte_limit": "size_limit", "depth_limit": "size_limit",
                "value_limit": "size_limit", "invalid_unicode": "invalid_utf8"}.get(
                    error.code, "invalid_command")
        raise ApiError(code, "Table serialization rejected: " + code) from None


def records_from_table(rows):
    """Use the first row as exact unique names; return complete detached objects.

    All cells, including a header without data, must be built-in Unicode strings.
    Inclusive budgets cover the whole input and the complete tagged JSON output.
    No CSV parsing, coercion, trimming, normalization or partial success occurs.
    """
    if type(rows) is not list:
        raise ApiError("invalid_command", "Table requires built-in string row lists")
    if len(rows) > 1024:
        raise ApiError("size_limit", "Table exceeds row or cell limit")
    cells = 0
    for row in rows:
        if type(row) is not list:
            raise ApiError("invalid_command", "Table requires built-in string row lists")
        cells += len(row)
        if cells > 16384:
            raise ApiError("size_limit", "Table exceeds row or cell limit")
        if any(type(cell) is not str for cell in row):
            raise ApiError("invalid_command", "Table requires built-in string row lists")
    rows = _copy_json(rows)
    records = []
    if rows:
        header = rows[0]
        if len(set(header)) != len(header):
            raise ApiError("invalid_selection", "Table header names must be unique")
        if any(len(row) != len(header) for row in rows[1:]):
            raise ApiError("invalid_selection", "Table rows must match header width")
        records = [dict(zip(header, row, strict=True)) for row in rows[1:]]
    # Repeated keys and object punctuation can exceed the input's byte budget.
    return _copy_json({"kind": "json", "value": records})["value"]


def records_definition(code):
    """Build a detached declaration; definition.put verifies retained source."""
    code = detached(code)
    if type(code) is not dict:
        raise ApiError("invalid_declaration", "Records code requires a record")
    code["entrypoint"] = "execute_records"
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "type": _JSON,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": _JSON,
             "cardinality": "one", "mode": "value"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_records(context, inputs):
    """Consume one generic JSON Observation using the current retained leaf ABI."""
    inputs = detached(inputs)
    if type(inputs) is not dict or set(inputs) != {"input"}:
        raise ApiError("invalid_command", "Records requires one input observation")
    validate_record("Observation", inputs["input"], "invalid_command")
    validate_schema(_JSON, inputs["input"]["value"], "invalid_command")
    records = records_from_table(inputs["input"]["value"]["value"])
    return detached({"value": {"kind": "json", "value": records}})


def _table_json(value):
    """Validate and detach a complete request or tagged table, including omissions."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        code = {"byte_limit": "size_limit", "depth_limit": "size_limit",
                "value_limit": "size_limit", "number_limit": "size_limit",
                "invalid_unicode": "invalid_utf8"}.get(error.code, "invalid_command")
        raise ApiError(code, "Table serialization rejected: " + code) from None


def table_from_records(records, columns):
    """Select exact ordered string fields, with an explicit header even if empty.

    Validate the complete combined request before selection, including unselected
    JSON fields. No inference, coercion, mutation or partial result occurs.
    """
    if type(records) is not list or type(columns) is not list:
        raise ApiError("invalid_command", "Table requires built-in records and column lists")
    if len(records) > 1023 or len(columns) > 1024 or (len(records) + 1) * len(columns) > 16384:
        raise ApiError("size_limit", "Table exceeds row, column or cell limit")
    if any(type(record) is not dict for record in records) or any(type(column) is not str for column in columns):
        raise ApiError("invalid_command", "Table requires built-in objects and string columns")
    request = _table_json({"records": records, "columns": columns})
    records, columns = request["records"], request["columns"]
    if len(set(columns)) != len(columns):
        raise ApiError("invalid_selection", "Table column names must be unique")
    rows = [columns]
    for record in records:
        if any(column not in record or type(record[column]) is not str for column in columns):
            raise ApiError("invalid_selection", "Table selected fields must exist and contain strings")
        rows.append([record[column] for column in columns])
    return _table_json({"kind": "json", "value": rows})["value"]


def table_definition(code):
    """Declare an ordinary pure Table leaf; Runtime verifies captured Code."""
    code = detached(code)
    if type(code) is not dict:
        raise ApiError("invalid_declaration", "Table code requires a record")
    code["entrypoint"] = "execute_table"
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "type": _JSON,
             "cardinality": "one", "mode": "value"},
            {"id": "columns", "direction": "in", "type": _JSON,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": _JSON,
             "cardinality": "one", "mode": "value"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_table(context, inputs):
    """Consume generic JSON Observations through the retained Python ABI."""
    inputs = detached(inputs)
    if type(inputs) is not dict or set(inputs) != {"input", "columns"}:
        raise ApiError("invalid_command", "Table requires input and columns observations")
    for name in ("input", "columns"):
        validate_record("Observation", inputs[name], "invalid_command")
        validate_schema(_JSON, inputs[name]["value"], "invalid_command")
    rows = table_from_records(inputs["input"]["value"]["value"], inputs["columns"]["value"]["value"])
    return detached({"value": {"kind": "json", "value": rows}})
