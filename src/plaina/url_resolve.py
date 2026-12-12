"""Bounded HTTP reference resolution through the ordinary pure Text leaf ABI."""

import ipaddress
import re
from urllib.parse import urljoin, urlsplit

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["resolve_url", "resolve_definition", "execute_resolve"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "HTTP URL resolution rejected the request"
_BAD_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")
_IPVFUTURE = re.compile(r"v[0-9A-Fa-f]+\.[A-Za-z0-9._~!$&'()*+,;=:-]+", re.IGNORECASE)


def _reject(code):
    raise ApiError(code, _MESSAGE) from None


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_utf8", "invalid_unicode"}:
            _reject("invalid_utf8")
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            _reject("size_limit")
        _reject("invalid_command")


def _check_url(value, *, absolute):
    # Check raw spelling first: urllib deliberately strips some controls.
    if (not value.isascii()
            or any(ord(char) <= 0x20 or ord(char) == 0x7f or char == "\\" for char in value)
            or _BAD_PERCENT.search(value)):
        _reject("invalid_command")
    try:
        parts = urlsplit(value)
        if parts.scheme and parts.scheme not in {"http", "https"}:
            _reject("invalid_command")
        authority = parts.netloc
        if absolute or parts.scheme or value.startswith("//"):
            if not authority or not parts.hostname:
                _reject("invalid_command")
        if absolute and parts.scheme not in {"http", "https"}:
            _reject("invalid_command")
        if "@" in authority:
            _reject("invalid_command")
        if authority:
            if authority.startswith("["):
                # urlsplit validates IPv6, but its IPvFuture check accepts
                # forbidden characters. Enforce RFC 3986's full literal grammar
                # and one bracket pair before checking the remaining port.
                if authority.count("[") != 1 or authority.count("]") != 1:
                    _reject("invalid_command")
                closing = authority.index("]")
                literal = authority[1:closing]
                if literal[:1].lower() == "v":
                    if not _IPVFUTURE.fullmatch(literal):
                        _reject("invalid_command")
                elif "%" in literal:
                    # URL zone identifiers are not part of this leaf's accepted
                    # HTTP authority grammar.  Reject them explicitly rather
                    # than letting urlsplit accept arbitrary zone text.
                    _reject("invalid_command")
                else:
                    try:
                        ipaddress.IPv6Address(literal)
                    except ValueError:
                        _reject("invalid_command")
                suffix = authority[closing + 1:]
                if suffix and not suffix.startswith(":"):
                    _reject("invalid_command")
            else:
                if "[" in authority or "]" in authority:
                    _reject("invalid_command")
                _, separator, port = authority.partition(":")
                suffix = separator + port
            if suffix and (not suffix[1:] or not suffix[1:].isdigit()):
                _reject("invalid_command")
            # Accessing port performs urllib's numeric range check.
            if parts.port is not None and not 0 <= parts.port <= 65535:
                _reject("invalid_command")
        elif not parts.scheme and not parts.path.startswith("/"):
            # A relative path's first segment cannot contain a raw colon.
            if ":" in parts.path.split("/", 1)[0]:
                _reject("invalid_command")
    except (ValueError, IndexError):
        _reject("invalid_command")


def resolve_url(base: str, reference: str) -> str:
    """Resolve supplied ASCII HTTP text, without fetching or authorizing it.

    Cross-origin references are allowed. Percent spelling is retained; urllib's
    standard relative-path and dot-segment semantics determine the result.
    """
    if type(base) is not str or type(reference) is not str:
        _reject("invalid_command")
    request = _copy({"base": base, "reference": reference})
    base, reference = request["base"], request["reference"]
    _check_url(base, absolute=True)
    _check_url(reference, absolute=False)
    try:
        result = urljoin(base, reference)
    except ValueError:
        _reject("invalid_command")
    _check_url(result, absolute=True)
    return _copy({"kind": "text", "value": result})["value"]


def execute_resolve(context, inputs):
    """Consume Text Observations; Runtime owns occurrences and their evidence."""
    inputs = _copy(inputs)
    if type(inputs) is not dict or set(inputs) != {"base", "reference"}:
        _reject("invalid_command")
    values = {}
    for name, observation in inputs.items():
        if (type(observation) is not dict or set(observation) != {"value", "sources"}
                or type(observation["sources"]) is not list):
            _reject("invalid_command")
        tagged = observation["value"]
        if (type(tagged) is not dict or set(tagged) != {"kind", "value"}
                or tagged["kind"] != "text"):
            _reject("invalid_command")
        values[name] = tagged["value"]
    return {"value": {"kind": "text", "value": resolve_url(**values)}}


def resolve_definition(code):
    """Declare a detached, stateless pure leaf using retained source Code."""
    code = detached(code)
    code["entrypoint"] = "execute_resolve"
    text_type = {"type": "object", "required": ["kind", "value"],
                 "additionalProperties": False,
                 "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
    return detached({
        "ports": [
            {"id": name, "direction": direction, "type": text_type,
             "cardinality": "one", "mode": "value"}
            for name, direction in (("base", "in"), ("reference", "in"), ("value", "out"))
        ] + [{"id": "run", "direction": "in", "type": {"type": "null"},
              "cardinality": "one", "mode": "action"}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })
