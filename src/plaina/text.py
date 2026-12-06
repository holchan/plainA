"""Pure text leaves; no state, execution, file access, or implicit conversion."""

from collections.abc import Mapping, Sequence
import re
from string import Template

__all__ = ["text", "join", "template"]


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
