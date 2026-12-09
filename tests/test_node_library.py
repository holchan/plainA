"""Behavioral composition checks using real Runtime, SQLite and FileStore."""

import hashlib
import importlib
from contextlib import closing
from pathlib import Path
import sqlite3
import uuid

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.node_library as library
from plaina.runtime import open_workspace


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
    ("collect", {}, json_value([])),
    ("concat", {}, json_value([])),
    ("merge", {}, json_value({})),
])
def test_runtime_transform_values(graph, operation, settings, expected):
    runtime, _, _ = graph
    node = leaf(graph, operation, settings)
    result = evaluate(runtime, node)
    assert result["value"] == expected
    definition = runtime.inspect(node)["body"]["definition"]
    assert {"kind": "definition", **definition} in result["sources"]
    assert runtime.inspect(definition["ref"])["body"]["execution"] == {"behavior": "pure", "effects": []}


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


@pytest.mark.parametrize("operation,documents,expected", [
    ("collect", ['null', 'false', 'null'], [None, False, None]),
    ("concat", ['[1,null]', '[]', '[false,[2]]'], [1, None, False, [2]]),
    ("merge", ['{"a":null}', '{}', '{"b":false}'], {"a": None, "b": False}),
])
def test_ordered_many_bindings_use_tagged_json_values(graph, operation, documents, expected):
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


def test_source_digest_is_validated_by_real_runtime(graph):
    runtime, _, captured = graph
    body = library.node_definition(captured, "decode_json")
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


def test_composition_captures_revisions_and_saved_outputs_survive_edits_and_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        captured = code(runtime, library)
        root = command(runtime, "composition.create", {"name": "Report"})["refs"]["composition"]
        definitions = {operation: put(runtime, library.node_definition(captured, operation))
                       for operation in ("decode_json", "select", "collect", "encode_json")}
        text = put(runtime, text_definition(code(runtime, importlib.import_module("plaina.text"))))
        # A real explicit sink records inputs via the ordinary activation path.
        # It performs no external effect and is not a second execution engine.
        sink_source = b'def execute(context, inputs):\n    return {"value": inputs["input"]}\n'
        sink_body = library.node_definition(captured, "encode_json")
        sink_body["ports"][0]["type"] = sink_body["ports"][1]["type"]
        sink_body["ports"].insert(0, {"id": "run", "direction": "in", "type": {"type": "null"},
                                    "cardinality": "one", "mode": "action"})
        sink_body["execution"] = {"behavior": "explicit", "effects": []}
        sink_body["implementation"]["code"].update(source=runtime.sources.retain(sink_source),
            sha256=hashlib.sha256(sink_source).hexdigest(), entrypoint="execute")
        sink = put(runtime, sink_body)
        edits = [add("source", text, state={"text": '{"rows":[{"name":"Ada"}]}'}),
                 add("parse", definitions["decode_json"]),
                 add("select", definitions["select"], {"path": json_value(["rows", 0, "name"])}),
                 add("collect", definitions["collect"]), add("encode", definitions["encode_json"]),
                 add("sink", sink), connect("source", "parse"), connect("parse", "select"),
                 connect("select", "collect", "items", 0), connect("select", "collect", "items", 1),
                 connect("collect", "encode"), connect("encode", "sink")]
        refs = edit(runtime, root, edits)
        original_state = runtime.inspect(refs["source"])["body"]["state_revision"]
        preview = evaluate(runtime, refs["encode"])
        assert preview["value"] == text_value('["Ada","Ada"]')
        assert evaluate(runtime, refs["sink"])["error"]["code"] == "activation_required"
        with closing(sqlite3.connect(runtime.workspace.database)) as database:
            assert database.execute("SELECT count(*) FROM executions").fetchone()[0] == 0
        args = {"target": {"node": refs["sink"], "port": "run"}, "expected_definition": sink["revision"],
                "inputs": {}, "parent": None}
        receipt = command(runtime, "execution.submit", args, "first")
        request = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
        saved = runtime.read(request)
        assert saved["value"] == preview["value"]
        assert {"kind": "state", "ref": refs["source"], "revision": original_state} in saved["sources"]
        for definition in definitions.values():
            assert {"kind": "definition", **definition} in saved["sources"]
        assert any(source["kind"] == "capture" for source in saved["sources"])
        command(runtime, "state.compare_set", {"instance": refs["source"],
            "expected_revision": original_state, "value": {"text": '{"rows":[{"name":"Lin"}]}'}})
        revised = evaluate(runtime, refs["encode"])
        assert revised["value"] == text_value('["Lin","Lin"]')
        assert {"kind": "state", "ref": refs["source"], "revision": original_state} not in revised["sources"]
        assert command(runtime, "execution.submit", args, "first") == receipt
        assert runtime.read(request) == saved
        second = command(runtime, "execution.submit", args, "second")
        assert runtime.read({**request, "execution": second["refs"]["execution"]})["value"] == revised["value"]
        state = runtime.inspect(refs["source"])["body"]["state_revision"]
        command(runtime, "state.compare_set", {"instance": refs["source"], "expected_revision": state,
            "value": {"text": '{"rows":[]}'}})
        failed = runtime.invoke({"id": "invalid-input", "op": "execution.submit", "args": args})
        assert failed["error"]["code"] == "invalid_index"
        with closing(sqlite3.connect(runtime.workspace.database)) as database:
            assert database.execute("SELECT count(*) FROM executions").fetchone()[0] == 2
        assert runtime.read(request) == saved
    with open_workspace(workspace) as runtime:
        assert runtime.read(request) == saved
        assert command(runtime, "execution.submit", args, "first") == receipt
        assert evaluate(runtime, refs["encode"])["error"]["code"] == "invalid_index"
        capture = runtime.read({"kind": "capture", "capture": captured["source"]})
        assert hashlib.sha256(capture["value"]["value"].encode()).hexdigest() == captured["sha256"]


def test_documented_runtime_example():
    guide = Path(__file__).resolve().parents[1] / "docs" / "node-library.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(guide), "exec"), {})
