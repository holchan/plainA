"""Pivot supplied long-form string records through an ordinary pure leaf."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["pivot_table", "pivot_definition", "execute_pivot"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_MESSAGE = "JSON table pivot rejected the request"
_JSON = {"type": "object", "required": ["kind", "value"],
         "additionalProperties": False,
         "properties": {"kind": {"const": "json"}, "value": {}}}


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


def pivot_table(request):
    """Return a complete ordered string table, refusing ambiguous cells.

    Validate and detach the entire six-field request, including unused fields
    inside records, before selection. Row identities and column labels are
    literal strings. Only absent cells use fill; a present empty string stays
    empty. Check rectangle expansion before allocating any output rows, and
    budget the complete tagged result independently of the request.
    """
    if type(request) is not dict or set(request) != {
        "records", "row_key", "column_key", "value_key", "columns", "fill"
    }:
        raise ApiError("invalid_command", _MESSAGE)
    records, columns = request["records"], request["columns"]
    if type(records) is not list or type(columns) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(records) > 1024 or len(columns) > 256:
        raise ApiError("size_limit", _MESSAGE)
    if any(type(record) is not dict for record in records):
        raise ApiError("invalid_command", _MESSAGE)
    request = _copy(request)
    records, columns = request["records"], request["columns"]
    row_key, column_key, value_key = (request[name] for name in
                                     ("row_key", "column_key", "value_key"))
    if any(type(key) is not str for key in (row_key, column_key, value_key)):
        raise ApiError("invalid_command", _MESSAGE)
    if len({row_key, column_key, value_key}) != 3:
        raise ApiError("invalid_selection", _MESSAGE)
    if type(request["fill"]) is not str or any(type(column) is not str for column in columns):
        raise ApiError("invalid_command", _MESSAGE)
    allowed = set(columns)
    if len(allowed) != len(columns) or row_key in allowed:
        raise ApiError("invalid_selection", _MESSAGE)
    rows = {}
    for record in records:
        if any(key not in record or type(record[key]) is not str
               for key in (row_key, column_key, value_key)):
            raise ApiError("invalid_selection", _MESSAGE)
        identity, column = record[row_key], record[column_key]
        if column not in allowed:
            raise ApiError("invalid_selection", _MESSAGE)
        cells = rows.setdefault(identity, {})
        if column in cells:
            raise ApiError("invalid_selection", _MESSAGE)
        cells[column] = record[value_key]
    if len(rows) > 1023 or (len(rows) + 1) * (len(columns) + 1) > 16384:
        raise ApiError("size_limit", _MESSAGE)
    table = [[row_key, *columns]]
    table.extend([identity, *(cells.get(column, request["fill"]) for column in columns)]
                 for identity, cells in rows.items())
    return _copy({"kind": "json", "value": table})["value"]


def pivot_definition(code):
    """Declare a detached, stateless pure leaf; Runtime owns source capture."""
    code = detached(code)
    if type(code) is not dict:
        raise ApiError("invalid_declaration", "Pivot code requires a record")
    code["entrypoint"] = "execute_pivot"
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


def execute_pivot(context, inputs):
    """Consume one Runtime Observation and return one generic tagged JSON Value."""
    if type(inputs) is not dict or set(inputs) != {"input"}:
        raise ApiError("invalid_command", _MESSAGE)
    observation = inputs["input"]
    if type(observation) is not dict or set(observation) != {"value", "sources"}:
        raise ApiError("invalid_command", _MESSAGE)
    value = observation["value"]
    if (type(value) is not dict or set(value) != {"kind", "value"}
            or type(value["kind"]) is not str or value["kind"] != "json"):
        raise ApiError("invalid_command", _MESSAGE)
    # Preserve strict built-in validation before Runtime's codec can normalize
    # subclasses. Runtime's independent Observation/retention bounds also apply.
    table = pivot_table(value["value"])
    try:
        validate_record("Observation", observation, "invalid_command")
        return detached({"value": {"kind": "json", "value": table}})
    except ApiError as error:
        raise ApiError(error.error["code"], _MESSAGE) from None
