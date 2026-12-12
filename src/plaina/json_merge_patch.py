"""Bounded RFC 7396 JSON Merge Patch through the ordinary pure leaf ABI."""

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["merge_patch", "patch_definition", "execute_patch"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MESSAGE = "JSON Merge Patch rejected the request"


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_utf8", "invalid_unicode"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        raise ApiError(code, _MESSAGE) from None


def _merge(document, patch):
    # Only validated, detached built-in values reach this recursion.
    if type(patch) is not dict:
        return patch
    result = document if type(document) is dict else {}
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = _merge(result.get(key), value)
    return result


def merge_patch(document, patch):
    """Apply RFC 7396 to complete supplied JSON values without mutating either.

    Validate and detach the combined request before applying even root replacement
    or deletion. Objects merge recursively; null members delete; all other patch
    values replace. Keys and reference-shaped objects have no special meaning.
    The complete tagged result must fit the same serialization limits.
    """
    request = _copy({"document": document, "patch": patch})
    result = _merge(request["document"], request["patch"])
    return _copy({"kind": "json", "value": result})["value"]


def patch_definition(code):
    """Declare a stateless pure leaf; the caller owns source capture/publication."""
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_patch"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": name, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for name in ("document", "patch")
        ] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": schema,
             "cardinality": "one", "mode": "value"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_patch(context, inputs):
    """Consume Runtime Observations; Runtime owns explicit occurrence retention."""
    return {"value": {"kind": "json", "value": merge_patch(
        inputs["document"]["value"]["value"], inputs["patch"]["value"]["value"])}}
