"""Literal oracles and installed-wheel workflows across real persistence boundaries."""

from contextlib import closing
from copy import deepcopy
from decimal import Decimal
import hashlib
import importlib
import json
import math
import os
import pickle
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import uuid

import pytest

from plaina import json_group, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
DOCUMENT = '[{"id":"a","state":"ready","extra":null},{"id":"b","state":"held","extra":false},{"id":"c","state":"ready","extra":0}]'
ROWS = [{"id": "a", "state": "ready", "extra": None},
        {"id": "b", "state": "held", "extra": False},
        {"id": "c", "state": "ready", "extra": 0}]
BUCKETS = [
    {"key": "ready", "items": [{"id": "a", "state": "ready", "extra": None},
                                {"id": "c", "state": "ready", "extra": 0}]},
    {"key": "held", "items": [{"id": "b", "state": "held", "extra": False}]},
]
MESSAGE = "Literal JSON grouping rejected the request"


def run_process(args, cwd, env=None):
    result = subprocess.run([str(arg) for arg in args], cwd=cwd, env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="session", autouse=True)
def installed_candidate(tmp_path_factory):
    """Build without mutating the checkout or installing into the shared cache."""
    scratch = tmp_path_factory.mktemp("group-wheel")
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
from plaina import json_group, node_library, text
from plaina.runtime import open_workspace
with open_workspace("probe-workspace") as runtime:
    print(json.dumps({"artifact": runtime.describe()["artifact_sha256"], "modules": {
        module.__name__: {"file": module.__file__,
            "sha256": hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()}
        for module in (json_group, node_library, text)}}))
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
    assert not Path(json_group.__file__).is_relative_to(ROOT / "src")
    for module in (json_group, node_library, importlib.import_module("plaina.text")):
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


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Literal records"})["refs"]["composition"]
        captured, _, _ = publish_code(runtime, root, json_group)
        yield runtime, root, captured


class ListSubclass(list):
    pass


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


class DictSubclass(dict):
    pass


def assert_exact(actual, expected):
    """Serialization preserves object order, numeric types, escapes and zero signs."""
    assert encode_json(actual) == encode_json(expected)


@pytest.mark.parametrize("values,path,expected", [
    (ROWS, ["state"], BUCKETS),
    ([], [], []), ([], ["missing", 2], []), ([], [0] * 32, []),
    ([{"x": 2, "id": "a"}, {"x": 1}, {"x": 2, "id": "a"}, {"x": 1}, {"x": 2, "id": "c"}],
     ["x"], [{"key": 2, "items": [{"x": 2, "id": "a"}, {"x": 2, "id": "a"}, {"x": 2, "id": "c"}]},
             {"key": 1, "items": [{"x": 1}, {"x": 1}]}]),
    ([{"a": [{"b": None}], "keep": [1, {"x": 2}]}, {"a": [{"b": False}]}, {"a": [{"b": None}]}],
     ["a", 0, "b"], [{"key": None, "items": [{"a": [{"b": None}], "keep": [1, {"x": 2}]},
                                            {"a": [{"b": None}]}]},
                       {"key": False, "items": [{"a": [{"b": False}]}]}]),
    ([["a", 2, None], ["b", 1, False], ["c", 2, 0]], [1],
     [{"key": 2, "items": [["a", 2, None], ["c", 2, 0]]},
      {"key": 1, "items": [["b", 1, False]]}]),
    ([None, "", "\u00e9", "e\u0301", "\r\n\0", None, "\u00e9"], [],
     [{"key": None, "items": [None, None]}, {"key": "", "items": [""]},
      {"key": "\u00e9", "items": ["\u00e9", "\u00e9"]}, {"key": "e\u0301", "items": ["e\u0301"]},
      {"key": "\r\n\0", "items": ["\r\n\0"]}]),
    ([{"__proto__": {"a.b": {"a/b": {"": "\r\n\0\U0001f680"}}}, "0": "opaque"}],
     ["__proto__", "a.b", "a/b", ""],
     [{"key": "\r\n\0\U0001f680", "items": [
         {"__proto__": {"a.b": {"a/b": {"": "\r\n\0\U0001f680"}}}, "0": "opaque"}]}]),
    ([{"0": "literal", "ref": {"kind": "ref", "value": {"object": "absent"}}}], ["0"],
     [{"key": "literal", "items": [{"0": "literal", "ref": {"kind": "ref", "value": {"object": "absent"}}}]}]),
    ([7] * 1024, [], [{"key": 7, "items": [7] * 1024}]),
])
def test_literal_complete_buckets(values, path, expected):
    before = encode_json({"values": values, "path": path})
    result = json_group.group_values(values, path)
    assert_exact(result, expected)
    assert encode_json({"values": values, "path": path}) == before
    if result:
        result[0]["items"].append("caller edit")
        assert_exact(json_group.group_values(values, path), expected)
    assert encode_json({"values": values, "path": path}) == before


def test_scalar_identity_keeps_types_precision_and_zero_signs():
    values = [False, 0, 0.0, -0.0, 1, 1.0, True, 9007199254740992,
              9007199254740993, 0.0, -0.0, False]
    expected = [{"key": False, "items": [False, False]}, {"key": 0, "items": [0]},
                {"key": 0.0, "items": [0.0, 0.0]}, {"key": -0.0, "items": [-0.0, -0.0]},
                {"key": 1, "items": [1]}, {"key": 1.0, "items": [1.0]},
                {"key": True, "items": [True]}, {"key": 9007199254740992, "items": [9007199254740992]},
                {"key": 9007199254740993, "items": [9007199254740993]}]
    result = json_group.group_values(values, [])
    assert_exact(result, expected)
    for bucket, kind in zip(result, [bool, int, float, float, int, float, bool, int, int], strict=True):
        assert type(bucket["key"]) is kind
        assert all(type(item) is kind for item in bucket["items"])
    for index, sign in [(2, 1), (3, -1)]:
        assert math.copysign(1, result[index]["key"]) == sign
        assert all(math.copysign(1, item) == sign for item in result[index]["items"])
    assert result[7]["key"] + 1 == result[8]["key"]


@pytest.mark.parametrize("values,path,code", [
    (None, [], "invalid_command"), ((), [], "invalid_command"),
    (ListSubclass(), [], "invalid_command"), ([], ListSubclass(), "invalid_command"),
    ([], (), "invalid_command"), ([], [True], "invalid_command"), ([], [-1], "invalid_command"),
    ([], [1.0], "invalid_command"), ([], [IntSubclass(0)], "invalid_command"),
    ([], [StringSubclass("x")], "invalid_command"), ([], [None], "invalid_command"),
    ([], [0] * 33, "size_limit"), ([], [1 << 256], "size_limit"),
    ([None] * 1025, [], "size_limit"),
    ([Decimal("1")], [], "invalid_command"), ([IntSubclass(1)], [], "invalid_command"),
    ([FloatSubclass(1)], [], "invalid_command"), ([StringSubclass("x")], [], "invalid_command"),
    ([float("nan")], [], "invalid_command"), ([float("inf")], [], "invalid_command"),
    ([float("-inf")], [], "invalid_command"),
    ([{"x": 0}, {"x": 1, "unused": float("nan")}], ["x"], "invalid_command"),
    ([{"x": 0}, {"x": 1, "unused": set()}], ["x"], "invalid_command"),
    ([{"x": 0}, {"x": 1, "unused": DictSubclass()}], ["x"], "invalid_command"),
    ([{"x": 0}, {"x": 1, "unused": ListSubclass()}], ["x"], "invalid_command"),
    ([{1: "bad"}], [], "invalid_command"),
    ([], ["\ud800"], "invalid_utf8"), (["\udfff"], [], "invalid_utf8"),
    ([{"x": 0}, {"x": 1, "unused": "\ud800"}], ["x"], "invalid_utf8"),
    ([{"x": 0}, {"x": 1, "\ud800": "unused"}], ["x"], "invalid_utf8"),
    ([{"x": 1}, {}], ["x"], "invalid_selection"),
    ([{"x": None}, {}], ["x"], "invalid_selection"),
    ([{"x": 1}, {"x": []}], ["x"], "invalid_selection"),
    ([{"x": 1}, {"x": {}}], ["x"], "invalid_selection"),
    ([{}], [], "invalid_selection"), ([[]], [], "invalid_selection"),
    ([{"x": [1]}, {"x": []}], ["x", 0], "invalid_selection"),
    ([{"x": [1]}, {"x": {"0": 1}}], ["x", 0], "invalid_selection"),
    ([[1]], ["0"], "invalid_selection"), ([{"x": 1}], ["x", "y"], "invalid_selection"),
    ([{"x": 0}, {"unused": "\ud800"}], ["missing"], "invalid_utf8"),
    ([10 ** 5000], [], "size_limit"),
])
def test_complete_request_refusals_preserve_inputs_and_prior_result(values, path, code):
    before = deepcopy((values, path))
    saved = json_group.group_values(ROWS, ["state"])
    with pytest.raises(ApiError) as failure:
        json_group.group_values(values, path)
    assert failure.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}
    # A separate Python serializer handles NaN, huge integers and invalid Unicode.
    assert pickle.dumps((values, path)) == pickle.dumps(before)
    assert_exact(saved, BUCKETS)
    assert_exact(json_group.group_values(ROWS, ["state"]), BUCKETS)


def test_cycles_detachment_and_maximum_selector():
    cycle = []
    cycle.append(cycle)
    with pytest.raises(ApiError) as failure:
        json_group.group_values([{"x": 0, "unused": cycle}], ["x"])
    assert failure.value.error["code"] == "invalid_command"
    assert cycle[0] is cycle
    assert json_group.group_values([], [(1 << 256) - 1]) == []
    with pytest.raises(ApiError) as failure:
        json_group.group_values([[0]], [(1 << 256) - 1])
    assert failure.value.error["code"] == "invalid_selection"
    values, path = deepcopy(ROWS), ["state"]
    saved = json_group.group_values(values, path)
    values[0]["extra"] = ["changed"]
    path[0] = "id"
    assert_exact(saved, BUCKETS)
    saved[0]["items"][0]["extra"] = "result edit"
    assert values[0]["extra"] == ["changed"]


def test_combined_and_tagged_output_budgets():
    from plaina.serialization import Limits

    limits = Limits(max_bytes=65536, max_depth=16, max_values=16384)
    # Operands fit separately. The combined request (including key/path bytes) does not.
    key = "k" * 33000
    values, path = [{key: None}], [key]
    encode_json(values, limits=limits)
    encode_json(path, limits=limits)
    with pytest.raises(ApiError) as failure:
        json_group.group_values(values, path)
    assert failure.value.error["code"] == "size_limit"

    # The exact tagged output, not just its array, is constrained.
    base = len(encode_json(tagged([{"key": "", "items": [{"x": "", "unused": ""}]}])))
    length = (65536 - base) // 2
    padding = "p" * ((65536 - base) % 2)
    values = [{"x": "x" * length, "unused": padding}]
    assert len(encode_json(tagged(json_group.group_values(values, ["x"])))) == 65536
    values[0]["unused"] += "p"
    with pytest.raises(ApiError) as failure:
        json_group.group_values(values, ["x"])
    assert failure.value.error["code"] == "size_limit"
    # Empty input still validates the entire path and combined request wrapper.
    request_base = len(encode_json({"values": [], "path": [""]}))
    assert json_group.group_values([], ["x" * (65536 - request_base)]) == []
    with pytest.raises(ApiError) as failure:
        json_group.group_values([], ["x" * (65537 - request_base)])
    assert failure.value.error["code"] == "size_limit"
    # Unique groups add object keys, bucket/items containers and repeated key bytes.
    values = [{"x": n, "unused": [None] * 8} for n in range(1024)]
    encode_json({"values": values, "path": ["x"]}, limits=limits)
    with pytest.raises(ApiError) as failure:
        json_group.group_values(values, ["x"])
    assert failure.value.error["code"] == "size_limit"
    # The request exceeds the value occurrence budget even with short bytes.
    with pytest.raises(ApiError) as failure:
        json_group.group_values([{"x": 0, "unused": [None] * 16}] * 1024, ["x"])
    assert failure.value.error["code"] == "size_limit"
    # Additional result nesting pushes an otherwise admissible unselected field over depth.
    nested = 0
    for _ in range(11):
        nested = [nested]
    assert json_group.group_values([{"x": 0, "unused": nested}], ["x"])[0]["key"] == 0
    nested = [nested]
    encode_json({"values": [{"x": 0, "unused": nested}], "path": ["x"]}, limits=limits)
    with pytest.raises(ApiError) as failure:
        json_group.group_values([{"x": 0, "unused": nested}], ["x"])
    assert failure.value.error["code"] == "size_limit"
    for _ in range(3):
        nested = [nested]
    with pytest.raises(ApiError) as failure:
        json_group.group_values([{"x": 0, "unused": nested}], ["x"])
    assert failure.value.error["code"] == "size_limit"




def test_definition_matches_existing_consumers_and_detaches_without_work(host):
    runtime, _, captured = host
    before = database_image(runtime)
    original = deepcopy(captured)
    body = json_group.group_definition(captured)
    select_ports = node_library.node_definition(captured, "select")["ports"]
    assert body["ports"] == select_ports
    assert body["ports"][0]["type"] == node_library.node_definition(captured, "encode_json")["ports"][0]["type"]
    assert body["ports"][-1]["type"] == node_library.node_definition(captured, "decode_json")["ports"][-1]["type"]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**original, "entrypoint": "execute_group"}}
    body["implementation"]["code"]["source"]["object"] = "mutated"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "text"
    captured["entrypoint"] = "caller edit"
    assert json_group.group_definition(original)["ports"] == select_ports
    assert database_image(runtime) == before


def set_state(runtime, node, value):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": value})


def build_workflow(runtime, root, sink_path):
    records = {name: publish_code(runtime, root, module) for name, module in (
        ("group", json_group), ("library", node_library),
        ("text", importlib.import_module("plaina.text")))}
    definitions = {
        "text": put(runtime, text_definition(records["text"][0])),
        "group": put(runtime, json_group.group_definition(records["group"][0])),
        **{name: put(runtime, node_library.node_definition(records["library"][0], operation))
           for name, operation in (("decode", "decode_json"), ("select", "select"), ("encode", "encode_json"))},
    }
    path_code, path_file, path_data = publish_code(runtime, root, name="path.py", content=b'''
def execute(context, inputs):
    observation = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": observation["value"]["value"]["path"]},
                      "sources": observation["sources"]}}
''')
    path_body = json_group.group_definition(path_code)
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
        add("text", definitions["text"], state={"text": DOCUMENT}),
        add("decode", definitions["decode"]), add("group", definitions["group"]),
        add("path", definitions["path"], state={"path": ["state"]}),
        add("select", definitions["select"], {"path": tagged([0, "items", 1, "id"])}),
        add("encode", definitions["encode"]), add("sink", definitions["sink"], {"sink": str(sink_path)}),
        wire("text", "decode"), wire("decode", "group"), wire("path", "group", "path"),
        wire("group", "select"), wire("select", "encode"), wire("encode", "sink")])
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


def test_editable_workflow_capture_replay_and_reopen(tmp_path, monkeypatch):
    workspace, sink_path = tmp_path / "workspace", tmp_path / "sink.json"
    sink_path.write_bytes(b"scratch-preimage\n")
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Grouped report"})["refs"]["composition"]
        original_rows = immutable_preimage(runtime)
        refs, definitions, records = build_workflow(runtime, root, sink_path)
        preserve_preimage(runtime, original_rows)
        assert execution_count(runtime) == 0
        assert_source_bytes(runtime, records)
        before = database_image(runtime)
        state_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        path_revision = runtime.inspect(refs["path"])["body"]["state_revision"]
        input_sources = [{"kind": "state", "ref": refs["text"], "revision": state_revision},
                         {"kind": "definition", **definitions["text"]},
                         {"kind": "definition", **definitions["decode"]}]
        path_sources = [{"kind": "state", "ref": refs["path"], "revision": path_revision},
                        {"kind": "definition", **definitions["path"]}]
        group_sources = input_sources + path_sources + [{"kind": "definition", **definitions["group"]}]
        for _ in range(2):
            assert runtime.evaluate({"node": refs["group"], "port": "value"}) == {
                "value": tagged(BUCKETS), "sources": group_sources}
            assert runtime.evaluate({"node": refs["select"], "port": "value"}) == {
                "value": tagged("c"), "sources": group_sources + [{"kind": "definition", **definitions["select"]}]}
            assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
                "kind": "text", "value": '"c"'}
        assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert database_image(runtime) == before
        assert execution_count(runtime) == 0
        assert sink_path.read_bytes() == b"scratch-preimage\n"
        # A refused preview must also preserve the entire independently read database.
        edit(runtime, root, [{"kind": "settings", "child": "select", "settings": {"path": tagged([9])}}])
        refused_before = database_image(runtime)
        for _ in range(2):
            assert runtime.evaluate({"node": refs["select"], "port": "value"})["error"]
        assert database_image(runtime) == refused_before
        edit(runtime, root, [{"kind": "settings", "child": "select",
            "settings": {"path": tagged([0, "items", 1, "id"])}}])
        assert execution_count(runtime) == 0
        assert sink_path.read_bytes() == b"scratch-preimage\n"
        assert before != database_image(runtime)  # Only explicit graph edits changed rows.
        args = submit_args(runtime, refs["group"])
        receipt = command(runtime, "execution.submit", args, "original-group")
        request = output_request(receipt)
        saved = runtime.read(request)
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["dispatch"] == "not_dispatched"
        assert execution["definition"] == definitions["group"]
        assert execution["inputs"] == {
            "input": {"value": tagged(ROWS), "sources": input_sources},
            "path": {"value": tagged(["state"]), "sources": path_sources}}
        assert execution["outputs"] == {"value": saved}
        assert saved == {"value": tagged(BUCKETS), "sources": group_sources}
        assert json.dumps(saved["value"], sort_keys=True) == json.dumps(tagged(BUCKETS), sort_keys=True)
        assert execution_count(runtime) == 1
        assert sink_path.read_bytes() == b"scratch-preimage\n"
        for key in definitions:
            body = runtime.inspect(definitions[key]["ref"])
            assert body["revision"] == definitions[key]["revision"]
            record = records["library" if key in ("decode", "select", "encode") else key]
            code = body["body"]["implementation"]["code"]
            assert code["source"] == record[0]["source"]
            assert code["sha256"] == hashlib.sha256(record[2]).hexdigest()
            assert code["artifact_sha256"] == runtime.describe()["artifact_sha256"]
        retained_rows = immutable_preimage(runtime)
        set_state(runtime, refs["text"], {"text": '[{"id":"x","status":"new"},{"id":"y","status":"new"}]'})
        set_state(runtime, refs["path"], {"path": ["status"]})
        new_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        new_path_revision = runtime.inspect(refs["path"])["body"]["state_revision"]
        assert new_revision != state_revision and new_path_revision != path_revision
        edited = database_image(runtime)
        fresh = runtime.evaluate({"node": refs["group"], "port": "value"})
        assert fresh["value"] == tagged([{"key": "new", "items": [
            {"id": "x", "status": "new"}, {"id": "y", "status": "new"}]}])
        assert fresh["sources"] == [{"kind": "state", "ref": refs["text"], "revision": new_revision},
            {"kind": "definition", **definitions["text"]}, {"kind": "definition", **definitions["decode"]},
            {"kind": "state", "ref": refs["path"], "revision": new_path_revision},
            {"kind": "definition", **definitions["path"]}, {"kind": "definition", **definitions["group"]}]
        assert database_image(runtime) == edited
        second = command(runtime, "execution.submit", args, "changed-group")
        assert runtime.read(output_request(second)) == fresh
        assert runtime.read(request) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert execution_count(runtime) == 2
        preserve_preimage(runtime, retained_rows)
        assert_source_bytes(runtime, records)
    with open_workspace(workspace) as runtime:
        before = database_image(runtime)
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
        for _ in range(2):
            assert runtime.read(request) == saved
            assert command(runtime, "execution.submit", args, "original-group") == receipt
        conflict = runtime.invoke({"id": "original-group", "op": "execution.submit",
            "args": {**args, "inputs": {"path": tagged(["id"])}}})
        assert conflict["error"]["code"] == "command_conflict"
        assert calls == []
        assert database_image(runtime) == before
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert execution_count(runtime) == 2
        assert sink_path.read_bytes() == b"scratch-preimage\n"
        assert_source_bytes(runtime, records)
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '"y"'}
        assert "leaf" in calls
        command(runtime, "execution.submit", submit_args(runtime, refs["sink"]), "write-sink")
        assert sink_path.read_bytes() == b'scratch-preimage\n"y"'
        assert execution_count(runtime) == 3


def test_supplied_table_rows_use_numeric_column_with_retained_source(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Supplied table"})["refs"]["composition"]
        refs, _, records = build_workflow(runtime, root, tmp_path / "sink")
        set_state(runtime, refs["text"], {"text": '[["a",2,null],["b",1,false],["c",2,0]]'})
        set_state(runtime, refs["path"], {"path": [1]})
        before = database_image(runtime)
        expected = [{"key": 2, "items": [["a", 2, None], ["c", 2, 0]]},
                    {"key": 1, "items": [["b", 1, False]]}]
        assert runtime.evaluate({"node": refs["group"], "port": "value"})["value"] == tagged(expected)
        assert database_image(runtime) == before and execution_count(runtime) == 0
        receipt = command(runtime, "execution.submit", submit_args(runtime, refs["group"]))
        assert runtime.read(output_request(receipt))["value"] == tagged(expected)
        consumed = runtime.inspect(receipt["refs"]["execution"])["body"]["inputs"]
        assert consumed["input"]["value"] == tagged([["a", 2, None], ["b", 1, False], ["c", 2, 0]])
        assert consumed["path"]["value"] == tagged([1])
        assert_source_bytes(runtime, records)
        assert not (tmp_path / "sink").exists()


@pytest.mark.parametrize("inputs,code", [
    ({}, "missing_port"), ({"input": tagged([])}, "missing_port"),
    ({"path": tagged([])}, "missing_port"),
    ({"input": {"kind": "text", "value": "[]"}, "path": tagged([])}, "invalid_command"),
    ({"input": tagged([]), "path": {"kind": "text", "value": "[]"}}, "invalid_command"),
    ({"input": {"value": []}, "path": tagged([])}, "invalid_command"),
    ({"input": tagged([]), "path": {"value": []}}, "invalid_command"),
    ({"input": tagged([]), "path": tagged("state")}, "invalid_command"),
    ({"input": tagged([]), "path": tagged([True])}, "invalid_command"),
    ({"input": tagged([]), "path": tagged([-1])}, "invalid_command"),
    ({"input": tagged([]), "path": tagged([{}])}, "invalid_command"),
])
def test_actual_pre_admission_refusal_creates_no_occurrence(host, inputs, code):
    runtime, root, captured = host
    node = edit(runtime, root, [add("group", put(runtime, json_group.group_definition(captured)))])["group"]
    before = immutable_preimage(runtime)
    receipt = runtime.invoke({"id": "refused", "op": "execution.submit",
                              "args": submit_args(runtime, node, inputs)})
    assert receipt["disposition"] == "rejected"
    assert receipt["error"]["code"] == code
    assert receipt["refs"] == {} and execution_count(runtime) == 0
    preserve_preimage(runtime, before)


@pytest.mark.parametrize("value,path,code", [
    (42, [], "invalid_command"),
    ([{"state": "ready"}, {}], ["state"], "invalid_selection"),
    ([{"state": "ready"}, {"state": []}], ["state"], "invalid_selection"),
    ([{"state": "ready"}, {"state": {}}], ["state"], "invalid_selection"),
    ([{"a": [1]}, {"a": []}], ["a", 0], "invalid_selection"),
    ([{"state": "ready", "unused": "x" * 65536}], ["state"], "size_limit"),
    ([None] * 1025, [], "size_limit"),
    ([], [0] * 33, "size_limit"),
    (["x" * 33000], [], "size_limit"),  # Combined request fits; tagged result does not.
    ([{"k" * 33000: None}], ["k" * 33000], "size_limit"),
    ([{"x": n, "unused": [None] * 8} for n in range(1024)], ["x"], "size_limit"),
])
def test_local_acceptance_can_retain_failed_null_output_then_explicit_correction(host, value, path, code):
    runtime, root, captured = host
    node = edit(runtime, root, [add("group", put(runtime, json_group.group_definition(captured)))])["group"]
    inputs = {"input": tagged(value), "path": tagged(path)}
    args = submit_args(runtime, node, inputs)
    receipt = command(runtime, "execution.submit", args, "failed-group")
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"] == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}
    assert failed["inputs"] == {name: {"value": data, "sources": []} for name, data in inputs.items()}
    assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
    corrected = {"input": tagged(ROWS), "path": tagged(["state"])}
    recovered = command(runtime, "execution.submit", submit_args(runtime, node, corrected), "corrected-group")
    assert runtime.read(output_request(recovered))["value"] == tagged(BUCKETS)
    assert execution_count(runtime) == 2
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        before = database_image(reopened)
        assert command(reopened, "execution.submit", args, "failed-group") == receipt
        assert database_image(reopened) == before
        assert reopened.read(output_request(recovered))["value"] == tagged(BUCKETS)
        assert execution_count(reopened) == 2


def test_producer_correction_preserves_refused_preview_and_failed_evidence(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink"
    sink.write_bytes(b"original sink")
    with open_workspace(workspace) as runtime:
        root = command(runtime, "composition.create", {"name": "Correction"})["refs"]["composition"]
        refs, _, records = build_workflow(runtime, root, sink)
        set_state(runtime, refs["text"], {"text": '[{"state":"ready"},{}]'})
        before = database_image(runtime)
        for _ in range(2):
            assert runtime.evaluate({"node": refs["group"], "port": "value"})["error"] == {
                "code": "invalid_selection", "message": MESSAGE, "refs": [], "evidence": []}
        assert database_image(runtime) == before and execution_count(runtime) == 0
        args = submit_args(runtime, refs["group"])
        receipt = command(runtime, "execution.submit", args, "bad-later-record")
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == "invalid_selection"
        assert failed["inputs"]["input"]["value"] == tagged([{"state": "ready"}, {}])
        set_state(runtime, refs["text"], {"text": '[{"id":"fixed","status":null}]'})
        set_state(runtime, refs["path"], {"path": ["status"]})
        corrected = command(runtime, "execution.submit", args, "corrected-producers")
        assert runtime.read(output_request(corrected))["value"] == tagged([
            {"key": None, "items": [{"id": "fixed", "status": None}]}])
        assert_source_bytes(runtime, records)
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert command(runtime, "execution.submit", args, "bad-later-record") == receipt
        assert execution_count(runtime) == 2
        assert sink.read_bytes() == b"original sink"


@pytest.mark.parametrize("field,code", [("sha256", "integrity_error"),
                                        ("artifact_sha256", "invalid_version")])
def test_real_digest_and_artifact_refusals(host, field, code):
    runtime, _, captured = host
    body = json_group.group_definition(captured)
    body["implementation"]["code"][field] = "b" * 64
    receipt = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": {"body": body}})
    assert receipt["disposition"] == "rejected"
    assert receipt["error"]["code"] == code
    assert execution_count(runtime) == 0


def test_retained_numeric_keys_preserve_types_and_floating_signs(host):
    runtime, root, captured = host
    node = edit(runtime, root, [add("group", put(runtime, json_group.group_definition(captured)))])["group"]
    inputs = {"input": tagged([False, 0, 0.0, -0.0, 1, 1.0, 9007199254740992, 9007199254740993]),
              "path": tagged([])}
    receipt = command(runtime, "execution.submit", submit_args(runtime, node, inputs))
    expected = [{"key": False, "items": [False]}, {"key": 0, "items": [0]},
                {"key": 0.0, "items": [0.0]}, {"key": -0.0, "items": [-0.0]},
                {"key": 1, "items": [1]}, {"key": 1.0, "items": [1.0]},
                {"key": 9007199254740992, "items": [9007199254740992]},
                {"key": 9007199254740993, "items": [9007199254740993]}]
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        buckets = reopened.read(output_request(receipt))["value"]["value"]
        assert json.dumps(buckets, sort_keys=True) == json.dumps(expected, sort_keys=True)
        for bucket, kind in zip(buckets, [bool, int, float, float, int, float, int, int], strict=True):
            assert type(bucket["key"]) is kind and type(bucket["items"][0]) is kind
        for index, sign in [(2, 1), (3, -1)]:
            assert math.copysign(1, buckets[index]["key"]) == sign
            assert math.copysign(1, buckets[index]["items"][0]) == sign
