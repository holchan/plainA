"""Bounded rectangular JSON tables as an ordinary pure retained leaf."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["transpose_rows", "transpose_definition", "execute_transpose"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_MESSAGE = "JSON table transpose rejected the request"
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


def transpose_rows(rows):
    """Return all ordered columns, with complete independently detached cells.

    Admit only built-in rectangular row lists (including zero-width tables).
    Validate the entire table before checking widths or rearranging cells, then
    budget the complete tagged JSON result, including its envelope.
    """
    if type(rows) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(rows) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    cells = 0
    for row in rows:
        if type(row) is not list:
            raise ApiError("invalid_command", _MESSAGE)
        cells += len(row)
        if len(row) > 1024 or cells > 16384:
            raise ApiError("size_limit", _MESSAGE)
    rows = _copy(rows)
    width = len(rows[0]) if rows else 0
    if any(len(row) != width for row in rows):
        raise ApiError("invalid_selection", _MESSAGE)
    columns = [[row[column] for row in rows] for column in range(width)]
    return _copy({"kind": "json", "value": columns})["value"]


def transpose_definition(code):
    """Declare an empty-state pure leaf; Runtime owns publication and capture."""
    code = detached(code)
    if type(code) is not dict:
        raise ApiError("invalid_declaration", "Transpose code requires a record")
    code["entrypoint"] = "execute_transpose"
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


def execute_transpose(context, inputs):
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
    # The strict table codec must see original Python cells before the Runtime
    # codec can normalize them. Runtime Observation and retention bounds still
    # apply independently, including to the supplied source metadata.
    columns = transpose_rows(value["value"])
    try:
        validate_record("Observation", observation, "invalid_command")
        return detached({"value": {"kind": "json", "value": columns}})
    except ApiError as error:
        raise ApiError(error.error["code"], _MESSAGE) from None
