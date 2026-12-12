"""Literal oracles and installed-wheel workflows across real persistence boundaries."""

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

from plaina import json_record_join, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import SerializationError, encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
LEFT = [{"id": "b", "label": "Bee"}, {"id": "a", "label": "Ada"},
        {"id": "b", "label": "Again"}, {"id": "x", "label": "Unmatched"}]
RIGHT = [{"request": "a", "answer": "first"}, {"request": "b", "answer": "one"},
         {"request": "b", "answer": "two"}]
PAIRS = [
    {"left": {"id": "b", "label": "Bee"}, "right": {"request": "b", "answer": "one"}},
    {"left": {"id": "b", "label": "Bee"}, "right": {"request": "b", "answer": "two"}},
    {"left": {"id": "a", "label": "Ada"}, "right": {"request": "a", "answer": "first"}},
    {"left": {"id": "b", "label": "Again"}, "right": {"request": "b", "answer": "one"}},
    {"left": {"id": "b", "label": "Again"}, "right": {"request": "b", "answer": "two"}},
]
MESSAGE = "JSON record join rejected the request"

def run_process(args, cwd, env=None):
    result = subprocess.run([str(arg) for arg in args], cwd=cwd, env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="session", autouse=True)
def installed_candidate(tmp_path_factory):
    """Build without mutating the checkout or installing into the shared cache."""
    scratch = tmp_path_factory.mktemp("join-wheel")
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
from plaina import json_record_join, node_library, text
from plaina.runtime import open_workspace
with open_workspace("probe-workspace") as runtime:
    print(json.dumps({"artifact": runtime.describe()["artifact_sha256"], "modules": {
        module.__name__: {"file": module.__file__,
            "sha256": hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()}
        for module in (json_record_join, node_library, text)}}))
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
    assert not Path(json_record_join.__file__).is_relative_to(ROOT / "src")
    for module in (json_record_join, node_library, importlib.import_module("plaina.text")):
        assert Path(module.__file__).read_bytes() == (
            ROOT / "src" / "plaina" / Path(module.__file__).name).read_bytes()
    with open_workspace(scratch / "current-host") as runtime:
        assert runtime.describe()["artifact_sha256"] is not None
    return evidence


def tagged(value):
    return {"kind": "json", "value": value}


def text(value):
    return {"kind": "text", "value": value}


def join_inputs(left=LEFT, right=RIGHT, left_key="id", right_key="request"):
    return {"left": tagged(left), "right": tagged(right),
            "left_key": text(left_key), "right_key": text(right_key)}


def preview(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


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
        root = command(runtime, "composition.create", {"name": "Record correlation"})["refs"]["composition"]
        captured, _, _ = publish_code(runtime, root, json_record_join)
        yield runtime, root, captured




def assert_refusal(left, right, left_key="id", right_key="request", code="invalid_command"):
    before = deepcopy((left, right, left_key, right_key))
    retained = json_record_join.join_records(LEFT, RIGHT, "id", "request")
    with pytest.raises(ApiError) as failure:
        json_record_join.join_records(left, right, left_key, right_key)
    assert failure.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}
    # deepcopy equality alone cannot distinguish scalar numeric types/signs.
    try:
        assert encode_json([left, right, left_key, right_key]) == encode_json(list(before))
    except SerializationError:
        # Unsupported data has no wire preimage. Its failure is asserted above.
        pass
    assert (left, right, left_key, right_key) == before
    assert retained == PAIRS
    assert json_record_join.join_records(LEFT, RIGHT, "id", "request") == PAIRS


def test_complete_duplicate_pairs_order_and_detachment():
    before = encode_json([LEFT, RIGHT])
    result = json_record_join.join_records(LEFT, RIGHT, "id", "request")
    assert result == PAIRS
    result[0]["left"]["label"] = "changed"
    assert result[1] == PAIRS[1]
    assert encode_json([LEFT, RIGHT]) == before
    shared = {"id": 7, "nested": [{"all": [None, False]}]}
    pairs = json_record_join.join_records([shared, shared], [shared, shared], "id", "id")
    assert pairs == [
        {"left": {"id": 7, "nested": [{"all": [None, False]}]}, "right": {"id": 7, "nested": [{"all": [None, False]}]}},
        {"left": {"id": 7, "nested": [{"all": [None, False]}]}, "right": {"id": 7, "nested": [{"all": [None, False]}]}},
        {"left": {"id": 7, "nested": [{"all": [None, False]}]}, "right": {"id": 7, "nested": [{"all": [None, False]}]}},
        {"left": {"id": 7, "nested": [{"all": [None, False]}]}, "right": {"id": 7, "nested": [{"all": [None, False]}]}},
    ]
    pairs[0]["left"]["nested"][0]["all"].append(3)
    assert pairs[0]["right"]["nested"] == [{"all": [None, False]}]
    assert pairs[1]["left"]["nested"] == [{"all": [None, False]}]
    shared["nested"].clear()
    assert pairs[3]["right"]["nested"] == [{"all": [None, False]}]


def test_scalar_types_zero_signs_exact_integers_and_nonzero_floats():
    left = [{"k": None}, {"k": False}, {"k": 0}, {"k": 1}, {"k": 1.0},
            {"k": -0.0}, {"k": 0.0}, {"k": 9007199254740993},
            {"k": 9007199254740992}, {"k": 1.0000000000000002}, {"k": "1"}]
    right = [{"k": 0.0}, {"k": 9007199254740992}, {"k": None}, {"k": 1.0},
             {"k": False}, {"k": -0.0}, {"k": "1"}, {"k": 0},
             {"k": 9007199254740993}, {"k": 1.0000000000000002}, {"k": 1}]
    expected = [
        {"left": {"k": None}, "right": {"k": None}},
        {"left": {"k": False}, "right": {"k": False}},
        {"left": {"k": 0}, "right": {"k": 0}},
        {"left": {"k": 1}, "right": {"k": 1}},
        {"left": {"k": 1.0}, "right": {"k": 1.0}},
        {"left": {"k": -0.0}, "right": {"k": -0.0}},
        {"left": {"k": 0.0}, "right": {"k": 0.0}},
        {"left": {"k": 9007199254740993}, "right": {"k": 9007199254740993}},
        {"left": {"k": 9007199254740992}, "right": {"k": 9007199254740992}},
        {"left": {"k": 1.0000000000000002}, "right": {"k": 1.0000000000000002}},
        {"left": {"k": "1"}, "right": {"k": "1"}},
    ]
    result = json_record_join.join_records(left, right, "k", "k")
    assert encode_json(result) == encode_json(expected)
    for pair, oracle in zip(result, expected, strict=True):
        for side in ("left", "right"):
            actual, wanted = pair[side]["k"], oracle[side]["k"]
            assert type(actual) is type(wanted)
            if type(wanted) is float:
                assert math.copysign(1, actual) == math.copysign(1, wanted)


def test_literal_hostile_unicode_keys_and_opaque_complete_metadata():
    left = [{"": "caf\u00e9\U0001f680", "__proto__": {"a.b/c": "\r\n\0"},
             "reference": {"kind": "ref", "value": {"object": "absent"}}},
            {"": "unmatched", "metadata": {"keep": [None, False, "\r\n\0"]}}]
    right = [{"a.b/c": "caf\u00e9\U0001f680", "": "\r\n\0"}]
    assert json_record_join.join_records(left, right, "", "a.b/c") == [
        {"left": {"": "caf\u00e9\U0001f680", "__proto__": {"a.b/c": "\r\n\0"},
                  "reference": {"kind": "ref", "value": {"object": "absent"}}},
         "right": {"a.b/c": "caf\u00e9\U0001f680", "": "\r\n\0"}}]
    assert json_record_join.join_records([{"__proto__": None}], [{"\u00e9/.": None}], "__proto__", "\u00e9/.") == [
        {"left": {"__proto__": None}, "right": {"\u00e9/.": None}}]
    assert json_record_join.join_records([{"k": "\u00e9"}], [{"k": "e\u0301"}], "k", "k") == []
    assert json_record_join.join_records(left, [], "", "absent") == []
    assert json_record_join.join_records([], right, "absent", "a.b/c") == []
    assert json_record_join.join_records([], [], "", "__proto__") == []
    assert json_record_join.join_records([{"id": 1}], [{"request": 2}], "id", "request") == []


def test_whole_request_validation_including_empty_and_unmatched_sides():
    for left, right, lk, rk, code in [
        ({}, [], "id", "request", "invalid_command"),
        ([], None, "id", "request", "invalid_command"),
        ([], [], 0, "request", "invalid_command"),
        ([], [], "id", [], "invalid_command"),
        ([], [], "\ud800", "request", "invalid_utf8"),
        ([], [], "id", "\udfff", "invalid_utf8"),
        ([{"id": 1}, 2], [], "id", "request", "invalid_command"),
        ([], [None], "id", "request", "invalid_command"),
        ([{"id": 1}, {}], [{"request": 9}], "id", "request", "invalid_selection"),
        ([], [{}], "id", "request", "invalid_selection"),
        ([{"id": None}], [{}], "id", "request", "invalid_selection"),
        ([{"id": []}], [], "id", "request", "invalid_selection"),
        ([], [{"request": {}}], "id", "request", "invalid_selection"),
        ([{"id": 1, "unused": "\ud800"}], [], "id", "request", "invalid_utf8"),
        ([], [{"request": 1, "unused": float("inf")}], "id", "request", "invalid_command"),
        ([{"id": float("nan")}], [], "id", "request", "invalid_command"),
        ([{"id": 1, "unused": Decimal("1")}], [], "id", "request", "invalid_command"),
        ([{"id": 1, 1: "bad key"}], [], "id", "request", "invalid_command"),
        ([{"id": 10 ** 5000}], [], "id", "request", "size_limit"),
    ]:
        assert_refusal(left, right, lk, rk, code)
    for base in (list, dict, str, int, float):
        subclass = type("Subclass", (base,), {})
        if base is list:
            assert_refusal(subclass(), [])
        elif base is dict:
            assert_refusal([subclass(id=1)], [])
        elif base is str:
            assert_refusal([], [], subclass("id"))
            assert_refusal([{"id": subclass("x")}], [])
        else:
            assert_refusal([{"id": subclass(1)}], [])
    cycle = {"id": 1}
    cycle["unused"] = cycle
    with pytest.raises(ApiError) as failure:
        json_record_join.join_records([cycle], [], "id", "request")
    assert failure.value.error["code"] == "invalid_command"
    assert cycle["unused"] is cycle and cycle["id"] == 1


def test_inclusive_counts_and_combined_request_budgets():
    assert json_record_join.join_records([{"id": 1}] * 1024, [], "id", "request") == []
    assert json_record_join.join_records([], [{"request": 1}] * 1024, "id", "request") == []
    result = json_record_join.join_records([{"id": 1}] * 32, [{"request": 1}] * 32, "id", "request")
    assert result == [{"left": {"id": 1}, "right": {"request": 1}}] * 1024
    assert_refusal([{"id": 1}] * 1025, [], code="size_limit")
    assert_refusal([], [{"request": 1}] * 1025, code="size_limit")
    assert_refusal([{"id": 1}] * 33, [{"request": 1}] * 32, code="size_limit")
    # Each side fits alone; the combined wrapper reaches exactly 65536 bytes.
    base = len(encode_json({"left": [{"id": 1, "data": ""}], "right": [{"request": 2, "data": ""}],
                            "left_key": "id", "right_key": "request"}))
    left = [{"id": 1, "data": "a" * 32000}]
    right = [{"request": 2, "data": "b" * (65536 - base - 32000)}]
    assert json_record_join.join_records(left, right, "id", "request") == []
    right[0]["data"] += "b"
    assert_refusal(left, right, code="size_limit")
    nested = 0
    for _ in range(13):
        nested = [nested]
    assert json_record_join.join_records([{"id": 1, "data": nested}], [], "id", "request") == []
    assert_refusal([{"id": 1, "data": [nested]}], [], code="size_limit")
    # Combined request: 9 root/key/list occurrences + 5 row/key/list
    # occurrences + 16370 scalar members == 16384.
    assert json_record_join.join_records([{"id": 1, "data": [0] * 16370}], [], "id", "request") == []
    assert_refusal([{"id": 1, "data": [0] * 16371}], [], code="size_limit")


def test_expanded_tagged_output_budgets_include_repeated_bytes_values_and_nesting():
    # Duplicate expansion reaches the output boundary with a smaller request.
    expected_two = {"kind": "json", "value": [
        {"left": {"id": 1, "data": ""}, "right": {"request": 1}},
        {"left": {"id": 1, "data": ""}, "right": {"request": 1}},
    ]}
    two_base = len(encode_json(expected_two))
    count = (65536 - two_base) // 2
    good = [{"id": 1, "data": "x" * count}]
    result = json_record_join.join_records(good, [{"request": 1}] * 2, "id", "request")
    assert len(result) == 2
    assert len(encode_json(tagged(result))) == two_base + 2 * count <= 65536
    good[0]["data"] += "x"
    assert_refusal(good, [{"request": 1}] * 2, code="size_limit")
    nested = 0
    for _ in range(12):
        nested = [nested]
    assert len(json_record_join.join_records([{"id": 1, "data": nested}], [{"request": 1}], "id", "request")) == 1
    assert_refusal([{"id": 1, "data": [nested]}], [{"request": 1}], code="size_limit")
    # 5 envelope/list + 22 pair/key/record + 3 extra-key/empty-list = 30.
    # 30 + 2 * 8177 scalar occurrences == 16384, then two over.
    right = [{"request": 1, "extra": []}, {"request": 1}]
    assert len(json_record_join.join_records([{"id": 1, "data": [0] * 8177}], right, "id", "request")) == 2
    assert_refusal([{"id": 1, "data": [0] * 8178}], right, code="size_limit")


def test_detached_declaration_matches_existing_generic_consumers(host):
    runtime, _, captured = host
    before, original = database_image(runtime), deepcopy(captured)
    body = json_record_join.join_definition(captured)
    generic = node_library.node_definition(captured, "encode_json")["ports"][0]["type"]
    text_schema = next(p["type"] for p in text_definition(captured)["ports"] if p["id"] == "value")
    assert body["ports"] == [
        *[{"id": name, "direction": "in", "mode": "value", "type": schema, "cardinality": "one"}
          for name, schema in (("left", generic), ("right", generic), ("left_key", text_schema), ("right_key", text_schema))],
        {"id": "run", "direction": "in", "mode": "action", "type": {"type": "null"}, "cardinality": "one"},
        {"id": "value", "direction": "out", "mode": "value", "type": generic, "cardinality": "one"}]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**original, "entrypoint": "execute_join"}}
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert captured == original
    assert json_record_join.join_definition(captured)["ports"][0]["type"] == generic
    assert database_image(runtime) == before


def set_state(runtime, node, value):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": value})


def build_workflow(runtime, root, sink_path):
    records = {name: publish_code(runtime, root, module) for name, module in (
        ("join", json_record_join), ("library", node_library),
        ("text", importlib.import_module("plaina.text")))}
    definitions = {
        "text": put(runtime, text_definition(records["text"][0])),
        "join": put(runtime, json_record_join.join_definition(records["join"][0])),
        **{name: put(runtime, node_library.node_definition(records["library"][0], name))
           for name in ("decode_json", "select", "encode_json")}}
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
    sink["implementation"]["code"]["entrypoint"] = "execute"
    sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    definitions["sink"] = put(runtime, sink)
    records["sink"] = sink_code, sink_file, sink_data
    refs = edit(runtime, root, [
        add("left", definitions["text"], state={"text": json.dumps(LEFT)}),
        add("right", definitions["text"], state={"text": json.dumps(RIGHT)}),
        add("left_key", definitions["text"], state={"text": "id"}),
        add("right_key", definitions["text"], state={"text": "request"}),
        add("decode_left", definitions["decode_json"]), add("decode_right", definitions["decode_json"]),
        add("join", definitions["join"]),
        add("select", definitions["select"], {"path": tagged([2, "left", "label"])}),
        add("encode", definitions["encode_json"]), add("sink", definitions["sink"], {"sink": str(sink_path)}),
        wire("left", "decode_left"), wire("right", "decode_right"),
        wire("decode_left", "join", "left"), wire("decode_right", "join", "right"),
        wire("left_key", "join", "left_key"), wire("right_key", "join", "right_key"),
        wire("join", "select"), wire("select", "encode"), wire("encode", "sink")])
    return refs, definitions, records


def assert_source_bytes(runtime, records):
    for code, file, data in records.values():
        metadata = runtime.inspect(file)["body"]
        assert (runtime.workspace.path / ".plaina" / "files" / metadata["path"]).read_bytes() == data
        retained = runtime.read({"kind": "capture", "capture": code["source"]})
        assert retained["value"] == text(data.decode("utf-8"))
        assert hashlib.sha256(data).hexdigest() == code["sha256"]
        assert retained["sources"][0]["revision"] == runtime.inspect(code["source"])["revision"]


def test_edit_capture_correct_reopen_replay_and_explicit_sink(tmp_path, monkeypatch):
    workspace, sink_path = tmp_path / "workspace", tmp_path / "report"
    sink_path.write_bytes(b"scratch\n")
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Associate records"})["refs"]["composition"]
        original_rows = immutable_preimage(runtime)
        refs, definitions, records = build_workflow(runtime, root, sink_path)
        preserve_preimage(runtime, original_rows)
        assert execution_count(runtime) == 0
        assert_source_bytes(runtime, records)
        for name, definition in definitions.items():
            actual = runtime.inspect(definition["ref"])
            assert actual["revision"] == definition["revision"]
            record = records["library" if name in ("decode_json", "select", "encode_json") else name]
            assert actual["body"]["implementation"]["code"] == {
                **record[0], "entrypoint": actual["body"]["implementation"]["code"]["entrypoint"]}
        states = {name: runtime.inspect(refs[name])["body"]["state_revision"]
                  for name in ("left", "right", "left_key", "right_key")}
        def sources(name, decoded=False):
            return [{"kind": "state", "ref": refs[name], "revision": states[name]},
                    {"kind": "definition", **definitions["text"]}] + (
                        [{"kind": "definition", **definitions["decode_json"]}] if decoded else [])
        expected_preview_sources = sources("left", True) + [sources("right")[0],
            sources("left_key")[0], sources("right_key")[0], {"kind": "definition", **definitions["join"]}]
        before = database_image(runtime)
        for _ in range(2):
            result = preview(runtime, refs["join"])
            assert result == {"value": tagged(PAIRS), "sources": expected_preview_sources}
            assert preview(runtime, refs["select"])["value"] == tagged("Ada")
            assert preview(runtime, refs["encode"])["value"] == text('"Ada"')
        assert database_image(runtime) == before
        assert execution_count(runtime) == 0
        assert sink_path.read_bytes() == b"scratch\n"
        args = submit_args(runtime, refs["join"])
        receipt = command(runtime, "execution.submit", args, "original-join")
        request = output_request(receipt)
        saved = runtime.read(request)
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded" and execution["dispatch"] == "not_dispatched"
        assert execution["definition"] == definitions["join"]
        closure = runtime.inspect(execution["closure"])["body"]
        assert closure["nodes"][refs["join"]["object"]]["definition"]["implementation"]["code"] == {
            **records["join"][0], "entrypoint": "execute_join"}
        # Direct Text inputs acquire genuine source captures on acceptance.
        key_captures = {}
        for name, literal in (("left_key", "id"), ("right_key", "request")):
            capture = execution["inputs"][name]["sources"][-1]
            assert capture["kind"] == "capture"
            assert runtime.inspect(capture["ref"])["revision"] == capture["revision"]
            assert runtime.read({"kind": "capture", "capture": capture["ref"]})["value"] == text(literal)
            key_captures[name] = capture
        assert execution["inputs"] == {
            "left": {"value": tagged(LEFT), "sources": sources("left", True)},
            "right": {"value": tagged(RIGHT), "sources": sources("right", True)},
            "left_key": {"value": text("id"), "sources": sources("left_key") + [key_captures["left_key"]]},
            "right_key": {"value": text("request"), "sources": sources("right_key") + [key_captures["right_key"]]}}
        assert saved == {"value": tagged(PAIRS), "sources": sources("left", True) + [
            sources("left_key")[0], key_captures["left_key"], sources("right")[0],
            sources("right_key")[0], key_captures["right_key"],
            {"kind": "definition", **definitions["join"]}]}
        assert execution["outputs"] == {"value": saved}
        saved["value"]["value"][0]["left"]["label"] = "local mutation"
        saved = runtime.read(request)
        assert saved["value"] == tagged(PAIRS)
        assert execution_count(runtime) == 1
        assert sink_path.read_bytes() == b"scratch\n"
        retained_rows = immutable_preimage(runtime)
        # Both independently edited documents and both ordinary key states change.
        set_state(runtime, refs["left"], {"text": '[{"key":"z","label":"New"},{"key":"q","label":"Unused"}]'})
        set_state(runtime, refs["right"], {"text": '[{"correlation":"z","answer":"corrected"}]'})
        set_state(runtime, refs["left_key"], {"text": "key"})
        set_state(runtime, refs["right_key"], {"text": "correlation"})
        for name in states:
            assert runtime.inspect(refs[name])["body"]["state_revision"] != states[name]
        expected_new = [{"left": {"key": "z", "label": "New"}, "right": {"correlation": "z", "answer": "corrected"}}]
        before = database_image(runtime)
        fresh = preview(runtime, refs["join"])
        assert fresh["value"] == tagged(expected_new)
        for name in states:
            current = runtime.inspect(refs[name])["body"]["state_revision"]
            assert {"kind": "state", "ref": refs[name], "revision": current} in fresh["sources"]
            assert {"kind": "state", "ref": refs[name], "revision": states[name]} not in fresh["sources"]
        assert database_image(runtime) == before
        second = command(runtime, "execution.submit", args, "corrected-join")
        assert runtime.read(output_request(second))["value"] == tagged(expected_new)
        assert runtime.read(request) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        preserve_preimage(runtime, retained_rows)
        assert execution_count(runtime) == 2
        assert_source_bytes(runtime, records)
    with open_workspace(workspace) as runtime:
        calls = []
        original_leaf, original_read = runtime._leaf, runtime.sources.read
        def counted_leaf(*args, **kwargs):
            calls.append("leaf")
            return original_leaf(*args, **kwargs)
        def counted_read(*args, **kwargs):
            calls.append("source")
            return original_read(*args, **kwargs)
        monkeypatch.setattr(runtime, "_leaf", counted_leaf)
        monkeypatch.setattr(runtime.sources, "read", counted_read)
        before = database_image(runtime)
        for _ in range(2):
            assert runtime.read(request) == saved
            assert command(runtime, "execution.submit", args, "original-join") == receipt
        conflict = runtime.invoke({"id": "original-join", "op": "execution.submit",
            "args": {**args, "inputs": {"left_key": text("different")}}})
        assert conflict["error"]["code"] == "command_conflict"
        assert calls == []
        assert database_image(runtime) == before
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert sink_path.read_bytes() == b"scratch\n"
        assert_source_bytes(runtime, records)
        # Correct Select for the separately edited one-pair report.
        edit(runtime, root, [{"kind": "settings", "child": "select", "settings": {"path": tagged([0, "left", "label"])}}])
        assert preview(runtime, refs["encode"])["value"] == text('"New"')
        command(runtime, "execution.submit", submit_args(runtime, refs["sink"]), "write-report")
        assert sink_path.read_bytes() == b'scratch\n"New"'
        assert execution_count(runtime) == 3
        assert "leaf" in calls


def test_ordinary_typed_state_producer_without_json_parsing(host):
    runtime, root, captured = host
    source, _, _ = publish_code(runtime, root, name="typed.py", content=b'''
def execute(context, inputs):
    observation = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": observation["value"]["value"], "sources": observation["sources"]}}
''')
    producer = node_library.node_definition(source, "encode_json")
    producer["ports"] = producer["ports"][1:]
    producer["ports"][-1]["type"] = json_record_join.join_definition(captured)["ports"][0]["type"]
    producer["state"] = {"schema": producer["ports"][-1]["type"], "initial": tagged([])}
    producer["implementation"]["code"]["entrypoint"] = "execute"
    definitions = put(runtime, producer), put(runtime, json_record_join.join_definition(captured))
    refs = edit(runtime, root, [add("typed", definitions[0], state=tagged(LEFT)),
        add("join", definitions[1], {"right": tagged(RIGHT), "left_key": text("id"), "right_key": text("request")}),
        wire("typed", "join", "left")])
    before = database_image(runtime)
    assert preview(runtime, refs["join"])["value"] == tagged(PAIRS)
    assert database_image(runtime) == before and execution_count(runtime) == 0
    receipt = command(runtime, "execution.submit", submit_args(runtime, refs["join"]))
    assert runtime.read(output_request(receipt))["value"] == tagged(PAIRS)
    assert execution_count(runtime) == 1


def test_missing_and_wrong_tags_refuse_before_admission(host):
    runtime, root, captured = host
    node = edit(runtime, root, [add("join", put(runtime, json_record_join.join_definition(captured)))])["join"]
    cases = [({}, "missing_port")]
    for name in ("left", "right", "left_key", "right_key"):
        missing = join_inputs()
        del missing[name]
        cases.append((missing, "missing_port"))
        wrong = join_inputs()
        wrong[name] = text("[]") if name in ("left", "right") else tagged("id")
        cases.append((wrong, "invalid_command"))
    before = immutable_preimage(runtime)
    for index, (inputs, code) in enumerate(cases):
        receipt = runtime.invoke({"id": f"refused-{index}", "op": "execution.submit",
                                  "args": submit_args(runtime, node, inputs)})
        assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
        assert receipt["error"]["code"] == code
        assert execution_count(runtime) == 0
        preserve_preimage(runtime, before)


def test_leaf_boundary_refusals_retain_failures_and_separate_correction(host):
    runtime, root, captured = host
    node = edit(runtime, root, [add("join", put(runtime, json_record_join.join_definition(captured)))])["join"]
    nested = 0
    for _ in range(13):
        nested = [nested]
    cases = [
        (join_inputs(7), "invalid_command"),
        (join_inputs([False]), "invalid_command"),
        (join_inputs([{"id": "a"}, {}]), "invalid_selection"),
        (join_inputs([{"id": []}]), "invalid_selection"),
        (join_inputs([], [{"request": {}}]), "invalid_selection"),
        (join_inputs([{"id": "a"}] * 33, [{"request": "a"}] * 32), "size_limit"),
        (join_inputs([{"id": "a", "data": "x" * 34000}], [{"request": "a"}] * 2), "size_limit"),
        (join_inputs([{"id": "a", "data": nested}], [{"request": "a"}]), "size_limit"),
        (join_inputs([{"id": "a", "data": [0] * 8200}], [{"request": "a"}] * 2), "size_limit"),
    ]
    failures = []
    for index, (inputs, code) in enumerate(cases):
        edit(runtime, root, [{"kind": "settings", "child": "join", "settings": inputs}])
        before = database_image(runtime)
        for _ in range(2):
            assert preview(runtime, node)["error"] == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}
        assert database_image(runtime) == before
        assert execution_count(runtime) == index * 2
        receipt = command(runtime, "execution.submit", submit_args(runtime, node), f"failed-{index}")
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}
        for name in inputs:
            assert json.dumps(failed["inputs"][name]["value"], sort_keys=True) == json.dumps(inputs[name], sort_keys=True)
        assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        failures.append((receipt, failed))
        edit(runtime, root, [{"kind": "settings", "child": "join", "settings": join_inputs()}])
        recovered = command(runtime, "execution.submit", submit_args(runtime, node), f"fixed-{index}")
        assert runtime.read(output_request(recovered))["value"] == tagged(PAIRS)
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        for receipt, failed in failures:
            assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert execution_count(reopened) == len(cases) * 2


def test_failed_producer_and_key_correction_survive_reopen(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink"
    with open_workspace(workspace) as runtime:
        root = command(runtime, "composition.create", {"name": "Correction"})["refs"]["composition"]
        refs, _, records = build_workflow(runtime, root, sink)
        set_state(runtime, refs["left"], {"text": '[{"id":"a"},{}]'})
        args = submit_args(runtime, refs["join"])
        before = database_image(runtime)
        assert preview(runtime, refs["join"])["error"]["code"] == "invalid_selection"
        assert database_image(runtime) == before and execution_count(runtime) == 0
        receipt = command(runtime, "execution.submit", args, "invalid-producer")
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["inputs"]["left"]["value"] == tagged([{"id": "a"}, {}])
        set_state(runtime, refs["left"], {"text": '[{"new":"b","label":"Fixed"}]'})
        set_state(runtime, refs["left_key"], {"text": "new"})
        corrected = command(runtime, "execution.submit", args, "corrected-producer")
        assert runtime.read(output_request(corrected))["value"] == tagged([
            {"left": {"new": "b", "label": "Fixed"}, "right": {"request": "b", "answer": "one"}},
            {"left": {"new": "b", "label": "Fixed"}, "right": {"request": "b", "answer": "two"}}])
        assert_source_bytes(runtime, records)
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert command(runtime, "execution.submit", args, "invalid-producer") == receipt
        assert execution_count(runtime) == 2
        assert not sink.exists()


def test_real_source_digest_and_artifact_refusals(host):
    runtime, _, captured = host
    for field, code in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
        body = json_record_join.join_definition(captured)
        body["implementation"]["code"][field] = "b" * 64
        receipt = runtime.invoke({"id": "bad-" + field, "op": "definition.put", "args": {"body": body}})
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == code
        assert execution_count(runtime) == 0


def test_documented_public_example_uses_installed_candidate():
    document = (ROOT / "docs" / "json-record-join.md").read_text(encoding="utf-8")
    example = document.split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, "docs/json-record-join.md", "exec"), {})


def test_retained_numeric_types_and_zero_signs_survive_sqlite(host):
    runtime, root, captured = host
    definition = put(runtime, json_record_join.join_definition(captured))
    node = edit(runtime, root, [add("join", definition)])["join"]
    inputs = join_inputs(
        [{"id": False}, {"id": 0}, {"id": 1}, {"id": 1.0}, {"id": -0.0},
         {"id": 0.0}, {"id": 9007199254740993}, {"id": 9007199254740992}],
        [{"request": 9007199254740992}, {"request": 0.0}, {"request": 1.0},
         {"request": False}, {"request": 9007199254740993}, {"request": -0.0},
         {"request": 0}, {"request": 1}])
    expected = [
        {"left": {"id": False}, "right": {"request": False}},
        {"left": {"id": 0}, "right": {"request": 0}},
        {"left": {"id": 1}, "right": {"request": 1}},
        {"left": {"id": 1.0}, "right": {"request": 1.0}},
        {"left": {"id": -0.0}, "right": {"request": -0.0}},
        {"left": {"id": 0.0}, "right": {"request": 0.0}},
        {"left": {"id": 9007199254740993}, "right": {"request": 9007199254740993}},
        {"left": {"id": 9007199254740992}, "right": {"request": 9007199254740992}}]
    receipt = command(runtime, "execution.submit", submit_args(runtime, node, inputs))
    result = runtime.read(output_request(receipt))["value"]["value"]
    assert json.dumps(result, sort_keys=True) == json.dumps(expected, sort_keys=True)
    for pair, oracle in zip(result, expected, strict=True):
        for side, key in (("left", "id"), ("right", "request")):
            actual, wanted = pair[side][key], oracle[side][key]
            assert type(actual) is type(wanted)
            if type(wanted) is float:
                assert math.copysign(1, actual) == math.copysign(1, wanted)
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    for name in inputs:
        assert json.dumps(execution["inputs"][name]["value"], sort_keys=True) == json.dumps(inputs[name], sort_keys=True)
