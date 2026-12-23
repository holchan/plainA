"""Pure, bounded observations of selected authored presentation origins."""

from plaina.api import ApiError, detached, validate_record
from plaina.graph_clipboard import GRAPH_LIMITS, ClipboardError, copy_selection
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["selection_bounds", "bounds_definition", "execute_bounds"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=32768)
_MESSAGE = "Graph bounds request rejected"


def _refuse(code="invalid_command"):
    raise ApiError(code, _MESSAGE)


def _copy(value):
    try:
        # Enforce both the graph contract and the smaller leaf boundary. Neither
        # changes Runtime's independent admission and retention budgets.
        encode_json(value, limits=GRAPH_LIMITS)
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            _refuse("size_limit")
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            _refuse("invalid_utf8")
        _refuse()


def _bounds(request):
    if type(request) is not dict or request.keys() != {"graph", "selected_node_ids"}:
        _refuse()
    try:
        nodes = copy_selection(request["graph"], request["selected_node_ids"]).graph["nodes"]
    except ClipboardError as error:
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit", "graph_limit"}:
            _refuse("size_limit")
        if error.code in {"invalid_selection", "duplicate_selection", "unknown_selection"}:
            _refuse("invalid_selection")
        _refuse()
    bounds = None
    if nodes:
        min_x = min(node["x"] for node in nodes)
        min_y = min(node["y"] for node in nodes)
        max_x = max(node["x"] for node in nodes)
        max_y = max(node["y"] for node in nodes)
        bounds = {"min_x": min_x, "min_y": min_y, "max_x": max_x, "max_y": max_y,
                  "width": max_x - min_x, "height": max_y - min_y}
    return _copy({"kind": "json", "value": {
        "node_ids": [node["id"] for node in nodes], "bounds": bounds}})


def selection_bounds(graph, selected_node_ids):
    """Observe origin extents in graph order without changing the input graph.

    Validate and detach the entire combined tagged request, including unselected
    metadata, before computation. Callers must not mutate inputs during the call.
    """
    request = _copy({"kind": "json", "value": {
        "graph": graph, "selected_node_ids": selected_node_ids}})
    return _bounds(request["value"])["value"]


def bounds_definition(code):
    """Declare an inert ordinary pure leaf with caller-retained source bytes."""
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_bounds"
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


def execute_bounds(context, inputs):
    """Validate the complete Observation; Runtime owns occurrence retention."""
    if (type(inputs) is not dict or len(inputs) != 1
            or type(next(iter(inputs))) is not str or "request" not in inputs):
        _refuse()
    observation = _copy(inputs["request"])
    try:
        validate_record("Observation", observation)
    except ApiError:
        _refuse()
    tagged = observation["value"]
    if tagged.keys() != {"kind", "value"} or tagged["kind"] != "json":
        _refuse()
    request = _copy(tagged)
    return {"value": _bounds(request["value"])}
