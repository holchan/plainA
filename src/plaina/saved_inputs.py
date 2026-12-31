"""Read one admitted input without evaluating or resubmitting its producer."""

from plaina.api import ApiError, validate_record
from plaina.saved_outputs import saved_output_definition
from plaina.serialization import Limits, SerializationError, decode_json, encode_json


_REQUEST_LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def saved_input_definition(code, kind):
    """Use the saved-reader port contract with this module's retained code."""
    if type(kind) is not str or kind not in ("text", "json", "ref", "capture"):
        raise ApiError("invalid_declaration", "Unsupported saved input value kind")
    return saved_output_definition(code, kind)


def _copy(value, *, request=False):
    limits = _REQUEST_LIMITS if request else Limits()
    try:
        return decode_json(encode_json(value, limits=limits), limits=limits)
    except SerializationError as error:
        code = "invalid_selection" if request else "integrity_error"
        if error.code in ("byte_limit", "depth_limit", "value_limit"):
            code = "size_limit"
        elif error.code == "invalid_unicode":
            code = "invalid_utf8"
        raise ApiError(code, "Saved input request or observation exceeds its JSON boundary") from None


def _read(context, inputs, kind):
    request = _copy(inputs["request"]["value"]["value"], request=True)
    if (type(request) is not dict or set(request) != {"execution", "port"}
            or type(request["port"]) is not str or not request["port"]):
        raise ApiError("invalid_selection", "Specify an execution Ref and a nonempty input port")
    ref = validate_record("Ref", request["execution"], "invalid_selection")
    snapshot = context.runtime.inspect(ref)
    if type(snapshot) is dict and "error" in snapshot:
        validate_record("Failure", snapshot, "integrity_error")
        error = snapshot["error"]
        if error["code"] in ("missing_reference", "capture_missing"):
            raise ApiError("missing_reference", "Execution not found in this workspace", [ref])
        raise ApiError(error["code"], error["message"], error["refs"])

    validate_record("Snapshot", snapshot, "integrity_error")
    if snapshot["ref"] != ref:
        raise ApiError("integrity_error", "Inspection returned a different reference", [ref])
    execution = snapshot["body"]
    if type(execution) is not dict or execution.get("kind") != "execution":
        raise ApiError("invalid_selection", "Selected object is not an execution", [ref])
    validate_record("Execution", execution, "integrity_error")
    port = request["port"]
    if port not in execution["inputs"]:
        raise ApiError("missing_port", "Execution has no such admitted input", [ref])
    observation = _copy(execution["inputs"][port])
    validate_record("Observation", observation, "integrity_error")
    if observation["value"]["kind"] != kind:
        raise ApiError("invalid_result", "Saved execution input has a different value kind", [ref])
    return {"value": observation}


def execute_text(context, inputs):
    return _read(context, inputs, "text")


def execute_json(context, inputs):
    return _read(context, inputs, "json")


def execute_ref(context, inputs):
    return _read(context, inputs, "ref")


def execute_capture(context, inputs):
    return _read(context, inputs, "capture")
