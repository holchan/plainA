"""Literal offsets at installed-package, Runtime, SQLite and file boundaries."""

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
import tracemalloc

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore
from plaina.text_matches import execute_matches, find_matches, matches_definition
from test_runtime import JSON, add, binding, command, definition, edit, page, port, put, saved, submit


ROOT = Path(__file__).resolve().parents[1]
MODULES = ("text_matches", "text", "node_library", "definitions", "runtime", "serialization")
TEXT = "A\U0001f9ed beta\r\nbeta"
RANGES = [{"start": 3, "end": 7}, {"start": 9, "end": 13}]
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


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
        installed = Path(importlib.import_module("plaina." + name).__file__).resolve()
        assert not installed.is_relative_to(ROOT / "src"), "Use an isolated installed wheel on PYTHONPATH"
        assert installed.read_bytes() == (ROOT / "src/plaina" / (name + ".py")).read_bytes()


def test_build_install_and_independently_compare_candidate_bytes(tmp_path):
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
import plaina.text_matches as module
from plaina.runtime import open_workspace
with open_workspace('probe-workspace') as runtime:
    artifact = runtime.describe()['artifact_sha256']
    assert artifact is not None
print(json.dumps({'module': str(Path(module.__file__).resolve()), 'artifact': artifact,
                  'value': module.find_matches('aaaaa', 'aa')}))
'''], tmp_path, {**os.environ, "PYTHONPATH": str(target), "PYTHONNOUSERSITE": "1"})
    observed = json.loads(probe)
    assert observed["artifact"] == hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert observed["value"] == [{"start": 0, "end": 2}, {"start": 2, "end": 4}]
    assert Path(observed["module"]).is_relative_to(target)
    for candidate in (ROOT / "src/plaina").rglob("*.py"):
        assert (target / "plaina" / candidate.relative_to(ROOT / "src/plaina")).read_bytes() == candidate.read_bytes()


@pytest.mark.parametrize("value,needle,expected", [
    ("aaaaa", "aa", [{"start": 0, "end": 2}, {"start": 2, "end": 4}]),
    (TEXT, "beta", RANGES),
    ("", "x", []), ("a", "longer", []),
    ("a\x00b\x00", "\x00", [{"start": 1, "end": 2}, {"start": 3, "end": 4}]),
    ("e\u0301/\u00e9/\U0001f9ed/e\u0301", "e\u0301", [{"start": 0, "end": 2}, {"start": 7, "end": 9}]),
    ("e\u0301/\u00e9/\U0001f9ed/e\u0301", "\U0001f9ed", [{"start": 5, "end": 6}]),
    ("e\u0301", "\u00e9", []),
    ("a\r\nb\nc\r\n", "\r\n", [{"start": 1, "end": 3}, {"start": 6, "end": 8}]),
    ("a\r\nb\r\nb", "\nb", [{"start": 2, "end": 4}, {"start": 5, "end": 7}]),
    ("a\r\nb", "a\r", [{"start": 0, "end": 2}]),
    ("xxxx", "x", [{"start": 0, "end": 1}, {"start": 1, "end": 2},
                    {"start": 2, "end": 3}, {"start": 3, "end": 4}]),
    ("BETA Beta", "beta", []),
    (".* [a] $1 {{x}} .*", ".*", [{"start": 0, "end": 2}, {"start": 16, "end": 18}]),
    (".* [a] $1 {{x}} .*", "[a]", [{"start": 3, "end": 6}]),
    ("  x  ", " x ", [{"start": 1, "end": 4}]),
])
def test_literal_code_point_oracles(value, needle, expected):
    assert find_matches(value, needle) == expected


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


def assert_error(code, function, *args, **kwargs):
    with pytest.raises(ApiError) as caught:
        function(*args, **kwargs)
    assert caught.value.error == {"code": code, "message": "Literal text matches rejected: " + code,
                                 "refs": [], "evidence": []}


@pytest.mark.parametrize("bad,code", [
    (None, "invalid_command"), (False, "invalid_command"), (7, "invalid_command"),
    (b"private", "invalid_command"), ([], "invalid_command"), ({}, "invalid_command"),
    (StringSubclass("private"), "invalid_command"),
    ("\ud800", "invalid_utf8"), ("\udfff", "invalid_utf8"),
    ("p" * 65537, "size_limit"), ("\U0001f9ed" * 16385, "size_limit"),
], ids=["none", "bool", "integer", "bytes", "list", "dict", "str-subclass",
        "high-surrogate", "low-surrogate", "ascii-over", "astral-over"])
@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("value", ["", "absent"])
def test_both_operands_validated_even_without_a_match(bad, code, index, value):
    arguments = [value, "needle"]
    arguments[index] = bad
    before = deepcopy(arguments)
    assert_error(code, find_matches, *arguments)
    assert arguments == before


@pytest.mark.parametrize("value", ["", "absent"])
def test_empty_needle_always_refused(value):
    assert_error("invalid_command", find_matches, value, "")


@pytest.mark.parametrize("bad", [True, False, None, 0, -1, 1025, 1.0, "64", [], {}, IntSubclass(64)])
@pytest.mark.parametrize("value", ["", "absent"])
def test_later_count_operand_validated_even_without_a_match(value, bad):
    assert_error("invalid_command", find_matches, value, "needle", max_matches=bad)


def compact(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def test_inclusive_count_limits_and_no_prefix_on_excess():
    assert find_matches("x", "x", max_matches=1) == [{"start": 0, "end": 1}]
    for count, kwargs in ((64, {}), (1024, {"max_matches": 1024})):
        # Repeated fixed literals are an independent adjacent-match oracle.
        expected = [{"start": index, "end": index + 1} for index in range(count)]
        assert find_matches("x" * count, "x", **kwargs) == expected
        assert_error("size_limit", find_matches, "x" * (count + 1), "x", **kwargs)
    assert_error("size_limit", find_matches, "xx", "x", max_matches=1)


@pytest.mark.parametrize("character", ["a", "\x00", "\U0001f9ed"])
@pytest.mark.parametrize("field", ["input", "needle"])
def test_exact_combined_request_bytes_and_one_over(character, field):
    request = {"input": "", "needle": "x", "max_matches": 64}
    # Independent standard-library wire size, including key names and escaping.
    overhead = len(compact(request)) - len(compact(request[field])) + 2
    width = len(compact(character)) - 2
    count, padding = divmod(65536 - overhead, width)
    request[field] = character * count + "z" * padding
    assert len(compact(request)) == 65536
    assert find_matches(request["input"], request["needle"]) == []
    request[field] += "z"
    assert len(compact(request)) == 65537
    assert_error("size_limit", find_matches, request["input"], request["needle"])


def test_raw_limits_and_largest_reachable_output_remain_bounded():
    for value, needle in (("a" * 65536, "x"), ("", "x" * 65536),
                          ("\U0001f9ed" * 16384, "x"), ("", "\U0001f9ed" * 16384)):
        # Individual UTF-8 equality cannot override complete-request overhead.
        assert_error("size_limit", find_matches, value, needle)
    value = "z" * 64460 + "x" * 1024
    result = find_matches(value, "x", max_matches=1024)
    expected = [{"start": index, "end": index + 1} for index in range(64460, 65484)]
    assert result == expected
    output = tagged(expected, "json")
    assert len(compact(output)) == 28697
    assert encode_json(output, limits=LIMITS) == compact(output)
    # Under the request and 1024-record limits, offsets have at most five digits.
    # Thus a 65536-byte output is unreachable; 28697 is the maximal tagged shape.
    assert len(compact(output)) < LIMITS.max_bytes


def test_excess_detection_does_not_collect_all_remaining_matches():
    tracemalloc.start()
    try:
        assert_error("size_limit", find_matches, "x" * 65000, "x", max_matches=1)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 1_000_000  # An excessive 65000-record result needs many megabytes.


def observations(value=TEXT, needle="beta", max_matches=64):
    return {"input": {"value": tagged(value), "sources": []},
            "needle": {"value": tagged(needle), "sources": []},
            "max_matches": {"value": tagged(max_matches, "json"), "sources": []}}


@pytest.mark.parametrize("bad", [None, {}, {"input": {"value": tagged("private")}},
    {**observations(), "needle": {"value": tagged("private", "json")}},
    {**observations(), "needle": {"value": {"kind": "text", "value": "private", "extra": 1}}},
    {**observations(), "max_matches": {"value": tagged("private", "json")}},
    {**observations(), "input": {"value": tagged(b"private")}}])
def test_direct_leaf_refuses_malformed_envelopes_without_mutation(bad):
    before = deepcopy(bad)
    assert_error("invalid_command", execute_matches, None, bad)
    assert bad == before


def test_results_inputs_code_and_declarations_are_detached():
    inputs = observations()
    before = deepcopy(inputs)
    result = execute_matches(None, inputs)
    assert result == {"value": tagged(RANGES, "json")} and inputs == before
    result["value"]["value"][0]["start"] = -1
    result["value"]["value"].append({})
    assert execute_matches(None, inputs) == {"value": tagged(RANGES, "json")}
    assert_error("size_limit", execute_matches, None, observations(max_matches=1))
    assert inputs == before
    code = {"source": {"workspace": "example", "object": "capture"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original_code = deepcopy(code)
    body = matches_definition(code)
    count_schema = deepcopy(JSON)
    count_schema["properties"]["value"] = {"type": "integer", "minimum": 1, "maximum": 1024}
    assert body == {"ports": [port("input", "in"), port("needle", "in"),
                              port("max_matches", "in", schema=count_schema),
                              port("run", "in", action=True), port("value", schema=JSON)],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**code, "entrypoint": "execute_matches"}}}
    other = matches_definition(code)
    body["ports"][0]["type"].clear()
    body["implementation"]["code"]["source"].clear()
    body["state"]["initial"]["edit"] = True
    assert code == original_code and matches_definition(code) == other


def rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def execution_rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return sorted(db.execute("SELECT * FROM objects WHERE kind='execution'").fetchall(), key=repr)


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
    before = rows(runtime)
    prior = runtime.inspect(node)["body"]["state_revision"]
    submitted = {"id": "edit-" + node["object"] + "-" + prior, "op": "state.compare_set", "args": {
        "instance": node, "expected_revision": prior, "value": {"text": value}}}
    receipt = runtime.invoke(submitted)
    assert receipt["error"] is None
    revision = runtime.inspect(node)["body"]["state_revision"]
    fingerprint = hashlib.sha256(wire(submitted)).hexdigest()
    expected = deepcopy(before)
    expected["commands"] = sorted(before["commands"] + [(submitted["id"], fingerprint)], key=repr)
    expected["receipts"] = sorted(before["receipts"] + [
        (submitted["id"], fingerprint, wire(receipt))], key=repr)
    cell = (node["object"], "state", revision, wire({"text": value}))
    expected["cells"] = sorted([row for row in before["cells"]
        if row[:2] != (node["object"], "state")] + [cell], key=repr)
    expected["revisions"] = sorted(before["revisions"] + [cell], key=repr)
    seq = max(row[0] for row in before["events"]) + 1
    expected["events"] = sorted(before["events"] + [
        (seq, node["object"], revision, "state", submitted["id"])], key=repr)
    expected["sqlite_sequence"] = sorted([(name, seq if name == "events" else number)
        for name, number in before["sqlite_sequence"]], key=repr)
    assert rows(runtime) == expected
    return revision


def graph(runtime, sink, *, value=TEXT, needle="beta", max_matches=64):
    baseline = rows(runtime)
    root = page(runtime)
    codes = {name: retain_module(runtime, root, name) for name in ("text", "text_matches", "node_library")}
    declarations = {"text": put(runtime, text_definition(codes["text"])),
        "matches": put(runtime, matches_definition(codes["text_matches"])),
        "select": put(runtime, node_definition(codes["node_library"], "select")),
        "encode": put(runtime, node_definition(codes["node_library"], "encode_json"))}
    declarations["sink"] = definition(runtime, runtime.sources, '''
from pathlib import Path

def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in"), port("value")],
        behavior="explicit", effects=["local_commit"])

    def inactive():
        current = rows(runtime)
        for table in ("executions", "slots"):
            assert current[table] == baseline[table]
        assert execution_rows(runtime) == [] and sink.read_bytes() == b"sink-sentinel|"

    inactive()
    refs = edit(runtime, root, [
        add("source", declarations["text"], initial={"text": value}),
        add("needle", declarations["text"], initial={"text": needle}),
        add("matches", declarations["matches"], {"max_matches": tagged(max_matches, "json")}),
        add("select", declarations["select"], {"path": tagged([1, "start"], "json")}),
        add("encode", declarations["encode"]), add("sink", declarations["sink"], {"sink": str(sink)})])["refs"]
    inactive()
    edit(runtime, root, [binding(("source", "value"), ("matches", "input")),
        binding(("needle", "value"), ("matches", "needle")),
        binding(("matches", "value"), ("select", "input")),
        binding(("select", "value"), ("encode", "input")),
        binding(("encode", "value"), ("sink", "input"))])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    inactive()
    return refs, declarations, codes


def count_matches_calls(monkeypatch):
    module = importlib.import_module("plaina.runtime")
    load = module.load_leaf
    calls = []

    def observe(code, source):
        function = load(code, source)
        if code["entrypoint"] != "execute_matches":
            return function

        def execute(context, inputs):
            calls.append(context.execution)
            return function(context, inputs)
        return execute

    monkeypatch.setattr(module, "load_leaf", observe)
    return calls


def expected_text_observation(runtime, observation, producer, declaration, value, revision="s0"):
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    capture = {"kind": "capture", "ref": observation["sources"][-1]["ref"],
               "revision": digest, "sha256": digest, "encoding": "utf-8"}
    assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
        "value": tagged(value), "sources": [capture]}
    return {"value": tagged(value), "sources": [
        {"kind": "state", "ref": producer, "revision": revision},
        {"kind": "definition", **declaration}, capture]}


def test_compose_preview_run_edit_reopen_read_and_replay(tmp_path, monkeypatch):
    workspace, sink, sentinel = tmp_path / "workspace", tmp_path / "sink.bin", tmp_path / "source.txt"
    sink.write_bytes(b"sink-sentinel|")
    sentinel.write_bytes(b"source-sentinel\r\n")
    calls = count_matches_calls(monkeypatch)
    source_bytes = {Path(importlib.import_module("plaina." + name).__file__):
        (ROOT / "src/plaina" / (name + ".py")).read_bytes() for name in MODULES}
    with open_workspace(workspace) as runtime:
        refs, declarations, codes = graph(runtime, sink)
        assert calls == []
        before = rows(runtime)
        for _ in range(3):
            assert runtime.evaluate({"node": refs["matches"], "port": "value"})["value"] == tagged(RANGES, "json")
            assert runtime.evaluate({"node": refs["select"], "port": "value"})["value"] == tagged(9, "json")
            assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == tagged("9")
            assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert rows(runtime) == before and execution_rows(runtime) == []
        assert sink.read_bytes() == b"sink-sentinel|"
        original_request = request(runtime, refs["matches"], "original")
        prior_calls = len(calls)
        receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        assert calls[prior_calls:] == [receipt["refs"]["execution"]]
        original = saved(runtime, receipt)
        assert original["value"] == tagged(RANGES, "json")
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["error"] is None
        assert evidence["outputs"] == {"value": original}
        assert evidence["inputs"] == {
            "input": expected_text_observation(runtime, evidence["inputs"]["input"], refs["source"], declarations["text"], TEXT),
            "needle": expected_text_observation(runtime, evidence["inputs"]["needle"], refs["needle"], declarations["text"], "beta"),
            "max_matches": {"value": tagged(64, "json"), "sources": []}}
        assert original["sources"] == evidence["inputs"]["input"]["sources"] + [
            evidence["inputs"]["needle"]["sources"][0], evidence["inputs"]["needle"]["sources"][2],
            {"kind": "definition", **declarations["matches"]}]
        assert len(execution_rows(runtime)) == 1 and sink.read_bytes() == b"sink-sentinel|"
        closure = runtime.inspect(evidence["closure"])["body"]["nodes"]
        assert closure[refs["matches"]["object"]]["definition"]["implementation"]["code"] == {
            **codes["text_matches"], "entrypoint": "execute_matches"}
        for name, declaration in (("text", "text"), ("text_matches", "matches"), ("node_library", "select"),
                                  ("node_library", "encode")):
            assert runtime.inspect(declarations[declaration]["ref"])["body"]["implementation"]["code"]["source"] == codes[name]["source"]
            assert runtime.read({"kind": "capture", "capture": codes[name]["source"]})["value"] == tagged(
                (ROOT / "src/plaina" / (name + ".py")).read_bytes().decode("utf-8"))
        # A separately authorized sink run proves the actual value connection.
        sink_request = request(runtime, refs["sink"], "write-once")
        sink_receipt = runtime.invoke(sink_request)
        assert saved(runtime, sink_receipt)["value"] == tagged("9")
        assert sink.read_bytes() == b"sink-sentinel|9" and len(execution_rows(runtime)) == 2
        prior_execution_rows = execution_rows(runtime)
        revision = set_text(runtime, refs["source"], "beta beta")
        assert execution_rows(runtime) == prior_execution_rows
        later_ranges = [{"start": 0, "end": 4}, {"start": 5, "end": 9}]
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["matches"], "port": "value"})["value"] == tagged(later_ranges, "json")
        assert runtime.evaluate({"node": refs["select"], "port": "value"})["value"] == tagged(5, "json")
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == tagged("5")
        assert rows(runtime) == before and sink.read_bytes() == b"sink-sentinel|9"
        later = submit(runtime, refs["matches"], "later")
        assert saved(runtime, later)["value"] == tagged(later_ranges, "json")
        later_evidence = runtime.inspect(later["refs"]["execution"])["body"]
        assert later_evidence["inputs"]["input"] == expected_text_observation(
            runtime, later_evidence["inputs"]["input"], refs["source"], declarations["text"], "beta beta", revision)
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        detached = saved(runtime, receipt)
        detached["value"]["value"][0]["start"] = -1
        detached["sources"][0]["ref"].clear()
        detached_definition = runtime.inspect(declarations["matches"]["ref"])
        detached_definition["body"]["implementation"]["code"]["source"].clear()
        assert saved(runtime, receipt) == original
        assert all(path.read_bytes() == data for path, data in source_bytes.items())
    with open_workspace(workspace) as runtime:
        before, prior_calls = rows(runtime), len(calls)
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert runtime.inspect(later["refs"]["execution"])["body"] == later_evidence
        assert saved(runtime, later)["value"] == tagged(later_ranges, "json")
        assert runtime.inspect(evidence["closure"])["body"]["nodes"] == closure
        assert runtime.invoke(original_request) == receipt
        assert runtime.invoke(sink_request) == sink_receipt
        conflict = deepcopy(original_request)
        conflict["args"]["inputs"] = {"needle": tagged("other")}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        for key, producer, value in (("input", "source", TEXT), ("needle", "needle", "beta")):
            assert evidence["inputs"][key] == expected_text_observation(
                runtime, evidence["inputs"][key], refs[producer], declarations["text"], value)
        for name in ("text", "text_matches", "node_library"):
            assert runtime.read({"kind": "capture", "capture": codes[name]["source"]})["value"] == tagged(
                (ROOT / "src/plaina" / (name + ".py")).read_bytes().decode("utf-8"))
        assert rows(runtime) == before and len(calls) == prior_calls
        assert len(execution_rows(runtime)) == 3 and sink.read_bytes() == b"sink-sentinel|9"
        assert sentinel.read_bytes() == b"source-sentinel\r\n"
        assert all(path.read_bytes() == data for path, data in source_bytes.items())


@pytest.mark.parametrize("inputs,error,registered", [
    ({}, "missing_port", True), ({"input": tagged("private")}, "missing_port", True),
    ({"input": tagged("private"), "needle": tagged("x")}, "missing_port", True),
    ({"input": tagged("private", "json"), "needle": tagged("x"), "max_matches": tagged(64, "json")}, "invalid_command", True),
    ({"input": tagged("private"), "needle": tagged("x", "json"), "max_matches": tagged(64, "json")}, "invalid_command", True),
    ({"input": tagged("private"), "needle": tagged("x"), "max_matches": tagged("64")}, "invalid_command", True),
    ({"input": tagged("private"), "needle": tagged("x"), "max_matches": tagged(True, "json")}, "invalid_command", True),
    ({"input": tagged("private"), "needle": tagged("x"), "max_matches": tagged(0, "json")}, "invalid_command", True),
    ({"input": tagged("private"), "needle": tagged("x"), "max_matches": tagged(1025, "json")}, "invalid_command", True),
    ({"input": tagged("private"), "needle": tagged(7), "max_matches": tagged(64, "json")}, "invalid_command", False),
])
def test_missing_and_wrong_tags_refused_before_admission(tmp_path, monkeypatch, inputs, error, registered):
    calls = count_matches_calls(monkeypatch)
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf = put(runtime, matches_definition(retain_module(runtime, root, "text_matches")))
        node = edit(runtime, root, [add("matches", leaf)])["refs"]["matches"]
        before = rows(runtime)
        submitted = request(runtime, node, "refused", inputs)
        receipt = runtime.invoke(submitted)
        assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
        assert receipt["error"]["code"] == error and "private" not in json.dumps(receipt)
        assert execution_rows(runtime) == [] and calls == []
        if registered:
            assert_only_refusal_recorded(runtime, before, submitted, receipt)
        else:
            assert rows(runtime) == before


@pytest.mark.parametrize("value,needle,maximum,error,correction,expected", [
    (TEXT, "", 64, "invalid_command", ("needle", "beta"), RANGES),
    ("beta beta beta", "beta", 2, "size_limit", ("source", TEXT), RANGES),
    ("p" * 65500, "x" * 30, 64, "size_limit", ("source", ""), []),
], ids=["empty-needle", "excess-count", "combined-request"])
def test_actual_leaf_failure_correction_and_original_evidence_reopen(
        tmp_path, monkeypatch, value, needle, maximum, error, correction, expected):
    sink, workspace = tmp_path / "sink.bin", tmp_path / "workspace"
    sink.write_bytes(b"sink-sentinel|")
    calls = count_matches_calls(monkeypatch)
    with open_workspace(workspace) as runtime:
        refs, declarations, _ = graph(runtime, sink, value=value, needle=needle, max_matches=maximum)
        before = rows(runtime)
        for _ in range(2):
            refused = runtime.evaluate({"node": refs["matches"], "port": "value"})
            assert set(refused) == {"error"} and refused["error"]["code"] == error
            assert refused["error"]["message"] == "Literal text matches rejected: " + error
        assert rows(runtime) == before and execution_rows(runtime) == []
        failed_request = request(runtime, refs["matches"], "accepted-failure")
        prior_calls = len(calls)
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        assert calls[prior_calls:] == [failed["refs"]["execution"]]
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"]["code"] == error
        assert evidence["error"]["message"] == "Literal text matches rejected: " + error
        assert evidence["inputs"] == {
            "input": expected_text_observation(runtime, evidence["inputs"]["input"], refs["source"], declarations["text"], value),
            "needle": expected_text_observation(runtime, evidence["inputs"]["needle"], refs["needle"], declarations["text"], needle),
            "max_matches": {"value": tagged(maximum, "json"), "sources": []}}
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        set_text(runtime, refs[correction[0]], correction[1])
        before, prior_calls = rows(runtime), len(calls)
        assert runtime.invoke(failed_request) == failed
        assert rows(runtime) == before and len(calls) == prior_calls
        succeeded = submit(runtime, refs["matches"], "corrected-fresh-command")
        assert saved(runtime, succeeded)["value"] == tagged(expected, "json")
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert len(execution_rows(runtime)) == 2 and sink.read_bytes() == b"sink-sentinel|"
    with open_workspace(workspace) as runtime:
        before, prior_calls = rows(runtime), len(calls)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, succeeded)["value"] == tagged(expected, "json")
        assert runtime.invoke(failed_request) == failed
        assert rows(runtime) == before and len(calls) == prior_calls
        assert sink.read_bytes() == b"sink-sentinel|"


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_real_digest_and_artifact_refusal(tmp_path, field, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = retain_module(runtime, root, "text_matches")
        code[field] = "0" * 64
        before = rows(runtime)
        submitted = {"id": "bad-pin", "op": "definition.put", "args": {"body": matches_definition(code)}}
        rejected = runtime.invoke(submitted)
        assert rejected["disposition"] == "rejected" and rejected["error"]["code"] == error
        assert_only_refusal_recorded(runtime, before, submitted, rejected)
        assert execution_rows(runtime) == []
