"""Literal expansion oracles and installed-wheel retained-workspace scenarios."""

from contextlib import closing
from copy import deepcopy
from decimal import Decimal
import hashlib
import importlib
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import uuid

import pytest

from plaina import json_explode, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore

ROOT = Path(__file__).resolve().parents[1]
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
MESSAGE = "JSON record expansion rejected the request"
DOCUMENT = '[{"id":"a","items":[10,20]},{"id":"b","items":[]},{"id":"c","items":[null]}]'
RECORDS = [{"id": "a", "items": [10, 20]}, {"id": "b", "items": []},
           {"id": "c", "items": [None]}]
ROWS = [
    {"record": {"id": "a", "items": [10, 20]}, "record_index": 0, "item_index": 0, "item": 10},
    {"record": {"id": "a", "items": [10, 20]}, "record_index": 0, "item_index": 1, "item": 20},
    {"record": {"id": "c", "items": [None]}, "record_index": 2, "item_index": 0, "item": None},
]


def run_process(args, cwd, env=None):
    result = subprocess.run([str(arg) for arg in args], cwd=cwd, env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="session", autouse=True)
def installed_candidate(tmp_path_factory):
    """Build without mutating the checkout or installing into the shared cache."""
    scratch = tmp_path_factory.mktemp("explode-wheel")
    source = scratch / "source"
    source.mkdir()
    for name in ("pyproject.toml", "README.md", "MANIFEST.in"):
        shutil.copy2(ROOT / name, source / name)
    shutil.copytree(ROOT / "src", source / "src",
                    ignore=shutil.ignore_patterns("*.egg-info", "__pycache__"))
    wheels, target = scratch / "wheels", scratch / "target"
    run_process([sys.executable, "-I", "-m", "pip", "wheel", "--no-index", "--no-deps",
        "--no-build-isolation", "--wheel-dir", wheels, source], scratch)
    wheel, = wheels.glob("*.whl")
    run_process([sys.executable, "-I", "-m", "pip", "install", "--no-index", "--no-deps",
                 "--no-compile", "--target", target, wheel], scratch)
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    env = {**os.environ, "PYTHONPATH": str(target), "PYTHONDONTWRITEBYTECODE": "1"}
    probe = run_process([sys.executable, "-B", "-c", '''
import hashlib, json
from pathlib import Path
from plaina import json_explode, node_library, text
from plaina.runtime import open_workspace
with open_workspace("probe-workspace") as runtime:
    print(json.dumps({"artifact": runtime.describe()["artifact_sha256"], "modules": {
        module.__name__: {"file": module.__file__,
            "sha256": hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()}
        for module in (json_explode, node_library, text)}}))
'''], scratch, env)
    evidence = json.loads(probe)
    assert evidence["artifact"] == artifact
    # Candidate bytes are read independently, not from wheel RECORD or build output.
    for name, module in evidence["modules"].items():
        candidate = ROOT / "src" / "plaina" / (name.rsplit(".", 1)[1] + ".py")
        assert Path(module["file"]).is_relative_to(target)
        assert module["sha256"] == hashlib.sha256(candidate.read_bytes()).hexdigest()
    (scratch / "provenance.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    # Behavioral tests themselves must also consume an installed exact candidate.
    assert not Path(json_explode.__file__).is_relative_to(ROOT / "src")
    for module in (json_explode, node_library, importlib.import_module("plaina.text")):
        assert Path(module.__file__).read_bytes() == (
            ROOT / "src" / "plaina" / Path(module.__file__).name).read_bytes()
    with open_workspace(scratch / "current-host") as runtime:
        assert runtime.describe()["artifact_sha256"] is not None
    return evidence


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


def assert_refused(records, path, code):
    with pytest.raises(ApiError) as failure:
        json_explode.explode_records(records, path)
    assert failure.value.error == {
        "code": code, "message": MESSAGE, "refs": [], "evidence": []}


def request(records, path):
    return {"records": tagged(records), "path": tagged(path)}


def test_exact_correlated_rows_preserve_parents_positions_and_empty_lists():
    before = encode_json(RECORDS)
    assert json_explode.explode_records(RECORDS, ["items"]) == ROWS
    assert encode_json(RECORDS) == before
    assert json_explode.explode_records([], ["missing"]) == []
    assert json_explode.explode_records([{"items": []}], ["items"]) == []
    assert_refused([{"items": []}], [], "invalid_selection")


def test_literal_keys_indices_nested_items_duplicates_and_detached_aliases():
    shared = {"$ref": {"workspace": "unavailable", "object": "literal"},
              "values": [None, False, 0, 1.0, -0.0, [], {}]}
    record = {"a.b/": [{"": [shared, shared]}], "0": "literal", "__proto__": True}
    records = [record, record]
    before = encode_json(records)
    rows = json_explode.explode_records(records, ["a.b/", 0, ""])
    assert [(row["record_index"], row["item_index"]) for row in rows] == [
        (0, 0), (0, 1), (1, 0), (1, 1)]
    assert all(row["record"] == record and row["item"] == shared for row in rows)
    values = rows[0]["item"]["values"]
    assert [type(value) for value in values] == [type(None), bool, int, float, float, list, dict]
    assert math.copysign(1, values[4]) == -1
    rows[0]["item"]["values"].append("edit")
    rows[0]["record"]["a.b/"][0][""][0]["values"].append("parent edit")
    assert rows[0]["record"]["a.b/"][0][""][1] == shared
    assert rows[1]["item"] == shared and rows[1]["record"] == record
    assert encode_json(records) == before
    shared["values"].clear()
    assert rows[3]["item"]["values"] == [None, False, 0, 1.0, -0.0, [], {}]
    assert json_explode.explode_records([{"0": [1], "e\u0301": [2], "é": [3]}], ["é"]) == [
        {"record": {"0": [1], "e\u0301": [2], "é": [3]},
         "record_index": 0, "item_index": 0, "item": 3}]


@pytest.mark.parametrize("records,path,code", [
    (None, [], "invalid_command"), ((), [], "invalid_command"),
    ([], (), "invalid_command"), ([{}, None], [], "invalid_command"),
    ([{}, []], [], "invalid_command"), ([{1: []}], [], "invalid_command"),
    ([], [True], "invalid_command"), ([], [-1], "invalid_command"),
    ([], [0.0], "invalid_command"), ([], [None], "invalid_command"),
    ([{"items": []}, {}], ["items"], "invalid_selection"),
    ([{"items": []}, {"items": None}], ["items"], "invalid_selection"),
    ([{"items": [1]}, {"items": {}}], ["items"], "invalid_selection"),
    ([{"a": {"b": []}}], ["a.b"], "invalid_selection"),
    ([{"items": []}], ["items", 0], "invalid_selection"),
    ([{"items": []}], [0], "invalid_selection"),
    ([{"items": []}], ["items", "0"], "invalid_selection"),
    ([{"items": []}, {"unused": float("nan")}], ["items"], "invalid_command"),
    ([{"items": []}, {"unused": float("inf")}], ["items"], "invalid_command"),
    ([{"items": []}, {"unused": Decimal("1")}], ["items"], "invalid_command"),
    ([{"items": [], "unused": b"private"}], ["items"], "invalid_command"),
    ([{"items": [], "unused": (1,)}], ["items"], "invalid_command"),
    ([{"items": [], "unused": set()}], ["items"], "invalid_command"),
    ([{"items": []}, {"unused": "private\ud800"}], ["items"], "invalid_utf8"),
    ([{"items": []}, {"private\udfff": 1}], ["items"], "invalid_utf8"),
    ([], ["private\ud800"], "invalid_utf8"),
    ([{"items": [], "unused": 10**5000}], ["items"], "size_limit"),
])
def test_complete_later_and_unused_operands_refused_before_selection(records, path, code):
    assert_refused(records, path, code)


def test_subclasses_and_cycles_rejected_without_mutating_caller():
    class List(list):
        pass

    class Dict(dict):
        pass

    class String(str):
        pass

    class Integer(int):
        pass

    class Float(float):
        pass

    cycle = []
    cycle.append(cycle)
    for records, path in ((List(), []), ([], List()), ([Dict(items=[])], ["items"]),
                          ([], [String("items")]), ([], [Integer(0)])):
        assert_refused(records, path, "invalid_command")
    for value in (List(), Dict(), String("private"), Integer(0), Float(0), cycle, object()):
        assert_refused([{"items": []}, {"items": [], "unused": value}],
                       ["items"], "invalid_command")
    assert cycle[0] is cycle


def test_inclusive_record_path_and_expansion_counts():
    assert json_explode.explode_records([{"items": []}] * 1024, ["items"]) == []
    assert json_explode.explode_records([], [0] * 32) == []
    # Short literal field names keep the full 1024-row report within byte budgets.
    rows = json_explode.explode_records([{"": [0]}] * 1024, [""])
    assert len(rows) == 1024
    assert rows[0] == {"record": {"": [0]}, "record_index": 0, "item_index": 0, "item": 0}
    assert rows[-1] == {"record": {"": [0]}, "record_index": 1023, "item_index": 0, "item": 0}
    for records, path in (([{"items": []}] * 1025, ["items"]), ([], [0] * 33),
                          ([{"items": [0] * 1025}], ["items"]),
                          ([{"items": [0] * 512}, {"items": [0] * 513}], ["items"])):
        assert_refused(records, path, "size_limit")
    # Preflight examines later selections too, even after the count is exceeded.
    assert_refused([{"items": [0] * 1025}, {"items": False}],
                   ["items"], "invalid_selection")


def test_inclusive_escaped_combined_tagged_request_bytes_and_value_budget():
    # Empty selected lists do not exempt any unused data or either tag envelope.
    base = b'{"records":{"kind":"json","value":[{"items":[],"unused":""}]},"path":{"kind":"json","value":["items"]}}'
    room = 65536 - len(base)
    exact = '\n' * (room // 2) + 'x' * (room % 2)
    records = [{"items": [], "unused": exact}]
    assert len(encode_json(request(records, ["items"]))) == 65536
    assert json_explode.explode_records(records, ["items"]) == []
    assert_refused([{"items": [], "unused": exact + "x"}], ["items"], "size_limit")
    # Nineteen container/key/value occurrences plus the unused array's members.
    records = [{"items": [], "unused": [0] * 16365}]
    encode_json(request(records, ["items"]), limits=LIMITS)
    assert json_explode.explode_records(records, ["items"]) == []
    records[0]["unused"].append(0)
    assert_refused(records, ["items"], "size_limit")


def test_full_repeated_parent_result_bytes_depth_and_values():
    base = b'{"kind":"json","value":[{"record":{"":[0],"unused":""},"record_index":0,"item_index":0,"item":0},{"record":{"":[0]},"record_index":1,"item_index":0,"item":0}]}'
    # Use the same literal key on both records; a second row makes the request
    # smaller than the tagged output without duplicating the large text.
    room = 65536 - len(base)
    exact = 'é' + '\\' * ((room - 2) // 2) + 'x' * (room % 2)
    records = [{"": [0], "unused": exact}, {"": [0]}]
    expected = [{"record": {"": [0], "unused": exact},
                 "record_index": 0, "item_index": 0, "item": 0},
                {"record": {"": [0]}, "record_index": 1, "item_index": 0, "item": 0}]
    assert len(encode_json(tagged(expected))) == 65536
    encode_json(request(records, [""]), limits=LIMITS)
    assert json_explode.explode_records(records, [""]) == expected
    records[0]["unused"] += "x"
    encode_json(request(records, [""]), limits=LIMITS)
    assert_refused(records, [""], "size_limit")
    nested = 0
    for _ in range(12):
        nested = [nested]
    assert json_explode.explode_records([{"items": [0], "unused": nested}], ["items"])[0]["item"] == 0
    # A second row repeats the *entire* parent, including unused fields and list.
    assert_refused([{"items": [0], "unused": [nested]}], ["items"], "size_limit")
    for records in ([{"items": [0, 1], "unused": "x" * 33000}],
                    [{"items": [0, 1], "unused": [0] * 8180}]):
        encode_json(request(records, ["items"]), limits=LIMITS)
        assert_refused(records, ["items"], "size_limit")


def test_inclusive_tagged_result_value_occurrences_and_one_over():
    # 31 fixed occurrences: envelope 5, first row/parent 14, second row/parent 12.
    records = [{"items": [0], "unused": [0] * 16353}, {"items": [0]}]
    expected = [{"record": {"items": [0], "unused": [0] * 16353},
                 "record_index": 0, "item_index": 0, "item": 0},
                {"record": {"items": [0]}, "record_index": 1, "item_index": 0, "item": 0}]
    assert json_explode.explode_records(records, ["items"]) == expected
    encode_json(tagged(expected), limits=LIMITS)
    records[0]["unused"].append(0)
    encode_json(request(records, ["items"]), limits=LIMITS)
    assert_refused(records, ["items"], "size_limit")


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Nested report"})["refs"]["composition"]
        code, _, _ = publish_code(runtime, root, json_explode)
        yield runtime, root, code


def test_definition_is_detached_required_generic_and_inert(host):
    runtime, _, code = host
    before, original = database_image(runtime), deepcopy(code)
    body = json_explode.explode_definition(code)
    schema = node_library.node_definition(code, "encode_json")["ports"][0]["type"]
    assert body["ports"] == [
        *[{"id": name, "direction": "in", "mode": "value", "type": schema,
           "cardinality": "one"} for name in ("input", "path")],
        {"id": "run", "direction": "in", "mode": "action", "type": {"type": "null"}, "cardinality": "one"},
        {"id": "value", "direction": "out", "mode": "value", "type": schema, "cardinality": "one"}]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_explode"}
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "text"
    assert code == original and body["ports"][1]["type"] == schema
    assert json_explode.explode_definition(code)["ports"][0]["type"] == schema
    assert database_image(runtime) == before


def build_workflow(runtime, root, sink_path):
    captures = {name: publish_code(runtime, root, module) for name, module in (
        ("explode", json_explode), ("library", node_library),
        ("text", importlib.import_module("plaina.text")))}
    definitions = {
        "text": put(runtime, text_definition(captures["text"][0])),
        "explode": put(runtime, json_explode.explode_definition(captures["explode"][0])),
        **{name: put(runtime, node_library.node_definition(captures["library"][0], operation))
           for name, operation in (("decode", "decode_json"), ("select", "select"),
                                   ("encode", "encode_json"))}}
    code, file, data = publish_code(runtime, root, name="sink.py", content=b'''
from pathlib import Path

def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''')
    sink = node_library.node_definition(code, "encode_json")
    sink["ports"][0]["type"] = deepcopy(sink["ports"][-1]["type"])
    sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink["implementation"]["code"]["entrypoint"] = "execute"
    definitions["sink"] = put(runtime, sink)
    captures["sink"] = code, file, data
    refs = edit(runtime, root, [
        add("text", definitions["text"], state={"text": DOCUMENT}),
        add("decode", definitions["decode"]),
        add("explode", definitions["explode"], {"path": tagged(["items"])}),
        add("select", definitions["select"], {"path": tagged([1, "record", "id"])}),
        add("encode", definitions["encode"]),
        add("sink", definitions["sink"], {"sink": str(sink_path)}),
        wire("text", "decode"), wire("decode", "explode"),
        wire("explode", "select"), wire("select", "encode"), wire("encode", "sink")])
    return refs, definitions, captures


def set_text(runtime, node, document):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": document}})


def state_source(runtime, node):
    return {"kind": "state", "ref": node,
            "revision": runtime.inspect(node)["body"]["state_revision"]}


def test_editable_installed_composition_correction_and_reopen_without_effect_replay(tmp_path, monkeypatch):
    workspace, sink_path = tmp_path / "workspace", tmp_path / "sink.txt"
    sink_path.write_bytes(b"sentinel\n")
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
            "retained_bytes": 1048576, "deadline_ms": 30000}
        root = command(runtime, "composition.create", {"name": "Nested report"})["refs"]["composition"]
        refs, definitions, captures = build_workflow(runtime, root, sink_path)
        assert execution_count(runtime) == 0
        for name, (code, file, data) in captures.items():
            if name != "sink":
                assert data == (ROOT / "src/plaina" / Path(runtime.inspect(file)["body"]["path"]).name).read_bytes()
            assert runtime.read({"kind": "capture", "capture": code["source"]})["value"] == {
                "kind": "text", "value": data.decode("utf-8")}
        input_sources = [state_source(runtime, refs["text"]),
            {"kind": "definition", **definitions["text"]}, {"kind": "definition", **definitions["decode"]}]
        expected = {"value": tagged(ROWS), "sources": input_sources + [
            {"kind": "definition", **definitions["explode"]}]}
        # Even a producer edit before any Run creates no occurrence.
        set_text(runtime, refs["text"], DOCUMENT + " ")
        set_text(runtime, refs["text"], DOCUMENT)
        input_sources[0] = state_source(runtime, refs["text"])
        expected["sources"][0] = input_sources[0]
        before = database_image(runtime)
        for _ in range(2):
            assert runtime.evaluate({"node": refs["explode"], "port": "value"}) == expected
            assert runtime.evaluate({"node": refs["select"], "port": "value"})["value"] == tagged("a")
            assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
                "kind": "text", "value": '"a"'}
        assert database_image(runtime) == before and execution_count(runtime) == 0
        assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert sink_path.read_bytes() == b"sentinel\n"

        args = submit_args(runtime, refs["explode"])
        receipt = command(runtime, "execution.submit", args, "original-report")
        saved = runtime.read(output_request(receipt))
        original = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert original["status"] == "succeeded" and original["dispatch"] == "not_dispatched"
        assert original["inputs"] == {"input": {"value": tagged(RECORDS), "sources": input_sources},
                                       "path": {"value": tagged(["items"]), "sources": []}}
        assert original["definition"] == definitions["explode"]
        assert original["outputs"] == {"value": expected} and saved == expected
        assert execution_count(runtime) == 1
        for name, definition in definitions.items():
            record = runtime.inspect(definition["ref"])
            assert record["revision"] == definition["revision"]
            source = captures["library" if name in ("decode", "select", "encode") else name][0]
            pinned = record["body"]["implementation"]["code"]
            assert pinned["source"] == source["source"]
            assert pinned["sha256"] == source["sha256"]
            assert pinned["artifact_sha256"] == runtime.describe()["artifact_sha256"]
        preimage = immutable_preimage(runtime)

        # A wrong input tag is refused before an occurrence can be admitted.
        refused_args = {**args, "inputs": {"path": {"kind": "text", "value": "items"}}}
        refused = runtime.invoke({"id": "wrong-tag", "op": "execution.submit", "args": refused_args})
        assert refused["disposition"] == "rejected" and refused["error"]["code"] == "invalid_command"
        assert refused["refs"] == {} and execution_count(runtime) == 1

        bad_document = '[{"id":"a","items":[10,20]},{"id":"b","items":[]},{"id":"c","items":false}]'
        set_text(runtime, refs["text"], bad_document)
        bad_source = state_source(runtime, refs["text"])
        before = database_image(runtime)
        assert runtime.evaluate({"node": refs["explode"], "port": "value"})["error"]["code"] == "invalid_selection"
        assert database_image(runtime) == before and execution_count(runtime) == 1
        failure_receipt = command(runtime, "execution.submit", args, "later-not-list")
        failure = runtime.inspect(failure_receipt["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"] == {"code": "invalid_selection", "message": MESSAGE, "refs": [], "evidence": []}
        assert failure["definition"] == definitions["explode"]
        assert failure["inputs"] == {
            "input": {"value": tagged([{"id": "a", "items": [10, 20]},
                {"id": "b", "items": []}, {"id": "c", "items": False}]),
                "sources": [bad_source] + input_sources[1:]},
            "path": {"value": tagged(["items"]), "sources": []}}
        assert runtime.read(output_request(failure_receipt))["error"]["code"] == "execution_unsuccessful"
        assert execution_count(runtime) == 2

        set_text(runtime, refs["text"], DOCUMENT)
        fresh = {"value": tagged(ROWS), "sources": [state_source(runtime, refs["text"])] + expected["sources"][1:]}
        assert fresh["sources"][0] != bad_source and fresh["sources"][0] != input_sources[0]
        before = database_image(runtime)
        assert runtime.evaluate({"node": refs["explode"], "port": "value"}) == fresh
        assert database_image(runtime) == before
        corrected = command(runtime, "execution.submit", args, "corrected-report")
        assert runtime.read(output_request(corrected)) == fresh
        assert runtime.inspect(corrected["refs"]["execution"])["body"]["inputs"] == {
            "input": {"value": tagged(RECORDS), "sources": fresh["sources"][:3]},
            "path": {"value": tagged(["items"]), "sources": []}}
        assert runtime.read(output_request(receipt)) == saved
        assert runtime.inspect(failure_receipt["refs"]["execution"])["body"] == failure
        preserve_preimage(runtime, preimage)
        assert execution_count(runtime) == 3 and sink_path.read_bytes() == b"sentinel\n"

    with open_workspace(workspace) as runtime:
        # Guard only evaluation/loading, leaving real persistence and replay intact.
        calls = []

        def forbidden_evaluation(*args, **kwargs):
            calls.append("evaluation")
            raise AssertionError("Saved output/replay must not evaluate a producer")

        before = database_image(runtime)
        with monkeypatch.context() as patch:
            patch.setattr(runtime, "_leaf", forbidden_evaluation)
            patch.setattr(runtime.sources, "read", forbidden_evaluation)
            for _ in range(2):
                assert runtime.read(output_request(receipt)) == saved
                assert runtime.read(output_request(corrected)) == fresh
                assert runtime.read(output_request(failure_receipt))["error"]["code"] == "execution_unsuccessful"
                assert command(runtime, "execution.submit", args, "original-report") == receipt
                assert command(runtime, "execution.submit", args, "later-not-list") == failure_receipt
                assert command(runtime, "execution.submit", args, "corrected-report") == corrected
        assert calls == [] and database_image(runtime) == before
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == original
        assert runtime.inspect(failure_receipt["refs"]["execution"])["body"] == failure
        assert execution_count(runtime) == 3 and sink_path.read_bytes() == b"sentinel\n"
        # Prove the connected sentinel is a real effect: explicit Run writes once.
        sink_args = submit_args(runtime, refs["sink"])
        sink_receipt = command(runtime, "execution.submit", sink_args, "explicit-sink")
        assert runtime.inspect(sink_receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert sink_path.read_bytes() == b'sentinel\n"a"'
        assert command(runtime, "execution.submit", sink_args, "explicit-sink") == sink_receipt
        assert sink_path.read_bytes() == b'sentinel\n"a"' and execution_count(runtime) == 4


@pytest.mark.parametrize("inputs,code", [
    ({}, "missing_port"), ({"input": tagged([])}, "missing_port"),
    ({"path": tagged([])}, "missing_port"),
    ({"input": {"kind": "text", "value": "[]"}, "path": tagged([])}, "invalid_command"),
    ({"input": tagged([]), "path": {"kind": "text", "value": "[]"}}, "invalid_command"),
])
def test_required_inputs_and_exact_tags_refuse_before_admission(host, inputs, code):
    runtime, root, captured = host
    definition = put(runtime, json_explode.explode_definition(captured))
    node = edit(runtime, root, [add("explode", definition)])["explode"]
    receipt = runtime.invoke({"id": "refused", "op": "execution.submit",
        "args": submit_args(runtime, node, inputs)})
    assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == code
    assert receipt["refs"] == {} and execution_count(runtime) == 0


def test_real_source_digest_and_artifact_refusals(host):
    runtime, _, captured = host
    preimage = immutable_preimage(runtime)
    for field, code in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
        body = json_explode.explode_definition(captured)
        body["implementation"]["code"][field] = "b" * 64
        receipt = runtime.invoke({"id": "bad-" + field, "op": "definition.put", "args": {"body": body}})
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == code
        assert receipt["refs"] == {} and execution_count(runtime) == 0
    preserve_preimage(runtime, preimage)


def test_documented_literal_example():
    document = (ROOT / "docs/json-explode.md").read_text(encoding="utf-8")
    example = document.split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, "docs/json-explode.md", "exec"), {})
