"""Literal index oracles and installed-wheel persistence/replay evidence."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib.metadata
import json
import math
from pathlib import Path
import sqlite3
import uuid

import pytest

from plaina import json_index, node_library, text
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, SerializationError, encode_json
from plaina.sources import FileStore

ROOT = Path(__file__).resolve().parents[1]
ROWS = [{"id": "b", "meta": {"n": 2}}, {"id": "a", "meta": {"n": 1}}]
INDEX = {"b": {"id": "b", "meta": {"n": 2}}, "a": {"id": "a", "meta": {"n": 1}}}
MESSAGE = "Literal JSON indexing rejected the request"
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


@pytest.fixture(scope="session", autouse=True)
def installed_candidate(tmp_path_factory):
    """Refuse source-tree execution and bind installed bytes to this candidate."""
    assert not Path(json_index.__file__).is_relative_to(ROOT / "src")
    for module in (json_index, node_library, text):
        assert Path(module.__file__).read_bytes() == (
            ROOT / "src" / "plaina" / Path(module.__file__).name).read_bytes()
    distribution = importlib.metadata.distribution("plaina")
    direct = json.loads(distribution.read_text("direct_url.json"))
    artifact = direct["archive_info"]["hashes"]["sha256"]
    scratch = tmp_path_factory.mktemp("index-provenance")
    with open_workspace(scratch / "workspace") as runtime:
        assert runtime.describe()["artifact_sha256"] == artifact
    (scratch / "evidence.json").write_text(json.dumps({
        "artifact_sha256": artifact,
        "source_sha256": hashlib.sha256(Path(json_index.__file__).read_bytes()).hexdigest(),
        "installed_module": json_index.__file__,
    }, indent=2), encoding="utf-8")


def tagged(value):
    return {"kind": "json", "value": value}


def command(runtime, op, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": op, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    assert receipt["error"] is None
    return receipt


def publish_code(runtime, root, module=None, *, name=None, content=None):
    data = Path(module.__file__).read_bytes() if module else content
    file = command(runtime, "file.create", {"owner": root,
        "relative_path": name or Path(module.__file__).name, "content": data.decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}, file, data


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
        "edits": edits})["refs"]


def add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def wire(source, target, port="input"):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def submit_args(runtime, node, inputs=None):
    return {"target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": inputs or {}, "parent": None}


def output_request(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM executions").fetchone()[0]


def database_image(runtime):
    """Read every table, schema and cell via an independent SQLite connection."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return tuple(db.iterdump())


def preserve_preimage(runtime, before):
    # Authored edits append/change owned records. Every original immutable revision,
    # code body, source capture and receipt must remain byte-for-byte readable.
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        after = {table: db.execute('SELECT * FROM "' + table + '"').fetchall()
                 for table in before}
    for table, rows in before.items():
        assert all(row in after[table] for row in rows), table


def immutable_preimage(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return {table: db.execute('SELECT * FROM "' + table + '"').fetchall()
                for table in ("revisions", "code", "source_bodies", "source_captures", "receipts")}


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Literal records"})["refs"]["composition"]
        captured, _, _ = publish_code(runtime, root, json_index)
        yield runtime, root, captured


def refuses(call, code):
    with pytest.raises(ApiError) as caught:
        call()
    assert caught.value.error == {
        "code": code, "message": MESSAGE, "refs": [], "evidence": []}


def test_complete_literal_records_and_detachment():
    shared = {"numbers": [None, False, 0, 1.0, -0.0]}
    records = [{"id": "b", "meta": shared}, {"id": "a", "meta": shared}]
    path = ["id"]
    assert json_index.index_records(ROWS, path) == INDEX
    result = json_index.index_records(records, path)
    assert result == {"b": records[0], "a": records[1]}
    result["b"]["meta"]["numbers"].append("result edit")
    assert result["a"]["meta"] == shared
    records[0]["meta"]["numbers"].append("input edit")
    path[0] = "missing"
    assert result["a"]["meta"]["numbers"] == [None, False, 0, 1.0, -0.0]
    assert json_index.index_records([], []) == {}
    assert json_index.index_records([], ["missing", 10**100]) == {}
    assert json_index.index_records([], [0] * 32) == {}
    rows = [{"id": str(i)} for i in range(1024)]
    assert json_index.index_records(rows, ["id"]) == {str(i): {"id": str(i)} for i in range(1024)}


def test_literal_keys_nested_path_and_opaque_references():
    keys = ["", "__proto__", "a/b", "a.b", "\u00e9", "e\u0301", "\r\n\0\U0001f680", "0"]
    rows = [{"a.b": [{"a/b": key}], "ref": {"kind": "ref", "value": {
        "workspace": "absent", "object": "never-resolved"}}} for key in keys]
    assert json_index.index_records(rows, ["a.b", 0, "a/b"]) == dict(zip(keys, rows, strict=True))
    assert json_index.index_records([{"__proto__": {"": "ok"}}], ["__proto__", ""]) == {
        "ok": {"__proto__": {"": "ok"}}}


def test_duplicate_and_invalid_selections_refuse_entire_request():
    saved = json_index.index_records(ROWS, ["id"])
    for later in [{"id": "b", "different": True}, {"id": "b", "meta": {"n": 2}}, {},
                  *({"id": key} for key in [None, False, 0, 1.0, [], {}])]:
        rows = [deepcopy(ROWS[0]), later]
        before = deepcopy(rows)
        refuses(lambda: json_index.index_records(rows, ["id"]), "invalid_selection")
        assert rows == before and saved == INDEX
    for rows, path in [([{}], []), ([{"x": []}], ["x", 0]),
                       ([{"x": {"0": "key"}}], ["x", 0]),
                       ([{"x": ["key"]}], ["x", "0"]),
                       ([{"x": "key"}], ["x", "field"]),
                       ([{"a.b": "key"}], ["a", "b"])]:
        refuses(lambda: json_index.index_records(rows, path), "invalid_selection")


def test_strict_builtins_and_complete_validation_precede_selection():
    class ListSubclass(list):
        pass

    class DictSubclass(dict):
        pass

    class StringSubclass(str):
        pass

    class IntSubclass(int):
        pass

    for records, path in [((), []), (ListSubclass(), []), ([], ListSubclass()),
                          ([DictSubclass(id="x")], ["id"]), ([[]], []), ([None], []),
                          ([], [True]), ([], [-1]), ([], [1.0]), ([], [None]),
                          ([], [StringSubclass("x")]), ([], [IntSubclass(0)])]:
        refuses(lambda: json_index.index_records(records, path), "invalid_command")
    for bad in [set(), b"bytes", StringSubclass("x"), ListSubclass(), DictSubclass(),
                IntSubclass(1), float("nan"), float("inf"), float("-inf"), {1: "key"}]:
        # The first record already has a missing selector, but every later field
        # must be validated before traversal can report that semantic failure.
        refuses(lambda: json_index.index_records([{}, {"unused": bad}], ["id"]), "invalid_command")
    cycle = {}
    cycle["self"] = cycle
    refuses(lambda: json_index.index_records([{"id": "a", "unused": cycle}], ["id"]), "invalid_command")
    assert cycle["self"] is cycle
    for rows, path in [([], ["\ud800"]), ([{}, {"unused": "\udfff"}], ["id"]),
                       ([{"\ud800": "unused"}], []), ([{"id": "\ud800"}], ["id"])]:
        refuses(lambda: json_index.index_records(rows, path), "invalid_utf8")


def test_combined_request_and_tagged_output_limits():
    for rows, path in [([{}] * 1025, []), ([], [0] * 33),
                       ([{"id": "x", "unused": "x" * 65536}], ["id"]),
                       ([{"id": "x", "unused": 10**5000}], ["id"]),
                       ([{"unused": [None] * 16}] * 1024, ["id"])]:
        refuses(lambda: json_index.index_records(rows, path), "size_limit")
    key = "k" * 33000
    rows, path = [{key: "a"}], [key]
    encode_json(rows, limits=LIMITS)
    encode_json(path, limits=LIMITS)
    refuses(lambda: json_index.index_records(rows, path), "size_limit")
    # A repeated selected string becomes an output object key as well as a field.
    rows = [{"id": "k" * 33000}]
    encode_json({"records": rows, "path": ["id"]}, limits=LIMITS)
    refuses(lambda: json_index.index_records(rows, ["id"]), "size_limit")
    # Tagged wrapper alone exceeds the inclusive byte budget by one byte.
    base = len(encode_json(tagged({"x": {"id": "x", "unused": ""}}), limits=LIMITS))
    rows = [{"id": "x", "unused": "v" * (65536 - base)}]
    assert len(encode_json(tagged(json_index.index_records(rows, ["id"])), limits=LIMITS)) == 65536
    rows[0]["unused"] += "v"
    encode_json({"records": rows, "path": ["id"]}, limits=LIMITS)
    encode_json({"x": rows[0]}, limits=LIMITS)
    refuses(lambda: json_index.index_records(rows, ["id"]), "size_limit")
    nested = None
    for _ in range(15):
        nested = [nested]
    refuses(lambda: json_index.index_records([{"id": "x", "unused": nested}], ["id"]), "size_limit")
    # Inputs fit the value budget, but added output keys push the result over it.
    rows = [{"id": str(i), "unused": [0] * 10} for i in range(1024)]
    encode_json({"records": rows, "path": ["id"]}, limits=LIMITS)
    with pytest.raises(SerializationError, match="value_limit"):
        encode_json(tagged({str(i): rows[i] for i in range(1024)}), limits=LIMITS)
    refuses(lambda: json_index.index_records(rows, ["id"]), "size_limit")


def test_leaf_validates_complete_observations_and_sources():
    inputs = {"input": {"value": tagged(ROWS), "sources": []},
              "path": {"value": tagged(["id"]), "sources": []}}
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "r"}
    inputs["input"]["sources"].append(source)
    before = deepcopy(inputs)
    assert json_index.execute_index(None, inputs) == {"value": tagged(INDEX)}
    assert inputs == before
    for bad in [{}, {"input": inputs["input"]}, {**inputs, "extra": inputs["input"]}]:
        refuses(lambda: json_index.execute_index(None, bad), "invalid_command")
    for mutate, code in [
        (lambda x: x["input"].pop("sources"), "invalid_command"),
        (lambda x: x["input"].update(extra=True), "invalid_command"),
        (lambda x: x["input"]["sources"].append({}), "invalid_command"),
        (lambda x: x["input"]["sources"][0].update(kind="unknown"), "invalid_command"),
        (lambda x: x["input"]["sources"][0].update(revision="\ud800"), "invalid_utf8"),
        (lambda x: x["input"]["sources"][0].update(revision="x" * 65536), "size_limit"),
        (lambda x: x["path"].update(value={"kind": "text", "value": "id"}), "invalid_command"),
    ]:
        bad = deepcopy(inputs)
        mutate(bad)
        refuses(lambda: json_index.execute_index(None, bad), code)


def test_definition_reuses_public_schemas_and_does_no_work(host):
    runtime, _, code = host
    before, original = database_image(runtime), deepcopy(code)
    body = json_index.index_definition(code)
    assert body["ports"] == node_library.node_definition(code, "select")["ports"]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**code, "entrypoint": "execute_index"}}
    body["implementation"]["code"]["source"]["object"] = "caller mutation"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "text"
    assert code == original and database_image(runtime) == before and execution_count(runtime) == 0


def set_state(runtime, node, value):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": value})


def build_workflow(runtime, root, sink_path):
    records = {name: publish_code(runtime, root, module) for name, module in (
        ("index", json_index), ("library", node_library),
        ("text", text))}
    definitions = {
        "text": put(runtime, text_definition(records["text"][0])),
        "index": put(runtime, json_index.index_definition(records["index"][0])),
        **{name: put(runtime, node_library.node_definition(records["library"][0], operation))
           for name, operation in (("decode", "decode_json"), ("select", "select"), ("encode", "encode_json"))},
    }
    path_code, path_file, path_data = publish_code(runtime, root, name="path.py", content=b'''
def execute(context, inputs):
    observation = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": observation["value"]["value"]["path"]},
                      "sources": observation["sources"]}}
''')
    path_body = json_index.index_definition(path_code)
    path_type = deepcopy(path_body["ports"][1]["type"])
    path_body["ports"] = [{"id": "value", "direction": "out", "type": path_type,
                           "cardinality": "one", "mode": "value"}]
    path_body["state"] = {"schema": {"type": "object", "required": ["path"],
        "additionalProperties": False, "properties": {"path": path_type["properties"]["value"]}},
        "initial": {"path": []}}
    path_body["implementation"]["code"]["entrypoint"] = "execute"
    definitions["path"] = put(runtime, path_body)
    records["path"] = path_code, path_file, path_data
    sink_code, sink_file, sink_data = publish_code(runtime, root, name="sink.py", content=b'''
from pathlib import Path

def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''')
    sink = node_library.node_definition(sink_code, "encode_json")
    sink["ports"][0]["type"] = deepcopy(sink["ports"][-1]["type"])
    sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink["implementation"]["code"]["entrypoint"] = "execute"
    definitions["sink"] = put(runtime, sink)
    records["sink"] = sink_code, sink_file, sink_data
    refs = edit(runtime, root, [
        add("text", definitions["text"], state={"text": json.dumps(ROWS)}),
        add("decode", definitions["decode"]), add("index", definitions["index"]),
        add("path", definitions["path"], state={"path": ["id"]}),
        add("select", definitions["select"], {"path": tagged(["a", "meta", "n"])}),
        add("encode", definitions["encode"]), add("sink", definitions["sink"], {"sink": str(sink_path)}),
        wire("text", "decode"), wire("decode", "index"), wire("path", "index", "path"),
        wire("index", "select"), wire("select", "encode"), wire("encode", "sink")])
    return refs, definitions, records


def assert_source_bytes(runtime, records):
    for code, file, data in records.values():
        metadata = runtime.inspect(file)["body"]
        current_path = runtime.workspace.path / ".plaina" / "files" / metadata["path"]
        assert current_path.read_bytes() == data
        retained = runtime.read({"kind": "capture", "capture": code["source"]})
        assert retained["value"] == {"kind": "text", "value": data.decode("utf-8")}
        assert hashlib.sha256(retained["value"]["value"].encode("utf-8")).hexdigest() == code["sha256"]
        assert retained["sources"][0]["revision"] == runtime.inspect(code["source"])["revision"]


def test_editable_composition_capture_and_replay_without_effects(tmp_path, monkeypatch):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink"
    sink.write_bytes(b"original")
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Record lookup"})["refs"]["composition"]
        refs, definitions, records = build_workflow(runtime, root, sink)
        assert_source_bytes(runtime, records)
        before = database_image(runtime)
        text_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        path_revision = runtime.inspect(refs["path"])["body"]["state_revision"]
        input_sources = [{"kind": "state", "ref": refs["text"], "revision": text_revision},
                         {"kind": "definition", **definitions["text"]},
                         {"kind": "definition", **definitions["decode"]}]
        path_sources = [{"kind": "state", "ref": refs["path"], "revision": path_revision},
                        {"kind": "definition", **definitions["path"]}]
        sources = input_sources + path_sources + [{"kind": "definition", **definitions["index"]}]
        assert runtime.evaluate({"node": refs["index"], "port": "value"}) == {
            "value": tagged(INDEX), "sources": sources}
        assert runtime.evaluate({"node": refs["select"], "port": "value"})["value"] == tagged(1)
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": "1"}
        assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert database_image(runtime) == before and execution_count(runtime) == 0
        assert sink.read_bytes() == b"original"
        args = submit_args(runtime, refs["index"])
        receipt = command(runtime, "execution.submit", args, "original-index")
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        saved = runtime.read(output_request(receipt))
        assert execution["status"] == "succeeded" and execution["dispatch"] == "not_dispatched"
        assert execution["definition"] == definitions["index"]
        assert execution["inputs"] == {
            "input": {"value": tagged(ROWS), "sources": input_sources},
            "path": {"value": tagged(["id"]), "sources": path_sources}}
        assert execution["outputs"] == {"value": saved}
        assert saved == {"value": tagged(INDEX), "sources": sources}
        closure = runtime.inspect(execution["closure"])["body"]
        for key, definition in definitions.items():
            retained = runtime.inspect(definition["ref"])
            assert retained["revision"] == definition["revision"]
            code = retained["body"]["implementation"]["code"]
            record = records["library" if key in ("decode", "select", "encode") else key]
            assert code["source"] == record[0]["source"]
            assert code["sha256"] == hashlib.sha256(record[2]).hexdigest()
            assert code["artifact_sha256"] == runtime.describe()["artifact_sha256"]
        assert closure["nodes"][refs["index"]["object"]]["instance"]["definition"] == definitions["index"]
        assert closure["nodes"][root["object"]]["definition"]["implementation"]["bindings"] == runtime.inspect(root)["body"]["graph"]["bindings"]
        original_rows = immutable_preimage(runtime)
        set_state(runtime, refs["text"], {"text": '[{"key":"a","meta":{"n":9}}]'})
        set_state(runtime, refs["path"], {"path": ["key"]})
        # Also change authored topology after capture. The old closure survives.
        edit(runtime, root, [{"kind": "settings", "child": "select",
                              "settings": {"path": tagged(["a", "meta"])}},
                             {"kind": "disconnect", "binding": {
                                 "source": {"child": "encode", "port": "value"},
                                 "target": {"child": "sink", "port": "input"},
                                 "order": 0, "read": "current"}}])
        before = database_image(runtime)
        fresh = runtime.evaluate({"node": refs["index"], "port": "value"})
        assert fresh["value"] == tagged({"a": {"key": "a", "meta": {"n": 9}}})
        assert fresh["sources"][0]["revision"] != text_revision
        assert fresh["sources"][3]["revision"] != path_revision
        assert database_image(runtime) == before
        assert runtime.read(output_request(receipt)) == saved
        assert runtime.inspect(execution["closure"])["body"] == closure
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert execution_count(runtime) == 1 and sink.read_bytes() == b"original"
        preserve_preimage(runtime, original_rows)
    with open_workspace(workspace) as runtime:
        calls = []
        original_leaf = runtime._leaf

        def counted_leaf(*args, **kwargs):
            calls.append(True)
            return original_leaf(*args, **kwargs)

        monkeypatch.setattr(runtime, "_leaf", counted_leaf)
        before = database_image(runtime)
        assert runtime.read(output_request(receipt)) == saved
        assert command(runtime, "execution.submit", args, "original-index") == receipt
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.inspect(execution["closure"])["body"] == closure
        assert database_image(runtime) == before and calls == []
        assert execution_count(runtime) == 1 and sink.read_bytes() == b"original"
        assert_source_bytes(runtime, records)
        assert runtime.evaluate({"node": refs["index"], "port": "value"}) == fresh
        assert calls


def test_duplicate_upstream_correction_retains_failed_occurrence(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink"
    sink.write_bytes(b"original")
    with open_workspace(workspace) as runtime:
        root = command(runtime, "composition.create", {"name": "Correction"})["refs"]["composition"]
        refs, _, _ = build_workflow(runtime, root, sink)
        duplicate = [{"id": "b", "meta": {"n": 2}}, {"id": "b", "meta": {"n": 1}}]
        set_state(runtime, refs["text"], {"text": json.dumps(duplicate)})
        before = database_image(runtime)
        assert runtime.evaluate({"node": refs["index"], "port": "value"})["error"] == {
            "code": "invalid_selection", "message": MESSAGE, "refs": [], "evidence": []}
        assert database_image(runtime) == before and execution_count(runtime) == 0
        args = submit_args(runtime, refs["index"])
        refused = command(runtime, "execution.submit", args, "later-duplicate")
        failed = runtime.inspect(refused["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == "invalid_selection"
        assert failed["inputs"]["input"]["value"] == tagged(duplicate)
        assert runtime.read(output_request(refused))["error"]["code"] == "execution_unsuccessful"
        set_state(runtime, refs["text"], {"text": json.dumps(ROWS)})
        recovered = command(runtime, "execution.submit", args, "corrected-id")
        assert runtime.read(output_request(recovered))["value"] == tagged(INDEX)
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {"kind": "text", "value": "1"}
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(refused["refs"]["execution"])["body"] == failed
        before = database_image(runtime)
        assert command(runtime, "execution.submit", args, "later-duplicate") == refused
        assert database_image(runtime) == before and execution_count(runtime) == 2
        assert runtime.read(output_request(recovered))["value"] == tagged(INDEX)
        assert sink.read_bytes() == b"original"


def test_missing_and_wrong_tag_overrides_fail_before_admission(host):
    runtime, root, code = host
    node = edit(runtime, root, [add("index", put(runtime, json_index.index_definition(code)))])["index"]
    for inputs, error in [({}, "missing_port"), ({"input": tagged([])}, "missing_port"),
        ({"path": tagged([])}, "missing_port"),
        ({"input": {"kind": "text", "value": "[]"}, "path": tagged([])}, "invalid_command"),
        ({"input": tagged([]), "path": {"kind": "text", "value": "id"}}, "invalid_command"),
        ({"input": {"value": []}, "path": tagged([])}, "invalid_command"),
        ({"input": tagged([]), "path": tagged([True])}, "invalid_command")]:
        receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": "execution.submit",
                                  "args": submit_args(runtime, node, inputs)})
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert receipt["refs"] == {} and execution_count(runtime) == 0


def test_oversized_duplicated_output_retains_no_partial_result(host):
    runtime, root, code = host
    node = edit(runtime, root, [add("index", put(runtime, json_index.index_definition(code)))])["index"]
    rows = [{"id": "k" * 33000}]
    encode_json({"records": rows, "path": ["id"]}, limits=LIMITS)
    args = submit_args(runtime, node, {"input": tagged(rows), "path": tagged(["id"])})
    receipt = command(runtime, "execution.submit", args, "oversized-index")
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"] == {"code": "size_limit", "message": MESSAGE, "refs": [], "evidence": []}
    assert failed["inputs"]["input"]["value"] == tagged(rows)
    corrected = command(runtime, "execution.submit", submit_args(runtime, node, {
        "input": tagged(ROWS), "path": tagged(["id"])}), "shorter-keys")
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert command(reopened, "execution.submit", args, "oversized-index") == receipt
        assert reopened.read(output_request(corrected))["value"] == tagged(INDEX)
        assert execution_count(reopened) == 2


def test_persisted_keys_and_payload_types_remain_exact(host):
    runtime, root, code = host
    node = edit(runtime, root, [add("index", put(runtime, json_index.index_definition(code)))])["index"]
    keys = ["", "__proto__", "a/b", "a.b", "\u00e9", "e\u0301", "0"]
    payload = [None, False, 0, 0.0, -0.0, 1, 1.0, 9007199254740993,
               {"kind": "ref", "value": {"workspace": "absent", "object": "opaque"}}]
    rows = [{"id": key, "payload": payload} for key in keys]
    receipt = command(runtime, "execution.submit", submit_args(runtime, node, {
        "input": tagged(rows), "path": tagged(["id"])}))
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        result = reopened.read(output_request(receipt))["value"]["value"]
        assert result == {key: {"id": key, "payload": payload} for key in keys}
        assert set(result) == set(keys)
        for row in result.values():
            values = row["payload"]
            assert [type(v) for v in values] == [type(None), bool, int, float, float, int, float, int, dict]
            assert math.copysign(1, values[3]) == 1 and math.copysign(1, values[4]) == -1
        result[""]["payload"].append("caller mutation")
        assert result["__proto__"]["payload"] == payload
        assert reopened.read(output_request(receipt))["value"]["value"][""]["payload"] == payload
