"""Bounded Cartesian pairs of two supplied JSON arrays as an ordinary pure leaf."""

from plaina.api import ApiError, detached
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["product_values", "product_definition", "execute_product"]


_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_MAX_ITEMS = 1024
_MESSAGE = "JSON array product rejected the request"


def _copy(value):
    """Validate the complete boundary value and break all repeated aliases."""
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


def product_values(left, right):
    """Return detached [left member, right member] pairs in left-major order.

    Both supplied arrays and their combined request must fit the leaf budgets,
    even when one side is empty. The pair count is checked before allocating
    the matrix; the complete expanded tagged result must also fit the budgets.
    """
    if type(left) is not list or type(right) is not list:
        raise ApiError("invalid_command", _MESSAGE)
    if len(left) > _MAX_ITEMS or len(right) > _MAX_ITEMS:
        raise ApiError("size_limit", _MESSAGE)
    request = _copy({"left": left, "right": right})
    if len(left) * len(right) > _MAX_ITEMS:
        raise ApiError("size_limit", _MESSAGE)
    pairs = [[a, b] for a in request["left"] for b in request["right"]]
    # Repeated nested members become independent trees, including the two
    # members within a pair when both inputs shared the same caller object.
    return _copy({"kind": "json", "value": pairs})["value"]


def product_definition(code):
    """Declare a stateless pure leaf using a retained module source capture."""
    code = detached(code)
    code["entrypoint"] = "execute_product"
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": key, "direction": "in", "type": schema,
             "cardinality": "one", "mode": "value"}
            for key in ("left", "right")
        ] + [
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": schema,
             "cardinality": "one", "mode": "value"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False},
                  "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    })


def execute_product(context, inputs):
    """Consume two Runtime Observations and return the complete tagged matrix."""
    return {"value": {"kind": "json", "value": product_values(
        inputs["left"]["value"]["value"], inputs["right"]["value"]["value"]
    )}}
