"""Read an ordered selection of retained JSON observations without dispatch."""

from plaina import saved_outputs
from plaina.api import ApiError, encode, validate_record
from plaina.definitions import ports
from plaina.serialization import Limits, SerializationError, decode_json, encode_json


_REQUEST = Limits(max_bytes=65536, max_depth=16, max_values=16384)
_RESULT = Limits()


def saved_output_report_definition(code):
    """Declare a local read with a JSON list input and a JSON report output."""
    definition = saved_outputs.saved_output_definition(code, "json")
    ports(definition)["request"]["id"] = "requests"
    definition["implementation"]["code"]["entrypoint"] = "execute_report"
    return definition


def _selections(inputs, workspace):
    inputs = decode_json(encode_json(inputs, limits=_REQUEST), limits=_REQUEST)
    if type(inputs) is not dict or set(inputs) != {"requests"}:
        raise ApiError("invalid_selection", "Expected one requests input")
    validate_record("Observation", inputs["requests"], "invalid_selection")
    tagged = inputs["requests"]["value"]
    selections = tagged["value"]
    if tagged["kind"] != "json" or type(selections) is not list or not selections:
        raise ApiError("invalid_selection", "Expected a nonempty JSON list of saved outputs")
    if len(selections) > 32:
        raise ApiError("size_limit", "Select at most 32 saved outputs")
    for selection in selections:
        if type(selection) is not dict or set(selection) != {"execution", "port"}:
            raise ApiError("invalid_selection", "Each selection requires only execution and port")
        validate_record("ReadRequest", {"kind": "execution_output", **selection}, "invalid_selection")
        if selection["execution"]["workspace"] != workspace:
            raise ApiError("missing_reference", "Execution belongs to another workspace", [selection["execution"]])
    return selections


def execute_report(context, inputs):
    """Preflight every selector before reading, then return all rows or an error."""
    try:
        selections = _selections(inputs, context.runtime.workspace.id)
        rows = []
        sources = {}
        remaining = _RESULT.max_bytes
        for selection in selections:
            request = {"value": {"kind": "json", "value": selection}, "sources": []}
            observation = saved_outputs.execute_json(context, {"request": request})["value"]
            row = {**selection, "observation": observation}
            remaining -= len(encode_json(row, limits=_RESULT))
            if remaining < 0:
                raise ApiError("size_limit", "Selected saved outputs exceed the report byte limit")
            rows.append(row)
            for source in observation["sources"]:
                sources[encode(source)] = source
        report = {"value": {"kind": "json", "value": rows}, "sources": list(sources.values())}
        outputs = {"value": report}
        encode_json(outputs, limits=_RESULT)
        return outputs
    except SerializationError as error:
        if error.code in {"invalid_unicode", "invalid_utf8"}:
            code = "invalid_utf8"
        elif error.code in {"byte_limit", "depth_limit", "value_limit", "number_limit"}:
            code = "size_limit"
        else:
            code = "invalid_selection"
        raise ApiError(code, "Saved output report requires bounded, strict JSON") from None
