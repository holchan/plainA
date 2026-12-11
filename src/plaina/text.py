"""Pure text leaves; no state, execution, file access, or implicit conversion."""

from collections.abc import Mapping, Sequence
import re
from string import Template

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, encode_json, encode_text

__all__ = ["text", "join", "template", "split_text", "split_definition", "execute_split"]

_SPLIT_LIMITS = Limits(max_bytes=65536)
_SPLIT_PARTS = 1024


def split_text(value: str, separator: str) -> list[str]:
    """Split scalar text on a nonempty literal delimiter, preserving empty fields.

    Each argument and the compact JSON result may occupy at most 65536 UTF-8
    bytes. At most 1024 fields are returned; excess input is never truncated.
    """
    try:
        # Validate both arguments before any transformation, including a delimiter
        # which will not match. These codecs reject subclasses and surrogates.
        encode_text(value, limits=_SPLIT_LIMITS)
        encode_text(separator, limits=_SPLIT_LIMITS)
        if not separator:
            raise ApiError("invalid_command", "Split requires a nonempty separator")
        # One extra field proves overflow without allocating every possible part.
        result = value.split(separator, _SPLIT_PARTS)
        if len(result) > _SPLIT_PARTS:
            raise ApiError("size_limit", "Split exceeds the part limit")
        encode_json(result, limits=_SPLIT_LIMITS)
        return result
    except SerializationError as error:
        if error.code == "byte_limit":
            raise ApiError("size_limit", "Split exceeds the UTF-8 byte limit") from None
        raise ApiError("invalid_command", "Split requires Unicode scalar strings") from None


def split_definition(code):
    """Declare a pure retained-source Split leaf through the ordinary Python ABI."""
    code = detached(code)
    code["entrypoint"] = "execute_split"
    text_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    json_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [{"id": key, "direction": "in", "mode": "value",
                   "cardinality": "one", "type": text_type}
                  for key in ("input", "separator")] + [
                      {"id": "run", "direction": "in", "mode": "action",
                       "cardinality": "one", "type": {"type": "null"}},
                      {"id": "value", "direction": "out", "mode": "value",
                       "cardinality": "one", "type": json_type}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_split(context, inputs):
    """Transform resolved observations; Runtime owns capture and execution."""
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
