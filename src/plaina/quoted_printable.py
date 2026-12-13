"""Exact supplied-body quoted-printable octets through ordinary pure nodes."""

from plaina.api import ApiError, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["encode_quoted_printable", "decode_quoted_printable",
           "quoted_printable_definition", "execute_encode", "execute_decode"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_RAW_LIMIT = 16384
_HEX = frozenset("0123456789abcdefABCDEF")
_TEXT = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
         "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
_OCTETS = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
           "properties": {"kind": {"const": "json"}, "value": {
               "type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 255}}}}


def _reject(code):
    raise ApiError(code, "Quoted-printable body rejected") from None


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            _reject("size_limit")
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            _reject("invalid_utf8")
        _reject("invalid_command")


def _raw_count(count):
    if count > _RAW_LIMIT:
        _reject("size_limit")


def _output(kind, value):
    # Bound the complete output map, including the port name and tagged Value.
    return _copy({"value": {"kind": kind, "value": value}})


def encode_quoted_printable(octets):
    """Encode built-in integer octets without inventing a terminal newline.

    Callers own their input and must not mutate it during validation.
    """
    octets = _copy({"octets": octets})["octets"]
    if type(octets) is not list:
        _reject("invalid_command")
    for item in octets:
        if type(item) is not int or not 0 <= item <= 255:
            _reject("invalid_command")
    _raw_count(len(octets))
    tokens = [chr(item) if 33 <= item <= 126 and item != 61 else f"={item:02X}"
              for item in octets]
    parts, column = [], 0
    for index, token in enumerate(tokens):
        # A nonfinal line reserves one column for its soft-break equals sign.
        capacity = 76 if index == len(tokens) - 1 else 75
        if column + len(token) > capacity:
            parts.append("=\r\n")
            column = 0
        parts.append(token)
        column += len(token)
    return _output("text", "".join(parts))["value"]["value"]


def decode_quoted_printable(text):
    """Validate the complete body grammar before decoding any octets.

    Accept literal CRLF and soft =CRLF; underscores remain literal octets.
    No MIME headers, charset interpretation or permissive fallback is used.
    """
    text = _copy({"text": text})["text"]
    if type(text) is not str or not text.isascii():
        _reject("invalid_command")
    lines = text.split("\r\n")
    count = 0
    for number, line in enumerate(lines):
        if len(line) > 76 or line.endswith((" ", "\t")):
            _reject("invalid_command")
        index = 0
        soft = False
        while index < len(line):
            character = line[index]
            if character == "=":
                if index == len(line) - 1 and number < len(lines) - 1:
                    soft = True
                    index += 1
                    continue
                if (index + 2 >= len(line) or line[index + 1] not in _HEX
                        or line[index + 2] not in _HEX):
                    _reject("invalid_command")
                index += 3
            elif character in " \t" or 33 <= ord(character) <= 126:
                index += 1
            else:
                _reject("invalid_command")
            count += 1
        if number < len(lines) - 1 and not soft:
            count += 2
    _raw_count(count)
    result, index = [], 0
    while index < len(text):
        if text[index:index + 3] == "=\r\n":
            index += 3
        elif text[index] == "=":
            result.append(int(text[index + 1:index + 3], 16))
            index += 3
        else:
            result.append(ord(text[index]))
            index += 1
    return _output("json", result)["value"]["value"]


def quoted_printable_definition(code, operation):
    """Declare a detached pure leaf; Runtime owns source/artifact validation."""
    if type(operation) is not str or operation not in {"encode", "decode"}:
        raise ApiError("invalid_declaration", "Unsupported quoted-printable operation")
    code = _copy(code)
    try:
        validate_record("Code", code, "invalid_declaration")
    except ApiError:
        raise ApiError("invalid_declaration", "Invalid quoted-printable Code record") from None
    code["entrypoint"] = "execute_" + operation
    incoming, outgoing = (_OCTETS, _TEXT) if operation == "encode" else (_TEXT, _OCTETS)
    return _copy({
        "ports": [
            {"id": "input", "direction": "in", "type": incoming,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": outgoing,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def _execute(inputs, operation, incoming, outgoing):
    request = _copy(inputs)
    if type(request) is not dict or set(request) != {"input"}:
        _reject("invalid_command")
    observation = request["input"]
    try:
        validate_record("Observation", observation, "invalid_command")
    except ApiError:
        _reject("invalid_command")
    if observation["value"]["kind"] != incoming:
        _reject("invalid_command")
    for source in observation["sources"]:
        if "sha256" in source and len(source["sha256"]) != 64:
            _reject("invalid_command")
        selection = source.get("selection")
        if selection is not None:
            start, end = selection["start"], selection["end"]
            if type(start) is not int or type(end) is not int or not 0 <= start <= end:
                _reject("invalid_command")
    return _output(outgoing, operation(observation["value"]["value"]))


def execute_encode(context, inputs):
    """Encode resolved octets; only explicit Runtime Run retains an occurrence."""
    return _execute(inputs, encode_quoted_printable, "json", "text")


def execute_decode(context, inputs):
    """Decode resolved Text while Runtime retains the original provenance."""
    return _execute(inputs, decode_quoted_printable, "text", "json")
