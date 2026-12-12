"""Explicit, bounded Unicode normalization for supplied Text values."""

import unicodedata

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, encode_json, encode_text

__all__ = ["normalize_text", "normalization_definition", "execute_normalize"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_INVALID = "Text normalization requires built-in strings and an explicit Unicode form"
_UNICODE = "Text normalization requires strict Unicode"
_SIZE = "Text normalization exceeds resource limits"


def _codec(function, value):
    try:
        return function(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            raise ApiError("invalid_utf8", _UNICODE) from None
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            raise ApiError("size_limit", _SIZE) from None
        raise ApiError("invalid_command", _INVALID) from None


def normalize_text(value: str, form: str) -> str:
    """Normalize strict Unicode using exactly NFC, NFD, NFKC or NFKD.

    The declared Python runtime supplies the Unicode tables. Text and complete
    tagged request/output maps have inclusive 65536-byte strict UTF-8 budgets.
    No trimming, case coercion, replacement or truncation is performed.
    """
    if type(value) is not str or type(form) is not str:
        raise ApiError("invalid_command", _INVALID)
    # The public codec bounds character count and chunked UTF-8 size before
    # allocating full encodings, JSON serialization or a normalization result.
    _codec(encode_text, value)
    _codec(encode_text, form)
    _codec(encode_json, {
        "input": {"kind": "text", "value": value},
        "form": {"kind": "text", "value": form},
    })
    if form not in {"NFC", "NFD", "NFKC", "NFKD"}:
        raise ApiError("invalid_command", _INVALID)
    result = unicodedata.normalize(form, value)
    _codec(encode_text, result)
    _codec(encode_json, {"value": {"kind": "text", "value": result}})
    return result


def normalization_definition(code: dict) -> dict:
    """Declare an empty-state pure leaf from a detached retained Code record."""
    code = detached(code)
    code["entrypoint"] = "execute_normalize"
    text = {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    return detached({
        "ports": [
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            *({"id": key, "direction": direction, "mode": "value",
               "cardinality": "one", "type": text}
              for key, direction in (("input", "in"), ("form", "in"), ("value", "out"))),
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_normalize(context, inputs):
    """Transform resolved Observations; Runtime owns retention and provenance."""
    if type(inputs) is not dict or set(inputs) != {"input", "form"}:
        raise ApiError("invalid_command", _INVALID)
    values = {}
    for key in ("input", "form"):
        observation = inputs[key]
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            raise ApiError("invalid_command", _INVALID)
        tagged = observation["value"]
        if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
                or type(tagged["kind"]) is not str or tagged["kind"] != "text"):
            raise ApiError("invalid_command", _INVALID)
        values[key] = tagged["value"]
    return {"value": {"kind": "text", "value": normalize_text(values["input"], values["form"])}}
