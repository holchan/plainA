"""Propose equal spacing of selected presentation origins without adopting it."""

from plaina.api import ApiError, detached, validate_record
from plaina.graph_clipboard import (
    GRAPH_LIMITS, ClipboardError, copy_selection, translate_selection,
)
from plaina.serialization import SerializationError, decode_json, encode_json

__all__ = ["distribute_origins", "distribution_definition", "execute_distribute"]

_MESSAGE = "Graph distribution request rejected"


def _refuse(code):
    raise ApiError(code, _MESSAGE)


def _copy(value):
    try:
        return decode_json(encode_json(value, limits=GRAPH_LIMITS), limits=GRAPH_LIMITS)
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_command"
        _refuse(code)


def _proposal(request):
    if type(request) is not dict or request.keys() != {"graph", "selected_node_ids", "axis"}:
        _refuse("invalid_command")
    axis = request["axis"]
    if type(axis) is not str or axis not in ("x", "y"):
        _refuse("invalid_command")
    try:
        # A public zero translation validates and preserves the complete graph,
        # including unrelated metadata. Copy then validates every selection ID.
        graph = translate_selection(request["graph"], [], offset={"x": 0, "y": 0})
    except ClipboardError as error:
        _refuse("size_limit" if error.code in {
            "graph_limit", "byte_limit", "depth_limit", "value_limit", "number_limit"}
            else "invalid_command")
    try:
        copy_selection(graph, request["selected_node_ids"])
    except ClipboardError:
        _refuse("invalid_selection")
    selected = set(request["selected_node_ids"])
    # Python's stable sort breaks coordinate ties by original graph order.
    ordered = sorted((node for node in graph["nodes"] if node["id"] in selected),
                     key=lambda node: node[axis])
    if len(ordered) > 2:
        first, last = ordered[0][axis], ordered[-1][axis]
        for index, node in enumerate(ordered[1:-1], 1):
            distance, intervals = (last - first) * index, len(ordered) - 1
            # Keep exact integral spacing when the endpoints are integers.
            step = (distance // intervals if type(distance) is int and distance % intervals == 0
                    else distance / intervals)
            node[axis] = first + step
    try:
        graph = translate_selection(graph, [], offset={"x": 0, "y": 0})
    except ClipboardError as error:
        _refuse("size_limit" if error.code in {
            "graph_limit", "byte_limit", "depth_limit", "value_limit", "number_limit"}
            else "invalid_command")
    return _copy({"kind": "json", "value": graph})


def distribute_origins(graph, selected_node_ids, axis):
    """Return a detached complete graph with equally spaced selected origins.

    Validate the complete combined tagged request before selection. Endpoints,
    stored order and all data except intermediate coordinates remain unchanged.
    Empty, single and pair selections are validated no-ops. Callers must not
    mutate operands during validation.
    """
    request = _copy({"kind": "json", "value": {
        "graph": graph, "selected_node_ids": selected_node_ids, "axis": axis}})
    return _proposal(request["value"])["value"]


def distribution_definition(code):
    """Declare an inert ordinary pure leaf backed by a retained Code record."""
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_distribute"
    generic = {"type": "object", "required": ["kind", "value"],
               "additionalProperties": False,
               "properties": {"kind": {"const": "json"}, "value": {}}}
    return detached({
        "ports": [
            {"id": "request", "direction": "in", "mode": "value",
             "cardinality": "one", "type": generic},
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": generic}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})


def execute_distribute(context, inputs):
    """Consume one tagged JSON request; Runtime owns explicit run retention."""
    if type(inputs) is not dict or inputs.keys() != {"request"}:
        _refuse("invalid_command")
    observation = inputs["request"]
    if type(observation) is not dict or "value" not in observation:
        _refuse("invalid_command")
    tagged = _copy(observation["value"])
    if (type(tagged) is not dict or tagged.keys() != {"kind", "value"}
            or tagged["kind"] != "json"):
        _refuse("invalid_command")
    return {"value": _proposal(tagged["value"])}
