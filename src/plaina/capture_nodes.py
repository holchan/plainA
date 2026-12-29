"""Explicit File capture, immutable Text publication and retained Text reads."""

import re
import sqlite3
from hashlib import sha256

from plaina.api import ApiError, DispatchRefused, detached, validate_record, validate_schema
from plaina.run_history import RunHistory
from plaina.serialization import Limits, SerializationError, decode_json, encode_json
from plaina.sources import SourceError, validate_owned_relative_path

__all__ = ["capture_definition", "execute_capture", "execute_text", "excerpt_definition",
           "execute_excerpt", "line_range_definition", "execute_line_range",
           "retain_text_definition", "execute_retain_text"]

_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_REF = {"type": "object", "required": ["workspace", "object"],
        "additionalProperties": False, "properties": {
            "workspace": {"type": "string", "minLength": 1},
            "object": {"type": "string", "minLength": 1}}}


def _tag(kind, payload):
    return {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False,
            "properties": {"kind": {"const": kind}, "value": payload}}


_JSON = _tag("json", {})
_FILE = _tag("ref", _REF)
_CAPTURE = _tag("capture", _REF)
_TEXT = _tag("text", {"type": "string"})


def _implementation(code, entrypoint):
    code = detached(code)
    if type(code) is not dict:
        raise ApiError("invalid_declaration", "Capture code requires a record")
    code["entrypoint"] = entrypoint
    return {"kind": "python", "code": code}


def capture_definition(code, operation):
    """Declare either leaf, pinning caller-supplied Code without reading a File."""
    if type(operation) is not str or operation not in ("capture", "text"):
        raise ApiError("invalid_declaration", "Unsupported capture operation")
    capturing = operation == "capture"
    return detached({
        "ports": [
            {"id": "request" if capturing else "capture", "direction": "in",
             "type": _JSON if capturing else _CAPTURE,
             "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"},
             "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": _CAPTURE if capturing else _TEXT,
             "cardinality": "one", "mode": "value"},
        ],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "explicit" if capturing else "read",
                      "effects": ["local_read", "local_commit"] if capturing else ["local_read"]},
        "implementation": _implementation(code, "execute_" + operation),
    })


def _selected_reader(code, selector, output, entrypoint):
    body = capture_definition(code, "text")
    body["ports"].insert(1, {"id": selector, "direction": "in", "type": detached(_JSON),
                             "cardinality": "one", "mode": "value"})
    body["ports"][-1]["type"] = detached(output)
    body["implementation"]["code"]["entrypoint"] = entrypoint
    return body


def excerpt_definition(code):
    """Declare a retained Text reader with a required selection-relative range."""
    return _selected_reader(code, "range", _TEXT, "execute_excerpt")


def line_range_definition(code):
    """Locate a one-based line within the retained selection for Excerpt."""
    return _selected_reader(code, "line", _JSON, "execute_line_range")


def retain_text_definition(code):
    """Declare an explicit immutable File writer with its initial capture."""
    return detached({
        "ports": [{"id": name, "direction": direction, "type": schema, "cardinality": "one",
                   "mode": "action" if name == "run" else "value"}
                  for name, direction, schema in (
                      ("run", "in", {"type": "null"}), ("content", "in", _TEXT),
                      ("relative_path", "in", _TEXT), ("file", "out", _FILE), ("capture", "out", _CAPTURE))],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": _implementation(code, "execute_retain_text"),
    })


def _detach(value):
    # Bound the complete envelope, including provenance, before copying it.
    try:
        return decode_json(encode_json(value, limits=_LIMITS), limits=_LIMITS)
    except SerializationError as error:
        code = "invalid_selection"
        if error.code in ("byte_limit", "depth_limit", "value_limit"):
            code = "size_limit"
        elif error.code in ("invalid_unicode", "invalid_utf8"):
            code = "invalid_utf8"
        raise ApiError(code, "Capture adapter rejected: " + code) from None


def _interval(value, code):
    validate_record("Selection", value, code)
    start, end = value["start"], value["end"]
    if type(start) is not int or type(end) is not int or not 0 <= start <= end:
        raise ApiError(code, "Invalid capture interval")
    return start, end


def _excerpt_selection(runtime, capture, observation):
    validate_record("Observation", observation, "invalid_selection")
    validate_schema(_JSON, observation["value"], "invalid_selection")
    start, end = _interval(observation["value"]["value"], "invalid_selection")
    snapshot = runtime.inspect(capture)
    if "error" in snapshot:
        validate_record("Failure", snapshot, "invalid_result")
        raise ApiError(snapshot["error"]["code"], "Cannot inspect capture")
    validate_record("Snapshot", snapshot, "invalid_result")
    body = snapshot["body"]
    if snapshot["ref"] != capture or body.get("kind") != "capture":
        raise ApiError("capture_missing", "Expected a retained capture")
    if "selection" not in body:
        raise ApiError("integrity_error", "Missing capture selection")
    if body["selection"] is not None:
        base, limit = _interval(body["selection"], "integrity_error")
        if end > limit - base:
            raise ApiError("invalid_selection", "Excerpt exceeds saved selection")
        start, end = base + start, base + end
    return {"start": start, "end": end}


def _line_number(observation):
    validate_record("Observation", observation, "invalid_selection")
    validate_schema(_JSON, observation["value"], "invalid_selection")
    number = observation["value"]["value"]
    if type(number) is not int or number < 1:
        raise ApiError("invalid_selection", "Expected a positive line number")
    return number


def _line_range(text, number):
    start = 0
    for ending in re.finditer(r"\r\n?|\n", text):
        if number == 1:
            return {"start": start, "end": ending.start()}
        start = ending.end()
        number -= 1
    if number == 1 and start < len(text):
        return {"start": start, "end": len(text)}
    raise ApiError("invalid_selection", "Line is outside the retained selection")


def _execute(context, inputs, operation):
    capturing = operation == "capture"
    refused = True
    try:
        inputs = _detach(inputs)
        name = "request" if capturing else "capture"
        expected = {name}
        if operation == "excerpt":
            expected.add("range")
        elif operation == "line_range":
            expected.add("line")
        if type(inputs) is not dict or set(inputs) != expected:
            raise ApiError("invalid_selection", "Invalid capture input")
        observation = inputs[name]
        validate_record("Observation", observation, "invalid_selection")
        validate_schema(_JSON if capturing else _CAPTURE,
                        observation["value"], "invalid_selection")
        payload = observation["value"]["value"]
        if capturing:
            if (type(payload) is not dict or "file" not in payload
                    or set(payload) - {"file", "selection"}):
                raise ApiError("invalid_selection", "Invalid capture request")
            request = {"kind": "file_current", **payload}
            if "selection" in request:
                _interval(request["selection"], "invalid_selection")
        else:
            request = {"kind": "capture", "capture": payload}
            if operation == "excerpt":
                request["selection"] = _excerpt_selection(context.runtime, payload, inputs["range"])
            elif operation == "line_range":
                number = _line_number(inputs["line"])
        validate_record("ReadRequest", request, "invalid_selection")
        # A thrown exception or invalid acknowledgement may follow retention.
        # Only a validated public refusal establishes that delegation refused.
        refused = False
        result = context.runtime.read(request)
        if "error" in result:
            validate_record("Failure", result, "invalid_result")
            refused = result["error"]["code"] not in ("dispatch_unknown", "interrupted")
            raise ApiError(result["error"]["code"], "Capture read refused")
        if operation == "line_range":
            validate_record("Observation", result, "invalid_result")
            validate_schema(_TEXT, result["value"], "invalid_result")
            interval = _line_range(result["value"]["value"], number)
            return _detach({"value": {"value": {"kind": "json", "value": interval},
                                      "sources": result["sources"]}})
        outputs = _detach({"value": result})
        validate_record("Observation", outputs["value"], "invalid_result")
        validate_schema(_CAPTURE if capturing else _TEXT,
                        outputs["value"]["value"], "invalid_result")
        return outputs
    except ApiError as error:
        # Public categories survive, while paths, payloads and diagnostic refs
        # from a delegated refusal never enter execution error messages.
        code = error.error["code"]
        error_type = DispatchRefused if refused else ApiError
        raise error_type(code, "Capture adapter rejected: " + code) from None


def execute_capture(context, inputs):
    """Retain one current File read; retention and execution commit separately."""
    return _execute(context, inputs, "capture")


def execute_text(context, inputs):
    """Read one retained capture without refreshing its original File."""
    return _execute(context, inputs, "text")


def execute_excerpt(context, inputs):
    """Read only the requested code points within a retained selection."""
    return _execute(context, inputs, "excerpt")


def execute_line_range(context, inputs):
    """Return the selection-relative range of one line, excluding its ending."""
    return _execute(context, inputs, "line_range")


def _publication_outputs(runtime, args, refs):
    if (set(refs) != {"file", "capture"} or refs["file"] == refs["capture"]
            or any(ref["workspace"] != args["owner"]["workspace"] for ref in refs.values())):
        raise ApiError("invalid_result", "Expected local File and capture references")
    file, capture = refs["file"], refs["capture"]
    digest = sha256(args["content"].encode("utf-8")).hexdigest()
    published, initial = runtime.inspect(file), runtime.inspect(capture)
    for snapshot in (published, initial):
        validate_record("Snapshot", snapshot, "invalid_result")
    body = published["body"]
    if (published["ref"] != file or body.get("kind") != "file" or body.get("owner") != args["owner"]
            or body.get("path") != args["relative_path"] or body.get("owned") is not True
            or body.get("immutable") is not True or body.get("encoding") != "utf-8" or body.get("sha256") != digest):
        raise ApiError("invalid_result", "File metadata differs from publication")
    if initial["ref"] != capture or initial["revision"] != digest or initial["body"] != {
            "kind": "capture", "file": file, "encoding": "utf-8", "sha256": digest,
            "selection": None, "parent": None, "derived_from": []}:
        raise ApiError("invalid_result", "Cannot verify initial File capture")
    return _detach({"file": {"kind": "ref", "value": file}, "capture": {"kind": "capture", "value": capture}})


def _publication_count(context):
    """Pending journals block catalog reads; published Files cannot be deleted."""
    if context.runtime.sources is None:
        raise ApiError("unsupported_operation", "File operations are unavailable")
    try:
        count = context.runtime.sources.query(owner=context.instance, owned=True, limit=1)["total"]
    except sqlite3.Error:
        raise ApiError("conflict", "Cannot inspect owned Files") from None
    if type(count) is not int or count < 0:
        raise ApiError("invalid_result", "Cannot verify File count")
    return count


def execute_retain_text(context, inputs):
    """Publish one literal Text value, independently of outer execution commit."""
    refused = True
    try:
        inputs = _detach(inputs)
        if type(inputs) is not dict or set(inputs) != {"content", "relative_path"}:
            raise ApiError("invalid_selection", "Expected content and relative_path")
        for observation in inputs.values():
            validate_record("Observation", observation, "invalid_selection")
            validate_schema(_TEXT, observation["value"], "invalid_selection")
        path = validate_owned_relative_path(inputs["relative_path"]["value"]["value"])
        command_id = "retain-text:" + context.execution["object"]
        args = {"owner": context.instance, "relative_path": path, "content": inputs["content"]["value"]["value"],
                "encoding": "utf-8", "immutable": True}
        before = _publication_count(context)
        refused = False
        receipt = _detach(context.runtime.invoke({"id": command_id, "op": "file.create", "args": args}))
        validate_record("Receipt", receipt, "invalid_result")
        stored = RunHistory(context.runtime.workspace).receipt(command_id)
        summary = {key: receipt[key] for key in ("command_id", "disposition", "refs", "cursor")}
        summary["error_code"] = receipt["error"]["code"] if receipt["error"] else None
        if receipt["command_id"] != command_id or stored != summary:
            raise ApiError("invalid_result", "Unverified File receipt")
        if receipt["disposition"] == "rejected":
            code = receipt["error"]["code"]
            refused = code == "path_collision" and _publication_count(context) == before
            raise ApiError(code, "File creation rejected")
        return _publication_outputs(context.runtime, args, receipt["refs"])
    except (ApiError, SourceError) as error:
        code = error.error["code"]
        error_type = DispatchRefused if refused else ApiError
        raise error_type(code, "Capture adapter rejected: " + code) from None
