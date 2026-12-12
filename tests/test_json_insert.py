"""Literal insertion and isolated installed retained-node workflows."""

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
import plaina.json_insert as insert
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits, SerializationError, encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
MESSAGES = {
    "conflict": "JSON insertion requires an absent member",
    "invalid_command": "JSON insertion requires valid JSON operands, a literal path and key",
    "invalid_selection": "JSON insertion requires an existing object at the selected path",
    "invalid_utf8": "JSON insertion requires strict Unicode",
    "size_limit": "JSON insertion exceeds its resource limits",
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
    scratch = tmp_path_factory.mktemp("json-insert-wheel")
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
        for name in ("json_insert.py", "node_library.py", "text.py"):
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
            assert (Path(insert.__file__).parent / relative).read_bytes() == candidate_path.read_bytes()
            assert (target / "plaina" / relative).read_bytes() == candidate_path.read_bytes()
    environment = {**os.environ, "PYTHONPATH": str(target), "PYTHONDONTWRITEBYTECODE": "1"}
    probe = run_process(["-c", """
import json
from pathlib import Path
import plaina.json_insert as insert
from plaina.runtime import open_workspace
with open_workspace('probe-workspace') as runtime:
    print(json.dumps({'artifact': runtime.describe()['artifact_sha256'],
                      'module': str(Path(insert.__file__).resolve())}))
"""], scratch, environment)
    identity = json.loads(probe)
    assert identity["artifact"] == hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert Path(identity["module"]) == (target / "plaina/json_insert.py").resolve()
    with open_workspace(scratch / "outer-probe") as runtime:
        assert runtime.describe()["artifact_sha256"] is not None
    return {"wheel": wheel, "target": target, "artifact": identity["artifact"]}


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


def refuse(document, path, key, value, code):
    with pytest.raises(ApiError) as caught:
        insert.insert_member(document, path, key, value)
    assert caught.value.error == {"code": code, "message": MESSAGES[code],
                                  "refs": [], "evidence": []}


def test_nested_array_root_literal_keys_and_independent_results():
    document = {"request": {"prompt": "draft"}, "meta": {"keep": [None, False, 0]}}
    expected = {"request": {"prompt": "draft", "temperature": 0},
                "meta": {"keep": [None, False, 0]}}
    assert insert.insert_member(document, ["request"], "temperature", 0) == expected
    assert document == {"request": {"prompt": "draft"}, "meta": {"keep": [None, False, 0]}}
    assert insert.insert_member({"rows": [{}, {}]}, ["rows", 1], "x", False) == {
        "rows": [{}, {"x": False}]}
    assert insert.insert_member({}, [], "", None) == {"": None}
    for key in ("", "a.b", "a/b", "__proto__", "\r\n\x00é🚀"):
        assert insert.insert_member({key: {}}, [key], key, 0) == {key: {key: 0}}
    shared = {"numbers": [0, 0.0, -0.0, 5, 5.0]}
    document = {"z": shared, "a": {"first": 1}, "m": shared}
    path = ["a"]
    member = {"nested": shared}
    result = insert.insert_member(document, path, "last", member)
    other = insert.insert_member(document, path, "last", member)
    assert list(result) == ["z", "a", "m"] and list(result["a"]) == ["first", "last"]
    for numbers in (result["z"]["numbers"], result["m"]["numbers"],
                    result["a"]["last"]["nested"]["numbers"]):
        assert [type(x) for x in numbers] == [int, float, float, int, float]
        assert [math.copysign(1, x) for x in numbers[:3]] == [1, 1, -1]
    result["z"]["numbers"].clear()
    shared["numbers"].append("later")
    path.clear()
    member.clear()
    assert result["m"]["numbers"] == [0, 0.0, -0.0, 5, 5.0]
    assert other["a"]["last"]["nested"]["numbers"] == [0, 0.0, -0.0, 5, 5.0]


def test_conflicts_wrong_targets_and_missing_intermediates_never_mutate():
    for existing in (None, 0, False, {"nested": []}):
        document = {"x": existing}
        refuse(document, [], "x", existing, "conflict")
        assert document == {"x": existing}
    for document, path in (({}, ["absent"]), ({"x": None}, ["x"]),
                           ({"x": []}, ["x", 0]), ({"x": [{}]}, ["x", 1]),
                           ({"x": [{}]}, ["x", "0"]), ({"0": {}}, [0]),
                           ([], []), (None, []), ({"x": 1}, ["x", "missing"])):
        before = deepcopy(document)
        refuse(document, path, "private-request", 0, "invalid_selection")
        assert document == before


def test_strict_types_unicode_cycles_and_complete_validation_before_collision():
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
    for path in (None, (), "x", Array(), [True], [-1], [1.0], [None],
                 [{}], [[]], [String("x")], [Integer(0)]):
        refuse({}, path, "x", 0, "invalid_command")
    for key in (None, 0, False, String("x")):
        refuse({}, [], key, 0, "invalid_command")
    cycle = []
    cycle.append(cycle)
    for invalid in (float("nan"), float("inf"), float("-inf"), b"x", (1,),
                    {1: 0}, String("x"), Integer(1), Array(), Object(), Number(1),
                    object(), cycle, {String("x"): 0}):
        # Neither collision nor empty target can hide malformed operands.
        refuse({"x": None, "unused": invalid}, [], "x", 0, "invalid_command")
        refuse({}, [], "x", invalid, "invalid_command")
    for invalid in ("\ud800", {"\udfff": 0}):
        refuse({"x": None, "unused": invalid}, [], "x", 0, "invalid_utf8")
        refuse({}, [], "x", invalid, "invalid_utf8")
    refuse({}, ["\ud800"], "x", 0, "invalid_utf8")
    refuse({}, [], "\udfff", 0, "invalid_utf8")
    refuse({}, [""] * 32, "x", 0, "invalid_selection")
    refuse({}, [""] * 33, "x", 0, "size_limit")
    refuse([], [(1 << 256) - 1], "x", 0, "invalid_selection")
    refuse([], [1 << 256], "x", 0, "size_limit")
    refuse({}, [], "x", 10 ** 5000, "size_limit")
    refuse({}, [], "x", 1 << (65536 * 4), "size_limit")


def nested(levels):
    value = None
    for _ in range(levels):
        value = [value]
    return value


def test_exact_inclusive_request_budgets_and_assembled_tagged_depth():
    envelope = {"document": {}, "path": [], "key": "x", "value": ""}
    overhead = len(json.dumps(envelope, separators=(",", ":")).encode())
    value = "v" * (65536 - overhead)
    assert len(encode_json({**envelope, "value": value}, limits=LIMITS)) == 65536
    assert insert.insert_member({}, [], "x", value) == {"x": value}
    refuse({}, [], "x", value + "v", "size_limit")
    # Envelope + four key/value pairs, with member array children: n + 9.
    values = [0] * (16384 - 9)
    assert insert.insert_member({}, [], "x", values) == {"x": values}
    refuse({}, [], "x", values + [0], "size_limit")
    # The request permits 15 member containers under its envelope. Assembly
    # adds both the target object and tagged Value, allowing only 14 here.
    encode_json({**envelope, "value": nested(15)}, limits=LIMITS)
    result = insert.insert_member({}, [], "x", nested(14))
    assert result == {"x": nested(14)}
    encode_json(tagged(result), limits=LIMITS)
    refuse({}, [], "x", nested(15), "size_limit")
    refuse({}, [], "x", nested(16), "size_limit")
    # A deeper target uses additional levels at assembly, without mutating it.
    document = {"a": {}}
    assert insert.insert_member(document, ["a"], "x", nested(13)) == {"a": {"x": nested(13)}}
    refuse(document, ["a"], "x", nested(14), "size_limit")
    assert document == {"a": {}}
    # Output byte/value envelopes are smaller than the combined request.
    # Their exact boundary fixtures therefore must already be refused on input.
    output_overhead = len(json.dumps(tagged({"x": ""}), separators=(",", ":")).encode())
    for extra in (0, 1):
        value = "v" * (65536 - output_overhead + extra)
        assert len(json.dumps(tagged({"x": value}), separators=(",", ":")).encode()) == 65536 + extra
        output = tagged({"x": value})
        if extra == 0:
            assert len(encode_json(output, limits=LIMITS)) == 65536
        else:
            with pytest.raises(SerializationError, match="^byte_limit$"):
                encode_json(output, limits=LIMITS)
        refuse({}, [], "x", value, "size_limit")
        # tagged object + kind key/value + value key + target + member key/array = 7.
        values = [0] * (16384 - 7 + extra)
        if extra == 0:
            encode_json(tagged({"x": values}), limits=LIMITS)
        else:
            with pytest.raises(SerializationError, match="^value_limit$"):
                encode_json(tagged({"x": values}), limits=LIMITS)
        refuse({}, [], "x", values, "size_limit")
    refuse({"unused": "d" * 33000}, [], "x", "v" * 33000, "size_limit")


def publish_definitions(runtime, root, directory):
    import plaina.text as text
    codes = {name: publish_code(runtime, root, Path(module.__file__))
             for name, module in (("insert", insert), ("text", text), ("library", library))}
    definitions = {"insert": put(runtime, insert.insert_definition(codes["insert"])),
                   "text": put(runtime, text_definition(codes["text"]))}
    for operation in ("decode_json", "encode_json"):
        definitions[operation] = put(runtime, library.node_definition(codes["library"], operation))
    producer = directory / "producer.py"
    producer.write_text('''def execute(context, inputs):
    observed = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": observed["value"]["value"]["payload"]},
                      "sources": observed["sources"]}}
''', encoding="utf-8")
    code = publish_code(runtime, root, producer)
    body = insert.insert_definition(code)
    body["implementation"]["code"]["entrypoint"] = "execute"
    body["ports"] = body["ports"][-2:]
    body["state"] = {"schema": {"type": "object", "required": ["payload"],
        "additionalProperties": False, "properties": {"payload": {}}}, "initial": {"payload": None}}
    definitions["producer"] = put(runtime, body)
    sink = directory / "sink.py"
    sink.write_text('''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', encoding="utf-8")
    body = library.node_definition(publish_code(runtime, root, sink), "encode_json")
    body["implementation"]["code"]["entrypoint"] = "execute"
    body["ports"][0]["type"] = deepcopy(body["ports"][-1]["type"])
    body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    definitions["sink"] = put(runtime, body)
    return definitions, codes


def assert_no_new_occurrence(runtime, before, sink):
    after = database_rows(runtime)
    for table in ("executions", "pending_executions"):
        assert after[table] == before[table]
    assert not execution_rows(runtime)
    assert sink.read_bytes() == b"preimage"


def test_declaration_and_code_validation_are_detached_and_do_no_io(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = accepted(runtime, "composition.create", {"name": "Insert"})["refs"]["composition"]
        code = publish_code(runtime, root, Path(insert.__file__))
        before = database_rows(runtime)
        body = insert.insert_definition(code)
        another = insert.insert_definition(code)
        assert database_rows(runtime) == before
        assert body["defaults"] == {}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
            ("input", "in", "value", "one"), ("path", "in", "value", "one"),
            ("key", "in", "value", "one"), ("member", "in", "value", "one"),
            ("run", "in", "action", "one"), ("value", "out", "value", "one")]
        select = library.node_definition(code, "select")
        assert body["ports"][1]["type"] == select["ports"][1]["type"]
        assert body["ports"][2]["type"] == text_definition(code)["ports"][0]["type"]
        for index in (0, 3, 5):
            assert body["ports"][index]["type"] == select["ports"][-1]["type"]
        assert body["ports"][4]["type"] == {"type": "null"}
        assert body["implementation"]["code"] == {**code, "entrypoint": "execute_insert"}
        body["implementation"]["code"]["source"]["object"] = "changed"
        assert another["implementation"]["code"]["source"] == code["source"]
        for invalid in ({}, {**code, "extra": 1}, {**code, "entrypoint": ""}):
            with pytest.raises(ApiError) as caught:
                insert.insert_definition(invalid)
            assert caught.value.error["code"] == "invalid_declaration"
        assert database_rows(runtime) == before


def count_leaf_calls(runtime, monkeypatch):
    calls = []
    original = runtime._leaf
    def load(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(runtime, "_leaf", load)
    return calls


def test_installed_editable_graph_retains_exact_inputs_and_reopens(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "sink.json"
    sink.write_bytes(b"preimage")
    document = {"request": {"prompt": "draft"}, "meta": {"keep": [None, False, 0]}}
    expected = {"request": {"prompt": "draft", "temperature": 0}, "meta": {"keep": [None, False, 0]}}
    wire = '{"meta":{"keep":[null,false,0]},"request":{"prompt":"draft","temperature":0}}'
    with open_workspace(workspace) as runtime:
        before = database_rows(runtime)
        root = accepted(runtime, "composition.create", {"name": "Request"})["refs"]["composition"]
        definitions, codes = publish_definitions(runtime, root, tmp_path)
        nodes = edit(runtime, root, [
            add("document", definitions["text"], state={"text": json.dumps(document)}),
            add("key", definitions["text"], state={"text": "temperature"}),
            add("member", definitions["producer"], state={"payload": 0}),
            add("decode", definitions["decode_json"]),
            add("insert", definitions["insert"], {"path": tagged(["request"])}),
            add("encode", definitions["encode_json"]),
            add("sink", definitions["sink"], {"sink": str(sink)})])
        assert_no_new_occurrence(runtime, before, sink)
        edit(runtime, root, [connect("document", "decode"), connect("decode", "insert"),
            connect("key", "insert", "key"), connect("member", "insert", "member"),
            connect("insert", "encode"), connect("encode", "sink")])
        assert_no_new_occurrence(runtime, before, sink)
        before_preview = database_rows(runtime)
        assert preview(runtime, nodes["insert"])["value"] == tagged(expected)
        assert preview(runtime, nodes["encode"])["value"] == {"kind": "text", "value": wire}
        assert preview(runtime, nodes["sink"])["error"]["code"] == "activation_required"
        assert database_rows(runtime) == before_preview
        assert_no_new_occurrence(runtime, before, sink)

        def consumed(key, member, execution):
            def state_source(node):
                return {"kind": "state", "ref": nodes[node],
                        "revision": runtime.inspect(nodes[node])["body"]["state_revision"]}
            capture = execution["inputs"]["key"]["sources"][-1]["ref"]
            digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
            key_source = {"kind": "capture", "ref": capture, "revision": digest,
                          "sha256": digest, "encoding": "utf-8"}
            assert runtime.read({"kind": "capture", "capture": capture}) == {
                "value": {"kind": "text", "value": key}, "sources": [key_source]}
            return {
                "input": {"value": tagged(document), "sources": [state_source("document"),
                    {"kind": "definition", **definitions["text"]},
                    {"kind": "definition", **definitions["decode_json"]}]},
                "path": {"value": tagged(["request"]), "sources": []},
                "key": {"value": {"kind": "text", "value": key}, "sources": [state_source("key"),
                    {"kind": "definition", **definitions["text"]}, key_source]},
                "member": {"value": tagged(member), "sources": [state_source("member"),
                    {"kind": "definition", **definitions["producer"]}]}}
        command = request(runtime, nodes["insert"], "original")
        receipt = runtime.invoke(command)
        assert receipt["error"] is None
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        inputs = consumed("temperature", 0, execution)
        assert execution["status"] == "succeeded" and execution["error"] is None
        assert execution["definition"] == definitions["insert"]
        assert execution["inputs"] == inputs
        # The shared Text definition occurs once; both independent states and
        # the admission capture remain in the output's evidence.
        sources = [*inputs["input"]["sources"], inputs["key"]["sources"][0],
                   inputs["key"]["sources"][2], *inputs["member"]["sources"]]
        saved = {"value": tagged(expected), "sources": [*sources, {"kind": "definition", **definitions["insert"]}]}
        assert execution["outputs"] == {"value": saved}
        assert runtime.read(saved_request(receipt)) == saved
        assert len(execution_rows(runtime)) == 1 and sink.read_bytes() == b"preimage"
        for name, code in codes.items():
            retained = runtime.read({"kind": "capture", "capture": code["source"]})
            assert hashlib.sha256(retained["value"]["value"].encode()).hexdigest() == code["sha256"]
            definition_name = "decode_json" if name == "library" else name
            pinned = runtime.inspect(definitions[definition_name]["ref"])["body"]["implementation"]["code"]
            assert pinned["source"] == code["source"]
            assert pinned["artifact_sha256"] == runtime.describe()["artifact_sha256"]
        old_rows = execution_rows(runtime)
        set_state(runtime, nodes["key"], {"text": "optional"})
        set_state(runtime, nodes["member"], {"payload": {"enabled": False}})
        revised = {"request": {"prompt": "draft", "optional": {"enabled": False}},
                   "meta": {"keep": [None, False, 0]}}
        assert preview(runtime, nodes["insert"])["value"] == tagged(revised)
        assert execution_rows(runtime) == old_rows and sink.read_bytes() == b"preimage"
        second_command = request(runtime, nodes["insert"], "revised")
        second = runtime.invoke(second_command)
        second_execution = runtime.inspect(second["refs"]["execution"])["body"]
        assert second_execution["inputs"] == consumed("optional", {"enabled": False}, second_execution)
        assert second_execution["outputs"]["value"]["value"] == tagged(revised)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.read(saved_request(receipt)) == saved
        before_close = database_rows(runtime)
    with open_workspace(workspace) as runtime:
        assert database_rows(runtime) == before_close
        calls = count_leaf_calls(runtime, monkeypatch)
        assert runtime.read(saved_request(receipt)) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.inspect(second["refs"]["execution"])["body"] == second_execution
        assert runtime.invoke(command) == receipt and runtime.invoke(second_command) == second
        assert not calls and database_rows(runtime) == before_close
        assert preview(runtime, nodes["insert"])["value"] == tagged(revised)
        assert len(execution_rows(runtime)) == 2 and sink.read_bytes() == b"preimage"
        # Establish that the sink really writes, only on its own explicit run.
        sink_receipt = runtime.invoke(request(runtime, nodes["sink"], "sink"))
        assert runtime.inspect(sink_receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert sink.read_bytes() == b'preimage{"meta":{"keep":[null,false,0]},"request":{"optional":{"enabled":false},"prompt":"draft"}}'


@pytest.mark.parametrize("path,key,error", [(["request"], "prompt", "conflict"),
                                           (["request", "prompt"], "new", "invalid_selection")])
def test_failed_occurrence_reopen_explicit_correction_and_replay(tmp_path, monkeypatch, path, key, error):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = accepted(runtime, "composition.create", {"name": "Recovery"})["refs"]["composition"]
        code = publish_code(runtime, root, Path(insert.__file__))
        definition = put(runtime, insert.insert_definition(code))
        settings = {"input": tagged({"request": {"prompt": "private-request"}}),
                    "path": tagged(path), "key": {"kind": "text", "value": key}, "member": tagged(0)}
        node = edit(runtime, root, [add("insert", definition, settings)])["insert"]
        command = request(runtime, node, "failed")
        receipt = runtime.invoke(command)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": error, "message": MESSAGES[error], "refs": [], "evidence": []}
        assert "private-request" not in str(failed["error"])
        assert runtime.read(saved_request(receipt))["error"]["code"] == "execution_unsuccessful"
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        calls = count_leaf_calls(runtime, monkeypatch)
        assert runtime.invoke(command) == receipt and not calls
        corrected = request(runtime, node, "corrected", {"path": tagged(["request"]),
                            "key": {"kind": "text", "value": "temperature"}})
        success = runtime.invoke(corrected)
        assert success["error"] is None
        assert runtime.read(saved_request(success))["value"] == tagged({
            "request": {"prompt": "private-request", "temperature": 0}})
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert len(execution_rows(runtime)) == 2
    with open_workspace(workspace) as runtime:
        calls = count_leaf_calls(runtime, monkeypatch)
        assert runtime.invoke(corrected) == success and runtime.invoke(command) == receipt
        assert not calls and len(execution_rows(runtime)) == 2
        assert runtime.read(saved_request(receipt))["error"]["code"] == "execution_unsuccessful"


def test_malformed_pre_admission_envelopes_create_no_occurrence(tmp_path, monkeypatch):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = accepted(runtime, "composition.create", {"name": "Admission"})["refs"]["composition"]
        code = publish_code(runtime, root, Path(insert.__file__))
        definition = put(runtime, insert.insert_definition(code))
        settings = {"input": tagged({}), "path": tagged([]),
                    "key": {"kind": "text", "value": "x"}, "member": tagged(0)}
        node = edit(runtime, root, [add("insert", definition, settings)])["insert"]
        calls = count_leaf_calls(runtime, monkeypatch)
        for index, (port, value, code) in enumerate((
                ("key", tagged("private-request"), "invalid_command"),
                ("path", tagged([True]), "invalid_command"),
                ("input", {"kind": "text", "value": "private-request"}, "invalid_command"),
                ("member", tagged(float("inf")), "invalid_command"),
                ("key", {"kind": "text", "value": "\ud800"}, "invalid_utf8"))):
            receipt = runtime.invoke(request(runtime, node, "bad-" + str(index), {port: value}))
            assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == code
            assert receipt["refs"] == {} and "private-request" not in str(receipt)
        assert not calls and not execution_rows(runtime)


def test_documented_example_uses_installed_candidate():
    guide = (ROOT / "docs/json-insert.md").read_text(encoding="utf-8")
    blocks = guide.split("```python\n")[1:]
    assert len(blocks) == 1
    exec(compile(blocks[0].split("```", 1)[0], "docs/json-insert.md", "exec"), {})
