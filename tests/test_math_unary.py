"""Unary numeric behavior through retained leaves and the real Runtime."""

from contextlib import closing
from copy import deepcopy
from decimal import Decimal
from fractions import Fraction
import hashlib
import importlib
import json
import math
from pathlib import Path
import sqlite3

import pytest

from plaina import math_nodes, math_unary, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.math_unary import absolute, negate, unary_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from test_runtime import add, binding, command, definition, edit, page, port, put, saved


def tagged(value):
    return {"kind": "json", "value": value}


def retained_code(runtime, owner, module, name):
    source = Path(module.__file__).read_bytes()
    file = command(runtime, "file.create", {
        "owner": owner, "relative_path": name, "content": source.decode("utf-8"),
        "encoding": "utf-8", "immutable": True,
    })["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    return {"source": capture, "sha256": hashlib.sha256(source).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        assert isinstance(runtime.sources, FileStore)
        assert runtime.describe()["artifact_sha256"], "Use the configured installed package"
        code = {
            "text": retained_code(runtime, root, importlib.import_module("plaina.text"), "text.py"),
            "library": retained_code(runtime, root, node_library, "node_library.py"),
            "unary": retained_code(runtime, root, math_unary, "math_unary.py"),
            "math": retained_code(runtime, root, math_nodes, "math_nodes.py"),
        }
        yield runtime, root, code


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute("SELECT count(*) FROM executions").fetchone()[0]


def state(runtime, node, value):
    return command(runtime, "state.compare_set", {
        "instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": value},
    })


def state_source(node, revision="s0"):
    return {"kind": "state", "ref": node, "revision": revision}


def definition_source(declaration):
    return {"kind": "definition", **declaration}


def build_direct_graph(runtime, root, code, operation, literal, sink_path):
    text = put(runtime, text_definition(code["text"]))
    unary = put(runtime, unary_definition(code["unary"], operation))
    number_schema = unary_definition(code["unary"], operation)["ports"][1]["type"]
    # Decode/Encode expose generic JSON ports. Narrow their ordinary declarations
    # to the numeric value this graph carries so Runtime's exact schema check
    # validates each connection before evaluation.
    decode_body = node_library.node_definition(code["library"], "decode_json")
    decode_body["ports"][-1]["type"] = deepcopy(number_schema)
    decode = put(runtime, decode_body)
    encode_body = node_library.node_definition(code["library"], "encode_json")
    encode_body["ports"][0]["type"] = deepcopy(number_schema)
    encode = put(runtime, encode_body)
    compare = put(runtime, math_nodes.math_definition(code["math"], "greater_than"))
    threshold = put(runtime, text_definition(code["text"]))
    threshold_body = node_library.node_definition(code["library"], "decode_json")
    threshold_body["ports"][-1]["type"] = deepcopy(number_schema)
    threshold_decode = put(runtime, threshold_body)
    text_schema = text_definition(code["text"])["ports"][0]["type"]
    sink_source = '''
from pathlib import Path

def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    Path(path).write_text(inputs["input"]["value"]["value"], encoding="utf-8")
    return {"value": inputs["input"]}
'''
    sink = definition(runtime, runtime.sources, sink_source, [
        port("run", "in", action=True), port("input", "in", schema=text_schema),
        port("value", schema=text_schema),
    ], behavior="explicit", effects=["local_commit"])
    refs = edit(runtime, root, [
        add("source", text, initial={"text": literal}),
        add("decode", decode), add("unary", unary), add("encode", encode),
        add("threshold_text", threshold, initial={"text": "0"}),
        add("threshold", threshold_decode), add("compare", compare),
        add("sink", sink, {"sink": str(sink_path)}),
        binding(("source", "value"), ("decode", "input")),
        binding(("decode", "value"), ("unary", "input")),
        binding(("unary", "value"), ("encode", "input")),
        binding(("unary", "value"), ("compare", "left")),
        binding(("threshold_text", "value"), ("threshold", "input")),
        binding(("threshold", "value"), ("compare", "right")),
        binding(("encode", "value"), ("sink", "input")),
    ])["refs"]
    declarations = {"text": text, "decode": decode, "unary": unary, "encode": encode,
                    "compare": compare, "threshold": threshold,
                    "threshold_decode": threshold_decode, "sink": sink}
    return refs, declarations


def explicit_request(runtime, node, command_id):
    return {"id": command_id, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": {}, "parent": None,
    }}


def assert_code_evidence(runtime, observation, declarations, modules):
    sources = observation["sources"]
    seen_definitions = {(item["ref"]["object"], item["revision"])
                        for item in sources if item["kind"] == "definition"}
    for key, declaration in declarations.items():
        assert (declaration["ref"]["object"], declaration["revision"]) in seen_definitions
        body = runtime.inspect(declaration["ref"])["body"]
        code = body["implementation"].get("code")
        if code is None:
            continue
        captured = runtime.read({"kind": "capture", "capture": code["source"]})
        expected = Path(modules[key].__file__).read_bytes().decode("utf-8")
        assert captured["value"] == {"kind": "text", "value": expected}
        assert hashlib.sha256(captured["value"]["value"].encode("utf-8")).hexdigest() == code["sha256"]


@pytest.mark.parametrize("operation,value,expected", [
    ("absolute", -9, 9), ("absolute", 2**200 + 1, 2**200 + 1),
    ("absolute", -0.0, 0.0), ("absolute", 4.25, 4.25),
    ("negate", 9, -9), ("negate", -(2**200 + 1), 2**200 + 1),
    ("negate", 0.0, -0.0), ("negate", -0.0, 0.0),
    ("negate", -4.25, 4.25),
])
def test_unary_values_preserve_builtin_types_precision_and_zero_sign(operation, value, expected):
    result = {"absolute": absolute, "negate": negate}[operation](value)
    assert result == expected
    assert type(result) is type(expected)
    if type(expected) is float and expected == 0:
        assert math.copysign(1.0, result) == math.copysign(1.0, expected)


class IntegerSubclass(int):
    pass


class FloatSubclass(float):
    pass


@pytest.mark.parametrize("operation", [absolute, negate])
@pytest.mark.parametrize("invalid", [
    True, False, None, "private-number-441", Decimal("1.5"), Fraction(3, 2),
    IntegerSubclass(3), FloatSubclass(3.5), float("nan"), float("inf"), float("-inf"),
])
def test_unary_values_reject_non_builtin_and_nonfinite_numbers_without_echo(operation, invalid):
    with pytest.raises(ApiError) as failure:
        operation(invalid)
    assert failure.value.error["code"] == "invalid_command"
    assert "private-number-441" not in str(failure.value.error)


def test_retained_entrypoints_validate_complete_observations_and_return_bounded_values():
    for execute, operand, expected_sign in (
            (math_unary.execute_absolute, -0.0, 1.0),
            (math_unary.execute_negate, 0.0, -1.0)):
        inputs = {"input": {"value": tagged(operand), "sources": []}}
        result = execute(None, inputs)
        assert type(result["value"]["value"]) is float
        assert result["value"]["value"] == 0.0
        assert math.copysign(1.0, result["value"]["value"]) == expected_sign
    too_deep = None
    for _ in range(64):
        too_deep = [too_deep]
    invalid_inputs = [
        {"wrong": {"value": tagged(1), "sources": []}},
        {"input": {"value": {"kind": "text", "value": "private-number-441"}, "sources": []}},
        {"input": {"value": tagged(True), "sources": []}},
        {"input": {"value": tagged(1), "sources": [None] * 100_001}},
        {"input": {"value": tagged(1), "sources": ["x" * (1_048_576 + 1)]}},
        {"input": {"value": tagged(1), "sources": too_deep}},
    ]
    expected = ["invalid_command", "invalid_command", "invalid_command",
                "size_limit", "size_limit", "size_limit"]
    for inputs, code in zip(invalid_inputs, expected):
        with pytest.raises(ApiError) as failure:
            math_unary.execute_absolute(None, inputs)
        assert failure.value.error["code"] == code
        assert "private-number-441" not in str(failure.value.error)


def test_unary_declarations_are_detached_pure_and_reject_other_operations():
    code = {"source": {"workspace": "work", "object": "capture"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    first = unary_definition(code, "absolute")
    second = unary_definition(code, "negate")
    assert code == original
    assert first["ports"] == [
        port("run", "in", action=True),
        port("input", "in", schema={"type": "object", "required": ["kind", "value"],
            "additionalProperties": False, "properties": {"kind": {"const": "json"},
                                                              "value": {"type": "number"}}}),
        port("value", schema=first["ports"][1]["type"]),
    ]
    assert first["implementation"]["code"]["entrypoint"] == "execute_absolute"
    assert second["implementation"]["code"]["entrypoint"] == "execute_negate"
    assert first["defaults"] == {}
    assert first["state"] == {"schema": {"type": "object", "additionalProperties": False},
                              "initial": {}}
    assert first["execution"] == {"behavior": "pure", "effects": []}
    first["ports"][1]["type"]["properties"]["value"]["type"] = "string"
    first["implementation"]["code"]["source"]["object"] = "mutated"
    assert second["ports"][1]["type"]["properties"]["value"] == {"type": "number"}
    assert second["implementation"]["code"]["source"] == original["source"]
    for operation in ("add", "", None, True, []):
        with pytest.raises(ApiError) as failure:
            unary_definition(code, operation)
        assert failure.value.error["code"] == "invalid_declaration"


@pytest.mark.parametrize("operation,literal,expected,comparison", [
    ("absolute", "-9007199254740993", "9007199254740993", True),
    ("negate", "0.0", "-0.0", False),
])
def test_retained_graph_persists_revisions_outputs_and_corrects_malformed_values(
        host, tmp_path, operation, literal, expected, comparison):
    runtime, root, code = host
    sink_path = tmp_path / "sink.json"
    refs, declarations = build_direct_graph(runtime, root, code, operation, literal, sink_path)
    modules = {"text": importlib.import_module("plaina.text"),
               "decode": node_library, "unary": math_unary, "encode": node_library}
    original_revision = runtime.inspect(refs["source"])["body"]["state_revision"]

    # Graph edits and value previews resolve the real retained Text -> Decode ->
    # unary -> Encode path and a comparison consumer without creating executions.
    preview = runtime.evaluate({"node": refs["encode"], "port": "value"})
    assert preview["value"] == {"kind": "text", "value": expected}
    compared = runtime.evaluate({"node": refs["compare"], "port": "value"})
    assert compared["value"] == tagged(comparison)
    assert execution_count(runtime) == 0
    assert not sink_path.exists()
    assert state_source(refs["source"], original_revision) in preview["sources"]
    for name in ("text", "decode", "unary", "encode"):
        assert definition_source(declarations[name]) in preview["sources"]

    original_request = explicit_request(runtime, refs["encode"], "unary-original")
    original_receipt = runtime.invoke(original_request)
    assert original_receipt["error"] is None
    original_saved = saved(runtime, original_receipt)
    assert original_saved["value"] == {"kind": "text", "value": expected}
    original_body = runtime.inspect(original_receipt["refs"]["execution"])["body"]
    assert original_body["status"] == "succeeded"
    assert original_body["dispatch"] == "not_dispatched"
    assert original_body["inputs"]["input"]["value"] == tagged(
        2**53 + 1 if operation == "absolute" else -0.0)
    assert state_source(refs["source"], original_revision) in original_body["inputs"]["input"]["sources"]
    used_declarations = {key: declarations[key] for key in ("text", "decode", "unary", "encode")}
    assert_code_evidence(runtime, original_saved, used_declarations, modules)
    assert execution_count(runtime) == 1
    assert not sink_path.exists()

    # A current state revision affects the next calculation, never the saved one.
    replacement = "-0.0" if operation == "absolute" else "9007199254740993"
    state(runtime, refs["source"], replacement)
    changed_revision = runtime.inspect(refs["source"])["body"]["state_revision"]
    assert changed_revision != original_revision
    next_preview = runtime.evaluate({"node": refs["encode"], "port": "value"})
    next_expected = "0.0" if operation == "absolute" else "-9007199254740993"
    assert next_preview["value"] == {"kind": "text", "value": next_expected}
    assert state_source(refs["source"], changed_revision) in next_preview["sources"]
    assert saved(runtime, original_receipt) == original_saved
    assert execution_count(runtime) == 1

    # A malformed typed value is rejected before an execution record or output;
    # correcting its source creates a separate explicit successful occurrence.
    state(runtime, refs["source"], "false")
    rejected = runtime.invoke(explicit_request(runtime, refs["encode"], "unary-malformed"))
    assert rejected["disposition"] == "rejected"
    assert rejected["error"]["code"] == "invalid_result"
    assert "execution" not in rejected["refs"]
    assert "false" not in str(rejected["error"])
    assert execution_count(runtime) == 1
    correction = "12.5" if operation == "absolute" else "-12.5"
    state(runtime, refs["source"], correction)
    corrected_request = explicit_request(runtime, refs["encode"], "unary-corrected")
    corrected_receipt = runtime.invoke(corrected_request)
    assert corrected_receipt["error"] is None
    corrected = saved(runtime, corrected_receipt)
    assert corrected["value"] == {"kind": "text", "value": "12.5"}
    assert execution_count(runtime) == 2
    assert not sink_path.exists()

    # Read the persisted body independently, close and reopen, and replay the
    # original command. The connected effect sink remains untouched by value use.
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        row = database.execute("SELECT body FROM objects WHERE id=?",
            (original_receipt["refs"]["execution"]["object"],)).fetchone()
        assert json.loads(row[0]) == original_body
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        assert reopened.invoke(original_request) == original_receipt
        assert saved(reopened, original_receipt) == original_saved
        assert saved(reopened, corrected_receipt) == corrected
        assert reopened.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": "12.5"}
        assert execution_count(reopened) == 2
        assert not sink_path.exists()
        sink_receipt = reopened.invoke(explicit_request(reopened, refs["sink"], "sink-explicit"))
        assert sink_receipt["error"] is None
        assert sink_path.read_text(encoding="utf-8") == "12.5"
        assert execution_count(reopened) == 3


def test_unicode_adjacent_json_composes_through_selection_and_absolute(host):
    runtime, root, code = host
    text = put(runtime, text_definition(code["text"]))
    decode = put(runtime, node_library.node_definition(code["library"], "decode_json"))
    number_schema = unary_definition(code["unary"], "absolute")["ports"][1]["type"]
    select_body = node_library.node_definition(code["library"], "select")
    select_body["ports"][-1]["type"] = deepcopy(number_schema)
    select = put(runtime, select_body)
    unary = put(runtime, unary_definition(code["unary"], "absolute"))
    encode_body = node_library.node_definition(code["library"], "encode_json")
    encode_body["ports"][0]["type"] = deepcopy(number_schema)
    encode = put(runtime, encode_body)
    refs = edit(runtime, root, [
        add("source", text, initial={"text": '{"label":"café 🧭","amount":-12.5}'}),
        add("decode", decode), add("select", select, {"path": tagged(["amount"])}),
        add("unary", unary), add("encode", encode),
        binding(("source", "value"), ("decode", "input")),
        binding(("decode", "value"), ("select", "input")),
        binding(("select", "value"), ("unary", "input")),
        binding(("unary", "value"), ("encode", "input")),
    ])["refs"]
    preview = runtime.evaluate({"node": refs["encode"], "port": "value"})
    assert preview["value"] == {"kind": "text", "value": "12.5"}
    assert any(source["kind"] == "state" and source["ref"] == refs["source"]
               for source in preview["sources"])
    assert execution_count(runtime) == 0
