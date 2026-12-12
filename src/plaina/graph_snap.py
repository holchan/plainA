"""Pure, bounded grid proposals for selected presentation node origins."""

from plaina.api import ApiError, detached, validate_record, validate_schema
from plaina.graph_clipboard import (
    ClipboardError, GRAPH_LIMITS, MAX_COORDINATE, copy_selection, translate_selection,
)
from plaina.serialization import SerializationError, decode_json, encode_json

__all__ = ["snap_selection", "snap_definition", "execute_snap"]


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=GRAPH_LIMITS), limits=GRAPH_LIMITS)
    except SerializationError as error:
        raise ClipboardError(error.code) from None


def _rounded(coordinate, spacing, origin):
    # Work with the exact supplied binary float, without a rounded quotient or
    # subtraction. divmod's nonnegative remainder also handles negative ties.
    numerator, denominator = coordinate.as_integer_ratio()
    step = spacing * denominator
    quotient, remainder = divmod(numerator - origin * denominator, step)
    if 2 * remainder >= step:
        quotient += 1
    return origin + quotient * spacing


def snap_selection(graph, selected_node_ids, *, spacing, origin):
    """Return a complete detached graph, rounding ties toward greater coordinates.

    Validate the combined tagged request and output, including all unselected
    data. Public clipboard operations own graph and selection validation.
    """
    request = _copy({"kind": "json", "value": {
        "graph": graph, "selected_node_ids": selected_node_ids,
        "spacing": spacing, "origin": origin}})["value"]
    spacing, origin = request["spacing"], request["origin"]
    if type(spacing) is not int or not 1 <= spacing <= MAX_COORDINATE:
        raise ClipboardError("invalid_spacing")
    if (type(origin) is not list or len(origin) != 2
            or any(type(axis) is not int or not -MAX_COORDINATE <= axis <= MAX_COORDINATE
                   for axis in origin)):
        raise ClipboardError("invalid_origin")
    snapshot = translate_selection(request["graph"], [], offset={"x": 0, "y": 0})
    selected = {node["id"] for node in
                copy_selection(snapshot, request["selected_node_ids"]).graph["nodes"]}
    for node in snapshot["nodes"]:
        if node["id"] in selected:
            node["x"] = _rounded(node["x"], spacing, origin[0])
            node["y"] = _rounded(node["y"], spacing, origin[1])
    # Reuse the public coordinate and complete graph validation after rounding.
    proposal = translate_selection(snapshot, [], offset={"x": 0, "y": 0})
    return _copy({"kind": "json", "value": proposal})["value"]


def _value_type():
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "json"}, "value": {"type": "object"}}}


def snap_definition(code):
    """Declare an ordinary pure leaf using the caller's retained module capture."""
    code = detached(code)
    code["entrypoint"] = "execute_snap"
    return {
        "ports": [
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "request", "direction": "in", "mode": "value",
             "cardinality": "one", "type": _value_type()},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": _value_type()},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    }


def execute_snap(context, inputs):
    """Consume one tagged request observation without adopting the proposal."""
    if type(inputs) is not dict or set(inputs) != {"request"}:
        raise ApiError("invalid_result", "Grid proposal requires one request input")
    observation = inputs["request"]
    if type(observation) is not dict or "value" not in observation:
        raise ApiError("invalid_result", "Grid proposal requires a request observation")
    try:
        tagged = _copy(observation["value"])
        validate_record("Observation", observation, "invalid_result")
        validate_schema(_value_type(), tagged, "invalid_result")
        request = tagged["value"]
        if set(request) != {"graph", "selected_node_ids", "spacing", "origin"}:
            raise ApiError("invalid_result", "Grid request requires exactly graph, selected_node_ids, spacing and origin")
        return {"value": {"kind": "json", "value": snap_selection(**request)}}
    except ClipboardError as error:
        code = ("size_limit" if error.code in {
            "byte_limit", "depth_limit", "value_limit", "number_limit", "graph_limit"}
                else "invalid_result")
        raise ApiError(code, "Grid proposal rejected: " + error.code) from None
