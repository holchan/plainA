"""Explicit current-File capture and read-only retained Text leaves."""

from plaina.api import ApiError, DispatchRefused, detached, validate_record, validate_schema
from plaina.serialization import Limits, SerializationError, decode_json, encode_json

__all__ = ["capture_definition", "execute_capture", "execute_text"]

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
_CAPTURE = _tag("capture", _REF)
_TEXT = _tag("text", {"type": "string"})


def capture_definition(code, operation):
    """Declare either leaf, pinning caller-supplied Code without reading a File."""
    if type(operation) is not str or operation not in ("capture", "text"):
        raise ApiError("invalid_declaration", "Unsupported capture operation")
    code = detached(code)
    if type(code) is not dict:
        raise ApiError("invalid_declaration", "Capture code requires a record")
    code["entrypoint"] = "execute_" + operation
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
        "implementation": {"kind": "python", "code": code},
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


def _execute(context, inputs, capturing):
    refused = True
    try:
        inputs = _detach(inputs)
        name = "request" if capturing else "capture"
        if type(inputs) is not dict or set(inputs) != {name}:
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
        else:
            # Omit selection: the retained identity owns its saved interval.
            request = {"kind": "capture", "capture": payload}
        validate_record("ReadRequest", request, "invalid_selection")
        if "selection" in request:
            selection = request["selection"]
            if (any(type(selection[key]) is not int for key in ("start", "end"))
                    or selection["start"] > selection["end"]):
                raise ApiError("invalid_selection", "Invalid capture interval")
        # A thrown exception or invalid acknowledgement may follow retention.
        # Only a validated public refusal establishes that delegation refused.
        refused = False
        result = context.runtime.read(request)
        if "error" in result:
            validate_record("Failure", result, "invalid_result")
            refused = result["error"]["code"] not in ("dispatch_unknown", "interrupted")
            raise ApiError(result["error"]["code"], "Capture read refused")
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
    return _execute(context, inputs, True)


def execute_text(context, inputs):
    """Read one retained capture without refreshing its original File."""
    return _execute(context, inputs, False)
