"""Bounded first/last literal partitioning of supplied Text, without I/O."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import (
    Limits, SerializationError, decode_json, encode_json, encode_text,
)

__all__ = ["partition_text", "partition_definition", "execute_first", "execute_last"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _codec(function, value, limits=_LIMITS):
    try:
        return function(value, limits=limits)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            code, message = "invalid_utf8", "Text partition requires strict Unicode"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code, message = "size_limit", "Text partition exceeds serialization limits"
        else:
            code, message = "invalid_command", "Text partition requires built-in Text operands"
        raise ApiError(code, message) from None


def _bounded(value, limits=_LIMITS):
    return _codec(decode_json, _codec(encode_json, value, limits), limits)


def _partition(value, separator, side):
    if type(side) is not str or side not in {"first", "last"}:
        raise ApiError("invalid_command", "Text partition side must be first or last")
    if type(value) is not str or type(separator) is not str:
        raise ApiError("invalid_command", "Text partition requires built-in Text operands")
    for operand in (value, separator):
        _codec(encode_text, operand)
    request = _bounded({"input": {"kind": "text", "value": value},
                        "separator": {"kind": "text", "value": separator}})
    value, separator = request["input"]["value"], request["separator"]["value"]
    if not separator:
        raise ApiError("invalid_command", "Text partition requires a nonempty separator")
    before, match, after = (value.partition(separator) if side == "first"
                            else value.rpartition(separator))
    return _bounded({
        "before": {"kind": "text", "value": before},
        "match": {"kind": "text", "value": match},
        "after": {"kind": "text", "value": after},
        "found": {"kind": "json", "value": bool(match)},
    })


def partition_text(value: str, separator: str, *, side: str = "first") -> dict[str, str | bool]:
    """Return before/match/after/found at one first or last literal start.

    An absent first match leaves the input in before; an absent last match
    leaves it in after. Validate and detach the complete tagged request and
    output mapping within 64 KiB each before returning any result.
    """
    return {key: tagged["value"] for key, tagged in _partition(value, separator, side).items()}


def _execute(inputs, side):
    # Observations retain the host's ordinary budgets and provenance validation;
    # only the combined operand/result maps use this leaf's smaller budgets.
    inputs = _bounded(inputs, Limits())
    if type(inputs) is not dict or set(inputs) != {"input", "separator"}:
        raise ApiError("invalid_command", "Text partition requires input and separator Observations")
    for observation in inputs.values():
        validate_record("Observation", observation)
        if observation["value"]["kind"] != "text":
            raise ApiError("invalid_command", "Text partition requires Text Observations")
    return _partition(inputs["input"]["value"]["value"],
                      inputs["separator"]["value"]["value"], side)


def execute_first(context, inputs):
    """Consume resolved Observations; Runtime owns execution and retention."""
    return _execute(inputs, "first")


def execute_last(context, inputs):
    """Retain one last literal boundary through the ordinary leaf ABI."""
    return _execute(inputs, "last")


def partition_definition(code: dict, operation: str) -> dict:
    """Declare a stateless pure first/last leaf using validated retained Code."""
    if type(operation) is not str or operation not in {"first", "last"}:
        raise ApiError("invalid_declaration", "Unknown Text partition operation")
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_" + operation

    def tagged(kind, payload):
        return {"type": "object", "required": ["kind", "value"],
                "additionalProperties": False,
                "properties": {"kind": {"const": kind}, "value": {"type": payload}}}

    text = tagged("text", "string")
    return detached({
        "ports": [
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            *[{"id": name, "direction": direction, "mode": "value",
               "cardinality": "one", "type": text}
              for name, direction in (("input", "in"), ("separator", "in"),
                                      ("before", "out"), ("match", "out"), ("after", "out"))],
            {"id": "found", "direction": "out", "mode": "value",
             "cardinality": "one", "type": tagged("json", "boolean")},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })
