"""Expand selected wide JSON fields into bounded, ordered long-form records."""

from plaina.api import ApiError, detached, validate_record
from plaina.node_library import node_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["melt_records", "melt_definition", "execute_melt"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON table melt rejected the request"
_INPUTS = ("input", "id_columns", "value_columns")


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


def melt_records(records, id_columns, value_columns):
    """Return complete detached cells in row order, then supplied column order.

    Validate all three tagged operands together before selection, even when the
    result is empty. Missing, duplicate or overlapping literal names refuse the
    entire request. Repeated identifiers count in the complete result budget.
    """
    if any(type(value) is not list for value in (records, id_columns, value_columns)):
        raise ApiError("invalid_command", _MESSAGE)
    if len(records) > 1024 or len(id_columns) > 256 or len(value_columns) > 256:
        raise ApiError("size_limit", _MESSAGE)
    if (any(type(record) is not dict for record in records)
            or any(type(name) is not str for name in id_columns + value_columns)):
        raise ApiError("invalid_command", _MESSAGE)
    request = _copy({name: {"kind": "json", "value": value}
                     for name, value in zip(_INPUTS, (records, id_columns, value_columns), strict=True)})
    records, id_columns, value_columns = (request[name]["value"] for name in _INPUTS)
    if (len(set(id_columns)) != len(id_columns)
            or len(set(value_columns)) != len(value_columns)
            or set(id_columns) & set(value_columns)):
        raise ApiError("invalid_selection", _MESSAGE)
    if any(name not in record for record in records for name in id_columns + value_columns):
        raise ApiError("invalid_selection", _MESSAGE)
    if len(records) * len(value_columns) > 1024:
        raise ApiError("size_limit", _MESSAGE)
    result = [{"id": {name: record[name] for name in id_columns},
               "column": column, "value": record[column]}
              for record in records for column in value_columns]
    # Round-tripping breaks aliases between repeated identifiers and cells too.
    return _copy({"kind": "json", "value": result})["value"]


def melt_definition(code):
    """Declare a detached ordinary pure leaf; Runtime owns capture/publication."""
    body = node_definition(code, "encode_json")
    schema = body["ports"][0]["type"]
    body["ports"][1:1] = [
        {"id": name, "direction": "in", "type": schema,
         "cardinality": "one", "mode": "value"}
        for name in _INPUTS[1:]
    ]
    body["ports"][-1]["type"] = schema
    body["implementation"]["code"]["entrypoint"] = "execute_melt"
    return detached(body)


def execute_melt(context, inputs):
    """Consume three public Observations without changing provenance budgets."""
    if type(inputs) is not dict or set(inputs) != set(_INPUTS):
        raise ApiError("invalid_command", _MESSAGE)
    for name in _INPUTS:
        observation = inputs[name]
        if type(observation) is not dict or set(observation) != {"value", "sources"}:
            raise ApiError("invalid_command", _MESSAGE)
        value = observation["value"]
        if (type(value) is not dict or set(value) != {"kind", "value"}
                or type(value["kind"]) is not str or value["kind"] != "json"):
            raise ApiError("invalid_command", _MESSAGE)
    # Strict serialization must see original operands before API detachment can
    # normalize them. Observation metadata retains the public Runtime limits.
    result = melt_records(*(inputs[name]["value"]["value"] for name in _INPUTS))
    try:
        for name in _INPUTS:
            validate_record("Observation", inputs[name], "invalid_command")
    except ApiError as error:
        raise ApiError(error.error["code"], _MESSAGE) from None
    return {"value": {"kind": "json", "value": result}}
