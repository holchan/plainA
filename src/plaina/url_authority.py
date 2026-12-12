"""Bounded literal authority inspection through the ordinary pure leaf ABI."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["inspect_authority", "authority_definition", "execute_inspect"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Literal authority inspection rejected the request"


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


def _inspect(text):
    if type(text) is not str:
        _reject("invalid_command")
    if any(ord(char) <= 0x20 or ord(char) == 0x7f or char in "/?#" for char in text):
        _reject("invalid_command")

    userinfo, separator, hostport = text.rpartition("@")
    if not separator:
        hostport = text
    # Literal brackets are reserved for the single host wrapper, including when
    # earlier @ characters are retained as part of userinfo.
    if "[" in userinfo or "]" in userinfo:
        _reject("invalid_command")
    bracketed = hostport.startswith("[")
    if bracketed:
        if hostport.count("[") != 1 or hostport.count("]") != 1:
            _reject("invalid_command")
        host, _, suffix = hostport[1:].partition("]")
        if suffix and not suffix.startswith(":"):
            _reject("invalid_command")
        has_port = bool(suffix)
        port = suffix[1:]
    else:
        if "[" in hostport or "]" in hostport or hostport.count(":") > 1:
            _reject("invalid_command")
        host, colon, port = hostport.partition(":")
        has_port = bool(colon)
    if any(char not in "0123456789" for char in port):
        _reject("invalid_command")

    # Include the port-map envelope in the output budget, even for helper calls.
    return _copy({"value": {"kind": "json", "value": {
        "userinfo": userinfo, "has_userinfo": bool(separator), "host": host,
        "bracketed": bracketed, "port": port, "has_port": has_port,
    }}})


def inspect_authority(text: str) -> dict[str, str | bool]:
    """Split one supplied authority literally, without transport validation.

    The last @ separates userinfo. Brackets only frame a host; a nonempty port
    contains ASCII digits and stays Text. Escapes and host spelling are untouched.
    """
    request = _copy({"input": {"kind": "text", "value": text}})
    return _inspect(request["input"]["value"])["value"]["value"]


def authority_definition(code):
    """Declare a detached, stateless pure leaf using retained installed Code."""
    code = detached(code)
    code["entrypoint"] = "execute_inspect"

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


def execute_inspect(context, inputs):
    """Inspect one resolved Text Observation; Runtime owns retained evidence."""
    # Check all data before selecting the payload, including later source data
    # supplied by direct ABI callers. Runtime separately validates its records.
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
    return _inspect(value["value"])
