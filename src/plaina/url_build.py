"""Literal construction of a URL reference from explicit components."""

import re

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["build_url", "build_url_definition", "execute_build"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Literal URL construction rejected the request"
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*\Z")
_FIELDS = ("scheme", "authority", "path", "query", "fragment")


def _reject(code: str) -> None:
    raise ApiError(code, _MESSAGE) from None


def _detach(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            _reject("invalid_utf8")
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            _reject("size_limit")
        _reject("invalid_command")


def _validate_parts(parts: object) -> dict[str, str | None]:
    """Validate shape and literal component constraints before construction."""
    if type(parts) is not dict or set(parts) != set(_FIELDS):
        _reject("invalid_command")
    for name in _FIELDS:
        value = parts[name]
        if name in {"scheme", "path"}:
            if type(value) is not str:
                _reject("invalid_command")
        elif value is not None and type(value) is not str:
            _reject("invalid_command")

    for name in _FIELDS:
        value = parts[name]
        if value is None:
            continue
        if any(ord(character) <= 0x20 or ord(character) == 0x7F for character in value):
            _reject("invalid_command")

    scheme = parts["scheme"]
    if scheme and _SCHEME.fullmatch(scheme) is None:
        _reject("invalid_command")
    authority = parts["authority"]
    path = parts["path"]
    query = parts["query"]
    if authority is not None:
        if any(character in authority for character in "/?#"):
            _reject("invalid_command")
        if path and not path.startswith("/"):
            _reject("invalid_command")
    else:
        if path.startswith("//"):
            _reject("invalid_command")
    if any(character in path for character in "?#"):
        _reject("invalid_command")
    if query is not None and "#" in query:
        _reject("invalid_command")
    if not scheme and ":" in path.partition("/")[0]:
        _reject("invalid_command")
    return parts


def _result(parts: dict[str, str | None]) -> dict[str, dict[str, str]]:
    scheme = parts["scheme"]
    authority = parts["authority"]
    query = parts["query"]
    fragment = parts["fragment"]
    value = (scheme + ":" if scheme else "")
    if authority is not None:
        value += "//" + authority
    value += parts["path"]
    if query is not None:
        value += "?" + query
    if fragment is not None:
        value += "#" + fragment
    return _detach({"value": {"kind": "text", "value": value}})


def build_url(parts: dict[str, str | None]) -> str:
    """Construct one URL reference literally, preserving supplied spelling."""
    request = _detach({"input": {"kind": "json", "value": parts}})
    return _result(_validate_parts(request["input"]["value"]))["value"]["value"]


def build_url_definition(code):
    """Declare a detached pure leaf consuming generic tagged JSON."""
    code = detached(code)
    code["entrypoint"] = "execute_build"
    json_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "json"}, "value": {}}}
    text_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "type": json_type,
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


def execute_build(context, inputs):
    """Consume a resolved tagged JSON observation; Runtime owns retention."""
    inputs = _detach(inputs)
    if type(inputs) is not dict or set(inputs) != {"input"}:
        _reject("invalid_command")
    observation = inputs["input"]
    if (type(observation) is not dict or set(observation) != {"value", "sources"}
            or type(observation["sources"]) is not list):
        _reject("invalid_command")
    value = observation["value"]
    if (type(value) is not dict or set(value) != {"kind", "value"}
            or value["kind"] != "json"):
        _reject("invalid_command")
    return _result(_validate_parts(value["value"]))
