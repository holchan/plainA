"""Explicit, bounded Unicode case mapping for supplied Text."""

from plaina.api import ApiError, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["case_text", "case_definition", "execute_lower", "execute_upper",
           "execute_casefold"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _detach(value):
    """Validate the entire boundary before inspecting or transforming any part."""
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, "Unicode case request rejected: " + code) from None


def _operation(operation):
    if type(operation) is not str or operation not in {"lower", "upper", "casefold"}:
        raise ApiError("invalid_selection", "Select lower, upper or casefold")
    return operation


def _mapped(value, operation):
    operation = _operation(operation)
    if type(value) is not str:
        raise ApiError("invalid_command", "Unicode case requires supplied Text")
    result = {"lower": str.lower, "upper": str.upper,
              "casefold": str.casefold}[operation](value)
    # Expansion and JSON escaping can exceed the budget even when input fits.
    return _detach({"value": {"kind": "text", "value": result}})


def case_text(value: str, operation: str) -> str:
    """Map a built-in string using exactly lower, upper or casefold.

    Use standard-library Unicode semantics, without locale, normalization,
    trimming, regex interpretation or coercion. Both the complete request and
    tagged output port map must fit the public serialization limits.
    """
    request = _detach({"value": value, "operation": operation})
    return _mapped(request["value"], request["operation"])["value"]["value"]


def case_definition(code: dict, operation: str) -> dict:
    """Return a detached pure leaf; explicit publication verifies retained code."""
    request = _detach({"code": code, "operation": operation})
    operation = _operation(request["operation"])
    code = request["code"]
    if type(code) is not dict:
        raise ApiError("invalid_command", "Unicode case requires a Code record")
    validate_record("Code", code)
    code["entrypoint"] = "execute_" + operation
    text = {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    return _detach({
        "ports": [
            {"id": "input", "direction": "in", "mode": "value",
             "cardinality": "one", "type": text},
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": text}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def _execute(inputs, operation):
    request = _detach({"inputs": inputs, "operation": operation})
    inputs = request["inputs"]
    if type(inputs) is not dict or set(inputs) != {"input"}:
        raise ApiError("invalid_command", "Unicode case requires one Text observation")
    observation = inputs["input"]
    validate_record("Observation", observation)
    tagged = observation["value"]
    if tagged["kind"] != "text":
        raise ApiError("invalid_command", "Unicode case requires supplied Text")
    return _mapped(tagged["value"], request["operation"])


def execute_lower(context, inputs):
    """Map resolved Text to lower case; Runtime owns retained observations."""
    return _execute(inputs, "lower")


def execute_upper(context, inputs):
    """Map resolved Text to upper case; Runtime owns retained observations."""
    return _execute(inputs, "upper")


def execute_casefold(context, inputs):
    """Casefold resolved Text; Runtime owns retained observations."""
    return _execute(inputs, "casefold")
