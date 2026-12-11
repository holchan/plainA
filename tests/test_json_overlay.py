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

from plaina import json_overlay, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
BASE = {"prompt": "draft", "options": {"temperature": 0.2, "seed": 7}, "keep": False}
OVERRIDES = {"prompt": "Review notes", "options": {"temperature": 0}, "extra": None}
RESULT = {"prompt": "Review notes", "options": {"temperature": 0}, "keep": False, "extra": None}
BASE_TEXT = '{"prompt":"draft","options":{"temperature":0.2,"seed":7},"keep":false}'
OVERRIDE_TEXT = '{"prompt":"Review notes","options":{"temperature":0},"extra":null}'
ENCODED = '{"extra":null,"keep":false,"options":{"temperature":0},"prompt":"Review notes"}'
MESSAGE = "JSON object overlay rejected the request"


def run_process(args, cwd, env=None):
    result = subprocess.run([str(arg) for arg in args], cwd=cwd, env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="session", autouse=True)
def installed_candidate(tmp_path_factory):
    """Build without mutating the checkout or installing into the shared cache."""
    scratch = tmp_path_factory.mktemp("overlay-wheel")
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
from plaina import json_overlay, node_library, text
from plaina.runtime import open_workspace
with open_workspace("probe-workspace") as runtime:
    print(json.dumps({"artifact": runtime.describe()["artifact_sha256"], "modules": {
        module.__name__: {"file": module.__file__,
            "sha256": hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()}
        for module in (json_overlay, node_library, text)}}))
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
    assert not Path(json_overlay.__file__).is_relative_to(ROOT / "src")
    for module in (json_overlay, node_library, importlib.import_module("plaina.text")):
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


def wire(source, target, port="input", order=0):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": order, "read": "current"}}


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
        root = command(runtime, "composition.create", {"name": "Supplied request"})["refs"]["composition"]
        captured, _, _ = publish_code(runtime, root, json_overlay)
        yield runtime, root, captured


class DictSubclass(dict):
    pass


class ListSubclass(list):
    pass


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


@pytest.mark.parametrize("base,overrides,expected", [
    (BASE, OVERRIDES, RESULT),
    ({"a": 1}, {"b": 2}, {"a": 1, "b": 2}),
    ({"a": 1, "b": 2}, {"a": False, "b": None}, {"a": False, "b": None}),
    ({"a": None}, {}, {"a": None}),
    ({}, {}, {}), ({}, {"a": []}, {"a": []}), ({"a": {}}, {}, {"a": {}}),
    ({"x": [1, 1, None]}, {"x": {"y": False}}, {"x": {"y": False}}),
    ({"x": {"y": False}}, {"x": [1, 1, None]}, {"x": [1, 1, None]}),
    ({"x": [1, 1, {"a": [None, False]}]}, {}, {"x": [1, 1, {"a": [None, False]}]}),
    ({"": "old", "a.b": 1, "a/b": 2, "__proto__": {}, "caf\u00e9": 3},
     {"": "\r\n\x00\u00e9\U0001f680", "a.b": None, "__proto__": [False], "cafe\u0301": 4},
     {"": "\r\n\x00\u00e9\U0001f680", "a.b": None, "a/b": 2, "__proto__": [False],
      "caf\u00e9": 3, "cafe\u0301": 4}),
    ({"ref": {"kind": "ref", "value": {"object": "absent"}}, "$ref": "missing"}, {},
     {"ref": {"kind": "ref", "value": {"object": "absent"}}, "$ref": "missing"}),
    ({"integer": 9007199254740993, "float": 1.0, "negative": -0.0, "positive": 0.0},
     {"integer": 9007199254740995, "other": 1},
     {"integer": 9007199254740995, "float": 1.0, "negative": -0.0, "positive": 0.0, "other": 1}),
])
def test_literal_shallow_results_and_unchanged_inputs(base, overrides, expected):
    before = encode_json({"base": base, "overrides": overrides})
    result = json_overlay.overlay_objects(base, overrides)
    assert result == expected
    assert json.dumps(result, sort_keys=True) == json.dumps(expected, sort_keys=True)
    assert encode_json({"base": base, "overrides": overrides}) == before
    if "integer" in result:
        assert type(result["integer"]) is int
        assert type(result["float"]) is float
        assert type(result["other"]) is int
        assert type(result["negative"]) is type(result["positive"]) is float
        assert math.copysign(1, result["negative"]) == -1
        assert math.copysign(1, result["positive"]) == 1


def test_nested_mutation_never_aliases_inputs_or_earlier_results():
    base = {"keep": [{"a": [1]}], "replace": {"old": [2]}}
    overrides = {"replace": {"new": [3]}}
    first = json_overlay.overlay_objects(base, overrides)
    second = json_overlay.overlay_objects(base, overrides)
    base["keep"][0]["a"].append(9)
    overrides["replace"]["new"].append(8)
    assert first == {"keep": [{"a": [1]}], "replace": {"new": [3]}}
    first["keep"][0]["a"].append(7)
    first["replace"]["new"].append(6)
    assert second == {"keep": [{"a": [1]}], "replace": {"new": [3]}}
    assert base == {"keep": [{"a": [1, 9]}], "replace": {"old": [2]}}
    assert overrides == {"replace": {"new": [3, 8]}}


@pytest.mark.parametrize("bad,code", [
    (DictSubclass(), "invalid_command"), (ListSubclass(), "invalid_command"),
    ([], "invalid_command"), (None, "invalid_command"), (False, "invalid_command"),
    (1, "invalid_command"), (1.0, "invalid_command"), ("{}", "invalid_command"),
    ({1: "bad key"}, "invalid_command"), ({StringSubclass("x"): 1}, "invalid_command"),
    ({"x": IntSubclass(1)}, "invalid_command"), ({"x": FloatSubclass(1)}, "invalid_command"),
    ({"x": StringSubclass("x")}, "invalid_command"), ({"x": ListSubclass()}, "invalid_command"),
    ({"x": DictSubclass()}, "invalid_command"), ({"x": Decimal("1")}, "invalid_command"),
    ({"x": ()}, "invalid_command"), ({"x": b"x"}, "invalid_command"),
    ({"x": set()}, "invalid_command"), ({"x": float("nan")}, "invalid_command"),
    ({"x": float("inf")}, "invalid_command"), ({"x": float("-inf")}, "invalid_command"),
    ({"x": "\ud800"}, "invalid_utf8"), ({"\udfff": "x"}, "invalid_utf8"),
    pytest.param({"x": 10**5000}, "size_limit", id="integer-conversion-limit"),
    pytest.param({"x": 1 << 262145}, "size_limit", id="integer-byte-limit"),
])
def test_invalid_complete_operands_even_when_overwritten_or_empty(bad, code):
    # Check both operands, and validate bad base data even when fully replaced.
    for base, overrides in ((bad, {}), ({}, bad), (bad, {"x": "safe"})):
        with pytest.raises(ApiError) as failure:
            json_overlay.overlay_objects(base, overrides)
        assert failure.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def refuse(base, overrides):
    with pytest.raises(ApiError) as failure:
        json_overlay.overlay_objects(base, overrides)
    assert failure.value.error == {"code": "size_limit", "message": MESSAGE, "refs": [], "evidence": []}


def test_whole_request_validation_includes_later_fields_and_cycles():
    cycle = {}
    cycle["self"] = cycle
    for base, overrides, code in [
        ({"x": cycle}, {"x": None}, "invalid_command"),
        ({"x": "old"}, {"x": "new", "later": {"invalid": set()}}, "invalid_command"),
        ({"x": "old"}, {"x": "new", "later": "\ud800"}, "invalid_utf8"),
        ({"x": "x" * 32768}, {"x": "y" * 32768}, "size_limit"),
        ({"x": "\u00e9" * 32768}, {"x": None}, "size_limit"),
    ]:
        with pytest.raises(ApiError) as failure:
            json_overlay.overlay_objects(base, overrides)
        assert failure.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def test_exact_operand_and_distinct_result_member_limits():
    members = {str(i): None for i in range(1024)}
    assert json_overlay.overlay_objects(members, {}) == members
    assert json_overlay.overlay_objects({}, members) == members
    assert json_overlay.overlay_objects(members, members) == members
    refuse({str(i): None for i in range(1025)}, {})
    refuse({}, {str(i): None for i in range(1025)})
    refuse(members, {"new": None})
    left = {str(i): None for i in range(512)}
    right = {str(i): None for i in range(512, 1024)}
    assert json_overlay.overlay_objects(left, right) == members


def test_exact_combined_codec_and_tagged_result_budgets():
    # Both independent literal wrappers are exactly 32 bytes with an empty x.
    # Empty overrides make request and tagged result hit the same inclusive bound.
    assert len(encode_json({"base": {"x": ""}, "overrides": {}})) == 32
    assert len(encode_json({"kind": "json", "value": {"x": ""}})) == 32
    exact = {"x": "x" * 65504}
    assert json_overlay.overlay_objects(exact, {}) == exact
    assert json_overlay.overlay_objects({}, exact) == exact
    refuse({"x": "x" * 65505}, {})
    refuse({}, {"x": "x" * 65505})
    # Both nonempty operands fit alone; their complete combined wrapper counts.
    assert len(encode_json({"base": {"x": ""}, "overrides": {"x": ""}})) == 38
    assert json_overlay.overlay_objects({"x": "x" * 32749}, {"x": "y" * 32749}) == {"x": "y" * 32749}
    refuse({"x": "x" * 32749}, {"x": "y" * 32750})
    # root + 2 keys + 2 objects + x key + array = 7, then 16377 values.
    # Tagged result has the same count: root + 2 keys + 'json' + object + x + array.
    exact = {"x": [0] * 16377}
    assert json_overlay.overlay_objects(exact, {}) == exact
    refuse({"x": [0] * 16378}, {})
    # With shared x arrays the combined count is 9 + both array lengths.
    assert json_overlay.overlay_objects({"x": [0] * 8187}, {"x": [1] * 8188}) == {"x": [1] * 8188}
    refuse({"x": [0] * 8188}, {"x": [1] * 8188})
    nested = 0
    for _ in range(14):
        nested = [nested]
    assert json_overlay.overlay_objects({"x": nested}, {}) == {"x": nested}
    refuse({"x": [nested]}, {})
    refuse({}, {"x": [nested]})


def test_declaration_matches_existing_generic_schemas_and_detaches_without_work(host):
    runtime, _, captured = host
    before = database_image(runtime)
    original = deepcopy(captured)
    body = json_overlay.overlay_definition(captured)
    schema = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    for operation, index in (("decode_json", -1), ("select", 0), ("encode_json", 0)):
        assert node_library.node_definition(captured, operation)["ports"][index]["type"] == schema
    assert body["ports"] == [
        *[{"id": name, "direction": "in", "mode": "value", "type": schema,
           "cardinality": "one"} for name in ("base", "overrides")],
        {"id": "run", "direction": "in", "mode": "action", "type": {"type": "null"}, "cardinality": "one"},
        {"id": "value", "direction": "out", "mode": "value", "type": schema, "cardinality": "one"}]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**original, "entrypoint": "execute_overlay"}}
    body["implementation"]["code"]["source"]["object"] = "mutated"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "text"
    captured["source"]["object"] = "caller edit"
    assert json_overlay.overlay_definition(original)["ports"][1]["type"] == schema
    assert body["implementation"]["code"]["source"]["object"] == "mutated"
    assert database_image(runtime) == before


def set_text(runtime, node, document):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": document}})


def build_workflow(runtime, root, sink_path):
    records = {name: publish_code(runtime, root, module, name="workflow-" + name + ".py")
               for name, module in (("overlay", json_overlay), ("library", node_library),
                                    ("text", importlib.import_module("plaina.text")))}
    definitions = {
        "text": put(runtime, text_definition(records["text"][0])),
        "overlay": put(runtime, json_overlay.overlay_definition(records["overlay"][0])),
        **{op: put(runtime, node_library.node_definition(records["library"][0], op))
           for op in ("decode_json", "select", "encode_json", "merge")},
    }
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
        add("base_text", definitions["text"], state={"text": BASE_TEXT}),
        add("override_text", definitions["text"], state={"text": OVERRIDE_TEXT}),
        add("base_decode", definitions["decode_json"]),
        add("override_decode", definitions["decode_json"]),
        add("overlay", definitions["overlay"]),
        add("select", definitions["select"], {"path": tagged(["prompt"])}),
        add("encode", definitions["encode_json"]),
        add("sink", definitions["sink"], {"sink": str(sink_path)}),
        wire("base_text", "base_decode"), wire("override_text", "override_decode"),
        # Insertion order must not change the declared base/overrides consumption.
        wire("override_decode", "overlay", "overrides"), wire("base_decode", "overlay", "base"),
        wire("overlay", "select"), wire("overlay", "encode"), wire("encode", "sink")])
    assert execution_count(runtime) == 0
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


def producer_sources(runtime, refs, definitions, prefix):
    return [{"kind": "state", "ref": refs[prefix + "_text"],
             "revision": runtime.inspect(refs[prefix + "_text"])["body"]["state_revision"]},
            {"kind": "definition", **definitions["text"]},
            {"kind": "definition", **definitions["decode_json"]}]


def combined_sources(base_sources, override_sources, definition):
    # Explicit independent order: shared Text/Decode definitions occur only once.
    return base_sources + [override_sources[0], {"kind": "definition", **definition}]


def test_editable_request_retains_exact_inputs_result_and_code_across_reopen(tmp_path, monkeypatch):
    workspace, sink_path = tmp_path / "workspace", tmp_path / "report.json"
    sink_path.write_bytes(b"scratch-preimage\n")
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = command(runtime, "composition.create", {"name": "Compose request"})["refs"]["composition"]
        original_rows = immutable_preimage(runtime)
        refs, definitions, records = build_workflow(runtime, root, sink_path)
        preserve_preimage(runtime, original_rows)
        assert_source_bytes(runtime, records)
        base_sources = producer_sources(runtime, refs, definitions, "base")
        override_sources = producer_sources(runtime, refs, definitions, "override")
        sources = combined_sources(base_sources, override_sources, definitions["overlay"])
        before = database_image(runtime)
        for _ in range(2):
            assert runtime.evaluate({"node": refs["overlay"], "port": "value"}) == {
                "value": tagged(RESULT), "sources": sources}
            assert runtime.evaluate({"node": refs["select"], "port": "value"}) == {
                "value": tagged("Review notes"),
                "sources": sources + [{"kind": "definition", **definitions["select"]}]}
            assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
                "kind": "text", "value": ENCODED}
            assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert database_image(runtime) == before
        assert execution_count(runtime) == 0
        assert sink_path.read_bytes() == b"scratch-preimage\n"
        assert_source_bytes(runtime, records)
        args = submit_args(runtime, refs["overlay"])
        receipt = command(runtime, "execution.submit", args, "original-overlay")
        request = output_request(receipt)
        saved = runtime.read(request)
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["target"] == {"node": refs["overlay"], "port": "run"}
        assert execution["status"] == "succeeded"
        assert execution["dispatch"] == "not_dispatched"
        assert execution["definition"] == definitions["overlay"]
        assert execution["inputs"] == {
            "base": {"value": tagged(BASE), "sources": base_sources},
            "overrides": {"value": tagged(OVERRIDES), "sources": override_sources}}
        assert execution["outputs"] == {"value": saved}
        assert saved == {"value": tagged(RESULT), "sources": sources}
        assert execution_count(runtime) == 1
        assert sink_path.read_bytes() == b"scratch-preimage\n"
        for key in ("text", "decode_json", "overlay", "select", "encode_json", "merge"):
            body = runtime.inspect(definitions[key]["ref"])
            assert body["revision"] == definitions[key]["revision"]
            record = records[key if key in ("text", "overlay") else "library"]
            expected_code = {**record[0], "entrypoint": "plaina.text:text" if key == "text" else "execute_" + key}
            assert body["body"]["implementation"]["code"] == expected_code
        closure = runtime.inspect(execution["closure"])["body"]
        assert closure["nodes"][refs["overlay"]["object"]]["definition"]["implementation"]["code"] == {
            **records["overlay"][0], "entrypoint": "execute_overlay"}
        # Publish only on a separately requested sink action; upstream stays pure.
        command(runtime, "execution.submit", submit_args(runtime, refs["sink"]), "write-report")
        assert sink_path.read_bytes() == b'scratch-preimage\n{"extra":null,"keep":false,"options":{"temperature":0},"prompt":"Review notes"}'
        assert execution_count(runtime) == 2
        retained_rows = immutable_preimage(runtime)
        set_text(runtime, refs["base_text"], '{"prompt":"new draft","keep":true,"options":{"seed":9},"new_default":[1,1]}')
        set_text(runtime, refs["override_text"], '{"prompt":"Second request","options":null,"extra":false}')
        new_base = producer_sources(runtime, refs, definitions, "base")
        new_override = producer_sources(runtime, refs, definitions, "override")
        assert new_base[0]["revision"] != base_sources[0]["revision"]
        assert new_override[0]["revision"] != override_sources[0]["revision"]
        edited = database_image(runtime)
        fresh = runtime.evaluate({"node": refs["overlay"], "port": "value"})
        assert fresh == {"value": tagged({"prompt": "Second request", "keep": True,
            "options": None, "new_default": [1, 1], "extra": False}),
            "sources": combined_sources(new_base, new_override, definitions["overlay"])}
        assert database_image(runtime) == edited
        assert execution_count(runtime) == 2
        second = command(runtime, "execution.submit", args, "changed-overlay")
        assert runtime.read(output_request(second)) == fresh
        second_execution = runtime.inspect(second["refs"]["execution"])["body"]
        assert second_execution["inputs"] == {
            "base": {"value": tagged({"prompt": "new draft", "keep": True, "options": {"seed": 9},
                                      "new_default": [1, 1]}), "sources": new_base},
            "overrides": {"value": tagged({"prompt": "Second request", "options": None, "extra": False}),
                          "sources": new_override}}
        assert runtime.read(request) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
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
            assert command(runtime, "execution.submit", args, "original-overlay") == receipt
        conflict = runtime.invoke({"id": "original-overlay", "op": "execution.submit",
            "args": {**args, "inputs": {"base": tagged({})}}})
        assert conflict["error"]["code"] == "command_conflict"
        assert calls == []
        assert database_image(runtime) == before
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.inspect(second["refs"]["execution"])["body"] == second_execution
        assert runtime.read(output_request(second)) == fresh
        assert execution_count(runtime) == 3
        assert sink_path.read_bytes() == b'scratch-preimage\n{"extra":null,"keep":false,"options":{"temperature":0},"prompt":"Review notes"}'
        assert_source_bytes(runtime, records)
        assert runtime.evaluate({"node": refs["overlay"], "port": "value"}) == fresh
        assert "leaf" in calls
        assert database_image(runtime) == before


@pytest.mark.parametrize("inputs,code", [
    ({}, "missing_port"), ({"base": tagged({})}, "missing_port"),
    ({"overrides": tagged({})}, "missing_port"),
    ({"base": {"kind": "text", "value": "{}"}, "overrides": tagged({})}, "invalid_command"),
    ({"base": tagged({}), "overrides": {"kind": "text", "value": "{}"}}, "invalid_command"),
])
def test_missing_and_wrong_tagged_inputs_reject_before_admission(host, inputs, code):
    runtime, root, captured = host
    definition = put(runtime, json_overlay.overlay_definition(captured))
    node = edit(runtime, root, [add("overlay", definition)])["overlay"]
    before = immutable_preimage(runtime)
    receipt = runtime.invoke({"id": "refused", "op": "execution.submit",
                              "args": submit_args(runtime, node, inputs)})
    assert receipt["disposition"] == "rejected"
    assert receipt["error"]["code"] == code
    assert receipt["refs"] == {}
    assert execution_count(runtime) == 0
    preserve_preimage(runtime, before)


@pytest.mark.parametrize("document,override,expected_base,expected_override,code", [
    ('42', OVERRIDE_TEXT, 42, OVERRIDES, "invalid_command"),
    (BASE_TEXT, 'null', BASE, None, "invalid_command"),
    ('{"x":"' + 'x' * 32768 + '"}', '{"x":"' + 'y' * 32768 + '"}',
     {"x": "x" * 32768}, {"x": "y" * 32768}, "size_limit"),
], ids=["scalar-base", "scalar-overrides", "combined-byte-budget"])
def test_real_leaf_failures_and_producer_correction_retain_old_evidence(
        tmp_path, document, override, expected_base, expected_override, code):
    workspace, sink = tmp_path / "workspace", tmp_path / "report"
    sink.write_bytes(b"unchanged")
    with open_workspace(workspace) as runtime:
        root = command(runtime, "composition.create", {"name": "Correction"})["refs"]["composition"]
        refs, definitions, records = build_workflow(runtime, root, sink)
        set_text(runtime, refs["base_text"], document)
        set_text(runtime, refs["override_text"], override)
        before = database_image(runtime)
        for _ in range(2):
            assert runtime.evaluate({"node": refs["overlay"], "port": "value"})["error"] == {
                "code": code, "message": MESSAGE, "refs": [], "evidence": []}
        assert database_image(runtime) == before
        assert execution_count(runtime) == 0
        assert_source_bytes(runtime, records)
        assert sink.read_bytes() == b"unchanged"
        args = submit_args(runtime, refs["overlay"])
        failed_receipt = command(runtime, "execution.submit", args, "bad-request")
        failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["dispatch"] == "not_dispatched"
        assert failed["error"] == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}
        assert failed["inputs"] == {
            "base": {"value": tagged(expected_base), "sources": producer_sources(runtime, refs, definitions, "base")},
            "overrides": {"value": tagged(expected_override), "sources": producer_sources(runtime, refs, definitions, "override")}}
        assert runtime.read(output_request(failed_receipt))["error"]["code"] == "execution_unsuccessful"
        assert execution_count(runtime) == 1
        set_text(runtime, refs["base_text"], BASE_TEXT)
        set_text(runtime, refs["override_text"], OVERRIDE_TEXT)
        corrected = database_image(runtime)
        assert runtime.evaluate({"node": refs["overlay"], "port": "value"})["value"] == tagged(RESULT)
        assert database_image(runtime) == corrected
        recovered = command(runtime, "execution.submit", args, "corrected-request")
        assert runtime.read(output_request(recovered))["value"] == tagged(RESULT)
        assert_source_bytes(runtime, records)
        assert sink.read_bytes() == b"unchanged"
    with open_workspace(workspace) as runtime:
        before = database_image(runtime)
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
        assert command(runtime, "execution.submit", args, "bad-request") == failed_receipt
        assert runtime.read(output_request(recovered))["value"] == tagged(RESULT)
        assert execution_count(runtime) == 2
        assert database_image(runtime) == before
        assert sink.read_bytes() == b"unchanged"


def test_disjoint_merge_still_refuses_the_shared_fixture_at_its_real_boundary(host):
    runtime, _, _ = host
    root = command(runtime, "composition.create", {"name": "Disjoint merge"})["refs"]["composition"]
    refs, definitions, _ = build_workflow(runtime, root, runtime.workspace.path / "sink")
    node = edit(runtime, root, [add("merge", definitions["merge"]),
        wire("override_decode", "merge", "items", 20),
        wire("base_decode", "merge", "items", 10)])["merge"]
    before = database_image(runtime)
    assert runtime.evaluate({"node": node, "port": "value"})["error"]["code"] == "duplicate_key"
    assert database_image(runtime) == before
    assert execution_count(runtime) == 0
    receipt = command(runtime, "execution.submit", submit_args(runtime, node), "merge-duplicates")
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "failed" and execution["outputs"] is None
    # duplicate_key is a preview detail; retained Error has a closed vocabulary.
    assert execution["error"] == {"code": "invalid_result",
        "message": "Data transformation rejected: duplicate_key", "refs": [], "evidence": []}
    assert execution["inputs"]["items"] == {
        "value": tagged([tagged(BASE), tagged(OVERRIDES)]),
        "sources": producer_sources(runtime, refs, definitions, "base") +
                   [producer_sources(runtime, refs, definitions, "override")[0]]}
    assert execution_count(runtime) == 1


@pytest.mark.parametrize("field,code", [("sha256", "integrity_error"),
                                        ("artifact_sha256", "invalid_version")])
def test_real_source_digest_and_artifact_refusals(host, field, code):
    runtime, _, captured = host
    body = json_overlay.overlay_definition(captured)
    body["implementation"]["code"][field] = "b" * 64
    receipt = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": {"body": body}})
    assert receipt["disposition"] == "rejected"
    assert receipt["error"]["code"] == code
    assert execution_count(runtime) == 0


def test_installed_public_api_guide_scenario(tmp_path):
    guide = (ROOT / "docs" / "json-overlay.md").read_text(encoding="utf-8")
    scenario = guide.split("```python\n", 1)[1].split("\n```", 1)[0]
    env = {**os.environ, "PYTHONPATH": str(Path(json_overlay.__file__).parents[1]),
           "PYTHONDONTWRITEBYTECODE": "1"}
    run_process([sys.executable, "-B", "-c", scenario], tmp_path, env)


def test_retained_numeric_and_literal_values_survive_sqlite_and_reopen(host):
    runtime, root, captured = host
    definition = put(runtime, json_overlay.overlay_definition(captured))
    node = edit(runtime, root, [add("overlay", definition)])["overlay"]
    base = {"n": 1, "keep": [None, False, 9007199254740993, -0.0, 0.0, 1.0],
            "a.b/c": {"__proto__": "\u00e9\r\n\x00"}}
    overrides = {"n": 1.0, "": [1, 1], "a.b/c": {"__proto__": "\U0001f680"}}
    inputs = {"base": tagged(base), "overrides": tagged(overrides)}
    receipt = command(runtime, "execution.submit", submit_args(runtime, node, inputs), "numeric-overlay")
    request = output_request(receipt)
    expected = {"n": 1.0, "keep": [None, False, 9007199254740993, -0.0, 0.0, 1.0],
                "a.b/c": {"__proto__": "\U0001f680"}, "": [1, 1]}
    saved = runtime.read(request)
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "succeeded"
    assert execution["inputs"] == {name: {"value": value, "sources": []} for name, value in inputs.items()}
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        result = reopened.read(request)["value"]["value"]
        assert result == expected
        assert json.dumps(result, sort_keys=True) == json.dumps(expected, sort_keys=True)
        assert type(result["n"]) is float
        assert type(result["keep"][2]) is int
        assert type(result["keep"][3]) is type(result["keep"][4]) is type(result["keep"][5]) is float
        assert math.copysign(1, result["keep"][3]) == -1
        assert math.copysign(1, result["keep"][4]) == 1
        assert reopened.read(request) == saved
        retained = reopened.inspect(receipt["refs"]["execution"])["body"]
        assert retained == execution
        assert type(retained["inputs"]["base"]["value"]["value"]["n"]) is int
        assert type(retained["inputs"]["overrides"]["value"]["value"]["n"]) is float
        assert execution_count(reopened) == 1
