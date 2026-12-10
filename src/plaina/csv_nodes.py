"""Bounded quoted CSV/TSV records as ordinary pure retained leaves."""

import csv
import io

from plaina.api import ApiError, detached, validate_record, validate_schema
from plaina.serialization import (
    Limits, SerializationError, decode_json, encode_json, encode_text,
)

__all__ = ["parse_csv", "csv_definition", "execute_decode"]

_LIMITS = Limits(max_bytes=65536)
_TEXT = {"type": "object", "required": ["kind", "value"],
         "additionalProperties": False,
         "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
_JSON = {"type": "object", "required": ["kind", "value"],
         "additionalProperties": False,
         "properties": {"kind": {"const": "json"}, "value": {}}}


def parse_csv(value, *, delimiter=","):
    """Return ordered string rows using the explicit strict csv.reader dialect.

    Limits are inclusive: 65536 input/output UTF-8 bytes, 1024 rows and 16384
    cells. Output bytes count the complete compact JSON array. Invalid Unicode
    uses the public API's invalid_utf8 category; no error includes input text.
    """
    if type(value) is not str or type(delimiter) is not str or delimiter not in (",", "\t"):
        raise ApiError("invalid_command", "CSV requires text and a comma or tab delimiter")
    try:
        encode_text(value, limits=_LIMITS)
        rows = []
        cells = 0
        with io.StringIO(value, newline="") as stream:
            reader = csv.reader(stream, delimiter=delimiter, quotechar='"',
                                doublequote=True, escapechar=None, skipinitialspace=False,
                                quoting=csv.QUOTE_MINIMAL, strict=True)
            for row in reader:
                cells += len(row)
                if len(rows) == 1024 or cells > 16384:
                    raise ApiError("size_limit", "CSV exceeds row or cell limit")
                rows.append(row)
        # Validate the entire compact output, then detach through the same strict
        # codec. In particular, quoting/control escapes count toward this budget.
        return decode_json(encode_json(rows, limits=_LIMITS), limits=_LIMITS)
    except csv.Error:
        raise ApiError("invalid_command", "CSV record syntax is invalid") from None
    except SerializationError as error:
        code = {"byte_limit": "size_limit", "invalid_unicode": "invalid_utf8"}.get(
            error.code, "invalid_command")
        raise ApiError(code, "CSV serialization rejected: " + code) from None


def csv_definition(code):
    """Build a detached declaration; publication verifies the retained code record."""
    code = detached(code)
    if type(code) is not dict:
        raise ApiError("invalid_declaration", "CSV code requires a record")
    code["entrypoint"] = "execute_decode"
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": _TEXT,
             "cardinality": "one", "mode": "value"}
            for name in ("input", "delimiter")
        ] + [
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


def execute_decode(context, inputs):
    """Consume Runtime Observations and return a generic tagged JSON Value."""
    inputs = detached(inputs)
    if type(inputs) is not dict or set(inputs) != {"input", "delimiter"}:
        raise ApiError("invalid_command", "CSV requires input and delimiter observations")
    for observation in inputs.values():
        validate_record("Observation", observation, "invalid_command")
        validate_schema(_TEXT, observation["value"], "invalid_command")
    rows = parse_csv(inputs["input"]["value"]["value"],
                     delimiter=inputs["delimiter"]["value"]["value"])
    return detached({"value": {"kind": "json", "value": rows}})
