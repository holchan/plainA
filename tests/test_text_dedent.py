"""Literal margins and retained pure composition through an installed wheel."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import importlib.metadata
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from urllib.parse import urlsplit
from urllib.request import url2pathname
import zipfile

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from plaina.text_dedent import dedent_text, execute_dedent, dedent_definition
from test_runtime import EMPTY_STATE, add, binding, command, edit, page, port, put, saved


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module", autouse=True)
def installed_candidate(tmp_path_factory):
    distribution = importlib.metadata.distribution("plaina")
    receipt = json.loads(distribution.read_text("direct_url.json"))
    wheel = Path(url2pathname(urlsplit(receipt["url"]).path))
    assert wheel.suffix == ".whl" and wheel.is_file()
    assert not wheel.is_relative_to(ROOT), "Build from an owned scratch copy"
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == artifact
    installed = Path(importlib.import_module("plaina").__file__).resolve().parent
    assert not installed.is_relative_to(ROOT / "src")
    assert not installed.is_relative_to((ROOT / ".venv").resolve())
    assert not installed.is_relative_to(Path(sys.base_prefix).resolve())
    with zipfile.ZipFile(wheel) as archive:
        for source in (ROOT / "src/plaina").rglob("*.py"):
            relative = source.relative_to(ROOT / "src")
            assert (installed.parent / relative).read_bytes() == source.read_bytes()
            assert archive.read(relative.as_posix()) == source.read_bytes()
    with open_workspace(tmp_path_factory.mktemp("identity") / "workspace") as runtime:
        assert runtime.describe()["artifact_sha256"] == artifact
    return artifact


def tagged(value):
    return {"kind": "text", "value": value}


def observations(value):
    return {"input": {"value": tagged(value), "sources": []}}


def wire(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False,
                      sort_keys=True, separators=(",", ":")).encode("utf-8")


@pytest.mark.parametrize("value,expected", [
    ("  alpha\r\n    beta\r  gamma\n", "alpha\r\n  beta\rgamma\n"),
    ("\t a\n\t  b", "a\n b"),
    (" a\n\tb", " a\n\tb"),
    ("  a\r\n \r\n  b", "a\r\n \r\nb"),
    (" \t a\r \tb\n \t\tc", " a\rb\n\tc"),
    ("\r\n \t\r  a\n\r\n  b\n\t", "\r\n \t\ra\n\r\nb\n\t"),
    ("  \x00\U0001f9ed/e\u0301/\u00e9\r\n  \u0085  x\u2028  y\u2029  z",
     "\x00\U0001f9ed/e\u0301/\u00e9\r\n\u0085  x\u2028  y\u2029  z"),
    ("  \v\f\u00a0x\t  ", "\v\f\u00a0x\t  "),
    ("\t only", "only"),
    ("\t \r\n \r\n\n\r\t", "\t \r\n \r\n\n\r\t"),
    ("", ""),
])
def test_literal_margin_and_exact_terminators(value, expected):
    assert dedent_text(value) == expected
    assert dedent_text(expected) == expected
    assert execute_dedent(None, observations(value)) == {"value": tagged(expected)}


class StringSubclass(str):
    pass


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


def assert_error(call, code):
    with pytest.raises(ApiError) as caught:
        call()
    error = caught.value.error
    assert error["code"] == code and error["refs"] == [] and error["evidence"] == []
    assert error["message"].startswith("Text dedent ")
    assert "private-payload" not in str(caught.value)


def test_strict_types_and_sanitized_unicode_refusals():
    cycle = []
    cycle.append(cycle)
    for bad in (None, True, 3, float("nan"), b"private-payload", {}, cycle,
                StringSubclass("private-payload")):
        with pytest.raises(ApiError) as caught:
            dedent_text(bad)
        assert caught.value.error["code"] == "invalid_command"
        assert "private-payload" not in str(caught.value)
        assert_error(lambda: execute_dedent(None, observations(bad)), "invalid_command")
    for bad in ("private-payload\ud800", "  private-payload\udfff\n"):
        assert_error(lambda: dedent_text(bad), "invalid_utf8")
        assert_error(lambda: execute_dedent(None, observations(bad)), "invalid_utf8")


def test_logical_line_limit_including_blank_lines_and_no_phantom_final_line():
    for ending in ("\r\n", "\r", "\n"):
        value = ("  a" + ending) * 1024
        assert dedent_text(value) == ("a" + ending) * 1024
        assert dedent_text(value[:-len(ending)]) == (("a" + ending) * 1024)[:-len(ending)]
        assert_error(lambda: dedent_text(value + "  b"), "size_limit")
        assert dedent_text(ending * 1024) == ending * 1024
        assert_error(lambda: dedent_text(ending * 1025), "size_limit")
    value = "  a\r\n  b\r  c\n" * 341 + "  d"
    assert dedent_text(value) == "a\r\nb\rc\n" * 341 + "d"
    assert_error(lambda: dedent_text(value + "\n\t"), "size_limit")
    # These Unicode separators stay within a single logical line.
    assert dedent_text("  " + "x\u0085\u2028\u2029" * 1025) == "x\u0085\u2028\u2029" * 1025


def test_complete_tagged_request_output_and_observation_byte_limits():
    # Both complete tagged maps have 36 bytes of compact JSON overhead.
    assert len(wire({"value": tagged("")})) == 36
    assert len(wire({"input": tagged("")})) == 36
    for content, cost in (("x", 1), ("\x00", 6), ("\U0001f9ed", 4), ('"', 2)):
        count, padding = divmod(65536 - 36, cost)
        value = content * count + "z" * padding
        assert len(wire({"input": tagged(value)})) == 65536
        assert len(wire({"value": tagged(value)})) == 65536
        assert dedent_text(value) == value
        assert_error(lambda: dedent_text(value + "x"), "size_limit")
    assert_error(lambda: dedent_text(" " * 65536 + "a"), "size_limit")
    assert_error(lambda: dedent_text("\U0001f9ed" * 16385), "size_limit")
    envelope = observations("")
    overhead = len(wire(envelope))
    value = "x" * (65536 - overhead)
    assert len(wire(observations(value))) == 65536
    assert execute_dedent(None, observations(value)) == {"value": tagged(value)}
    assert_error(lambda: execute_dedent(None, observations(value + "x")), "size_limit")
    # A removable margin cannot make an oversized request admissible.
    assert_error(lambda: execute_dedent(None, observations(" " + value)), "size_limit")


def test_complete_envelope_validation_and_malformed_tags():
    cycle = []
    cycle.append(cycle)
    nested = []
    for _ in range(17):
        nested = [nested]
    for bad, code in ((cycle, "invalid_command"), ([float("nan")], "invalid_command"),
                      ([float("inf")], "invalid_command"),
                      ([StringSubclass("private-payload")], "invalid_command"),
                      (ListSubclass(), "invalid_command"),
                      (["private-payload\ud800"], "invalid_utf8"),
                      (["x" * 65536], "size_limit"), ([None] * 16384, "size_limit"),
                      (nested, "size_limit")):
        inputs = observations("")
        inputs["input"]["sources"] = bad
        assert_error(lambda: execute_dedent(None, inputs), code)
    for bad in (None, {}, DictSubclass(observations("")), {**observations(""), "extra": None},
                {"input": {"value": tagged("private-payload")}},
                {"input": {"value": tagged(""), "sources": {}}},
                {"input": {"value": {"kind": "json", "value": ""}, "sources": []}},
                {"input": {"value": {**tagged(""), "extra": 0}, "sources": []}}):
        with pytest.raises(ApiError) as caught:
            execute_dedent(None, bad)
        assert caught.value.error["code"] == "invalid_command"
        assert "private-payload" not in str(caught.value)


def test_detached_declaration_inputs_and_outputs():
    inputs = observations("  a\n   b")
    before = deepcopy(inputs)
    result = execute_dedent(None, inputs)
    result["value"]["value"] = "edited"
    assert inputs == before
    assert execute_dedent(None, inputs) == {"value": tagged("a\n b")}
    code = {"source": {"workspace": "example", "object": "capture"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    declaration = dedent_definition(code)
    assert declaration == {"ports": [port("input", "in"), port("run", "in", action=True), port("value")],
        "defaults": {}, "state": EMPTY_STATE, "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**code, "entrypoint": "execute_dedent"}}}
    expected = deepcopy(declaration)
    declaration["ports"][0]["type"].clear()
    declaration["implementation"]["code"]["source"].clear()
    declaration["state"]["initial"]["edited"] = True
    assert code == original and dedent_definition(code) == expected
    assert expected["ports"][0]["type"] == text_definition(code)["ports"][0]["type"]
    cycle = {}
    cycle["source"] = cycle
    assert_error(lambda: dedent_definition(cycle), "invalid_command")


def rows(runtime):
    """Observe real persistence independently of success receipts."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


def retain_module(runtime, root, name):
    assert isinstance(runtime.sources, FileStore)
    path = Path(importlib.import_module("plaina." + name).__file__).resolve()
    data = path.read_bytes()
    assert data == (ROOT / "src/plaina" / (name + ".py")).read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == tagged(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


def graph(runtime, value="  alpha\r\n    beta\r  gamma\n"):
    root = page(runtime)
    codes = {name: retain_module(runtime, root, name)
             for name in ("text", "text_dedent", "node_library")}
    declarations = {"text": put(runtime, text_definition(codes["text"])),
        "dedent": put(runtime, dedent_definition(codes["text_dedent"])),
        "join": put(runtime, text_definition(codes["text"], operation="join")),
        "encode": put(runtime, node_definition(codes["node_library"], "encode_text"))}
    assert execution_count(runtime) == 0
    refs = edit(runtime, root, [add("source", declarations["text"], initial={"text": value}),
        add("suffix", declarations["text"], initial={"text": "Done."}),
        add("dedent", declarations["dedent"]), add("encode", declarations["encode"]),
        add("join", declarations["join"])])["refs"]
    assert execution_count(runtime) == 0
    edit(runtime, root, [binding(("source", "value"), ("dedent", "input")),
        binding(("dedent", "value"), ("encode", "input")),
        binding(("dedent", "value"), ("join", "parts"), order=0),
        binding(("suffix", "value"), ("join", "parts"), order=1)])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    assert execution_count(runtime) == 0
    return root, refs, declarations, codes


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_text(runtime, node, value):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": value}})


def count_evaluations(runtime, monkeypatch):
    """Count loads without replacing the retained code or persistence boundary."""
    calls = []
    original = runtime._leaf

    def observe(code):
        calls.append(code)
        return original(code)

    monkeypatch.setattr(runtime, "_leaf", observe)
    return calls


def assert_input_capture(runtime, observation, expected):
    capture = observation["sources"][-1]
    digest = hashlib.sha256(expected.encode("utf-8")).hexdigest()
    assert capture == {"kind": "capture", "ref": capture["ref"], "revision": digest,
                       "sha256": digest, "encoding": "utf-8"}
    assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
        "value": tagged(expected), "sources": [capture]}


def test_real_composition_retains_revisions_reopens_and_replays(tmp_path, monkeypatch, installed_candidate):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        calls = count_evaluations(runtime, monkeypatch)
        root, refs, declarations, codes = graph(runtime)
        assert calls == []
        topology = runtime.inspect(root)["body"]["graph"]
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["dedent"], "port": "value"})["value"] == tagged("alpha\r\n  beta\rgamma\n")
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "json", "value": [97, 108, 112, 104, 97, 13, 10, 32, 32, 98, 101, 116, 97, 13, 103, 97, 109, 109, 97, 10]}
        assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"] == tagged("alpha\r\n  beta\rgamma\nDone.")
        assert rows(runtime) == before and execution_count(runtime) == 0
        original_command = request(runtime, refs["dedent"], "original")
        receipt = runtime.invoke(original_command)
        assert receipt["error"] is None and receipt["disposition"] == "accepted"
        original = saved(runtime, receipt)
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and execution_count(runtime) == 1
        assert evidence["definition"] == declarations["dedent"]
        assert original["value"] == tagged("alpha\r\n  beta\rgamma\n")
        observation = evidence["inputs"]["input"]
        assert observation["value"] == tagged("  alpha\r\n    beta\r  gamma\n")
        assert observation["sources"][:2] == [
            {"kind": "state", "ref": refs["source"], "revision": "s0"},
            {"kind": "definition", **declarations["text"]}]
        assert len(observation["sources"]) == 3
        assert_input_capture(runtime, observation, "  alpha\r\n    beta\r  gamma\n")
        assert all(source in original["sources"] for source in observation["sources"])
        assert {"kind": "definition", **declarations["dedent"]} in original["sources"]
        closure = runtime.inspect(evidence["closure"])["body"]
        assert closure["kind"] == "closure"
        implementation = closure["nodes"][root["object"]]["definition"]["implementation"]
        assert implementation["bindings"] == topology["bindings"]
        assert implementation["actions"] == topology["actions"]
        for key in ("source", "dedent", "encode", "join"):
            declaration = declarations["text" if key == "source" else key]
            assert closure["nodes"][refs[key]["object"]]["instance"]["definition"] == declaration
        for name, declaration in (("text", "text"), ("text_dedent", "dedent"), ("node_library", "encode")):
            code = runtime.inspect(declarations[declaration]["ref"])["body"]["implementation"]["code"]
            assert code["source"] == codes[name]["source"]
            assert code["sha256"] == codes[name]["sha256"]
            assert code["artifact_sha256"] == installed_candidate
        set_text(runtime, refs["source"], "\t \x00\U0001f9ed\r\n\t  e\u0301\u2028")
        assert execution_count(runtime) == 1
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "json", "value": [0, 240, 159, 167, 173, 13, 10, 32, 101, 204, 129, 226, 128, 168]}
        assert rows(runtime) == before
        revised_command = request(runtime, refs["dedent"], "revised")
        revised_receipt = runtime.invoke(revised_command)
        revised = saved(runtime, revised_receipt)
        assert revised["value"] == tagged("\x00\U0001f9ed\r\n e\u0301\u2028")
        revised_evidence = runtime.inspect(revised_receipt["refs"]["execution"])["body"]
        assert revised_evidence["inputs"]["input"]["sources"][0]["revision"] != "s0"
        assert_input_capture(runtime, revised_evidence["inputs"]["input"], "\t \x00\U0001f9ed\r\n\t  e\u0301\u2028")
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
    with open_workspace(workspace) as runtime:
        calls = count_evaluations(runtime, monkeypatch)
        before = rows(runtime)
        assert runtime.inspect(root)["body"]["graph"] == topology
        assert runtime.inspect(evidence["closure"])["body"] == closure
        assert saved(runtime, receipt) == original and saved(runtime, revised_receipt) == revised
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert runtime.inspect(revised_receipt["refs"]["execution"])["body"] == revised_evidence
        assert runtime.invoke(original_command) == receipt
        assert runtime.invoke(revised_command) == revised_receipt
        assert rows(runtime) == before and calls == [] and execution_count(runtime) == 2
        changed = deepcopy(original_command)
        changed["args"]["inputs"] = {"input": tagged("new")}
        conflict = runtime.invoke(changed)
        assert conflict["error"]["code"] == "command_conflict" and conflict["refs"] == {}
        assert calls == [] and execution_count(runtime) == 2
        for name, code in codes.items():
            assert runtime.read({"kind": "capture", "capture": code["source"]})["value"] == tagged(
                (ROOT / "src/plaina" / (name + ".py")).read_bytes().decode("utf-8"))


def test_oversized_semantic_failure_correction_and_reopen(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    oversized = "  private-payload\n" * 1025
    with open_workspace(workspace) as runtime:
        _, refs, _, _ = graph(runtime, value=oversized)
        before = rows(runtime)
        preview = runtime.evaluate({"node": refs["dedent"], "port": "value"})
        assert preview == {"error": {"code": "size_limit", "message": "Text dedent rejected: size_limit",
                                     "refs": [], "evidence": []}}
        assert rows(runtime) == before and execution_count(runtime) == 0
        failed_command = request(runtime, refs["dedent"], "oversized")
        failed = runtime.invoke(failed_command)
        assert failed["error"] is None and failed["disposition"] == "accepted"
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"] == preview["error"]
        assert evidence["inputs"]["input"]["value"] == tagged(oversized)
        assert_input_capture(runtime, evidence["inputs"]["input"], oversized)
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        # Downstream preview also refuses; it cannot publish partial encoded data.
        assert runtime.evaluate({"node": refs["encode"], "port": "value"}) == preview
        set_text(runtime, refs["source"], "  corrected\r\n    detail")
        corrected_command = request(runtime, refs["dedent"], "corrected")
        corrected = runtime.invoke(corrected_command)
        assert saved(runtime, corrected)["value"] == tagged("corrected\r\n  detail")
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
    with open_workspace(workspace) as runtime:
        calls = count_evaluations(runtime, monkeypatch)
        before = rows(runtime)
        assert runtime.invoke(failed_command) == failed
        assert runtime.invoke(corrected_command) == corrected
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert saved(runtime, corrected)["value"] == tagged("corrected\r\n  detail")
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert rows(runtime) == before and calls == [] and execution_count(runtime) == 2


def test_missing_port_and_malformed_tags_refused_before_admission(tmp_path, monkeypatch):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        declaration = put(runtime, dedent_definition(retain_module(runtime, root, "text_dedent")))
        node = edit(runtime, root, [add("dedent", declaration)])["refs"]["dedent"]
        calls = count_evaluations(runtime, monkeypatch)
        for index, (inputs, code, registered) in enumerate((({}, "missing_port", True),
                ({"input": {"kind": "json", "value": "private-payload"}}, "invalid_command", True),
                ({"input": {**tagged("private-payload"), "extra": True}}, "invalid_command", False),
                ({"input": {"kind": "text"}}, "invalid_command", False))):
            before = rows(runtime)
            submitted = request(runtime, node, "refusal-" + str(index), inputs)
            refused = runtime.invoke(submitted)
            assert refused["disposition"] == "rejected" and refused["refs"] == {}
            assert refused["error"]["code"] == code and "private-payload" not in json.dumps(refused)
            expected = deepcopy(before)
            if registered:
                fingerprint = hashlib.sha256(wire(submitted)).hexdigest()
                expected["commands"] = sorted(before["commands"] + [(submitted["id"], fingerprint)], key=repr)
                expected["receipts"] = sorted(before["receipts"] + [(submitted["id"], fingerprint, wire(refused))], key=repr)
            assert rows(runtime) == expected
            assert calls == [] and execution_count(runtime) == 0


def test_preparation_and_dedent_run_never_activate_connected_effect(tmp_path):
    sink = tmp_path / "published.txt"
    source = '''from pathlib import Path
def execute(context, inputs):
    settings = context.runtime.inspect(context.instance)["body"]["settings"]
    Path(settings["sink"]).write_bytes(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]["value"]}
'''
    with open_workspace(tmp_path / "workspace") as runtime:
        root, refs, declarations, _ = graph(runtime)
        capture = command(runtime, "file.create", {"owner": root, "relative_path": "sink.py",
            "content": source, "encoding": "utf-8", "immutable": True})["refs"]["capture"]
        body = dedent_definition({"source": capture,
            "sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"]})
        body["implementation"]["code"]["entrypoint"] = "execute"
        body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
        sink_declaration = put(runtime, body)
        sink_node = edit(runtime, root, [add("sink", sink_declaration, settings={"sink": str(sink)}),
            binding(("dedent", "value"), ("sink", "input"))])["refs"]["sink"]
        assert not sink.exists() and execution_count(runtime) == 0
        assert runtime.evaluate({"node": refs["dedent"], "port": "value"})["value"] == tagged("alpha\r\n  beta\rgamma\n")
        retained = runtime.invoke(request(runtime, refs["dedent"], "retain-only"))
        assert saved(runtime, retained)["value"] == tagged("alpha\r\n  beta\rgamma\n")
        set_text(runtime, refs["source"], "  corrected")
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "json", "value": [99, 111, 114, 114, 101, 99, 116, 101, 100]}
        assert not sink.exists() and execution_count(runtime) == 1
    with open_workspace(tmp_path / "workspace") as runtime:
        assert not sink.exists() and execution_count(runtime) == 1
        # Positive control: the same real sink writes only on its own Run.
        result = runtime.invoke(request(runtime, sink_node, "publish-explicitly"))
        assert saved(runtime, result)["value"] == tagged("corrected")
        assert sink.read_bytes() == b"corrected" and execution_count(runtime) == 2


def test_documented_public_workflow(tmp_path):
    document = (ROOT / "docs/text-dedent.md").read_text(encoding="utf-8")
    example = document.split("```python\n", 1)[1].split("\n```", 1)[0]
    script = tmp_path / "dedent_example.py"
    script.write_text(example, encoding="utf-8")
    result = subprocess.run([sys.executable, "-B", str(script)], cwd=tmp_path,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
