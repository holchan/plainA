"""Behavioral composition checks using real Runtime, SQLite and FileStore."""

import hashlib
import importlib
import json
import math
from contextlib import closing
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import uuid

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.math_nodes as math_nodes
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore


def command(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


def code(runtime, module):
    data = Path(module.__file__).read_bytes()
    return {"source": runtime.sources.retain(data), "sha256": hashlib.sha256(data).hexdigest(),
            # Source-tree runs have no installed wheel identity. This explicit
            # author-supplied pin is not evidence of an installed artifact.
            "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64,
            "entrypoint": "unused"}


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]


def add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def connect(source, target, port="input", order=0):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": order, "read": "current"}}


def json_value(value):
    return {"kind": "json", "value": value}


def text_value(value):
    return {"kind": "text", "value": value}


def evaluate(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def file_sink(runtime, captured):
    # Trusted authored leaf, executed by Runtime with a real filesystem effect.
    source = b'''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
'''
    body = library.node_definition(captured, "encode_json")
    body["ports"][0]["type"] = body["ports"][-1]["type"]
    body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    body["implementation"]["code"].update(source=runtime.sources.retain(source),
        sha256=hashlib.sha256(source).hexdigest(), entrypoint="execute")
    return put(runtime, body)


def object_composition(runtime, root, captured, sink_path, second_key="a/b.\U0001f680"):
    definitions = {operation: put(runtime, library.node_definition(captured, operation))
                   for operation in ("decode_json", "object", "merge", "encode_json")}
    definitions["text"] = put(runtime, text_definition(code(runtime, importlib.import_module("plaina.text"))))
    definitions["sink"] = file_sink(runtime, captured)
    edits = [add("key_a", definitions["text"], state={"text": "__proto__"}),
             add("key_b", definitions["text"], state={"text": second_key}),
             add("value_a", definitions["text"], state={"text":
                 '{"nested":[null,false,0,[],{"$ref":"missing/source"}]}'}),
             add("value_b", definitions["text"], state={"text": "false"}),
             add("parse_a", definitions["decode_json"]), add("parse_b", definitions["decode_json"]),
             add("a", definitions["object"]), add("b", definitions["object"]),
             add("merge", definitions["merge"]), add("encode", definitions["encode_json"]),
             add("sink", definitions["sink"], {"sink": str(sink_path)}),
             connect("value_a", "parse_a"), connect("value_b", "parse_b"),
             connect("parse_a", "a"), connect("parse_b", "b"),
             connect("key_a", "a", "key"), connect("key_b", "b", "key"),
             # Binding insertion order deliberately differs from consumption order.
             connect("b", "merge", "items", 20), connect("a", "merge", "items", 10),
             connect("merge", "encode"), connect("encode", "sink")]
    return edit(runtime, root, edits), definitions


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute("SELECT count(*) FROM executions").fetchone()[0]


def submission(runtime, node, inputs=None):
    return {"target": {"node": node, "port": "run"},
            "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
            "inputs": inputs or {}, "parent": None}


def output_request(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


@pytest.fixture
def graph(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Data"})["refs"]["composition"]
        yield runtime, root, code(runtime, library)


def leaf(graph, operation, settings=None):
    runtime, root, captured = graph
    definition = put(runtime, library.node_definition(captured, operation))
    return edit(runtime, root, [add(uuid.uuid4().hex, definition, settings)]).popitem()[1]


@pytest.mark.parametrize("operation,settings,expected", [
    ("decode_json", {"input": text_value(' {"label":"caf\u00e9","items":[null,false,2]} ')},
     json_value({"label": "caf\u00e9", "items": [None, False, 2]})),
    ("encode_json", {"input": json_value([None, False, "", "\U0001f680"])},
     text_value('[null,false,"","\U0001f680"]')),
    ("encode_text", {"input": text_value("\u00e9\x00\U0001f680")},
     json_value([195, 169, 0, 240, 159, 154, 128])),
    ("decode_text", {"input": json_value([195, 169, 0, 240, 159, 154, 128])},
     text_value("\u00e9\x00\U0001f680")),
    ("encode_text", {"input": text_value("")}, json_value([])),
    ("decode_text", {"input": json_value([])}, text_value("")),
    ("select", {"input": json_value({"a/b": [{"": None}]}),
                "path": json_value(["a/b", 0, ""])}, json_value(None)),
    ("select", {"input": json_value({"0": False}), "path": json_value(["0"])}, json_value(False)),
    ("select", {"input": json_value([1, 2]), "path": json_value([])}, json_value([1, 2])),
    ("object", {"key": text_value("a/b.\U0001f680"), "input": json_value([None, False, 0])},
     json_value({"a/b.\U0001f680": [None, False, 0]})),
    ("collect", {}, json_value([])),
    ("concat", {}, json_value([])),
    ("merge", {}, json_value({})),
    ("length", {"input": json_value([])}, json_value(0)),
    ("length", {"input": json_value([1, 1, {"nested": [False]}])}, json_value(3)),
    ("length", {"input": json_value({})}, json_value(0)),
    ("length", {"input": json_value("")}, json_value(0)),
    ("length", {"input": json_value({"__proto__": None, "Ω": False, "名前": [1]})}, json_value(3)),
    ("length", {"input": json_value("A\U0001f680e\u0301\x00\r\n")}, json_value(7)),
])
def test_runtime_transform_values(graph, operation, settings, expected):
    runtime, _, _ = graph
    node = leaf(graph, operation, settings)
    result = evaluate(runtime, node)
    assert result["value"] == expected
    if operation == "length":
        assert type(result["value"]["value"]) is int
    definition = runtime.inspect(node)["body"]["definition"]
    assert {"kind": "definition", **definition} in result["sources"]
    assert runtime.inspect(definition["ref"])["body"]["execution"] == {"behavior": "pure", "effects": []}
    assert isinstance(runtime.sources, FileStore)
    assert evaluate(runtime, node) == result
    assert execution_count(runtime) == 0
    receipt = command(runtime, "execution.submit", submission(runtime, node), "capture")
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded"
    expected_inputs = settings or {"items": json_value([])}
    assert {key: observation["value"] for key, observation in execution["inputs"].items()} == expected_inputs
    for key, observation in execution["inputs"].items():
        if expected_inputs[key]["kind"] == "text":
            assert len(observation["sources"]) == 1
            source = observation["sources"][0]
            assert source["kind"] == "capture"
            assert runtime.read({"kind": "capture", "capture": source["ref"]}) == observation
        else:
            assert observation["sources"] == []
    saved = runtime.read(output_request(receipt))
    assert saved["value"] == expected
    assert saved == execution["outputs"]["value"]
    assert execution_count(runtime) == 1


@pytest.mark.parametrize("key,payload", [
    ("", None), ("caf\u00e9\U0001f680", False), ("a.b", 0), ("a/b", ""),
    ("__proto__", [None, False, 0, [], {}]),
    ("${literal}", {"$ref": "missing/source", "kind": "ref", "value": {"object": "absent"}}),
])
def test_object_preserves_literal_keys_and_json_payloads(graph, key, payload):
    runtime, _, _ = graph
    settings = {"key": text_value(key), "input": json_value(payload)}
    node = leaf(graph, "object", settings)
    result = evaluate(runtime, node)
    assert result["value"] == json_value({key: payload})
    assert type(result["value"]["value"][key]) is type(payload)
    # Mutating returned observations and caller-owned settings cannot edit the node.
    result["value"]["value"][key] = "changed observation"
    settings["input"]["value"] = "changed caller input"
    assert evaluate(runtime, node)["value"] == json_value({key: payload})
    assert execution_count(runtime) == 0


def test_object_declaration_uses_existing_tagged_schemas(graph):
    _, _, captured = graph
    body = library.node_definition(captured, "object")
    text_schema = library.node_definition(captured, "decode_json")["ports"][0]["type"]
    json_schema = library.node_definition(captured, "encode_json")["ports"][0]["type"]
    assert body["ports"] == [
        {"id": "key", "direction": "in", "type": text_schema, "cardinality": "one", "mode": "value"},
        {"id": "input", "direction": "in", "type": json_schema, "cardinality": "one", "mode": "value"},
        {"id": "run", "direction": "in", "type": {"type": "null"}, "cardinality": "one", "mode": "action"},
        {"id": "value", "direction": "out", "type": json_schema, "cardinality": "one", "mode": "value"}]
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"] == {**captured, "entrypoint": "execute_object"}
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    body["ports"][1]["type"]["properties"]["kind"]["const"] = "changed"
    body["implementation"]["code"]["sha256"] = "b" * 64
    assert library.node_definition(captured, "object")["ports"][0]["type"] == text_schema
    assert library.node_definition(captured, "object")["ports"][1]["type"] == json_schema
    assert captured["sha256"] != "b" * 64


@pytest.mark.parametrize("settings,error", [
    ({"input": json_value("private-payload")}, "missing_port"),
    ({"key": text_value("private-payload")}, "missing_port"),
    ({"key": json_value("private-payload"), "input": json_value(0)}, "invalid_result"),
    ({"key": text_value("private-payload"), "input": text_value("private-payload")}, "invalid_result"),
    *[({"key": text_value(key), "input": json_value("private-payload")}, "invalid_command")
      for key in (None, False, 0, [], {})],
    ({"key": text_value("private-payload"), "input": json_value([0] * 99_998)}, "value_limit"),
])
def test_object_failure_blocks_output_and_explicit_sink(graph, tmp_path, settings, error):
    runtime, root, captured = graph
    sink_path = tmp_path / "sink.json"
    object_definition = put(runtime, library.node_definition(captured, "object"))
    encode = put(runtime, library.node_definition(captured, "encode_json"))
    sink = file_sink(runtime, captured)
    refs = edit(runtime, root, [add("object", object_definition, settings), add("encode", encode),
        add("sink", sink, {"sink": str(sink_path)}), connect("object", "encode"), connect("encode", "sink")])
    for node in ("object", "encode"):
        result = evaluate(runtime, refs[node])
        assert set(result) == {"error"}
        assert result["error"]["code"] == error
        assert "private-payload" not in str(result)
    failed = runtime.invoke({"id": "invalid-object", "op": "execution.submit", "args": {
        "target": {"node": refs["sink"], "port": "run"}, "expected_definition": sink["revision"],
        "inputs": {}, "parent": None}})
    assert failed["error"]["code"] == error
    assert not failed["refs"]
    assert "private-payload" not in str(failed)
    assert not sink_path.exists()
    assert execution_count(runtime) == 0


@pytest.mark.parametrize("port", ["key", "input"])
def test_object_invalid_unicode_is_rejected_at_runtime_admission(graph, port):
    runtime, root, captured = graph
    definition = put(runtime, library.node_definition(captured, "object"))
    settings = {"key": text_value("private-payload"), "input": json_value("private-payload")}
    settings[port]["value"] += "\ud800"
    before = runtime.inspect(root)
    result = runtime.invoke({"id": "invalid-unicode", "op": "graph.edit", "args": {
        "composition": root, "expected_revision": before["body"]["graph_revision"],
        "edits": [add("object", definition, settings)]}})
    assert result["error"]["code"] == "invalid_utf8"
    assert "private-payload" not in str(result)
    assert runtime.inspect(root) == before
    assert execution_count(runtime) == 0


@pytest.mark.parametrize("budget", ["byte", "depth", "value"])
def test_object_wrapper_obeys_strict_codec_output_budgets(budget):
    # Each payload fits the codec on its own; adding the object exceeds a budget.
    if budget == "byte":
        payload = "x" * (Limits().max_bytes - 2)
    elif budget == "depth":
        payload = 0
        for _ in range(Limits().max_depth):
            payload = [payload]
    else:
        payload = [0] * (Limits().max_values - 2)
    encode_json(payload)
    inputs = {"key": {"value": text_value("private-payload"), "sources": []},
              "input": {"value": json_value(payload), "sources": []}}
    with pytest.raises(ApiError) as caught:
        library.execute_object(None, inputs)
    assert caught.value.error["code"] == budget + "_limit"
    assert "private-payload" not in str(caught.value.error)


@pytest.mark.parametrize("operation,settings,error", [
    ("decode_json", {"input": text_value(' {"private-payload":1,"private-payload":2}')}, "duplicate_key"),
    ("decode_json", {"input": text_value(' {"private-payload": NaN}')}, "non_finite_number"),
    ("decode_json", {"input": text_value("private-payload")}, "invalid_json"),
    ("decode_json", {"input": text_value(r'"\ud800"')}, "invalid_unicode"),
    ("decode_json", {"input": text_value("[" * 65 + "0" + "]" * 65)}, "depth_limit"),
    ("decode_text", {"input": json_value([255])}, "invalid_utf8"),
    ("decode_text", {"input": json_value([256])}, "invalid_result"),
    ("decode_text", {"input": json_value([True])}, "invalid_result"),
    ("decode_text", {"input": json_value("private-payload")}, "invalid_result"),
    ("select", {"input": json_value({"private-payload": None}), "path": json_value(["absent"])}, "missing_key"),
    ("select", {"input": json_value([None]), "path": json_value([1])}, "invalid_index"),
    ("select", {"input": json_value([None]), "path": json_value(["0"])}, "invalid_selection"),
    ("select", {"input": json_value(None), "path": json_value([0])}, "invalid_selection"),
    ("select", {"input": json_value([0]), "path": json_value([-1])}, "invalid_result"),
    ("select", {"input": json_value([0]), "path": json_value([True])}, "invalid_result"),
    ("encode_json", {"input": text_value("private-payload")}, "invalid_result"),
    ("decode_json", {}, "missing_port"),
])
def test_invalid_runtime_inputs_are_visible_without_payloads(graph, operation, settings, error):
    runtime, _, _ = graph
    node = leaf(graph, operation, settings)
    result = evaluate(runtime, node)
    assert result["error"]["code"] == error
    assert "private-payload" not in str(result)


@pytest.mark.parametrize("operation,documents,members,expected", [
    ("collect", ['null', 'false', 'null'], [None, False, None], [None, False, None]),
    ("concat", ['[1,null]', '[]', '[false,[2]]'], [[1, None], [], [False, [2]]], [1, None, False, [2]]),
    ("merge", ['{"a":null}', '{}', '{"b":false}'], [{"a": None}, {}, {"b": False}], {"a": None, "b": False}),
])
def test_ordered_many_bindings_use_tagged_json_values(graph, operation, documents, members, expected):
    runtime, root, captured = graph
    decode = put(runtime, library.node_definition(captured, "decode_json"))
    transform = put(runtime, library.node_definition(captured, operation))
    edits = [add("transform", transform)]
    # Insertion order deliberately differs from binding order.
    for index in reversed(range(len(documents))):
        key = "document" + str(index)
        edits += [add(key, decode, {"input": text_value(documents[index])}),
                  connect(key, "transform", "items", index * 10)]
    refs = edit(runtime, root, edits)
    result = evaluate(runtime, refs["transform"])
    assert result["value"] == json_value(expected)
    assert {"kind": "definition", **decode} in result["sources"]
    assert {"kind": "definition", **transform} in result["sources"]
    assert execution_count(runtime) == 0
    receipt = command(runtime, "execution.submit", submission(runtime, refs["transform"]), "capture-many")
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded"
    assert execution["inputs"] == {"items": {
        "value": json_value([json_value(member) for member in members]),
        "sources": [{"kind": "definition", **decode}]}}
    assert runtime.read(output_request(receipt)) == {
        "value": json_value(expected),
        "sources": [{"kind": "definition", **decode}, {"kind": "definition", **transform}]}
    assert execution_count(runtime) == 1


@pytest.mark.parametrize("operation,documents,error", [
    ("concat", ['[1]', 'null'], "invalid_collection"),
    ("merge", ['{}', '[]'], "invalid_collection"),
    ("merge", ['{"private-payload":1}', '{"private-payload":1}'], "duplicate_key"),
])
def test_collections_refuse_invalid_members_and_duplicate_keys(graph, operation, documents, error):
    runtime, root, captured = graph
    decode = put(runtime, library.node_definition(captured, "decode_json"))
    target = put(runtime, library.node_definition(captured, operation))
    edits = [add("target", target)]
    for index, document in enumerate(documents):
        key = str(index)
        edits += [add(key, decode, {"input": text_value(document)}), connect(key, "target", "items", index)]
    refs = edit(runtime, root, edits)
    result = evaluate(runtime, refs["target"])
    assert result["error"]["code"] == error
    assert "private-payload" not in str(result)


def test_declarations_are_detached_and_reject_unknown_operations(graph):
    _, _, captured = graph
    original = dict(captured)
    first = library.node_definition(captured, "select")
    first["ports"][0]["type"]["properties"]["kind"]["const"] = "text"
    first["implementation"]["code"]["sha256"] = "b" * 64
    second = library.node_definition(captured, "select")
    assert second["ports"][0]["type"]["properties"]["kind"]["const"] == "json"
    assert captured == original
    for operation in ("unknown", None, []):
        with pytest.raises(ApiError) as caught:
            library.node_definition(captured, operation)
        assert caught.value.error["code"] == "invalid_declaration"


def test_length_declaration_matches_numeric_math_ports(graph):
    _, _, captured = graph
    body = library.node_definition(captured, "length")
    tagged_json = {"type": "object", "required": ["kind", "value"],
                   "additionalProperties": False,
                   "properties": {"kind": {"const": "json"}, "value": {}}}
    tagged_number = {"type": "object", "required": ["kind", "value"],
                     "additionalProperties": False,
                     "properties": {"kind": {"const": "json"}, "value": {"type": "number"}}}
    assert body["ports"] == [
        {"id": "input", "direction": "in", "type": tagged_json,
         "cardinality": "one", "mode": "value"},
        {"id": "run", "direction": "in", "type": {"type": "null"},
         "cardinality": "one", "mode": "action"},
        {"id": "value", "direction": "out", "type": tagged_number,
         "cardinality": "one", "mode": "value"},
    ]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"] == {**captured, "entrypoint": "execute_length"}
    arithmetic = math_nodes.math_definition(captured, "add")
    assert tagged_number == next(port["type"] for port in arithmetic["ports"] if port["id"] == "left")
    body["ports"][-1]["type"]["properties"]["value"]["type"] = "boolean"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "text"
    body["implementation"]["code"]["sha256"] = "b" * 64
    fresh = library.node_definition(captured, "length")
    assert fresh["ports"][0]["type"] == tagged_json
    assert fresh["ports"][-1]["type"] == tagged_number
    assert fresh["implementation"]["code"] == {**captured, "entrypoint": "execute_length"}


@pytest.mark.parametrize("operation", ["decode_json", "object"])
def test_source_digest_is_validated_by_real_runtime(graph, operation):
    runtime, _, captured = graph
    body = library.node_definition(captured, operation)
    body["implementation"]["code"]["sha256"] = "b" * 64
    receipt = runtime.invoke({"id": "bad-source", "op": "definition.put", "args": {"body": body}})
    assert receipt["error"]["code"] == "integrity_error"


def test_utf8_nodes_connect_through_the_declared_octet_schema(graph):
    runtime, root, captured = graph
    encode = put(runtime, library.node_definition(captured, "encode_text"))
    decode = put(runtime, library.node_definition(captured, "decode_text"))
    refs = edit(runtime, root, [add("encode", encode, {"input": text_value("\ufeffcaf\u00e9\r\n")}),
                               add("decode", decode), connect("encode", "decode")])
    result = evaluate(runtime, refs["decode"])
    assert result["value"] == text_value("\ufeffcaf\u00e9\r\n")
    assert {"kind": "definition", **encode} in result["sources"]
    assert {"kind": "definition", **decode} in result["sources"]


def test_adoption_runs_new_captured_code_and_retains_old_source(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        original = code(runtime, library)
        old = put(runtime, library.node_definition(original, "encode_json"))
        root = command(runtime, "composition.create", {"name": "Code revisions"})["refs"]["composition"]
        node = edit(runtime, root, [add("format", old, {"input": json_value("original")})])["format"]
        before = evaluate(runtime, node)
        assert before["value"] == text_value('"original"')
        # An authored implementation edit is retained and adopted through public
        # commands. The old definition still names its original immutable bytes.
        data = Path(library.__file__).read_text(encoding="utf-8").replace(
            'data = _codec(encode_json, inputs["input"]["value"]["value"])',
            'data = b\'"revised"\'').encode("utf-8")
        revised = {**original, "source": runtime.sources.retain(data),
                   "sha256": hashlib.sha256(data).hexdigest()}
        assert revised["sha256"] != original["sha256"]
        new = put(runtime, library.node_definition(revised, "encode_json"))
        edit(runtime, root, [{"kind": "adopt", "child": "format", "definition": new}])
        after = evaluate(runtime, node)
        assert after["value"] == text_value('"revised"')
        assert {"kind": "definition", **new} in after["sources"]
        assert {"kind": "definition", **old} not in after["sources"]
        assert runtime.inspect(old["ref"])["body"]["implementation"]["code"] == {
            **original, "entrypoint": "execute_encode_json"}
    with open_workspace(workspace) as runtime:
        assert evaluate(runtime, node)["value"] == text_value('"revised"')
        old_bytes = runtime.read({"kind": "capture", "capture": original["source"]})
        assert hashlib.sha256(old_bytes["value"]["value"].encode()).hexdigest() == original["sha256"]


def test_composition_captures_revisions_and_saved_outputs_survive_edits_and_reopen(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    sink_path = tmp_path / "sink.json"
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        captured = code(runtime, library)
        root = command(runtime, "composition.create", {"name": "Report"})["refs"]["composition"]
        definitions = {operation: put(runtime, library.node_definition(captured, operation))
                       for operation in ("decode_json", "select", "collect", "encode_json")}
        text = put(runtime, text_definition(code(runtime, importlib.import_module("plaina.text"))))
        sink = file_sink(runtime, captured)
        assert execution_count(runtime) == 0
        edits = [add("source", text, state={"text": '{"rows":[{"name":"Ada"}]}'}),
                 add("parse", definitions["decode_json"]),
                 add("select", definitions["select"], {"path": json_value(["rows", 0, "name"])}),
                 add("collect", definitions["collect"]), add("encode", definitions["encode_json"]),
                 add("sink", sink, {"sink": str(sink_path)}),
                 connect("source", "parse"), connect("parse", "select"),
                 connect("select", "collect", "items", 20), connect("select", "collect", "items", 10),
                 connect("collect", "encode"), connect("encode", "sink")]
        refs = edit(runtime, root, edits)
        assert execution_count(runtime) == 0
        original_state = runtime.inspect(refs["source"])["body"]["state_revision"]
        preview = evaluate(runtime, refs["encode"])
        assert preview["value"] == text_value('["Ada","Ada"]')
        assert evaluate(runtime, refs["encode"]) == preview
        assert evaluate(runtime, refs["sink"])["error"]["code"] == "activation_required"
        assert not sink_path.exists()
        assert execution_count(runtime) == 0
        args = submission(runtime, refs["encode"])
        receipt = command(runtime, "execution.submit", args, "first")
        request = output_request(receipt)
        saved = runtime.read(request)
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        # Exact input observation and provenance order, authored separately from
        # preview. The formatter consumes JSON; Text's state revision is retained.
        consumed = {"input": {"value": json_value(["Ada", "Ada"]), "sources": [
            {"kind": "state", "ref": refs["source"], "revision": original_state},
            {"kind": "definition", **text},
            *[{"kind": "definition", **definitions[operation]}
              for operation in ("decode_json", "select", "collect")]]}}
        assert execution["inputs"] == consumed
        assert saved == {"value": text_value('["Ada","Ada"]'), "sources": [
            *consumed["input"]["sources"], {"kind": "definition", **definitions["encode_json"]}]}
        assert execution_count(runtime) == 1
        assert not sink_path.exists()
        adapter = runtime.read({"kind": "capture", "capture": captured["source"]})
        assert adapter["value"] == text_value(Path(library.__file__).read_bytes().decode("utf-8"))
        for definition in definitions.values():
            assert runtime.inspect(definition["ref"])["body"]["implementation"]["code"]["source"] == captured["source"]
        text_source = runtime.inspect(text["ref"])["body"]["implementation"]["code"]["source"]
        original_text_source = runtime.read({"kind": "capture", "capture": text_source})
        command(runtime, "state.compare_set", {"instance": refs["source"],
            "expected_revision": original_state, "value": {"text": '{"rows":[{"name":"Lin"}]}'}})
        revised = evaluate(runtime, refs["encode"])
        assert revised["value"] == text_value('["Lin","Lin"]')
        assert {"kind": "state", "ref": refs["source"], "revision": original_state} not in revised["sources"]
        assert command(runtime, "execution.submit", args, "first") == receipt
        assert runtime.read(request) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        second = command(runtime, "execution.submit", args, "second")
        assert runtime.read(output_request(second))["value"] == text_value('["Lin","Lin"]')
        assert execution_count(runtime) == 2
        assert not sink_path.exists()
        sink_args = submission(runtime, refs["sink"])
        sink_receipt = command(runtime, "execution.submit", sink_args, "write-file")
        assert sink_path.read_bytes() == b'["Lin","Lin"]'
        assert command(runtime, "execution.submit", sink_args, "write-file") == sink_receipt
        assert sink_path.read_bytes() == b'["Lin","Lin"]'
        assert execution_count(runtime) == 3
        state = runtime.inspect(refs["source"])["body"]["state_revision"]
        command(runtime, "state.compare_set", {"instance": refs["source"], "expected_revision": state,
            "value": {"text": '{"rows":[]}'}})
        failed = runtime.invoke({"id": "invalid-input", "op": "execution.submit", "args": args})
        assert failed["error"]["code"] == "invalid_index"
        assert execution_count(runtime) == 3
        assert runtime.read(request) == saved
    with open_workspace(workspace) as runtime:
        assert runtime.read(request) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        # Guards only cover replay: persistence stays real, and any fresh source
        # read (including Text's state_current), retention or evaluation fails.
        def unexpected_read(*args, **kwargs):
            pytest.fail("Accepted-command replay read a source")

        with monkeypatch.context() as guard:
            guard.setattr(runtime, "read", unexpected_read)
            guard.setattr(runtime.sources, "read", unexpected_read)
            guard.setattr(runtime.sources, "retain", unexpected_read)
            assert command(runtime, "execution.submit", args, "first") == receipt
            assert command(runtime, "execution.submit", sink_args, "write-file") == sink_receipt
        conflicting = runtime.invoke({"id": "first", "op": "execution.submit",
            "args": {**args, "inputs": {"input": json_value("changed")}}})
        assert conflicting["error"]["code"] == "command_conflict"
        assert not conflicting["refs"]
        assert execution_count(runtime) == 3
        assert sink_path.read_bytes() == b'["Lin","Lin"]'
        assert evaluate(runtime, refs["encode"])["error"]["code"] == "invalid_index"
        capture = runtime.read({"kind": "capture", "capture": captured["source"]})
        assert capture == adapter
        assert hashlib.sha256(capture["value"]["value"].encode()).hexdigest() == captured["sha256"]
        assert runtime.read({"kind": "capture", "capture": text_source}) == original_text_source


@pytest.mark.parametrize("changed_source,new_text,expected_object,expected_text", [
    ("value_a", '[true,0,null]', {"__proto__": [True, 0, None], "a/b.\U0001f680": False},
     '{"__proto__":[true,0,null],"a/b.\U0001f680":false}'),
    ("key_a", "", {"": {"nested": [None, False, 0, [], {"$ref": "missing/source"}]},
                   "a/b.\U0001f680": False},
     '{"":{"nested":[null,false,0,[],{"$ref":"missing/source"}]},"a/b.\U0001f680":false}'),
])
def test_dynamic_objects_preserve_consumed_facts_after_edits_and_reopen(
        tmp_path, changed_source, new_text, expected_object, expected_text):
    workspace = tmp_path / "workspace"
    sink_path = tmp_path / "sink.json"
    original_object = {"__proto__": {"nested": [None, False, 0, [], {"$ref": "missing/source"}]},
                       "a/b.\U0001f680": False}
    original_text = '{"__proto__":{"nested":[null,false,0,[],{"$ref":"missing/source"}]},"a/b.\U0001f680":false}'
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        captured = code(runtime, library)
        adapter_observation = runtime.read({"kind": "capture", "capture": captured["source"]})
        assert adapter_observation["value"] == text_value(Path(library.__file__).read_bytes().decode("utf-8"))
        root = command(runtime, "composition.create", {"name": "Dynamic fields"})["refs"]["composition"]
        refs, definitions = object_composition(runtime, root, captured, sink_path)
        assert not sink_path.exists()
        assert execution_count(runtime) == 0
        assert evaluate(runtime, refs["a"])["value"] == json_value({"__proto__": original_object["__proto__"]})
        assert evaluate(runtime, refs["b"])["value"] == json_value({"a/b.\U0001f680": False})
        assert evaluate(runtime, refs["merge"])["value"] == json_value(original_object)
        assert evaluate(runtime, refs["encode"])["value"] == text_value(original_text)
        assert evaluate(runtime, refs["sink"])["error"]["code"] == "activation_required"
        assert not sink_path.exists()
        assert execution_count(runtime) == 0
        originals = {key: evaluate(runtime, refs[key]) for key in ("key_a", "key_b", "value_a", "value_b")}
        args = {"target": {"node": refs["sink"], "port": "run"},
                "expected_definition": definitions["sink"]["revision"], "inputs": {}, "parent": None}
        receipt = command(runtime, "execution.submit", args, "publish-object")
        assert sink_path.read_bytes() == original_text.encode("utf-8")
        assert execution_count(runtime) == 1
        request = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
        saved = runtime.read(request)
        assert saved["value"] == text_value(original_text)
        consumed = runtime.inspect(receipt["refs"]["execution"])["body"]["inputs"]
        assert consumed["input"]["value"] == text_value(original_text)
        for definition in definitions.values():
            assert {"kind": "definition", **definition} in saved["sources"]
        for observation in originals.values():
            assert all(source in saved["sources"] for source in observation["sources"])
        retained = [(source["ref"], runtime.read({"kind": "capture", "capture": source["ref"]}))
                    for source in saved["sources"] if source["kind"] == "capture"]
        # Explicit text consumption retains the exact encoded document in FileStore.
        assert any(observation["value"] == text_value(original_text) for _, observation in retained)
        old_revision = runtime.inspect(refs[changed_source])["body"]["state_revision"]
        command(runtime, "state.compare_set", {"instance": refs[changed_source],
            "expected_revision": old_revision, "value": {"text": new_text}})
        assert evaluate(runtime, refs["merge"])["value"] == json_value(expected_object)
        revised = evaluate(runtime, refs["encode"])
        assert revised["value"] == text_value(expected_text)
        assert {"kind": "state", "ref": refs[changed_source], "revision": old_revision} not in revised["sources"]
        assert command(runtime, "execution.submit", args, "publish-object") == receipt
        assert sink_path.read_bytes() == original_text.encode("utf-8")
        assert runtime.read(request) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["inputs"] == consumed
    with open_workspace(workspace) as runtime:
        assert runtime.read(request) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["inputs"] == consumed
        assert evaluate(runtime, refs["merge"])["value"] == json_value(expected_object)
        assert evaluate(runtime, refs["encode"])["value"] == text_value(expected_text)
        assert runtime.read({"kind": "capture", "capture": captured["source"]}) == adapter_observation
        for capture, observation in retained:
            assert runtime.read({"kind": "capture", "capture": capture}) == observation
        assert command(runtime, "execution.submit", args, "publish-object") == receipt
        assert execution_count(runtime) == 1
        assert sink_path.read_bytes() == original_text.encode("utf-8")


def test_dynamic_duplicate_keys_fail_at_merge_and_allow_explicit_retry(graph, tmp_path):
    runtime, root, captured = graph
    sink_path = tmp_path / "sink.json"
    refs, definitions = object_composition(runtime, root, captured, sink_path, second_key="__proto__")
    assert evaluate(runtime, refs["a"])["value"] == json_value({
        "__proto__": {"nested": [None, False, 0, [], {"$ref": "missing/source"}]}})
    assert evaluate(runtime, refs["b"])["value"] == json_value({"__proto__": False})
    assert evaluate(runtime, refs["merge"])["error"]["code"] == "duplicate_key"
    args = {"target": {"node": refs["sink"], "port": "run"},
            "expected_definition": definitions["sink"]["revision"], "inputs": {}, "parent": None}
    failed = runtime.invoke({"id": "duplicate-fields", "op": "execution.submit", "args": args})
    assert failed["error"]["code"] == "duplicate_key"
    assert "__proto__" not in str(failed)
    assert not sink_path.exists()
    assert execution_count(runtime) == 0
    revision = runtime.inspect(refs["key_b"])["body"]["state_revision"]
    command(runtime, "state.compare_set", {"instance": refs["key_b"],
        "expected_revision": revision, "value": {"text": "separate"}})
    expected = '{"__proto__":{"nested":[null,false,0,[],{"$ref":"missing/source"}]},"separate":false}'
    assert evaluate(runtime, refs["encode"])["value"] == text_value(expected)
    assert not sink_path.exists()
    assert execution_count(runtime) == 0
    receipt = command(runtime, "execution.submit", args, "corrected-fields")
    assert runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"],
                         "port": "value"})["value"] == text_value(expected)
    assert sink_path.read_bytes() == expected.encode("utf-8")
    assert execution_count(runtime) == 1


@pytest.mark.parametrize("operation,value_ports", [
    ("decode_json", ["input", "value"]), ("encode_json", ["input", "value"]),
    ("encode_text", ["input", "value"]), ("decode_text", ["input", "value"]),
    ("select", ["input", "path", "value"]), ("object", ["key", "input", "value"]),
    ("collect", ["items", "value"]), ("concat", ["items", "value"]), ("merge", ["items", "value"]),
    ("length", ["input", "value"]),
])
def test_run_declaration_preserves_pure_value_contract(graph, operation, value_ports):
    _, _, captured = graph
    body = library.node_definition(captured, operation)
    assert [port["id"] for port in body["ports"] if port["mode"] == "value"] == value_ports
    assert len(body["ports"]) == len(value_ports) + 1
    assert body["ports"][-1]["id"] == "value"
    assert body["ports"][-2] == {"id": "run", "direction": "in", "type": {"type": "null"},
                                 "cardinality": "one", "mode": "action"}
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"] == {**captured, "entrypoint": "execute_" + operation}
    body["ports"][-2]["type"]["type"] = "string"
    assert library.node_definition(captured, operation)["ports"][-2]["type"] == {"type": "null"}


def test_output_schema_copy_preserves_value_binding_and_explicit_sink(graph, tmp_path):
    runtime, root, captured = graph
    decoder_body = library.node_definition(captured, "decode_json")
    formatter_body = library.node_definition(captured, "encode_json")
    array_schema = {"type": "object", "required": ["kind", "value"],
                    "additionalProperties": False,
                    "properties": {"kind": {"const": "json"},
                                   "value": {"type": "array", "items": {"type": "string"}}}}
    # Existing declaration consumers specialize the first input and copy the
    # final output to construct a compatible downstream input.
    next(port for port in decoder_body["ports"] if port["id"] == "value")["type"] = array_schema
    formatter_body["ports"][0]["type"] = array_schema
    decoder = put(runtime, decoder_body)
    formatter = put(runtime, formatter_body)
    original_sink = file_sink(runtime, captured)
    sink_body = runtime.inspect(original_sink["ref"])["body"]
    sink_body["ports"][0] = {**formatter_body["ports"][-1], "id": "input", "direction": "in"}
    sink = put(runtime, sink_body)
    sink_path = tmp_path / "copied-schema.json"
    nodes = edit(runtime, root, [
        add("parse", decoder, {"input": text_value('["first","caf\u00e9"]')}),
        add("format", formatter), add("sink", sink, {"sink": str(sink_path)}),
        connect("parse", "format"), connect("format", "sink")])
    assert evaluate(runtime, nodes["format"])["value"] == text_value('["first","caf\u00e9"]')
    assert execution_count(runtime) == 0
    assert not sink_path.exists()
    captured_result = command(runtime, "execution.submit", submission(runtime, nodes["format"]), "capture")
    assert runtime.inspect(captured_result["refs"]["execution"])["body"]["status"] == "succeeded"
    assert runtime.read(output_request(captured_result))["value"] == text_value('["first","caf\u00e9"]')
    assert execution_count(runtime) == 1
    assert not sink_path.exists()
    written = command(runtime, "execution.submit", submission(runtime, nodes["sink"]), "write")
    assert runtime.inspect(written["refs"]["execution"])["body"]["status"] == "succeeded"
    assert sink_path.read_bytes() == b'["first","caf\xc3\xa9"]'
    assert command(runtime, "execution.submit", submission(runtime, nodes["sink"]), "write") == written
    assert sink_path.read_bytes() == b'["first","caf\xc3\xa9"]'
    assert execution_count(runtime) == 2


def test_legacy_value_only_definition_requires_explicit_adoption(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        captured = code(runtime, library)
        # Explicit pre-action declaration fixture, independent of today's builder.
        legacy_body = {
            "ports": [
                {"id": "input", "direction": "in", "cardinality": "one", "mode": "value",
                 "type": {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
                          "properties": {"kind": {"const": "json"}, "value": {}}}},
                {"id": "value", "direction": "out", "cardinality": "one", "mode": "value",
                 "type": {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
                          "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}}],
            "defaults": {},
            "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
            "execution": {"behavior": "pure", "effects": []},
            "implementation": {"kind": "python", "code": {**captured, "entrypoint": "execute_encode_json"}}}
        legacy = put(runtime, legacy_body)
        root = command(runtime, "composition.create", {"name": "Legacy values"})["refs"]["composition"]
        node = edit(runtime, root, [add("format", legacy, {"input": json_value([None, False, "caf\u00e9"])})])["format"]
        assert evaluate(runtime, node)["value"] == text_value('[null,false,"caf\u00e9"]')
        args = submission(runtime, node)
        refused = runtime.invoke({"id": "legacy-run", "op": "execution.submit", "args": args})
        assert refused["error"]["code"] == "missing_port"
        assert not refused["refs"]
        assert execution_count(runtime) == 0
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(legacy["ref"])["body"] == legacy_body
        assert runtime.inspect(node)["body"]["definition"] == legacy
        assert evaluate(runtime, node)["value"] == text_value('[null,false,"caf\u00e9"]')
        new = put(runtime, library.node_definition(captured, "encode_json"))
        # Publication does not replace stored declarations or placements.
        assert runtime.inspect(node)["body"]["definition"] == legacy
        fresh_refusal = runtime.invoke({"id": "still-legacy", "op": "execution.submit", "args": args})
        assert fresh_refusal["error"]["code"] == "missing_port"
        edit(runtime, root, [{"kind": "adopt", "child": "format", "definition": new}])
        receipt = command(runtime, "execution.submit", submission(runtime, node), "adopted-run")
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        saved = runtime.read(output_request(receipt))
        assert saved["value"] == text_value('[null,false,"caf\u00e9"]')
        assert {"kind": "definition", **new} in saved["sources"]
        assert runtime.inspect(legacy["ref"])["body"] == legacy_body
        assert execution_count(runtime) == 1
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(legacy["ref"])["body"] == legacy_body
        assert runtime.inspect(legacy["ref"])["revision"] == legacy["revision"]
        assert runtime.inspect(node)["body"]["definition"] == new
        assert runtime.read(output_request(receipt)) == saved
        assert runtime.invoke({"id": "legacy-run", "op": "execution.submit", "args": args}) == refused
        assert execution_count(runtime) == 1


@pytest.mark.parametrize("operation,settings,overrides,error", [
    ("decode_json", {}, {}, "missing_port"),
    ("object", {"key": text_value("private-payload")}, {}, "missing_port"),
    ("decode_json", {"input": json_value("private-payload")}, {}, "invalid_result"),
    ("encode_json", {"input": text_value("private-payload")}, {}, "invalid_result"),
    ("decode_json", {}, {"input": json_value("private-payload")}, "invalid_command"),
    ("collect", {}, {"items": json_value([json_value(1)])}, "unsupported_operation"),
    ("concat", {}, {"items": json_value([])}, "unsupported_operation"),
    ("merge", {}, {"items": json_value([])}, "unsupported_operation"),
    ("length", {}, {}, "missing_port"),
    ("length", {"input": text_value("private-payload")}, {}, "invalid_result"),
    ("length", {}, {"input": text_value("private-payload")}, "invalid_command"),
])
def test_run_admission_refuses_invalid_inputs_without_an_occurrence(graph, operation, settings, overrides, error):
    runtime, _, _ = graph
    node = leaf(graph, operation, settings)
    receipt = runtime.invoke({"id": "refused", "op": "execution.submit",
                              "args": submission(runtime, node, overrides)})
    assert receipt["disposition"] == "rejected"
    assert receipt["error"]["code"] == error
    assert not receipt["refs"]
    assert "private-payload" not in str(receipt)
    assert execution_count(runtime) == 0


@pytest.mark.parametrize("operation,settings,documents,correction,expected,error,runtime_error", [
    ("decode_json", {"input": text_value("private-payload")}, [],
     {"input": text_value('{"ok":null}')}, json_value({"ok": None}), "invalid_json", "invalid_result"),
    ("decode_json", {"input": text_value('{"private-payload":1,"private-payload":1}')}, [],
     {"input": text_value("false")}, json_value(False), "duplicate_key", "invalid_result"),
    ("decode_text", {"input": json_value([255])}, [],
     {"input": json_value([195, 169, 0])}, text_value("\u00e9\x00"), "invalid_utf8", "invalid_utf8"),
    ("select", {"input": json_value({"private-payload": None}), "path": json_value(["absent"])}, [],
     {"path": json_value(["private-payload"])}, json_value(None), "missing_key", "invalid_result"),
    ("select", {"input": json_value({"keep": 7, "discard": [0] * 99_996}),
                "path": json_value(["keep"])}, [],
     {"input": json_value({"keep": 7, "discard": []})}, json_value(7), "value_limit", "invalid_result"),
    ("concat", {}, ['[1]', '"private-payload"'], '[]', json_value([1]), "invalid_collection", "invalid_result"),
    ("merge", {}, ['{"a":null}', '["private-payload"]'], '{}', json_value({"a": None}),
     "invalid_collection", "invalid_result"),
    ("merge", {}, ['{"private-payload":1}', '{"private-payload":1}'], '{"ok":false}',
     json_value({"private-payload": 1, "ok": False}), "duplicate_key", "invalid_result"),
])
def test_failed_transform_occurrences_survive_recovery_without_activating_sink(
        tmp_path, operation, settings, documents, correction, expected, error, runtime_error):
    workspace = tmp_path / "workspace"
    sink_path = tmp_path / "sink.json"
    with open_workspace(workspace) as runtime:
        captured = code(runtime, library)
        root = command(runtime, "composition.create", {"name": "Failed capture"})["refs"]["composition"]
        target = put(runtime, library.node_definition(captured, operation))
        formatter = put(runtime, library.node_definition(captured, "encode_json"))
        sink = file_sink(runtime, captured)
        edits = [add("target", target, settings), add("sink", sink, {"sink": str(sink_path)})]
        if operation == "decode_text":
            edits.append(connect("target", "sink"))
        else:
            edits += [add("format", formatter), connect("target", "format"), connect("format", "sink")]
        if documents:
            text = put(runtime, text_definition(code(runtime, importlib.import_module("plaina.text"))))
            decode = put(runtime, library.node_definition(captured, "decode_json"))
            for index in reversed(range(len(documents))):
                edits += [add("source" + str(index), text, state={"text": documents[index]}),
                          add("parse" + str(index), decode),
                          connect("source" + str(index), "parse" + str(index)),
                          connect("parse" + str(index), "target", "items", index * 10)]
        refs = edit(runtime, root, edits)
        args = submission(runtime, refs["target"])
        receipt = command(runtime, "execution.submit", args, "failed-transform")
        assert receipt["disposition"] == "accepted"
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed"
        assert failed["error"] == {"code": runtime_error, "message": "Data transformation rejected: " + error,
                                   "refs": [], "evidence": []}
        assert "private-payload" not in str(failed["error"])
        assert failed["outputs"] is None
        assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        assert execution_count(runtime) == 1
        assert not sink_path.exists()
        if documents:
            source = refs["source1"]
            revision = runtime.inspect(source)["body"]["state_revision"]
            command(runtime, "state.compare_set", {"instance": source, "expected_revision": revision,
                                                   "value": {"text": correction}})
            corrected_args = args
        else:
            corrected_args = submission(runtime, refs["target"], correction)
        corrected = command(runtime, "execution.submit", corrected_args, "corrected-transform")
        recovered = runtime.inspect(corrected["refs"]["execution"])["body"]
        assert recovered["status"] == "succeeded"
        assert runtime.read(output_request(corrected))["value"] == expected
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert execution_count(runtime) == 2
        assert not sink_path.exists()
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        assert runtime.read(output_request(corrected))["value"] == expected
        assert command(runtime, "execution.submit", args, "failed-transform") == receipt
        assert execution_count(runtime) == 2
        assert not sink_path.exists()


class UnsupportedLength:
    def __len__(self):
        pytest.fail("Length must not inspect arbitrary objects")

    def __iter__(self):
        pytest.fail("Length must not iterate arbitrary objects")


class ListSubclass(list, UnsupportedLength):
    __len__ = UnsupportedLength.__len__
    __iter__ = UnsupportedLength.__iter__


class DictSubclass(dict, UnsupportedLength):
    __len__ = UnsupportedLength.__len__

    def items(self):
        pytest.fail("Length must not traverse a dict subclass")


class StringSubclass(str, UnsupportedLength):
    __len__ = UnsupportedLength.__len__


def nested_arrays(levels):
    value = 0
    for _ in range(levels):
        value = [value]
    return value


def cyclic_array():
    value = []
    value.append(value)
    return value


def select_inputs(payload, path):
    return {"input": {"value": json_value(payload), "sources": []},
            "path": {"value": json_value(path), "sources": []}}


@pytest.mark.parametrize("discard,error", [
    (float("nan"), "non_finite_number"),
    ({"private-payload": "\ud800"}, "invalid_unicode"),
    ({"private-payload\udfff": 0}, "invalid_unicode"),
    (cyclic_array(), "cyclic_value"),
    ({"private-payload": object()}, "unsupported_type"),
    ({0: "private-payload"}, "unsupported_key"),
    ("x" * Limits().max_bytes, "byte_limit"),
    (nested_arrays(64), "depth_limit"),
    ([0] * 99_996, "value_limit"),
], ids=["nan", "unicode-value", "unicode-key", "cycle", "object", "key",
        "bytes", "depth", "values"])
def test_select_validates_unselected_input_at_direct_leaf_boundary(discard, error):
    inputs = select_inputs({"keep": 7, "discard": discard}, ["keep"])
    with pytest.raises(ApiError) as caught:
        library.execute_select(None, inputs)
    assert caught.value.error == {"code": error,
        "message": "Data transformation rejected: " + error, "refs": [], "evidence": []}


@pytest.mark.parametrize("path,error,message", [
    ("private-payload", "invalid_path", "Selection requires an array path"),
    (["absent", True], "invalid_path", "Path segments require strings or nonnegative integers"),
    (["absent", -1], "invalid_path", "Path segments require strings or nonnegative integers"),
    (["absent", 1.0], "invalid_path", "Path segments require strings or nonnegative integers"),
    (["absent", []], "invalid_path", "Path segments require strings or nonnegative integers"),
    (["absent", "private-payload\ud800"], "invalid_unicode",
     "Data transformation rejected: invalid_unicode"),
    (["absent", float("nan")], "non_finite_number",
     "Data transformation rejected: non_finite_number"),
    (cyclic_array(), "cyclic_value", "Data transformation rejected: cyclic_value"),
    (["x" * Limits().max_bytes], "byte_limit", "Data transformation rejected: byte_limit"),
    ([""] * Limits().max_values, "value_limit", "Data transformation rejected: value_limit"),
])
def test_select_validates_complete_path_before_traversal(path, error, message):
    with pytest.raises(ApiError) as caught:
        library.execute_select(None, select_inputs({}, path))
    assert caught.value.error == {"code": error, "message": message, "refs": [], "evidence": []}


@pytest.mark.parametrize("path", [[], ["a/b", 0, "0", ""]])
def test_select_preserves_exact_values_and_detaches_selected_containers(path):
    selected = {"__proto__": [9007199254740993, 1.0, -0.0, False, None],
                "literal.key": {"$ref": "not-a-reference"}}
    payload = selected if not path else {"a/b": [{"0": {"": selected}}]}
    inputs = select_inputs(payload, path)
    result = library.execute_select(None, inputs)
    value = result["value"]["value"]
    assert value == {"__proto__": [9007199254740993, 1.0, -0.0, False, None],
                     "literal.key": {"$ref": "not-a-reference"}}
    assert [type(item) for item in value["__proto__"]] == [int, float, float, bool, type(None)]
    assert math.copysign(1, value["__proto__"][2]) == -1
    value["__proto__"].append("changed")
    value["literal.key"]["$ref"] = "changed"
    assert selected == {"__proto__": [9007199254740993, 1.0, -0.0, False, None],
                        "literal.key": {"$ref": "not-a-reference"}}


@pytest.mark.parametrize("path", [[], ["absent"]], ids=["root", "missing-key"])
def test_select_validates_the_root_before_traversal(path):
    with pytest.raises(ApiError) as caught:
        library.execute_select(None, select_inputs({"discard": float("nan")}, path))
    assert caught.value.error["code"] == "non_finite_number"


@pytest.mark.parametrize("payload", [
    "x" * (Limits().max_bytes - 2), nested_arrays(64), [0] * 99_999,
], ids=["bytes", "depth", "values"])
def test_select_empty_path_accepts_inclusive_codec_budgets(payload):
    assert library.execute_select(None, select_inputs(payload, [])) == {"value": json_value(payload)}


def test_select_allows_a_nonempty_path_when_input_uses_the_full_value_budget():
    payload = {"keep": 7, "discard": [0] * 99_995}
    assert library.execute_select(None, select_inputs(payload, ["keep"])) == {"value": json_value(7)}


@pytest.mark.parametrize("path", [[""] * 99_999, ["x" * (Limits().max_bytes - 4)]],
                         ids=["values", "bytes"])
def test_select_accepts_inclusive_path_budgets_before_reporting_missing_key(path):
    with pytest.raises(ApiError) as caught:
        library.execute_select(None, select_inputs({}, path))
    assert caught.value.error["code"] == "missing_key"


def test_select_captured_context_maps_complete_input_error():
    with pytest.raises(ApiError) as caught:
        library.execute_select(SimpleNamespace(execution={}),
            select_inputs({"keep": 7, "discard": float("nan")}, ["keep"]))
    assert caught.value.error == {"code": "invalid_result",
        "message": "Data transformation rejected: non_finite_number", "refs": [], "evidence": []}


@pytest.mark.parametrize("payload,path,error", [
    ({"keep": 7, "discard": float("nan")}, ["keep"], "invalid_command"),
    ({"keep": 7, "discard": "private-payload\ud800"}, ["keep"], "invalid_utf8"),
    ({"keep": 7}, ["keep", True], "invalid_command"),
])
def test_select_runtime_admission_refuses_malformed_overrides(graph, payload, path, error):
    runtime, _, _ = graph
    node = leaf(graph, "select", {"input": json_value({}), "path": json_value([])})
    before = sql_rows(runtime)
    receipt = runtime.invoke({"id": "invalid-select", "op": "execution.submit",
        "args": submission(runtime, node, {"input": json_value(payload), "path": json_value(path)})})
    assert receipt["disposition"] == "rejected"
    assert receipt["error"]["code"] == error
    assert not receipt["refs"]
    assert "private-payload" not in str(receipt)
    after = sql_rows(runtime)
    assert {key: rows for key, rows in after.items() if key not in ("commands", "receipts")} == {
        key: rows for key, rows in before.items() if key not in ("commands", "receipts")}
    assert execution_count(runtime) == 0


def test_select_retains_nested_output_and_consumed_revisions_after_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    sink_path = tmp_path / "sink.json"
    original = {"rows": [{"a/b": {"0": [9007199254740993, 1.0, -0.0, None]}}], "unused": False}
    selected = {"0": [9007199254740993, 1.0, -0.0, None]}
    with open_workspace(workspace) as runtime:
        captured = code(runtime, library)
        root = command(runtime, "composition.create", {"name": "Selection"})["refs"]["composition"]
        definitions = {op: put(runtime, library.node_definition(captured, op))
                       for op in ("decode_json", "select", "encode_json")}
        text = put(runtime, text_definition(code(runtime, importlib.import_module("plaina.text"))))
        sink = file_sink(runtime, captured)
        refs = edit(runtime, root, [
            add("source", text, state={"text": json.dumps(original)}),
            add("parse", definitions["decode_json"]),
            add("select", definitions["select"], {"path": json_value(["rows", 0, "a/b"])}),
            add("format", definitions["encode_json"]), add("sink", sink, {"sink": str(sink_path)}),
            connect("source", "parse"), connect("parse", "select"), connect("select", "format"),
            connect("format", "sink")])
        revision = runtime.inspect(refs["source"])["body"]["state_revision"]
        assert evaluate(runtime, refs["select"])["value"] == json_value(selected)
        assert execution_count(runtime) == 0
        args = submission(runtime, refs["select"])
        receipt = command(runtime, "execution.submit", args, "retain-select")
        request = output_request(receipt)
        saved = runtime.read(request)
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        consumed_sources = [{"kind": "state", "ref": refs["source"], "revision": revision},
                            {"kind": "definition", **text},
                            {"kind": "definition", **definitions["decode_json"]}]
        assert execution["status"] == "succeeded"
        assert execution["inputs"] == {
            "input": {"value": json_value(original), "sources": consumed_sources},
            "path": {"value": json_value(["rows", 0, "a/b"]), "sources": []}}
        assert saved == {"value": json_value(selected), "sources": [
            *consumed_sources, {"kind": "definition", **definitions["select"]}]}
        assert [type(item) for item in saved["value"]["value"]["0"]] == [int, float, float, type(None)]
        assert math.copysign(1, saved["value"]["value"]["0"][2]) == -1
        adapter = runtime.read({"kind": "capture", "capture": captured["source"]})
        assert adapter["value"] == text_value(Path(library.__file__).read_bytes().decode("utf-8"))
        command(runtime, "state.compare_set", {"instance": refs["source"], "expected_revision": revision,
            "value": {"text": '{"rows":[{"a/b":{"0":["revised"]}}]}'}})
        assert evaluate(runtime, refs["select"])["value"] == json_value({"0": ["revised"]})
        assert runtime.read(request) == saved
        assert execution_count(runtime) == 1
        assert not sink_path.exists()
    with open_workspace(workspace) as runtime:
        reopened = runtime.read(request)
        retained = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert reopened == saved
        assert retained == execution
        assert json.dumps(reopened["value"]["value"]) == json.dumps(selected)
        assert json.dumps(retained["inputs"]["input"]["value"]["value"], sort_keys=True) == json.dumps(
            original, sort_keys=True)
        assert runtime.read({"kind": "capture", "capture": captured["source"]}) == adapter
        assert command(runtime, "execution.submit", args, "retain-select") == receipt
        assert evaluate(runtime, refs["select"])["value"] == json_value({"0": ["revised"]})
        assert execution_count(runtime) == 1
        assert not sink_path.exists()


@pytest.mark.parametrize("captured", [False, True], ids=["preview", "captured"])
@pytest.mark.parametrize("payload,error", [
    *[(value, "invalid_length_input") for value in (None, False, True, 0, -1, 1.5)],
    (UnsupportedLength(), "unsupported_type"),
    (ListSubclass(["private-payload"]), "unsupported_type"),
    (DictSubclass({"private-payload": 0}), "unsupported_type"),
    (StringSubclass("private-payload"), "unsupported_type"),
    (("private-payload",), "unsupported_type"),
    ({"private-payload"}, "unsupported_type"),
    (b"private-payload", "unsupported_type"),
    ([{"private-payload": (1,)}], "unsupported_type"),
    ([{"private-payload": float("nan")}], "non_finite_number"),
    ([{"private-payload": float("inf")}], "non_finite_number"),
    ([float("-inf")], "non_finite_number"),
    ([{"private-payload": "\ud800"}], "invalid_unicode"),
    ({"private-payload\udfff": 0}, "invalid_unicode"),
    ({0: "private-payload"}, "unsupported_key"),
    (cyclic_array(), "cyclic_value"),
    # The outer array has only one element in each nested budget case.
    (["x" * 1_048_573], "byte_limit"),
    ("x" * 1_048_575, "byte_limit"),
    (nested_arrays(65), "depth_limit"),
    ([[0] * 99_999], "value_limit"),
], ids=[
    "null", "false", "true", "zero", "negative", "float", "arbitrary-object",
    "list-subclass", "dict-subclass", "str-subclass", "tuple", "set", "bytes",
    "nested-tuple", "nested-nan", "nested-infinity", "negative-infinity",
    "nested-surrogate", "surrogate-key", "nonstring-key", "cycle",
    "nested-byte-limit", "encoded-byte-limit", "depth-limit", "nested-value-limit",
])
def test_length_validates_entire_payload_at_leaf_boundary(payload, error, captured):
    # Runtime rejects/normalizes some malformed records before the leaf. Exercise
    # the actual adapter ABI here, without replacing its validator or budgets.
    inputs = {"input": {"value": json_value(payload), "sources": []}}
    context = SimpleNamespace(execution={}) if captured else None
    with pytest.raises(ApiError) as caught:
        library.execute_length(context, inputs)
    assert caught.value.error == {
        "code": "invalid_result" if captured and error != "depth_limit" else error,
        "message": ("Data transformation rejected: " + error
                    if captured or error != "invalid_length_input"
                    else "Length requires an array, object, or string"),
        "refs": [], "evidence": [],
    }
    assert "private-payload" not in str(caught.value.error)


@pytest.mark.parametrize("payload,expected", [
    (["x" * 1_048_572], 1),
    ("x" * 1_048_574, 1_048_574),
    (nested_arrays(64), 1),
    ([0] * 99_999, 99_999),
], ids=["nested-bytes", "string-bytes", "depth", "values"])
def test_length_accepts_inclusive_codec_budgets(payload, expected):
    result = library.execute_length(None, {"input": {"value": json_value(payload), "sources": []}})
    assert result == {"value": json_value(expected)}
    assert type(result["value"]["value"]) is int


def test_length_detaches_observations_and_preserves_inputs(graph):
    runtime, _, _ = graph
    settings = {"input": json_value([{"nested": [None, False]}, "same", "same"])}
    node = leaf(graph, "length", settings)
    result = evaluate(runtime, node)
    assert result["value"] == json_value(3)
    result["value"]["value"] = 900
    result["sources"].clear()
    settings["input"]["value"].clear()
    assert evaluate(runtime, node)["value"] == json_value(3)
    inputs = {"input": {"value": json_value([{"nested": [None, False]}]), "sources": []}}
    output = library.execute_length(None, inputs)
    output["value"]["value"] = 900
    assert inputs == {"input": {"value": json_value([{"nested": [None, False]}]), "sources": []}}
    assert library.execute_length(None, inputs) == {"value": json_value(1)}


def sql_rows(runtime):
    """Compare actual persisted rows, including receipts and retained sources."""
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        tables = database.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: database.execute('SELECT * FROM "' + name + '" ORDER BY rowid').fetchall()
                for (name,) in tables}


def sql_executions(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        rows = database.execute("SELECT objects.body FROM executions JOIN objects "
                                "ON objects.id=executions.id ORDER BY executions.rowid").fetchall()
        return [json.loads(body) for (body,) in rows]


def test_length_composes_counts_and_retains_recoverable_evidence(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    sink_path = tmp_path / "counts.txt"
    sink_path.write_bytes(b"original\r\n")
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        captured = code(runtime, library)
        math_code = code(runtime, math_nodes)
        for module, record in ((library, captured), (math_nodes, math_code)):
            observation = runtime.read({"kind": "capture", "capture": record["source"]})
            assert observation["value"] == text_value(Path(module.__file__).read_bytes().decode("utf-8"))
        definitions = {op: put(runtime, library.node_definition(captured, op))
                       for op in ("decode_json", "length", "collect", "merge")}
        comparator = math_nodes.math_definition(math_code, "greater_than")
        definitions["compare"] = put(runtime, comparator)
        # Runtime requires identical schemas on bindings. Specialize the ordinary
        # formatter input for the comparator's boolean output, as a node author
        # would; leave both library builders' declarations unchanged.
        formatter = library.node_definition(captured, "encode_json")
        formatter["ports"][0]["type"] = comparator["ports"][-1]["type"]
        definitions["encode_json"] = put(runtime, formatter)
        definitions["text"] = put(runtime, text_definition(code(runtime, importlib.import_module("plaina.text"))))
        definitions["sink"] = file_sink(runtime, captured)
        root = command(runtime, "composition.create", {"name": "Counts"})["refs"]["composition"]
        nodes = edit(runtime, root, [
            add("text", definitions["text"], state={"text": "[]"}),
            add("parse", definitions["decode_json"]), add("length", definitions["length"]),
            add("compare", definitions["compare"], {"right": json_value(2)}),
            add("collect", definitions["collect"]), add("collected_length", definitions["length"]),
            add("a", definitions["decode_json"], {"input": text_value('{"__proto__":null}')}),
            add("b", definitions["decode_json"], {"input": text_value('{"Ω":[1,2],"名前":false}')}),
            add("merge", definitions["merge"]), add("merged_length", definitions["length"]),
            add("format", definitions["encode_json"]),
            add("sink", definitions["sink"], {"sink": str(sink_path)}),
            connect("text", "parse"), connect("parse", "length"), connect("length", "compare", "left"),
            connect("b", "collect", "items", 20), connect("parse", "collect", "items", 10),
            connect("collect", "collected_length"),
            connect("b", "merge", "items", 20), connect("a", "merge", "items", 10),
            connect("merge", "merged_length"), connect("compare", "format"), connect("format", "sink"),
        ])
        revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        command(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": revision, "value": {"text": '[1,1,{"nested":[false]}]'}})
        assert sql_executions(runtime) == []
        initial_rows = sql_rows(runtime)
        state_revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        sources = [
            {"kind": "state", "ref": nodes["text"], "revision": state_revision},
            {"kind": "definition", **definitions["text"]},
            {"kind": "definition", **definitions["decode_json"]},
        ]
        for _ in range(2):
            assert evaluate(runtime, nodes["length"]) == {"value": json_value(3), "sources": sources + [
                {"kind": "definition", **definitions["length"]}]}
            assert evaluate(runtime, nodes["compare"])["value"] == json_value(True)
            assert evaluate(runtime, nodes["collected_length"])["value"] == json_value(2)
            assert evaluate(runtime, nodes["merged_length"])["value"] == json_value(3)
            assert evaluate(runtime, nodes["sink"])["error"]["code"] == "activation_required"
        assert sql_rows(runtime) == initial_rows
        assert sink_path.read_bytes() == b"original\r\n"

        args = submission(runtime, nodes["length"])
        first = command(runtime, "execution.submit", args, "original-count")
        saved = runtime.read(output_request(first))
        original = runtime.inspect(first["refs"]["execution"])["body"]
        assert original["inputs"] == {"input": {
            "value": json_value([1, 1, {"nested": [False]}]), "sources": sources}}
        assert saved == {"value": json_value(3), "sources": sources + [
            {"kind": "definition", **definitions["length"]}]}
        assert sql_executions(runtime) == [original]
        assert sink_path.read_bytes() == b"original\r\n"
        # Numeric/JSON consumption creates no text captures. Compare source rows
        # separately from the deliberate execution/receipt/event persistence.
        after_first = sql_rows(runtime)
        assert {k: v for k, v in after_first.items() if k.startswith("source_")} == {
            k: v for k, v in initial_rows.items() if k.startswith("source_")}

        compare = command(runtime, "execution.submit", submission(runtime, nodes["compare"]), "compare-count")
        compared = runtime.inspect(compare["refs"]["execution"])["body"]
        assert compared["inputs"] == {
            "left": saved, "right": {"value": json_value(2), "sources": []}}
        assert runtime.read(output_request(compare)) == {"value": json_value(True), "sources": [
            *saved["sources"], {"kind": "definition", **definitions["compare"]}]}
        for key, expected, payload, provenance in [
            ("collected_length", 2, [[1, 1, {"nested": [False]}], {"Ω": [1, 2], "名前": False}], [
                *sources, {"kind": "definition", **definitions["collect"]}]),
            ("merged_length", 3, {"__proto__": None, "Ω": [1, 2], "名前": False}, [
                {"kind": "definition", **definitions["decode_json"]},
                {"kind": "definition", **definitions["merge"]}]),
        ]:
            receipt = command(runtime, "execution.submit", submission(runtime, nodes[key]), key)
            execution = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert execution["inputs"] == {"input": {"value": json_value(payload), "sources": provenance}}
            assert runtime.read(output_request(receipt)) == {
                "value": json_value(expected), "sources": [
                    *provenance, {"kind": "definition", **definitions["length"]}]}
        assert [row["target"]["node"] for row in sql_executions(runtime)] == [
            nodes[key] for key in ("length", "compare", "collected_length", "merged_length")]

        command(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": state_revision, "value": {"text": "[]"}})
        after_edit = sql_rows(runtime)
        assert evaluate(runtime, nodes["length"])["value"] == json_value(0)
        assert evaluate(runtime, nodes["compare"])["value"] == json_value(False)
        assert sql_rows(runtime) == after_edit
        assert runtime.read(output_request(first)) == saved
        later = command(runtime, "execution.submit", args, "later-count")
        assert runtime.read(output_request(later))["value"] == json_value(0)
        assert len(sql_executions(runtime)) == 5
        assert sink_path.read_bytes() == b"original\r\n"

        # Only an explicit sink submission writes bytes and retains its text
        # observation. That new capture is evidence, not another length run.
        before_sink = sql_rows(runtime)
        sink_args = submission(runtime, nodes["sink"])
        sink = command(runtime, "execution.submit", sink_args, "write-count")
        assert sink_path.read_bytes() == b"original\r\nfalse"
        sink_execution = runtime.inspect(sink["refs"]["execution"])["body"]
        text_input = sink_execution["inputs"]["input"]
        assert text_input["value"] == text_value("false")
        capture_sources = [source for source in text_input["sources"] if source["kind"] == "capture"]
        assert len(capture_sources) == 1
        assert runtime.read({"kind": "capture", "capture": capture_sources[0]["ref"]})["value"] == text_value("false")
        after_sink = sql_rows(runtime)
        assert len(after_sink["source_captures"]) == len(before_sink["source_captures"]) + 1
        assert len(after_sink["source_bodies"]) == len(before_sink["source_bodies"]) + 1
        assert len(sql_executions(runtime)) == 6

        revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        command(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": revision, "value": {"text": "17"}})
        before_failure = sql_rows(runtime)
        assert evaluate(runtime, nodes["length"])["error"] == {
            "code": "invalid_length_input", "message": "Length requires an array, object, or string",
            "refs": [], "evidence": []}
        assert sql_rows(runtime) == before_failure
        failed = command(runtime, "execution.submit", args, "scalar-count")
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed"
        assert failure["inputs"]["input"]["value"] == json_value(17)
        assert failure["outputs"] is None
        assert failure["error"] == {"code": "invalid_result",
            "message": "Data transformation rejected: invalid_length_input", "refs": [], "evidence": []}
        assert runtime.read(output_request(failed))["error"]["code"] == "execution_unsuccessful"
        refused = runtime.invoke({"id": "bad-sink", "op": "execution.submit", "args": sink_args})
        assert refused["error"]["code"] == "invalid_length_input"
        assert not refused["refs"]
        assert len(sql_executions(runtime)) == 7
        revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        command(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": revision, "value": {"text": '["ok",null]'}})
        recovered = command(runtime, "execution.submit", args, "recovered-count")
        recovered_output = runtime.read(output_request(recovered))
        assert recovered_output["value"] == json_value(2)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert runtime.inspect(first["refs"]["execution"])["body"] == original
        final_rows = sql_rows(runtime)
        assert [row["target"]["node"] for row in sql_executions(runtime)] == [
            nodes[key] for key in ("length", "compare", "collected_length", "merged_length",
                                  "length", "sink", "length", "length")]

    with open_workspace(workspace) as runtime:
        assert sql_rows(runtime) == final_rows
        assert runtime.read(output_request(first)) == saved
        assert runtime.inspect(first["refs"]["execution"])["body"] == original
        assert runtime.read(output_request(later))["value"] == json_value(0)
        assert runtime.read(output_request(recovered)) == recovered_output
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert runtime.read(output_request(failed))["error"]["code"] == "execution_unsuccessful"
        assert evaluate(runtime, nodes["length"])["value"] == json_value(2)
        assert evaluate(runtime, nodes["compare"])["value"] == json_value(False)

        def unexpected_read(*args, **kwargs):
            pytest.fail("Accepted-command replay must not read or retain a source")

        with monkeypatch.context() as guard:
            guard.setattr(runtime, "read", unexpected_read)
            guard.setattr(runtime.sources, "read", unexpected_read)
            guard.setattr(runtime.sources, "retain", unexpected_read)
            for identity, submitted_args, receipt in [
                ("original-count", args, first), ("scalar-count", args, failed),
                ("write-count", sink_args, sink),
            ]:
                assert command(runtime, "execution.submit", submitted_args, identity) == receipt
        assert sql_rows(runtime) == final_rows
        assert sink_path.read_bytes() == b"original\r\nfalse"


def test_documented_runtime_example():
    guide = Path(__file__).resolve().parents[1] / "docs" / "node-library.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(guide), "exec"), {})
