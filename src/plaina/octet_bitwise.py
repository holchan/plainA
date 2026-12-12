"""Pairwise bitwise calculations on supplied octets, without I/O or encoding."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["combine_octets", "bitwise_definition", "execute_and", "execute_or", "execute_xor"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_MESSAGE = "Octet combination rejected"
_OCTETS = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
           "properties": {"kind": {"const": "json"}, "value": {
               "type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 255}}}}


def _reject(code):
    raise ApiError(code, _MESSAGE)


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        elif error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        else:
            code = "invalid_command"
        _reject(code)


def _operands(left, right):
    # Check both complete arrays before count/length selection or bitwise work.
    for value in (left, right):
        if type(value) is not list:
            _reject("invalid_command")
        for item in value:
            if type(item) is not int or not 0 <= item <= 255:
                _reject("invalid_command")
    if len(left) > 16384 or len(right) > 16384:
        _reject("size_limit")


def combine_octets(left, right, operation):
    """Return detached AND/OR/XOR octets for equally sized built-in lists.

    Callers must not mutate operands during validation. No padding, repetition,
    text interpretation or cryptographic guarantee is supplied.
    """
    supplied = _copy({"left": {"kind": "json", "value": left},
                      "right": {"kind": "json", "value": right}, "operation": operation})
    left, right = supplied["left"]["value"], supplied["right"]["value"]
    _operands(left, right)
    operation = supplied["operation"]
    if type(operation) is not str or operation not in {"and", "or", "xor"}:
        _reject("invalid_selection")
    if len(left) != len(right):
        _reject("invalid_selection")
    if operation == "and":
        result = [a & b for a, b in zip(left, right)]
    elif operation == "or":
        result = [a | b for a, b in zip(left, right)]
    else:
        result = [a ^ b for a, b in zip(left, right)]
    return _copy({"kind": "json", "value": result})["value"]


def bitwise_definition(code, operation):
    """Declare an ordinary pure leaf with a fixed operation and wired operands."""
    if type(operation) is not str or operation not in {"and", "or", "xor"}:
        raise ApiError("invalid_declaration", "Unsupported octet operation")
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_" + operation
    return detached({
        "ports": [
            *[{"id": name, "direction": "in", "type": _OCTETS,
               "cardinality": "one", "mode": "value"} for name in ("left", "right")],
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": _OCTETS,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def _execute(inputs, operation):
    request = _copy(inputs)
    if type(request) is not dict or set(request) != {"left", "right"}:
        _reject("invalid_command")
    for observation in request.values():
        try:
            validate_record("Observation", observation)
        except ApiError:
            _reject("invalid_command")
        if observation["value"]["kind"] != "json":
            _reject("invalid_command")
    result = combine_octets(request["left"]["value"]["value"],
                            request["right"]["value"]["value"], operation)
    return _copy({"value": {"kind": "json", "value": result}})


def execute_and(context, inputs):
    """Ordinary leaf ABI; Runtime owns admission, sources and retained results."""
    return _execute(inputs, "and")


def execute_or(context, inputs):
    """Combine resolved octets with OR without activating connected consumers."""
    return _execute(inputs, "or")


def execute_xor(context, inputs):
    """Combine resolved octets with XOR, with no cryptographic-security claim."""
    return _execute(inputs, "xor")
