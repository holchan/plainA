"""Independent mask oracles and real installed-wheel persistence workflows."""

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

from plaina import json_mask, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
MESSAGE = "JSON boolean mask rejected the request"
DOCUMENT = '[{"id":"a","data":[null,false,0,1.0,-0.0]},{"id":"b"},{"id":"a"}]'
VALUES = [{"id": "a", "data": [None, False, 0, 1.0, -0.0]}, {"id": "b"}, {"id": "a"}]
SELECTED = [{"id": "a", "data": [None, False, 0, 1.0, -0.0]}, {"id": "a"}]


def run_process(args, cwd, env=None):
    result = subprocess.run([str(arg) for arg in args], cwd=cwd, env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="session", autouse=True)
def installed_candidate(tmp_path_factory):
    """Build in scratch; install only to a target, never the shared interpreter."""
    scratch = tmp_path_factory.mktemp("mask-wheel")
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
from plaina import json_mask, node_library, text
from plaina.runtime import open_workspace
with open_workspace("probe-workspace") as runtime:
    print(json.dumps({"artifact": runtime.describe()["artifact_sha256"], "modules": {
        module.__name__: {"file": module.__file__,
            "sha256": hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()}
        for module in (json_mask, node_library, text)}}))
'''], scratch, env)
    evidence = json.loads(probe)
    assert evidence["artifact"] == artifact
    for name, module in evidence["modules"].items():
        candidate = ROOT / "src" / "plaina" / (name.rsplit(".", 1)[1] + ".py")
        assert Path(module["file"]).is_relative_to(target)
        assert module["sha256"] == hashlib.sha256(candidate.read_bytes()).hexdigest()
    (scratch / "provenance.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    # The pytest process must itself import the installed candidate under test.
    for module in (json_mask, node_library, importlib.import_module("plaina.text")):
        assert not Path(module.__file__).is_relative_to(ROOT / "src")
        assert Path(module.__file__).read_bytes() == (
            ROOT / "src" / "plaina" / Path(module.__file__).name).read_bytes()
    with open_workspace(scratch / "current-host") as runtime:
        assert runtime.describe()["artifact_sha256"] is not None


def tagged(value):
    return {"kind": "json", "value": value}


def command(runtime, op, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": op, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    assert receipt["error"] is None
    return receipt


def capture(runtime, root, module=None, *, name=None, data=None):
    data = Path(module.__file__).read_bytes() if module else data
    file = command(runtime, "file.create", {"owner": root,
        "relative_path": name or Path(module.__file__).name, "content": data.decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["refs"]["file"]
    source = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None
    retained = runtime.read({"kind": "capture", "capture": source})
    assert retained["value"] == {"kind": "text", "value": data.decode("utf-8")}
    return {"source": source, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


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


def count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM executions").fetchone()[0]


def database_image(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return tuple(db.iterdump())


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Boolean selection"})["refs"]["composition"]
        code = capture(runtime, root, json_mask)
        yield runtime, root, code


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


@pytest.mark.parametrize("values,mask,expected", [
    ([{"id": "a"}, {"id": "b"}, {"id": "a"}], [True, False, True], [{"id": "a"}, {"id": "a"}]),
    ([], [], []), ([1, 2, 3], [False, False, False], []),
    (["z", "a", "z"], [True, True, True], ["z", "a", "z"]),
    (VALUES, [True, False, True], SELECTED),
    ([None, False, 0, 1.0, -0.0, 0.0, "\u00e9\U0001f680"], [True] * 7,
     [None, False, 0, 1.0, -0.0, 0.0, "\u00e9\U0001f680"]),
    ([{"kind": "ref", "value": {"object": "absent", "$ref": "unresolved"}}], [True],
     [{"kind": "ref", "value": {"object": "absent", "$ref": "unresolved"}}]),
    ([0] * 1024, [True] * 1024, [0] * 1024),
])
def test_literal_selection_and_original_inputs(values, mask, expected):
    before = encode_json({"values": values, "mask": mask})
    result = json_mask.mask_values(values, mask)
    assert encode_json(result) == encode_json(expected)
    result.append("changed result")
    assert encode_json({"values": values, "mask": mask}) == before


def assert_scalars(values):
    assert values[0] is None and values[1] is False
    assert type(values[2]) is int and values[2] == 0
    assert type(values[3]) is float and values[3] == 1.0
    assert type(values[4]) is float and values[4] == 0
    assert math.copysign(1, values[4]) == -1


def test_scalar_types_signs_and_independent_nested_containers():
    shared = {"data": [None, False, 0, 1.0, -0.0]}
    values, mask = [shared, shared], [True, True]
    result = json_mask.mask_values(values, mask)
    assert_scalars(result[0]["data"])
    result[0]["data"].append("result edit")
    assert result[1] == {"data": [None, False, 0, 1.0, -0.0]}
    assert shared == {"data": [None, False, 0, 1.0, -0.0]}
    shared["data"].append("source edit")
    mask[:] = [False, False]
    assert result[1] == {"data": [None, False, 0, 1.0, -0.0]}


@pytest.mark.parametrize("values,mask,code", [
    (None, [], "invalid_command"), ({}, [], "invalid_command"),
    ((), [], "invalid_command"), (ListSubclass(), [], "invalid_command"),
    ([], None, "invalid_command"), ([], (), "invalid_command"),
    ([], ListSubclass(), "invalid_command"),
    ([1], [], "invalid_selection"), ([], [True], "invalid_selection"),
    ([1, 2, 3], [True, False, 1], "invalid_command"),
    ([1], [0], "invalid_command"), ([1], [1.0], "invalid_command"),
    ([1], [None], "invalid_command"), ([1], ["true"], "invalid_command"),
    ([1], [[]], "invalid_command"), ([1], [IntSubclass(1)], "invalid_command"),
    ([1, float("nan")], [False, False], "invalid_command"),
    ([1, float("inf")], [True, False], "invalid_command"),
    ([1, float("-inf")], [False, False], "invalid_command"),
    ([1, Decimal("1")], [False, False], "invalid_command"),
    ([1, set()], [False, False], "invalid_command"),
    ([1, b"secret-payload"], [False, False], "invalid_command"),
    ([1, (2,)], [True, False], "invalid_command"),
    ([1, DictSubclass()], [False, False], "invalid_command"),
    ([1, ListSubclass()], [False, False], "invalid_command"),
    ([1, StringSubclass("secret-payload")], [False, False], "invalid_command"),
    ([1, IntSubclass(0)], [False, False], "invalid_command"),
    ([1, FloatSubclass(0)], [False, False], "invalid_command"),
    ([1, {1: "secret-payload"}], [False, False], "invalid_command"),
    ([1, {StringSubclass("key"): 0}], [False, False], "invalid_command"),
    ([1, "\ud800"], [False, False], "invalid_utf8"),
    ([1, {"\udfff": "secret-payload"}], [True, False], "invalid_utf8"),
    ([1], ["\ud800"], "invalid_utf8"),
    ([0] * 1025, [False] * 1025, "size_limit"),
    ([], [False] * 1025, "size_limit"), ([0] * 1025, [], "size_limit"),
    pytest.param([10**5000], [False], "size_limit", id="integer-conversion-limit"),
])
def test_complete_request_refusals_are_sanitized(values, mask, code):
    with pytest.raises(ApiError) as failure:
        json_mask.mask_values(values, mask)
    assert failure.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def test_cycle_in_unused_later_member_refuses_all_false_selection():
    cycle = {"secret-payload": []}
    cycle["secret-payload"].append(cycle)
    with pytest.raises(ApiError) as failure:
        json_mask.mask_values([1, cycle], [False, False])
    assert failure.value.error == {"code": "invalid_command", "message": MESSAGE, "refs": [], "evidence": []}
    assert cycle["secret-payload"][0] is cycle


def assert_size_refused(values, mask):
    with pytest.raises(ApiError) as failure:
        json_mask.mask_values(values, mask)
    assert failure.value.error == {"code": "size_limit", "message": MESSAGE, "refs": [], "evidence": []}


def test_inclusive_combined_bytes_depth_values_and_one_over_refusals():
    # Byte accounting includes UTF-8, both arrays and JSON punctuation.
    base = len(b'{"values":[""],"mask":[false]}')
    exact = "\u00e9" * ((65536 - base) // 2) + "x" * ((65536 - base) % 2)
    assert len(encode_json({"values": [exact], "mask": [False]})) == 65536
    assert json_mask.mask_values([exact], [False]) == []
    assert_size_refused([exact + "x"], [False])
    # Exercise the complete largest tagged output, not just its bare payload.
    base = len(b'{"values":[""],"mask":[true]}')
    exact = "x" * (65536 - base)
    assert json_mask.mask_values([exact], [True]) == [exact]
    assert len(encode_json(tagged([exact]), limits=Limits(65536, 16, 16384))) <= 65536
    assert_size_refused([exact + "x"], [True])
    nested = 0
    for _ in range(14):
        nested = [nested]
    assert json_mask.mask_values([nested], [True]) == [nested]
    assert_size_refused([[nested]], [False])
    # Seven occurrences outside the nested list's elements (including both keys).
    assert json_mask.mask_values([[0] * 16377], [True]) == [[0] * 16377]
    assert_size_refused([[0] * 16378], [False])
    # Operands fit separately; together they do not. No per-operand budget reset.
    left, right = ["x" * 65500] + [0] * 10, [False] * 11
    assert len(encode_json(left)) < 65536 and len(encode_json(right)) < 65536
    assert_size_refused(left, right)


def test_definition_is_detached_generic_required_and_inert(host):
    runtime, _, code = host
    before, original = database_image(runtime), deepcopy(code)
    body = json_mask.mask_definition(code)
    schema = node_library.node_definition(code, "encode_json")["ports"][0]["type"]
    assert body["ports"] == [
        *[{"id": name, "direction": "in", "mode": "value", "type": schema,
           "cardinality": "one"} for name in ("input", "mask")],
        {"id": "run", "direction": "in", "mode": "action", "type": {"type": "null"}, "cardinality": "one"},
        {"id": "value", "direction": "out", "mode": "value", "type": schema, "cardinality": "one"}]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**original, "entrypoint": "execute_mask"}}
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "text"
    assert code == original
    assert json_mask.mask_definition(code)["ports"][0]["type"] == schema
    assert database_image(runtime) == before


def set_text(runtime, node, text):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": text}})


def state_source(runtime, node):
    return {"kind": "state", "ref": node,
            "revision": runtime.inspect(node)["body"]["state_revision"]}


def definition_source(definitions, name):
    return {"kind": "definition", **definitions[name]}


def workflow(runtime, root, sink_path):
    codes = {"mask": capture(runtime, root, json_mask),
             "library": capture(runtime, root, node_library),
             "text": capture(runtime, root, importlib.import_module("plaina.text"))}
    definitions = {"text": put(runtime, text_definition(codes["text"])),
                   "mask": put(runtime, json_mask.mask_definition(codes["mask"])),
        **{name: put(runtime, node_library.node_definition(codes["library"], operation))
           for name, operation in (("decode", "decode_json"), ("encode", "encode_json"), ("select", "select"))}}
    sink_code = capture(runtime, root, name="sink.py", data=b'''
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
    codes["sink"] = sink_code
    refs = edit(runtime, root, [
        add("text", definitions["text"], state={"text": DOCUMENT}),
        add("decisions", definitions["text"], state={"text": "[true,false,true]"}),
        add("decode", definitions["decode"]), add("decode_mask", definitions["decode"]),
        add("mask", definitions["mask"]), add("select", definitions["select"], {"path": tagged([1, "id"])}),
        add("encode", definitions["encode"]), add("sink", definitions["sink"], {"sink": str(sink_path)}),
        wire("text", "decode"), wire("decisions", "decode_mask"),
        wire("decode", "mask"), wire("decode_mask", "mask", "mask"),
        wire("mask", "encode"), wire("mask", "select"), wire("encode", "sink")])
    return refs, definitions, codes


def test_editable_composition_retains_exact_revisions_replays_and_reopens(tmp_path, monkeypatch):
    workspace, sink_path = tmp_path / "workspace", tmp_path / "sink"
    sink_path.write_bytes(b"preimage\n")
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
            "retained_bytes": 1048576, "deadline_ms": 30000}
        root = command(runtime, "composition.create", {"name": "Retain selected records"})["refs"]["composition"]
        refs, definitions, codes = workflow(runtime, root, sink_path)
        assert count(runtime) == 0
        input_sources = [state_source(runtime, refs["text"]), definition_source(definitions, "text"),
                         definition_source(definitions, "decode")]
        mask_sources = [state_source(runtime, refs["decisions"]), definition_source(definitions, "text"),
                        definition_source(definitions, "decode")]
        sources = input_sources + [mask_sources[0]] + [definition_source(definitions, "mask")]
        expected = {"value": tagged(SELECTED), "sources": sources}
        before = database_image(runtime)
        for _ in range(2):
            assert runtime.evaluate({"node": refs["mask"], "port": "value"}) == expected
            assert runtime.evaluate({"node": refs["select"], "port": "value"})["value"] == tagged("a")
            assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
                "kind": "text", "value": '[{"data":[null,false,0,1.0,-0.0],"id":"a"},{"id":"a"}]'}
        assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert database_image(runtime) == before and sink_path.read_bytes() == b"preimage\n"
        args = submit_args(runtime, refs["mask"])
        receipt = command(runtime, "execution.submit", args, "original-mask")
        saved = runtime.read(output_request(receipt))
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded" and execution["dispatch"] == "not_dispatched"
        assert execution["definition"] == definitions["mask"]
        assert execution["inputs"] == {
            "input": {"value": tagged(VALUES), "sources": input_sources},
            "mask": {"value": tagged([True, False, True]), "sources": mask_sources}}
        assert_scalars(execution["inputs"]["input"]["value"]["value"][0]["data"])
        assert saved == expected and execution["outputs"] == {"value": saved}
        assert_scalars(saved["value"]["value"][0]["data"])
        assert count(runtime) == 1
        for name, definition in definitions.items():
            record = runtime.inspect(definition["ref"])
            assert record["revision"] == definition["revision"]
            source_name = "library" if name in ("decode", "select", "encode") else name
            code = record["body"]["implementation"]["code"]
            entrypoint = {"text": "plaina.text:text", "mask": "execute_mask", "decode": "execute_decode_json",
                          "select": "execute_select", "encode": "execute_encode_json", "sink": "execute"}[name]
            assert code == {**codes[source_name], "entrypoint": entrypoint}
        set_text(runtime, refs["decisions"], "[false,true,false]")
        set_text(runtime, refs["text"], '[{"id":"x"},{"id":"revised"},{"id":"y"}]')
        before = database_image(runtime)
        fresh = runtime.evaluate({"node": refs["mask"], "port": "value"})
        assert fresh["value"] == tagged([{"id": "revised"}])
        assert fresh["sources"] == [state_source(runtime, refs["text"]),
            definition_source(definitions, "text"), definition_source(definitions, "decode"),
            state_source(runtime, refs["decisions"]), definition_source(definitions, "mask")]
        assert database_image(runtime) == before and count(runtime) == 1
        second = command(runtime, "execution.submit", args, "fresh-mask")
        assert runtime.read(output_request(second)) == fresh and count(runtime) == 2
        assert runtime.read(output_request(receipt)) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        altered = runtime.read(output_request(receipt))
        altered["value"]["value"][0]["data"].append("edit observation")
        assert runtime.read(output_request(receipt)) == saved
    with open_workspace(workspace) as runtime:
        before, calls = database_image(runtime), []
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
            assert runtime.read(output_request(receipt)) == saved
            assert runtime.read(output_request(second)) == fresh
            assert command(runtime, "execution.submit", args, "original-mask") == receipt
        conflict = runtime.invoke({"id": "original-mask", "op": "execution.submit",
            "args": {**args, "inputs": {"mask": tagged([False, False, False])}}})
        assert conflict["error"]["code"] == "command_conflict"
        assert calls == [] and database_image(runtime) == before
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert count(runtime) == 2 and sink_path.read_bytes() == b"preimage\n"
        # Positive controls: observers detect real evaluation and a connected effect.
        assert runtime.evaluate({"node": refs["mask"], "port": "value"}) == fresh
        assert "leaf" in calls
        command(runtime, "execution.submit", submit_args(runtime, refs["sink"]), "explicit-sink")
        assert sink_path.read_bytes() == b'preimage\n[{"id":"revised"}]'
        assert count(runtime) == 3


@pytest.mark.parametrize("inputs,code", [
    ({}, "missing_port"), ({"input": tagged([])}, "missing_port"),
    ({"mask": tagged([])}, "missing_port"),
    ({"input": {"kind": "text", "value": "[]"}, "mask": tagged([])}, "invalid_command"),
    ({"input": tagged([]), "mask": {"kind": "text", "value": "[]"}}, "invalid_command"),
])
def test_required_generic_tags_are_checked_before_admission(host, inputs, code):
    runtime, root, captured = host
    definition = put(runtime, json_mask.mask_definition(captured))
    node = edit(runtime, root, [add("mask", definition)])["mask"]
    receipt = runtime.invoke({"id": "refused", "op": "execution.submit",
                              "args": submit_args(runtime, node, inputs)})
    assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == code
    assert receipt["refs"] == {} and count(runtime) == 0


@pytest.mark.parametrize("values,mask,code", [
    ({}, [], "invalid_command"), ([], False, "invalid_command"),
    ([1, 2, 3], [True, False, 1], "invalid_command"),
    ([1, 2], [True], "invalid_selection"),
    ([1, "x" * 65536], [False, False], "size_limit"),
    ([0] * 1025, [False] * 1025, "size_limit"),
    ([[0] * 16378], [False], "size_limit"),
    ([[[[[[[[[[[[[[[[0]]]]]]]]]]]]]]]], [False], "size_limit"),
])
def test_leaf_failure_and_fresh_correction_preserve_original_evidence(host, values, mask, code):
    runtime, root, captured = host
    definition = put(runtime, json_mask.mask_definition(captured))
    node = edit(runtime, root, [add("mask", definition)])["mask"]
    inputs = {"input": tagged(values), "mask": tagged(mask)}
    args = submit_args(runtime, node, inputs)
    receipt = command(runtime, "execution.submit", args, "failed-mask")
    failed = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert failed["status"] == "failed" and failed["outputs"] is None
    assert failed["error"] == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}
    assert failed["inputs"] == {key: {"value": value, "sources": []} for key, value in inputs.items()}
    assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
    corrected = submit_args(runtime, node, {"input": tagged(VALUES), "mask": tagged([True, False, True])})
    recovered = command(runtime, "execution.submit", corrected, "corrected-mask")
    assert runtime.read(output_request(recovered))["value"] == tagged(SELECTED)
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        assert reopened.inspect(receipt["refs"]["execution"])["body"] == failed
        assert command(reopened, "execution.submit", args, "failed-mask") == receipt
        assert reopened.read(output_request(recovered))["value"] == tagged(SELECTED)
        assert count(reopened) == 2


@pytest.mark.parametrize("field,code", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_real_code_and_installed_artifact_mismatches_are_refused(host, field, code):
    runtime, _, captured = host
    body = json_mask.mask_definition(captured)
    body["implementation"]["code"][field] = "b" * 64
    receipt = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": {"body": body}})
    assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == code
    assert count(runtime) == 0


def test_documented_composition_and_correction(tmp_path):
    document = (ROOT / "docs" / "json-mask.md").read_text(encoding="utf-8")
    example = document.split("```python\n", 1)[1].split("```", 1)[0]
    env = {**os.environ, "PYTHONPATH": str(Path(json_mask.__file__).resolve().parents[1])}
    run_process([sys.executable, "-B", "-c", example], tmp_path, env)
