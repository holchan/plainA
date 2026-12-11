"""Bounded literal URI-reference decomposition through the ordinary pure leaf ABI."""

import re

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["split_url", "url_parts_definition", "execute_split"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Literal URL decomposition rejected the request"
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")


def _reject(code):
    raise ApiError(code, _MESSAGE) from None


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_utf8", "invalid_unicode"}:
            _reject("invalid_utf8")
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            _reject("size_limit")
        _reject("invalid_command")


def split_url(value: str) -> dict[str, str]:
    """Split strict Text literally, without fetching, decoding or normalization.

    Delimiters are removed, but all component spelling is preserved. This is
    inspection of supplied text, not validation of a transport destination.
    """
    if type(value) is not str:
        _reject("invalid_command")
    value = _copy({"input": {"kind": "text", "value": value}})["input"]["value"]
    if any(ord(character) <= 0x20 or ord(character) == 0x7f for character in value):
        _reject("invalid_command")

    reference, _, fragment = value.partition("#")
    reference, _, query = reference.partition("?")
    scheme = ""
    match = _SCHEME.match(reference)
    if match:
        scheme = reference[:match.end() - 1]
        reference = reference[match.end():]
    authority = ""
    if reference.startswith("//"):
        authority, separator, path = reference[2:].partition("/")
        reference = separator + path
    result = {"scheme": scheme, "authority": authority, "path": reference,
              "query": query, "fragment": fragment}
    return _copy({"kind": "json", "value": result})["value"]


def url_parts_definition(code):
    """Declare a stateless pure leaf using a detached retained Code record."""
    code = detached(code)
    code["entrypoint"] = "execute_split"

    def tagged(kind, payload):
        return {"type": "object", "required": ["kind", "value"],
                "additionalProperties": False,
                "properties": {"kind": {"const": kind}, "value": payload}}

    return detached({
        "ports": [
            {"id": "input", "direction": "in", "type": tagged("text", {"type": "string"}),
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": tagged("json", {}),
             "cardinality": "one", "mode": "value"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_split(context, inputs):
    """Consume a resolved Text Observation; Runtime owns evidence and retention."""
    # Validate the entire request before selecting any payload, including later
    # source metadata for direct ABI callers. Runtime also validates its records.
    inputs = _copy(inputs)
    if type(inputs) is not dict or set(inputs) != {"input"}:
        _reject("invalid_command")
    observation = inputs["input"]
    if (type(observation) is not dict or set(observation) != {"value", "sources"}
            or type(observation["sources"]) is not list):
        _reject("invalid_command")
    value = observation["value"]
    if (type(value) is not dict or set(value) != {"kind", "value"}
            or value["kind"] != "text"):
        _reject("invalid_command")
    return {"value": {"kind": "json", "value": split_url(value["value"])}}
