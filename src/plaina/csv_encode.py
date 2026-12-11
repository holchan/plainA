"""Bounded, verbatim string-row encoding through an ordinary retained leaf."""

import csv

from plaina.api import ApiError, detached
from plaina.serialization import (
    Limits, SerializationError, decode_json, encode_json, encode_text,
)

__all__ = ["encode_rows", "csv_encode_definition", "execute_encode"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)


def _reject(code):
    messages = {
        "invalid_command": "CSV encoding requires string rows and a comma or tab delimiter",
        "invalid_utf8": "CSV encoding requires strict Unicode text",
        "size_limit": "CSV encoding exceeds a resource limit",
    }
    raise ApiError(code, messages[code]) from None


def _codec(function, value):
    try:
        return function(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            _reject("invalid_utf8")
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            _reject("size_limit")
        _reject("invalid_command")


class _TextBudget:
    """Accept complete writer records only while both output budgets fit."""

    def __init__(self):
        self.parts = []
        self.raw_bytes = 0
        self.value_bytes = len(_codec(encode_json, {"kind": "text", "value": ""}))

    def write(self, text):
        raw_bytes = self.raw_bytes + len(_codec(encode_text, text))
        # JSON string contents concatenate additively; remove just the two
        # enclosing quotes. This includes all control/quote/backslash escaping.
        value_bytes = self.value_bytes + len(_codec(encode_json, text)) - 2
        if raw_bytes > _LIMITS.max_bytes or value_bytes > _LIMITS.max_bytes:
            _reject("size_limit")
        self.parts.append(text)
        self.raw_bytes, self.value_bytes = raw_bytes, value_bytes
        return len(text)


def encode_rows(rows: list[list[str]], *, delimiter: str = ",") -> str:
    """Encode supplied string cells with minimal quoting and actual CRLF rows.

    Only built-in lists/strings are admitted: at most 1024 rows, 16384 cells,
    and a 65536-byte compact JSON request containing both rows and delimiter.
    The returned UTF-8 text and its tagged text Value each also fit 65536 bytes.
    Cells are never trimmed, interpreted or coerced. No caller data is mutated.
    """
    if type(rows) is not list or type(delimiter) is not str:
        _reject("invalid_command")
    if len(rows) > 1024:
        _reject("size_limit")
    cells = 0
    for row in rows:
        if type(row) is not list:
            _reject("invalid_command")
        cells += len(row)
        if cells > 16384:
            _reject("size_limit")
        if any(type(cell) is not str for cell in row):
            _reject("invalid_command")
    # Validate every cell, even in later rows, and detach the combined request
    # before csv.writer can produce any output. The delimiter is checked even
    # for an empty document; the codec rejects lone surrogate code points.
    request = _codec(decode_json, _codec(encode_json, {"rows": rows, "delimiter": delimiter}))
    if request["delimiter"] not in (",", "\t"):
        _reject("invalid_command")
    output = _TextBudget()
    writer = csv.writer(output, delimiter=request["delimiter"], quotechar='"',
                        doublequote=True, escapechar=None, quoting=csv.QUOTE_MINIMAL,
                        lineterminator="\r\n")
    for row in request["rows"]:
        writer.writerow(row)
    return "".join(output.parts)


def csv_encode_definition(code: dict) -> dict:
    """Declare a pure encoder; Runtime owns source admission and execution."""
    code = detached(code)
    code["entrypoint"] = "execute_encode"
    text_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    json_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "type": json_type,
             "cardinality": "one", "mode": "value"},
            {"id": "delimiter", "direction": "in", "type": text_type,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": text_type,
             "cardinality": "one", "mode": "value"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_encode(context, inputs):
    """Consume Runtime Observations and return the ordinary tagged text Value."""
    return {"value": {"kind": "text", "value": encode_rows(
        inputs["input"]["value"]["value"],
        delimiter=inputs["delimiter"]["value"]["value"])}}
