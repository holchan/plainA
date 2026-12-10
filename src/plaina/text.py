"""Pure text leaves; no state, execution, file access, or implicit conversion."""

from collections.abc import Mapping, Sequence
import re
from string import Template

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, encode_json, encode_text

__all__ = ["text", "join", "template", "split_text", "split_definition", "execute_split"]


def split_text(value: str, separator: str) -> list[str]:
    """Split exact literal delimiters, preserving every ordered empty field.

    Each built-in string is limited to 65536 UTF-8 bytes. The result has at
    most 1024 fields and 65536 compact strict JSON bytes. Nothing is coerced.
    """
    limits = Limits(max_bytes=65536)
    try:
        # Validate both complete arguments before any transformation, including
        # a delimiter that does not occur in the input.
        encode_text(value, limits=limits)
        encode_text(separator, limits=limits)
        if not separator:
            raise ApiError("invalid_command", "Split requires a nonempty literal separator")
        # One extra field detects overflow without allocating all possible parts.
        result = value.split(separator, 1024)
        if len(result) > 1024:
            raise ApiError("size_limit", "Split exceeds its part limit")
        encode_json(result, limits=limits)
    except SerializationError as error:
        code = "size_limit" if error.code == "byte_limit" else "invalid_command"
        raise ApiError(code, "Split exceeds its byte limit" if code == "size_limit"
                       else "Split requires Unicode scalar built-in strings") from None
    return result


def split_definition(code):
    """Declare a pure ordinary leaf from a retained capture of this module."""
    code = detached(code)
    code["entrypoint"] = "execute_split"
    text_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    json_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": key, "direction": "in", "mode": "value", "cardinality": "one",
             "type": text_type} for key in ("input", "separator")
        ] + [
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": json_type}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_split(context, inputs):
    """Transform resolved observations through the ordinary Runtime leaf ABI."""
    return {"value": {"kind": "json", "value": split_text(
        inputs["input"]["value"]["value"], inputs["separator"]["value"]["value"])}}


def text(value: str = "") -> str:
    """Return the exact string supplied, without copying or normalizing it."""
    if not isinstance(value, str):
        raise TypeError("value must be a string")
    return value


def join(parts: Sequence[str], separator: str = "") -> str:
    """Join an ordered sequence, preserving duplicates and empty elements.

    Bare strings/bytes, unordered containers and one-shot iterators are rejected.
    The caller owns the sequence and must not mutate it during the call.
    """
    if isinstance(parts, (str, bytes, bytearray)) or not isinstance(parts, Sequence):
        raise TypeError("parts must be an ordered sequence of strings")
    if not isinstance(separator, str):
        raise TypeError("separator must be a string")
    for index, part in enumerate(parts):
        if not isinstance(part, str):
            raise TypeError(f"parts[{index}] must be a string")
    return separator.join(parts)


def template(pattern: str, values: Mapping[str, str]) -> str:
    """Substitute $name or ${name} once; $$ inserts a literal dollar.

    Names are ASCII identifiers, case sensitive. All supplied values must be
    strings, including unused ones. Missing names or malformed placeholders raise
    ValueError. Replacement text is never interpreted as another template.
    Substitution uses only enumerated, validated items, never mapping fallbacks.
    """
    if not isinstance(pattern, str):
        raise TypeError("pattern must be a string")
    if not isinstance(values, Mapping):
        raise TypeError("values must be a mapping of names to strings")
    validated = {}
    for name, value in values.items():
        if not isinstance(name, str):
            raise TypeError("template names must be strings")
        if re.fullmatch(r"[a-z_][a-z0-9_]*", name, re.IGNORECASE | re.ASCII) is None:
            raise ValueError("template names must be ASCII identifiers")
        if not isinstance(value, str):
            raise TypeError("template values must be strings")
        validated[name] = value
    compiled = Template(pattern)
    if not compiled.is_valid():
        raise ValueError("pattern contains an invalid placeholder; use $$ for a dollar")
    try:
        return compiled.substitute(validated)
    except KeyError:
        raise ValueError("pattern refers to a missing template value") from None
