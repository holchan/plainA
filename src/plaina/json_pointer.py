"""Bounded RFC 6901 conversion, document-aware Select paths and checklists."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["encode_pointer", "decode_pointer", "pointer_definition",
           "execute_encode", "execute_decode", "path_definition", "execute_path",
           "checklist_definition", "execute_checklist"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_JSON = {"type": "object", "required": ["kind", "value"],
         "additionalProperties": False,
         "properties": {"kind": {"const": "json"}, "value": {}}}
_TEXT = {"type": "object", "required": ["kind", "value"],
         "additionalProperties": False,
         "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
_PATH = {**_JSON, "properties": {"kind": {"const": "json"}, "value": {
    "type": "array", "items": {"oneOf": [{"type": "string"}, {"type": "integer", "minimum": 0}]}}}}


def _refuse(code="invalid_command"):
    raise ApiError(code, "JSON Pointer conversion rejected: " + code) from None


def _copy(value):
    """Validate and detach the entire request or tagged output before use."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            _refuse("invalid_utf8")
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            _refuse("size_limit")
        _refuse()


def encode_pointer(tokens):
    """Encode up to 32 literal strings; an empty list denotes the root pointer."""
    tokens = _copy({"input": {"kind": "json", "value": tokens}})["input"]["value"]
    if type(tokens) is not list or any(type(token) is not str for token in tokens):
        _refuse()
    if len(tokens) > 32:
        _refuse("size_limit")
    text = "".join("/" + token.replace("~", "~0").replace("/", "~1") for token in tokens)
    return _copy({"kind": "text", "value": text})["value"]


def decode_pointer(text):
    """Decode string-form escapes once, retaining numeric spellings as strings."""
    text = _copy({"input": {"kind": "text", "value": text}})["input"]["value"]
    if type(text) is not str or (text and not text.startswith("/")):
        _refuse()
    if text.count("/") > 32:
        _refuse("size_limit")
    tokens = [] if text == "" else text[1:].split("/")
    for token in tokens:
        index = 0
        while index < len(token):
            if token[index] == "~":
                if index + 1 == len(token) or token[index + 1] not in "01":
                    _refuse()
                index += 1
            index += 1
    result = [token.replace("~1", "/").replace("~0", "~") for token in tokens]
    return _copy({"kind": "json", "value": result})["value"]


def pointer_definition(code, operation):
    """Declare an ordinary pure leaf using a retained capture of this module."""
    if type(operation) is not str or operation not in ("encode", "decode"):
        raise ApiError("invalid_declaration", "Unsupported JSON Pointer conversion")
    input_type, output_type = (_JSON, _TEXT) if operation == "encode" else (_TEXT, _JSON)
    return _definition(code, "execute_" + operation, {"input": input_type}, output_type)


def path_definition(code):
    """Declare a pure resolver whose value connects directly to Select.path."""
    return _definition(code, "execute_path", {"document": _JSON, "pointer": _TEXT}, _PATH)


def checklist_definition(code):
    """Declare a pure presence check whose records connect to Projection.input."""
    return _definition(code, "execute_checklist", {"document": _JSON, "pointers": _JSON}, _JSON)


def _definition(code, entrypoint, inputs, output_type):
    code = detached(code)
    code["entrypoint"] = entrypoint
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"} for name, schema in inputs.items()] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": output_type,
             "cardinality": "one", "mode": "value"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def _operands(inputs, kinds):
    if type(inputs) is not dict or set(inputs) != set(kinds):
        _refuse()
    for observation in inputs.values():
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            _refuse()
    operands = _copy({name: inputs[name]["value"] for name in kinds})
    for name, tagged in operands.items():
        if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
                or type(tagged["kind"]) is not str or tagged["kind"] != kinds[name]):
            _refuse()
    return {name: tagged["value"] for name, tagged in operands.items()}


def _input(inputs, kind):
    return _operands(inputs, {"input": kind})["input"]


def execute_encode(context, inputs):
    """Consume resolved token data; Runtime owns occurrences and provenance."""
    return {"value": {"kind": "text", "value": encode_pointer(_input(inputs, "json"))}}


def execute_decode(context, inputs):
    """Consume supplied Text without dereferencing or interpreting any token."""
    return {"value": {"kind": "json", "value": decode_pointer(_input(inputs, "text"))}}


def _resolve(document, pointer):
    """Return a typed path or None for a well-formed but unresolved pointer."""
    current = document
    path = []
    for token in decode_pointer(pointer):
        if type(current) is dict and token in current:
            segment = token
        elif type(current) is list:
            if (len(token) > len(str(len(current))) or not token.isascii() or not token.isdecimal()
                    or (len(token) > 1 and token.startswith("0"))):
                return None
            segment = int(token)
            if segment >= len(current):
                return None
        else:
            return None
        path.append(segment)
        current = current[segment]
    return path


def execute_path(context, inputs):
    """Verify every segment against the supplied document, without reading a URI."""
    operands = _operands(inputs, {"document": "json", "pointer": "text"})
    path = _resolve(operands["document"], operands["pointer"])
    if path is None:
        _refuse("invalid_selection")
    return {"value": _copy({"kind": "json", "value": path})}


def execute_checklist(context, inputs):
    """Report each requested address in order, including roots and repetitions."""
    operands = _operands(inputs, {"document": "json", "pointers": "json"})
    pointers = operands["pointers"]
    if type(pointers) is not list:
        _refuse()
    if len(pointers) > 128:
        _refuse("size_limit")
    records = []
    for pointer in pointers:
        path = _resolve(operands["document"], pointer)
        records.append({"pointer": pointer, "present": path is not None, "path": path})
    return {"value": _copy({"kind": "json", "value": records})}
