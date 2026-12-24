"""Read the retained Python source for a node in an execution closure."""

import hashlib

from plaina.api import ApiError, detached, validate_record
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["occurrence_source_definition", "execute_occurrence_source"]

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
        raise ApiError(code, "Occurrence source request exceeds its JSON boundary") from None


def _value_type(kind, payload):
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": kind}, "value": payload}}


def _read(context, inputs):
    bounded = _copy(inputs)
    try:
        validate_record("Observation", bounded["request"], "invalid_selection")
        request_value = bounded["request"]["value"]
        request = request_value["value"] if request_value["kind"] == "json" else None
    except (ApiError, KeyError, TypeError):
        raise ApiError("invalid_selection", "Occurrence source request must be a JSON Observation") from None
    if type(request) is not dict or set(request) != {"execution", "node"}:
        raise ApiError("invalid_selection", "Occurrence source request requires execution and node")
    execution_ref, node_ref = request["execution"], request["node"]
    try:
        validate_record("Ref", execution_ref, "invalid_selection")
        validate_record("Ref", node_ref, "invalid_selection")
    except ApiError:
        raise ApiError("invalid_selection", "Occurrence source request requires Ref values") from None

    runtime = context.runtime
    if (execution_ref["workspace"] != runtime.workspace.id
            or node_ref["workspace"] != runtime.workspace.id):
        raise ApiError("missing_reference", "Occurrence source references another workspace",
                       [execution_ref, node_ref])
    execution_snapshot = runtime.inspect(execution_ref)
    if "error" in execution_snapshot:
        error = execution_snapshot["error"]
        raise ApiError(error["code"], error["message"], error["refs"])
    execution = execution_snapshot["body"]
    if execution.get("kind") != "execution":
        raise ApiError("missing_reference", "Reference is not an execution", [execution_ref])
    closure_ref = execution.get("closure")
    closure_snapshot = runtime.inspect(closure_ref)
    if "error" in closure_snapshot:
        error = closure_snapshot["error"]
        raise ApiError(error["code"], error["message"], error["refs"])
    closure = closure_snapshot["body"]
    if closure.get("kind") != "closure":
        raise ApiError("integrity_error", "Execution closure has the wrong kind", [closure_ref])
    captured = closure.get("nodes", {}).get(node_ref["object"])
    if captured is None or captured.get("ref") != node_ref:
        raise ApiError("missing_reference", "Node is outside this execution closure", [node_ref])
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


def occurrence_source_definition(code: dict) -> dict:
    """Declare a read-only leaf for Python source pinned by an execution closure."""
    code = detached(code)
    code["entrypoint"] = "execute_occurrence_source"
    return {
        "ports": [
            {"id": "request", "direction": "in", "type": _value_type("json", {}),
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "text", "direction": "out", "type": _value_type("text", {"type": "string"}),
             "cardinality": "one", "mode": "value"},
            {"id": "identity", "direction": "out", "type": _value_type("json", {}),
             "cardinality": "one", "mode": "value"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "read", "effects": ["local_read"]},
        "implementation": {"kind": "python", "code": code},
    }
