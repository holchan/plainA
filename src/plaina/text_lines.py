"""Lossless bounded line inspection through the ordinary pure leaf ABI."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, encode_json, encode_text

__all__ = ["line_records", "lines_definition", "execute_lines"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _reject(code):
    raise ApiError(code, "Text lines rejected: " + code) from None


def _validate(encoder, value):
    try:
        encoder(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            _reject("invalid_utf8")
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            _reject("size_limit")
        _reject("invalid_command")


def line_records(text):
    """Inspect supplied strict Text, preserving code-point offsets and CR/LF bytes.

    CRLF is one terminator. A terminal ending creates no synthetic extra line;
    empty text has no records. Complete tagged request and output budgets apply.
    """
    if type(text) is not str:
        _reject("invalid_command")
    _validate(encode_text, text)
    _validate(encode_json, {"input": {"kind": "text", "value": text}})
    records = []
    start = 0
    while start < len(text):
        # Check before scanning or allocating the next record, even an empty one.
        if len(records) == 1024:
            _reject("size_limit")
        end = start
        while end < len(text) and text[end] not in "\r\n":
            end += 1
        after = end
        if after < len(text):
            after += 1
            if text[end] == "\r" and after < len(text) and text[after] == "\n":
                after += 1
        records.append({"number": len(records) + 1, "start": start,
                        "text": text[start:end], "ending": text[end:after]})
        start = after
    _validate(encode_json, {"kind": "json", "value": records})
    return records


def lines_definition(code):
    """Declare a detached empty-state pure leaf using retained module Code."""
    code = detached(code)
    code["entrypoint"] = "execute_lines"

    def tagged(kind, schema):
        return {"type": "object", "required": ["kind", "value"],
                "additionalProperties": False,
                "properties": {"kind": {"const": kind}, "value": schema}}

    return detached({
        "ports": [
            {"id": key, "direction": direction, "mode": "value",
             "cardinality": "one", "type": schema}
            for key, direction, schema in (
                ("input", "in", tagged("text", {"type": "string"})),
                ("value", "out", tagged("json", {})))
        ] + [{"id": "run", "direction": "in", "mode": "action",
              "cardinality": "one", "type": {"type": "null"}}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_lines(context, inputs):
    """Consume resolved Observations; Runtime owns retention and provenance."""
    if type(inputs) is not dict or set(inputs) != {"input"}:
        _reject("invalid_command")
    observation = inputs["input"]
    if (type(observation) is not dict or set(observation) != {"value", "sources"}
            or type(observation["sources"]) is not list):
        _reject("invalid_command")
    value = observation["value"]
    if (type(value) is not dict or set(value) != {"kind", "value"}
            or type(value["kind"]) is not str or value["kind"] != "text"):
        _reject("invalid_command")
    return {"value": {"kind": "json", "value": line_records(value["value"])}}
