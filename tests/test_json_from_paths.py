"""Independent literal reconstruction oracles and installed Runtime evidence."""

from contextlib import contextmanager
from copy import deepcopy
import importlib
import json
import math
from pathlib import Path
import sys

import pytest

from plaina.definitions import text_definition
import plaina.json_leaf_paths as paths
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits, SerializationError, encode_json
from test_json_leaf_paths import (capture, change_state, database_rows, evaluate,
    execution_count, refused, request, sink_definition, tagged)
from test_runtime import add, binding, edit, page, put, saved


RECORDS = [{"path": ["b", 1, "x"], "value": False}, {"path": ["a"], "value": []},
           {"path": ["b", 0], "value": None}, {"path": ["c"], "value": {}}]
DOCUMENT = {"a": [], "b": [None, {"x": False}], "c": {}}
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def test_literal_unordered_nested_document_and_root_array():
    for records in (RECORDS, list(reversed(RECORDS)), RECORDS[1:] + RECORDS[:1]):
        assert paths.document_from_paths(records) == DOCUMENT
    assert paths.document_from_paths([
        {"path": [2], "value": {}}, {"path": [1, "x"], "value": False},
        {"path": [0], "value": None}]) == [None, {"x": False}, {}]
    assert paths.document_from_paths([
        {"path": ["a/b", "__proto__"], "value": "東京\x00🚀"},
        {"path": ["", "0"], "value": []}, {"path": ["0"], "value": "é"}]) == {
            "a/b": {"__proto__": "東京\x00🚀"}, "": {"0": []}, "0": "é"}
    assert paths.document_from_paths([{"path": ["0"], "value": 1}]) == {"0": 1}
    assert paths.document_from_paths([{"path": [0], "value": 1}]) == [1]


def test_root_terminals_types_signed_zero_and_independence():
    for value in (None, False, True, 0, 1, 1.0, -0.0, 0.0, "", "é", [], {}):
        actual = paths.document_from_paths([{"path": [], "value": value}])
        assert actual == value and type(actual) is type(value)
        if type(value) is float:
            assert math.copysign(1, actual) == math.copysign(1, value)
    result = paths.document_from_paths([
        {"path": [3], "value": -0.0}, {"path": [0], "value": None},
        {"path": [2], "value": 0}, {"path": [1], "value": False},
        {"path": [4], "value": 0.0}])
    assert [type(value) for value in result] == [type(None), bool, int, float, float]
    assert math.copysign(1, result[3]) == -1 and math.copysign(1, result[4]) == 1
    shared = []
    records = [{"path": ["left"], "value": shared}, {"path": ["right"], "value": shared}]
    actual = paths.document_from_paths(records)
    actual["left"].append("result edit")
    assert actual["right"] == [] and shared == []
    shared.append("caller edit")
    records[1]["path"].append("new key")
    assert actual == {"left": ["result edit"], "right": []}


def test_conflicts_duplicates_sparse_arrays_and_entire_record_validation():
    invalid = [[], {}, (), [None], [{"path": [], "value": [1]}],
        [{"path": [], "value": {"x": 1}}], [{"path": [], "value": 0, "extra": 1}],
        [{"path": []}], [{"value": 0}], [{"path": (), "value": 0}],
        [{"path": [True], "value": 0}], [{"path": [-1], "value": 0}],
        [{"path": [1.0], "value": 0}], [{"path": [None], "value": 0}],
        [{"path": [1], "value": None}],
        [{"path": [0], "value": 0}, {"path": [2], "value": None}]]
    for pair in (([], ["a"]), (["a"], ["a"]), (["a"], ["a", "b"]),
                 (["a", 0], ["a", "0"]), ([0], ["0"]),
                 (["a", 0, "x"], ["a", 0, 0])):
        records = [{"path": path, "value": None} for path in pair]
        invalid.extend([records, list(reversed(records))])
    for records in invalid:
        refused(lambda: paths.document_from_paths(records))
    # A root terminal must not short-circuit validation of later malformed data.
    for later in ({"path": [], "value": 0, "extra": "\ud800"},
                  {"path": "bad", "value": None}):
        code = "invalid_utf8" if "extra" in later else "invalid_command"
        refused(lambda: paths.document_from_paths([{"path": [], "value": 0}, later]), code)
    refused(lambda: paths.document_from_paths([{"path": [10 ** 100], "value": None}]), "size_limit")


def test_unsupported_values_subclasses_cycles_nonfinite_and_unicode():
    class ListSubclass(list):
        pass

    class DictSubclass(dict):
        pass

    class StringSubclass(str):
        pass

    class IntSubclass(int):
        pass

    class FloatSubclass(float):
        pass

    cycle = []
    cycle.append(cycle)
    for value in (object(), b"private-payload", (), {1}, cycle, ListSubclass(), DictSubclass(),
                  StringSubclass("private-payload"), IntSubclass(1), FloatSubclass(1.0),
                  float("nan"), float("inf"), float("-inf")):
        refused(lambda: paths.document_from_paths([
            {"path": ["first"], "value": 0}, {"path": ["later"], "value": value}]))
    for records in (ListSubclass(RECORDS), [DictSubclass(RECORDS[0])],
                    [{"path": ListSubclass(), "value": 0}],
                    [{"path": [StringSubclass("key")], "value": 0}],
                    [{"path": [IntSubclass(0)], "value": 0}]):
        refused(lambda: paths.document_from_paths(records))
    for record in ({"path": ["\ud800"], "value": 0}, {"path": [], "value": "\udfff"}):
        refused(lambda: paths.document_from_paths([record]), "invalid_utf8")


def test_inclusive_input_budgets_and_shallow_input_deep_output():
    assert paths.document_from_paths([{"path": [i], "value": None} for i in reversed(range(1024))]) == [None] * 1024
    refused(lambda: paths.document_from_paths([{"path": [i], "value": None} for i in range(1025)]), "size_limit")
    base = len(encode_json(tagged([{"path": [], "value": ""}]), limits=LIMITS))
    exact = "x" * (65536 - base)
    assert len(encode_json(tagged([{"path": [], "value": exact}]), limits=LIMITS)) == 65536
    assert paths.document_from_paths([{"path": [], "value": exact}]) == exact
    refused(lambda: paths.document_from_paths([{"path": [], "value": exact + "x"}]), "size_limit")
    records = [{"path": [i] + [0] * 10, "value": 0} for i in range(1023)] + [
        {"path": [1023] + [0] * 5, "value": 0}]
    assert encode_json(tagged(records), limits=LIMITS)
    with pytest.raises(SerializationError) as caught:
        encode_json(tagged(records), limits=Limits(max_values=16383))
    assert caught.value.code == "value_limit"
    expected_child = [[[[[[[[[[0]]]]]]]]]]
    assert paths.document_from_paths(records) == [expected_child] * 1023 + [[[[[[0]]]]]]
    records[-1]["path"].append(0)
    refused(lambda: paths.document_from_paths(records), "size_limit")
    assert paths.document_from_paths([{"path": [0] * 15, "value": 0}]) == [[[[[[[[[[[[[[[0]]]]]]]]]]]]]]]
    for depth in (16, 32, 33):
        records = [{"path": [0] * depth, "value": 0}]
        assert encode_json(tagged(records), limits=LIMITS)  # shallow representation
        refused(lambda: paths.document_from_paths(records), "size_limit")
    for value in (10 ** 5000, "x" * 65536, [None] * 16384):
        refused(lambda: paths.document_from_paths([{"path": [], "value": value}]), "size_limit")


def test_observation_boundary_and_detached_definition(tmp_path):
    candidate = Path(__file__).resolve().parents[1] / "src/plaina/json_leaf_paths.py"
    assert Path(paths.__file__).resolve() != candidate
    assert Path(paths.__file__).read_bytes() == candidate.read_bytes()
    assert paths.execute_from_paths(None, {"input": {"value": tagged(RECORDS), "sources": []}}) == {"value": tagged(DOCUMENT)}
    for inputs in ({}, {"input": None}, {"input": {}}, {"input": {"value": {}}},
                   {"input": {"value": {"kind": "text", "value": RECORDS}}},
                   {"input": {"value": {"kind": "json", "value": RECORDS, "extra": 0}}}):
        refused(lambda: paths.execute_from_paths(None, inputs))
    refused(lambda: paths.execute_from_paths(None, {"input": {"value": {
        "kind": "json", "value": RECORDS, "unused": "\ud800"}}}), "invalid_utf8")
    with open_workspace(tmp_path / "workspace") as runtime, reconstruction_calls() as observed:
        assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
            "retained_bytes": 1048576, "deadline_ms": 30000}
        root = page(runtime)
        code = capture(runtime, root, paths)
        before = database_rows(runtime)
        body = paths.from_paths_definition(code)
        expected = paths.paths_definition(code)
        expected["implementation"]["code"]["entrypoint"] = "execute_from_paths"
        assert body == expected
        assert body["ports"][0]["type"] == library.node_definition(code, "encode_json")["ports"][0]["type"]
        assert body["ports"][0]["type"] == library.node_definition(code, "decode_json")["ports"][-1]["type"]
        assert database_rows(runtime) == before and observed == []
        definition = put(runtime, body)
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
        body["implementation"]["code"]["source"]["object"] = "changed"
        code["source"]["object"] = "caller edit"
        assert body["ports"][-1]["type"] == expected["ports"][-1]["type"]
        assert runtime.inspect(definition["ref"])["body"] == expected
        assert execution_count(runtime) == 0 and observed == []


@contextmanager
def reconstruction_calls():
    observed = []
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and frame.f_code.co_name == "_from_paths":
            observed.append(frame.f_code.co_filename)

    sys.setprofile(observe)
    try:
        yield observed
    finally:
        sys.setprofile(previous)


def compose(runtime, sink):
    root = page(runtime)
    code = capture(runtime, root, paths)
    lib_code = capture(runtime, root, library)
    text_code = capture(runtime, root, importlib.import_module("plaina.text"))
    definitions = {"from_paths": put(runtime, paths.from_paths_definition(code)),
        "text": put(runtime, text_definition(text_code)),
        "decode": put(runtime, library.node_definition(lib_code, "decode_json")),
        "encode": put(runtime, library.node_definition(lib_code, "encode_json")),
        "sink": sink_definition(runtime, root, sink)}
    nodes = edit(runtime, root, [add(key, definition, {"sink": str(sink)} if key == "sink" else {})
        for key, definition in definitions.items()] + [
        binding(("text", "value"), ("decode", "input")),
        binding(("decode", "value"), ("from_paths", "input")),
        binding(("from_paths", "value"), ("encode", "input")),
        binding(("from_paths", "value"), ("sink", "input"))])["refs"]
    return root, definitions, nodes, code


def test_literal_text_decode_from_paths_encode_retains_edits_and_topology(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    with open_workspace(workspace) as runtime, reconstruction_calls() as observed:
        root, definitions, nodes, code = compose(runtime, sink)
        change_state(runtime, nodes["text"], {"text": json.dumps(RECORDS)})
        assert observed == [] and execution_count(runtime) == 0
        state = {"kind": "state", "ref": nodes["text"],
                 "revision": runtime.inspect(nodes["text"])["body"]["state_revision"]}
        sources = [state, {"kind": "definition", **definitions["text"]},
                   {"kind": "definition", **definitions["decode"]}]
        expected = {"value": tagged(DOCUMENT), "sources": sources + [
            {"kind": "definition", **definitions["from_paths"]}]}
        before = database_rows(runtime)
        assert evaluate(runtime, nodes["from_paths"]) == expected
        report = evaluate(runtime, nodes["encode"])["value"]
        assert report["kind"] == "text" and json.loads(report["value"]) == DOCUMENT
        assert evaluate(runtime, nodes["sink"])["error"]["code"] == "activation_required"
        assert database_rows(runtime) == before and execution_count(runtime) == 0
        original_request = request(runtime, nodes["from_paths"], "original")
        receipt = runtime.invoke(original_request)
        assert receipt["error"] is None
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded" and execution["definition"] == definitions["from_paths"]
        assert execution["inputs"] == {"input": {"value": tagged(RECORDS), "sources": sources}}
        assert execution["outputs"] == {"value": expected} and saved(runtime, receipt) == expected
        closure = runtime.inspect(execution["closure"])
        captured = closure["body"]["nodes"]
        assert captured[nodes["from_paths"]["object"]]["definition"]["implementation"]["code"] == {
            **code, "entrypoint": "execute_from_paths"}
        assert captured[nodes["text"]["object"]]["instance"]["definition"] == definitions["text"]
        graph = captured[root["object"]]["definition"]["implementation"]
        assert graph["bindings"] == [item["binding"] for item in [
            binding(("text", "value"), ("decode", "input")),
            binding(("decode", "value"), ("from_paths", "input")),
            binding(("from_paths", "value"), ("encode", "input")),
            binding(("from_paths", "value"), ("sink", "input"))]]
        corrected = deepcopy(RECORDS)
        corrected[0]["value"] = True
        change_state(runtime, nodes["text"], {"text": json.dumps(corrected)})
        later_request = request(runtime, nodes["from_paths"], "later")
        later = runtime.invoke(later_request)
        later_output = saved(runtime, later)
        assert later_output["value"] == tagged({"a": [], "b": [None, {"x": True}], "c": {}})
        assert state not in later_output["sources"] and saved(runtime, receipt) == expected
        assert json.loads(evaluate(runtime, nodes["encode"])["value"]["value"]) == {
            "a": [], "b": [None, {"x": True}], "c": {}}
        assert observed  # The call observer sees real retained-source execution.
        assert execution_count(runtime) == 2 and sink.read_bytes() == b"unchanged sink\x00"
    with reconstruction_calls() as observed, open_workspace(workspace) as runtime:
        before = database_rows(runtime)
        assert saved(runtime, receipt) == expected and saved(runtime, later) == later_output
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        reopened_closure = runtime.inspect(execution["closure"])
        for field in ("ref", "revision", "body"):
            assert reopened_closure[field] == closure[field]
        assert runtime.invoke(original_request) == receipt and runtime.invoke(later_request) == later
        assert database_rows(runtime) == before and observed == []
        assert execution_count(runtime) == 2 and sink.read_bytes() == b"unchanged sink\x00"


def test_paths_to_from_paths_interoperability(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = capture(runtime, root, paths)
        forward = put(runtime, paths.paths_definition(code))
        inverse = put(runtime, paths.from_paths_definition(code))
        nodes = edit(runtime, root, [add("paths", forward, {"input": tagged(DOCUMENT)}),
            add("from_paths", inverse), binding(("paths", "value"), ("from_paths", "input"))])["refs"]
        assert evaluate(runtime, nodes["from_paths"])["value"] == tagged(DOCUMENT)
        assert execution_count(runtime) == 0


def test_duplicate_failure_correction_replay_and_reopen(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    duplicate = [{"path": ["x"], "value": False}, {"path": ["x"], "value": False}]
    with open_workspace(workspace) as runtime:
        _, definitions, nodes, _ = compose(runtime, sink)
        change_state(runtime, nodes["text"], {"text": json.dumps(duplicate)})
        before = database_rows(runtime)
        assert evaluate(runtime, nodes["from_paths"])["error"]["code"] == "invalid_command"
        assert database_rows(runtime) == before and execution_count(runtime) == 0
        bad_request = request(runtime, nodes["from_paths"], "failure")
        receipt = runtime.invoke(bad_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == "invalid_command"
        assert failed["inputs"] == {"input": {"value": tagged(duplicate), "sources": [
            {"kind": "state", "ref": nodes["text"],
             "revision": runtime.inspect(nodes["text"])["body"]["state_revision"]},
            {"kind": "definition", **definitions["text"]},
            {"kind": "definition", **definitions["decode"]}]}}
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        change_state(runtime, nodes["text"], {"text": json.dumps(RECORDS)})
        with reconstruction_calls() as observed:
            assert runtime.invoke(bad_request) == receipt and observed == []
        fresh_request = request(runtime, nodes["from_paths"], "corrected")
        fresh = runtime.invoke(fresh_request)
        expected = saved(runtime, fresh)
        assert expected["value"] == tagged(DOCUMENT)
        assert expected["sources"][0] != failed["inputs"]["input"]["sources"][0]
        successful = runtime.inspect(fresh["refs"]["execution"])["body"]
        assert successful["status"] == "succeeded"
    with reconstruction_calls() as observed, open_workspace(workspace) as runtime:
        before = database_rows(runtime)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert runtime.inspect(fresh["refs"]["execution"])["body"] == successful
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, fresh) == expected
        assert runtime.invoke(bad_request) == receipt and runtime.invoke(fresh_request) == fresh
        assert database_rows(runtime) == before and observed == [] and execution_count(runtime) == 2
        assert sink.read_bytes() == b"unchanged sink\x00"


def test_missing_and_wrong_tag_inputs_refuse_before_admission(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime, reconstruction_calls() as observed:
        root = page(runtime)
        definition = put(runtime, paths.from_paths_definition(capture(runtime, root, paths)))
        node = edit(runtime, root, [add("from_paths", definition)])["refs"]["from_paths"]
        for identity, inputs, error in (("missing", {}, "missing_port"),
                ("wrong", {"input": {"kind": "text", "value": "private-payload"}}, "invalid_command"),
                ("tag", {"input": {"kind": "json"}}, "invalid_command")):
            receipt = runtime.invoke(request(runtime, node, identity, inputs))
            assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
            assert receipt["refs"] == {}
        assert execution_count(runtime) == 0 and observed == []
