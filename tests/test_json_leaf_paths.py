"""Literal oracles and real installed-source Runtime/FileStore evidence."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib
import math
from pathlib import Path
import sqlite3
import sys

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.json_leaf_paths as paths
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits, SerializationError, encode_json
from plaina.sources import FileStore
from test_runtime import add, binding, command, edit, page, put, saved


LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
VALUE = {"b": [None, {"x": False}], "a": [], "c": {}}
RECORDS = [{"path": ["a"], "value": []}, {"path": ["b", 0], "value": None},
           {"path": ["b", 1, "x"], "value": False}, {"path": ["c"], "value": {}}]


def tagged(value):
    return {"kind": "json", "value": value}


def refused(call, code="invalid_command"):
    with pytest.raises(ApiError) as caught:
        call()
    assert caught.value.error == {"code": code,
        "message": "JSON terminal paths rejected the request", "refs": [], "evidence": []}


def nested(depth):
    value = 0
    for _ in range(depth):
        value = [value]
    return value


def test_literal_example_root_terminals_and_scalar_types():
    assert paths.leaf_paths(VALUE) == RECORDS
    for value in (None, False, True, 0, 1, 1.0, -0.0, 0.0, "", "é\x00", [], {}):
        actual = paths.leaf_paths(value)
        assert actual == [{"path": [], "value": value}]
        assert type(actual[0]["value"]) is type(value)
        if type(value) is float:
            assert math.copysign(1, actual[0]["value"]) == math.copysign(1, value)
    result = paths.leaf_paths([False, 0, 0.0, -0.0])
    assert [type(row["value"]) for row in result] == [bool, int, float, float]
    assert [row["path"] for row in result] == [[0], [1], [2], [3]]
    assert all(type(row["path"][0]) is int for row in result)
    assert math.copysign(1, result[2]["value"]) == 1
    assert math.copysign(1, result[3]["value"]) == -1


def test_unicode_order_literal_keys_and_reference_shaped_data():
    value = {"\U0001f680": 9, "\ue000": 8, "é": 7, "e\u0301": 6,
             "a/b": {"$ref": "missing/source"}, "a.b": {"kind": "ref", "value": "absent"},
             "__proto__": False, "2": 2, "10": 10, "": {"0": [None]}}
    assert paths.leaf_paths(value) == [
        {"path": ["", "0", 0], "value": None}, {"path": ["10"], "value": 10},
        {"path": ["2"], "value": 2}, {"path": ["__proto__"], "value": False},
        {"path": ["a.b", "kind"], "value": "ref"},
        {"path": ["a.b", "value"], "value": "absent"},
        {"path": ["a/b", "$ref"], "value": "missing/source"},
        {"path": ["e\u0301"], "value": 6}, {"path": ["é"], "value": 7},
        {"path": ["\ue000"], "value": 8}, {"path": ["\U0001f680"], "value": 9}]


def test_repeated_subobjects_and_returned_paths_are_independent():
    shared = {"empty": []}
    value = [shared, shared]
    before = encode_json(value)
    actual = paths.leaf_paths(value)
    assert actual == [{"path": [0, "empty"], "value": []},
                      {"path": [1, "empty"], "value": []}]
    assert actual[0]["value"] is not actual[1]["value"]
    actual[0]["value"].append("result edit")
    actual[0]["path"].append("path edit")
    assert actual[1] == {"path": [1, "empty"], "value": []}
    assert encode_json(value) == before
    shared["empty"].append("caller edit")
    assert actual[1]["value"] == []


def test_complete_later_invalid_values_subclasses_cycles_and_unicode():
    class DictSubclass(dict):
        pass

    class ListSubclass(list):
        pass

    class StringSubclass(str):
        pass

    class IntSubclass(int):
        pass

    class FloatSubclass(float):
        pass

    invalid = [(), b"private-payload", {0}, object(), DictSubclass(), ListSubclass(),
               StringSubclass("private-payload"), IntSubclass(1), FloatSubclass(1.0),
               {False: 0}, {StringSubclass("key"): 0}, float("nan"), float("inf"), float("-inf")]
    cycle = []
    cycle.append(cycle)
    invalid.append(cycle)
    for value in invalid:
        refused(lambda: paths.leaf_paths(value))
        refused(lambda: paths.leaf_paths({"first": 0, "later": [{"last": value}]}))
    for value in ("\ud800", {"\udfff": 0}, [0, {"later": "\ud800"}]):
        refused(lambda: paths.leaf_paths(value), "invalid_utf8")


def test_direct_observation_boundary_validates_the_entire_tag():
    assert paths.execute_paths(None, {"input": {"value": tagged(VALUE)}}) == {"value": tagged(RECORDS)}
    for inputs in ({}, {"input": None}, {"input": {}}, {"input": {"value": {}}},
                   {"input": {"value": {"kind": "text", "value": VALUE}}},
                   {"input": {"value": {"kind": "json", "value": VALUE, "extra": 0}}}):
        refused(lambda: paths.execute_paths(None, inputs))
    # Even unused, unexpected tag fields must cross the strict boundary.
    refused(lambda: paths.execute_paths(None, {"input": {"value": {
        "kind": "json", "value": 0, "unused": "\ud800"}}}), "invalid_utf8")
    refused(lambda: paths.execute_paths(None, {"input": {"value": {
        "kind": "json", "value": 0, "unused": object()}}}))


def test_inclusive_record_limit_and_complete_input_budgets():
    assert paths.leaf_paths([None] * 1024) == [
        {"path": [i], "value": None} for i in range(1024)]
    refused(lambda: paths.leaf_paths([None] * 1025), "size_limit")
    for value in ("x" * 65536, nested(16), [None] * 16380, 10 ** 5000):
        refused(lambda: paths.leaf_paths(value), "size_limit")
    # The tag is part of the request budget, including bytes and nesting.
    exact = "é" * 32755
    assert len(encode_json(tagged(exact), limits=LIMITS)) == 65536
    refused(lambda: paths.leaf_paths(exact), "size_limit")  # output expands
    refused(lambda: paths.leaf_paths(exact + "x"), "size_limit")
    assert encode_json(tagged(nested(15)), limits=LIMITS)
    assert paths.leaf_paths(nested(15)) == [{"path": [0] * 15, "value": 0}]
    assert encode_json(tagged([0] * 16379), limits=LIMITS)
    with pytest.raises(SerializationError) as caught:
        encode_json(tagged([0] * 16380), limits=LIMITS)
    assert caught.value.code == "value_limit"


def test_exact_output_byte_boundary_and_path_expansion():
    base = len(encode_json(tagged([{"path": [], "value": ""}]), limits=LIMITS))
    exact = "x" * (65536 - base)
    assert paths.leaf_paths(exact) == [{"path": [], "value": exact}]
    assert len(encode_json(tagged(paths.leaf_paths(exact)), limits=LIMITS)) == 65536
    assert encode_json(tagged(exact + "x"), limits=LIMITS)
    refused(lambda: paths.leaf_paths(exact + "x"), "size_limit")
    value = {"long-path-" * 100: [0] * 100}
    assert encode_json(tagged(value), limits=LIMITS)
    refused(lambda: paths.leaf_paths(value), "size_limit")


def test_exact_complete_output_value_count_boundary():
    # 5 tagged-envelope values + 1023 records of 16 values + one of 11.
    value = [nested(10) for _ in range(1023)] + [nested(5)]
    expected = [{"path": [i] + [0] * 10, "value": 0} for i in range(1023)] + [
        {"path": [1023] + [0] * 5, "value": 0}]
    assert encode_json(tagged(expected), limits=Limits(max_values=16384))
    with pytest.raises(SerializationError) as caught:
        encode_json(tagged(expected), limits=Limits(max_values=16383))
    assert caught.value.code == "value_limit"
    assert paths.leaf_paths(value) == expected
    value[-1] = nested(6)
    assert encode_json(tagged(value), limits=LIMITS)
    refused(lambda: paths.leaf_paths(value), "size_limit")


def database_rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


@contextmanager
def calls():
    observed = []
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and frame.f_code.co_name == "_paths":
            observed.append(frame.f_code.co_filename)

    sys.setprofile(observe)
    try:
        yield observed
    finally:
        sys.setprofile(previous)


def capture(runtime, root, module):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "An isolated installed candidate wheel is required"
    source = Path(module.__file__).resolve()
    data = source.read_bytes()
    ref = command(runtime, "file.reference", {"owner": root, "path": str(source)})["refs"]["file"]
    retained = command(runtime, "source.capture", {"file": ref})["refs"]["capture"]
    observation = runtime.read({"kind": "capture", "capture": retained})
    assert observation["value"] == {"kind": "text", "value": data.decode("utf-8")}
    digest = hashlib.sha256(data).hexdigest()
    assert observation["sources"][0]["sha256"] == digest
    return {"source": retained, "sha256": digest, "artifact_sha256": artifact, "entrypoint": "unused"}


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def change_state(runtime, node, value):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": value})


def evaluate(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def test_installed_candidate_and_detached_factory(tmp_path):
    candidate = Path(__file__).resolve().parents[1] / "src/plaina/json_leaf_paths.py"
    assert Path(paths.__file__).resolve() != candidate
    assert Path(paths.__file__).read_bytes() == candidate.read_bytes()
    with open_workspace(tmp_path / "workspace") as runtime, calls() as observed:
        assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
            "retained_bytes": 1048576, "deadline_ms": 30000}
        root = page(runtime)
        code = capture(runtime, root, paths)
        before = database_rows(runtime)
        body = paths.paths_definition(code)
        assert database_rows(runtime) == before and observed == []
        schema = library.node_definition(code, "encode_json")["ports"][0]["type"]
        assert schema == library.node_definition(code, "decode_json")["ports"][-1]["type"]
        assert body["ports"] == [
            {"id": "input", "direction": "in", "type": schema, "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"}, "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": schema, "cardinality": "one", "mode": "value"}]
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
        assert body["implementation"] == {"kind": "python", "code": {**code, "entrypoint": "execute_paths"}}
        published = put(runtime, body)
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            bad = deepcopy(body)
            bad["implementation"]["code"][field] = "f" * 64
            receipt = runtime.invoke({"id": field, "op": "definition.put", "args": {"body": bad}})
            assert receipt["error"]["code"] == error and receipt["refs"] == {}
        body["implementation"]["code"]["source"]["object"] = "changed"
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
        assert body["ports"][-1]["type"] == schema
        assert paths.paths_definition(code)["ports"][0]["type"] == schema
        detached = paths.paths_definition(code)
        code["source"]["object"] = "caller edit"
        assert detached["implementation"]["code"]["source"]["object"] != "caller edit"
        assert runtime.inspect(published["ref"])["body"] == detached
        assert execution_count(runtime) == 0 and observed == []


def sink_definition(runtime, root, sink):
    source = '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(b"EFFECT")
    return {"value": inputs["input"]}
'''
    file = command(runtime, "file.create", {"owner": root, "relative_path": "sink.py",
        "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    retained = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    body = paths.paths_definition({"source": retained, "sha256": hashlib.sha256(source.encode()).hexdigest(),
        "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"})
    body["implementation"]["code"]["entrypoint"] = "execute"
    body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink.write_bytes(b"unchanged sink\x00")
    return put(runtime, body)


def test_editable_text_decode_paths_encode_retention_and_idle_consumers(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    modules = (paths, library, importlib.import_module("plaina.text"))
    original_bytes = {Path(module.__file__): Path(module.__file__).read_bytes() for module in modules}
    with calls() as observed:
        with open_workspace(workspace) as runtime:
            root = page(runtime)
            path_code, lib_code, text_code = [capture(runtime, root, module) for module in modules]
            definitions = {"paths": put(runtime, paths.paths_definition(path_code)),
                "text": put(runtime, text_definition(text_code)),
                "decode": put(runtime, library.node_definition(lib_code, "decode_json")),
                "encode": put(runtime, library.node_definition(lib_code, "encode_json")),
                "sink": sink_definition(runtime, root, sink)}
            nodes = edit(runtime, root, [add(name, definition, {"sink": str(sink)} if name == "sink" else {})
                for name, definition in definitions.items()])["refs"]
            edit(runtime, root, [binding(("text", "value"), ("decode", "input")),
                binding(("decode", "value"), ("paths", "input")),
                binding(("paths", "value"), ("encode", "input")),
                binding(("paths", "value"), ("sink", "input"))])
            change_state(runtime, nodes["text"], {"text": '{"b":[null,{"x":false}],"a":[],"c":{}}'})
            assert observed == [] and execution_count(runtime) == 0
            state_source = {"kind": "state", "ref": nodes["text"],
                            "revision": runtime.inspect(nodes["text"])["body"]["state_revision"]}
            sources = [state_source, {"kind": "definition", **definitions["text"]},
                       {"kind": "definition", **definitions["decode"]}]
            expected = {"value": tagged(RECORDS), "sources": sources + [
                {"kind": "definition", **definitions["paths"]}]}
            before = database_rows(runtime)
            assert evaluate(runtime, nodes["paths"]) == expected
            assert evaluate(runtime, nodes["encode"])["value"] == {"kind": "text", "value":
                '[{"path":["a"],"value":[]},{"path":["b",0],"value":null},'
                '{"path":["b",1,"x"],"value":false},{"path":["c"],"value":{}}]'}
            assert evaluate(runtime, nodes["sink"])["error"]["code"] == "activation_required"
            assert database_rows(runtime) == before and execution_count(runtime) == 0
            original_request = request(runtime, nodes["paths"], "original")
            receipt = runtime.invoke(original_request)
            assert receipt["error"] is None
            execution = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert execution["status"] == "succeeded" and execution["definition"] == definitions["paths"]
            assert execution["inputs"] == {"input": {"value": tagged(VALUE), "sources": sources}}
            assert execution["outputs"] == {"value": expected} and saved(runtime, receipt) == expected
            assert runtime.inspect(definitions["paths"]["ref"])["body"]["implementation"]["code"] == {
                **path_code, "entrypoint": "execute_paths"}
            change_state(runtime, nodes["text"], {"text": '{"edited":-0.0}'})
            later_request = request(runtime, nodes["paths"], "later")
            later = runtime.invoke(later_request)
            later_output = saved(runtime, later)
            assert later_output["value"] == tagged([{"path": ["edited"], "value": -0.0}])
            assert type(later_output["value"]["value"][0]["value"]) is float
            assert math.copysign(1, later_output["value"]["value"][0]["value"]) == -1
            assert state_source not in later_output["sources"]
            assert execution_count(runtime) == 2 and sink.read_bytes() == b"unchanged sink\x00"
        with open_workspace(workspace) as runtime:
            before, count = database_rows(runtime), len(observed)
            assert saved(runtime, receipt) == expected
            assert saved(runtime, later) == later_output
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
            assert runtime.invoke(original_request) == receipt and runtime.invoke(later_request) == later
            conflict = deepcopy(original_request)
            conflict["args"]["inputs"] = {"input": tagged(False)}
            assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
            assert database_rows(runtime) == before and len(observed) == count
            assert execution_count(runtime) == 2 and sink.read_bytes() == b"unchanged sink\x00"
            for module, captured in zip(modules, (path_code, lib_code, text_code)):
                assert runtime.read({"kind": "capture", "capture": captured["source"]})["value"] == {
                    "kind": "text", "value": original_bytes[Path(module.__file__)].decode("utf-8")}
    assert all(path.read_bytes() == data for path, data in original_bytes.items())


def test_pre_admission_missing_and_wrong_tags(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime, calls() as observed:
        root = page(runtime)
        target = put(runtime, paths.paths_definition(capture(runtime, root, paths)))
        node = edit(runtime, root, [add("paths", target)])["refs"]["paths"]
        for identity, inputs, error in (("missing", {}, "missing_port"),
                ("wrong", {"input": {"kind": "text", "value": "private-payload"}}, "invalid_command"),
                ("tag", {"input": {"kind": "json"}}, "invalid_command")):
            receipt = runtime.invoke(request(runtime, node, identity, inputs))
            assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
            assert receipt["refs"] == {}
        assert execution_count(runtime) == 0 and observed == []


@pytest.mark.parametrize("payload", [
    {"first": 0, "later": {"last": "x" * 65536}}, nested(16),
    {"long-path-" * 100: [0] * 100}, [None] * 1025])
def test_failed_occurrences_correct_producer_and_survive_reopen(tmp_path, payload):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    candidate_bytes = Path(paths.__file__).read_bytes()
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        target = put(runtime, paths.paths_definition(capture(runtime, root, paths)))
        # An ordinary state-bearing producer keeps the invalid leaf payload within
        # Runtime's unchanged, broader JSON and persistence boundaries.
        source = '''def execute(context, inputs):
    observation = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": observation["value"]["value"]["payload"]},
                      "sources": observation["sources"]}}
'''
        file = command(runtime, "file.create", {"owner": root, "relative_path": "producer.py",
            "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
        retained = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        body = paths.paths_definition({"source": retained, "sha256": hashlib.sha256(source.encode()).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"})
        body["implementation"]["code"]["entrypoint"] = "execute"
        body["ports"] = [body["ports"][-1]]
        body["state"] = {"schema": {"type": "object", "required": ["payload"],
            "additionalProperties": False, "properties": {"payload": {}}}, "initial": {"payload": payload}}
        producer = put(runtime, body)
        sink_target = sink_definition(runtime, root, sink)
        nodes = edit(runtime, root, [add("producer", producer), add("paths", target),
            add("sink", sink_target, {"sink": str(sink)}),
            binding(("producer", "value"), ("paths", "input")),
            binding(("paths", "value"), ("sink", "input"))])["refs"]
        before = database_rows(runtime)
        assert evaluate(runtime, nodes["paths"])["error"]["code"] == "size_limit"
        assert database_rows(runtime) == before and execution_count(runtime) == 0
        bad_request = request(runtime, nodes["paths"], "failure")
        receipt = runtime.invoke(bad_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == "size_limit"
        assert failed["inputs"] == {"input": {"value": tagged(payload), "sources": [
            {"kind": "state", "ref": nodes["producer"], "revision": "s0"},
            {"kind": "definition", **producer}]}}
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        change_state(runtime, nodes["producer"], {"payload": VALUE})
        assert evaluate(runtime, nodes["paths"])["value"] == tagged(RECORDS)
        # Replaying the failed request cannot silently turn it into a success.
        assert runtime.invoke(bad_request) == receipt
        fresh_request = request(runtime, nodes["paths"], "corrected")
        fresh = runtime.invoke(fresh_request)
        expected = saved(runtime, fresh)
        assert expected["value"] == tagged(RECORDS)
        assert expected["sources"][0]["revision"] != "s0"
        assert sink.read_bytes() == b"unchanged sink\x00"
    with open_workspace(workspace) as runtime, calls() as observed:
        before = database_rows(runtime)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, fresh) == expected
        assert runtime.invoke(bad_request) == receipt and runtime.invoke(fresh_request) == fresh
        assert database_rows(runtime) == before and observed == [] and execution_count(runtime) == 2
        assert sink.read_bytes() == b"unchanged sink\x00"
    assert Path(paths.__file__).read_bytes() == candidate_bytes


def test_documented_examples(tmp_path):
    guide = Path(__file__).resolve().parents[1] / "docs/json-leaf-paths.md"
    examples = guide.read_text(encoding="utf-8").split("```python\n")[1:]
    namespace = {}
    for example in examples:
        exec(compile(example.split("```", 1)[0], str(guide), "exec"), namespace)
    namespace["demo"](tmp_path / "workspace")
