"""Literal conversion oracles and installed Runtime/FileStore persistence checks."""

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
import plaina.json_entries as entries
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore
from test_runtime import add, binding, command, edit, page, put, saved


HOSTILE_OBJECT = {
    "\U0001f680": [None, False, 0, 0.0, -0.0], "z": None,
    "a/b": {"n": -0.0, "rows": [[1, 1.0], {}]}, "__proto__": False,
    "": [], "2": "same", "10": "same", "0": 0, "a.b": {"$ref": "missing/source"},
    "\u00e9": True, "e\u0301": "combining", "\ue000": {"kind": "ref", "value": "absent"}}
HOSTILE_ENTRIES = [
    {"key": "", "value": []}, {"key": "0", "value": 0},
    {"key": "10", "value": "same"}, {"key": "2", "value": "same"},
    {"key": "__proto__", "value": False}, {"key": "a.b", "value": {"$ref": "missing/source"}},
    {"key": "a/b", "value": {"n": -0.0, "rows": [[1, 1.0], {}]}},
    {"key": "e\u0301", "value": "combining"}, {"key": "z", "value": None},
    {"key": "\u00e9", "value": True},
    {"key": "\ue000", "value": {"kind": "ref", "value": "absent"}},
    {"key": "\U0001f680", "value": [None, False, 0, 0.0, -0.0]}]


def tagged(value):
    return {"kind": "json", "value": value}


def assert_numbers(value):
    assert type(value["0"]) is int
    assert type(value["__proto__"]) is bool
    assert type(value["a/b"]["n"]) is float
    assert math.copysign(1, value["a/b"]["n"]) == -1
    nested = value["a/b"]["rows"][0]
    assert type(nested[0]) is int and type(nested[1]) is float
    zeros = value["\U0001f680"]
    assert type(zeros[1]) is bool and type(zeros[2]) is int
    assert type(zeros[3]) is float and type(zeros[4]) is float
    assert math.copysign(1, zeros[3]) == 1
    assert math.copysign(1, zeros[4]) == -1


def rejects(function, value, code):
    with pytest.raises(ApiError) as caught:
        function(value)
    assert caught.value.error == {"code": code,
        "message": "JSON entry conversion rejected: " + code, "refs": [], "evidence": []}


def test_literal_sorted_entries_and_independently_supplied_reconstruction():
    original = deepcopy(HOSTILE_OBJECT)
    actual = entries.object_entries(original)
    assert type(actual) is list and actual == HOSTILE_ENTRIES
    assert all(type(row) is dict and set(row) == {"key", "value"} for row in actual)
    assert type(actual[6]["value"]["n"]) is float
    assert math.copysign(1, actual[6]["value"]["n"]) == -1
    zeros = actual[11]["value"]
    assert [type(v) for v in zeros] == [type(None), bool, int, float, float]
    assert math.copysign(1, zeros[3]) == 1 and math.copysign(1, zeros[4]) == -1
    # Reconstruction consumes its own authored input, not the helper's output.
    supplied = deepcopy(HOSTILE_ENTRIES)
    reconstructed = entries.object_from_entries(supplied)
    assert type(reconstructed) is dict and reconstructed == HOSTILE_OBJECT
    assert_numbers(reconstructed)
    original["a/b"]["rows"][0].append("caller change")
    actual[6]["value"]["rows"][0].append("result change")
    supplied[6]["value"]["rows"][0].append("entry change")
    assert reconstructed == HOSTILE_OBJECT
    reconstructed["a/b"]["rows"][0].append("object change")
    assert entries.object_entries(HOSTILE_OBJECT) == HOSTILE_ENTRIES
    assert entries.object_from_entries(HOSTILE_ENTRIES) == HOSTILE_OBJECT
    assert entries.object_entries({}) == []
    assert entries.object_from_entries([]) == {}


def test_required_literal_example_and_explicitly_edited_entries():
    assert entries.object_entries({"z": None, "a/b": {"n": -0.0}, "__proto__": False}) == [
        {"key": "__proto__", "value": False}, {"key": "a/b", "value": {"n": -0.0}},
        {"key": "z", "value": None}]
    actual = entries.object_from_entries([
        {"key": "z", "value": [None, False, 0]},
        {"key": "a/b", "value": {"n": 0.0}}, {"key": "", "value": -0.0}])
    assert actual == {"": -0.0, "a/b": {"n": 0.0}, "z": [None, False, 0]}
    assert type(actual[""]) is float and math.copysign(1, actual[""]) == -1
    assert type(actual["a/b"]["n"]) is float and math.copysign(1, actual["a/b"]["n"]) == 1


class DictSubclass(dict):
    pass


class ListSubclass(list):
    pass


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


@pytest.mark.parametrize("value", [None, False, 0, 1.0, "private-payload", [], (), DictSubclass(),
    {1: 0}, {StringSubclass("x"): 1}, {"x": DictSubclass()}, {"x": ListSubclass()},
    {"x": StringSubclass("private-payload")}, {"x": IntSubclass(1)}, {"x": (0,)},
    {"x": b"private-payload"}, {"x": {0}}, {"x": float("nan")}, {"x": float("inf")},
    {"x": float("-inf")}, {"ok": 0, "later": [{"last": object()}]}])
def test_object_rejects_shapes_types_and_later_nested_fields(value):
    rejects(entries.object_entries, value, "invalid_command")


@pytest.mark.parametrize("value", [None, False, 0, "private-payload", {}, (), ListSubclass(),
    [0], [["x", 0]], [{"key": "x"}], [{"value": 0}], [{"key": "x", "value": 0, "extra": 1}],
    [{"key": 0, "value": 1}], [{"key": False, "value": 1}], [DictSubclass(key="x", value=1)],
    [{"key": StringSubclass("x"), "value": 1}],
    [{"key": "x", "value": 1}, {"key": "x", "value": 1}],
    [{"key": "x", "value": 1}, {"key": "y", "value": 2}, {"key": "x", "value": 3}],
    [{"key": "x", "value": 1}, {"key": "later", "value": [{"nested": object()}]}]])
def test_reconstruction_rejects_shapes_duplicates_and_later_rows(value):
    rejects(entries.object_from_entries, value, "invalid_command")


@pytest.mark.parametrize("function,value", [
    (entries.object_entries, {"\ud800": 0}), (entries.object_entries, {"x": [0, {"later": "\udfff"}]}),
    (entries.object_from_entries, [{"key": "ok", "value": 0}, {"key": "\ud800", "value": 0}]),
    (entries.object_from_entries, [{"key": "ok", "value": {"later": "\udfff"}}])])
def test_invalid_unicode_is_payload_free(function, value):
    rejects(function, value, "invalid_utf8")


def test_cycles_are_refused_and_shared_values_are_detached():
    cyclic = []
    cyclic.append(cyclic)
    rejects(entries.object_entries, {"later": cyclic}, "invalid_command")
    rejects(entries.object_from_entries, [{"key": "later", "value": cyclic}], "invalid_command")
    shared = [0]
    actual = entries.object_entries({"a": shared, "b": shared})
    actual[0]["value"].append(1)
    assert actual[1] == {"key": "b", "value": [0]} and shared == [0]
    result = entries.object_from_entries([{"key": "a", "value": shared}, {"key": "b", "value": shared}])
    result["a"].append(1)
    assert result["b"] == [0] and shared == [0]


def nested(depth):
    value = 0
    for _ in range(depth):
        value = [value]
    return value


@pytest.mark.parametrize("function,value", [
    (entries.object_entries, {str(i): 0 for i in range(1025)}),
    (entries.object_from_entries, [{"key": str(i), "value": 0} for i in range(1025)]),
    (entries.object_entries, {"x": "a" * 65536}),
    (entries.object_from_entries, [{"key": "x", "value": "a" * 65536}]),
    (entries.object_entries, {"x": nested(16)}),
    (entries.object_from_entries, [{"key": "x", "value": nested(15)}]),
    (entries.object_entries, {"x": [None] * 16384}),
    (entries.object_from_entries, [{"key": "x", "value": [None] * 16384}]),
    (entries.object_entries, {"x": 10 ** 5000}),
    (entries.object_from_entries, [{"key": "x", "value": 10 ** 5000}])])
def test_complete_input_budgets(function, value):
    rejects(function, value, "size_limit")


@pytest.mark.parametrize("value", [
    {"x": "a" * 65520}, {"x": nested(14)}, {"x": [0] * 16378}])
def test_complete_tagged_result_expansion_is_bounded(value):
    # Independent public codec verifies that this is result expansion, not an
    # already oversized payload. The output may never become a truncated prefix.
    assert encode_json(value, limits=Limits(max_bytes=65536, max_depth=16, max_values=16384))
    rejects(entries.object_entries, value, "size_limit")


def test_reconstructed_tag_can_exceed_input_byte_budget():
    value = [{"key": "x", "value": "a" * 65510}]
    assert len(encode_json(value, limits=Limits(max_bytes=65536, max_depth=16, max_values=16384))) == 65534
    rejects(entries.object_from_entries, value, "size_limit")


def test_inclusive_member_limit_and_near_byte_limit():
    assert len(entries.object_entries({str(i): None for i in range(1024)})) == 1024
    assert len(entries.object_from_entries([{"key": str(i), "value": None} for i in range(1024)])) == 1024
    assert entries.object_entries({"x": "a" * 65400}) == [{"key": "x", "value": "a" * 65400}]


def database_rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        tables = database.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(database.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


@contextmanager
def conversion_calls():
    """Observe real captured helper calls without replacing any product boundary."""
    calls = []
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and frame.f_code.co_name in ("object_entries", "object_from_entries"):
            calls.append(frame.f_code.co_name)

    sys.setprofile(observe)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def code(runtime, root, module):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Run against the exact candidate installed wheel"
    source = Path(module.__file__).resolve()
    data = source.read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(source)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": data.decode("utf-8")}
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def evaluate(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def change_state(runtime, node, value):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": value})


def sink_definition(runtime, root, path):
    source = '''from pathlib import Path

def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
'''
    file = command(runtime, "file.create", {"owner": root, "relative_path": "sink.py",
        "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    body = library.node_definition({"source": capture, "sha256": hashlib.sha256(source.encode()).hexdigest(),
        "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute"}, "encode_json")
    body["implementation"]["code"]["entrypoint"] = "execute"
    body["ports"][0]["type"] = deepcopy(body["ports"][-1]["type"])
    body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    path.write_bytes(b"existing sink\x00\r\n")
    return put(runtime, body)


def test_installed_candidate_provenance():
    candidate = Path(__file__).resolve().parents[1] / "src" / "plaina" / "json_entries.py"
    installed = Path(entries.__file__).resolve()
    assert installed != candidate
    assert installed.read_bytes() == candidate.read_bytes()


@pytest.mark.parametrize("operation", ["entries", "from_entries"])
def test_factory_is_detached_and_matches_existing_ports(tmp_path, monkeypatch, operation):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        captured = code(runtime, root, entries)
        before = database_rows(runtime)
        boundary_calls = []

        def observe(function):
            def delegate(*args, **kwargs):
                boundary_calls.append(function.__name__)
                return function(*args, **kwargs)
            return delegate

        with monkeypatch.context() as guard, conversion_calls() as calls:
            for owner, names in ((runtime, ("invoke", "read", "evaluate")),
                                 (runtime.sources, ("read", "inspect", "retain"))):
                for name in names:
                    guard.setattr(owner, name, observe(getattr(owner, name)))
            body = entries.entries_definition(captured, operation)
            assert calls == [] and boundary_calls == []
        assert database_rows(runtime) == before
        schema = library.node_definition(captured, "encode_json")["ports"][0]["type"]
        assert schema == library.node_definition(captured, "decode_json")["ports"][-1]["type"]
        assert schema == library.node_definition(captured, "select")["ports"][0]["type"]
        assert body["ports"] == [
            {"id": "input", "direction": "in", "type": schema, "cardinality": "one", "mode": "value"},
            {"id": "run", "direction": "in", "type": {"type": "null"}, "cardinality": "one", "mode": "action"},
            {"id": "value", "direction": "out", "type": schema, "cardinality": "one", "mode": "value"}]
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
        assert body["implementation"] == {"kind": "python", "code": {**captured, "entrypoint": "execute_" + operation}}
        body["implementation"]["code"]["source"]["object"] = "changed"
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
        assert body["ports"][-1]["type"] == schema
        assert entries.entries_definition(captured, operation)["ports"][0]["type"] == schema
        detached_body = entries.entries_definition(captured, operation)
        captured["source"]["object"] = "caller change"
        assert detached_body["implementation"]["code"]["source"]["object"] != "caller change"
        assert execution_count(runtime) == 0


@pytest.mark.parametrize("operation", ["", "object_entries", "execute_entries", "merge", None, [], StringSubclass("entries")])
def test_factory_rejects_unknown_operations(operation):
    with pytest.raises(ApiError) as caught:
        entries.entries_definition({}, operation)
    assert caught.value.error["code"] == "invalid_declaration"


def test_editable_composition_capture_reopen_and_no_consumer_activation(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    original_text = '{"z":null,"a/b":{"n":-0.0},"__proto__":false}'
    original_object = {"z": None, "a/b": {"n": -0.0}, "__proto__": False}
    original_entries = [{"key": "__proto__", "value": False},
        {"key": "a/b", "value": {"n": -0.0}}, {"key": "z", "value": None}]
    expected_entries_text = '[{"key":"__proto__","value":false},{"key":"a/b","value":{"n":-0.0}},{"key":"z","value":null}]'
    with conversion_calls() as calls:
        with open_workspace(workspace) as runtime:
            root = page(runtime)
            captured = code(runtime, root, entries)
            lib_code = code(runtime, root, library)
            text_code = code(runtime, root, importlib.import_module("plaina.text"))
            declarations = {op: put(runtime, entries.entries_definition(captured, op))
                            for op in ("entries", "from_entries")}
            declarations.update({op: put(runtime, library.node_definition(lib_code, op))
                                 for op in ("decode_json", "select", "encode_json")})
            declarations["text"] = put(runtime, text_definition(text_code))
            declarations["sink"] = sink_definition(runtime, root, sink)
            assert calls == [] and execution_count(runtime) == 0
            source_bytes = {Path(module.__file__): Path(module.__file__).read_bytes()
                            for module in (entries, library, importlib.import_module("plaina.text"))}
            nodes = edit(runtime, root, [
                add("text", declarations["text"], initial={"text": "{}"}),
                add("decode", declarations["decode_json"]), add("entries", declarations["entries"]),
                add("select", declarations["select"], {"path": tagged([1, "value", "n"])}),
                add("from", declarations["from_entries"]),
                add("encode_entries", declarations["encode_json"]),
                add("encode_object", declarations["encode_json"]),
                add("sink", declarations["sink"], {"sink": str(sink)})])["refs"]
            assert calls == [] and execution_count(runtime) == 0
            edit(runtime, root, [binding(("text", "value"), ("decode", "input")),
                binding(("decode", "value"), ("entries", "input")),
                binding(("entries", "value"), ("select", "input")),
                binding(("entries", "value"), ("from", "input")),
                binding(("entries", "value"), ("encode_entries", "input")),
                binding(("from", "value"), ("encode_object", "input")),
                binding(("encode_object", "value"), ("sink", "input"))])
            change_state(runtime, nodes["text"], {"text": original_text})
            state_revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
            assert calls == [] and execution_count(runtime) == 0
            before = database_rows(runtime)
            for _ in range(2):
                assert evaluate(runtime, nodes["entries"])["value"] == tagged(original_entries)
                selected = evaluate(runtime, nodes["select"])["value"]["value"]
                assert type(selected) is float and math.copysign(1, selected) == -1
                assert evaluate(runtime, nodes["encode_entries"])["value"] == {
                    "kind": "text", "value": expected_entries_text}
                assert evaluate(runtime, nodes["from"])["value"] == tagged(original_object)
                assert evaluate(runtime, nodes["encode_object"])["value"] == {
                    "kind": "text", "value": '{"__proto__":false,"a/b":{"n":-0.0},"z":null}'}
                assert evaluate(runtime, nodes["sink"])["error"]["code"] == "activation_required"
            assert calls and database_rows(runtime) == before
            assert execution_count(runtime) == 0 and sink.read_bytes() == b"existing sink\x00\r\n"
            requests, receipts, results, executions = {}, {}, {}, {}
            for op, node, expected in (("entries", "entries", original_entries),
                                       ("from_entries", "from", original_object)):
                requests[op] = request(runtime, nodes[node], "retain-" + op)
                receipts[op] = runtime.invoke(requests[op])
                assert receipts[op]["error"] is None
                results[op] = saved(runtime, receipts[op])
                assert results[op]["value"] == tagged(expected)
                executions[op] = runtime.inspect(receipts[op]["refs"]["execution"])["body"]
                assert executions[op]["status"] == "succeeded"
                assert executions[op]["outputs"] == {"value": results[op]}
            state_source = {"kind": "state", "ref": nodes["text"], "revision": state_revision}
            def_source = lambda name: {"kind": "definition", **declarations[name]}
            consumed_sources = [state_source, def_source("text"), def_source("decode_json")]
            assert executions["entries"]["inputs"] == {"input": {
                "value": tagged(original_object), "sources": consumed_sources}}
            assert results["entries"]["sources"] == consumed_sources + [def_source("entries")]
            assert executions["from_entries"]["inputs"] == {"input": {
                "value": tagged(original_entries), "sources": consumed_sources + [def_source("entries")]}}
            assert results["from_entries"]["sources"] == consumed_sources + [def_source("entries"), def_source("from_entries")]
            for op in ("entries", "from_entries"):
                assert executions[op]["definition"] == declarations[op]
                assert runtime.inspect(declarations[op]["ref"])["body"]["implementation"]["code"] == {
                    **captured, "entrypoint": "execute_" + op}
            assert execution_count(runtime) == 2 and sink.read_bytes() == b"existing sink\x00\r\n"
            change_state(runtime, nodes["text"], {"text": '{"z":false,"a/b":{"n":2},"__proto__":null}'})
            later_entries = [{"key": "__proto__", "value": None},
                             {"key": "a/b", "value": {"n": 2}}, {"key": "z", "value": False}]
            later_object = {"__proto__": None, "a/b": {"n": 2}, "z": False}
            before = database_rows(runtime)
            assert evaluate(runtime, nodes["entries"])["value"] == tagged(later_entries)
            assert evaluate(runtime, nodes["select"])["value"] == tagged(2)
            assert evaluate(runtime, nodes["from"])["value"] == tagged(later_object)
            assert database_rows(runtime) == before
            later_request = request(runtime, nodes["entries"], "retain-later")
            later_receipt = runtime.invoke(later_request)
            later_result = saved(runtime, later_receipt)
            assert later_result["value"] == tagged(later_entries)
            assert state_source not in later_result["sources"]
            later_from_request = request(runtime, nodes["from"], "retain-later-object")
            later_from_receipt = runtime.invoke(later_from_request)
            later_from_result = saved(runtime, later_from_receipt)
            assert later_from_result["value"] == tagged(later_object)
            assert state_source not in later_from_result["sources"]
            before = database_rows(runtime)
            call_count = len(calls)
            for op in requests:
                assert saved(runtime, receipts[op]) == results[op]
                assert runtime.inspect(receipts[op]["refs"]["execution"])["body"] == executions[op]
                assert runtime.invoke(requests[op]) == receipts[op]
            assert len(calls) == call_count and database_rows(runtime) == before
            assert all(path.read_bytes() == data for path, data in source_bytes.items())
        with open_workspace(workspace) as runtime:
            before = database_rows(runtime)
            call_count = len(calls)
            for op in requests:
                assert saved(runtime, receipts[op]) == results[op]
                assert runtime.inspect(receipts[op]["refs"]["execution"])["body"] == executions[op]
                assert runtime.invoke(requests[op]) == receipts[op]
            assert saved(runtime, later_receipt) == later_result
            assert runtime.invoke(later_request) == later_receipt
            assert saved(runtime, later_from_receipt) == later_from_result
            assert runtime.invoke(later_from_request) == later_from_receipt
            conflict = deepcopy(requests["entries"])
            conflict["args"]["inputs"] = {"input": tagged({})}
            assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
            assert len(calls) == call_count and database_rows(runtime) == before
            assert execution_count(runtime) == 4 and sink.read_bytes() == b"existing sink\x00\r\n"
            assert all(path.read_bytes() == data for path, data in source_bytes.items())


@pytest.mark.parametrize("operation", ["entries", "from_entries"])
@pytest.mark.parametrize("settings,overrides,error", [
    ({}, {}, "missing_port"),
    ({"input": {"kind": "text", "value": "private-payload"}}, {}, "invalid_result"),
    ({"input": {"value": {}}}, {}, "invalid_command"),
    ({"input": tagged({})}, {"input": {"kind": "text", "value": "private-payload"}}, "invalid_command"),
    ({}, {"input": {"kind": "json"}}, "invalid_command")])
def test_real_pre_admission_refuses_missing_or_wrong_tags(tmp_path, operation, settings, overrides, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        declaration = put(runtime, entries.entries_definition(code(runtime, root, entries), operation))
        node = edit(runtime, root, [add("target", declaration, settings)])["refs"]["target"]
        before = execution_count(runtime)
        with conversion_calls() as calls:
            receipt = runtime.invoke(request(runtime, node, "refused", overrides))
            assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
            assert calls == []
        assert execution_count(runtime) == before == 0
        assert receipt["refs"] == {}


def json_producer(runtime, root, initial):
    source = '''def execute(context, inputs):
    observation = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": observation["value"]["value"]["payload"]},
                      "sources": observation["sources"]}}
'''
    file = command(runtime, "file.create", {"owner": root, "relative_path": "producer.py",
        "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    return put(runtime, {"ports": [deepcopy(library.node_definition({}, "select")["ports"][-1])],
        "defaults": {}, "state": {"schema": {"type": "object", "required": ["payload"],
            "additionalProperties": False, "properties": {"payload": {}}}, "initial": {"payload": initial}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {
            "source": capture, "sha256": hashlib.sha256(source.encode()).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute"}}})


@pytest.mark.parametrize("operation,payload,error,correction,expected", [
    ("entries", False, "invalid_command", {"ok": False}, [{"key": "ok", "value": False}]),
    ("entries", {"x": "a" * 65536}, "size_limit", {}, []),
    ("entries", {"x": "a" * 65520}, "size_limit", {}, []),
    ("entries", {"x": nested(14)}, "size_limit", {}, []),
    ("entries", {"x": [0] * 16378}, "size_limit", {}, []),
    ("from_entries", {}, "invalid_command", [], {}),
    ("from_entries", [{"key": "ok", "value": 0}, {"key": "private-payload"}],
     "invalid_command", [{"key": "ok", "value": [None, False, 0]}], {"ok": [None, False, 0]}),
    ("from_entries", [{"key": "ok", "value": 0}, {"key": "x", "value": 1}, {"key": "ok", "value": 0}],
     "invalid_command", [{"key": "ok", "value": 1}], {"ok": 1}),
    ("from_entries", [{"key": "x", "value": "a" * 65536}], "size_limit", [], {}),
    ("from_entries", [{"key": "x", "value": "a" * 65510}], "size_limit", [], {}),
    ("from_entries", [{"key": "x", "value": nested(15)}], "size_limit", [], {}),
    ("from_entries", [{"key": "x", "value": [0] * 16384}], "size_limit", [], {})])
def test_failed_occurrence_correct_producer_and_reopen(tmp_path, operation, payload, error, correction, expected):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        producer = json_producer(runtime, root, payload)
        target = put(runtime, entries.entries_definition(code(runtime, root, entries), operation))
        formatter = put(runtime, library.node_definition(code(runtime, root, library), "encode_json"))
        output = sink_definition(runtime, root, sink)
        nodes = edit(runtime, root, [add("producer", producer), add("target", target),
            add("format", formatter), add("sink", output, {"sink": str(sink)}),
            binding(("producer", "value"), ("target", "input")),
            binding(("target", "value"), ("format", "input")),
            binding(("format", "value"), ("sink", "input"))])["refs"]
        before = database_rows(runtime)
        assert evaluate(runtime, nodes["target"])["error"] == {"code": error,
            "message": "JSON entry conversion rejected: " + error, "refs": [], "evidence": []}
        assert database_rows(runtime) == before and execution_count(runtime) == 0
        original_request = request(runtime, nodes["target"], "retain-failure")
        receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": error, "message": "JSON entry conversion rejected: " + error,
                                  "refs": [], "evidence": []}
        assert failed["inputs"] == {"input": {"value": tagged(payload), "sources": [
            {"kind": "state", "ref": nodes["producer"], "revision": "s0"},
            {"kind": "definition", **producer}]}}
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert execution_count(runtime) == 1 and sink.read_bytes() == b"existing sink\x00\r\n"
        change_state(runtime, nodes["producer"], {"payload": correction})
        assert evaluate(runtime, nodes["target"])["value"] == tagged(expected)
        fresh_request = request(runtime, nodes["target"], "retain-correction")
        fresh = runtime.invoke(fresh_request)
        result = saved(runtime, fresh)
        assert result["value"] == tagged(expected)
        assert runtime.inspect(fresh["refs"]["execution"])["body"]["status"] == "succeeded"
        assert {"kind": "state", "ref": nodes["producer"], "revision": "s0"} not in result["sources"]
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert execution_count(runtime) == 2 and sink.read_bytes() == b"existing sink\x00\r\n"
    with open_workspace(workspace) as runtime:
        before = database_rows(runtime)
        with conversion_calls() as calls:
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
            assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
            assert saved(runtime, fresh) == result
            assert runtime.invoke(original_request) == receipt
            assert runtime.invoke(fresh_request) == fresh
            assert calls == []
        assert database_rows(runtime) == before
        assert execution_count(runtime) == 2 and sink.read_bytes() == b"existing sink\x00\r\n"


def test_decoded_duplicate_keys_and_source_artifact_refusals(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        captured = code(runtime, root, entries)
        valid_body = entries.entries_definition(captured, "from_entries")
        valid = put(runtime, valid_body)
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            body = deepcopy(valid_body)
            body["implementation"]["code"][field] = "f" * 64
            receipt = runtime.invoke({"id": "refuse-" + field, "op": "definition.put", "args": {"body": body}})
            assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
            assert receipt["refs"] == {}
            assert runtime.inspect(valid["ref"])["body"] == valid_body
        text = put(runtime, text_definition(code(runtime, root, importlib.import_module("plaina.text"))))
        decode = put(runtime, library.node_definition(code(runtime, root, library), "decode_json"))
        nodes = edit(runtime, root, [add("text", text, initial={"text":
            '[{"key":"a","value":false},{"key":"b","value":null},{"key":"\\u0061","value":false}]'}),
            add("decode", decode), add("target", valid),
            binding(("text", "value"), ("decode", "input")),
            binding(("decode", "value"), ("target", "input"))])["refs"]
        receipt = runtime.invoke(request(runtime, nodes["target"], "duplicate"))
        assert receipt["disposition"] == "accepted"
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == "invalid_command"
        assert failed["inputs"]["input"]["value"] == tagged([
            {"key": "a", "value": False}, {"key": "b", "value": None}, {"key": "a", "value": False}])
        assert execution_count(runtime) == 1


def test_documented_workflow(tmp_path):
    guide = Path(__file__).resolve().parents[1] / "docs" / "json-entries.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    namespace = {}
    exec(compile(example, str(guide), "exec"), namespace)
    namespace["demo"](tmp_path / "workspace")


@pytest.mark.parametrize("operation,payload,expected", [
    ("entries", HOSTILE_OBJECT, HOSTILE_ENTRIES),
    ("from_entries", HOSTILE_ENTRIES, HOSTILE_OBJECT)])
def test_complete_hostile_values_at_real_consumption(tmp_path, operation, payload, expected):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        producer = json_producer(runtime, root, payload)
        declaration = put(runtime, entries.entries_definition(code(runtime, root, entries), operation))
        nodes = edit(runtime, root, [add("producer", producer), add("target", declaration),
            binding(("producer", "value"), ("target", "input"))])["refs"]
        before = database_rows(runtime)
        preview = evaluate(runtime, nodes["target"])
        assert preview["value"] == tagged(expected)
        assert database_rows(runtime) == before and execution_count(runtime) == 0
        receipt = runtime.invoke(request(runtime, nodes["target"], "retain-hostile"))
        retained = saved(runtime, receipt)
        assert retained == preview
        actual = retained["value"]["value"]
        if operation == "from_entries":
            assert_numbers(actual)
        else:
            assert [type(v) for v in actual[11]["value"]] == [type(None), bool, int, float, float]
            assert math.copysign(1, actual[6]["value"]["n"]) == -1
            assert math.copysign(1, actual[11]["value"][3]) == 1
            assert math.copysign(1, actual[11]["value"][4]) == -1
        # Both preview and retained readback are detached observations.
        original = deepcopy(retained)
        preview["value"]["value"] = "changed preview"
        retained["value"]["value"] = "changed saved-output read"
        assert saved(runtime, receipt) == original
        assert evaluate(runtime, nodes["target"]) == original
        assert execution_count(runtime) == 1


@pytest.mark.parametrize("execute", [entries.execute_entries, entries.execute_from_entries])
@pytest.mark.parametrize("inputs", [{}, {"input": None}, {"input": {}},
    {"input": {"value": {"kind": "text", "value": {}}}},
    {"input": {"value": {"value": {}}}},
    {"input": {"value": {"kind": "json", "value": {}, "extra": 0}}}])
def test_direct_leaf_abi_rejects_malformed_tagged_inputs(execute, inputs):
    rejects(lambda value: execute(None, value), inputs, "invalid_command")
