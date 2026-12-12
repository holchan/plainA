"""Exact, bounded Unicode scalar arrays through ordinary pure Python leaves."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, encode_json

__all__ = ["text_to_scalars", "scalars_to_text", "scalar_definition",
           "execute_encode", "execute_decode"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MAX_SCALARS = 4096
_MESSAGES = {
    "invalid_command": "Unicode scalars require strict Text or an array of scalar integers",
    "invalid_utf8": "Unicode scalars require strict Unicode",
    "size_limit": "Unicode scalars exceed resource limits",
}


def _reject(code):
    raise ApiError(code, _MESSAGES[code]) from None


def _bounded(value):
    try:
        encode_json(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            _reject("size_limit")
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            _reject("invalid_utf8")
        _reject("invalid_command")


def _tagged(kind, value):
    return {"kind": kind, "value": value}


def _result(kind, value):
    result = {"value": _tagged(kind, value)}
    _bounded(result)
    # A result fitting the leaf's budget must also fit the ordinary public ABI.
    validate_record("Observation", {"value": result["value"], "sources": []})
    return value


def text_to_scalars(text: str) -> list[int]:
    """Inspect at most 4096 exact Unicode scalars, without normalization."""
    _bounded({"input": _tagged("text", text)})
    if type(text) is not str:
        _reject("invalid_command")
    if len(text) > _MAX_SCALARS:
        _reject("size_limit")
    return _result("json", [ord(character) for character in text])


def scalars_to_text(values: list[int]) -> str:
    """Construct exact text only after validating every built-in scalar integer."""
    _check_scalar_integers(values)
    _bounded({"input": _tagged("json", values)})
    if type(values) is not list:
        _reject("invalid_command")
    if len(values) > _MAX_SCALARS:
        _reject("size_limit")
    if any(type(value) is not int or not 0 <= value <= 0x10FFFF
           or 0xD800 <= value <= 0xDFFF for value in values):
        _reject("invalid_command")
    return _result("text", "".join(chr(value) for value in values))


def _check_scalar_integers(values):
    # Classify out-of-range integers before decimal serialization (even enormous
    # integers are invalid scalar values, rather than conversion-budget failures).
    # Oversized arrays are refused by the bounded complete-envelope codec.
    if type(values) is list and len(values) <= _MAX_SCALARS:
        for value in values:
            if type(value) is int and (not 0 <= value <= 0x10FFFF
                                      or 0xD800 <= value <= 0xDFFF):
                _reject("invalid_command")


def scalar_definition(code: dict, operation: str) -> dict:
    """Declare encode or decode; Runtime verifies retained source on publication."""
    if type(operation) is not str or operation not in ("encode", "decode"):
        raise ApiError("invalid_declaration", "Unsupported Unicode scalar operation")
    code = detached(code)
    code["entrypoint"] = "execute_" + operation

    def schema(kind, payload):
        return {"type": "object", "required": ["kind", "value"],
                "additionalProperties": False,
                "properties": {"kind": {"const": kind}, "value": payload}}

    text = schema("text", {"type": "string"})
    generic = schema("json", {})
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "mode": "value", "cardinality": "one",
             "type": text if operation == "encode" else generic},
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": generic if operation == "encode" else text},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def _operand(inputs, kind):
    # Validate and detach the entire original map, including unused provenance,
    # under Runtime bounds. Never reinterpret an opaque reference as a read.
    if type(inputs) is not dict or set(inputs) != {"input"}:
        _reject("invalid_command")
    observation = inputs["input"]
    if type(observation) is not dict or set(observation) != {"value", "sources"}:
        _reject("invalid_command")
    tagged = observation["value"]
    if type(tagged) is dict and kind == "json":
        _check_scalar_integers(tagged.get("value"))
    _bounded({"input": observation["value"]})
    try:
        inputs = detached(inputs)
        observation = inputs["input"]
        validate_record("Observation", observation)
    except ApiError as error:
        code = error.error["code"]
        _reject(code if code in _MESSAGES else "invalid_command")
    tagged = observation["value"]
    if type(tagged) is not dict or set(tagged) != {"kind", "value"} or tagged["kind"] != kind:
        _reject("invalid_command")
    return tagged["value"]


def execute_encode(context, inputs):
    """Inspect one resolved Text observation; preview creates no occurrence."""
    return {"value": _tagged("json", text_to_scalars(_operand(inputs, "text")))}


def execute_decode(context, inputs):
    """Construct Text from a resolved JSON observation without dereferencing data."""
    return {"value": _tagged("text", scalars_to_text(_operand(inputs, "json")))}
