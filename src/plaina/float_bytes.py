"""Finite IEEE-754 protocol fields with explicit width and byte order."""

import math
import struct

from plaina.api import ApiError, detached, validate_record
from plaina.hex_nodes import hex_definition
from plaina.math_nodes import math_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["encode_float", "decode_float", "float_definition", "execute_encode", "execute_decode"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "Float conversion rejected"


def _reject(code):
    raise ApiError(code, _MESSAGE)


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        code = ("size_limit" if error.code in {
            "byte_limit", "depth_limit", "value_limit", "number_limit"} else "invalid_command")
        raise ApiError(code, _MESSAGE) from None


def _format(width, byte_order):
    if type(width) is not int or width not in (32, 64):
        _reject("invalid_selection")
    if type(byte_order) is not str or byte_order not in ("big", "little"):
        _reject("invalid_selection")
    return (">" if byte_order == "big" else "<") + ("f" if width == 32 else "d")


def _operand(value, width, operation):
    if operation == "encode":
        if type(value) is not float or not math.isfinite(value):
            _reject("invalid_command")
    else:
        if type(value) is not list:
            _reject("invalid_command")
        # Inspect every original member before bytes() can coerce it.
        for item in value:
            if type(item) is not int or not 0 <= item <= 255:
                _reject("invalid_command")
        if len(value) != width // 8:
            _reject("invalid_command")


def _tag(value):
    return {"kind": "json", "value": value}


def _convert(value, width, byte_order, operation):
    wire_format = _format(width, byte_order)
    try:
        if operation == "encode":
            result = list(struct.pack(wire_format, value))
        else:
            result = struct.unpack(wire_format, bytes(value))[0]
            if not math.isfinite(result):
                _reject("invalid_result")
    except (OverflowError, struct.error):
        raise ApiError("invalid_result", _MESSAGE) from None
    return _copy(_tag(result))["value"]


def _helper(value, width, byte_order, operation):
    _format(width, byte_order)
    _operand(value, width, operation)
    request = _copy({"input": _tag(value), "width": _tag(width), "byte_order": _tag(byte_order)})
    return _convert(request["input"]["value"], request["width"]["value"],
                    request["byte_order"]["value"], operation)


def encode_float(value, *, width, byte_order):
    """Encode a built-in finite float as exactly four or eight detached octets.

    Binary32 rounds to nearest, ties to even; underflow may produce signed zero.
    Callers must not mutate inputs during validation.
    """
    return _helper(value, width, byte_order, "encode")


def decode_float(octets, *, width, byte_order):
    """Decode one exact-width built-in octet list, refusing NaN and infinity."""
    return _helper(octets, width, byte_order, "decode")


def float_definition(code, operation):
    """Declare a pure retained Python leaf without reading or executing source."""
    if type(operation) is not str or operation not in ("encode", "decode"):
        _reject("invalid_declaration")
    try:
        code = detached(code)
        validate_record("Code", code, "invalid_declaration")
    except ApiError:
        raise ApiError("invalid_declaration", _MESSAGE) from None
    # Reuse public declarations so ordinary existing consumers connect directly.
    octets = hex_definition(code, "encode")["ports"][0]["type"]
    number = math_definition(code, "add")["ports"][-1]["type"]
    incoming, outgoing = (number, octets) if operation == "encode" else (octets, number)
    generic = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
               "properties": {"kind": {"const": "json"}, "value": {}}}
    code["entrypoint"] = "execute_" + operation
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for name, schema in (("input", incoming), ("width", generic), ("byte_order", generic))
        ] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": outgoing,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def _execute(inputs, operation):
    if type(inputs) is not dict or set(inputs) != {"input", "width", "byte_order"}:
        _reject("invalid_command")
    for observation in inputs.values():
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            _reject("invalid_command")
        value = observation["value"]
        if (type(value) is not dict or set(value) != {"kind", "value"}
                or type(value["kind"]) is not str or value["kind"] != "json"):
            _reject("invalid_command")
    width, byte_order = (inputs[name]["value"]["value"] for name in ("width", "byte_order"))
    _format(width, byte_order)
    _operand(inputs["input"]["value"]["value"], width, operation)
    # Include every original source and envelope before discarding any metadata.
    request = _copy(inputs)
    try:
        for observation in request.values():
            validate_record("Observation", observation)
    except ApiError:
        raise ApiError("invalid_command", _MESSAGE) from None
    result = _convert(request["input"]["value"]["value"], request["width"]["value"]["value"],
                      request["byte_order"]["value"]["value"], operation)
    return _copy({"value": _tag(result)})


def execute_encode(context, inputs):
    """Ordinary retained ABI; Runtime owns activation and original observations."""
    return _execute(inputs, "encode")


def execute_decode(context, inputs):
    """Decode supplied bytes without I/O, capture creation or downstream effects."""
    return _execute(inputs, "decode")
