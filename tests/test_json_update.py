"""Existing-value replacement and installed retained-leaf workflow evidence."""

from contextlib import closing
from copy import deepcopy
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
import zipfile

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
import plaina.json_update as update
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
MESSAGES = {
    "invalid_command": "JSON update requires valid JSON operands and a literal path",
    "invalid_selection": "JSON update requires an existing value at the selected path",
    "invalid_utf8": "JSON update requires strict Unicode",
    "size_limit": "JSON update exceeds its resource limits",
}


def run_process(arguments, directory, environment=None):
    result = subprocess.run([sys.executable, "-B", *arguments], cwd=directory,
                            env=environment, capture_output=True, text=True,
                            encoding="utf-8", timeout=120,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="module", autouse=True)
def installed_candidate(tmp_path_factory):
    """Build only in scratch; never install into the shared dependency cache."""
    scratch = tmp_path_factory.mktemp("json-update-wheel")
    source = scratch / "source"
    source.mkdir()
    for name in ("pyproject.toml", "README.md", "MANIFEST.in"):
        shutil.copy2(ROOT / name, source / name)
    shutil.copytree(ROOT / "src", source / "src",
                    ignore=shutil.ignore_patterns("*.egg-info", "__pycache__"))
    wheels = scratch / "wheels"
    run_process(["-m", "pip", "wheel", "--no-index", "--no-deps", "--no-build-isolation",
                 "--wheel-dir", str(wheels), str(source)], scratch)
    wheel, = wheels.glob("*.whl")
    target = scratch / "target"
    run_process(["-m", "pip", "install", "--no-index", "--no-deps", "--no-compile",
                 "--target", str(target), str(wheel)], scratch)
    with zipfile.ZipFile(wheel) as archive:
        for name in ("json_update.py", "node_library.py", "text.py"):
            candidate = (ROOT / "src/plaina" / name).read_bytes()
            assert archive.read("plaina/" + name) == candidate
            assert (target / "plaina" / name).read_bytes() == candidate
            # All behavioral tests in this process must also use an installed
            # candidate, independently compared to the actual checkout bytes.
            imported = importlib.import_module("plaina." + name[:-3])
            assert Path(imported.__file__).resolve() != (ROOT / "src/plaina" / name).resolve()
            assert Path(imported.__file__).read_bytes() == candidate
        for candidate_path in (ROOT / "src/plaina").rglob("*.py"):
            relative = candidate_path.relative_to(ROOT / "src/plaina")
            assert (Path(update.__file__).parent / relative).read_bytes() == candidate_path.read_bytes()
            assert (target / "plaina" / relative).read_bytes() == candidate_path.read_bytes()
    environment = {**os.environ, "PYTHONPATH": str(target), "PYTHONDONTWRITEBYTECODE": "1"}
    probe = run_process(["-c", """
import json
from pathlib import Path
import plaina.json_update as update
from plaina.runtime import open_workspace
with open_workspace('probe-workspace') as runtime:
    print(json.dumps({'artifact': runtime.describe()['artifact_sha256'],
                      'module': str(Path(update.__file__).resolve())}))
"""], scratch, environment)
    identity = json.loads(probe)
    assert identity["artifact"] == hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert Path(identity["module"]) == (target / "plaina/json_update.py").resolve()
    with open_workspace(scratch / "outer-probe") as runtime:
        assert runtime.describe()["artifact_sha256"] is not None
    return {"wheel": wheel, "target": target, "artifact": identity["artifact"]}


def refuse(document, path, replacement, code):
    with pytest.raises(ApiError) as caught:
        update.replace_value(document, path, replacement)
    assert caught.value.error == {"code": code, "message": MESSAGES[code],
                                  "refs": [], "evidence": []}


def test_complete_request_and_array_replacements_have_independent_oracles():
    original = {"request": {"prompt": "draft", "temperature": 0},
                "meta": {"keep": [None, False, 0]}}
    result = update.replace_value(original, ["request", "prompt"], "Review release notes")
    assert result == {"request": {"prompt": "Review release notes", "temperature": 0},
                      "meta": {"keep": [None, False, 0]}}
    assert original == {"request": {"prompt": "draft", "temperature": 0},
                        "meta": {"keep": [None, False, 0]}}
    rows = {"rows": [{"ok": False, "id": 1}, {"ok": False, "id": 1},
                     {"ok": False, "id": 1}], "other": []}
    result = update.replace_value(rows, ["rows", 1, "ok"], True)
    assert result == {"rows": [{"ok": False, "id": 1}, {"ok": True, "id": 1},
                               {"ok": False, "id": 1}], "other": []}
    assert len(result["rows"]) == 3
    assert rows["rows"][1]["ok"] is False


@pytest.mark.parametrize("document,path,replacement,expected", [
    ({"x": None}, ["x"], False, {"x": False}),
    ({"x": 1}, ["x"], None, {"x": None}),
    ([1], [0], 0, [0]),
    ({"x": []}, ["x"], {}, {"x": {}}),
    ({"x": {}}, ["x"], [], {"x": []}),
    (None, [], "\U0001f680\r\n\x00e\u0301", "\U0001f680\r\n\x00e\u0301"),
    (False, [], {"all": []}, {"all": []}),
    (7, [], None, None),
    ("old", [], False, False),
    ({}, [], [], []),
    ([], [], {}, {}),
    ({"": {"a.b": {"a/b": {"__proto__": 1}}}}, ["", "a.b", "a/b", "__proto__"],
     {"$ref": "literal/data"}, {"": {"a.b": {"a/b": {"__proto__": {"$ref": "literal/data"}}}}}),
    ({"0": "old", "a": 1}, ["0"], 2, {"0": 2, "a": 1}),
    ({"\r\n\x00\u00e9": 0}, ["\r\n\x00\u00e9"], "", {"\r\n\x00\u00e9": ""}),
])
def test_literal_nested_and_root_values(document, path, replacement, expected):
    assert update.replace_value(document, path, replacement) == expected


def test_detachment_order_aliases_number_types_and_zero_signs():
    shared = {"numbers": [0, 0.0, -0.0, 5, 5.0]}
    document = {"z": shared, "a": {"x": 1, "y": 2}, "m": shared}
    path = ["a", "x"]
    replacement = {"nested": [shared]}
    result = update.replace_value(document, path, replacement)
    other = update.replace_value(document, path, replacement)
    assert list(result) == ["z", "a", "m"]
    assert list(result["a"]) == ["x", "y"]
    for numbers in (result["z"]["numbers"], result["m"]["numbers"],
                    result["a"]["x"]["nested"][0]["numbers"]):
        assert [type(x) for x in numbers] == [int, float, float, int, float]
        assert [math.copysign(1, x) for x in numbers[:3]] == [1, 1, -1]
    result["z"]["numbers"][2] = "changed"
    assert result["m"]["numbers"][2] == 0.0
    assert math.copysign(1, result["m"]["numbers"][2]) == -1
    shared["numbers"].append("later")
    path.clear()
    replacement["new"] = True
    result["a"]["x"]["nested"].clear()
    assert other == {"z": {"numbers": [0, 0.0, -0.0, 5, 5.0]},
                     "a": {"x": {"nested": [{"numbers": [0, 0.0, -0.0, 5, 5.0]}]}, "y": 2},
                     "m": {"numbers": [0, 0.0, -0.0, 5, 5.0]}}
    assert math.copysign(1, other["z"]["numbers"][2]) == -1


class String(str):
    pass


class Integer(int):
    pass


class Array(list):
    pass


class Object(dict):
    pass


class Number(float):
    pass


@pytest.mark.parametrize("path", [None, "a.b", ("a",), Array(["a"]), [True], [False],
                                  [-1], [1.0], [None], [{}], [[]], [String("a")], [Integer(0)]])
def test_malformed_paths_are_not_coerced(path):
    refuse({"a": [None]}, path, "private-payload", "invalid_command")


@pytest.mark.parametrize("document,path", [
    ({}, ["missing"]), ({"a": None}, ["a", "missing"]),
    ({"a": []}, ["a", 0]), ({"a": [{}]}, ["a", 0, "later"]),
    ({"a": [None]}, ["a", 1]), ({"a": [None]}, ["a", "0"]),
    ({"a": {"0": None}}, ["a", 0]), ([None], [1]), (None, ["x"]),
    (False, [0]), ({"a.b": None}, ["a", "b"]), ({"a/b": None}, ["a", "b"]),
    ({"x": {"$ref": "elsewhere"}}, ["x", "not-dereferenced"]),
])
def test_missing_and_wrong_container_traversals_fail(document, path):
    before = deepcopy(document)
    refuse(document, path, "private-payload", "invalid_selection")
    assert document == before


@pytest.mark.parametrize("invalid,code", [
    (float("nan"), "invalid_command"), (float("inf"), "invalid_command"),
    (float("-inf"), "invalid_command"), (b"bytes", "invalid_command"),
    ((1,), "invalid_command"), ({1: "key"}, "invalid_command"),
    (String("subclass"), "invalid_command"), (Integer(1), "invalid_command"),
    (Array(), "invalid_command"), (Object(), "invalid_command"),
    (Number(1.0), "invalid_command"), (object(), "invalid_command"),
    ({String("key"): 0}, "invalid_command"), ({"key": "\ud800"}, "invalid_utf8"),
    ({"\udfff": 0}, "invalid_utf8"), ("\ud800", "invalid_utf8"),
])
def test_entire_document_and_replacement_are_validated_even_when_discarded(invalid, code):
    refuse({"selected": 1, "unselected": invalid}, ["selected"], 2, code)
    refuse(invalid, [], None, code)
    refuse({"x": 0}, ["x"], invalid, code)


def test_cycles_in_either_operand_and_invalid_path_unicode_are_refused():
    cyclic = []
    cyclic.append(cyclic)
    refuse({"x": 0, "unselected": cyclic}, ["x"], 1, "invalid_command")
    refuse(cyclic, [], None, "invalid_command")
    refuse(None, [], cyclic, "invalid_command")
    cyclic_object = {}
    cyclic_object["self"] = cyclic_object
    refuse(cyclic_object, [], None, "invalid_command")
    refuse({"x": 0}, ["\ud800"], 1, "invalid_utf8")


def nested_array(levels):
    value = None
    for _ in range(levels):
        value = [value]
    return value


def test_exact_combined_byte_value_and_depth_budgets_and_one_over():
    # Derive the exact compact envelope overhead using the standard library.
    envelope = {"document": None, "path": [], "replacement": ""}
    overhead = len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode())
    replacement = "x" * (65536 - overhead)
    assert len(encode_json({**envelope, "replacement": replacement}, limits=LIMITS)) == 65536
    assert update.replace_value(None, [], replacement) == replacement
    refuse(None, [], replacement + "x", "size_limit")
    # root envelope + three keys + document list/children + path + replacement = n+7.
    document = [0] * (16384 - 7)
    assert update.replace_value(document, [], False) is False
    refuse(document + [0], [], False, "size_limit")
    assert update.replace_value(nested_array(15), [], None) is None
    refuse(nested_array(16), [], None, "size_limit")
    assert update.replace_value(None, [], nested_array(15)) == nested_array(15)
    refuse(None, [], nested_array(16), "size_limit")


def test_entire_request_combines_individually_valid_operand_budgets():
    document = {"x": "d" * 33000}
    replacement = "r" * 33000
    encode_json(document, limits=LIMITS)
    encode_json(replacement, limits=LIMITS)
    refuse(document, ["x"], replacement, "size_limit")
    refuse({"x": 0, "unused": "d" * 65536}, ["x"], 0, "size_limit")
    refuse("d" * 65536, [], None, "size_limit")


def test_selector_bounds_are_distinct_from_selection_and_wire_bounds():
    # A 32-segment path passes the selector bound, then fails on a missing key.
    refuse({}, [""] * 32, None, "invalid_selection")
    refuse({}, [""] * 33, None, "size_limit")
    refuse([], [(1 << 256) - 1], None, "invalid_selection")
    refuse([], [1 << 256], None, "size_limit")
    refuse(None, [], 10 ** 5000, "size_limit")
    refuse(None, [], 1 << (65536 * 4), "size_limit")


def test_separately_valid_replacement_cannot_overflow_assembled_depth():
    document = {"a": {"b": None}}
    replacement = nested_array(15)
    encode_json({"document": document, "path": ["a", "b"], "replacement": replacement}, limits=LIMITS)
    refuse(document, ["a", "b"], replacement, "size_limit")
    result = update.replace_value(document, ["a", "b"], nested_array(14))
    assert result == {"a": {"b": nested_array(14)}}
    assert document == {"a": {"b": None}}


def accepted(runtime, operation, args, identity=None):
    from uuid import uuid4
    receipt = runtime.invoke({"id": identity or uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


def database_rows(runtime):
    """Independently read every table/row, including source BLOBs and receipts."""
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        schema = database.execute("SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: (sql, sorted(database.execute(
            'SELECT * FROM "' + name.replace('"', '""') + '"').fetchall(), key=repr))
                for name, sql in schema}


def execution_rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute("SELECT id,body FROM objects WHERE kind='execution' ORDER BY id").fetchall()


def publish_code(runtime, root, path):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None
    data = path.read_bytes()
    file = accepted(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = accepted(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": data.decode("utf-8")}
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def put(runtime, body):
    ref = accepted(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def edit(runtime, root, edits):
    return accepted(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]


def add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def connect(source, target, port="input"):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def tagged(value):
    return {"kind": "json", "value": value}


def preview(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def saved_request(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def set_state(runtime, node, value):
    return accepted(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": value})


def authored_definitions(runtime, root, directory):
    """Ordinary state JSON producer and a source/value-connected real file sink."""
    producer = directory / "producer.py"
    producer.write_text('''from plaina.api import ApiError
def execute(context, inputs):
    observation = context.runtime.read({"kind": "state_current", "instance": context.instance})
    if "error" in observation:
        raise ApiError("invalid_state", "Producer state unavailable")
    return {"value": {"value": {"kind": "json", "value": observation["value"]["value"]["payload"]},
                      "sources": observation["sources"]}}
''', encoding="utf-8")
    code = publish_code(runtime, root, producer)
    code["entrypoint"] = "execute"
    body = update.update_definition(code)
    body["implementation"]["code"] = code
    body["ports"] = body["ports"][-2:]
    body["state"] = {"schema": {"type": "object", "required": ["payload"],
        "additionalProperties": False, "properties": {"payload": {}}}, "initial": {"payload": None}}
    producer_definition = put(runtime, body)
    path_schema = update.update_definition(code)["ports"][1]["type"]
    body["ports"][-1]["type"] = path_schema
    body["state"]["schema"]["properties"]["payload"] = path_schema["properties"]["value"]
    body["state"]["initial"] = {"payload": []}
    path_definition = put(runtime, body)
    sink = directory / "sink.py"
    sink.write_text('''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', encoding="utf-8")
    sink_code = publish_code(runtime, root, sink)
    sink_code["entrypoint"] = "execute"
    sink_body = library.node_definition(sink_code, "encode_json")
    sink_body["implementation"]["code"] = sink_code
    sink_body["ports"][0]["type"] = deepcopy(sink_body["ports"][-1]["type"])
    sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    return producer_definition, path_definition, put(runtime, sink_body)


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = accepted(runtime, "composition.create", {"name": "Revise request"})["refs"]["composition"]
        code = publish_code(runtime, root, Path(update.__file__))
        yield runtime, root, code


def test_declaration_is_detached_pure_and_construction_does_not_touch_storage(host, monkeypatch):
    runtime, _, code = host
    before = database_rows(runtime)
    activity = []
    for owner, name in ((runtime.sources, "read"), (runtime, "invoke"), (runtime, "evaluate")):
        function = getattr(owner, name)

        def observe(*args, _name=name, _function=function, **kwargs):
            activity.append(_name)
            return _function(*args, **kwargs)

        monkeypatch.setattr(owner, name, observe)
    original = deepcopy(code)
    body = update.update_definition(code)
    another = update.update_definition(code)
    assert database_rows(runtime) == before
    assert code == original
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert [(p["id"], p["direction"], p["cardinality"], p["mode"]) for p in body["ports"]] == [
        ("input", "in", "one", "value"), ("path", "in", "one", "value"),
        ("replacement", "in", "one", "value"), ("run", "in", "one", "action"),
        ("value", "out", "one", "value")]
    select = library.node_definition(code, "select")
    assert body["ports"][1]["type"] == select["ports"][1]["type"]
    for index in (0, 2, 4):
        assert body["ports"][index]["type"] == select["ports"][-1]["type"]
    assert body["ports"][3]["type"] == {"type": "null"}
    assert body["implementation"]["code"] == {**original, "entrypoint": "execute_update"}
    body["ports"][0]["type"]["properties"]["value"]["type"] = "null"
    body["implementation"]["code"]["source"]["object"] = "changed"
    code["source"]["object"] = "later"
    assert another["implementation"]["code"] == {**original, "entrypoint": "execute_update"}
    assert another["ports"][2]["type"] == select["ports"][-1]["type"]
    assert database_rows(runtime) == before
    assert activity == []


def assert_number_metadata(document):
    numbers = document["meta"]["numbers"]
    assert [type(number) for number in numbers] == [int, float, float]
    assert [math.copysign(1, number) for number in numbers] == [1, 1, -1]


def observe_updates(runtime, monkeypatch):
    """Transparent delegation counter: every real leaf/validator remains active."""
    original = runtime._leaf
    calls = []

    def load(code):
        function = original(code)
        if code["entrypoint"] != "execute_update":
            return function

        def execute(context, inputs):
            calls.append(context.execution)
            return function(context, inputs)
        return execute

    monkeypatch.setattr(runtime, "_leaf", load)
    return calls


def assert_inactive(runtime, before, sink, sink_bytes):
    after = database_rows(runtime)
    assert after["executions"] == before["executions"]
    assert after["pending_executions"] == before["pending_executions"]
    assert not execution_rows(runtime)
    assert sink.read_bytes() == sink_bytes
    return after


def test_editable_request_capture_revision_replay_and_real_reopen(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "sink.json"
    sink_bytes = b"existing scratch sink\r\n"
    sink.write_bytes(sink_bytes)
    original_document = {"request": {"prompt": "draft", "temperature": 0},
                         "meta": {"keep": [None, False, 0], "numbers": [0, 0.0, -0.0]}}
    expected = {"request": {"prompt": "Review release notes", "temperature": 0},
                "meta": {"keep": [None, False, 0], "numbers": [0, 0.0, -0.0]}}
    wire = '{"meta":{"keep":[null,false,0],"numbers":[0,0.0,-0.0]},"request":{"prompt":"Review release notes","temperature":0}}'
    with open_workspace(workspace) as runtime:
        before = database_rows(runtime)
        root = accepted(runtime, "composition.create", {"name": "Revise request"})["refs"]["composition"]
        codes = {name: publish_code(runtime, root, Path(module.__file__)) for name, module in (
            ("update", update), ("library", library), ("text", importlib.import_module("plaina.text")))}
        before = assert_inactive(runtime, before, sink, sink_bytes)
        body = update.update_definition(codes["update"])
        assert database_rows(runtime) == before
        definitions = {"update": put(runtime, body), "text": put(runtime, text_definition(codes["text"]))}
        for operation in ("decode_json", "select", "encode_json"):
            definitions[operation] = put(runtime, library.node_definition(codes["library"], operation))
        definitions["producer"], definitions["path"], definitions["sink"] = authored_definitions(runtime, root, tmp_path)
        before = assert_inactive(runtime, before, sink, sink_bytes)
        nodes = edit(runtime, root, [
            add("document", definitions["text"], state={"text": ' {\r\n"request":{"prompt":"draft","temperature":0},"meta":{"keep":[null,false,0],"numbers":[0,0.0,-0.0]}}\r\n'}),
            add("decode", definitions["decode_json"]),
            add("replacement", definitions["producer"], state={"payload": "Review release notes"}),
            add("path", definitions["path"], state={"payload": ["request", "prompt"]}),
            add("update", definitions["update"]),
            add("select", definitions["select"], {"path": tagged(["request", "prompt"])}),
            add("encode", definitions["encode_json"]),
            add("sink", definitions["sink"], {"sink": str(sink)})])
        before = assert_inactive(runtime, before, sink, sink_bytes)
        edit(runtime, root, [connect("document", "decode"), connect("decode", "update"),
            connect("replacement", "update", "replacement"), connect("path", "update", "path"),
            connect("update", "select"), connect("update", "encode"), connect("encode", "sink")])
        before = assert_inactive(runtime, before, sink, sink_bytes)
        calls = observe_updates(runtime, monkeypatch)

        def consumed(document, replacement):
            state = {key: runtime.inspect(nodes[key])["body"]["state_revision"]
                     for key in ("document", "path", "replacement")}
            return {
                "input": {"value": tagged(document), "sources": [
                    {"kind": "state", "ref": nodes["document"], "revision": state["document"]},
                    {"kind": "definition", **definitions["text"]},
                    {"kind": "definition", **definitions["decode_json"]}]},
                "path": {"value": tagged(["request", "prompt"]), "sources": [
                    {"kind": "state", "ref": nodes["path"], "revision": state["path"]},
                    {"kind": "definition", **definitions["path"]}]},
                "replacement": {"value": tagged(replacement), "sources": [
                    {"kind": "state", "ref": nodes["replacement"], "revision": state["replacement"]},
                    {"kind": "definition", **definitions["producer"]}]}}

        original_consumed = consumed(original_document, "Review release notes")
        ordered_sources = [source for key in ("input", "path", "replacement")
                           for source in original_consumed[key]["sources"]]
        expected_saved = {"value": tagged(expected), "sources": [
            *ordered_sources, {"kind": "definition", **definitions["update"]}]}
        for _ in range(2):
            assert preview(runtime, nodes["update"]) == expected_saved
            assert preview(runtime, nodes["select"])["value"] == tagged("Review release notes")
            assert preview(runtime, nodes["encode"])["value"] == {"kind": "text", "value": wire}
        assert preview(runtime, nodes["sink"])["error"]["code"] == "activation_required"
        assert database_rows(runtime) == before
        assert len(calls) == 6 and all(item is None for item in calls)
        capture_command = request(runtime, nodes["update"], "original-update")
        count = len(calls)
        receipt = runtime.invoke(capture_command)
        assert receipt["error"] is None
        assert len(calls) == count + 1
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded" and execution["error"] is None
        assert execution["target"] == {"node": nodes["update"], "port": "run"}
        assert execution["inputs"] == original_consumed
        assert execution["outputs"] == {"value": expected_saved}
        assert_number_metadata(execution["inputs"]["input"]["value"]["value"])
        assert_number_metadata(execution["outputs"]["value"]["value"]["value"])
        assert len(execution_rows(runtime)) == 1
        assert runtime.read(saved_request(receipt)) == expected_saved
        assert sink.read_bytes() == sink_bytes
        # Returned evidence is detached from persisted evidence and other reads.
        observed = runtime.read(saved_request(receipt))
        observed["value"]["value"]["meta"]["keep"].append("caller edit")
        observed["sources"].clear()
        assert runtime.read(saved_request(receipt)) == expected_saved

        before_edits = database_rows(runtime)
        original_execution_rows = execution_rows(runtime)
        set_state(runtime, nodes["document"], {"text": '{"request":{"prompt":"new draft","temperature":0.5},"meta":{"keep":[null,false,0],"numbers":[0,0.0,-0.0],"version":2}}'})
        set_state(runtime, nodes["replacement"], {"payload": "Check corrected request\r\n\u00e9\x00"})
        revised_document = {"request": {"prompt": "new draft", "temperature": 0.5},
                            "meta": {"keep": [None, False, 0], "numbers": [0, 0.0, -0.0], "version": 2}}
        revised_expected = {"request": {"prompt": "Check corrected request\r\n\u00e9\x00", "temperature": 0.5},
                            "meta": {"keep": [None, False, 0], "numbers": [0, 0.0, -0.0], "version": 2}}
        revised_wire = '{"meta":{"keep":[null,false,0],"numbers":[0,0.0,-0.0],"version":2},"request":{"prompt":"Check corrected request\\r\\n\u00e9\\u0000","temperature":0.5}}'
        after_edits = database_rows(runtime)
        assert after_edits["executions"] == before_edits["executions"]
        assert after_edits["pending_executions"] == before_edits["pending_executions"]
        assert execution_rows(runtime) == original_execution_rows
        assert sink.read_bytes() == sink_bytes
        assert preview(runtime, nodes["update"])["value"] == tagged(revised_expected)
        assert preview(runtime, nodes["select"])["value"] == tagged("Check corrected request\r\n\u00e9\x00")
        assert preview(runtime, nodes["encode"])["value"] == {"kind": "text", "value": revised_wire}
        assert database_rows(runtime) == after_edits
        second_command = request(runtime, nodes["update"], "revised-update")
        second_receipt = runtime.invoke(second_command)
        assert second_receipt["error"] is None
        second_execution = runtime.inspect(second_receipt["refs"]["execution"])["body"]
        assert second_execution["status"] == "succeeded"
        assert second_execution["inputs"] == consumed(revised_document, "Check corrected request\r\n\u00e9\x00")
        assert runtime.read(saved_request(second_receipt))["value"] == tagged(revised_expected)
        assert runtime.read(saved_request(receipt)) == expected_saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert len(execution_rows(runtime)) == 2
        assert sink.read_bytes() == sink_bytes
        for key, code in codes.items():
            source_observation = runtime.read({"kind": "capture", "capture": code["source"]})
            assert source_observation["sources"] == [{"kind": "capture", "ref": code["source"],
                "revision": code["sha256"], "sha256": code["sha256"], "encoding": "utf-8"}]
            assert runtime.inspect(code["source"])["revision"] == code["sha256"]
            assert source_observation["value"]["value"].encode("utf-8") == Path(
                {"update": update.__file__, "library": library.__file__,
                 "text": importlib.import_module("plaina.text").__file__}[key]).read_bytes()
        for name in ("update", "text", "decode_json", "select", "encode_json"):
            code = runtime.inspect(definitions[name]["ref"])["body"]["implementation"]["code"]
            assert code == {**codes["update" if name == "update" else "text" if name == "text" else "library"],
                            "entrypoint": "execute_update" if name == "update" else
                            "plaina.text:text" if name == "text" else "execute_" + name}
        before_close = database_rows(runtime)
    with open_workspace(workspace) as runtime:
        assert database_rows(runtime) == before_close
        calls = observe_updates(runtime, monkeypatch)
        assert runtime.read(saved_request(receipt)) == expected_saved
        assert_number_metadata(runtime.read(saved_request(receipt))["value"]["value"])
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.inspect(second_receipt["refs"]["execution"])["body"] == second_execution
        assert runtime.invoke(capture_command) == receipt
        assert runtime.invoke(second_command) == second_receipt
        assert calls == []
        assert database_rows(runtime) == before_close
        conflict = deepcopy(capture_command)
        conflict["args"]["inputs"] = {"replacement": tagged(False)}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert len(execution_rows(runtime)) == 2 and calls == []
        assert sink.read_bytes() == sink_bytes
        # Prove the connected sink can actually consume and write the current
        # complete request, only after a separate deliberate sink submission.
        sink_receipt = runtime.invoke(request(runtime, nodes["sink"], "explicit-sink"))
        assert sink_receipt["error"] is None
        assert runtime.inspect(sink_receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert sink.read_bytes() == sink_bytes + revised_wire.encode("utf-8")
        assert len(execution_rows(runtime)) == 3 and len(calls) == 1


@pytest.mark.parametrize("port,operand,submitted,error", [
    ("input", "missing", False, "missing_port"),
    ("path", "missing", False, "missing_port"),
    ("replacement", "missing", False, "missing_port"),
    ("input", {"kind": "text", "value": "private-payload"}, False, "invalid_result"),
    ("replacement", {"kind": "text", "value": "private-payload"}, False, "invalid_result"),
    ("path", {"kind": "text", "value": "private-payload"}, False, "invalid_result"),
    ("input", {"kind": "text", "value": "private-payload"}, True, "invalid_command"),
    ("replacement", {"kind": "text", "value": "private-payload"}, True, "invalid_command"),
    *[("path", tagged(path), submitted, "invalid_command" if submitted else "invalid_result")
      for path in ("a.b", {}, [True], [-1], [1.5], [None]) for submitted in (False, True)],
    ("path", tagged(["\ud800"]), True, "invalid_utf8"),
    ("input", tagged({"x": 1, "unused": float("inf")}), True, "invalid_command"),
    ("replacement", tagged("\udfff"), True, "invalid_utf8"),
])
def test_runtime_pre_admission_refusals_have_no_evaluation_or_occurrence(
        host, tmp_path, monkeypatch, port, operand, submitted, error):
    runtime, root, code = host
    target = put(runtime, update.update_definition(code))
    settings = {"input": tagged({"x": 1}), "path": tagged(["x"]), "replacement": tagged(None)}
    overrides = {}
    if operand == "missing":
        del settings[port]
    elif submitted:
        overrides[port] = operand
    else:
        settings[port] = operand
    node = edit(runtime, root, [add("update", target, settings)])["update"]
    before = database_rows(runtime)
    calls = observe_updates(runtime, monkeypatch)
    receipt = runtime.invoke(request(runtime, node, "pre-admission", overrides))
    assert receipt["disposition"] == "rejected"
    assert receipt["error"]["code"] == error
    assert receipt["refs"] == {}
    assert "private-payload" not in str(receipt)
    assert execution_rows(runtime) == [] and calls == []
    after = database_rows(runtime)
    # Refusals may retain their command/receipt, never execution or source data.
    assert {key: value for key, value in after.items() if key not in ("commands", "receipts")} == {
        key: value for key, value in before.items() if key not in ("commands", "receipts")}


@pytest.mark.parametrize("document,path,replacement,error", [
    ({"request": {}}, ["request", "private-payload"], "new", "invalid_selection"),
    ({"request": None}, ["request", "prompt"], "new", "invalid_selection"),
    ({"rows": [None]}, ["rows", 1], "new", "invalid_selection"),
    ({"rows": [None]}, ["rows", "0"], "new", "invalid_selection"),
    ({"x": 0, "unused": "v" * 65536}, ["x"], 1, "size_limit"),
    ("v" * 65536, [], None, "size_limit"),
    ({"a": {"b": None}}, ["a", "b"], nested_array(15), "size_limit"),
    ({}, [""] * 33, None, "size_limit"),
    ([], [1 << 256], None, "size_limit"),
    (nested_array(16), [], None, "size_limit"),
    ([0] * (16384 - 6), [], None, "size_limit"),
    ({"request": {"prompt": "draft"}}, [1.0], None, "invalid_command"),
], ids=["missing-later-key", "null-parent", "array-range", "array-string-selector",
        "unselected-byte-excess", "discarded-root-byte-excess", "assembled-depth-excess",
        "path-count-excess", "selector-bit-excess", "original-depth-excess",
        "original-value-excess", "integral-float-selector"])
def test_accepted_failure_is_retained_and_explicit_correction_recovers_after_reopen(
        tmp_path, monkeypatch, document, path, replacement, error):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "result.json"
    sink.write_bytes(b"preimage")
    with open_workspace(workspace) as runtime:
        root = accepted(runtime, "composition.create", {"name": "Correction"})["refs"]["composition"]
        code = publish_code(runtime, root, Path(update.__file__))
        target = put(runtime, update.update_definition(code))
        library_code = publish_code(runtime, root, Path(library.__file__))
        encoder = put(runtime, library.node_definition(library_code, "encode_json"))
        producer, path_producer, sink_definition = authored_definitions(runtime, root, tmp_path)
        nodes = edit(runtime, root, [
            add("document", producer, state={"payload": document}),
            add("replacement", producer, state={"payload": replacement}),
            add("path", path_producer, state={"payload": path}), add("update", target),
            add("encode", encoder), add("sink", sink_definition, {"sink": str(sink)}),
            connect("document", "update"), connect("replacement", "update", "replacement"),
            connect("path", "update", "path"), connect("update", "encode"), connect("encode", "sink")])
        calls = observe_updates(runtime, monkeypatch)
        before = database_rows(runtime)
        assert preview(runtime, nodes["update"])["error"] == {
            "code": error, "message": MESSAGES[error], "refs": [], "evidence": []}
        assert database_rows(runtime) == before and not execution_rows(runtime)
        failed_command = request(runtime, nodes["update"], "failed-update")
        receipt = runtime.invoke(failed_command)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": error, "message": MESSAGES[error], "refs": [], "evidence": []}
        assert "private-payload" not in str(failed["error"])
        for key, payload, node_key, definition in (
                ("input", document, "document", producer),
                ("path", path, "path", path_producer),
                ("replacement", replacement, "replacement", producer)):
            assert failed["inputs"][key] == {"value": tagged(payload), "sources": [
                {"kind": "state", "ref": nodes[node_key],
                 "revision": runtime.inspect(nodes[node_key])["body"]["state_revision"]},
                {"kind": "definition", **definition}]}
        assert runtime.read(saved_request(receipt))["error"]["code"] == "execution_unsuccessful"
        assert len(execution_rows(runtime)) == 1 and len(calls) == 2
        assert sink.read_bytes() == b"preimage"
        set_state(runtime, nodes["document"], {"payload": {
            "request": {"prompt": "corrected draft"}, "meta": {"ok": True}}})
        set_state(runtime, nodes["path"], {"payload": ["request", "prompt"]})
        set_state(runtime, nodes["replacement"], {"payload": "Recovered"})
        corrected_expected = {"request": {"prompt": "Recovered"}, "meta": {"ok": True}}
        after_edits = database_rows(runtime)
        assert preview(runtime, nodes["update"])["value"] == tagged(corrected_expected)
        assert preview(runtime, nodes["encode"])["value"] == {
            "kind": "text", "value": '{"meta":{"ok":true},"request":{"prompt":"Recovered"}}'}
        assert database_rows(runtime) == after_edits and len(execution_rows(runtime)) == 1
        # Replaying a failed accepted command does not retry it after correction.
        count = len(calls)
        assert runtime.invoke(failed_command) == receipt
        assert len(calls) == count
        corrected_command = request(runtime, nodes["update"], "corrected-update")
        corrected = runtime.invoke(corrected_command)
        assert corrected["error"] is None
        recovered = runtime.inspect(corrected["refs"]["execution"])["body"]
        assert recovered["status"] == "succeeded" and recovered["error"] is None
        assert runtime.read(saved_request(corrected))["value"] == tagged(corrected_expected)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert len(execution_rows(runtime)) == 2 and sink.read_bytes() == b"preimage"
        before_close = database_rows(runtime)
    with open_workspace(workspace) as runtime:
        calls = observe_updates(runtime, monkeypatch)
        assert database_rows(runtime) == before_close
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert runtime.inspect(corrected["refs"]["execution"])["body"] == recovered
        assert runtime.read(saved_request(receipt))["error"]["code"] == "execution_unsuccessful"
        assert runtime.read(saved_request(corrected))["value"] == tagged(corrected_expected)
        assert runtime.invoke(failed_command) == receipt
        assert runtime.invoke(corrected_command) == corrected
        assert calls == [] and database_rows(runtime) == before_close
        assert sink.read_bytes() == b"preimage"


@pytest.mark.parametrize("field,code", [("sha256", "integrity_error"),
                                        ("artifact_sha256", "invalid_version")])
def test_real_source_and_artifact_pins_refuse_publication_without_occurrences(host, field, code):
    runtime, _, captured = host
    body = update.update_definition(captured)
    body["implementation"]["code"][field] = "b" * 64
    before = database_rows(runtime)
    receipt = runtime.invoke({"id": "bad-pin", "op": "definition.put", "args": {"body": body}})
    assert receipt["error"]["code"] == code
    assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
    after = database_rows(runtime)
    assert {key: value for key, value in after.items() if key not in ("commands", "receipts")} == {
        key: value for key, value in before.items() if key not in ("commands", "receipts")}
    assert execution_rows(runtime) == []


def test_documented_examples_use_the_installed_candidate():
    guide = (ROOT / "docs/json-update.md").read_text(encoding="utf-8")
    blocks = guide.split("```python\n")[1:]
    assert len(blocks) == 2
    for block in blocks:
        exec(compile(block.split("```", 1)[0], "docs/json-update.md", "exec"), {})
