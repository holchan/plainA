"""Literal type oracles and installed-wheel Runtime/FileStore workflows.

Run this file as a script to build and test an isolated wheel target. The shared
dependency environment is used only for Python, pytest and the build backend.
"""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import uuid

import pytest

if __name__ != "__main__":
    from plaina import json_type, node_library
    from plaina.api import ApiError
    from plaina.definitions import text_definition
    from plaina.runtime import open_workspace
    from plaina.serialization import Limits, encode_json
    from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
if __name__ != "__main__":
    LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
MESSAGE = "JSON type inspection rejected the request"


def j(value):
    return {"kind": "json", "value": value}


def t(value):
    return {"kind": "text", "value": value}


def command(runtime, operation, args):
    receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": operation, "args": args})
    assert receipt["disposition"] == "accepted" and receipt["error"] is None, receipt
    return receipt


def rows(runtime):
    """Read canonical storage independently of Runtime's result presentation."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: db.execute('SELECT * FROM "' + name + '"').fetchall() for (name,) in tables}


def count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM executions").fetchone()[0]


def publish(runtime, root, module, data=None):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Run the isolated wheel bootstrap in this file"
    if data is None:
        data = Path(module.__file__).read_bytes()
        file = command(runtime, "file.reference", {
            "owner": root, "path": str(Path(module.__file__).resolve())})["refs"]["file"]
    else:
        file = command(runtime, "file.create", {"owner": root,
            "relative_path": "revised-type.py", "content": data.decode("utf-8"),
            "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == t(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    assert runtime.inspect(ref)["body"] == body
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
        "edits": edits})["refs"]


def add(key, definition, settings=None, text=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if text is not None:
        child["initial_state"] = {"text": text}
    return {"kind": "add", "child": child}


def wire(source, target, port="input"):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def submit(runtime, call):
    receipt = runtime.invoke(call)
    assert receipt["disposition"] == "accepted" and receipt["error"] is None, receipt
    return receipt


def evidence(runtime, receipt):
    return runtime.inspect(receipt["refs"]["execution"])["body"]


def saved(runtime, receipt):
    return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"],
                         "port": "value"})


def state(runtime, node, text):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": text}})
    return runtime.inspect(node)["body"]["state_revision"]


def workflow(runtime, document):
    root = command(runtime, "composition.create", {"name": "Inspect JSON type"})["refs"]["composition"]
    codes = {name: publish(runtime, root, module) for name, module in {
        "type": json_type, "library": node_library,
        "text": importlib.import_module("plaina.text")}.items()}
    definitions = {
        "source": put(runtime, text_definition(codes["text"])),
        "decode": put(runtime, node_library.node_definition(codes["library"], "decode_json")),
        "type": put(runtime, json_type.type_definition(codes["type"])),
        "template": put(runtime, text_definition(codes["text"], "template"))}
    assert count(runtime) == 0
    nodes = edit(runtime, root, [add("source", definitions["source"], text=document),
        add("decode", definitions["decode"]), add("type", definitions["type"]),
        add("template", definitions["template"], {"values": j({})})])
    assert count(runtime) == 0
    edit(runtime, root, [wire("source", "decode"), wire("decode", "type"),
                         wire("type", "template", "pattern")])
    assert count(runtime) == 0
    return root, nodes, definitions, codes


@pytest.mark.parametrize("value,expected", [
    (None, "null"), (False, "boolean"), (True, "boolean"), (0, "integer"),
    (-42, "integer"), (0.0, "number"), (-0.0, "number"), (1.25, "number"),
    ("", "string"), ("caf\u00e9\U0001f680", "string"), ([], "array"), ({}, "object"),
    ([None, False, 0, 0.0, "", [], {}], "array"),
    ({"kind": "ref", "value": {"workspace": "absent", "object": "unreadable"}}, "object"),
    ({"$ref": "absent/file", "__proto__": {"a.b": {"a/b": [False]}}}, "object"),
])
def test_literal_independent_labels_and_tagged_entrypoint(value, expected):
    original = deepcopy(value)
    assert json_type.value_type(value) == expected
    assert json_type.execute_type(None, {"input": {"value": j(value), "sources": []}}) == {
        "value": t(expected)}
    assert value == original


INVALID = [(1,), b"secret", {1: "secret"}, object(), float("nan"),
           float("inf"), float("-inf")]
@pytest.mark.parametrize("value", INVALID + [
    type("ListSubclass", (list,), {})([1]), type("DictSubclass", (dict,), {})(x=1),
    type("StringSubclass", (str,), {})("secret"), type("IntSubclass", (int,), {})(1),
    type("FloatSubclass", (float,), {})(1.0),
    {type("KeySubclass", (str,), {})("secret"): 1},
])
def test_unsupported_values_and_subclasses_are_refused_in_full(value):
    for request_value in (value, ["valid", value], {"used": 1, "later": value}):
        with pytest.raises(ApiError) as caught:
            json_type.value_type(request_value)
        assert caught.value.error == {"code": "invalid_command", "message": MESSAGE,
                                      "refs": [], "evidence": []}


@pytest.mark.parametrize("value", ["\ud800", "\udfff", {"\ud800": 0},
                                  ["valid", {"later": "secret\udfff"}]])
def test_invalid_unicode_is_sanitized_even_in_later_members(value):
    with pytest.raises(ApiError) as caught:
        json_type.value_type(value)
    assert caught.value.error == {"code": "invalid_utf8", "message": MESSAGE,
                                  "refs": [], "evidence": []}


def test_cycles_are_refused_but_repeated_acyclic_members_are_valid():
    array = []
    array.append(array)
    obj = {}
    obj["self"] = obj
    for value in (array, obj):
        with pytest.raises(ApiError) as caught:
            json_type.value_type(value)
        assert caught.value.error["code"] == "invalid_command"
    shared = [1, False]
    assert json_type.value_type([shared, shared]) == "array"


def nested(depth):
    result = 0
    for _ in range(depth):
        result = [result]
    return result


@pytest.mark.parametrize("accepted,refused,label", [
    ("x" * 65524, "x" * 65525, "string"),
    ("\u00e9" * 32762, "\u00e9" * 32762 + "x", "string"),
    (nested(15), nested(16), "array"),
    ([0] * 16381, [0] * 16382, "array"),
], ids=["ascii-bytes", "utf8-bytes", "depth", "value-count"])
def test_inclusive_request_limits_and_one_over_refusals(accepted, refused, label):
    # This independent JSON representation includes the request envelope.
    if label == "string":
        assert len(json.dumps({"value": accepted}, ensure_ascii=False,
                              separators=(",", ":")).encode("utf-8")) == 65536
    assert json_type.value_type(accepted) == label
    assert encode_json(t(label), limits=LIMITS) == ('{"kind":"text","value":"' + label + '"}').encode()
    with pytest.raises(ApiError) as caught:
        json_type.value_type(refused)
    assert caught.value.error == {"code": "size_limit", "message": MESSAGE,
                                  "refs": [], "evidence": []}


def test_huge_integer_is_a_sanitized_size_refusal():
    with pytest.raises(ApiError) as caught:
        json_type.value_type(1 << 300000)
    assert caught.value.error["code"] == "size_limit"


@pytest.mark.parametrize("inputs", [None, {}, {"input": None}, {"input": {"value": None}},
    {"input": {"value": t("not JSON")}}, {"input": {"value": {"kind": "json"}}},
    {"input": {"value": {"kind": "json", "value": 0, "extra": "secret"}}}])
def test_malformed_entrypoint_inputs_have_public_sanitized_errors(inputs):
    with pytest.raises(ApiError) as caught:
        json_type.execute_type(None, inputs)
    assert caught.value.error == {"code": "invalid_command", "message": MESSAGE,
                                  "refs": [], "evidence": []}


def test_definition_is_detached_and_matches_existing_port_schemas():
    code = {"source": {"workspace": "absent", "object": "unreadable"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = json_type.type_definition(code)
    assert body["ports"] == node_library.node_definition(code, "encode_json")["ports"]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**code, "entrypoint": "execute_type"}}
    body["ports"][0]["type"].clear()
    body["implementation"]["code"]["source"].clear()
    assert code == original
    assert json_type.type_definition(code)["ports"] == node_library.node_definition(code, "encode_json")["ports"]


def test_installed_candidate_bytes_and_real_artifact_identity(tmp_path):
    for module in (json_type, node_library, importlib.import_module("plaina.text")):
        candidate = ROOT / "src/plaina" / Path(module.__file__).name
        assert Path(module.__file__).resolve() != candidate.resolve()
        assert Path(module.__file__).read_bytes() == candidate.read_bytes()
    with open_workspace(tmp_path / "identity") as runtime:
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact is not None
        if os.environ.get("PLAINA_TYPE_WHEEL"):
            assert artifact == hashlib.sha256(Path(os.environ["PLAINA_TYPE_WHEEL"]).read_bytes()).hexdigest()


@pytest.mark.parametrize("document,value,label", [
    ("null", None, "null"), ("false", False, "boolean"), ("0", 0, "integer"),
    ("0.0", 0.0, "number"), ('""', "", "string"), ("[]", [], "array"), ("{}", {}, "object"),
    ('{"$ref":"unreadable/file"}', {"$ref": "unreadable/file"}, "object"),
])
def test_editable_text_decode_type_template_and_exact_retained_observations(tmp_path, document, value, label):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, nodes, definitions, codes = workflow(runtime, document)
        before, budgets = rows(runtime), runtime.describe()["limits"]
        for node in (nodes["type"], nodes["template"]):
            assert runtime.evaluate({"node": node, "port": "value"})["value"] == t(label)
        assert rows(runtime) == before and count(runtime) == 0
        receipt = submit(runtime, request(runtime, nodes["type"], "retain-type"))
        execution = evidence(runtime, receipt)
        sources = [{"kind": "state", "ref": nodes["source"], "revision": "s0"},
                   {"kind": "definition", **definitions["source"]},
                   {"kind": "definition", **definitions["decode"]}]
        assert execution["inputs"] == {"input": {"value": j(value), "sources": sources}}
        assert type(execution["inputs"]["input"]["value"]["value"]) is type(value)
        assert execution["definition"] == definitions["type"]
        assert execution["status"] == "succeeded" and execution["error"] is None
        assert execution["outputs"] == {"value": {"value": t(label), "sources": sources + [
            {"kind": "definition", **definitions["type"]}]}}
        assert saved(runtime, receipt) == execution["outputs"]["value"]
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            for code in codes.values():
                source, = db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                                    (code["sha256"], code["artifact_sha256"])).fetchone()
                assert hashlib.sha256(source).hexdigest() == code["sha256"]
        assert count(runtime) == 1 and runtime.describe()["limits"] == budgets
    with open_workspace(workspace) as runtime:
        assert evidence(runtime, receipt) == execution
        assert saved(runtime, receipt) == execution["outputs"]["value"]


def test_later_state_and_code_edits_only_affect_fresh_runs(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, nodes, definitions, codes = workflow(runtime, "false")
        original_call = request(runtime, nodes["type"], "original")
        original = submit(runtime, original_call)
        old = evidence(runtime, original)
        assert saved(runtime, original)["value"] == t("boolean")
        revision = state(runtime, nodes["source"], "0.0")
        # An editable definition revision makes an observable change, rather than
        # merely changing a comment or relying on an imported helper's globals.
        data = Path(json_type.__file__).read_bytes().replace(b'float: "number"', b'float: "edited-number"')
        assert data != Path(json_type.__file__).read_bytes()
        revised_code = publish(runtime, root, json_type, data)
        revised = put(runtime, json_type.type_definition(revised_code))
        edit(runtime, root, [{"kind": "adopt", "child": "type", "definition": revised}])
        snapshot = rows(runtime)
        assert runtime.evaluate({"node": nodes["template"], "port": "value"})["value"] == t("edited-number")
        assert rows(runtime) == snapshot and count(runtime) == 1
        later = submit(runtime, request(runtime, nodes["type"], "fresh"))
        fresh = evidence(runtime, later)
        assert fresh["definition"] == revised and fresh["definition"] != definitions["type"]
        assert fresh["inputs"]["input"]["value"] == j(0.0)
        assert fresh["inputs"]["input"]["sources"][0] == {
            "kind": "state", "ref": nodes["source"], "revision": revision}
        assert saved(runtime, later)["value"] == t("edited-number")
        assert evidence(runtime, original) == old and saved(runtime, original)["value"] == t("boolean")
        assert count(runtime) == 2
    with open_workspace(workspace) as runtime:
        def unexpected_evaluation(*args, **kwargs):
            pytest.fail("Saved reads and accepted replay must not evaluate leaves")
        monkeypatch.setattr(runtime, "_leaf", unexpected_evaluation)
        snapshot = rows(runtime)
        assert runtime.invoke(original_call) == original
        assert evidence(runtime, original) == old and evidence(runtime, later) == fresh
        assert saved(runtime, original) == old["outputs"]["value"]
        assert saved(runtime, later) == fresh["outputs"]["value"]
        assert rows(runtime) == snapshot and count(runtime) == 2


def test_leaf_size_failure_correction_and_reopen_preserve_both_outcomes(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    # Decode JSON accepts this document under its own existing limits. The new
    # leaf must reject it inside an accepted execution, not at command admission.
    with open_workspace(workspace) as runtime:
        root, nodes, definitions, _ = workflow(runtime, '"' + "x" * 65525 + '"')
        call = request(runtime, nodes["type"], "too-large")
        receipt = submit(runtime, call)
        failed = evidence(runtime, receipt)
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["definition"] == definitions["type"]
        assert failed["inputs"]["input"]["value"] == j("x" * 65525)
        assert failed["error"] == {"code": "size_limit", "message": MESSAGE, "refs": [], "evidence": []}
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        revision = state(runtime, nodes["source"], "{}")
        assert count(runtime) == 1
        success = submit(runtime, request(runtime, nodes["type"], "corrected"))
        corrected = evidence(runtime, success)
        assert corrected["status"] == "succeeded" and saved(runtime, success)["value"] == t("object")
        assert corrected["inputs"]["input"]["sources"][0]["revision"] == revision
        assert evidence(runtime, receipt) == failed and count(runtime) == 2
    with open_workspace(workspace) as runtime:
        def unexpected_evaluation(*args, **kwargs):
            pytest.fail("Failure replay or saved reads reevaluated code")
        monkeypatch.setattr(runtime, "_leaf", unexpected_evaluation)
        snapshot = rows(runtime)
        assert runtime.invoke(call) == receipt
        assert evidence(runtime, receipt) == failed and evidence(runtime, success) == corrected
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, success) == corrected["outputs"]["value"]
        assert rows(runtime) == snapshot


def test_missing_or_wrong_input_is_refused_without_an_occurrence(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Type admission"})["refs"]["composition"]
        definition = put(runtime, json_type.type_definition(publish(runtime, root, json_type)))
        node = edit(runtime, root, [add("type", definition)])["type"]
        for inputs, error in (({}, "missing_port"), ({"input": t("secret")}, "invalid_command")):
            receipt = runtime.invoke(request(runtime, node, uuid.uuid4().hex, inputs))
            assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert count(runtime) == 0


def run_process(args, cwd, environment=None):
    result = subprocess.run(args, cwd=cwd, env=environment, capture_output=True, text=True,
        encoding="utf-8", timeout=600,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    print(result.stdout, end="", flush=True)
    if result.stderr:
        print(result.stderr, file=sys.stderr, end="", flush=True)
    if result.returncode:
        raise SystemExit(result.returncode)


def test_documented_composition_and_correction_example(tmp_path):
    guide = (ROOT / "docs/json-type.md").read_text(encoding="utf-8")
    example = guide.split("```python\n", 1)[1].split("```", 1)[0]
    run_process([sys.executable, "-B", "-c", example], tmp_path)


if __name__ == "__main__":
    scratch_root = Path("C:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())
    scratch_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="plaina-json-type-", dir=scratch_root) as temporary:
        scratch = Path(temporary)
        source, wheels, target = scratch / "source", scratch / "wheels", scratch / "target"
        shutil.copytree(ROOT / "src", source / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
        for name in ("pyproject.toml", "README.md"):
            shutil.copyfile(ROOT / name, source / name)
        wheels.mkdir()
        run_process([sys.executable, "-B", "-c",
            "from setuptools.build_meta import build_wheel; build_wheel('../wheels')"], source)
        wheel, = wheels.glob("*.whl")
        run_process([sys.executable, "-B", "-m", "pip", "install", "--no-deps", "--no-compile",
                     "--target", str(target), str(wheel)], scratch)
        runtime_temp = scratch / "runtime"
        runtime_temp.mkdir()
        environment = dict(os.environ, PYTHONPATH=str(target), PLAINA_TYPE_WHEEL=str(wheel),
                           PYTHONDONTWRITEBYTECODE="1", TEMP=str(runtime_temp), TMP=str(runtime_temp))
        print("Installed source SHA256:", hashlib.sha256((target / "plaina/json_type.py").read_bytes()).hexdigest())
        print("Wheel SHA256:", hashlib.sha256(wheel.read_bytes()).hexdigest())
        suites = sys.argv[1:] or ["tests/test_json_type.py"]
        args = [sys.executable, "-m", "pytest", *suites, "-q"]
        print("Command:", subprocess.list2cmdline(args), flush=True)
        run_process(args, ROOT, environment)
