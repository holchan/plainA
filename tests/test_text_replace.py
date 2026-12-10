"""Literal replacement at installed-package, Runtime, SQLite and file boundaries."""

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
from plaina.sources import FileStore
from plaina.text_replace import execute_replace, replace_text, replacement_definition
from test_runtime import add, binding, command, definition, edit, page, port, put, saved, submit


ROOT = Path(__file__).resolve().parents[1]


def run_python(arguments, cwd, env=None):
    result = subprocess.run([sys.executable, "-B", *arguments], cwd=cwd, env=env,
                            capture_output=True, text=True, encoding="utf-8", timeout=120,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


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
    env = {**os.environ, "PYTHONPATH": str(target), "PYTHONNOUSERSITE": "1"}
    probe = run_python(["-c", '''
import json
from pathlib import Path
import plaina.text_replace as module
from plaina.runtime import open_workspace
with open_workspace('probe-workspace') as runtime:
    artifact = runtime.describe()['artifact_sha256']
    assert artifact is not None
print(json.dumps({'module': str(Path(module.__file__).resolve()), 'artifact': artifact,
                  'value': module.replace_text('aaaaa', 'aa', 'b')}))
'''], tmp_path, env)
    observed = json.loads(probe)
    assert observed["artifact"] == hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert observed["value"] == "bba"
    assert Path(observed["module"]).is_relative_to(target)
    for candidate in (ROOT / "src/plaina").rglob("*.py"):
        assert (target / "plaina" / candidate.relative_to(ROOT / "src/plaina")).read_bytes() == candidate.read_bytes()


@pytest.fixture(autouse=True)
def installed_candidate():
    for name in ("text_replace", "text", "node_library", "definitions", "runtime", "serialization"):
        module = importlib.import_module("plaina." + name)
        installed = Path(module.__file__).resolve()
        assert not installed.is_relative_to(ROOT / "src"), "Use an isolated installed wheel on PYTHONPATH"
        assert installed.read_bytes() == (ROOT / "src/plaina" / (name + ".py")).read_bytes()


@pytest.mark.parametrize("value,old,new,expected", [
    ("aaaaa", "aa", "b", "bba"),
    ("aaaa", "aa", "b", "bb"),
    ("a.b.a", ".", "$$", "a$$b$$a"),
    ("aba", "a", "aa", "aabaa"),
    ("AbA a", "a", "Z", "AbA Z"),
    ("one--two--", "--", "::", "one::two::"),
    ("e\u0301/é/🧭/e\u0301", "e\u0301", "🪐", "🪐/é/🧭/🪐"),
    ("a\x00b\x00", "\x00", "\r\n", "a\r\nb\r\n"),
    ("a\r\nb\nc\r\n", "\r\n", "|", "a|b\nc|"),
    (".* [a] $1 {{x}} .*", ".*", "${x}\\1", "${x}\\1 [a] $1 {{x}} ${x}\\1"),
    ("{{x}}/{{x}}", "{{x}}", "$${y}", "$${y}/$${y}"),
    ("banana", "an", "", "ba"),
    ("  \r\n🧭\x00", "absent", "", "  \r\n🧭\x00"),
    ("", "x", "new", ""),
])
def test_literal_one_pass_oracles(value, old, new, expected):
    assert replace_text(value, old, new) == expected


class StringSubclass(str):
    pass


@pytest.mark.parametrize("bad,category", [
    (None, "invalid_command"), (False, "invalid_command"), (7, "invalid_command"),
    (b"private-payload", "invalid_command"), ([], "invalid_command"), ({}, "invalid_command"),
    (StringSubclass("private-payload"), "invalid_command"),
    ("\ud800", "invalid_utf8"), ("\udfff", "invalid_utf8"),
    ("p" * 65537, "size_limit"), ("🧭" * 16385, "size_limit"),
], ids=["none", "bool", "integer", "bytes", "list", "dict", "subclass",
        "high-surrogate", "low-surrogate", "ascii-over", "astral-over"])
@pytest.mark.parametrize("index", [0, 1, 2])
@pytest.mark.parametrize("value", ["", "absent"])
def test_every_argument_validated_without_a_match(bad, category, index, value):
    arguments = [value, "needle", "private-payload"]
    arguments[index] = bad
    with pytest.raises(ApiError) as caught:
        replace_text(*arguments)
    assert caught.value.error["code"] == category
    assert caught.value.error["refs"] == [] and caught.value.error["evidence"] == []
    assert "private-payload" not in str(caught.value)
    message = ("Literal replacement requires text and a nonempty needle" if category == "invalid_command"
               else "Literal text replacement rejected: " + category)
    assert caught.value.error == {"code": category, "message": message, "refs": [], "evidence": []}


@pytest.mark.parametrize("value", ["", "absent"])
def test_empty_needle_is_always_invalid(value):
    with pytest.raises(ApiError) as caught:
        replace_text(value, "", "new")
    assert caught.value.error == {"code": "invalid_command",
        "message": "Literal replacement requires text and a nonempty needle", "refs": [], "evidence": []}


def test_exact_resource_limits_and_one_over():
    # Independent wire lengths: request overhead 30 bytes, tagged text overhead 26.
    assert len(b'{"input":"","old":"x","new":""}') == 31
    assert len(b'{"kind":"text","value":""}') == 26
    assert replace_text("a" * 65505, "x", "") == "a" * 65505  # request exactly 65536
    assert replace_text("x", "x", "b" * 65504) == "b" * 65504
    assert replace_text("🧭" * 16376, "x", "") == "🧭" * 16376
    assert replace_text("aa", "a", "🧭" * 8188 + "xxx") == "🧭" * 8188 + "xxx" + "🧭" * 8188 + "xxx"
    # Each argument may have 65536 UTF-8 bytes; the aggregate still refuses.
    for arguments in (("a" * 65536, "x", ""), ("", "x" * 65536, ""), ("", "x", "n" * 65536),
                      ("a" * 65506, "x", ""), ("🧭" * 16377, "x", "")):
        with pytest.raises(ApiError) as caught:
            replace_text(*arguments)
        assert caught.value.error["code"] == "size_limit"
    assert replace_text("a" * 1024, "a", "") == ""
    with pytest.raises(ApiError) as caught:
        replace_text("a" * 1025, "a", "")
    assert caught.value.error["code"] == "size_limit"
    assert replace_text("aa", "a", "b" * 32755) == "b" * 65510  # tagged output exactly 65536
    # Escaped output exactly 65536: 26 + 2*(5459*6+1) = 65536.
    assert replace_text("aa", "a", "\x00" * 5459 + "x") == ("\x00" * 5459 + "x") * 2
    for arguments in (("aab", "a", "b" * 32755), ("aa", "a", "b" * 32756),
                      ("aab", "a", "\x00" * 5459 + "x"),
                      ("aa", "a", "\x00" * 5459 + "xx"), ("a" * 1024, "a", "z" * 65500)):
        with pytest.raises(ApiError) as caught:
            replace_text(*arguments)
        assert caught.value.error["code"] == "size_limit"


def test_large_expansion_is_refused_before_allocating_the_result():
    arguments = ("a" * 1024, "a", "z" * 60000)
    # The request fits; an unchecked replacement would allocate over 61 MB.
    tracemalloc.start()
    try:
        with pytest.raises(ApiError) as caught:
            replace_text(*arguments)
        assert caught.value.error["code"] == "size_limit"
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 2_000_000


def tagged(value):
    return {"kind": "text", "value": value}


def observations(value="aba", old="a", new="aa"):
    return {key: {"value": tagged(item), "sources": []}
            for key, item in zip(("input", "old", "new"), (value, old, new))}


@pytest.mark.parametrize("bad", [None, {}, {"input": {"value": tagged("private")}},
    {**observations(), "new": {"value": {"kind": "json", "value": "private"}}},
    {**observations(), "new": {"value": {"kind": "text", "value": "private", "extra": True}}},
    {**observations(), "new": {"value": {"kind": "text", "value": b"private"}}}])
def test_direct_leaf_refuses_malformed_envelopes_without_mutation(bad):
    original = deepcopy(bad)
    with pytest.raises(ApiError) as caught:
        execute_replace(None, bad)
    assert caught.value.error["code"] == "invalid_command"
    assert "private" not in str(caught.value)
    assert bad == original


def test_leaf_inputs_results_and_declarations_are_detached():
    inputs = observations()
    original = deepcopy(inputs)
    result = execute_replace(None, inputs)
    assert result == {"value": tagged("aabaa")} and inputs == original
    result["value"]["value"] = "edited"
    assert execute_replace(None, inputs) == {"value": tagged("aabaa")}
    inputs["new"]["value"]["value"] = "changed"
    assert original == observations()
    code = {"source": {"workspace": "example", "object": "capture"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original_code = deepcopy(code)
    body = replacement_definition(code)
    assert body == {"ports": [port("input", "in"), port("old", "in"), port("new", "in"),
                              port("run", "in", action=True), port("value")],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**code, "entrypoint": "execute_replace"}}}
    other = replacement_definition(code)
    body["ports"][0]["type"].clear()
    body["implementation"]["code"]["source"].clear()
    body["state"]["initial"]["edit"] = True
    assert code == original_code
    assert replacement_definition(code) == other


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
    """Independent complete rows: a refusal retains identity/receipt, no occurrence."""
    after = rows(runtime)
    fingerprint = hashlib.sha256(wire(submitted)).hexdigest()
    expected = deepcopy(before)
    expected["commands"] = sorted(before["commands"] + [(submitted["id"], fingerprint)], key=repr)
    expected["receipts"] = sorted(before["receipts"] + [
        (submitted["id"], fingerprint, wire(receipt))], key=repr)
    assert after == expected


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
    return receipt


def graph(runtime, sink, *, value="name={{person}}\r\n{{person}}", old="{{person}}", new="Ada"):
    root = page(runtime)
    codes = {name: retain_module(runtime, root, name) for name in ("text", "text_replace", "node_library")}
    declarations = {"text": put(runtime, text_definition(codes["text"])),
        "replace": put(runtime, replacement_definition(codes["text_replace"])),
        "encode": put(runtime, node_definition(codes["node_library"], "encode_text"))}
    declarations["sink"] = definition(runtime, runtime.sources, '''
from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(bytes(inputs["input"]["value"]["value"]))
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in", schema={}), port("value", schema={})],
        behavior="explicit", effects=["local_commit"])
    assert execution_rows(runtime) == [] and sink.read_bytes() == b"sink-sentinel|"
    refs = edit(runtime, root, [
        add("source", declarations["text"], initial={"text": value}),
        add("old", declarations["text"], initial={"text": old}),
        add("new", declarations["text"], initial={"text": new}),
        add("replace", declarations["replace"]), add("encode", declarations["encode"]),
        add("sink", declarations["sink"], {"sink": str(sink)})])["refs"]
    assert execution_rows(runtime) == [] and sink.read_bytes() == b"sink-sentinel|"
    edit(runtime, root, [binding(("source", "value"), ("replace", "input")),
        binding(("old", "value"), ("replace", "old")), binding(("new", "value"), ("replace", "new")),
        binding(("replace", "value"), ("encode", "input")), binding(("encode", "value"), ("sink", "input"))])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    return refs, declarations, codes


def count_replacement_calls(monkeypatch):
    module = importlib.import_module("plaina.runtime")
    load = module.load_leaf
    calls = []

    def observe(code, source):
        function = load(code, source)
        if code["entrypoint"] != "execute_replace":
            return function

        def execute(context, inputs):
            calls.append(context.execution)
            return function(context, inputs)
        return execute

    monkeypatch.setattr(module, "load_leaf", observe)
    return calls


def assert_input_capture(runtime, observation, value):
    capture = observation["sources"][-1]
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    assert capture == {"kind": "capture", "ref": capture["ref"], "revision": digest,
                       "sha256": digest, "encoding": "utf-8"}
    assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
        "value": tagged(value), "sources": [capture]}


def test_preview_capture_encode_sink_edit_reopen_and_replay(tmp_path, monkeypatch):
    workspace, sink, sentinel = tmp_path / "workspace", tmp_path / "sink.bin", tmp_path / "source.txt"
    sink.write_bytes(b"sink-sentinel|")
    sentinel.write_bytes(b"source-sentinel\r\n")
    calls = count_replacement_calls(monkeypatch)
    source_sentinels = {Path(importlib.import_module("plaina." + name).__file__):
        (ROOT / "src/plaina" / (name + ".py")).read_bytes()
        for name in ("text", "text_replace", "node_library")}
    expected = tagged("name=Ada\r\nAda")
    octets = [110, 97, 109, 101, 61, 65, 100, 97, 13, 10, 65, 100, 97]
    with open_workspace(workspace) as runtime:
        refs, declarations, codes = graph(runtime, sink)
        assert calls == []
        before = rows(runtime)
        for _ in range(3):
            assert runtime.evaluate({"node": refs["replace"], "port": "value"})["value"] == expected
            assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {"kind": "json", "value": octets}
            refused = runtime.evaluate({"node": refs["sink"], "port": "value"})
            assert refused["error"]["code"] == "activation_required"
        assert rows(runtime) == before and execution_rows(runtime) == []
        assert sink.read_bytes() == b"sink-sentinel|" and sentinel.read_bytes() == b"source-sentinel\r\n"
        original_request = request(runtime, refs["replace"], "original")
        prior_calls = len(calls)
        receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        assert len(calls) == prior_calls + 1
        assert calls[-1] == receipt["refs"]["execution"]
        original = saved(runtime, receipt)
        assert original["value"] == expected
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and len(execution_rows(runtime)) == 1
        for key, producer, value in (("input", "source", "name={{person}}\r\n{{person}}"),
                                     ("old", "old", "{{person}}"), ("new", "new", "Ada")):
            observation = evidence["inputs"][key]
            assert observation["value"] == tagged(value)
            assert observation["sources"][:2] == [
                {"kind": "state", "ref": refs[producer], "revision": "s0"},
                {"kind": "definition", **declarations["text"]}]
            assert len(observation["sources"]) == 3
            assert_input_capture(runtime, observation, value)
        assert original["sources"] == [
            {"kind": "state", "ref": refs["source"], "revision": "s0"},
            {"kind": "definition", **declarations["text"]},
            evidence["inputs"]["input"]["sources"][-1],
            {"kind": "state", "ref": refs["new"], "revision": "s0"},
            evidence["inputs"]["new"]["sources"][-1],
            {"kind": "state", "ref": refs["old"], "revision": "s0"},
            evidence["inputs"]["old"]["sources"][-1],
            {"kind": "definition", **declarations["replace"]}]
        assert all(path.read_bytes() == data for path, data in source_sentinels.items())
        assert sink.read_bytes() == b"sink-sentinel|"
        # Definitions pin actual immutable code captures as distinct original evidence.
        for name, declaration in (("text", "text"), ("text_replace", "replace"), ("node_library", "encode")):
            body = runtime.inspect(declarations[declaration]["ref"])["body"]
            assert body["implementation"]["code"]["source"] == codes[name]["source"]
            assert runtime.read({"kind": "capture", "capture": codes[name]["source"]})["value"] == tagged(
                (ROOT / "src/plaina" / (name + ".py")).read_bytes().decode("utf-8"))
        # A separate explicit command authorizes the existing ordinary sink boundary.
        sink_request = request(runtime, refs["sink"], "write-once")
        sink_receipt = runtime.invoke(sink_request)
        assert saved(runtime, sink_receipt)["value"] == {"kind": "json", "value": octets}
        assert sink.read_bytes() == b"sink-sentinel|name=Ada\r\nAda"
        assert len(execution_rows(runtime)) == 2
        prior_execution_rows = execution_rows(runtime)
        set_text(runtime, refs["source"], "later {{person}}\n")
        assert execution_rows(runtime) == prior_execution_rows
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["replace"], "port": "value"})["value"] == tagged("later Ada\n")
        assert rows(runtime) == before
        later = submit(runtime, refs["replace"], "later")
        assert saved(runtime, later)["value"] == tagged("later Ada\n")
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        # Returned observations and declarations cannot mutate persisted observations.
        tampered = saved(runtime, receipt)
        tampered["value"]["value"] = "edited"
        tampered["sources"][0]["ref"].clear()
        detached_definition = runtime.inspect(declarations["replace"]["ref"])
        detached_definition["body"]["implementation"]["code"]["source"].clear()
        assert saved(runtime, receipt) == original
    with open_workspace(workspace) as runtime:
        before, prior_calls = rows(runtime), len(calls)
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert saved(runtime, later)["value"] == tagged("later Ada\n")
        assert runtime.invoke(original_request) == receipt
        assert runtime.invoke(sink_request) == sink_receipt
        conflict = deepcopy(original_request)
        conflict["args"]["inputs"] = {"new": tagged("other")}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert rows(runtime) == before and len(calls) == prior_calls
        assert len(execution_rows(runtime)) == 3
        for key, value in (("input", "name={{person}}\r\n{{person}}"), ("old", "{{person}}"), ("new", "Ada")):
            assert_input_capture(runtime, evidence["inputs"][key], value)
        for name in ("text", "text_replace", "node_library"):
            assert runtime.read({"kind": "capture", "capture": codes[name]["source"]})["value"] == tagged(
                (ROOT / "src/plaina" / (name + ".py")).read_bytes().decode("utf-8"))
        assert sink.read_bytes() == b"sink-sentinel|name=Ada\r\nAda"
        assert sentinel.read_bytes() == b"source-sentinel\r\n"
        assert all(path.read_bytes() == data for path, data in source_sentinels.items())


@pytest.mark.parametrize("inputs,error", [
    ({}, "missing_port"), ({"input": tagged("private")}, "missing_port"),
    ({"input": {"kind": "json", "value": "private"}, "old": tagged("x"), "new": tagged("y")}, "invalid_command"),
    ({"input": tagged("private"), "old": {"kind": "json", "value": "x"}, "new": tagged("y")}, "invalid_command"),
    ({"input": tagged("private"), "old": tagged("x"), "new": {"kind": "text", "value": 7}}, "invalid_command"),
])
def test_missing_and_wrong_inputs_refused_before_admission(tmp_path, monkeypatch, inputs, error):
    calls = count_replacement_calls(monkeypatch)
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf = put(runtime, replacement_definition(retain_module(runtime, root, "text_replace")))
        node = edit(runtime, root, [add("replace", leaf)])["refs"]["replace"]
        before = rows(runtime)
        submitted = request(runtime, node, "refused", inputs)
        receipt = runtime.invoke(submitted)
        assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
        assert receipt["error"]["code"] == error
        assert "private" not in json.dumps(receipt)
        assert execution_rows(runtime) == [] and calls == []
        if type(inputs.get("new", {}).get("value")) is int:
            # Malformed Value is rejected by command validation before registration.
            assert rows(runtime) == before
        else:
            assert_only_refusal_recorded(runtime, before, submitted, receipt)


@pytest.mark.parametrize("value,old,new,error,correction,expected", [
    ("private {{person}}", "", "Ada", "invalid_command", ("old", "{{person}}"), "private Ada"),
    ("a" * 1024, "a", "x" * 100, "size_limit", ("source", "aa"), "x" * 200),
], ids=["empty-needle", "expansion"])
def test_visible_preview_refusal_accepted_failure_and_correction_survive_reopen(
        tmp_path, monkeypatch, value, old, new, error, correction, expected):
    sink, workspace = tmp_path / "sink.bin", tmp_path / "workspace"
    sink.write_bytes(b"sink-sentinel|")
    calls = count_replacement_calls(monkeypatch)
    with open_workspace(workspace) as runtime:
        refs, _, _ = graph(runtime, sink, value=value, old=old, new=new)
        before = rows(runtime)
        for _ in range(2):
            refusal = runtime.evaluate({"node": refs["replace"], "port": "value"})
            assert set(refusal) == {"error"} and refusal["error"]["code"] == error
            assert "private" not in json.dumps(refusal)
        assert rows(runtime) == before and execution_rows(runtime) == []
        failed_request = request(runtime, refs["replace"], "accepted-failure")
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"]["code"] == error and "private" not in json.dumps(evidence["error"])
        assert evidence["inputs"]["input"]["value"] == tagged(value)
        assert_input_capture(runtime, evidence["inputs"]["input"], value)
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        set_text(runtime, refs[correction[0]], correction[1])
        before, prior_calls = rows(runtime), len(calls)
        assert runtime.invoke(failed_request) == failed
        assert rows(runtime) == before and len(calls) == prior_calls
        succeeded = submit(runtime, refs["replace"], "corrected-fresh-command")
        assert saved(runtime, succeeded)["value"] == tagged(expected)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert len(execution_rows(runtime)) == 2 and sink.read_bytes() == b"sink-sentinel|"
    with open_workspace(workspace) as runtime:
        before, prior_calls = rows(runtime), len(calls)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, succeeded)["value"] == tagged(expected)
        assert runtime.invoke(failed_request) == failed
        assert rows(runtime) == before and len(calls) == prior_calls
        assert sink.read_bytes() == b"sink-sentinel|"


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_real_digest_and_artifact_refusal(tmp_path, field, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = retain_module(runtime, root, "text_replace")
        code[field] = "0" * 64
        before = rows(runtime)
        submitted = {"id": "bad-pin", "op": "definition.put", "args": {
            "body": replacement_definition(code)}}
        rejected = runtime.invoke(submitted)
        assert rejected["disposition"] == "rejected" and rejected["error"]["code"] == error
        assert_only_refusal_recorded(runtime, before, submitted, rejected)
        assert execution_rows(runtime) == []
