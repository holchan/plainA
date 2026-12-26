"""Read declared input wiring and retained Python source from execution closures."""

import hashlib

from plaina.api import ApiError, detached, validate_record
from plaina.definitions import ports
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["occurrence_source_definition", "execute_occurrence_source",
           "occurrence_wiring_definition", "execute_occurrence_wiring"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def _copy(value):
    try:
        encoded = encode_json(value, limits=_LIMITS)
        return decode_json(encoded, limits=_LIMITS)
    except SerializationError as error:
        if error.code == "invalid_unicode":
            code = "invalid_utf8"
        elif error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            code = "size_limit"
        else:
            code = "invalid_selection"
        raise ApiError(code, "Occurrence data exceeds its JSON boundary") from None


def _value_type(kind, payload):
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": kind}, "value": payload}}


def _snapshot(runtime, ref, kind):
    validate_record("Ref", ref, "integrity_error")
    if ref["workspace"] != runtime.workspace.id:
        raise ApiError("missing_reference", "Reference belongs to another workspace", [ref])
    snapshot = runtime.inspect(ref)
    if "error" in snapshot:
        error = snapshot["error"]
        raise ApiError(error["code"], error["message"], error["refs"])
    body = snapshot.get("body")
    if snapshot.get("ref") != ref or type(body) is not dict or body.get("kind") != kind:
        code = "missing_reference" if kind == "execution" else "integrity_error"
        raise ApiError(code, f"Expected the named {kind}", [ref])
    return body


def _selection(runtime, inputs, *, wiring=False):
    bounded = _copy(inputs)
    if type(bounded) is not dict or set(bounded) != {"request"}:
        raise ApiError("invalid_selection", "Expected one occurrence request")
    try:
        validate_record("Observation", bounded["request"], "invalid_selection")
        request_value = bounded["request"]["value"]
        request = request_value["value"] if request_value["kind"] == "json" else None
    except (ApiError, KeyError, TypeError):
        raise ApiError("invalid_selection", "Occurrence source request must be a JSON Observation") from None
    fields = {"execution", "node", "port"} if wiring else {"execution", "node"}
    if type(request) is not dict or set(request) != fields:
        raise ApiError("invalid_selection", "Unexpected occurrence request fields")
    if wiring and (type(request["port"]) is not str or not request["port"]):
        raise ApiError("invalid_selection", "Input port must be a nonempty string")
    execution_ref, node_ref = request["execution"], request["node"]
    try:
        validate_record("Ref", execution_ref, "invalid_selection")
        validate_record("Ref", node_ref, "invalid_selection")
    except ApiError:
        raise ApiError("invalid_selection", "Occurrence source request requires Ref values") from None

    if node_ref["workspace"] != runtime.workspace.id:
        raise ApiError("missing_reference", "Occurrence source references another workspace",
                       [execution_ref, node_ref])
    execution = _snapshot(runtime, execution_ref, "execution")
    closure_ref = execution.get("closure")
    nodes = _snapshot(runtime, closure_ref, "closure").get("nodes")
    if type(nodes) is not dict:
        raise ApiError("integrity_error", "Missing closure members", [closure_ref])
    captured = nodes.get(node_ref["object"])
    if type(captured) is not dict or captured.get("ref") != node_ref:
        raise ApiError("missing_reference", "Node is outside this execution closure", [node_ref])
    return request, closure_ref, nodes, captured


def _read(context, inputs):
    runtime = context.runtime
    request, closure_ref, _, captured = _selection(runtime, inputs)
    execution_ref, node_ref = request["execution"], request["node"]
    definition_ref = captured["instance"]["definition"]
    definition = captured["definition"]
    implementation = definition.get("implementation", {})
    if implementation.get("kind") != "python":
        raise ApiError("unsupported_operation", "Captured node is not a Python leaf", [node_ref])
    code = implementation["code"]
    try:
        validate_record("Code", code, "integrity_error")
    except ApiError:
        raise ApiError("integrity_error", "Captured Python Code identity is malformed", [node_ref]) from None

    observation = runtime.read({"kind": "capture", "capture": code["source"]})
    if "error" in observation:
        error = observation["error"]
        raise ApiError(error["code"], error["message"], error["refs"])
    observation = _copy(observation)
    try:
        validate_record("Observation", observation, "integrity_error")
    except ApiError:
        raise ApiError("integrity_error", "Captured Python source is not an Observation", [code["source"]]) from None
    value = observation.get("value", {})
    if value.get("kind") != "text" or type(value.get("value")) is not str:
        raise ApiError("integrity_error", "Captured Python source did not produce Text", [code["source"]])
    source_text = value["value"]
    source_bytes = source_text.encode("utf-8", "strict")

    capture_snapshot = runtime.inspect(code["source"])
    if "error" in capture_snapshot:
        error = capture_snapshot["error"]
        raise ApiError(error["code"], error["message"], error["refs"])
    capture = capture_snapshot["body"]
    revision = capture_snapshot["revision"]
    selection = capture.get("selection")
    capture_source = {"kind": "capture", "ref": code["source"], "revision": revision,
                      "sha256": capture.get("sha256"), "encoding": capture.get("encoding")}
    if selection is not None:
        capture_source["selection"] = selection
    if (capture.get("kind") != "capture" or capture_source not in observation.get("sources", [])
            or revision != capture.get("sha256") or capture.get("encoding") != "utf-8"):
        raise ApiError("integrity_error", "Source observation differs from its retained capture", [code["source"]])
    if hashlib.sha256(source_bytes).hexdigest() != code.get("sha256"):
        raise ApiError("integrity_error", "Captured executable digest differs from its Code", [code["source"]])
    if selection is None:
        if capture["sha256"] != code["sha256"]:
            raise ApiError("integrity_error", "Unselected capture digest differs from executable Code", [code["source"]])
    elif (type(selection) is not dict or set(selection) != {"start", "end"}
          or type(selection["start"]) is not int or type(selection["end"]) is not int
          or selection["start"] < 0 or selection["start"] > selection["end"]
          or selection["end"] - selection["start"] != len(source_text)):
        raise ApiError("integrity_error", "Selected source length differs from capture selection", [code["source"]])

    identity = {"execution": execution_ref, "closure": closure_ref, "node": node_ref,
                "definition": definition_ref, "code": code}
    sources = [capture_source,
               {"kind": "definition", "ref": definition_ref["ref"],
                "revision": definition_ref["revision"]}]
    return {"value": {"kind": "text", "value": source_text}, "sources": sources}, identity


def execute_occurrence_source(context, inputs):
    observation, identity = _read(context, inputs)
    return {"text": observation, "identity": {"kind": "json", "value": identity}}


def _member(nodes, ref, workspace):
    validate_record("Ref", ref, "integrity_error")
    member = nodes[ref["object"]]
    definition = member["instance"]["definition"]
    validate_record("DefinitionRef", definition, "integrity_error")
    if (ref["workspace"] != workspace or member["ref"] != ref
            or definition["ref"]["workspace"] != workspace):
        raise ApiError("integrity_error", "Inconsistent captured member identity")
    return member


def _wiring(request, closure, nodes, target):
    node = request["node"]
    owner_ref = target["instance"]["owner"]
    if owner_ref is None:
        raise ApiError("invalid_selection", "Expected a child of a composition", [node])
    owner = _member(nodes, owner_ref, node["workspace"])
    graph = owner["definition"]["implementation"]
    if graph["kind"] != "composition":
        raise ApiError("invalid_selection", "Input owner is not a composition", [owner_ref])
    children = owner["instance"]["children"]
    declared = {child["key"]: child["definition"] for child in graph["children"]}
    if (set(children) != set(declared) or len(declared) != len(graph["children"])
            or len({ref["object"] for ref in children.values()}) != len(children)):
        raise ApiError("integrity_error", "Ambiguous captured composition children")

    def endpoint(key, port, direction):
        ref = children[key]
        member = _member(nodes, ref, node["workspace"])
        instance = member["instance"]
        if instance["owner"] != owner_ref or instance["definition"] != declared[key]:
            raise ApiError("integrity_error", "Child differs from its captured declaration", [ref])
        declaration = ports(member["definition"]).get(port, {})
        if declaration.get("direction") != direction or declaration.get("mode") != "value":
            code = "missing_port" if direction == "in" else "integrity_error"
            raise ApiError(code, "Expected a declared value endpoint", [ref])
        return {"child": key, "node": ref, "definition": declared[key], "port": port}

    target_key = next(key for key, ref in children.items() if ref == node)
    selected = endpoint(target_key, request["port"], "in")
    owner_identity = {"node": owner_ref, "definition": owner["instance"]["definition"]}
    bindings = []
    for binding in graph["bindings"]:
        validate_record("Binding", binding, "integrity_error")
        if binding["target"] == {"child": target_key, "port": request["port"]}:
            bindings.append(binding)
    if (len({binding["order"] for binding in bindings}) != len(bindings)
            or len(bindings) > 1 and ports(target["definition"])[request["port"]]["cardinality"] != "many"):
        raise ApiError("integrity_error", "Ambiguous captured binding order or cardinality")
    rows = []
    for binding in sorted(bindings, key=lambda item: item["order"]):
        source = binding["source"]
        row = endpoint(source["child"], source["port"], "out")
        rows.append({**row, "read": binding["read"], "order": binding["order"],
                     "request": {"execution": request["execution"], "node": row["node"]}})
    value = {"execution": request["execution"], "closure": closure, "owner": owner_identity,
             "target": selected, "bindings": rows}
    sources = [{"kind": "definition", **item["definition"]} for item in [owner_identity, selected, *rows]]
    return {"value": {"kind": "json", "value": value}, "sources": sources}


def execute_occurrence_wiring(context, inputs):
    selection = _selection(context.runtime, inputs, wiring=True)
    try:
        observation = _wiring(*selection)
    except (KeyError, TypeError, StopIteration, AttributeError):
        raise ApiError("integrity_error", "Incomplete captured wiring") from None
    result = _copy({"value": observation})
    validate_record("Observation", result["value"], "integrity_error")
    return result


def _definition(code, entrypoint, outputs):
    code = detached(code)
    code["entrypoint"] = entrypoint
    return {
        "ports": [
            {"id": "request", "direction": "in", "type": _value_type("json", {}),
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            *({"id": name, "direction": "out", "type": schema,
               "cardinality": "one", "mode": "value"} for name, schema in outputs.items()),
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "read", "effects": ["local_read"]},
        "implementation": {"kind": "python", "code": code},
    }


def occurrence_source_definition(code: dict) -> dict:
    """Declare a read-only leaf for Python source pinned by an execution closure."""
    return _definition(code, "execute_occurrence_source", {
        "text": _value_type("text", {"type": "string"}), "identity": _value_type("json", {})})


def occurrence_wiring_definition(code: dict) -> dict:
    """Declare a read-only leaf for an input's direct captured bindings."""
    return _definition(code, "execute_occurrence_wiring", {"value": _value_type("json", {})})
