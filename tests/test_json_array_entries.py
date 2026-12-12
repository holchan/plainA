"""Original array positions at strict JSON and installed persistence boundaries."""

from contextlib import contextmanager
from copy import deepcopy
import importlib
import math
from pathlib import Path
import sys

import pytest

import plaina.json_entries as entries
import plaina.json_filter as filtering
import plaina.json_projection as projection
import plaina.node_library as library
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, SerializationError, encode_json
from test_json_entries import (
    DictSubclass, IntSubclass, ListSubclass, StringSubclass, change_state, code,
    database_rows, evaluate, execution_count, nested, rejects, request, tagged,
)
from test_runtime import add, binding, edit, page, put, saved


LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
ORIGINAL = [{"index": 0, "value": "b"}, {"index": 1, "value": None},
            {"index": 2, "value": "b"}]
EDITED = [{"index": 0, "value": "b"}, {"index": 1, "value": "b"}]


@contextmanager
def array_calls():
    """Observe captured code execution without replacing validation or storage."""
    calls = []
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and frame.f_code.co_name == "array_entries":
            calls.append(frame.f_code.co_filename)

    sys.setprofile(observe)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def test_literal_positions_empty_and_full_nested_detachment():
    assert entries.array_entries(["b", None, "b"]) == ORIGINAL
    assert entries.array_entries([]) == []
    shared = {"__proto__": [{"a/b": [None, False, 0, 1.0, 0.0, -0.0]}],
              "$ref": "missing/source", "e\u0301": "\u00e9\U0001f680"}
    values = [shared, shared]
    result = entries.array_entries(values)
    expected = [
        {"index": 0, "value": {"__proto__": [{"a/b": [None, False, 0, 1.0, 0.0, -0.0]}],
                               "$ref": "missing/source", "e\u0301": "\u00e9\U0001f680"}},
        {"index": 1, "value": {"__proto__": [{"a/b": [None, False, 0, 1.0, 0.0, -0.0]}],
                               "$ref": "missing/source", "e\u0301": "\u00e9\U0001f680"}},
    ]
    assert result == expected
    assert all(type(row) is dict and set(row) == {"index", "value"}
               and type(row["index"]) is int for row in result)
    numbers = result[0]["value"]["__proto__"][0]["a/b"]
    assert [type(v) for v in numbers] == [type(None), bool, int, float, float, float]
    assert math.copysign(1, numbers[4]) == 1 and math.copysign(1, numbers[5]) == -1
    numbers.append("result change")
    assert result[1] == expected[1] and shared == expected[1]["value"]
    shared["__proto__"].clear()
    assert result[1] == expected[1]
    assert entries.execute_array_entries(None, {"input": {"value": tagged(["b", None, "b"]),
                                                           "sources": []}}) == {"value": tagged(ORIGINAL)}


class FloatSubclass(float):
    pass


@pytest.mark.parametrize("value", [
    None, False, 0, 1.0, "private-payload", {}, (), ListSubclass(),
    ["b", {"later": object()}], ["b", {"later": (0,)}], ["b", b"private-payload"],
    ["b", {1: 0}], ["b", {StringSubclass("x"): 0}], ["b", DictSubclass()],
    ["b", ListSubclass()], ["b", StringSubclass("private-payload")],
    ["b", IntSubclass(1)], ["b", FloatSubclass(0)], ["b", set()],
    ["b", float("nan")], ["b", float("inf")], ["b", {"later": float("-inf")}],
])
def test_complete_input_rejects_later_and_nested_unsupported_values(value):
    rejects(entries.array_entries, value, "invalid_command")


@pytest.mark.parametrize("value", [["b", "\ud800"], ["b", {"later": ["\udfff"]}],
                                    ["b", {"\ud800": None}]])
def test_complete_unicode_validation_is_payload_free(value):
    rejects(entries.array_entries, value, "invalid_utf8")


def test_cycles_are_refused_atomically():
    cycle = []
    cycle.append(cycle)
    rejects(entries.array_entries, cycle, "invalid_command")
    rejects(entries.array_entries, ["b", {"later": cycle}], "invalid_command")


@pytest.mark.parametrize("value", [
    [None] * 1025, ["b", "a" * 65536], ["b", nested(16)], ["b", [0] * 16384],
    pytest.param(["b", 10 ** 5000], id="integer-conversion-limit"),
])
def test_complete_input_limits(value):
    rejects(entries.array_entries, value, "size_limit")


@pytest.mark.parametrize("member", ["a" * 65500, nested(14), [0] * 16375],
                         ids=["bytes", "depth", "values"])
def test_complete_expanded_tagged_result_limits(member):
    value = [member]
    assert encode_json(value, limits=LIMITS)
    expected = [{"index": 0, "value": member}]
    with pytest.raises(SerializationError):
        encode_json(tagged(expected), limits=LIMITS)
    rejects(entries.array_entries, value, "size_limit")


def test_inclusive_limits_and_tag_overhead():
    result = entries.array_entries([None] * 1024)
    assert len(result) == 1024 and result[0] == {"index": 0, "value": None}
    assert result[-1] == {"index": 1023, "value": None}
    # Independent literal serialization supplies the exact wrapper byte cost.
    overhead = len(b'{"kind":"json","value":[{"index":0,"value":""}]}')
    member = "a" * (65536 - overhead)
    expected = [{"index": 0, "value": member}]
    assert len(encode_json(tagged(expected), limits=LIMITS)) == 65536
    assert entries.array_entries([member]) == expected
    # The untagged rows still fit; adding the public result tag must refuse.
    oversized = [{"index": 0, "value": member + "a"}]
    assert encode_json(oversized, limits=LIMITS)
    rejects(entries.array_entries, [member + "a"], "size_limit")
    assert entries.array_entries([nested(13)]) == [{"index": 0, "value": nested(13)}]
    assert entries.array_entries([[0] * 16374]) == [{"index": 0, "value": [0] * 16374}]


@pytest.mark.parametrize("inputs", [{}, {"input": None}, {"input": {}},
    {"input": {"value": {"kind": "text", "value": []}}},
    {"input": {"value": {"value": []}}},
    {"input": {"value": {"kind": "json", "value": [], "extra": 0}}}])
def test_direct_leaf_rejects_malformed_observations(inputs):
    rejects(lambda value: entries.execute_array_entries(None, value), inputs, "invalid_command")


def test_installed_candidate_declaration_and_source_digests(tmp_path):
    candidate = Path(__file__).resolve().parents[1] / "src" / "plaina" / "json_entries.py"
    installed = Path(entries.__file__).resolve()
    assert installed != candidate and installed.read_bytes() == candidate.read_bytes()
    with open_workspace(tmp_path / "workspace") as runtime, array_calls() as calls:
        root = page(runtime)
        captured = code(runtime, root, entries)
        before = database_rows(runtime)
        body = entries.entries_definition(captured, "array_entries")
        existing = entries.entries_definition(captured, "entries")
        existing["implementation"]["code"]["entrypoint"] = "execute_array_entries"
        assert body == existing
        schema = library.node_definition(captured, "decode_json")["ports"][-1]["type"]
        assert body["ports"] == [
            {"id": "input", "direction": "in", "type": schema, "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"}, "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": schema, "cardinality": "one", "mode": "value"}]
        assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["implementation"]["code"] == {**captured, "entrypoint": "execute_array_entries"}
        body["implementation"]["code"]["source"]["object"] = "changed"
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
        assert entries.entries_definition(captured, "array_entries") == existing
        assert database_rows(runtime) == before and calls == []
        valid_body = entries.entries_definition(captured, "array_entries")
        declaration = put(runtime, valid_body)
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            invalid = deepcopy(valid_body)
            invalid["implementation"]["code"][field] = "f" * 64
            receipt = runtime.invoke({"id": "refuse-" + field, "op": "definition.put", "args": {"body": invalid}})
            assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
            assert receipt["refs"] == {} and runtime.inspect(declaration["ref"])["body"] == valid_body
        assert calls == [] and execution_count(runtime) == 0


def workflow(runtime, document):
    root = page(runtime)
    modules = {"text": importlib.import_module("plaina.text"), "decode": library,
               "array": entries, "filter": filtering, "project": projection}
    captures = {name: code(runtime, root, module) for name, module in modules.items()}
    definitions = {
        "text": put(runtime, text_definition(captures["text"])),
        "decode": put(runtime, library.node_definition(captures["decode"], "decode_json")),
        "array": put(runtime, entries.entries_definition(captures["array"], "array_entries")),
        "filter": put(runtime, filtering.filter_definition(captures["filter"])),
        "project": put(runtime, projection.projection_definition(captures["project"]))}
    edits = [add("text", definitions["text"], initial={"text": document}),
             add("decode", definitions["decode"]), add("array", definitions["array"]),
             add("filter", definitions["filter"], {"path": tagged(["value"]), "equals": tagged("b")}),
             add("project", definitions["project"], {"path": tagged(["index"])})]
    for source, target in (("text", "decode"), ("decode", "array"),
                           ("array", "filter"), ("filter", "project")):
        edits.append(binding((source, "value"), (target, "input")))
    nodes = edit(runtime, root, edits)["refs"]
    return nodes, definitions, captures


def test_installed_editable_composition_retains_positions_and_provenance(tmp_path):
    workspace = tmp_path / "workspace"
    retained = []
    with array_calls() as calls:
        with open_workspace(workspace) as runtime:
            nodes, definitions, captures = workflow(runtime, '["b",null,"b"]')
            assert calls == [] and execution_count(runtime) == 0
            before = database_rows(runtime)
            assert evaluate(runtime, nodes["array"])["value"] == tagged(ORIGINAL)
            assert evaluate(runtime, nodes["project"])["value"] == tagged([0, 2])
            assert database_rows(runtime) == before and execution_count(runtime) == 0
            for generation, rows, positions, literal in (
                ("original", ORIGINAL, [0, 2], ["b", None, "b"]),
                ("edited", EDITED, [0, 1], ["b", "b"]),
            ):
                if generation == "edited":
                    count = execution_count(runtime)
                    call_count = len(calls)
                    change_state(runtime, nodes["text"], {"text": '["b","b"]'})
                    assert execution_count(runtime) == count and len(calls) == call_count
                state_source = {"kind": "state", "ref": nodes["text"],
                                "revision": runtime.inspect(nodes["text"])["body"]["state_revision"]}
                def_source = lambda name: {"kind": "definition", **definitions[name]}
                consumed = [state_source, def_source("text"), def_source("decode")]
                for name, expected in (("array", rows), ("project", positions)):
                    submitted = request(runtime, nodes[name], generation + "-" + name)
                    receipt = runtime.invoke(submitted)
                    assert receipt["disposition"] == "accepted" and receipt["error"] is None
                    result = saved(runtime, receipt)
                    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
                    assert execution["status"] == "succeeded" and execution["error"] is None
                    assert execution["definition"] == definitions[name]
                    assert execution["outputs"] == {"value": result} and result["value"] == tagged(expected)
                    if name == "array":
                        assert execution["inputs"] == {"input": {"value": tagged(literal), "sources": consumed}}
                        assert result["sources"] == consumed + [def_source("array")]
                    else:
                        assert execution["inputs"]["input"] == {
                            "value": tagged([rows[0], rows[-1]]),
                            "sources": consumed + [def_source("array"), def_source("filter")]}
                        assert result["sources"] == consumed + [def_source("array"), def_source("filter"),
                                                                  def_source("project")]
                    closure = runtime.inspect(execution["closure"])["body"]
                    for key, node in nodes.items():
                        if key in definitions:
                            captured_node = closure["nodes"][node["object"]]
                            assert captured_node["instance"]["definition"] == definitions[key]
                            assert captured_node["definition"] == runtime.inspect(definitions[key]["ref"])["body"]
                    graph = closure["nodes"][nodes["composition"]["object"]]["definition"]["implementation"]
                    assert graph["bindings"] == [
                        binding((source, "value"), (target, "input"))["binding"]
                        for source, target in (("text", "decode"), ("decode", "array"),
                                               ("array", "filter"), ("filter", "project"))]
                    retained.append((submitted, receipt, result, execution, closure))
                assert execution_count(runtime) == (2 if generation == "original" else 4)
            assert retained[0][2]["sources"][0] != retained[2][2]["sources"][0]
            for name, capture in captures.items():
                body = runtime.inspect(definitions[name]["ref"])["body"]
                assert {key: body["implementation"]["code"][key] for key in capture if key != "entrypoint"} == {
                    key: value for key, value in capture.items() if key != "entrypoint"}
            before, call_count = database_rows(runtime), len(calls)
            for submitted, receipt, result, execution, closure in retained:
                assert runtime.invoke(submitted) == receipt and saved(runtime, receipt) == result
                assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
            assert database_rows(runtime) == before and len(calls) == call_count
        with open_workspace(workspace) as runtime:
            before, call_count = database_rows(runtime), len(calls)
            for submitted, receipt, result, execution, closure in retained:
                assert runtime.invoke(submitted) == receipt and saved(runtime, receipt) == result
                assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
                assert runtime.inspect(execution["closure"])["body"] == closure
            assert execution_count(runtime) == 4 and database_rows(runtime) == before
            assert len(calls) == call_count


@pytest.mark.parametrize("document,payload,error", [
    ('{"private-payload":false}', {"private-payload": False}, "invalid_command"),
    ('["b","' + "a" * 65500 + '"]', ["b", "a" * 65500], "size_limit"),
], ids=["wrong-container", "expanded-output-overflow"])
def test_failed_direct_occurrence_needs_fresh_command_after_correction(tmp_path, document, payload, error):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        nodes, definitions, captures = workflow(runtime, document)
        before = database_rows(runtime)
        expected_error = {"code": error, "message": "JSON entry conversion rejected: " + error,
                          "refs": [], "evidence": []}
        assert evaluate(runtime, nodes["array"])["error"] == expected_error
        assert database_rows(runtime) == before and execution_count(runtime) == 0
        submitted = request(runtime, nodes["array"], "invalid-array")
        receipt = runtime.invoke(submitted)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == expected_error
        assert failed["inputs"]["input"]["value"] == tagged(payload)
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        change_state(runtime, nodes["text"], {"text": '["b",null,"b"]'})
        with array_calls() as calls:
            assert runtime.invoke(submitted) == receipt and calls == []
        assert execution_count(runtime) == 1
        fresh_request = request(runtime, nodes["array"], "corrected-array")
        fresh = runtime.invoke(fresh_request)
        result = saved(runtime, fresh)
        assert result["value"] == tagged(ORIGINAL)
        assert result["sources"][0] != failed["inputs"]["input"]["sources"][0]
        assert execution_count(runtime) == 2
    with open_workspace(workspace) as runtime, array_calls() as calls:
        before = database_rows(runtime)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, fresh) == result
        assert runtime.invoke(submitted) == receipt and runtime.invoke(fresh_request) == fresh
        assert database_rows(runtime) == before and execution_count(runtime) == 2 and calls == []
