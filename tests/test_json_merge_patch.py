"""RFC 7396 oracles and retained installed-package request workflows."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib.metadata
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import uuid
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest

from plaina import json_merge_patch, node_library, text
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
DOCUMENT = {"options": {"seed": 7, "temperature": 0.2}, "keep": False, "obsolete": 1}
PATCH = {"options": {"temperature": 0}, "obsolete": None, "new": [1, 2]}
RESULT = {"options": {"seed": 7, "temperature": 0}, "keep": False, "new": [1, 2]}
MESSAGE = "JSON Merge Patch rejected the request"
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def run_process(args, cwd, env=None):
    result = subprocess.run([str(arg) for arg in args], cwd=cwd, env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="session", autouse=True)
def installed_candidate(tmp_path_factory):
    """Independently compare wheel identity and shipped bytes with this candidate."""
    scratch = tmp_path_factory.mktemp("merge-patch-wheel")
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
    evidence = json.loads(run_process([sys.executable, "-B", "-c", '''
import hashlib, json
from pathlib import Path
from plaina import json_merge_patch, node_library, text
from plaina.runtime import open_workspace
with open_workspace("probe") as runtime:
    print(json.dumps({"artifact": runtime.describe()["artifact_sha256"], "modules": {
        m.__name__: {"file": m.__file__, "sha256": hashlib.sha256(Path(m.__file__).read_bytes()).hexdigest()}
        for m in (json_merge_patch, node_library, text)}}))
'''], scratch, env))
    assert evidence["artifact"] == artifact
    for name, module in evidence["modules"].items():
        candidate = ROOT / "src" / "plaina" / (name.rsplit(".", 1)[1] + ".py")
        assert Path(module["file"]).is_relative_to(target)
        assert module["sha256"] == hashlib.sha256(candidate.read_bytes()).hexdigest()
    # The behavioral test host must also use installed candidate bytes.
    for module in (json_merge_patch, node_library, text):
        assert not Path(module.__file__).is_relative_to(ROOT / "src")
        assert Path(module.__file__).read_bytes() == (
            ROOT / "src" / "plaina" / Path(module.__file__).name).read_bytes()
    for candidate in (ROOT / "src" / "plaina").rglob("*.py"):
        relative = candidate.relative_to(ROOT / "src" / "plaina")
        assert (Path(json_merge_patch.__file__).parent / relative).read_bytes() == candidate.read_bytes()
    receipt = json.loads(importlib.metadata.distribution("plaina").read_text("direct_url.json"))
    host_wheel = Path(url2pathname(urlsplit(receipt["url"]).path))
    host_artifact = hashlib.sha256(host_wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == host_artifact
    with open_workspace(scratch / "host-identity") as runtime:
        assert runtime.describe()["artifact_sha256"] == host_artifact
    (scratch / "provenance.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")


def tagged(value):
    return {"kind": "json", "value": value}


def command(runtime, op, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": op, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    assert receipt["error"] is None
    return receipt


def image(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return tuple(db.iterdump())


def count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM executions").fetchone()[0]


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]


def set_text(runtime, node, value):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": value}})


def output(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def request(runtime, node, identity):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": {}, "parent": None}}


def workflow(runtime):
    assert isinstance(runtime.sources, FileStore)
    root = command(runtime, "composition.create", {"name": "Nested request"})["refs"]["composition"]
    records = {}
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None
    for name, module in (("patch", json_merge_patch), ("library", node_library), ("text", text)):
        data = Path(module.__file__).read_bytes()
        file = command(runtime, "file.create", {"owner": root,
            "relative_path": Path(module.__file__).name, "content": data.decode("utf-8"),
            "encoding": "utf-8", "immutable": True})["refs"]["file"]
        capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
            "kind": "text", "value": data.decode("utf-8")}
        records[name] = {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
                         "artifact_sha256": artifact, "entrypoint": "unused"}
    bodies = {"patch": json_merge_patch.patch_definition(records["patch"]),
              "text": text_definition(records["text"])}
    for op in ("decode_json", "select", "encode_json"):
        bodies[op] = node_library.node_definition(records["library"], op)
    definitions = {}
    for name, body in bodies.items():
        ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
        definitions[name] = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}
    edits = []
    for key, kind, settings, state in (
        ("document_text", "text", {}, {"text": json.dumps(DOCUMENT)}),
        ("patch_text", "text", {}, {"text": json.dumps(PATCH)}),
        ("document_decode", "decode_json", {}, None), ("patch_decode", "decode_json", {}, None),
        ("patch", "patch", {}, None),
        ("select", "select", {"path": tagged(["options", "seed"])}, None),
        ("encode", "encode_json", {}, None),
    ):
        child = {"key": key, "definition": definitions[kind], "settings": settings}
        if state is not None:
            child["initial_state"] = state
        edits.append({"kind": "add", "child": child})
    bindings = []
    for source, target, port in (
        ("document_text", "document_decode", "input"), ("patch_text", "patch_decode", "input"),
        ("document_decode", "patch", "document"), ("patch_decode", "patch", "patch"),
        ("patch", "select", "input"), ("patch", "encode", "input"),
    ):
        binding = {"source": {"child": source, "port": "value"},
                   "target": {"child": target, "port": port}, "order": 0, "read": "current"}
        bindings.append(binding)
        edits.append({"kind": "connect", "binding": binding})
    nodes = edit(runtime, root, edits)
    assert count(runtime) == 0
    return root, nodes, definitions, records, bindings


def sources(runtime, nodes, definitions, producer):
    return [{"kind": "state", "ref": nodes[producer + "_text"],
             "revision": runtime.inspect(nodes[producer + "_text"])["body"]["state_revision"]},
            {"kind": "definition", **definitions["text"]},
            {"kind": "definition", **definitions["decode_json"]}]


def refused(document, patch, code="size_limit"):
    with pytest.raises(ApiError) as failure:
        json_merge_patch.merge_patch(document, patch)
    assert failure.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}
    assert failure.value.__cause__ is None


def test_recursive_request_deletion_literal_keys_and_opaque_references():
    assert json_merge_patch.merge_patch(DOCUMENT, PATCH) == RESULT
    document = {"a.b": {"x/y": 1, "keep": False}, "": 9, "__proto__": [1],
                "$ref": "unopened", "ref": {"kind": "ref", "value": {"object": "absent"}}}
    patch = {"a.b": {"x/y": None, "added": 2}, "": None, "__proto__": [None, 2],
             "missing": None, "ref": {"value": {"workspace": "also-absent"}}}
    before = deepcopy((document, patch))
    assert json_merge_patch.merge_patch(document, patch) == {
        "a.b": {"keep": False, "added": 2}, "__proto__": [None, 2], "$ref": "unopened",
        "ref": {"kind": "ref", "value": {"object": "absent", "workspace": "also-absent"}}}
    assert (document, patch) == before


@pytest.mark.parametrize("document,patch,expected", [
    ({"a": 1}, None, None), ({"a": 1}, [None, {"x": 2}], [None, {"x": 2}]),
    ({"a": 1}, False, False), ([1, 2], "literal", "literal"),
    (5, {"a": None}, {}), (5, {}, {}), ({"a": None}, {}, {"a": None}),
    ({"a": {"b": 1, "c": 2}}, {"a": {"b": None}}, {"a": {"c": 2}}),
    ({"a": [1, 2]}, {"a": {"b": None, "c": 3}}, {"a": {"c": 3}}),
    ({"a": {"b": 1}}, {"a": []}, {"a": []}),
    ({}, {"a": {"b": {"c": None}}}, {"a": {"b": {}}}),
])
def test_root_replacement_and_object_conversion(document, patch, expected):
    assert json_merge_patch.merge_patch(document, patch) == expected


def test_detached_results_preserve_exact_numbers_unicode_and_shared_values():
    shared = [9007199254740993, 1.0, -0.0, 0.0, "\r\n\x00\u00e9\U0001f680"]
    document = {"one": shared, "two": shared, "options": {"seed": 7}}
    patch = {"options": {"new": [1]}, "cafe\u0301": "caf\u00e9"}
    result = json_merge_patch.merge_patch(document, patch)
    other = json_merge_patch.merge_patch(document, patch)
    assert result["one"] == shared
    assert [type(x) for x in result["one"][:4]] == [int, float, float, float]
    assert math.copysign(1, result["one"][2]) == -1
    assert math.copysign(1, result["one"][3]) == 1
    result["one"].append(9)
    result["options"]["new"].append(2)
    shared.append(8)
    patch["options"]["new"].append(3)
    assert other["one"] == other["two"] == [9007199254740993, 1.0, -0.0, 0.0, "\r\n\x00\u00e9\U0001f680"]
    assert result["two"] == other["two"]
    assert other["options"] == {"seed": 7, "new": [1]}
    assert other["cafe\u0301"] == "caf\u00e9"


def test_complete_operands_reject_discarded_invalid_data_and_later_members():
    cycle = {}
    cycle["self"] = cycle
    invalid = [cycle, {1: 2}, (), set(), b"bytes", float("nan"), float("inf"), float("-inf")]
    for base in (dict, list, str, int, float):
        invalid.append(type("Subclass", (base,), {})())
    invalid.append({type("StringKey", (str,), {})("key"): 1})
    for bad in invalid:
        refused({"secret": bad}, {"secret": None}, "invalid_command")
        refused(bad, None, "invalid_command")
        refused({"first": 1}, {"first": 2, "later": bad}, "invalid_command")
        document = {"first": {"old": [1]}}
        patch = {"first": {"old": None}, "later": bad}
        refused(document, patch, "invalid_command")
        assert document == {"first": {"old": [1]}}
        assert patch["first"] == {"old": None}
    for bad in ("\ud800", {"\udfff": 1}):
        refused({"secret": bad}, {"secret": None}, "invalid_utf8")
        refused({}, {"first": 2, "later": bad}, "invalid_utf8")
    refused({"secret": 10**5000}, None)
    refused({}, {"secret": 1 << 262145})


def test_combined_and_tagged_output_exact_byte_boundaries():
    # Independent literal wire-size oracles, including both wrappers.
    assert len(b'{"document":{"x":""},"patch":{}}') == 32
    assert len(b'{"kind":"json","value":{"x":""}}') == 32
    exact = {"x": "x" * 65504}
    assert json_merge_patch.merge_patch(exact, {}) == exact
    refused({"x": "x" * 65505}, {})
    # Operands fit individually, but their complete request is 65537 bytes.
    assert json_merge_patch.merge_patch({"x": "a" * 32749}, {"x": "b" * 32749}) == {"x": "b" * 32749}
    refused({"x": "a" * 32749}, {"x": "b" * 32750})
    # Object replacement of a scalar leaves a smaller request than tagged output.
    exact = "\u00e9" * 32755
    assert len(encode_json({"document": 0, "patch": exact}, limits=LIMITS)) == 65535
    assert len(encode_json(tagged(exact), limits=LIMITS)) == 65536
    assert json_merge_patch.merge_patch(0, exact) == exact
    # Request fits exactly; tagged output is one byte over and must be refused.
    assert len(encode_json({"document": 0, "patch": exact + "x"}, limits=LIMITS)) == 65536
    refused(0, exact + "x")


def test_complete_request_and_output_value_and_assembled_depth_boundaries():
    # Request and tagged result: root, two keys, two values, x key and array = 7.
    exact = {"x": [0] * 16377}
    assert json_merge_patch.merge_patch(exact, {}) == exact
    assert json_merge_patch.merge_patch({}, exact) == exact
    refused({"x": [0] * 16378}, {})
    refused({}, {"x": [0] * 16378})
    # Shared keys do not excuse counting overwritten values in both operands.
    assert json_merge_patch.merge_patch({"x": [0] * 8187}, {"x": [1] * 8188}) == {"x": [1] * 8188}
    refused({"x": [0] * 8188}, {"x": [1] * 8188})
    nested = 0
    for _ in range(14):
        nested = [nested]
    document = {"x": nested}
    assert json_merge_patch.merge_patch(document, {"new": {}}) == {**document, "new": {}}
    assert json_merge_patch.merge_patch({}, document) == document
    # This payload fits by itself at 16 levels. Assembling the complete request
    # or tagged result adds a level, so it must not produce any output.
    deeper = {"x": [nested]}
    encode_json(deeper, limits=LIMITS)
    refused(deeper, {})
    refused({}, deeper)
    refused(deeper, None)  # Discarding the over-depth operand cannot bypass it.


def test_declaration_is_detached_pure_and_performs_no_io(tmp_path, monkeypatch):
    with open_workspace(tmp_path / "workspace") as runtime:
        _, _, definitions, records, _ = workflow(runtime)
        before = image(runtime)
        code = records["patch"]
        original = deepcopy(code)
        # Reading or writing a file during declaration construction is a defect.
        def no_io(*args, **kwargs):
            pytest.fail("Declaration construction attempted I/O")
        with monkeypatch.context() as patcher:
            patcher.setattr("builtins.open", no_io)
            patcher.setattr("io.open", no_io)
            body = json_merge_patch.patch_definition(code)
        generic = node_library.node_definition(records["library"], "decode_json")["ports"][-1]["type"]
        assert body["ports"] == [
            *[{"id": name, "direction": "in", "mode": "value", "type": generic,
               "cardinality": "one"} for name in ("document", "patch")],
            {"id": "run", "direction": "in", "mode": "action", "type": {"type": "null"}, "cardinality": "one"},
            {"id": "value", "direction": "out", "mode": "value", "type": generic, "cardinality": "one"}]
        for op in ("select", "encode_json"):
            assert node_library.node_definition(records["library"], op)["ports"][0]["type"] == generic
        assert body["defaults"] == {}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["implementation"] == {"kind": "python", "code": {**original, "entrypoint": "execute_patch"}}
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "text"
        body["implementation"]["code"]["source"]["object"] = "changed"
        assert code == original
        code["source"]["object"] = "caller edit"
        assert runtime.inspect(definitions["patch"]["ref"])["body"] == json_merge_patch.patch_definition(original)
        assert image(runtime) == before


def test_editable_nested_request_retains_observations_code_topology_and_results(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, nodes, definitions, records, bindings = workflow(runtime)
        before = image(runtime)
        assert runtime.evaluate({"node": nodes["patch"], "port": "value"})["value"] == tagged(RESULT)
        assert runtime.evaluate({"node": nodes["select"], "port": "value"})["value"] == tagged(7)
        assert runtime.evaluate({"node": nodes["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '{"keep":false,"new":[1,2],"options":{"seed":7,"temperature":0}}'}
        assert image(runtime) == before
        assert count(runtime) == 0
        original_request = request(runtime, nodes["patch"], "original-patch")
        receipt = runtime.invoke(original_request)
        assert receipt["error"] is None
        saved = runtime.read(output(receipt))
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["dispatch"] == "not_dispatched"
        assert execution["definition"] == definitions["patch"]
        document_sources = sources(runtime, nodes, definitions, "document")
        patch_sources = sources(runtime, nodes, definitions, "patch")
        assert execution["inputs"] == {
            "document": {"value": tagged(DOCUMENT), "sources": document_sources},
            "patch": {"value": tagged(PATCH), "sources": patch_sources}}
        assert saved == {"value": tagged(RESULT), "sources": document_sources + [
            patch_sources[0], {"kind": "definition", **definitions["patch"]}]}
        assert execution["outputs"] == {"value": saved}
        closure = runtime.inspect(execution["closure"])["body"]
        assert closure["nodes"][nodes["patch"]["object"]]["definition"]["implementation"]["code"] == {
            **records["patch"], "entrypoint": "execute_patch"}
        assert closure["nodes"][root["object"]]["definition"]["implementation"]["bindings"] == bindings
        changed_patch = {**PATCH, "options": {"temperature": 1}}
        set_text(runtime, nodes["patch_text"], json.dumps(changed_patch))
        changed_result = {**RESULT, "options": {"seed": 7, "temperature": 1}}
        assert runtime.evaluate({"node": nodes["patch"], "port": "value"})["value"] == tagged(changed_result)
        assert count(runtime) == 1
        second = runtime.invoke(request(runtime, nodes["patch"], "changed-patch"))
        assert second["error"] is None
        second_execution = runtime.inspect(second["refs"]["execution"])["body"]
        assert second_execution["inputs"]["patch"] == {
            "value": tagged(changed_patch), "sources": sources(runtime, nodes, definitions, "patch")}
        fresh = runtime.read(output(second))
        assert fresh["value"] == tagged(changed_result)
        assert runtime.read(output(receipt)) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
    with open_workspace(workspace) as runtime:
        before = image(runtime)
        assert runtime.read(output(receipt)) == saved
        assert runtime.read(output(second)) == fresh
        assert runtime.invoke(original_request) == receipt
        assert count(runtime) == 2
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.inspect(second["refs"]["execution"])["body"] == second_execution
        assert image(runtime) == before


@pytest.mark.parametrize("bad_document,bad_patch", [
    (json.dumps(DOCUMENT), '{"options":{"temperature":1},"later":' + '[' * 15 + '0' + ']' * 15 + '}'),
    ('{"x":"' + 'a' * 32768 + '"}', '{"x":"' + 'b' * 32768 + '"}'),
], ids=["over-depth-later-member", "combined-budget"])
def test_failed_occurrence_and_corrected_producers_preserve_evidence(tmp_path, bad_document, bad_patch):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        _, nodes, definitions, _, _ = workflow(runtime)
        set_text(runtime, nodes["document_text"], bad_document)
        set_text(runtime, nodes["patch_text"], bad_patch)
        before = image(runtime)
        assert "error" in runtime.evaluate({"node": nodes["patch"], "port": "value"})
        assert image(runtime) == before
        assert count(runtime) == 0
        failed_request = request(runtime, nodes["patch"], "failed-patch")
        receipt = runtime.invoke(failed_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": "size_limit", "message": MESSAGE, "refs": [], "evidence": []}
        assert failed["dispatch"] == "not_dispatched"
        assert runtime.read(output(receipt))["error"]["code"] == "execution_unsuccessful"
        assert failed["inputs"] == {
            "document": {"value": tagged(json.loads(bad_document)),
                         "sources": sources(runtime, nodes, definitions, "document")},
            "patch": {"value": tagged(json.loads(bad_patch)),
                      "sources": sources(runtime, nodes, definitions, "patch")}}
        set_text(runtime, nodes["document_text"], json.dumps(DOCUMENT))
        set_text(runtime, nodes["patch_text"], json.dumps(PATCH))
        assert count(runtime) == 1
        corrected = runtime.invoke(request(runtime, nodes["patch"], "corrected-patch"))
        assert corrected["error"] is None
        assert runtime.read(output(corrected))["value"] == tagged(RESULT)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
    with open_workspace(workspace) as runtime:
        before = image(runtime)
        assert runtime.invoke(failed_request) == receipt
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert runtime.read(output(corrected))["value"] == tagged(RESULT)
        assert count(runtime) == 2
        assert image(runtime) == before


def test_malformed_later_json_member_refuses_patch_admission_and_retains_decoder_failure(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        _, nodes, _, _, _ = workflow(runtime)
        malformed = '{"options":{"temperature":1},"later":'
        set_text(runtime, nodes["patch_text"], malformed)
        patch_request = request(runtime, nodes["patch"], "malformed-patch")
        refusal = runtime.invoke(patch_request)
        assert refusal["disposition"] == "rejected" and refusal["refs"] == {}
        assert refusal["error"]["code"] == "invalid_json"
        assert count(runtime) == 0
        # An explicit Run on the failing producer retains its exact consumed text.
        decoder_request = request(runtime, nodes["patch_decode"], "malformed-producer")
        receipt = runtime.invoke(decoder_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["inputs"]["input"]["value"] == {"kind": "text", "value": malformed}
        assert failed["error"] == {"code": "invalid_result", "message": "Data transformation rejected: invalid_json",
                                   "refs": [], "evidence": []}
        assert runtime.read(output(receipt))["error"]["code"] == "execution_unsuccessful"
        set_text(runtime, nodes["patch_text"], json.dumps(PATCH))
        corrected = runtime.invoke(request(runtime, nodes["patch"], "corrected-document"))
        assert corrected["error"] is None
        assert runtime.read(output(corrected))["value"] == tagged(RESULT)
    with open_workspace(workspace) as runtime:
        before = image(runtime)
        assert runtime.invoke(patch_request) == refusal
        assert runtime.invoke(decoder_request) == receipt
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert runtime.read(output(corrected))["value"] == tagged(RESULT)
        assert count(runtime) == 2
        assert image(runtime) == before


def test_missing_and_wrong_tagged_inputs_are_refused_before_occurrence(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root, _, definitions, _, _ = workflow(runtime)
        node = edit(runtime, root, [{"kind": "add", "child": {
            "key": "unbound", "definition": definitions["patch"], "settings": {}}}])["unbound"]
        for inputs, code in (({}, "missing_port"), ({"document": tagged({})}, "missing_port"),
            ({"patch": tagged({})}, "missing_port"),
            ({"document": tagged({}), "patch": {"kind": "text", "value": "{}"}}, "invalid_command")):
            req = request(runtime, node, uuid.uuid4().hex)
            req["args"]["inputs"] = inputs
            receipt = runtime.invoke(req)
            assert receipt["disposition"] == "rejected"
            assert receipt["error"]["code"] == code
            assert count(runtime) == 0


def test_installed_guide_example(tmp_path):
    guide = (ROOT / "docs" / "json-merge-patch.md").read_text(encoding="utf-8")
    example = guide.split("```python\n", 1)[1].split("\n```", 1)[0]
    env = {**os.environ, "PYTHONPATH": str(Path(json_merge_patch.__file__).parents[1]),
           "PYTHONDONTWRITEBYTECODE": "1"}
    run_process([sys.executable, "-B", "-c", example], tmp_path, env)
