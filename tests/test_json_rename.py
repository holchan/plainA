"""Simultaneous literal renaming with independent installed-workflow oracles."""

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
import plaina.json_rename as rename
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
MESSAGE = "Literal JSON field renaming rejected the request"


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
    scratch = tmp_path_factory.mktemp("json-rename-wheel")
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
        for name in ("json_rename.py", "node_library.py", "text.py"):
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
            assert (Path(rename.__file__).parent / relative).read_bytes() == candidate_path.read_bytes()
            assert (target / "plaina" / relative).read_bytes() == candidate_path.read_bytes()
    environment = {**os.environ, "PYTHONPATH": str(target), "PYTHONDONTWRITEBYTECODE": "1"}
    probe = run_process(["-c", """
import json
from pathlib import Path
import plaina.json_rename as rename
from plaina.runtime import open_workspace
with open_workspace('probe-workspace') as runtime:
    print(json.dumps({'artifact': runtime.describe()['artifact_sha256'],
                      'module': str(Path(rename.__file__).resolve())}))
"""], scratch, environment)
    identity = json.loads(probe)
    assert identity["artifact"] == hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert Path(identity["module"]) == (target / "plaina/json_rename.py").resolve()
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


def refuse(value, names, code):
    with pytest.raises(ApiError) as caught:
        rename.rename_fields(value, names)
    assert caught.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


@pytest.mark.parametrize("value,names,expected,order", [
    ({"prompt": "Review", "options": {"temperature": -0.0}, "keep": False},
     {"prompt": "input", "options": "parameters"},
     {"input": "Review", "parameters": {"temperature": -0.0}, "keep": False},
     ["input", "parameters", "keep"]),
    ({"a": 1, "b": 2}, {"a": "b", "b": "a"}, {"b": 1, "a": 2}, ["b", "a"]),
    ({"a": 1, "b": 2, "c": 3}, {"a": "b", "b": "c", "c": "a"},
     {"b": 1, "c": 2, "a": 3}, ["b", "c", "a"]),
    ({"a": 1, "b": 2}, {"b": "y", "a": "x"}, {"x": 1, "y": 2}, ["x", "y"]),
    ({"a": None, "b": False}, {"a": "a"}, {"a": None, "b": False}, ["a", "b"]),
    ({"a": None, "b": False}, {}, {"a": None, "b": False}, ["a", "b"]),
    ({}, {}, {}, []),
    ({"": 0, "a.b": 1, "a/b": 2, "__proto__": 3, "\u00e9": 4, "e\u0301": 5},
     {"": "a.b", "a.b": "a/b", "a/b": "__proto__", "__proto__": "", "\u00e9": "e\u0301", "e\u0301": "\u00e9"},
     {"a.b": 0, "a/b": 1, "__proto__": 2, "": 3, "e\u0301": 4, "\u00e9": 5},
     ["a.b", "a/b", "__proto__", "", "e\u0301", "\u00e9"]),
    ({"a.b": {"kind": "ref", "value": {"$ref": "absent"}}, "a": {"b": "nested"}},
     {"a.b": "\r\n\x00\U0001f680"},
     {"\r\n\x00\U0001f680": {"kind": "ref", "value": {"$ref": "absent"}}, "a": {"b": "nested"}},
     ["\r\n\x00\U0001f680", "a"]),
])
def test_simultaneous_literal_complete_objects(value, names, expected, order):
    before = encode_json({"input": value, "names": names})
    result = rename.rename_fields(value, names)
    assert encode_json(result) == encode_json(expected)
    assert list(result) == order
    assert encode_json({"input": value, "names": names}) == before


def assert_numbers(numbers):
    assert numbers == [False, 0, 0.0, -0.0, 1, 1.0, None]
    assert [type(x) for x in numbers] == [bool, int, float, float, int, float, type(None)]
    assert [math.copysign(1, x) for x in numbers[1:4]] == [1, 1, -1]


@pytest.mark.parametrize("names", [{}, {"a": "a"}, {"a": "renamed"}])
def test_noop_and_rename_detach_aliases_and_repeated_observations(names):
    shared = {"numbers": [False, 0, 0.0, -0.0, 1, 1.0, None]}
    value = {"a": shared, "b": shared}
    result = rename.rename_fields(value, names)
    another = rename.rename_fields(value, names)
    key = "renamed" if names == {"a": "renamed"} else "a"
    assert_numbers(result[key]["numbers"])
    result[key]["numbers"].clear()
    assert_numbers(result["b"]["numbers"])
    assert_numbers(another[key]["numbers"])
    assert_numbers(shared["numbers"])
    shared["numbers"].clear()
    names.clear()
    assert_numbers(another["b"]["numbers"])


class Object(dict):
    pass


class String(str):
    pass


class Integer(int):
    pass


class Array(list):
    pass


class Number(float):
    pass


@pytest.mark.parametrize("value,names,code", [
    (None, {}, "invalid_command"), ([], {}, "invalid_command"),
    (Object(), {}, "invalid_command"), ({}, Object(), "invalid_command"),
    ({}, [], "invalid_command"), ({}, None, "invalid_command"),
    ({1: "private-payload"}, {}, "invalid_command"),
    ({String("a"): 1}, {}, "invalid_command"),
    ({"a": 1}, {String("a"): "x"}, "invalid_command"),
    ({"a": 1}, {"a": String("x")}, "invalid_command"),
    ({"a": 1}, {"a": "x", "later": None}, "invalid_command"),
    ({"a": 1}, {"a": "x", "later": 1}, "invalid_command"),
    ({"a": 1}, {"a": "x", "later": False}, "invalid_command"),
    ({"a": 1}, {"a": "x", "later": 1.0}, "invalid_command"),
    ({"a": 1}, {"a": "x", "later": ["y"]}, "invalid_command"),
    ({"a": 1}, {"a": "x", "later": "\ud800"}, "invalid_utf8"),
    ({"a": 1}, {"a": "x", "\udfff": "y"}, "invalid_utf8"),
    ({"a": 1}, {"a": "x", "private-payload": "y"}, "invalid_selection"),
    ({"a": 1, "b": 2}, {"a": "b"}, "invalid_selection"),
    ({"a": 1, "b": 2}, {"a": "x", "b": "x"}, "invalid_selection"),
    ({"a": 1, "b": 2}, {"a": "b", "b": "b"}, "invalid_selection"),
    ({"a": {"b": 1}}, {"a.b": "x"}, "invalid_selection"),
    ({"a": 1, "unused": "\ud800"}, {}, "invalid_utf8"),
    ({"a": 1, "\udfff": None}, {"a": "x"}, "invalid_utf8"),
    ({"a": 1}, {"a": "\udfff"}, "invalid_utf8"),
    ({"unused": 10**5000}, {}, "size_limit"),
])
def test_atomic_payload_free_refusals(value, names, code):
    before_value, before_names = deepcopy(value), deepcopy(names)
    refuse(value, names, code)
    assert value == before_value and names == before_names


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), float("-inf"),
    b"bytes", (1,), {1: None}, String("s"), Integer(1), Array(), Object(), Number(1.0), object()])
@pytest.mark.parametrize("names", [{}, {"a": "a"}, {"a": "x"}])
def test_invalid_unrenamed_data_is_never_discarded(invalid, names):
    refuse({"a": 1, "unused": invalid}, names, "invalid_command")


def test_cycles_in_both_operands():
    cycle = {}
    cycle["self"] = cycle
    refuse({"a": 1, "unused": cycle}, {}, "invalid_command")
    refuse({"a": 1}, {"a": "x", "later": cycle}, "invalid_command")


def nested(levels):
    result = 0
    for _ in range(levels):
        result = [result]
    return result


def test_exact_member_counts_and_one_over():
    value = {str(n): n for n in range(1024)}
    names = {str(n): str(n) for n in range(1024)}
    result = rename.rename_fields(value, names)
    assert len(result) == 1024
    assert list(result.values()) == list(range(1024))
    assert list(result) == list(map(str, range(1024)))
    refuse({**value, "over": None}, {}, "size_limit")
    refuse(value, {**names, "over": "new"}, "size_limit")
    # Count passes at 1024; only then does missing-source selection fail.
    refuse({}, names, "invalid_selection")


def test_exact_combined_bytes_depth_values_and_output_budget():
    # A nonempty map makes the combined request the binding byte budget.
    overhead = len(b'{"input":{"a":""},"names":{"a":"b"}}')
    text = "\u00e9" * ((65536 - overhead) // 2) + "x" * ((65536 - overhead) % 2)
    assert len(encode_json({"input": {"a": text}, "names": {"a": "b"}})) == 65536
    assert rename.rename_fields({"a": text}, {"a": "b"}) == {"b": text}
    refuse({"a": text + "x"}, {"a": "b"}, "size_limit")
    # Envelope/root keys + input object/key/list + names object = seven values.
    result = rename.rename_fields({"a": [0] * 16377}, {})
    assert len(result["a"]) == 16377 and set(result["a"]) == {0}
    refuse({"a": [0] * 16378}, {}, "size_limit")
    assert rename.rename_fields({"a": nested(14)}, {}) == {"a": nested(14)}
    refuse({"a": nested(15)}, {}, "size_limit")
    # The empty map's shorter envelope demonstrates the independent output bound.
    output_overhead = len(b'{"kind":"json","value":{"":""}}')
    exact = "x" * (65536 - output_overhead)
    assert rename.rename_fields({"": exact}, {}) == {"": exact}
    assert len(encode_json({"input": {"": exact + "x"}, "names": {}})) <= 65536
    refuse({"": exact + "x"}, {}, "size_limit")
    # Destination expansion and the value fit separately, but the complete
    # renamed result (and combined request) exceed the byte budget.
    value, names = {"a": "v" * 33000}, {"a": "n" * 33000}
    encode_json(value, limits=LIMITS)
    encode_json(names, limits=LIMITS)
    assert len(encode_json({"n" * 33000: "v" * 33000})) > 65536
    refuse(value, names, "size_limit")


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = accepted(runtime, "composition.create", {"name": "Rename request"})["refs"]["composition"]
        code = publish_code(runtime, root, Path(rename.__file__))
        yield runtime, root, code


def test_declaration_is_detached_required_generic_and_pure(host):
    runtime, _, code = host
    before, original = database_rows(runtime), deepcopy(code)
    body = rename.rename_definition(code)
    another = rename.rename_definition(code)
    schema = library.node_definition(code, "encode_json")["ports"][0]["type"]
    assert body["ports"] == [
        *[{"id": name, "direction": "in", "mode": "value", "cardinality": "one", "type": schema}
          for name in ("input", "names")],
        {"id": "run", "direction": "in", "mode": "action", "cardinality": "one", "type": {"type": "null"}},
        {"id": "value", "direction": "out", "mode": "value", "cardinality": "one", "type": schema}]
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**original, "entrypoint": "execute_rename"}}
    body["ports"][0]["type"]["properties"]["value"]["type"] = "null"
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert code == original and another == rename.rename_definition(original)
    assert database_rows(runtime) == before and execution_rows(runtime) == []


def observe_leaves(runtime, monkeypatch):
    """Count real calls, delegating unchanged source loading and execution."""
    original, calls = runtime._leaf, []

    def load(code):
        function = original(code)

        def execute(context, inputs):
            calls.append((code["entrypoint"], context.execution))
            return function(context, inputs)
        return execute

    monkeypatch.setattr(runtime, "_leaf", load)
    return calls


def sink_definition(runtime, root, directory):
    source = directory / "sink.py"
    source.write_text('''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', encoding="utf-8")
    code = publish_code(runtime, root, source)
    body = library.node_definition(code, "encode_json")
    body["implementation"]["code"]["entrypoint"] = "execute"
    body["ports"][0]["type"] = deepcopy(body["ports"][-1]["type"])
    body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    return put(runtime, body)


DOCUMENT = '{"prompt":"Review","options":{"temperature":-0.0},"keep":false}'
NAMES = '{"prompt":"input","options":"parameters"}'
OBJECT = {"prompt": "Review", "options": {"temperature": -0.0}, "keep": False}
MAPPING = {"prompt": "input", "options": "parameters"}
RENAMED = {"input": "Review", "parameters": {"temperature": -0.0}, "keep": False}
WIRE = '{"input":"Review","keep":false,"parameters":{"temperature":-0.0}}'


def build_workflow(runtime, root, directory, sink):
    codes = {"rename": publish_code(runtime, root, Path(rename.__file__)),
             "library": publish_code(runtime, root, Path(library.__file__)),
             "text": publish_code(runtime, root, Path(importlib.import_module("plaina.text").__file__))}
    definitions = {"rename": put(runtime, rename.rename_definition(codes["rename"])),
                   "text": put(runtime, text_definition(codes["text"])),
                   "sink": sink_definition(runtime, root, directory)}
    for operation in ("decode_json", "select", "encode_json"):
        definitions[operation] = put(runtime, library.node_definition(codes["library"], operation))
    nodes = edit(runtime, root, [
        add("document", definitions["text"], state={"text": DOCUMENT}),
        add("map", definitions["text"], state={"text": NAMES}),
        add("decode_document", definitions["decode_json"]), add("decode_map", definitions["decode_json"]),
        add("rename", definitions["rename"]),
        add("select", definitions["select"], {"path": tagged(["input"])}),
        add("encode", definitions["encode_json"]), add("sink", definitions["sink"], {"sink": str(sink)}),
        connect("document", "decode_document"), connect("map", "decode_map"),
        connect("decode_document", "rename"), connect("decode_map", "rename", "names"),
        connect("rename", "select"), connect("rename", "encode"), connect("encode", "sink")])
    return nodes, definitions, codes


def consumed(runtime, nodes, definitions, value, names):
    def observation(node, payload):
        return {"value": tagged(payload), "sources": [
            {"kind": "state", "ref": nodes[node],
             "revision": runtime.inspect(nodes[node])["body"]["state_revision"]},
            {"kind": "definition", **definitions["text"]},
            {"kind": "definition", **definitions["decode_json"]}]}
    return {"input": observation("document", value), "names": observation("map", names)}


def output_observation(inputs, definitions, payload):
    return {"value": tagged(payload), "sources": [
        *inputs["input"]["sources"], inputs["names"]["sources"][0],
        {"kind": "definition", **definitions["rename"]}]}


def test_editable_request_and_map_retention_correction_and_reopen(tmp_path, monkeypatch):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.json"
    sink.write_bytes(b"scratch-preimage\n")
    with open_workspace(workspace) as runtime:
        assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
            "retained_bytes": 1048576, "deadline_ms": 30000}
        root = accepted(runtime, "composition.create", {"name": "Request vocabulary"})["refs"]["composition"]
        initial = database_rows(runtime)
        nodes, definitions, codes = build_workflow(runtime, root, tmp_path, sink)
        source_paths = [Path(rename.__file__), Path(library.__file__),
                        Path(importlib.import_module("plaina.text").__file__), tmp_path / "sink.py"]
        source_preimages = [(path, path.read_bytes()) for path in source_paths]
        after_build = database_rows(runtime)
        # Authored commands may add records, but never change earlier immutable cells.
        for table in ("revisions", "code", "source_bodies", "source_captures", "receipts"):
            assert all(row in after_build[table][1] for row in initial[table][1])
        assert not execution_rows(runtime)
        calls = observe_leaves(runtime, monkeypatch)
        inputs = consumed(runtime, nodes, definitions, OBJECT, MAPPING)
        saved = output_observation(inputs, definitions, RENAMED)
        for _ in range(2):
            assert preview(runtime, nodes["rename"]) == saved
            assert preview(runtime, nodes["select"])["value"] == tagged("Review")
            assert preview(runtime, nodes["encode"])["value"] == {"kind": "text", "value": WIRE}
        assert preview(runtime, nodes["sink"])["error"]["code"] == "activation_required"
        assert database_rows(runtime) == after_build and not execution_rows(runtime)
        assert sink.read_bytes() == b"scratch-preimage\n"
        assert all(path.read_bytes() == data for path, data in source_preimages)
        original_command = request(runtime, nodes["rename"], "original-rename")
        count = len(calls)
        receipt = runtime.invoke(original_command)
        assert receipt["error"] is None and receipt["disposition"] == "accepted"
        assert len(calls) == count + 5  # two Text, two Decode, one Rename
        original = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert original["status"] == "succeeded" and original["error"] is None
        assert original["definition"] == definitions["rename"]
        assert original["target"] == {"node": nodes["rename"], "port": "run"}
        assert original["inputs"] == inputs and original["outputs"] == {"value": saved}
        assert len(execution_rows(runtime)) == 1
        assert runtime.read(saved_request(receipt)) == saved
        temperature = original["outputs"]["value"]["value"]["value"]["parameters"]["temperature"]
        assert type(temperature) is float and math.copysign(1, temperature) == -1
        assert original["outputs"]["value"]["value"]["value"]["keep"] is False
        observed = runtime.read(saved_request(receipt))
        observed["value"]["value"]["parameters"]["temperature"] = 99
        observed["sources"].clear()
        assert runtime.read(saved_request(receipt)) == saved
        original_rows = database_rows(runtime)

        # Change only the independently editable map to a real final-name collision.
        document_revision = runtime.inspect(nodes["document"])["body"]["state_revision"]
        set_state(runtime, nodes["map"], {"text": '{"prompt":"keep"}'})
        collision_inputs = consumed(runtime, nodes, definitions, OBJECT, {"prompt": "keep"})
        before_preview = database_rows(runtime)
        for _ in range(2):
            assert preview(runtime, nodes["rename"])["error"] == {
                "code": "invalid_selection", "message": MESSAGE, "refs": [], "evidence": []}
        assert database_rows(runtime) == before_preview
        assert len(execution_rows(runtime)) == 1
        assert all(path.read_bytes() == data for path, data in source_preimages)
        failed_command = request(runtime, nodes["rename"], "colliding-map")
        failed_receipt = runtime.invoke(failed_command)
        assert failed_receipt["disposition"] == "accepted" and failed_receipt["error"] is None
        failure = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["inputs"] == collision_inputs
        assert failure["error"] == {"code": "invalid_selection", "message": MESSAGE, "refs": [], "evidence": []}
        assert runtime.read(saved_request(failed_receipt))["error"]["code"] == "execution_unsuccessful"
        assert len(execution_rows(runtime)) == 2 and sink.read_bytes() == b"scratch-preimage\n"

        # Correct just the map and deliberately submit with a fresh command ID.
        set_state(runtime, nodes["map"], {"text": NAMES})
        assert runtime.inspect(nodes["document"])["body"]["state_revision"] == document_revision
        corrected_inputs = consumed(runtime, nodes, definitions, OBJECT, MAPPING)
        assert corrected_inputs["names"]["sources"][0] != inputs["names"]["sources"][0]
        corrected_expected = output_observation(corrected_inputs, definitions, RENAMED)
        before_preview = database_rows(runtime)
        assert preview(runtime, nodes["rename"]) == corrected_expected
        assert database_rows(runtime) == before_preview
        count = len(calls)
        assert runtime.invoke(failed_command) == failed_receipt
        assert len(calls) == count
        corrected_command = request(runtime, nodes["rename"], "corrected-map")
        corrected = runtime.invoke(corrected_command)
        corrected_execution = runtime.inspect(corrected["refs"]["execution"])["body"]
        assert corrected_execution["status"] == "succeeded"
        assert corrected_execution["inputs"] == corrected_inputs
        assert corrected_execution["outputs"] == {"value": corrected_expected}
        assert len(execution_rows(runtime)) == 3

        # Request producer edits also affect only fresh previews/explicit runs.
        revised_document = {"prompt": "Revised", "options": {"temperature": 0.0}, "keep": True}
        revised_result = {"input": "Revised", "parameters": {"temperature": 0.0}, "keep": True}
        set_state(runtime, nodes["document"], {"text": '{"prompt":"Revised","options":{"temperature":0.0},"keep":true}'})
        revised_inputs = consumed(runtime, nodes, definitions, revised_document, MAPPING)
        revised_expected = output_observation(revised_inputs, definitions, revised_result)
        before_preview = database_rows(runtime)
        assert preview(runtime, nodes["rename"]) == revised_expected
        assert preview(runtime, nodes["select"])["value"] == tagged("Revised")
        assert database_rows(runtime) == before_preview
        revised_command = request(runtime, nodes["rename"], "revised-request")
        revised = runtime.invoke(revised_command)
        revised_execution = runtime.inspect(revised["refs"]["execution"])["body"]
        assert revised_execution["status"] == "succeeded"
        assert revised_execution["inputs"] == revised_inputs
        assert revised_execution["outputs"] == {"value": revised_expected}
        assert len(execution_rows(runtime)) == 4
        assert runtime.read(saved_request(receipt)) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == original
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failure
        for table in ("revisions", "code", "source_bodies", "source_captures", "receipts"):
            assert all(row in database_rows(runtime)[table][1] for row in original_rows[table][1])
        for key, code in codes.items():
            path = Path({"rename": rename.__file__, "library": library.__file__,
                         "text": importlib.import_module("plaina.text").__file__}[key])
            assert runtime.read({"kind": "capture", "capture": code["source"]}) == {
                "value": {"kind": "text", "value": path.read_bytes().decode("utf-8")},
                "sources": [{"kind": "capture", "ref": code["source"], "revision": code["sha256"],
                             "sha256": code["sha256"], "encoding": "utf-8"}]}
            assert runtime.inspect(code["source"])["revision"] == code["sha256"]
        for name in ("rename", "text", "decode_json", "select", "encode_json"):
            code = runtime.inspect(definitions[name]["ref"])["body"]["implementation"]["code"]
            assert code == {**codes[name if name in ("rename", "text") else "library"],
                "entrypoint": "plaina.text:text" if name == "text" else "execute_" + name}
        assert sink.read_bytes() == b"scratch-preimage\n"
        assert all(path.read_bytes() == data for path, data in source_preimages)
        before_close = database_rows(runtime)
    with open_workspace(workspace) as runtime:
        calls = observe_leaves(runtime, monkeypatch)
        assert database_rows(runtime) == before_close
        reopened = runtime.read(saved_request(receipt))["value"]["value"]
        temperature = reopened["parameters"]["temperature"]
        assert type(temperature) is float and math.copysign(1, temperature) == -1
        assert reopened["keep"] is False
        original_input = runtime.inspect(receipt["refs"]["execution"])["body"]["inputs"]["input"]["value"]["value"]
        temperature = original_input["options"]["temperature"]
        assert type(temperature) is float and math.copysign(1, temperature) == -1
        revised_output = runtime.read(saved_request(revised))["value"]["value"]
        temperature = revised_output["parameters"]["temperature"]
        assert type(temperature) is float and math.copysign(1, temperature) == 1
        assert revised_output["keep"] is True
        for command, result, evidence, expected in (
                (original_command, receipt, original, saved),
                (corrected_command, corrected, corrected_execution, corrected_expected),
                (revised_command, revised, revised_execution, revised_expected)):
            for _ in range(2):
                assert runtime.read(saved_request(result)) == expected
                assert runtime.inspect(result["refs"]["execution"])["body"] == evidence
                assert runtime.invoke(command) == result
        assert runtime.invoke(failed_command) == failed_receipt
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failure
        assert runtime.read(saved_request(failed_receipt))["error"]["code"] == "execution_unsuccessful"
        assert not calls and database_rows(runtime) == before_close
        conflict = deepcopy(original_command)
        conflict["args"]["inputs"] = {"names": tagged({})}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert not calls and len(execution_rows(runtime)) == 4
        assert sink.read_bytes() == b"scratch-preimage\n"
        assert all(path.read_bytes() == data for path, data in source_preimages)
        # This connected sink really consumes the encoder, only on its own action.
        sink_result = runtime.invoke(request(runtime, nodes["sink"], "explicit-sink"))
        assert sink_result["error"] is None
        assert runtime.inspect(sink_result["refs"]["execution"])["body"]["status"] == "succeeded"
        assert sink.read_bytes() == b'scratch-preimage\n{"input":"Revised","keep":true,"parameters":{"temperature":0.0}}'
        assert len(execution_rows(runtime)) == 5


@pytest.mark.parametrize("port,operand,submitted,error", [
    ("input", "missing", False, "missing_port"),
    ("names", "missing", False, "missing_port"),
    ("input", {"kind": "text", "value": "private-payload"}, False, "invalid_result"),
    ("names", {"kind": "text", "value": "private-payload"}, False, "invalid_result"),
    ("input", {"kind": "text", "value": "private-payload"}, True, "invalid_command"),
    ("names", {"kind": "text", "value": "private-payload"}, True, "invalid_command"),
    ("input", tagged({"x": 1, "unused": float("inf")}), True, "invalid_command"),
    ("names", tagged({"x": "\ud800"}), True, "invalid_utf8"),
])
def test_pre_admission_refusals_do_not_evaluate_or_create_occurrences(
        host, monkeypatch, port, operand, submitted, error):
    runtime, root, code = host
    definition = put(runtime, rename.rename_definition(code))
    settings = {"input": tagged({"x": 1}), "names": tagged({"x": "y"})}
    overrides = {}
    if operand == "missing":
        del settings[port]
    elif submitted:
        overrides[port] = operand
    else:
        settings[port] = operand
    node = edit(runtime, root, [add("rename", definition, settings)])["rename"]
    before = database_rows(runtime)
    calls = observe_leaves(runtime, monkeypatch)
    result = runtime.invoke(request(runtime, node, "pre-admission", overrides))
    assert result["disposition"] == "rejected" and result["refs"] == {}
    assert result["error"]["code"] == error
    assert "private-payload" not in str(result)
    assert not calls and not execution_rows(runtime)
    after = database_rows(runtime)
    assert {k: v for k, v in after.items() if k not in ("commands", "receipts")} == {
        k: v for k, v in before.items() if k not in ("commands", "receipts")}


@pytest.mark.parametrize("value,names,error", [
    ({"a": 1, "b": 2}, {"a": "b"}, "invalid_selection"),
    ({"a": 1, "b": 2}, {"a": "x", "b": "x"}, "invalid_selection"),
    ({"a": 1}, {"a": "x", "private-payload": "y"}, "invalid_selection"),
    ({"a": 1}, {"a": "x", "later": None}, "invalid_command"),
    ({"a": 1}, {"a": "x", "later": []}, "invalid_command"),
    ({"a": 1}, {"a": "x", "later": {"x": "y"}}, "invalid_command"),
    ([], {}, "invalid_command"), ({}, [], "invalid_command"),
    ({str(n): n for n in range(1025)}, {}, "size_limit"),
    ({}, {str(n): "x" for n in range(1025)}, "size_limit"),
    ({"a": "v" * 65536}, {}, "size_limit"),
    ({"a": [0] * 16378}, {}, "size_limit"),
    ({"a": nested(15)}, {}, "size_limit"),
    ({"": "v" * (65537 - len(b'{"kind":"json","value":{"":""}}'))}, {}, "size_limit"),
    ({"a": "v" * 33000}, {"a": "n" * 33000}, "size_limit"),
])
def test_admissible_leaf_failures_retain_null_outputs_and_recover_explicitly(
        tmp_path, monkeypatch, value, names, error):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = accepted(runtime, "composition.create", {"name": "Correction"})["refs"]["composition"]
        code = publish_code(runtime, root, Path(rename.__file__))
        definition = put(runtime, rename.rename_definition(code))
        node = edit(runtime, root, [add("rename", definition, {
            "input": tagged(value), "names": tagged(names)})])["rename"]
        before = database_rows(runtime)
        calls = observe_leaves(runtime, monkeypatch)
        assert preview(runtime, node)["error"] == {
            "code": error, "message": MESSAGE, "refs": [], "evidence": []}
        assert database_rows(runtime) == before and not execution_rows(runtime)
        failed_command = request(runtime, node, "failed-rename")
        result = runtime.invoke(failed_command)
        assert result["disposition"] == "accepted" and result["error"] is None
        failure = runtime.inspect(result["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"] == {"code": error, "message": MESSAGE, "refs": [], "evidence": []}
        assert "private-payload" not in str(failure["error"])
        assert failure["inputs"] == {"input": {"value": tagged(value), "sources": []},
                                      "names": {"value": tagged(names), "sources": []}}
        assert len(execution_rows(runtime)) == 1 and len(calls) == 2
        count = len(calls)
        assert runtime.invoke(failed_command) == result and len(calls) == count
        correction = request(runtime, node, "corrected-rename", {
            "input": tagged({"a": 1, "keep": False}), "names": tagged({"a": "new"})})
        corrected = runtime.invoke(correction)
        assert corrected["error"] is None
        successful = runtime.inspect(corrected["refs"]["execution"])["body"]
        assert successful["status"] == "succeeded" and successful["error"] is None
        assert successful["outputs"]["value"]["value"] == tagged({"new": 1, "keep": False})
        assert runtime.inspect(result["refs"]["execution"])["body"] == failure
        assert runtime.read(saved_request(result))["error"]["code"] == "execution_unsuccessful"
        assert len(execution_rows(runtime)) == 2
        before_close = database_rows(runtime)
    with open_workspace(workspace) as runtime:
        calls = observe_leaves(runtime, monkeypatch)
        assert database_rows(runtime) == before_close
        assert runtime.inspect(result["refs"]["execution"])["body"] == failure
        assert runtime.inspect(corrected["refs"]["execution"])["body"] == successful
        assert runtime.read(saved_request(result))["error"]["code"] == "execution_unsuccessful"
        assert runtime.read(saved_request(corrected)) == successful["outputs"]["value"]
        assert runtime.invoke(failed_command) == result
        assert runtime.invoke(correction) == corrected
        assert not calls and database_rows(runtime) == before_close


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"),
                                        ("artifact_sha256", "invalid_version")])
def test_real_capture_and_artifact_mismatches_refuse_publication(host, field, error):
    runtime, _, code = host
    body = rename.rename_definition(code)
    body["implementation"]["code"][field] = "b" * 64
    before = database_rows(runtime)
    result = runtime.invoke({"id": "bad-pin", "op": "definition.put", "args": {"body": body}})
    assert result["disposition"] == "rejected" and result["refs"] == {}
    assert result["error"]["code"] == error
    after = database_rows(runtime)
    assert {k: v for k, v in after.items() if k not in ("commands", "receipts")} == {
        k: v for k, v in before.items() if k not in ("commands", "receipts")}
    assert not execution_rows(runtime)


def test_documented_python_examples_use_installed_candidate():
    guide = (ROOT / "docs/json-rename.md").read_text(encoding="utf-8")
    blocks = guide.split("```python\n")[1:]
    assert len(blocks) == 2
    for block in blocks:
        exec(compile(block.split("```", 1)[0], "docs/json-rename.md", "exec"),
             {"execution_ref": {"workspace": "example", "object": "saved-execution"}})
