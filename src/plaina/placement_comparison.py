"""Read an execution's captured definition beside its current placement."""

from plaina.api import ApiError, detached, validate_record


def placement_comparison_definition(code: dict) -> dict:
    """Declare an explicit-run, local-read comparison of one execution."""
    code = detached(code)
    validate_record("Code", code, "invalid_declaration")
    code["entrypoint"] = "execute_comparison"
    tagged_json = {"type": "object", "required": ["kind", "value"],
                   "additionalProperties": False,
                   "properties": {"kind": {"const": "json"}, "value": {}}}
    execution_input = detached(tagged_json)
    execution_input["properties"]["value"] = {
        "type": "object", "required": ["workspace", "object"],
        "additionalProperties": False,
        "properties": {"workspace": {"type": "string", "minLength": 1},
                       "object": {"type": "string", "minLength": 1}}}
    boolean_output = {"type": "object", "required": ["kind", "value"],
                      "additionalProperties": False,
                      "properties": {"kind": {"const": "json"},
                                     "value": {"type": "boolean"}}}
    return {"ports": [
        {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
         "type": {"type": "null"}},
        {"id": "execution", "direction": "in", "mode": "value", "cardinality": "one",
         "type": execution_input},
        {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
         "type": tagged_json},
        {"id": "same_definition", "direction": "out", "mode": "value", "cardinality": "one",
         "type": boolean_output}],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "read", "effects": ["local_read"]},
        "implementation": {"kind": "python", "code": code}}


def execute_comparison(context, inputs):
    """Read only the supplied execution and the instance it actually targeted."""
    if type(inputs) is not dict or set(inputs) != {"execution"}:
        raise ApiError("invalid_selection", "Comparison requires one execution reference")
    observation = inputs["execution"]
    validate_record("Observation", observation, "invalid_selection")
    tagged = observation["value"]
    if tagged["kind"] != "json":
        raise ApiError("invalid_selection", "Comparison input must be tagged JSON")
    execution_ref = tagged["value"]
    validate_record("Ref", execution_ref, "invalid_selection")

    execution_snapshot = context.runtime.inspect(execution_ref)
    _require_snapshot(execution_snapshot, execution_ref)
    execution = execution_snapshot["body"]
    validate_record("Execution", execution, "integrity_error")
    target = detached(execution["target"])
    validate_record("PortRef", target, "integrity_error")
    captured = detached(execution["definition"])
    validate_record("DefinitionRef", captured, "integrity_error")

    closure_snapshot = context.runtime.inspect(execution["closure"])
    _require_snapshot(closure_snapshot, execution["closure"])
    closure = closure_snapshot["body"]
    nodes = closure.get("nodes") if type(closure) is dict else None
    captured_node = nodes.get(target["node"]["object"]) if type(nodes) is dict else None
    if (type(captured_node) is not dict or captured_node.get("ref") != target["node"]
            or captured_node.get("instance", {}).get("definition") != captured):
        raise ApiError("integrity_error", "Execution closure does not contain its exact target")

    current_snapshot = context.runtime.inspect(target["node"])
    _require_snapshot(current_snapshot, target["node"])
    current_instance = current_snapshot["body"]
    if type(current_instance) is not dict or current_instance.get("kind") != "instance":
        raise ApiError("integrity_error", "Execution target is not a current instance")
    current = detached(current_instance.get("definition"))
    validate_record("DefinitionRef", current, "integrity_error")

    sources = _definition_sources(captured, current)
    result = {"execution": execution_ref, "target": target,
              "captured_definition": captured, "current_definition": current,
              "instance_revision": current_snapshot["revision"]}
    return {"value": {"value": {"kind": "json", "value": result}, "sources": sources},
            "same_definition": {"value": {"kind": "json", "value": captured == current},
                                "sources": sources}}


def _require_snapshot(snapshot, expected_ref):
    if type(snapshot) is not dict:
        raise ApiError("integrity_error", "Runtime inspection returned no snapshot")
    if "error" in snapshot:
        error = snapshot["error"]
        raise ApiError(error["code"], error["message"], error["refs"])
    validate_record("Snapshot", snapshot, "integrity_error")
    if snapshot["ref"] != expected_ref:
        raise ApiError("integrity_error", "Runtime inspected a different reference")


def _definition_sources(*definitions):
    sources = []
    for definition in definitions:
        source = {"kind": "definition", "ref": definition["ref"],
                  "revision": definition["revision"]}
        if source not in sources:
            sources.append(source)
    return sources
