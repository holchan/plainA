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

from plaina import json_pick, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
DOCUMENT = '{"prompt":"Review notes","private":"omit","options":{"temperature":-0.0},"ready":false}'
OBJECT = {"prompt": "Review notes", "private": "omit",
          "options": {"temperature": -0.0}, "ready": False}
SELECTED = {"options": {"temperature": -0.0}, "prompt": "Review notes"}
ENCODED = '{"options":{"temperature":-0.0},"prompt":"Review notes"}'
MESSAGE = "Literal JSON field selection rejected the request"


def run_process(args, cwd, env=None):
    result = subprocess.run([str(arg) for arg in args], cwd=cwd, env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="session", autouse=True)
def installed_candidate(tmp_path_factory):
    """Build without mutating the checkout or installing into the shared cache."""
    scratch = tmp_path_factory.mktemp("pick-wheel")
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
from plaina import json_pick, node_library, text
from plaina.runtime import open_workspace
with open_workspace("probe-workspace") as runtime:
    print(json.dumps({"artifact": runtime.describe()["artifact_sha256"], "modules": {
        module.__name__: {"file": module.__file__,
            "sha256": hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()}
        for module in (json_pick, node_library, text)}}))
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
    assert not Path(json_pick.__file__).is_relative_to(ROOT / "src")
    for module in (json_pick, node_library, importlib.import_module("plaina.text")):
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
        captured, _, _ = publish_code(runtime, root, json_pick)
        yield runtime, root, captured


class ListSubclass(list):
    pass


class StringSubclass(str):
    pass


class DictSubclass(dict):
    pass


class IntSubclass(int):
    pass


@pytest.mark.parametrize("value,keys,expected", [
    (OBJECT, ["options", "prompt"], SELECTED),
    (OBJECT, [], {}), ({}, [], {}),
    ({"": None, "a.b": False, "a/b": 0, "__proto__": 1.0, "0": -0.0},
     ["0", "__proto__", "a/b", "a.b", ""],
     {"0": -0.0, "__proto__": 1.0, "a/b": 0, "a.b": False, "": None}),
    ({"é🚀": [None, False, 0, 1.0, -0.0]}, ["é🚀"],
     {"é🚀": [None, False, 0, 1.0, -0.0]}),
    ({"a.b": "literal", "a": {"b": "nested"}}, ["a.b"], {"a.b": "literal"}),
    ({"é": 1, "e\u0301": 2, "A": 3, "a": 4}, ["e\u0301", "a"], {"e\u0301": 2, "a": 4}),
    ({"ref": {"kind": "ref", "value": {"object": "absent", "$ref": "unresolved"}}},
     ["ref"], {"ref": {"kind": "ref", "value": {"object": "absent", "$ref": "unresolved"}}}),
    ({str(n): n for n in range(1024)}, [str(n) for n in range(1024)],
     dict(zip(map(str, range(1024)), range(1024)))),
])
def test_literal_field_set_order_types_signs_and_input_preservation(value, keys, expected):
    before = encode_json({"input": value, "keys": keys})
    result = json_pick.pick_fields(value, keys)
    assert encode_json(result) == encode_json(expected)
    assert list(result) == keys
    assert encode_json({"input": value, "keys": keys}) == before
    result["injected"] = True
    assert encode_json({"input": value, "keys": keys}) == before


def assert_scalar_types(value):
    assert value["null"] is None
    assert value["false"] is False
    assert type(value["zero"]) is int and value["zero"] == 0
    assert type(value["one"]) is float and value["one"] == 1.0
    assert type(value["negative"]) is float and value["negative"] == 0
    assert math.copysign(1, value["negative"]) == -1


def test_independent_scalar_oracles_and_nested_alias_detachment():
    shared = {"items": [None, {"n": -0.0}]}
    value = {"null": None, "false": False, "zero": 0, "one": 1.0, "negative": -0.0,
             "first": shared, "second": shared}
    keys = ["negative", "one", "zero", "false", "null", "first", "second"]
    result = json_pick.pick_fields(value, keys)
    assert_scalar_types(result)
    result["first"]["items"][1]["n"] = 7
    assert result["second"] == {"items": [None, {"n": -0.0}]}
    assert shared == {"items": [None, {"n": -0.0}]}
    shared["items"].append("changed input")
    assert result["second"] == {"items": [None, {"n": -0.0}]}
    assert keys == ["negative", "one", "zero", "false", "null", "first", "second"]


@pytest.mark.parametrize("value,keys,code", [
    (None, [], "invalid_command"), ([], [], "invalid_command"),
    (DictSubclass(), [], "invalid_command"), ({}, (), "invalid_command"),
    ({}, ListSubclass(), "invalid_command"), ({}, None, "invalid_command"),
    ({}, [0], "invalid_command"), ({}, [False], "invalid_command"),
    ({}, [1.0], "invalid_command"), ({}, [None], "invalid_command"),
    ({}, [["a"]], "invalid_command"), ({}, [StringSubclass("a")], "invalid_command"),
    ({1: "invalid"}, [], "invalid_command"),
    ({"a": None}, ["a", "a"], "invalid_selection"),
    ({"a": None}, ["a", "later-missing"], "invalid_selection"),
    ({}, ["missing"], "invalid_selection"), ({"a": {"b": 1}}, ["a.b"], "invalid_selection"),
    ({"0": 1}, ["00"], "invalid_selection"),
    ({"a": 1, "later": float("nan")}, ["a"], "invalid_command"),
    ({"a": 1, "later": float("inf")}, [], "invalid_command"),
    ({"a": 1, "later": Decimal("1")}, ["a"], "invalid_command"),
    ({"a": 1, "later": set()}, ["a"], "invalid_command"),
    ({"a": 1, "later": DictSubclass()}, ["a"], "invalid_command"),
    ({"a": 1, "later": IntSubclass(1)}, ["a"], "invalid_command"),
    ({"a": 1, "later": (1,)}, [], "invalid_command"),
    ({"a": 1, "later": "\ud800"}, ["a"], "invalid_utf8"),
    ({"a": 1, "\udfff": "unused"}, [], "invalid_utf8"),
    ({}, ["\ud800"], "invalid_utf8"),
    ({"a": 1, "later": "\udfff"}, ["missing"], "invalid_utf8"),
    ({"a": 1, "later": "\udfff"}, ["a", "a"], "invalid_utf8"),
    ({"a": 1}, ["a"] * 1025, "size_limit"),
    pytest.param({"unused": 10**5000}, [], "size_limit", id="integer-conversion-limit"),
])
def test_complete_request_refusals_are_payload_free(value, keys, code):
    with pytest.raises(ApiError) as failure:
        json_pick.pick_fields(value, keys)
    assert failure.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def test_cycles_and_exact_combined_value_depth_byte_and_output_limits():
    cycle = {}
    cycle["cycle"] = cycle
    with pytest.raises(ApiError) as failure:
        json_pick.pick_fields({"a": 1, "unused": cycle}, [])
    assert failure.value.error["code"] == "invalid_command"
    # Seven value occurrences outside the unselected list's members.
    assert json_pick.pick_fields({"a": [0] * 16377}, []) == {}
    with pytest.raises(ApiError) as failure:
        json_pick.pick_fields({"a": [0] * 16378}, [])
    assert failure.value.error["code"] == "size_limit"
    nested = 0
    for _ in range(14):
        nested = [nested]
    assert json_pick.pick_fields({"a": nested}, ["a"]) == {"a": nested}
    with pytest.raises(ApiError) as failure:
        json_pick.pick_fields({"a": [nested]}, [])
    assert failure.value.error["code"] == "size_limit"
    # UTF-8 wire size includes both operands, wrapper fields and punctuation.
    base = len(b'{"input":{"a":""},"keys":[]}')
    exact = "é" * ((65536 - base) // 2) + "x" * ((65536 - base) % 2)
    assert json_pick.pick_fields({"a": exact}, []) == {}
    with pytest.raises(ApiError) as failure:
        json_pick.pick_fields({"a": exact + "x"}, [])
    assert failure.value.error["code"] == "size_limit"
    # A short selected name makes the tagged result larger than the request.
    output_base = len(b'{"kind":"json","value":{"":""}}')
    exact = "x" * (65536 - output_base)
    assert json_pick.pick_fields({"": exact}, [""]) == {"": exact}
    assert len(encode_json({"input": {"": exact + "x"}, "keys": [""]})) <= 65536
    with pytest.raises(ApiError) as failure:
        json_pick.pick_fields({"": exact + "x"}, [""])
    assert failure.value.error["code"] == "size_limit"
    # Individually small operands exceed the combined budget (repeated long key).
    key = "x" * 32768
    assert len(encode_json({key: None})) < 65536
    assert len(encode_json([key])) < 65536
    with pytest.raises(ApiError) as failure:
        json_pick.pick_fields({key: None}, [key])
    assert failure.value.error["code"] == "size_limit"


def test_declaration_is_detached_generic_required_and_has_no_effects(host):
    runtime, _, captured = host
    before = database_image(runtime)
    original = deepcopy(captured)
    body = json_pick.pick_definition(captured)
    schema = node_library.node_definition(captured, "encode_json")["ports"][0]["type"]
    assert body["ports"] == [
        *[{"id": name, "direction": "in", "mode": "value", "type": schema,
           "cardinality": "one"} for name in ("input", "keys")],
        {"id": "run", "direction": "in", "mode": "action", "type": {"type": "null"}, "cardinality": "one"},
        {"id": "value", "direction": "out", "mode": "value", "type": schema, "cardinality": "one"}]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**original, "entrypoint": "execute_pick"}}
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "text"
    assert captured == original
    assert json_pick.pick_definition(captured)["ports"][0]["type"] == schema
    assert database_image(runtime) == before




def set_text(runtime, node, document):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": document}})


def assert_source_bytes(runtime, records):
    for code, file, data in records.values():
        metadata = runtime.inspect(file)["body"]
        current_path = runtime.workspace.path / ".plaina" / "files" / metadata["path"]
        assert current_path.read_bytes() == data
        retained = runtime.read({"kind": "capture", "capture": code["source"]})
        assert retained["value"] == {"kind": "text", "value": data.decode("utf-8")}
        assert hashlib.sha256(retained["value"]["value"].encode("utf-8")).hexdigest() == code["sha256"]
        assert retained["sources"][0]["revision"] == runtime.inspect(code["source"])["revision"]


def build_workflow(runtime, root, sink_path):
    records = {name: publish_code(runtime, root, module) for name, module in (
        ("pick", json_pick), ("library", node_library),
        ("text", importlib.import_module("plaina.text")))}
    definitions = {
        "text": put(runtime, text_definition(records["text"][0])),
        "pick": put(runtime, json_pick.pick_definition(records["pick"][0])),
        **{name: put(runtime, node_library.node_definition(records["library"][0], operation))
           for name, operation in (("decode", "decode_json"), ("select", "select"), ("encode", "encode_json"))},
    }
    producer_code, producer_file, producer_data = publish_code(runtime, root,
        name="keys.py", content=b'''
def execute(context, inputs):
    observation = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": observation["value"]["value"]["keys"]},
                      "sources": observation["sources"]}}
''')
    producer = json_pick.pick_definition(producer_code)
    producer["ports"] = producer["ports"][2:]
    producer["state"] = {"schema": {"type": "object", "required": ["keys"],
        "additionalProperties": False, "properties": {"keys": {}}}, "initial": {"keys": []}}
    producer["implementation"]["code"]["entrypoint"] = "execute"
    definitions["keys"] = put(runtime, producer)
    records["keys"] = producer_code, producer_file, producer_data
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
        add("decode", definitions["decode"]), add("pick", definitions["pick"]),
        add("keys", definitions["keys"], state={"keys": ["options", "prompt"]}),
        add("select", definitions["select"], {"path": tagged(["prompt"])}),
        add("encode", definitions["encode"]),
        add("sink", definitions["sink"], {"sink": str(sink_path)}),
        wire("text", "decode"), wire("decode", "pick"), wire("keys", "pick", "keys"),
        wire("pick", "select"), wire("pick", "encode"), wire("encode", "sink")])
    return refs, definitions, records


def set_keys(runtime, node, keys):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"keys": keys}})


def definition_source(definitions, name):
    return {"kind": "definition", **definitions[name]}


def state_source(runtime, node):
    return {"kind": "state", "ref": node,
            "revision": runtime.inspect(node)["body"]["state_revision"]}


def test_editable_dynamic_field_set_retains_exact_evidence_and_inactive_consumers(tmp_path, monkeypatch):
    workspace, sink_path = tmp_path / "workspace", tmp_path / "sink.json"
    sink_path.write_bytes(b"scratch-preimage\n")
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
            "retained_bytes": 1048576, "deadline_ms": 30000}
        root = command(runtime, "composition.create", {"name": "Request fields"})["refs"]["composition"]
        original = immutable_preimage(runtime)
        refs, definitions, records = build_workflow(runtime, root, sink_path)
        preserve_preimage(runtime, original)
        assert execution_count(runtime) == 0
        assert_source_bytes(runtime, records)
        text_source, keys_source = state_source(runtime, refs["text"]), state_source(runtime, refs["keys"])
        input_sources = [text_source, definition_source(definitions, "text"), definition_source(definitions, "decode")]
        key_sources = [keys_source, definition_source(definitions, "keys")]
        expected = {"value": tagged(SELECTED),
                    "sources": input_sources + key_sources + [definition_source(definitions, "pick")]}
        before = database_image(runtime)
        for _ in range(2):
            assert runtime.evaluate({"node": refs["pick"], "port": "value"}) == expected
            assert runtime.evaluate({"node": refs["select"], "port": "value"})["value"] == tagged("Review notes")
            assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
                "kind": "text", "value": ENCODED}
        assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert database_image(runtime) == before
        assert sink_path.read_bytes() == b"scratch-preimage\n"
        args = submit_args(runtime, refs["pick"])
        receipt = command(runtime, "execution.submit", args, "original-pick")
        request = output_request(receipt)
        saved = runtime.read(request)
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["dispatch"] == "not_dispatched"
        assert execution["definition"] == definitions["pick"]
        assert execution["inputs"] == {
            "input": {"value": tagged(OBJECT), "sources": input_sources},
            "keys": {"value": tagged(["options", "prompt"]), "sources": key_sources}}
        assert math.copysign(1, execution["inputs"]["input"]["value"]["value"]["options"]["temperature"]) == -1
        assert execution["outputs"] == {"value": saved}
        assert saved == expected
        assert math.copysign(1, saved["value"]["value"]["options"]["temperature"]) == -1
        assert execution_count(runtime) == 1
        for name, definition in definitions.items():
            record = runtime.inspect(definition["ref"])
            assert record["revision"] == definition["revision"]
            source_name = "library" if name in ("decode", "encode", "select") else name
            code = record["body"]["implementation"]["code"]
            assert code["source"] == records[source_name][0]["source"]
            assert code["sha256"] == hashlib.sha256(records[source_name][2]).hexdigest()
        original_rows = immutable_preimage(runtime)
        set_keys(runtime, refs["keys"], ["ready", "prompt"])
        edited = database_image(runtime)
        dynamic = runtime.evaluate({"node": refs["pick"], "port": "value"})
        assert dynamic["value"] == tagged({"ready": False, "prompt": "Review notes"})
        assert dynamic["sources"] == input_sources + [state_source(runtime, refs["keys"]),
            definition_source(definitions, "keys"), definition_source(definitions, "pick")]
        assert database_image(runtime) == edited
        assert execution_count(runtime) == 1
        second = command(runtime, "execution.submit", args, "dynamic-pick")
        assert runtime.read(output_request(second)) == dynamic
        assert execution_count(runtime) == 2
        set_text(runtime, refs["text"], '{"prompt":"Revised notes","private":"omit again","ready":true}')
        edited = database_image(runtime)
        fresh = runtime.evaluate({"node": refs["pick"], "port": "value"})
        assert fresh["value"] == tagged({"ready": True, "prompt": "Revised notes"})
        assert fresh["sources"][0] == state_source(runtime, refs["text"])
        assert fresh["sources"][0] != text_source
        assert database_image(runtime) == edited
        third = command(runtime, "execution.submit", args, "revised-pick")
        assert runtime.read(output_request(third)) == fresh
        assert execution_count(runtime) == 3
        assert runtime.read(request) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        preserve_preimage(runtime, original_rows)
        assert_source_bytes(runtime, records)
        assert sink_path.read_bytes() == b"scratch-preimage\n"
        # Mutation of observations never changes retained nested values.
        copy = runtime.read(request)
        copy["value"]["value"]["options"]["temperature"] = 99
        assert runtime.read(request) == saved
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
            assert runtime.read(output_request(second)) == dynamic
            assert runtime.read(output_request(third)) == fresh
            assert command(runtime, "execution.submit", args, "original-pick") == receipt
        conflict = runtime.invoke({"id": "original-pick", "op": "execution.submit",
            "args": {**args, "inputs": {"keys": tagged(["private"])}}})
        assert conflict["error"]["code"] == "command_conflict"
        assert calls == []
        assert database_image(runtime) == before
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert execution_count(runtime) == 3
        assert sink_path.read_bytes() == b"scratch-preimage\n"
        assert_source_bytes(runtime, records)
        assert runtime.evaluate({"node": refs["select"], "port": "value"})["value"] == tagged("Revised notes")
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '{"prompt":"Revised notes","ready":true}'}
        assert "leaf" in calls
        assert execution_count(runtime) == 3
        assert sink_path.read_bytes() == b"scratch-preimage\n"
        # Establish that this is a real connected sink, capable of an effect.
        command(runtime, "execution.submit", submit_args(runtime, refs["sink"]), "explicit-sink")
        assert sink_path.read_bytes() == b'scratch-preimage\n{"prompt":"Revised notes","ready":true}'
        assert execution_count(runtime) == 4


@pytest.mark.parametrize("inputs,code", [
    ({}, "missing_port"), ({"input": tagged({})}, "missing_port"),
    ({"keys": tagged([])}, "missing_port"),
    ({"input": {"kind": "text", "value": "{}"}, "keys": tagged([])}, "invalid_command"),
    ({"input": tagged({}), "keys": {"kind": "text", "value": "[]"}}, "invalid_command"),
    ({"input": {"value": {}}, "keys": tagged([])}, "invalid_command"),
])
def test_missing_wrong_and_absent_tags_are_refused_before_admission(host, inputs, code):
    runtime, root, captured = host
    definition = put(runtime, json_pick.pick_definition(captured))
    node = edit(runtime, root, [add("pick", definition)])["pick"]
    before = immutable_preimage(runtime)
    receipt = runtime.invoke({"id": "refused", "op": "execution.submit",
                              "args": submit_args(runtime, node, inputs)})
    assert receipt["disposition"] == "rejected"
    assert receipt["error"]["code"] == code
    assert receipt["refs"] == {}
    assert execution_count(runtime) == 0
    preserve_preimage(runtime, before)


@pytest.mark.parametrize("value,keys,code", [
    ([], [], "invalid_command"), ({}, "prompt", "invalid_command"),
    ({}, [True], "invalid_command"),
    ({"prompt": None}, ["prompt", "later-missing"], "invalid_selection"),
    ({"prompt": None}, ["prompt", "prompt"], "invalid_selection"),
    ({"prompt": 1, "unused": "x" * 65536}, ["prompt"], "size_limit"),
    ({"prompt": 1}, ["prompt"] * 1025, "size_limit"),
    ({"unused": [0] * 16378}, [], "size_limit"),
    ({"unused": [[[[[[[[[[[[[[[0]]]]]]]]]]]]]]]}, [], "size_limit"),
    # Request fits; complete tagged result is one byte too large.
    ({"": "x" * (65537 - len(b'{"kind":"json","value":{"":""}}'))}, [""], "size_limit"),
])
def test_admissible_leaf_failures_retain_no_partial_output_and_correct_with_fresh_id(host, value, keys, code):
    runtime, root, captured = host
    definition = put(runtime, json_pick.pick_definition(captured))
    node = edit(runtime, root, [add("pick", definition)])["pick"]
    inputs = {"input": tagged(value), "keys": tagged(keys)}
    receipt = command(runtime, "execution.submit", submit_args(runtime, node, inputs), "failed-pick")
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"] == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}
    assert failed["inputs"] == {name: {"value": data, "sources": []} for name, data in inputs.items()}
    assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
    corrected = {"input": tagged(OBJECT), "keys": tagged(["options", "prompt"])}
    recovered = command(runtime, "execution.submit", submit_args(runtime, node, corrected), "corrected-pick")
    assert runtime.read(output_request(recovered))["value"] == tagged(SELECTED)
    assert execution_count(runtime) == 2
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert reopened.read(output_request(recovered))["value"] == tagged(SELECTED)


def test_dynamic_producer_correction_preserves_failure_evidence_across_reopen(tmp_path):
    workspace, sink_path = tmp_path / "workspace", tmp_path / "sink"
    with open_workspace(workspace) as runtime:
        root = command(runtime, "composition.create", {"name": "Correct selected fields"})["refs"]["composition"]
        refs, _, _ = build_workflow(runtime, root, sink_path)
        set_keys(runtime, refs["keys"], ["prompt", "absent"])
        args = submit_args(runtime, refs["pick"])
        receipt = command(runtime, "execution.submit", args, "missing-later-field")
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == "invalid_selection"
        assert failed["inputs"]["keys"]["value"] == tagged(["prompt", "absent"])
        set_text(runtime, refs["text"], '{"prompt":"Corrected","absent":null}')
        recovered = command(runtime, "execution.submit", args, "corrected-producer")
        assert runtime.read(output_request(recovered))["value"] == tagged({"prompt": "Corrected", "absent": None})
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert command(runtime, "execution.submit", args, "missing-later-field") == receipt
        assert execution_count(runtime) == 2
        assert not sink_path.exists()


def test_retained_scalars_literal_names_and_nested_output_detachment(host):
    runtime, root, captured = host
    definition = put(runtime, json_pick.pick_definition(captured))
    node = edit(runtime, root, [add("pick", definition)])["pick"]
    value = {"null": None, "false": False, "zero": 0, "one": 1.0, "negative": -0.0,
             "": [None], "a.b": "literal", "a/b": {"nested": [1]}, "__proto__": {}, "0": 2}
    inputs = {"input": tagged(value), "keys": tagged([
        "negative", "null", "false", "zero", "one", "", "a.b", "a/b", "__proto__", "0"])}
    receipt = command(runtime, "execution.submit", submit_args(runtime, node, inputs))
    request = output_request(receipt)
    result = runtime.read(request)
    assert result["value"] == tagged({"null": None, "false": False, "zero": 0, "one": 1.0,
        "negative": -0.0, "": [None], "a.b": "literal", "a/b": {"nested": [1]}, "__proto__": {}, "0": 2})
    assert_scalar_types(result["value"]["value"])
    result["value"]["value"]["a/b"]["nested"].append(2)
    assert runtime.read(request)["value"]["value"]["a/b"] == {"nested": [1]}
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded"
    assert_scalar_types(execution["inputs"]["input"]["value"]["value"])
    assert execution["inputs"]["keys"]["value"] == inputs["keys"]
    assert execution_count(runtime) == 1


@pytest.mark.parametrize("field,code", [("sha256", "integrity_error"),
                                        ("artifact_sha256", "invalid_version")])
def test_real_source_digest_and_installed_artifact_refusals(host, field, code):
    runtime, _, captured = host
    body = json_pick.pick_definition(captured)
    body["implementation"]["code"][field] = "b" * 64
    receipt = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": {"body": body}})
    assert receipt["disposition"] == "rejected"
    assert receipt["error"]["code"] == code
    assert execution_count(runtime) == 0
