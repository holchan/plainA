"""Inspect and replace supplied protocol fields, counting bits MSB first."""

from plaina.api import ApiError, detached, validate_record
from plaina.hex_nodes import hex_definition
from plaina.math_nodes import math_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["extract_field", "replace_field", "field_definition",
           "execute_extract", "execute_replace"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_MESSAGE = "Octet field request rejected"
_JSON = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
         "properties": {"kind": {"const": "json"}, "value": {}}}


def _reject(code):
    raise ApiError(code, _MESSAGE) from None


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        code = ("size_limit" if error.code in {
            "byte_limit", "depth_limit", "value_limit", "number_limit"} else
            "invalid_utf8" if error.code in {"invalid_unicode", "invalid_utf8"} else
            "invalid_command")
        _reject(code)


def _tag(value):
    return {"kind": "json", "value": value}


def _selection(octets, offset, width):
    # Inspect every octet, including unselected suffixes, before selecting bits.
    if type(octets) is not list:
        _reject("invalid_command")
    for octet in octets:
        if type(octet) is not int or not 0 <= octet <= 255:
            _reject("invalid_command")
    if len(octets) > 16384:
        _reject("size_limit")
    if (type(offset) is not int or offset < 0 or type(width) is not int
            or not 1 <= width <= 256 or offset + width > len(octets) * 8):
        _reject("invalid_selection")


def _result(request, operation, wrapped):
    octets, offset, width = (request[name]["value"] for name in ("input", "offset", "width"))
    _selection(octets, offset, width)
    if operation == "extract":
        result = 0
        for bit in range(offset, offset + width):
            result = (result << 1) | ((octets[bit // 8] >> (7 - bit % 8)) & 1)
    else:
        value = request["replacement"]["value"]
        if type(value) is not int or not 0 <= value < 1 << width:
            _reject("invalid_selection")
        # At most 33 affected octets, even in a maximum-sized supplied packet.
        edits = {}
        for index in range(offset // 8, (offset + width - 1) // 8 + 1):
            start, end = max(offset, index * 8), min(offset + width, index * 8 + 8)
            mask = (1 << (end - start)) - 1
            shift = index * 8 + 8 - end
            bits = (value >> (offset + width - end)) & mask
            edits[index] = (octets[index] & ~(mask << shift)) | (bits << shift)
        # Preflight exact compact tagged output bytes before allocating the list.
        # The octet cap also guarantees output depth and value counts fit Limits.
        empty = {"value": _tag([])} if wrapped else _tag([])
        size = len(encode_json(empty, limits=_LIMITS)) + len(octets) - 1
        size += sum(len(str(edits.get(index, octet))) for index, octet in enumerate(octets))
        if size > _LIMITS.max_bytes:
            _reject("size_limit")
        result = [edits.get(index, octet) for index, octet in enumerate(octets)]
    output = {"value": _tag(result)} if wrapped else _tag(result)
    return _copy(output)


def extract_field(octets, offset, width):
    """Extract an unsigned 1..256-bit field; offset zero is octet zero's MSB.

    Callers must not mutate supplied containers during validation.
    """
    request = _copy({"input": _tag(octets), "offset": _tag(offset), "width": _tag(width)})
    return _result(request, "extract", False)["value"]


def replace_field(octets, offset, width, value):
    """Return detached octets with only the selected bits replaced, MSB first."""
    request = _copy({"input": _tag(octets), "offset": _tag(offset), "width": _tag(width),
                     "replacement": _tag(value)})
    return _result(request, "replace", False)["value"]


def field_definition(code, operation):
    """Declare an ordinary pure leaf without reading or executing its source."""
    if type(operation) is not str or operation not in {"extract", "replace"}:
        _reject("invalid_declaration")
    try:
        code = detached(code)
        validate_record("Code", code, "invalid_declaration")
    except ApiError:
        _reject("invalid_declaration")
    octets = hex_definition(code, "encode")["ports"][0]["type"]
    number = math_definition(code, "add")["ports"][-1]["type"]
    code["entrypoint"] = "execute_" + operation
    inputs = [("input", octets), ("offset", _JSON), ("width", _JSON)]
    if operation == "replace":
        inputs.append(("replacement", number))
    return detached({
        "ports": [{"id": name, "direction": "in", "type": schema,
                   "cardinality": "one", "mode": "value"} for name, schema in inputs] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": number if operation == "extract" else octets,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def _execute(inputs, operation):
    request = _copy(inputs)
    names = {"input", "offset", "width"} | ({"replacement"} if operation == "replace" else set())
    if type(request) is not dict or set(request) != names:
        _reject("invalid_command")
    for observation in request.values():
        try:
            validate_record("Observation", observation)
        except ApiError:
            _reject("invalid_command")
        if observation["value"]["kind"] != "json":
            _reject("invalid_command")
    return _result({name: observation["value"] for name, observation in request.items()},
                   operation, True)


def execute_extract(context, inputs):
    """Runtime ABI; consume complete Observations without creating sources."""
    return _execute(inputs, "extract")


def execute_replace(context, inputs):
    """Runtime ABI; Runtime owns explicit occurrences and retained provenance."""
    return _execute(inputs, "replace")
