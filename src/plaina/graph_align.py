"""Pure selected-origin alignment with public presentation graph admission."""

import math

from plaina.api import ApiError, detached, validate_record, validate_schema
from plaina.graph_clipboard import (
    GRAPH_LIMITS, MAX_COORDINATE, MAX_PORTS, ClipboardError, copy_selection,
)
from plaina.serialization import SerializationError, decode_json, encode_json

__all__ = ["align_selection", "alignment_definition", "execute_alignment"]

_MESSAGES = {
    "invalid_command": "Alignment requires a valid graph, axis and coordinate",
    "invalid_selection": "Alignment requires unique existing node IDs",
    "invalid_utf8": "Alignment requires strict Unicode",
    "size_limit": "Alignment exceeds its resource limits",
}


def _refuse(code):
    raise ApiError(code, _MESSAGES[code])


def _error_code(error):
    if error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit", "graph_limit"}:
        return "size_limit"
    if error.code in {"invalid_unicode", "invalid_utf8"}:
        return "invalid_utf8"
    return "invalid_command"


def _encode(value):
    try:
        return encode_json(value, limits=GRAPH_LIMITS)
    except SerializationError as error:
        _refuse(_error_code(error))


def align_selection(graph, selected_node_ids, *, axis, coordinate):
    """Return the complete detached graph with selected origins on one axis.

    Bounds cover the combined tagged request and complete tagged output, even
    for an empty selection. Clipboard operations own graph/selection admission.
    """
    if type(axis) is not str or axis not in ("x", "y"):
        _refuse("invalid_command")
    if (type(coordinate) not in (int, float)
            or not -MAX_COORDINATE <= coordinate <= MAX_COORDINATE
            or (type(coordinate) is float and not math.isfinite(coordinate))):
        _refuse("invalid_command")
    if (type(selected_node_ids) is not list
            or any(type(identity) is not str for identity in selected_node_ids)):
        _refuse("invalid_selection")
    request = {"kind": "json", "value": {
        "graph": graph, "selected_node_ids": selected_node_ids,
        "axis": axis, "coordinate": coordinate}}
    request = decode_json(_encode(request), limits=GRAPH_LIMITS)["value"]
    snapshot = request["graph"]
    # Validate the entire graph independently so an invalid graph ID is never
    # misreported as an invalid selection ID.
    try:
        copy_selection(snapshot, [])
    except ClipboardError as error:
        # Clipboard reports both malformed ports and port-count excess as
        # invalid_ports. Preserve alignment's separate resource-excess category.
        if (error.code == "invalid_ports" and type(snapshot) is dict
                and type(snapshot.get("nodes")) is list
                and any(type(node) is dict and type(node.get("ports")) is list
                        and len(node["ports"]) > MAX_PORTS for node in snapshot["nodes"])):
            _refuse("size_limit")
        _refuse(_error_code(error))
    try:
        copy_selection(snapshot, request["selected_node_ids"])
    except ClipboardError as error:
        code = _error_code(error)
        _refuse("invalid_selection" if code == "invalid_command" else code)
    identities = set(request["selected_node_ids"])
    for node in snapshot["nodes"]:
        if node["id"] in identities:
            node[axis] = coordinate
    try:
        copy_selection(snapshot, [])
    except ClipboardError as error:
        _refuse(_error_code(error))
    _encode({"kind": "json", "value": snapshot})
    return snapshot


def _object_type():
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": "json"}, "value": {"type": "object"}}}


def alignment_definition(code):
    """Declare an ordinary pure leaf backed by caller-retained source bytes."""
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_alignment"
    return {
        "ports": [
            {"id": "run", "direction": "in", "mode": "action",
             "cardinality": "one", "type": {"type": "null"}},
            {"id": "request", "direction": "in", "mode": "value",
             "cardinality": "one", "type": _object_type()},
            {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": _object_type()},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code},
    }


def execute_alignment(context, inputs):
    """Consume an observation; Runtime alone owns explicit result retention."""
    if type(inputs) is not dict or set(inputs) != {"request"}:
        _refuse("invalid_command")
    observation = inputs["request"]
    if type(observation) is not dict or "value" not in observation:
        _refuse("invalid_command")
    tagged = decode_json(_encode(observation["value"]), limits=GRAPH_LIMITS)
    try:
        validate_record("Observation", observation, "invalid_command")
        validate_schema(_object_type(), tagged, "invalid_command")
    except ApiError:
        _refuse("invalid_command")
    request = tagged["value"]
    if set(request) != {"graph", "selected_node_ids", "axis", "coordinate"}:
        _refuse("invalid_command")
    return {"value": {"kind": "json", "value": align_selection(**request)}}
