"""Pure, deterministic placement of browser canvas graphs."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from copy import deepcopy
import math
from typing import Any

from plaina.api import ApiError, detached, validate_record, validate_schema
from plaina.serialization import Limits, SerializationError, decode_json, encode_json


_Rectangle = tuple[float, float, float, float]


class LayoutError(ValueError):
    """Rejected graph or geometry; ``code`` never includes caller payloads."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _number(value: object, *, positive: bool = False, nonnegative: bool = False) -> float:
    if type(value) not in (int, float):
        raise LayoutError("invalid_geometry")
    try:
        result = float(value)
    except OverflowError:
        raise LayoutError("invalid_geometry") from None
    if not math.isfinite(result) or (positive and result <= 0) or (nonnegative and result < 0):
        raise LayoutError("invalid_geometry")
    return result


def _sequence(value: object, length: int) -> list | tuple:
    if type(value) not in (list, tuple) or len(value) != length:
        raise LayoutError("invalid_geometry")
    return value


def _advance(start: float, amount: float) -> float:
    end = start + amount
    if not math.isfinite(end) or (amount > 0 and end <= start):
        raise LayoutError("geometry_range")
    return end


def _identifier(value: object) -> str:
    if type(value) is not str or not value:
        raise LayoutError("invalid_graph")
    return value


def _pin_selection(value: object, node_ids: Mapping[str, object]) -> set[str]:
    if value is None:
        return set()
    if type(value) is not list:
        raise LayoutError("invalid_pinned_nodes")
    selected: set[str] = set()
    for node in value:
        if type(node) is not str or not node or node in selected:
            raise LayoutError("invalid_pinned_nodes")
        if node not in node_ids:
            raise LayoutError("unknown_pinned_node")
        selected.add(node)
    return selected


def _overlaps(first: _Rectangle, second: _Rectangle) -> bool:
    ax, ay, ar, ab = first
    bx, by, br, bb = second
    return ax < br and bx < ar and ay < bb and by < ab


def _check_bounds(occupied: _Rectangle, bounds: _Rectangle | None) -> None:
    if bounds is not None:
        x, y, right, bottom = occupied
        left_limit, top_limit, right_limit, bottom_limit = bounds
        if x < left_limit or y < top_limit or right > right_limit or bottom > bottom_limit:
            raise LayoutError("bounds_exceeded")


def _graph_structure(graph: object) -> dict[str, set[str]]:
    if type(graph) is not dict or type(graph.get("nodes")) is not list or type(graph.get("edges")) is not list:
        raise LayoutError("invalid_graph")
    adjacency: dict[str, set[str]] = {}
    ports: dict[str, dict[str, str]] = {}
    for node in graph["nodes"]:
        if type(node) is not dict:
            raise LayoutError("invalid_graph")
        identity = _identifier(node.get("id"))
        if identity in adjacency or type(node.get("label")) is not str or type(node.get("ports")) is not list:
            raise LayoutError("invalid_graph")
        _number(node.get("x"))
        _number(node.get("y"))
        adjacency[identity] = set()
        ports[identity] = {}
        for port in node["ports"]:
            if type(port) is not dict:
                raise LayoutError("invalid_graph")
            port_id = _identifier(port.get("id"))
            direction = port.get("direction")
            if port_id in ports[identity] or direction not in ("in", "out") or type(port.get("label")) is not str:
                raise LayoutError("invalid_graph")
            ports[identity][port_id] = direction

    edges: set[str] = set()
    for edge in graph["edges"]:
        if type(edge) is not dict:
            raise LayoutError("invalid_graph")
        identity = _identifier(edge.get("id"))
        if identity in edges:
            raise LayoutError("invalid_graph")
        edges.add(identity)
        endpoints = []
        for field, direction in (("source", "out"), ("target", "in")):
            endpoint = edge.get(field)
            if type(endpoint) is not dict:
                raise LayoutError("invalid_graph")
            node_id = _identifier(endpoint.get("node"))
            port_id = _identifier(endpoint.get("port"))
            if ports.get(node_id, {}).get(port_id) != direction:
                raise LayoutError("invalid_graph")
            endpoints.append(node_id)
        adjacency[endpoints[0]].add(endpoints[1])
    return adjacency


def _layers(adjacency: dict[str, set[str]]) -> dict[str, int]:
    """Condense strongly connected regions, then rank their acyclic graph."""
    successors = {node: sorted(targets) for node, targets in adjacency.items()}
    predecessors: dict[str, list[str]] = {node: [] for node in adjacency}
    for source in sorted(successors):
        for target in successors[source]:
            predecessors[target].append(source)

    # Iterative traversals also support chains beyond Python's recursion limit.
    visited: set[str] = set()
    finished: list[str] = []
    for root in sorted(adjacency):
        if root in visited:
            continue
        visited.add(root)
        stack = [(root, iter(successors[root]))]
        while stack:
            node, children = stack[-1]
            child = next(children, None)
            if child is None:
                finished.append(node)
                stack.pop()
            elif child not in visited:
                visited.add(child)
                stack.append((child, iter(successors[child])))

    component: dict[str, int] = {}
    count = 0
    for root in reversed(finished):
        if root in component:
            continue
        component[root] = count
        pending = [root]
        while pending:
            for parent in predecessors[pending.pop()]:
                if parent not in component:
                    component[parent] = count
                    pending.append(parent)
        count += 1

    outgoing: list[set[int]] = [set() for _ in range(count)]
    incoming = [0] * count
    for source, targets in successors.items():
        for target in targets:
            start, end = component[source], component[target]
            if start != end and end not in outgoing[start]:
                outgoing[start].add(end)
                incoming[end] += 1
    ready = deque(index for index, degree in enumerate(incoming) if degree == 0)
    ranks = [0] * count
    while ready:
        start = ready.popleft()
        for end in sorted(outgoing[start]):
            ranks[end] = max(ranks[end], ranks[start] + 1)
            incoming[end] -= 1
            if incoming[end] == 0:
                ready.append(end)
    return {node: ranks[group] for node, group in component.items()}


def layout_graph(
    graph: dict[str, Any],
    *,
    direction: str = "left_to_right",
    horizontal_spacing: float = 80,
    vertical_spacing: float = 40,
    node_width: float = 200,
    node_height: float = 120,
    node_dimensions: Mapping[str, tuple[float, float]] | None = None,
    origin: tuple[float, float] = (0, 0),
    bounds: tuple[float, float, float, float] | None = None,
    pinned_node_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Return a deep copy with layered ``x``/``y`` placement; never save or run it.

    Dimensions and spacing are canvas units. ``node_dimensions`` overrides the
    default width/height by node ID. Optional bounds are (x, y, width, height);
    the complete result must fit without clipping or rescaling. ``pinned_node_ids``
    retains exact original coordinates for a list of unique existing node IDs.
    ``direction`` is ``left_to_right`` (columns) or ``top_to_bottom`` (rows).
    Movable nodes keep their topology rank, clearing pins downward in columns
    or rightward in rows. Dimensions and gaps always retain their physical axes.
    """
    if type(direction) is not str or direction not in ("left_to_right", "top_to_bottom"):
        raise LayoutError("invalid_direction")
    horizontal_spacing = _number(horizontal_spacing, nonnegative=True)
    vertical_spacing = _number(vertical_spacing, nonnegative=True)
    node_width = _number(node_width, positive=True)
    node_height = _number(node_height, positive=True)
    origin_x, origin_y = (_number(value) for value in _sequence(origin, 2))
    rectangle = None
    if bounds is not None:
        left, top, width, height = _sequence(bounds, 4)
        left, top = _number(left), _number(top)
        right = _advance(left, _number(width, positive=True))
        bottom = _advance(top, _number(height, positive=True))
        rectangle = left, top, right, bottom

    adjacency = _graph_structure(graph)
    dimensions = {node: (node_width, node_height) for node in adjacency}
    if node_dimensions is not None:
        if not isinstance(node_dimensions, Mapping):
            raise LayoutError("invalid_geometry")
        for node, size in node_dimensions.items():
            if type(node) is not str or node not in adjacency:
                raise LayoutError("unknown_node_dimension")
            width, height = _sequence(size, 2)
            dimensions[node] = _number(width, positive=True), _number(height, positive=True)

    pinned = _pin_selection(pinned_node_ids, adjacency)
    nodes = {node["id"]: node for node in graph["nodes"]}
    fixed: dict[str, _Rectangle] = {}
    for identity in sorted(pinned):
        node = nodes[identity]
        x, y = node["x"], node["y"]
        width, height = dimensions[identity]
        occupied = x, y, _advance(x, width), _advance(y, height)
        _check_bounds(occupied, rectangle)
        if any(_overlaps(occupied, other) for other in fixed.values()):
            raise LayoutError("overlapping_pinned_nodes")
        fixed[identity] = occupied
    if len(pinned) == len(adjacency):
        return deepcopy(graph)
    obstacle_axis = 0 if direction == "top_to_bottom" else 1
    obstacles = [fixed[node] for node in sorted(fixed, key=lambda node: (fixed[node][obstacle_axis], node))]

    layers = _layers(adjacency)
    last_rank = max(rank for node, rank in layers.items() if node not in pinned)
    groups: dict[int, list[str]] = {}
    for node, rank in sorted(layers.items()):
        if rank <= last_rank:
            groups.setdefault(rank, []).append(node)
    positions: dict[str, tuple[float, float]] = {}
    x, y = origin_x, origin_y
    for rank in sorted(groups):
        members = groups[rank]
        movable = [node for node in members if node not in pinned]
        if direction == "top_to_bottom":
            x = origin_x
            bottom = y
            for node in members:
                width, height = dimensions[node]
                node_bottom = _advance(y, height)
                bottom = max(bottom, node_bottom)
                if node in pinned:
                    continue
                right = _advance(x, width)
                # Left-first scanning cannot re-enter an obstacle already cleared.
                for obstacle in obstacles:
                    if _overlaps((x, y, right, node_bottom), obstacle):
                        x = _advance(obstacle[2], horizontal_spacing)
                        right = _advance(x, width)
                _check_bounds((x, y, right, node_bottom), rectangle)
                positions[node] = x, y
                if node != movable[-1]:
                    x = _advance(right, horizontal_spacing)
            if rank < last_rank:
                y = _advance(bottom, vertical_spacing)
            continue
        y = origin_y
        right = x
        for node in members:
            width, height = dimensions[node]
            node_right = _advance(x, width)
            if node in pinned:
                right = max(right, node_right)
                continue
            bottom = _advance(y, height)
            right = max(right, node_right)
            # Top-first scanning cannot re-enter an obstacle already cleared.
            for obstacle in obstacles:
                if _overlaps((x, y, node_right, bottom), obstacle):
                    y = _advance(obstacle[3], vertical_spacing)
                    bottom = _advance(y, height)
            _check_bounds((x, y, node_right, bottom), rectangle)
            positions[node] = x, y
            if node != movable[-1]:
                y = _advance(bottom, vertical_spacing)
        if rank < last_rank:
            x = _advance(right, horizontal_spacing)

    result = deepcopy(graph)
    for node in result["nodes"]:
        if node["id"] not in pinned:
            node["x"], node["y"] = positions[node["id"]]
    return result


_LAYOUT_LIMITS = Limits(max_bytes=1048576, max_depth=64, max_values=100000)
_LAYOUT_OPTIONS = frozenset({
    "direction",
    "horizontal_spacing", "vertical_spacing", "node_width", "node_height",
    "node_dimensions", "origin", "bounds", "pinned_node_ids",
})


def _layout_value_type() -> dict:
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "json"}, "value": {"type": "object"}}}


def align_graph(
    graph: dict[str, Any], *, node_ids: list[str], anchor_node_id: str, axis: str,
) -> dict[str, Any]:
    """Copy an existing anchor's exact axis coordinate to selected nodes.

    Validate and detach the complete tagged request and result, including
    unselected records and metadata. This bounded proposal permits overlaps;
    it never adopts coordinates, packs nodes or executes a graph.
    """
    try:
        tagged = {"kind": "json", "value": {
            "graph": graph, "node_ids": node_ids, "anchor_node_id": anchor_node_id, "axis": axis}}
        request = decode_json(encode_json(tagged, limits=_LAYOUT_LIMITS),
                              limits=_LAYOUT_LIMITS)["value"]
        graph = request["graph"]
        node_ids, anchor_node_id, axis = (request[key] for key in
                                         ("node_ids", "anchor_node_id", "axis"))
        if type(axis) is not str or axis not in ("x", "y"):
            raise LayoutError("invalid_axis")
        if (type(graph) is not dict or type(graph.get("nodes")) is not list
                or type(graph.get("edges")) is not list):
            raise LayoutError("invalid_graph")
        if len(graph["nodes"]) > 1024 or len(graph["edges"]) > 4096:
            raise LayoutError("graph_count_limit")
        adjacency = _graph_structure(graph)
        if type(node_ids) is not list:
            raise LayoutError("invalid_node_ids")
        selected: set[str] = set()
        for identity in node_ids:
            if type(identity) is not str or not identity or identity in selected:
                raise LayoutError("invalid_node_ids")
            if identity not in adjacency:
                raise LayoutError("unknown_selected_node")
            selected.add(identity)
        if type(anchor_node_id) is not str or not anchor_node_id:
            raise LayoutError("invalid_anchor_node")
        if anchor_node_id not in adjacency:
            raise LayoutError("unknown_anchor_node")
        coordinate = next(node[axis] for node in graph["nodes"] if node["id"] == anchor_node_id)
        for node in graph["nodes"]:
            if node["id"] in selected:
                node[axis] = coordinate
        encode_json({"kind": "json", "value": graph}, limits=_LAYOUT_LIMITS)
        return graph
    except SerializationError as error:
        raise LayoutError(error.code) from None


def separate_graph(
    graph: dict[str, Any], *, node_ids: list[str],
    node_dimensions: dict[str, list[float]], gap: float,
) -> dict[str, Any]:
    """Move selected cards down within their columns until they clear obstacles."""
    try:
        tagged = {"kind": "json", "value": {
            "graph": graph, "node_ids": node_ids,
            "node_dimensions": node_dimensions, "gap": gap}}
        request = decode_json(encode_json(tagged, limits=_LAYOUT_LIMITS),
                             limits=_LAYOUT_LIMITS)["value"]
        graph = request["graph"]
        node_ids, node_dimensions, gap = (request[key] for key in
                                          ("node_ids", "node_dimensions", "gap"))
        if (type(graph) is not dict or type(graph.get("nodes")) is not list
                or type(graph.get("edges")) is not list):
            raise LayoutError("invalid_graph")
        if len(graph["nodes"]) > 1024 or len(graph["edges"]) > 4096:
            raise LayoutError("graph_count_limit")
        adjacency = _graph_structure(graph)
        if type(node_ids) is not list:
            raise LayoutError("invalid_node_ids")
        selected: set[str] = set()
        for identity in node_ids:
            if type(identity) is not str or not identity or identity in selected:
                raise LayoutError("invalid_node_ids")
            if identity not in adjacency:
                raise LayoutError("unknown_selected_node")
            selected.add(identity)
        if type(node_dimensions) is not dict or set(node_dimensions) != set(adjacency):
            raise LayoutError("invalid_geometry")
        gap = _number(gap, nonnegative=True)
        dimensions = {}
        for identity in adjacency:
            width, height = _sequence(node_dimensions[identity], 2)
            dimensions[identity] = (_number(width, positive=True), _number(height, positive=True))

        nodes = {node["id"]: node for node in graph["nodes"]}
        obstacles = []
        for identity, node in nodes.items():
            if identity not in selected:
                x, y = _number(node["x"]), _number(node["y"])
                width, height = dimensions[identity]
                obstacles.append((x, y, _advance(x, width), _advance(y, height)))
        obstacles.sort(key=lambda rect: (rect[1], rect[0], rect[3]))

        positions = {}
        for node in graph["nodes"]:
            identity = node["id"]
            if identity not in selected:
                continue
            authored_x, authored_y = node["x"], node["y"]
            x, y = _number(authored_x), _number(authored_y)
            width, height = dimensions[identity]
            right = _advance(x, width)
            relevant = [rect for rect in obstacles if x < rect[2] and rect[0] < right]
            cursor = 0
            while cursor < len(relevant):
                bottom = _advance(y, height)
                while cursor < len(relevant) and relevant[cursor][3] <= y:
                    cursor += 1
                window_end = cursor
                largest_bottom = y
                while window_end < len(relevant) and relevant[window_end][1] < bottom:
                    rect = relevant[window_end]
                    if _overlaps((x, y, right, bottom), rect):
                        largest_bottom = max(largest_bottom, rect[3])
                    window_end += 1
                if largest_bottom == y:
                    break
                y = _advance(largest_bottom, gap)
                cursor = window_end
            placed = (x, y, right, _advance(y, height))
            positions[identity] = (authored_x, authored_y if y == _number(authored_y) else y)
            obstacles.append(placed)
            obstacles.sort(key=lambda rect: (rect[1], rect[0], rect[3]))

        for node in graph["nodes"]:
            if node["id"] in positions:
                node["x"], node["y"] = positions[node["id"]]
        encode_json({"kind": "json", "value": graph}, limits=_LAYOUT_LIMITS)
        return graph
    except SerializationError as error:
        raise LayoutError(error.code) from None


def layout_definition(code: dict) -> dict:
    """Declare a pure proposal leaf using a retained copy of this module.

    Runtime owns source/artifact validation, current evaluation and explicit
    capture. A proposal never adopts coordinates or saves a presentation file.
    """
    code = detached(code)
    code["entrypoint"] = "execute_layout"
    return {
        "ports": [
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "request", "direction": "in", "mode": "value",
             "cardinality": "one", "type": _layout_value_type()},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": _layout_value_type()},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    }


def alignment_definition(code: dict) -> dict:
    """Declare an ordinary pure leaf using captured ``execute_alignment`` code."""
    body = layout_definition(code)
    body["implementation"]["code"]["entrypoint"] = "execute_alignment"
    return body


def separation_definition(code: dict) -> dict:
    """Declare an ordinary pure leaf for selected-card separation proposals."""
    body = layout_definition(code)
    body["implementation"]["code"]["entrypoint"] = "execute_separation"
    return body


def execute_separation(context, inputs):
    """Propose selected-card separation; Runtime owns capture and adoption."""
    if type(inputs) is not dict or set(inputs) != {"request"}:
        raise ApiError("invalid_result", "Layout proposal requires one request input")
    observation = inputs["request"]
    if type(observation) is not dict or "value" not in observation:
        raise ApiError("invalid_result", "Layout proposal requires a request observation")
    try:
        tagged = decode_json(encode_json(observation["value"], limits=_LAYOUT_LIMITS),
                             limits=_LAYOUT_LIMITS)
        validate_record("Observation", observation, "invalid_result")
        validate_schema(_layout_value_type(), tagged, "invalid_result")
        request = tagged["value"]
        if set(request) != {"graph", "node_ids", "node_dimensions", "gap"}:
            raise ApiError("invalid_result",
                           "Separation request requires exactly graph, node_ids, node_dimensions and gap")
        proposal = separate_graph(**request)
        return {"value": {"kind": "json", "value": proposal}}
    except (LayoutError, SerializationError) as error:
        code = ("size_limit" if error.code in {
            "byte_limit", "depth_limit", "value_limit", "graph_count_limit"} else "invalid_result")
        raise ApiError(code, "Layout proposal rejected: " + error.code) from None


def execute_alignment(context, inputs):
    """Propose selected-node alignment; Runtime owns capture and publication."""
    if type(inputs) is not dict or set(inputs) != {"request"}:
        raise ApiError("invalid_result", "Layout proposal requires one request input")
    observation = inputs["request"]
    if type(observation) is not dict or "value" not in observation:
        raise ApiError("invalid_result", "Layout proposal requires a request observation")
    try:
        tagged = decode_json(encode_json(observation["value"], limits=_LAYOUT_LIMITS),
                             limits=_LAYOUT_LIMITS)
        validate_record("Observation", observation, "invalid_result")
        validate_schema(_layout_value_type(), tagged, "invalid_result")
        request = tagged["value"]
        if set(request) != {"graph", "node_ids", "anchor_node_id", "axis"}:
            raise ApiError("invalid_result",
                           "Alignment request requires exactly graph, node_ids, anchor_node_id and axis")
        proposal = align_graph(**request)
        return {"value": {"kind": "json", "value": proposal}}
    except (LayoutError, SerializationError) as error:
        code = ("size_limit" if error.code in {
            "byte_limit", "depth_limit", "value_limit", "graph_count_limit"} else "invalid_result")
        raise ApiError(code, "Layout proposal rejected: " + error.code) from None


def execute_layout(context, inputs):
    """Validate/detach the complete request, then propose through layout_graph."""
    if type(inputs) is not dict or set(inputs) != {"request"}:
        raise ApiError("invalid_result", "Layout proposal requires one request input")
    observation = inputs["request"]
    if type(observation) is not dict or "value" not in observation:
        raise ApiError("invalid_result", "Layout proposal requires a request observation")
    try:
        tagged = decode_json(encode_json(observation["value"], limits=_LAYOUT_LIMITS),
                             limits=_LAYOUT_LIMITS)
        validate_record("Observation", observation, "invalid_result")
        validate_schema(_layout_value_type(), tagged, "invalid_result")
        request = tagged["value"]
        if set(request) != {"graph", "options"}:
            raise ApiError("invalid_result", "Layout request requires exactly graph and options")
        options = request["options"]
        if type(options) is not dict or set(options) - _LAYOUT_OPTIONS:
            raise ApiError("invalid_result", "Layout options require an object of known options")
        graph = request["graph"]
        if (type(graph) is not dict or type(graph.get("nodes")) is not list
                or type(graph.get("edges")) is not list):
            raise LayoutError("invalid_graph")
        if len(graph["nodes"]) > 1024 or len(graph["edges"]) > 4096:
            raise ApiError("size_limit", "Layout proposal rejected: graph_count_limit")
        proposal = layout_graph(graph, **options)
        result = {"kind": "json", "value": proposal}
        encode_json(result, limits=_LAYOUT_LIMITS)
        return {"value": result}
    except LayoutError as error:
        raise ApiError("invalid_result", "Layout proposal rejected: " + error.code) from None
    except SerializationError as error:
        code = ("size_limit" if error.code in {"byte_limit", "depth_limit", "value_limit"}
                else "invalid_result")
        raise ApiError(code, "Layout proposal rejected: " + error.code) from None
