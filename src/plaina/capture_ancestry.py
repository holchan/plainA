"""Trace the ordered contributors of one retained capture without reading text."""

from collections import deque
from graphlib import CycleError, TopologicalSorter

from plaina.api import MAX_BYTES, ApiError, detached, encode, validate_record
from plaina.capture_nodes import capture_definition
from plaina.sources import MAX_BYTES as MAX_FILE_BYTES, MAX_DERIVATION

__all__ = ["capture_ancestry_definition", "execute_capture_ancestry"]

MAX_VERTICES = 128
MAX_EDGES = 512


def capture_ancestry_definition(code):
    """Reuse the retained Text reader's capture input and read-only contract."""
    body = capture_definition(code, "text")
    output = next(port for port in body["ports"] if port["id"] == "value")
    output["type"] = {"type": "object", "required": ["kind", "value"],
                      "additionalProperties": False,
                      "properties": {"kind": {"const": "json"}, "value": {}}}
    body["implementation"]["code"]["entrypoint"] = "execute_capture_ancestry"
    return body


def _key(ref):
    return ref["workspace"], ref["object"]


def _identity(ref, workspace):
    validate_record("Ref", ref, "integrity_error")
    if ref["workspace"] != workspace:
        raise ApiError("missing_reference", "Capture ancestry requires local references")
    return _key(ref)


def _vertex(runtime, ref):
    snapshot = runtime.inspect(ref)
    if isinstance(snapshot, dict) and "error" in snapshot:
        validate_record("Failure", snapshot, "invalid_result")
        raise ApiError(snapshot["error"]["code"], "Cannot inspect a contributing capture")
    validate_record("Snapshot", snapshot, "integrity_error")
    body = snapshot["body"]
    if type(body) is not dict or body.get("kind") != "capture":
        raise ApiError("capture_missing", "Expected a retained capture")
    if (snapshot["ref"] != ref or set(body) != {
            "kind", "file", "sha256", "encoding", "selection", "parent", "derived_from"}
            or snapshot["revision"] != body["sha256"] or body["encoding"] != "utf-8"
            or type(body["derived_from"]) is not list):
        raise ApiError("integrity_error", "Inconsistent capture metadata")
    validate_record("Digest", body["sha256"], "integrity_error")
    if len(body["sha256"]) != 64:
        raise ApiError("integrity_error", "Invalid capture digest")
    for field in ("file", "parent"):
        if body[field] is not None:
            _identity(body[field], ref["workspace"])
            if body[field] == ref:
                raise ApiError("integrity_error", "Capture cannot be its own File or parent")
    selection = body["selection"]
    if selection is not None:
        validate_record("Selection", selection, "integrity_error")
        start, end = selection["start"], selection["end"]
        if type(start) is not int or type(end) is not int or not start <= end <= MAX_FILE_BYTES:
            raise ApiError("integrity_error", "Invalid retained selection")
    return {"ref": ref, "revision": snapshot["revision"], "body": body}


def _check_relationships(vertices, discovered):
    expected_files = {_key(vertex["ref"]): vertex["body"]["file"] for vertex in vertices}
    files = {_key(file) for file in expected_files.values() if file is not None}
    dependencies = TopologicalSorter()
    for vertex in vertices:
        key, body = _key(vertex["ref"]), vertex["body"]
        dependencies.add(key, *map(_key, body["derived_from"]))
        if body["parent"] is None:
            continue
        parent = _key(body["parent"])
        if expected_files.setdefault(parent, body["file"]) != body["file"]:
            raise ApiError("integrity_error", "Capture parent belongs to another File")
        if parent in discovered:
            dependencies.add(key, parent)
    if not files.isdisjoint(expected_files):
        raise ApiError("integrity_error", "A capture cannot serve as a File")
    try:
        dependencies.prepare()
    except CycleError:
        raise ApiError("integrity_error", "Capture relationships form a cycle") from None


def _trace(runtime, root, workspace):
    pending = deque([root])
    discovered = {_identity(root, workspace)}
    vertices, edges = [], []
    remaining = MAX_BYTES
    while pending:
        consumer = pending.popleft()
        vertex = _vertex(runtime, consumer)
        contributors = vertex["body"]["derived_from"]
        remaining -= len(encode(vertex))
        if (remaining < 0 or len(contributors) > MAX_DERIVATION
                or len(edges) + len(contributors) > MAX_EDGES):
            raise ApiError("size_limit", "Capture ancestry exceeds metadata or edge limits")
        vertices.append(vertex)
        for index, contributor in enumerate(contributors):
            key = _identity(contributor, workspace)
            edge = {"consumer": consumer, "contributor": contributor, "index": index}
            remaining -= len(encode(edge))
            if remaining < 0:
                raise ApiError("size_limit", "Capture ancestry exceeds the JSON byte limit")
            edges.append(edge)
            if key not in discovered:
                if len(discovered) >= MAX_VERTICES:
                    raise ApiError("size_limit", "Capture ancestry exceeds the vertex limit")
                discovered.add(key)
                pending.append(contributor)
    _check_relationships(vertices, discovered)
    return {"root": root, "vertices": vertices, "edges": edges,
            "vertex_count": len(vertices), "edge_count": len(edges)}


def execute_capture_ancestry(context, inputs):
    """Inspect each exact contributor once, preserving every incoming occurrence."""
    if type(inputs) is not dict or set(inputs) != {"capture"}:
        raise ApiError("invalid_selection", "Expected one capture input")
    validate_record("Observation", inputs["capture"], "invalid_selection")
    value = inputs["capture"]["value"]
    if value["kind"] != "capture":
        raise ApiError("invalid_selection", "Expected a typed capture")
    report = _trace(context.runtime, value["value"], context.instance["workspace"])
    root = report["vertices"][0]
    source = {"kind": "capture", "ref": root["ref"], "revision": root["revision"],
              "sha256": root["revision"], "encoding": "utf-8"}
    if root["body"]["selection"] is not None:
        source["selection"] = root["body"]["selection"]
    return detached({"value": {"value": {"kind": "json", "value": report}, "sources": [source]}})
