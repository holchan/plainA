"""A bounded contiguous replacement span between two supplied Text revisions."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, encode_json

__all__ = ["change_span", "change_span_definition", "execute_change_span"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _refuse(code="invalid_command"):
    messages = {
        "invalid_command": "Text change span requires two built-in Text values",
        "invalid_utf8": "Text change span requires strict Unicode",
        "size_limit": "Text change span exceeds resource limits",
    }
    raise ApiError(code, messages[code]) from None


def _validate(value):
    try:
        encode_json(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in ("invalid_unicode", "invalid_utf8"):
            _refuse("invalid_utf8")
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            _refuse("size_limit")
        _refuse()


def change_span(before: str, after: str) -> dict:
    """Return the single exact replacement after prefix-first code-point scanning.

    Validate both complete tagged inputs before comparing, including equal text.
    The common suffix cannot overlap the longest common prefix in either input.
    No normalization, grapheme adjustment, multi-hunk diff or patch is performed.
    """
    if type(before) is not str or type(after) is not str:
        _refuse()
    _validate({"before": {"kind": "text", "value": before},
               "after": {"kind": "text", "value": after}})
    start = 0
    common_length = min(len(before), len(after))
    while start < common_length and before[start] == after[start]:
        start += 1
    suffix = 0
    # The remaining shorter side bounds the suffix in both revisions.
    while (suffix < common_length - start
           and before[len(before) - suffix - 1] == after[len(after) - suffix - 1]):
        suffix += 1
    before_end = len(before) - suffix
    after_end = len(after) - suffix
    result = {"start": start, "delete_count": before_end - start,
              "removed": before[start:before_end], "inserted": after[start:after_end]}
    _validate({"kind": "json", "value": result})
    return result


def change_span_definition(code):
    """Declare a pure leaf; explicit Runtime publication verifies retained Code."""
    code = detached(code)
    code["entrypoint"] = "execute_change_span"

    def tagged(kind, payload):
        return {"type": "object", "required": ["kind", "value"],
                "additionalProperties": False,
                "properties": {"kind": {"const": kind}, "value": payload}}

    return {
        "ports": [
            {"id": key, "direction": direction, "mode": "value",
             "cardinality": "one", "type": tagged(kind, payload)}
            for key, direction, kind, payload in (
                ("before", "in", "text", {"type": "string"}),
                ("after", "in", "text", {"type": "string"}),
                ("value", "out", "json", {}))
        ] + [{"id": "run", "direction": "in", "mode": "action",
              "cardinality": "one", "type": {"type": "null"}}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    }


def execute_change_span(context, inputs):
    """Consume ordinary Observations; Runtime owns sources and retained evidence."""
    if type(inputs) is not dict or set(inputs) != {"before", "after"}:
        _refuse()
    values = {}
    for key in ("before", "after"):
        observation = inputs[key]
        try:
            validate_record("Observation", observation)
        except ApiError as error:
            code = error.error["code"]
            _refuse(code if code in ("invalid_utf8", "size_limit") else "invalid_command")
        value = observation["value"]
        if value["kind"] != "text":
            _refuse()
        values[key] = value["value"]
    return {"value": {"kind": "json", "value": change_span(values["before"], values["after"])}}
