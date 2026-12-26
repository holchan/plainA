"""Find direct uses of one published definition revision on a selected page."""

from plaina.api import ApiError, detached, validate_record
from plaina.catalog import DefinitionCatalog
from plaina.serialization import Limits, SerializationError, encode_json


_REQUEST_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_JSON = {"type": "object", "required": ["kind", "value"],
         "additionalProperties": False, "properties": {"kind": {"const": "json"}, "value": {}}}


def definition_uses_definition(code):
    """Declare an ordinary local read with the caller's retained source pin."""
    code = detached(code)
    if type(code) is not dict:
        raise ApiError("invalid_declaration", "Expected a retained Code record")
    code["entrypoint"] = "execute_definition_uses"
    validate_record("Code", code, "invalid_declaration")
    return detached({
        "ports": [
            {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
             "type": {"type": "null"}},
            {"id": "request", "direction": "in", "mode": "value", "cardinality": "one",
             "type": _JSON},
            {"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
             "type": _JSON},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "read", "effects": ["local_read"]},
        "implementation": {"kind": "python", "code": code},
    })


def _check_size(value, limits, code="invalid_selection"):
    try:
        encode_json(value, limits=limits)
    except SerializationError as error:
        if error.code in ("byte_limit", "depth_limit", "value_limit", "number_limit"):
            raise ApiError("size_limit", "Definition use data exceeds read limits") from None
        raise ApiError(code, "Definition use data must be strict JSON") from None


def _placements(body, composition, definition):
    graph = body.get("graph")
    instances = body.get("children")
    if (type(graph) is not dict or graph.get("kind") != "composition"
            or type(graph.get("children")) is not list or type(instances) is not dict):
        raise ApiError("integrity_error", "Incomplete composition snapshot", [composition])
    validate_record("Revision", body.get("graph_revision"), "integrity_error")
    remaining = dict(instances)
    seen = {composition["object"]}
    matches = []
    for child in graph["children"]:
        validate_record("Child", child, "integrity_error")
        key = child["key"]
        if key not in remaining:
            raise ApiError("integrity_error", "Composition child mapping is incomplete", [composition])
        instance = remaining.pop(key)
        validate_record("Ref", instance, "integrity_error")
        if (instance["workspace"] != composition["workspace"]
                or instance["object"] in seen
                or child["definition"]["ref"]["workspace"] != composition["workspace"]):
            raise ApiError("integrity_error", "Invalid direct child mapping", [composition])
        seen.add(instance["object"])
        if child["definition"] == definition:
            matches.append({"key": key, "instance": instance, "definition": child["definition"]})
    if remaining:
        raise ApiError("integrity_error", "Composition child mapping is incomplete", [composition])
    return {"composition": composition, "graph_revision": body["graph_revision"], "matches": matches}


def execute_definition_uses(context, inputs):
    """Validate an exact revision, inspect one page, then join its direct children."""
    if type(inputs) is not dict or set(inputs) != {"request"}:
        raise ApiError("invalid_selection", "Expected one definition-use request")
    observation = validate_record("Observation", inputs["request"], "invalid_selection")
    tagged = observation["value"]
    _check_size(tagged, _REQUEST_LIMITS)
    request = tagged["value"]
    if (tagged["kind"] != "json" or type(request) is not dict
            or set(request) != {"composition", "definition"}):
        raise ApiError("invalid_selection", "Expected a composition and definition revision")
    request = detached(request)
    composition = validate_record("Ref", request["composition"], "invalid_selection")
    definition = request["definition"]
    runtime = context.runtime
    if composition["workspace"] != runtime.workspace.id:
        raise ApiError("missing_reference", "Foreign composition", [composition])
    DefinitionCatalog(runtime.workspace).inspect(definition)
    snapshot = runtime.inspect(composition)
    if "error" in snapshot:
        error = snapshot["error"]
        raise ApiError(error["code"], error["message"], error["refs"])
    body = snapshot.get("body")
    if (snapshot.get("ref") != composition or type(body) is not dict
            or body.get("kind") != "instance" or body.get("implementation_kind") != "composition"):
        raise ApiError("invalid_selection", "Select a composition instance", [composition])
    result = {"kind": "json", "value": _placements(body, composition, definition)}
    _check_size(result, _REQUEST_LIMITS, "invalid_result")
    return {"value": result}
