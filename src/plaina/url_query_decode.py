"""Bounded form-query decoding through the ordinary retained pure leaf ABI."""

from urllib.parse import unquote_plus

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, encode_json

__all__ = ["decode_query", "query_decode_definition", "execute_decode"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_HEX = frozenset("0123456789abcdefABCDEF")


def _reject(code):
    raise ApiError(code, "Query decoding rejected: " + code) from None


def decode_query(text: str) -> list[list[str]]:
    """Decode one complete ASCII query component, preserving ordered pairs.

    Framing and percent spelling are checked before unquoting. No URL parsing,
    normalization, transmission or partial result is performed.
    """
    if type(text) is not str:
        _reject("invalid_command")
    if len(text) > _LIMITS.max_bytes:
        _reject("size_limit")
    try:
        raw = text.encode("utf-8", "strict")
        if len(raw) > _LIMITS.max_bytes:
            _reject("size_limit")
        if not text.isascii() or text.startswith("?") or "#" in text:
            _reject("invalid_command")
        encode_json({"input": text}, limits=_LIMITS)

        # Keep only bounded field spans, rather than splitting an unbounded
        # number of fields or decoding an earlier prefix of malformed input.
        fields = []
        start, equals, index = 0, -1, 0
        while index < len(text):
            character = text[index]
            if character == "%":
                if (index + 2 >= len(text) or text[index + 1] not in _HEX
                        or text[index + 2] not in _HEX):
                    _reject("invalid_command")
                index += 3
                continue
            if character == "=" and equals < 0:
                equals = index
            elif character == "&":
                if equals < start:
                    _reject("invalid_command")
                if len(fields) >= 1024:
                    _reject("size_limit")
                fields.append((start, equals, index))
                start, equals = index + 1, -1
            index += 1
        if text:
            if equals < start:
                _reject("invalid_command")
            if len(fields) >= 1024:
                _reject("size_limit")
            fields.append((start, equals, len(text)))

        result = []
        for start, equals, end in fields:
            result.append([
                unquote_plus(text[start:equals], encoding="utf-8", errors="strict"),
                unquote_plus(text[equals + 1:end], encoding="utf-8", errors="strict"),
            ])
        encode_json({"kind": "json", "value": result}, limits=_LIMITS)
        return result
    except UnicodeError:
        _reject("invalid_utf8")
    except SerializationError as error:
        _reject("invalid_utf8" if error.code in ("invalid_unicode", "invalid_utf8")
                else "size_limit")


def query_decode_definition(code):
    """Declare a pure decoder with detached Code and consumer-compatible ports."""
    code = detached(code)
    code["entrypoint"] = "execute_decode"
    text_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    json_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "json"}, "value": {}}}
    return {
        "ports": [
            {"id": "input", "direction": "in", "type": text_type,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": json_type,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    }


def execute_decode(context, inputs):
    """Decode resolved Text; Runtime owns admission, capture and persistence."""
    observation = inputs.get("input") if type(inputs) is dict else None
    value = observation.get("value") if type(observation) is dict else None
    if (type(value) is not dict or set(value) != {"kind", "value"}
            or type(value["kind"]) is not str or value["kind"] != "text"):
        _reject("invalid_command")
    return {"value": {"kind": "json", "value": decode_query(value["value"])}}
