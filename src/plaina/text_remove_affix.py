"""Remove one exact literal prefix or suffix from bounded supplied Text."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["remove_prefix", "remove_suffix", "removal_definition",
           "execute_prefix", "execute_suffix"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_INVALID = "Text affix removal requires built-in strings and tagged Text inputs"


def _serialize(function, value):
    try:
        return function(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            code = "invalid_utf8"
        elif error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, "Text affix removal rejected: " + code) from None


def _remove(value, affix, operation):
    if type(value) is not str or type(affix) is not str:
        raise ApiError("invalid_command", _INVALID)
    request = {"input": {"kind": "text", "value": value},
               operation: {"kind": "text", "value": affix}}
    # Validate and detach both complete tagged operands before any matching.
    request = _serialize(decode_json, _serialize(encode_json, request))
    value, affix = request["input"]["value"], request[operation]["value"]
    if operation == "prefix":
        result = value[len(affix):] if value.startswith(affix) else value
    else:
        # An empty suffix must not turn a native [:-0] slice into empty Text.
        result = value[:-len(affix)] if affix and value.endswith(affix) else value
    _serialize(encode_json, {"kind": "text", "value": result})
    return result


def remove_prefix(value: str, prefix: str) -> str:
    """Remove one exact leading prefix; an empty or absent prefix is a no-op."""
    return _remove(value, prefix, "prefix")


def remove_suffix(value: str, suffix: str) -> str:
    """Remove one exact trailing suffix without normalization or coercion."""
    return _remove(value, suffix, "suffix")


def _inputs(inputs, operation):
    if type(inputs) is not dict or set(inputs) != {"input", operation}:
        raise ApiError("invalid_command", _INVALID)
    values = []
    for key in ("input", operation):
        observation = inputs[key]
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            raise ApiError("invalid_command", _INVALID)
        tagged = observation["value"]
        if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
                or type(tagged["kind"]) is not str or tagged["kind"] != "text"):
            raise ApiError("invalid_command", _INVALID)
        values.append(tagged["value"])
    return values


def execute_prefix(context, inputs):
    """Consume Runtime Observations; Runtime owns provenance and retention."""
    return {"value": {"kind": "text", "value": remove_prefix(*_inputs(inputs, "prefix"))}}


def execute_suffix(context, inputs):
    """Consume Runtime Observations for one literal trailing removal."""
    return {"value": {"kind": "text", "value": remove_suffix(*_inputs(inputs, "suffix"))}}


def removal_definition(code: dict, operation: str) -> dict:
    """Declare a stateless pure prefix/suffix leaf without resolving its Code."""
    if type(operation) is not str or operation not in ("prefix", "suffix"):
        raise ApiError("invalid_declaration", "Unknown text affix removal operation")
    code = detached(code)
    code["entrypoint"] = "execute_" + operation
    text_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    return detached({
        "ports": [
            {"id": key, "direction": "in", "mode": "value", "cardinality": "one",
             "type": text_type} for key in ("input", operation)
        ] + [
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": text_type}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})
