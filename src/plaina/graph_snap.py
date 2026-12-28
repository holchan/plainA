"""Pure, bounded grid proposals for selected presentation node origins."""

from plaina.api import ApiError, detached, validate_record, validate_schema
from plaina.graph_clipboard import (
    ClipboardError, GRAPH_LIMITS, MAX_COORDINATE, copy_selection, translate_selection,
)
from plaina.serialization import SerializationError, decode_json, encode_json

__all__ = ["snap_selection", "snap_definition", "execute_snap",
           "snap_branch", "branch_snap_definition", "execute_branch_snap"]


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


def _grid_request(**fields):
    request = _copy({"kind": "json", "value": fields})["value"]
    spacing, origin = request["spacing"], request["origin"]
    if type(spacing) is not int or not 1 <= spacing <= MAX_COORDINATE:
        raise ClipboardError("invalid_spacing")
    if (type(origin) is not list or len(origin) != 2
            or any(type(axis) is not int or not -MAX_COORDINATE <= axis <= MAX_COORDINATE
                   for axis in origin)):
        raise ClipboardError("invalid_origin")
    return request


def snap_selection(graph, selected_node_ids, *, spacing, origin):
    """Return a complete detached graph, rounding ties toward greater coordinates.

    Validate the combined tagged request and output, including all unselected
    data. Public clipboard operations own graph and selection validation.
    """
    request = _grid_request(graph=graph, selected_node_ids=selected_node_ids,
                            spacing=spacing, origin=origin)
    spacing, origin = request["spacing"], request["origin"]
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


def snap_branch(graph, selected_node_ids, *, anchor_id, spacing, origin):
    """Snap the selected anchor and move the whole selection by its displacement."""
    request = _grid_request(graph=graph, selected_node_ids=selected_node_ids,
                            anchor_id=anchor_id, spacing=spacing, origin=origin)
    graph, selected = request["graph"], request["selected_node_ids"]
    nodes = copy_selection(graph, selected).graph["nodes"]
    anchor = next((node for node in nodes if node["id"] == request["anchor_id"]), None)
    if anchor is None:
        raise ClipboardError("invalid_anchor")
    target = {axis: _rounded(anchor[axis], request["spacing"], base)
              for axis, base in zip(("x", "y"), request["origin"])}
    offset = {axis: coordinate - anchor[axis] for axis, coordinate in target.items()}
    positions = [{"id": node["id"], "label": "", "ports": [], "x": node["x"], "y": node["y"]}
                 for node in nodes]
    moved = translate_selection({"nodes": positions, "edges": []}, selected, offset=offset)
    by_id = {node["id"]: node for node in graph["nodes"]}
    for position in moved["nodes"]:
        node = by_id[position["id"]]
        coordinates = target if node["id"] == anchor["id"] else position
        for axis, delta in offset.items():
            if delta != 0:
                node[axis] = coordinates[axis]
    return _copy({"kind": "json", "value": graph})["value"]


def _value_type(*, generic=False):
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "json"}, "value": {} if generic else {"type": "object"}}}


def snap_definition(code):
    """Declare an ordinary pure leaf using the caller's retained module capture."""
    return _definition(code, "execute_snap", generic=False)


def branch_snap_definition(code):
    """Declare a pure anchored move with Decode JSON and Select compatible ports."""
    return _definition(code, "execute_branch_snap", generic=True)


def _definition(code, entrypoint, *, generic):
    code = detached(code)
    code["entrypoint"] = entrypoint
    return {
        "ports": [
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "request", "direction": "in", "mode": "value",
             "cardinality": "one", "type": _value_type(generic=generic)},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": _value_type(generic=generic)},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    }


def execute_snap(context, inputs):
    """Consume one tagged request observation without adopting the proposal."""
    return _execute(inputs, snap_selection, ("graph", "selected_node_ids", "spacing", "origin"))


def execute_branch_snap(context, inputs):
    """Consume one anchored grid request without adopting the proposal."""
    return _execute(inputs, snap_branch, ("graph", "selected_node_ids", "anchor_id", "spacing", "origin"))


def _execute(inputs, operation, fields):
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
        if set(request) != set(fields):
            required = ", ".join(fields[:-1]) + " and " + fields[-1]
            raise ApiError("invalid_result", "Grid request requires exactly " + required)
        return {"value": {"kind": "json", "value": operation(**request)}}
    except ClipboardError as error:
        code = ("size_limit" if error.code in {
            "byte_limit", "depth_limit", "value_limit", "number_limit", "graph_limit"}
                else "invalid_result")
        raise ApiError(code, "Grid proposal rejected: " + error.code) from None
