"""Bounded, detached graph edits and pure retained proposal leaves."""

# Eager annotations let these dataclasses load before the retained leaf module
# is registered, as required by the existing source-loading ABI.

import math
from collections.abc import Callable
from dataclasses import dataclass

from plaina.api import ApiError, detached, validate_record, validate_schema
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

MAX_NODES = 1_000
MAX_EDGES = 5_000
MAX_PORTS = 256
MAX_COORDINATE = 1_000_000_000
GRAPH_LIMITS = Limits(max_bytes=1_048_576, max_depth=32, max_values=100_000)


class ClipboardError(ValueError):
    """Rejected edit with a stable code that never includes graph values."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class CopyResult:
    graph: dict
    excluded_edge_ids: tuple[str, ...]


@dataclass(frozen=True)
class PasteResult:
    graph: dict
    node_ids: dict[str, str]
    edge_ids: dict[str, str]


@dataclass(frozen=True)
class DeleteResult:
    graph: dict
    removed_node_ids: tuple[str, ...]
    removed_edge_ids: tuple[str, ...]


def _detach(value: object) -> object:
    # The codec accepts exact built-ins only: no deepcopy/serialization hooks.
    try:
        return decode_json(encode_json(value, limits=GRAPH_LIMITS), limits=GRAPH_LIMITS)
    except SerializationError as error:
        raise ClipboardError(error.code) from None


def _identity(value: object) -> str:
    if (type(value) is not str or not value or len(value) > 256
            or any(ord(character) < 32 or ord(character) == 127 for character in value)):
        raise ClipboardError("invalid_id")
    try:
        if len(value.encode("utf-8")) > 256:
            raise ClipboardError("invalid_id")
    except UnicodeEncodeError:
        raise ClipboardError("invalid_id") from None
    return value


def _coordinate(value: object) -> int | float:
    if (type(value) not in (int, float) or not -MAX_COORDINATE <= value <= MAX_COORDINATE
            or (type(value) is float and not math.isfinite(value))):
        raise ClipboardError("invalid_position")
    return value


def _validate_graph(graph: object) -> None:
    if type(graph) is not dict or not {"nodes", "edges"} <= graph.keys():
        raise ClipboardError("invalid_graph")
    nodes, edges = graph["nodes"], graph["edges"]
    if type(nodes) is not list or type(edges) is not list:
        raise ClipboardError("invalid_graph")
    if len(nodes) > MAX_NODES or len(edges) > MAX_EDGES:
        raise ClipboardError("graph_limit")
    ports_by_node = {}
    for node in nodes:
        if type(node) is not dict or not {"id", "label", "x", "y", "ports"} <= node.keys():
            raise ClipboardError("invalid_node")
        identity = _identity(node["id"])
        if identity in ports_by_node:
            raise ClipboardError("duplicate_node_id")
        if type(node["label"]) is not str:
            raise ClipboardError("invalid_node")
        _coordinate(node["x"])
        _coordinate(node["y"])
        if type(node["ports"]) is not list or len(node["ports"]) > MAX_PORTS:
            raise ClipboardError("invalid_ports")
        ports = {}
        for port in node["ports"]:
            if (type(port) is not dict or not {"id", "label", "direction"} <= port.keys()
                    or type(port["label"]) is not str or port["direction"] not in ("in", "out")):
                raise ClipboardError("invalid_ports")
            port_id = _identity(port["id"])
            if port_id in ports:
                raise ClipboardError("duplicate_port_id")
            ports[port_id] = port["direction"]
        ports_by_node[identity] = ports
    edge_ids = set()
    for edge in edges:
        if type(edge) is not dict or not {"id", "source", "target"} <= edge.keys():
            raise ClipboardError("invalid_edge")
        identity = _identity(edge["id"])
        if identity in edge_ids:
            raise ClipboardError("duplicate_edge_id")
        edge_ids.add(identity)
        for side, direction in (("source", "out"), ("target", "in")):
            endpoint = edge[side]
            if type(endpoint) is not dict or not {"node", "port"} <= endpoint.keys():
                raise ClipboardError("invalid_endpoint")
            node_id, port_id = _identity(endpoint["node"]), _identity(endpoint["port"])
            if node_id not in ports_by_node or ports_by_node[node_id].get(port_id) != direction:
                raise ClipboardError("invalid_endpoint")


def _graph_snapshot(graph: object) -> dict:
    snapshot = _detach(graph)
    _validate_graph(snapshot)
    return snapshot


def _unique_ids(selected: object, limit: int) -> set[str]:
    if type(selected) is not list or len(selected) > limit:
        raise ClipboardError("invalid_selection")
    identities = set()
    for identity in selected:
        _identity(identity)
        if identity in identities:
            raise ClipboardError("duplicate_selection")
        identities.add(identity)
    return identities


def _selection(records: list[dict], selected_ids: object, limit: int) -> set[str]:
    identities = _unique_ids(_detach(selected_ids), limit)
    if not identities <= {record["id"] for record in records}:
        raise ClipboardError("unknown_selection")
    return identities


def delete_selection(graph: dict, selected_node_ids: list[str]) -> DeleteResult:
    """Remove selected nodes and all incident edges; report IDs in graph order."""
    snapshot = _graph_snapshot(graph)
    identities = _selection(snapshot["nodes"], selected_node_ids, MAX_NODES)
    nodes, removed_nodes = [], []
    for node in snapshot["nodes"]:
        if node["id"] in identities:
            removed_nodes.append(node["id"])
        else:
            nodes.append(node)
    edges, removed_edges = [], []
    for edge in snapshot["edges"]:
        if edge["source"]["node"] in identities or edge["target"]["node"] in identities:
            removed_edges.append(edge["id"])
        else:
            edges.append(edge)
    snapshot["nodes"], snapshot["edges"] = nodes, edges
    return DeleteResult(snapshot, tuple(removed_nodes), tuple(removed_edges))


def delete_edges(graph: dict, selected_edge_ids: list[str]) -> DeleteResult:
    """Remove exact presentation edges, retaining nodes; report IDs in graph order."""
    snapshot = _graph_snapshot(graph)
    identities = _selection(snapshot["edges"], selected_edge_ids, MAX_EDGES)
    edges, removed_edges = [], []
    for edge in snapshot["edges"]:
        if edge["id"] in identities:
            removed_edges.append(edge["id"])
        else:
            edges.append(edge)
    snapshot["edges"] = edges
    return DeleteResult(snapshot, (), tuple(removed_edges))


def translate_selection(
    graph: dict, selected_node_ids: list[str], *, offset: dict,
) -> dict:
    """Move selected presentation nodes together, preserving all identities.

    Zero deltas retain the existing axis representation, including signed zero.
    Validate the complete proposed graph before returning a detached result.
    """
    snapshot = _graph_snapshot(graph)
    identities = _selection(snapshot["nodes"], selected_node_ids, MAX_NODES)
    delta = _detach(offset)
    if type(delta) is not dict or delta.keys() != {"x", "y"}:
        raise ClipboardError("invalid_offset")
    dx, dy = _coordinate(delta["x"]), _coordinate(delta["y"])
    for node in snapshot["nodes"]:
        if node["id"] in identities:
            if dx != 0:
                node["x"] = _coordinate(node["x"] + dx)
            if dy != 0:
                node["y"] = _coordinate(node["y"] + dy)
    return _graph_snapshot(snapshot)


def copy_selection(graph: dict, selected_node_ids: list[str]) -> CopyResult:
    """Copy selected nodes and internal edges; report crossing edges in graph order."""
    snapshot = _graph_snapshot(graph)
    identities = _selection(snapshot["nodes"], selected_node_ids, MAX_NODES)
    nodes = [node for node in snapshot["nodes"] if node["id"] in identities]
    edges, excluded = [], []
    for edge in snapshot["edges"]:
        source = edge["source"]["node"] in identities
        target = edge["target"]["node"] in identities
        if source and target:
            edges.append(edge)
        elif source or target:
            excluded.append(edge["id"])
    return CopyResult({"nodes": nodes, "edges": edges}, tuple(excluded))


def _selection_value_type() -> dict:
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "json"}, "value": {"type": "object"}}}


def selection_definition(code: dict) -> dict:
    """Declare a pure selection leaf backed by a caller-retained source record.

    Runtime owns validation, evaluation and explicit capture. Construction does
    not register, read, execute or adopt any graph or presentation.
    """
    code = detached(code)
    code["entrypoint"] = "execute_selection"
    return {
        "ports": [
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "request", "direction": "in", "mode": "value",
             "cardinality": "one", "type": _selection_value_type()},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": _selection_value_type()},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    }


def execute_selection(context, inputs):
    """Detach the complete tagged request, then extract without adopting it."""
    if type(inputs) is not dict or set(inputs) != {"request"}:
        raise ApiError("invalid_result", "Graph selection requires one request input")
    observation = inputs["request"]
    if type(observation) is not dict or "value" not in observation:
        raise ApiError("invalid_result", "Graph selection requires a request observation")
    try:
        tagged = decode_json(encode_json(observation["value"], limits=GRAPH_LIMITS),
                             limits=GRAPH_LIMITS)
        validate_record("Observation", observation, "invalid_result")
        validate_schema(_selection_value_type(), tagged, "invalid_result")
        request = tagged["value"]
        if set(request) != {"graph", "selected_node_ids"}:
            raise ApiError("invalid_result", "Selection request requires exactly graph and selected_node_ids")
        copied = copy_selection(request["graph"], request["selected_node_ids"])
        result = {"kind": "json", "value": {
            "graph": copied.graph, "excluded_edge_ids": list(copied.excluded_edge_ids)}}
        encode_json(result, limits=GRAPH_LIMITS)
        return {"value": result}
    except (ClipboardError, SerializationError) as error:
        code = ("size_limit" if error.code in {"byte_limit", "depth_limit", "value_limit", "graph_limit"}
                else "invalid_result")
        raise ApiError(code, "Graph selection rejected: " + error.code) from None


def paste_definition(code: dict) -> dict:
    """Declare a pure proposal accepting the selection leaf's value directly."""
    definition = selection_definition(code)
    definition["implementation"]["code"]["entrypoint"] = "execute_paste"
    definition["ports"].insert(1, {"id": "selection", "direction": "in", "mode": "value",
                                   "cardinality": "one", "type": _selection_value_type()})
    return definition


def _paste_payload(observation: dict, fields: set[str]) -> dict:
    validate_record("Observation", observation, "invalid_result")
    tagged = observation["value"]
    validate_schema(_selection_value_type(), tagged, "invalid_result")
    if tagged["value"].keys() != fields:
        raise ClipboardError("invalid_fields")
    return tagged["value"]


def execute_paste(context, inputs):
    """Propose a paste using only the caller's exact, data-only identity maps."""
    try:
        inputs = _detach(inputs)
        if type(inputs) is not dict or inputs.keys() != {"selection", "request"}:
            raise ClipboardError("invalid_inputs")
        selection = _paste_payload(inputs["selection"], {"graph", "excluded_edge_ids"})
        request = _paste_payload(inputs["request"], {"destination", "offset", "node_ids", "edge_ids"})
        graph = selection["graph"]
        _validate_graph(graph)
        if graph.keys() != {"nodes", "edges"}:
            raise ClipboardError("invalid_graph")
        excluded = _unique_ids(selection["excluded_edge_ids"], MAX_EDGES)
        if len(excluded) + len(graph["edges"]) > MAX_EDGES:
            raise ClipboardError("graph_limit")
        maps = {"node": request["node_ids"], "edge": request["edge_ids"]}
        for kind, mapping in maps.items():
            if type(mapping) is not dict or mapping.keys() != {item["id"] for item in graph[kind + "s"]}:
                raise ClipboardError("invalid_id_map")
        if excluded.intersection(maps["edge"]):
            raise ClipboardError("invalid_selection")

        def allocate(kind, old_id):
            identity = _identity(maps[kind][old_id])
            if identity in excluded:
                raise ClipboardError("id_collision")
            return identity

        pasted = paste_selection(request["destination"], graph, id_factory=allocate, offset=request["offset"])
        result = {"value": {"kind": "json", "value": {
            "graph": pasted.graph, "node_ids": pasted.node_ids, "edge_ids": pasted.edge_ids,
            "excluded_edge_ids": selection["excluded_edge_ids"]}}}
        encode_json(result, limits=GRAPH_LIMITS)
        return result
    except (ClipboardError, SerializationError) as error:
        code = ("size_limit" if error.code in {"byte_limit", "depth_limit", "value_limit", "graph_limit"}
                else "invalid_result")
        raise ApiError(code, "Graph paste rejected: " + error.code) from None


def translation_definition(code: dict) -> dict:
    """Declare a pure retained translation proposal, without publishing an edit."""
    definition = selection_definition(code)
    definition["implementation"]["code"]["entrypoint"] = "execute_translation"
    return definition


def execute_translation(context, inputs):
    """Detach the complete tagged request, then propose a relative translation."""
    if type(inputs) is not dict or set(inputs) != {"request"}:
        raise ApiError("invalid_result", "Graph translation requires one request input")
    observation = inputs["request"]
    if type(observation) is not dict or "value" not in observation:
        raise ApiError("invalid_result", "Graph translation requires a request observation")
    try:
        tagged = decode_json(encode_json(observation["value"], limits=GRAPH_LIMITS),
                             limits=GRAPH_LIMITS)
        validate_record("Observation", observation, "invalid_result")
        validate_schema(_selection_value_type(), tagged, "invalid_result")
        request = tagged["value"]
        if set(request) != {"graph", "selected_node_ids", "offset"}:
            raise ApiError("invalid_result",
                           "Translation request requires exactly graph, selected_node_ids and offset")
        graph = translate_selection(request["graph"], request["selected_node_ids"],
                                    offset=request["offset"])
        result = {"kind": "json", "value": graph}
        encode_json(result, limits=GRAPH_LIMITS)
        return {"value": result}
    except (ClipboardError, SerializationError) as error:
        code = ("size_limit" if error.code in {"byte_limit", "depth_limit", "value_limit", "graph_limit"}
                else "invalid_result")
        raise ApiError(code, "Graph translation rejected: " + error.code) from None


def paste_selection(
    graph: dict,
    selection: dict,
    *,
    id_factory: Callable[[str, str], str],
    offset: dict,
) -> PasteResult:
    """Return an edited graph; call only the explicit ID factory, once per record.

    ``id_factory(kind, old_id)`` must return a fresh string. Validation/collision
    failures publish nothing; the caller owns any ID allocator side effects.
    """
    target = _graph_snapshot(graph)
    copied = _graph_snapshot(selection)
    delta = _detach(offset)
    if type(delta) is not dict or delta.keys() != {"x", "y"}:
        raise ClipboardError("invalid_offset")
    dx, dy = _coordinate(delta["x"]), _coordinate(delta["y"])
    if not callable(id_factory):
        raise ClipboardError("invalid_factory")
    if (len(target["nodes"]) + len(copied["nodes"]) > MAX_NODES
            or len(target["edges"]) + len(copied["edges"]) > MAX_EDGES):
        raise ClipboardError("graph_limit")
    for node in copied["nodes"]:
        node["x"] = _coordinate(node["x"] + dx)
        node["y"] = _coordinate(node["y"] + dy)

    # Reserve both namespaces, including original clipboard identities, so even
    # pasting into an empty graph cannot retain an original node or edge ID.
    reserved = {record["id"] for snapshot in (target, copied)
                for collection in ("nodes", "edges") for record in snapshot[collection]}
    node_ids, edge_ids = {}, {}
    for kind, records, mapping in (("node", copied["nodes"], node_ids),
                                    ("edge", copied["edges"], edge_ids)):
        for record in records:
            old_id = record["id"]
            new_id = _identity(id_factory(kind, old_id))
            if new_id in reserved:
                raise ClipboardError("id_collision")
            reserved.add(new_id)
            mapping[old_id] = new_id
            record["id"] = new_id
    for edge in copied["edges"]:
        edge["source"]["node"] = node_ids[edge["source"]["node"]]
        edge["target"]["node"] = node_ids[edge["target"]["node"]]
    target["nodes"].extend(copied["nodes"])
    target["edges"].extend(copied["edges"])
    # Generated IDs/expanded state must obey the same complete output budget.
    return PasteResult(_graph_snapshot(target), node_ids, edge_ids)
