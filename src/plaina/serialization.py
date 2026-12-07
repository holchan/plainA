"""Bounded JSON and UTF-8 operations without storage or runtime state."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import TypeAlias

JSONValue: TypeAlias = "None | bool | int | float | str | list[JSONValue] | dict[str, JSONValue]"


class SerializationError(ValueError):
    """A rejected boundary value; ``code`` and message never contain payloads."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Limits:
    """Inclusive UTF-8 byte, container nesting and value occurrence budgets."""

    max_bytes: int = 1_048_576
    max_depth: int = 64
    max_values: int = 100_000

    def __post_init__(self) -> None:
        for value in (self.max_bytes, self.max_depth, self.max_values):
            if type(value) is not int or value < 0:
                raise SerializationError("invalid_limits")
        # The standard-library codec uses recursion. Keep its admitted nesting small.
        if self.max_depth > 128:
            raise SerializationError("invalid_limits")


_DEFAULT_LIMITS = Limits()
_CHUNK_CHARS = 8192


def _check_limits(limits: Limits) -> None:
    if type(limits) is not Limits:
        raise SerializationError("invalid_limits")


def _text_size(text: str, max_bytes: int) -> int:
    if len(text) > max_bytes:
        raise SerializationError("byte_limit")
    size = 0
    for start in range(0, len(text), _CHUNK_CHARS):
        try:
            size += len(text[start : start + _CHUNK_CHARS].encode("utf-8", "strict"))
        except UnicodeEncodeError:
            raise SerializationError("invalid_unicode") from None
        if size > max_bytes:
            raise SerializationError("byte_limit")
    return size


def encode_text(text: str, *, limits: Limits = _DEFAULT_LIMITS) -> bytes:
    """Encode Unicode scalar text as strict UTF-8, including an empty string."""
    _check_limits(limits)
    if type(text) is not str:
        raise SerializationError("unsupported_type")
    _text_size(text, limits.max_bytes)
    return text.encode("utf-8", "strict")


def decode_text(data: bytes, *, limits: Limits = _DEFAULT_LIMITS) -> str:
    """Decode strict UTF-8 bytes without trimming or interpreting their contents."""
    _check_limits(limits)
    if type(data) is not bytes:
        raise SerializationError("unsupported_type")
    if len(data) > limits.max_bytes:
        raise SerializationError("byte_limit")
    try:
        return data.decode("utf-8", "strict")
    except UnicodeDecodeError:
        raise SerializationError("invalid_utf8") from None


def _validate(value: object, limits: Limits) -> None:
    count = 0
    text_bytes = 0
    active: set[int] = set()

    def visit(item: object, depth: int) -> None:
        nonlocal count, text_bytes
        count += 1
        if count > limits.max_values:
            raise SerializationError("value_limit")
        kind = type(item)
        if item is None or kind is bool:
            return
        if kind is str:
            text_bytes += _text_size(item, limits.max_bytes - text_bytes)
        elif kind is int:
            # Avoid decimal conversion of an integer far larger than the output budget.
            if item.bit_length() > limits.max_bytes * 4:
                raise SerializationError("byte_limit")
        elif kind is float:
            if not math.isfinite(item):
                raise SerializationError("non_finite_number")
        elif kind in (list, dict):
            if id(item) in active:
                raise SerializationError("cyclic_value")
            if depth >= limits.max_depth:
                raise SerializationError("depth_limit")
            minimum_children = len(item) * (2 if kind is dict else 1)
            if count + minimum_children > limits.max_values:
                raise SerializationError("value_limit")
            active.add(id(item))
            try:
                if kind is dict:
                    for key, child in item.items():
                        if type(key) is not str:
                            raise SerializationError("unsupported_key")
                        visit(key, depth + 1)
                        visit(child, depth + 1)
                else:
                    for child in item:
                        visit(child, depth + 1)
            finally:
                active.remove(id(item))
        else:
            raise SerializationError("unsupported_type")

    visit(value, 0)


def encode_json(value: JSONValue, *, limits: Limits = _DEFAULT_LIMITS) -> bytes:
    """Encode supported built-in JSON values as compact strict UTF-8 bytes."""
    _check_limits(limits)
    try:
        _validate(value, limits)
        output = bytearray()
        encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        for chunk in encoder.iterencode(value):
            encoded = chunk.encode("utf-8", "strict")
            if len(output) + len(encoded) > limits.max_bytes:
                raise SerializationError("byte_limit")
            output.extend(encoded)
        return bytes(output)
    except RecursionError:
        raise SerializationError("depth_limit") from None
    except SerializationError:
        raise
    except ValueError:
        # Python's decimal integer conversion guard is intentionally not disabled.
        raise SerializationError("number_limit") from None


def _check_structure(text: str, limits: Limits) -> None:
    """Bound allocation before json.loads; leave grammar validation to the codec."""
    depth = 0
    count = 0
    in_string = False
    escaped = False
    in_primitive = False
    for character in text:
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue
        if character in " \t\r\n,:]}":
            in_primitive = False
            if character in "]}":
                depth -= 1
            continue
        if character == '"':
            in_string = True
            in_primitive = False
        elif character in "[{":
            depth += 1
            in_primitive = False
            if depth > limits.max_depth:
                raise SerializationError("depth_limit")
        elif in_primitive:
            continue
        else:
            in_primitive = True
        count += 1
        if count > limits.max_values:
            raise SerializationError("value_limit")


def _unique_fields(pairs: list[tuple[str, JSONValue]]) -> dict[str, JSONValue]:
    result: dict[str, JSONValue] = {}
    for key, value in pairs:
        if key in result:
            raise SerializationError("duplicate_key")
        result[key] = value
    return result


def _reject_constant(_text: str) -> None:
    raise SerializationError("non_finite_number")


def decode_json(data: bytes | str, *, limits: Limits = _DEFAULT_LIMITS) -> JSONValue:
    """Decode one complete JSON document; reject duplicates and invalid Unicode."""
    _check_limits(limits)
    if type(data) is bytes:
        text = decode_text(data, limits=limits)
    elif type(data) is str:
        _text_size(data, limits.max_bytes)
        text = data
    else:
        raise SerializationError("unsupported_type")
    _check_structure(text, limits)
    try:
        value = json.loads(text, object_pairs_hook=_unique_fields, parse_constant=_reject_constant)
        # Strict UTF-8 on the input cannot reject ASCII escapes such as "\\ud800".
        _validate(value, limits)
        return value
    except json.JSONDecodeError:
        raise SerializationError("invalid_json") from None
    except RecursionError:
        raise SerializationError("depth_limit") from None
    except SerializationError:
        raise
    except ValueError:
        raise SerializationError("number_limit") from None
