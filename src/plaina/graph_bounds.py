"""Pure observations of authored origins and enclosure of measured cards."""

from plaina.api import ApiError, detached, validate_record
from plaina.graph_clipboard import (GRAPH_LIMITS, MAX_COORDINATE, ClipboardError,
                                    copy_selection, selection_definition)
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["selection_bounds", "bounds_definition", "execute_bounds",
           "area_selection_definition", "execute_area_selection"]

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


def _validated_selection(graph, selected):
    try:
        return copy_selection(graph, selected).graph["nodes"]
    except ClipboardError as error:
        if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit", "graph_limit"}:
            _refuse("size_limit")
        if error.code in {"invalid_selection", "duplicate_selection", "unknown_selection"}:
            _refuse("invalid_selection")
        _refuse()


def _bounds(request):
    if type(request) is not dict or request.keys() != {"graph", "selected_node_ids"}:
        _refuse()
    nodes = _validated_selection(request["graph"], request["selected_node_ids"])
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


def _request(inputs):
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
    return _copy(tagged)["value"]


def execute_bounds(context, inputs):
    return {"value": _bounds(_request(inputs))}


def area_selection_definition(code):
    """Declare a pure producer for the clipboard Selection request port."""
    definition = bounds_definition(code)
    definition["implementation"]["code"]["entrypoint"] = "execute_area_selection"
    selection_ports = selection_definition(code)["ports"]
    output = next(port for port in definition["ports"] if port["id"] == "value")
    output["type"] = next(port["type"] for port in selection_ports if port["id"] == "request")
    return definition


def _rectangle(rect):
    if (type(rect) is not list or len(rect) != 4
            or any(type(value) not in (int, float) or abs(value) > MAX_COORDINATE for value in rect)):
        _refuse()
    left, top, width, height = rect
    right, bottom = left + width, top + height
    if not (left < right <= MAX_COORDINATE and top < bottom <= MAX_COORDINATE):
        _refuse()
    return left, top, right, bottom


def execute_area_selection(context, inputs):
    """Build an extraction request without adopting or editing the supplied graph."""
    request = _request(inputs)
    if type(request) is not dict or request.keys() != {"graph", "rect", "node_dimensions"}:
        _refuse()
    graph, sizes = request["graph"], request["node_dimensions"]
    _validated_selection(graph, [])
    left, top, right, bottom = _rectangle(request["rect"])
    if type(sizes) is not dict or sizes.keys() != {node["id"] for node in graph["nodes"]}:
        _refuse()
    cards = {}
    for node in graph["nodes"]:
        size = sizes[node["id"]]
        if type(size) is not list or len(size) != 2:
            _refuse()
        cards[node["id"]] = _rectangle([node["x"], node["y"], *size])
    selected = [identity for identity, (start_x, start_y, end_x, end_y) in cards.items()
                if left <= start_x and top <= start_y and end_x <= right and end_y <= bottom]
    return {"value": _copy({"kind": "json", "value": {"graph": graph, "selected_node_ids": selected}})}
