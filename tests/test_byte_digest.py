"""Digest behavior at installed-package, Runtime, SQLite and file boundaries."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from plaina.api import ApiError
from plaina.byte_digest import digest_definition, execute_digest, sha256_octets
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from test_runtime import add, binding, command, definition, edit, page, port, put, saved, submit


ROOT = Path(__file__).resolve().parents[1]
EMPTY = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
HELLO = "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
MODULES = ("byte_digest", "text", "node_library", "definitions", "runtime", "serialization")


def tagged(value, kind="text"):
    return {"kind": kind, "value": value}


def run_python(arguments, cwd, env=None):
    result = subprocess.run([sys.executable, "-B", *arguments], cwd=cwd, env=env,
                            capture_output=True, text=True, encoding="utf-8", timeout=120,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(autouse=True)
def installed_candidate():
    for name in MODULES:
        module = importlib.import_module("plaina." + name)
        installed = Path(module.__file__).resolve()
        assert not installed.is_relative_to(ROOT / "src"), "Use an isolated wheel target on PYTHONPATH"
        assert installed.read_bytes() == (ROOT / "src/plaina" / (name + ".py")).read_bytes()


def test_build_and_install_candidate_in_owned_target(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    shutil.copytree(ROOT / "src", source / "src", ignore=shutil.ignore_patterns(
        "*.egg-info", "__pycache__"))
    for name in ("pyproject.toml", "README.md"):
        shutil.copyfile(ROOT / name, source / name)
    run_python(["-I", "-c", "from setuptools.build_meta import build_wheel; build_wheel('wheels')"], source)
    wheel, = (source / "wheels").glob("*.whl")
    target = tmp_path / "target"
    run_python(["-m", "pip", "install", "--no-index", "--no-deps", "--no-compile",
                "--target", str(target), str(wheel)], tmp_path)
    probe = run_python(["-c", '''
import json
from pathlib import Path
import plaina.byte_digest as module
from plaina.runtime import open_workspace
with open_workspace('probe-workspace') as runtime:
    artifact = runtime.describe()['artifact_sha256']
    assert artifact is not None
print(json.dumps({'module': str(Path(module.__file__).resolve()), 'artifact': artifact,
                  'value': module.sha256_octets([97,98,99])}))
'''], tmp_path, {**os.environ, "PYTHONPATH": str(target), "PYTHONNOUSERSITE": "1"})
    observed = json.loads(probe)
    # hashlib here verifies packaging identity, never transformation expectations.
    assert observed["artifact"] == hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert observed["value"] == ABC
    assert Path(observed["module"]).is_relative_to(target)
    for candidate in (ROOT / "src/plaina").rglob("*.py"):
        assert (target / "plaina" / candidate.relative_to(ROOT / "src/plaina")).read_bytes() == candidate.read_bytes()


@pytest.mark.parametrize("octets,expected", [
    ([], EMPTY), ([97, 98, 99], ABC), ([104, 101, 108, 108, 111], HELLO),
    ([0], "6e340b9cffb37a989ca544e6bb780a2c78901d3fb33738768511a30617afa01d"),
    ([255, 0, 128], "ef192b7af54e943f206ab27075ec1805384c972c9959fc5820f1fa7d5268fcef"),
])
def test_literal_octet_vectors(octets, expected):
    original = octets.copy()
    assert sha256_octets(octets) == expected
    assert re.fullmatch("[0-9a-f]{64}", sha256_octets(octets))
    assert octets == original


class ListSubclass(list):
    pass


class IntegerSubclass(int):
    pass


def hash_calls(monkeypatch):
    module = importlib.import_module("plaina.byte_digest")
    calls = []
    real_hash = hashlib.sha256

    def observe(data):
        calls.append(data)
        return real_hash(data)

    monkeypatch.setattr(module, "hashlib", SimpleNamespace(sha256=observe))
    return calls


@pytest.mark.parametrize("replacement", [[True], [97, 98, False], [0] * 16385],
                         ids=["boolean", "later-boolean", "count-excess"])
def test_caller_mutation_at_codec_boundary_cannot_change_validated_octets(monkeypatch, replacement):
    module = importlib.import_module("plaina.byte_digest")
    real_encode = module.encode_json
    calls = hash_calls(monkeypatch)
    octets = [97, 98, 99]
    encoded_arrays = []

    def mutate_caller(value, *, limits):
        if type(value) is list:
            octets[:] = replacement
            encoded_arrays.append(value.copy())
        return real_encode(value, limits=limits)

    monkeypatch.setattr(module, "encode_json", mutate_caller)
    assert sha256_octets(octets) == ABC
    assert octets == replacement
    assert encoded_arrays == [[97, 98, 99]]
    assert calls == [b"abc"]


@pytest.mark.parametrize("bad", [None, True, 7, "private-payload", b"abc", bytearray(b"abc"),
    (97, 98, 99), {0: 97}, ListSubclass([97]), iter([97]), (item for item in [97])])
def test_no_coercion_or_iterable_admission(monkeypatch, bad):
    calls = hash_calls(monkeypatch)
    with pytest.raises(ApiError) as caught:
        sha256_octets(bad)
    assert caught.value.error == {"code": "invalid_command",
        "message": "Octet digest requires integer octets", "refs": [], "evidence": []}
    assert calls == []


@pytest.mark.parametrize("bad", [True, False, IntegerSubclass(1), -1, 256, 1.0, None,
    "private-payload", [], {}, 10**100])
def test_malformed_last_octet_refused_before_hashing(monkeypatch, bad):
    calls = hash_calls(monkeypatch)
    octets = [255] * 16383 + [bad]
    original = deepcopy(octets)
    with pytest.raises(ApiError) as caught:
        sha256_octets(octets)
    assert caught.value.error == {"code": "invalid_command",
        "message": "Octet digest requires integer octets", "refs": [], "evidence": []}
    assert calls == [] and octets == original


def test_exact_count_and_compact_json_boundaries(monkeypatch):
    calls = hash_calls(monkeypatch)
    assert sha256_octets([0] * 16384) == "4fe7b59af6de3b665b67788cc2f99892ab827efae3a467342b3bb4e3bc8e5bfe"
    # 1 opening bracket + 3 digits + 16383*(comma + 3 digits) + closing bracket.
    # Replacing the first 255 by 25 makes the complete array exactly 65536 bytes.
    exact = [25] + [255] * 16383
    assert len(json.dumps(exact, separators=(",", ":")).encode("ascii")) == 65536
    assert sha256_octets(exact) == "783e32c51d656c0ab6ca57b41e99de1ed282af4eaaad1b0586598ea1ee4599b1"
    assert calls == [bytes(16384), b"\x19" + b"\xff" * 16383]
    for excess in ([0] * 16385, [255] * 16384):
        with pytest.raises(ApiError) as caught:
            sha256_octets(excess)
        assert caught.value.error["code"] == "size_limit"
    assert len(calls) == 2


@pytest.mark.parametrize("bad", [None, {}, {"input": {}}, {"input": {"value": [97]}},
    {"input": {"value": tagged([97])}},
    {"input": {"value": {"kind": "json", "value": [97], "extra": True}}},
    {"input": {"value": tagged("private-payload", "json")}}])
def test_direct_leaf_rejects_malformed_input_without_mutation(bad):
    original = deepcopy(bad)
    with pytest.raises(ApiError) as caught:
        execute_digest(None, bad)
    assert caught.value.error["code"] == "invalid_command"
    assert "private-payload" not in str(caught.value)
    assert bad == original


def test_detached_results_code_and_exact_existing_schemas():
    inputs = {"input": {"value": tagged([97, 98, 99], "json"), "sources": []}}
    original = deepcopy(inputs)
    result = execute_digest(None, inputs)
    assert result == {"value": tagged(ABC)} and inputs == original
    result["value"]["value"] = "edited"
    inputs["input"]["value"]["value"].clear()
    assert execute_digest(None, original) == {"value": tagged(ABC)}
    code = {"source": {"workspace": "example", "object": "capture"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original_code = deepcopy(code)
    body = digest_definition(code)
    assert body == {"ports": [
        port("input", "in", schema=node_definition(code, "encode_text")["ports"][-1]["type"]),
        port("run", "in", action=True), port("value")],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**code, "entrypoint": "execute_digest"}}}
    other = digest_definition(code)
    body["ports"][0]["type"].clear()
    body["implementation"]["code"]["source"].clear()
    body["state"]["initial"]["edit"] = True
    assert code == original_code and digest_definition(code) == other


def rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def executions(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT * FROM objects WHERE kind='execution' ORDER BY id").fetchall()


def wire(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False,
                      sort_keys=True, separators=(",", ":")).encode("utf-8")


def assert_only_refusal_recorded(runtime, before, submitted, receipt):
    fingerprint = hashlib.sha256(wire(submitted)).hexdigest()
    expected = deepcopy(before)
    expected["commands"] = sorted(before["commands"] + [(submitted["id"], fingerprint)], key=repr)
    expected["receipts"] = sorted(before["receipts"] + [
        (submitted["id"], fingerprint, wire(receipt))], key=repr)
    assert rows(runtime) == expected


def retain_module(runtime, root, name):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Installed wheel identity is required"
    path = Path(importlib.import_module("plaina." + name).__file__).resolve()
    data = path.read_bytes()
    assert data == (ROOT / "src/plaina" / (name + ".py")).read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == tagged(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_text(runtime, node, value):
    before = executions(runtime)
    prior = runtime.inspect(node)["body"]["state_revision"]
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": prior, "value": {"text": value}})
    revision = runtime.inspect(node)["body"]["state_revision"]
    assert revision != prior and executions(runtime) == before
    return revision


def count_digest_evaluations(monkeypatch):
    module = importlib.import_module("plaina.runtime")
    load = module.load_leaf
    calls = []

    def observe(code, source):
        function = load(code, source)
        if code["entrypoint"] != "execute_digest":
            return function

        def execute(context, inputs):
            calls.append(context.execution)
            return function(context, inputs)
        return execute

    monkeypatch.setattr(module, "load_leaf", observe)
    return calls


def graph(runtime, sinks, value="abc"):
    root = page(runtime)
    codes = {name: retain_module(runtime, root, name) for name in ("text", "byte_digest", "node_library")}
    declarations = {"text": put(runtime, text_definition(codes["text"])),
        "digest": put(runtime, digest_definition(codes["byte_digest"])),
        "join": put(runtime, text_definition(codes["text"], "join")),
        "encode": put(runtime, node_definition(codes["node_library"], "encode_text"))}
    declarations["sink"] = definition(runtime, runtime.sources, '''
from pathlib import Path

def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    value = inputs["input"]["value"]
    data = value["value"].encode("utf-8") if value["kind"] == "text" else bytes(value["value"])
    with Path(path).open("ab") as stream:
        stream.write(data)
    return {"value": value}
''', [port("run", "in", action=True), port("input", "in", schema={}), port("value", schema={})],
        behavior="explicit", effects=["local_commit"])
    assert executions(runtime) == [] and all(path.read_bytes() == b"sentinel|" for path in sinks)
    refs = edit(runtime, root, [
        add("source", declarations["text"], initial={"text": value}),
        add("prefix", declarations["text"], initial={"text": "sha256="}),
        add("encode", declarations["encode"]), add("digest", declarations["digest"]),
        add("join", declarations["join"]), add("report", declarations["encode"]),
        add("source_sink", declarations["sink"], {"sink": str(sinks[0])}),
        add("value_sink", declarations["sink"], {"sink": str(sinks[1])})])["refs"]
    assert executions(runtime) == [] and all(path.read_bytes() == b"sentinel|" for path in sinks)
    edit(runtime, root, [binding(("source", "value"), ("encode", "input")),
        binding(("encode", "value"), ("digest", "input")),
        binding(("prefix", "value"), ("join", "parts"), order=0),
        binding(("digest", "value"), ("join", "parts"), order=1),
        binding(("join", "value"), ("report", "input")),
        binding(("source", "value"), ("source_sink", "input")),
        binding(("report", "value"), ("value_sink", "input"))])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    assert executions(runtime) == [] and all(path.read_bytes() == b"sentinel|" for path in sinks)
    return refs, declarations, codes


def definition_source(declaration):
    return {"kind": "definition", **declaration}


def test_composition_retention_edits_reopen_replay_and_sink_boundaries(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    sinks = [tmp_path / "source-sink.bin", tmp_path / "value-sink.bin"]
    for sink in sinks:
        sink.write_bytes(b"sentinel|")
    calls = count_digest_evaluations(monkeypatch)
    source_bytes = {name: (ROOT / "src/plaina" / (name + ".py")).read_bytes() for name in MODULES}
    with open_workspace(workspace) as runtime:
        refs, declarations, codes = graph(runtime, sinks)
        assert calls == []
        before = rows(runtime)
        for _ in range(3):
            assert runtime.evaluate({"node": refs["digest"], "port": "value"})["value"] == tagged(ABC)
            assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"] == tagged("sha256=" + ABC)
            assert runtime.evaluate({"node": refs["report"], "port": "value"})["value"] == tagged(
                list(b"sha256=ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"), "json")
            for sink in ("source_sink", "value_sink"):
                assert runtime.evaluate({"node": refs[sink], "port": "value"})["error"]["code"] == "activation_required"
        assert rows(runtime) == before and executions(runtime) == []
        assert all(sink.read_bytes() == b"sentinel|" for sink in sinks)
        original_request = request(runtime, refs["digest"], "original")
        prior_calls = len(calls)
        receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        assert len(calls) == prior_calls + 1 and calls[-1] == receipt["refs"]["execution"]
        original = saved(runtime, receipt)
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        consumed = {"value": tagged([97, 98, 99], "json"), "sources": [
            {"kind": "state", "ref": refs["source"], "revision": "s0"},
            definition_source(declarations["text"]), definition_source(declarations["encode"])]}
        assert evidence["status"] == "succeeded" and evidence["dispatch"] == "not_dispatched"
        assert evidence["inputs"] == {"input": consumed}
        assert evidence["definition"] == declarations["digest"]
        assert original == {"value": tagged(ABC), "sources": consumed["sources"] + [
            definition_source(declarations["digest"])]}
        assert evidence["outputs"] == {"value": original}
        assert len(executions(runtime)) == 1 and all(sink.read_bytes() == b"sentinel|" for sink in sinks)
        closure = runtime.inspect(evidence["closure"])["body"]["nodes"]
        for key, module in (("digest", "byte_digest"), ("source", "text"), ("encode", "node_library")):
            captured = closure[refs[key]["object"]]
            expected_code = {**codes[module], "entrypoint": {
                "digest": "execute_digest", "source": "plaina.text:text", "encode": "execute_encode_text"}[key]}
            assert captured["definition"]["implementation"]["code"] == expected_code
            assert captured["instance"]["definition"] == declarations[{"source": "text"}.get(key, key)]
            assert runtime.read({"kind": "capture", "capture": codes[module]["source"]})["value"] == tagged(
                source_bytes[module].decode("utf-8"))
        # Snapshot reads and exact accepted replay do no evaluation or persistence.
        before, prior_calls = rows(runtime), len(calls)
        for _ in range(2):
            assert saved(runtime, receipt) == original
            assert runtime.invoke(original_request) == receipt
        assert rows(runtime) == before and len(calls) == prior_calls
        revision = set_text(runtime, refs["source"], "hello")
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["digest"], "port": "value"})["value"] == tagged(HELLO)
        assert rows(runtime) == before and len(executions(runtime)) == 1
        later = submit(runtime, refs["digest"], "later")
        later_output = saved(runtime, later)
        assert later_output == {"value": tagged(HELLO), "sources": [
            {"kind": "state", "ref": refs["source"], "revision": revision},
            definition_source(declarations["text"]), definition_source(declarations["encode"]),
            definition_source(declarations["digest"])]}
        assert saved(runtime, receipt) == original and runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert len(executions(runtime)) == 2 and all(sink.read_bytes() == b"sentinel|" for sink in sinks)
        # Prove that the connected effect boundary really writes when explicitly run.
        source_receipt = submit(runtime, refs["source_sink"], "write-source")
        value_receipt = submit(runtime, refs["value_sink"], "write-value")
        assert saved(runtime, source_receipt)["value"] == tagged("hello")
        assert saved(runtime, value_receipt)["value"] == tagged(list(("sha256=" + HELLO).encode("ascii")), "json")
        assert sinks[0].read_bytes() == b"sentinel|hello"
        assert sinks[1].read_bytes() == b"sentinel|sha256=2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
        tampered = saved(runtime, receipt)
        tampered["sources"][0]["ref"].clear()
        tampered["value"]["value"] = "edited"
        assert saved(runtime, receipt) == original
    with open_workspace(workspace) as runtime:
        before, prior_calls = rows(runtime), len(calls)
        assert saved(runtime, receipt) == original and saved(runtime, later) == later_output
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert runtime.inspect(evidence["closure"])["body"]["nodes"] == closure
        assert runtime.invoke(original_request) == receipt
        assert rows(runtime) == before and len(calls) == prior_calls and len(executions(runtime)) == 4
        conflict = deepcopy(original_request)
        conflict["args"]["inputs"] = {"input": tagged([], "json")}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert rows(runtime) == before and len(calls) == prior_calls
        assert sinks[0].read_bytes() == b"sentinel|hello"
        assert sinks[1].read_bytes() == b"sentinel|sha256=2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
        for name, candidate in source_bytes.items():
            assert Path(importlib.import_module("plaina." + name).__file__).read_bytes() == candidate


@pytest.mark.parametrize("inputs,error", [
    ({}, "missing_port"), ({"input": tagged("private-payload")}, "invalid_command"),
    ({"input": tagged([97, True], "json")}, "invalid_command"),
    ({"input": tagged([97, 256], "json")}, "invalid_command"),
    ({"input": tagged("private-payload", "json")}, "invalid_command"),
    ({"input": {"kind": "json", "value": [97], "extra": True}}, "invalid_command"),
])
def test_missing_and_wrong_inputs_refused_at_real_pre_admission(tmp_path, monkeypatch, inputs, error):
    calls = count_digest_evaluations(monkeypatch)
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf = put(runtime, digest_definition(retain_module(runtime, root, "byte_digest")))
        node = edit(runtime, root, [add("digest", leaf)])["refs"]["digest"]
        before = rows(runtime)
        submitted = request(runtime, node, "refused", inputs)
        receipt = runtime.invoke(submitted)
        assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
        assert receipt["error"]["code"] == error and "private-payload" not in json.dumps(receipt)
        assert executions(runtime) == [] and calls == []
        if "extra" in inputs.get("input", {}):
            assert rows(runtime) == before  # Invalid Value rejected before command registration.
        else:
            assert_only_refusal_recorded(runtime, before, submitted, receipt)


@pytest.mark.parametrize("value", ["a" * 16385, "\u00ff" * 8192], ids=["count", "compact-json"])
def test_real_leaf_failure_fresh_correction_and_reopen(tmp_path, monkeypatch, value):
    workspace = tmp_path / "workspace"
    sinks = [tmp_path / "source-sink.bin", tmp_path / "value-sink.bin"]
    for sink in sinks:
        sink.write_bytes(b"sentinel|")
    calls = count_digest_evaluations(monkeypatch)
    with open_workspace(workspace) as runtime:
        refs, _, _ = graph(runtime, sinks, value)
        before = rows(runtime)
        for _ in range(2):
            refusal = runtime.evaluate({"node": refs["digest"], "port": "value"})
            assert refusal == {"error": {"code": "size_limit", "message": (
                "Octet digest exceeds the octet count limit" if len(value) == 16385
                else "Octet digest rejected: size_limit"), "refs": [], "evidence": []}}
        assert rows(runtime) == before and executions(runtime) == []
        failed_request = request(runtime, refs["digest"], "failed")
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"]["code"] == "size_limit"
        assert evidence["inputs"]["input"]["value"] == tagged(list(value.encode("utf-8")), "json")
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        set_text(runtime, refs["source"], "abc")
        before, prior_calls = rows(runtime), len(calls)
        assert runtime.invoke(failed_request) == failed
        assert rows(runtime) == before and len(calls) == prior_calls
        corrected = submit(runtime, refs["digest"], "corrected-fresh-id")
        assert saved(runtime, corrected)["value"] == tagged(ABC)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert len(executions(runtime)) == 2 and all(sink.read_bytes() == b"sentinel|" for sink in sinks)
    with open_workspace(workspace) as runtime:
        before, prior_calls = rows(runtime), len(calls)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, corrected)["value"] == tagged(ABC)
        assert runtime.invoke(failed_request) == failed
        assert rows(runtime) == before and len(calls) == prior_calls
        assert all(sink.read_bytes() == b"sentinel|" for sink in sinks)


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_source_digest_and_installed_artifact_checks_preserved(tmp_path, field, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = retain_module(runtime, root, "byte_digest")
        code[field] = "0" * 64
        before = rows(runtime)
        submitted = {"id": "bad-pin", "op": "definition.put", "args": {"body": digest_definition(code)}}
        rejected = runtime.invoke(submitted)
        assert rejected["disposition"] == "rejected" and rejected["error"]["code"] == error
        assert_only_refusal_recorded(runtime, before, submitted, rejected)
        assert executions(runtime) == []
