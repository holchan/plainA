"""Remove a common literal space/tab margin without changing line endings."""

import re

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, encode_json, encode_text

__all__ = ["dedent_text", "dedent_definition", "execute_dedent"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _serialize(function, value):
    try:
        return function(value, limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, "Text dedent rejected: " + code) from None


def dedent_text(value: str) -> str:
    """Remove the longest shared literal margin from nonblank CR/LF lines.

    Blank means empty or containing only ASCII spaces/tabs. Such lines neither
    determine the margin nor change. Tabs are literal characters, never columns.
    The tagged request and complete output map use the public bounded codec.
    """
    if type(value) is not str:
        raise ApiError("invalid_command", "Text dedent requires built-in text")
    _serialize(encode_text, value)
    _serialize(encode_json, {"input": {"kind": "text", "value": value}})
    lines = value.count("\r") + value.count("\n") - value.count("\r\n")
    if value and not value.endswith(("\r", "\n")):
        lines += 1
    if lines > 1024:
        raise ApiError("size_limit", "Text dedent rejected: size_limit")

    # Captured separators survive verbatim; splitlines() would also recognize
    # Unicode separators which are ordinary content in this operation.
    parts = re.split(r"(\r\n|\r|\n)", value)
    margin = None
    for line in parts[::2]:
        content = line.lstrip(" \t")
        if not content:
            continue
        prefix = line[:len(line) - len(content)]
        if margin is None:
            margin = prefix
        else:
            common = 0
            for left, right in zip(margin, prefix):
                if left != right:
                    break
                common += 1
            margin = margin[:common]
        if not margin:
            break
    if margin:
        for index in range(0, len(parts), 2):
            if parts[index].lstrip(" \t"):
                parts[index] = parts[index][len(margin):]
    result = "".join(parts)
    _serialize(encode_json, {"value": {"kind": "text", "value": result}})
    return result


def execute_dedent(context, inputs):
    """Consume complete Runtime observations; Runtime retains provenance."""
    _serialize(encode_json, inputs)
    if type(inputs) is not dict or set(inputs) != {"input"}:
        raise ApiError("invalid_command", "Text dedent requires input")
    observation = inputs["input"]
    if (type(observation) is not dict or set(observation) != {"value", "sources"}
            or type(observation["sources"]) is not list):
        raise ApiError("invalid_command", "Text dedent requires a Runtime observation")
    tagged = observation["value"]
    if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
            or type(tagged["kind"]) is not str or tagged["kind"] != "text"):
        raise ApiError("invalid_command", "Text dedent requires tagged Text")
    return {"value": {"kind": "text", "value": dedent_text(tagged["value"])}}


def dedent_definition(code: dict) -> dict:
    """Declare a detached ordinary pure leaf using retained module bytes."""
    _serialize(encode_json, code)
    if type(code) is not dict:
        raise ApiError("invalid_command", "Text dedent requires a Code object")
    code = detached(code)
    code["entrypoint"] = "execute_dedent"
    text = {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    return detached({
        "ports": [
            {"id": "input", "direction": "in", "mode": "value", "cardinality": "one",
             "type": text},
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": text}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})
