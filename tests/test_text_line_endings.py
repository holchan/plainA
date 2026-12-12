"""Literal conversion through an isolated wheel, retained code and real storage."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import importlib.metadata
import json
from pathlib import Path
import sqlite3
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
from plaina.text_line_endings import convert_line_endings, execute_convert, line_endings_definition
from test_runtime import EMPTY_STATE, add, binding, command, edit, page, port, put, saved


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module", autouse=True)
def installed_candidate(tmp_path_factory):
    """Bind all behavior below to the real wheel and matching installed bytes."""
    distribution = importlib.metadata.distribution("plaina")
    receipt = json.loads(distribution.read_text("direct_url.json"))
    wheel = Path(url2pathname(urlsplit(receipt["url"]).path))
    assert wheel.suffix == ".whl" and wheel.is_file()
    assert not wheel.is_relative_to(ROOT), "Build from an owned scratch copy"
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == artifact
    installed = Path(importlib.import_module("plaina").__file__).resolve().parent
    assert not installed.is_relative_to(ROOT / "src"), "Use the isolated wheel on PYTHONPATH"
    # sys.prefix can be the qualifier's private virtual environment. The
    # checkout's .venv resolves to the shared dependency cache when configured.
    assert not installed.is_relative_to((ROOT / ".venv").resolve()), "Keep the shared environment unchanged"
    assert not installed.is_relative_to(Path(sys.base_prefix).resolve()), "Keep the base interpreter unchanged"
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


def observations(value="a\r\nb\rc\n\r\n", target="LF"):
    return {key: {"value": tagged(item), "sources": []}
            for key, item in (("input", value), ("target", target))}


def wire(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False,
                      sort_keys=True, separators=(",", ":")).encode("utf-8")


@pytest.mark.parametrize("value,target,expected", [
    ("a\r\nb\rc\n\r\n", "LF", "a\nb\nc\n\n"),
    ("a\r\nb\rc\n\r\n", "CRLF", "a\r\nb\r\nc\r\n\r\n"),
    ("a\r\nb\rc\n\r\n", "CR", "a\rb\rc\r\r"),
    ("\r\r\n\n\n\r", "CRLF", "\r\n\r\n\r\n\r\n\r\n"),
    ("  \x00\u0085\u2028\u2029\U0001f9ed/e\u0301/\u00e9/\"\\\t  ", "LF",
     "  \x00\u0085\u2028\u2029\U0001f9ed/e\u0301/\u00e9/\"\\\t  "),
    ("\x00\u0085\u2028\u2029\r\nend", "CR", "\x00\u0085\u2028\u2029\rend"),
    ("", "CRLF", ""),
])
def test_literal_results_and_idempotent_repeat(value, target, expected):
    assert convert_line_endings(value, target) == expected
    assert convert_line_endings(expected, target) == expected
    assert execute_convert(None, observations(value, target)) == {"value": tagged(expected)}


class StringSubclass(str):
    pass


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


def assert_error(call, code, message=None):
    with pytest.raises(ApiError) as caught:
        call()
    error = caught.value.error
    assert error["code"] == code
    assert error["refs"] == [] and error["evidence"] == []
    assert "private-payload" not in str(caught.value)
    if message is not None:
        assert error["message"] == message


def test_empty_input_still_validates_target_and_unicode():
    for bad in ("", "lf", "CrLf", "CR\n", "private-payload"):
        assert_error(lambda: convert_line_endings("", bad), "invalid_selection",
                     "Line ending target must be LF, CRLF or CR")
    for value, target in (("", "private-payload\ud800"), ("private-payload\udfff", "LF")):
        assert_error(lambda: convert_line_endings(value, target), "invalid_utf8",
                     "Line ending conversion rejected: invalid_utf8")


def test_builtin_types_required_in_both_arguments():
    cycle = []
    cycle.append(cycle)
    for bad in (None, True, 3, float("nan"), float("inf"), b"private-payload",
                {}, cycle, StringSubclass("private-payload")):
        assert_error(lambda: convert_line_endings(bad, "LF"), "invalid_command")
        assert_error(lambda: convert_line_endings("", bad), "invalid_command")


def test_complete_request_and_crlf_expansion_boundaries():
    # Independent compact JSON wire oracles include the full output port map.
    assert len(b'{"value":{"kind":"text","value":""}}') == 36
    for value, expected in (("\n" * 16375, "\r\n" * 16375),
                            ("\n" * 16000 + "\x00" * 250, "\r\n" * 16000 + "\x00" * 250),
                            ("\U0001f9ed" * 1000 + "\n" * 15375,
                             "\U0001f9ed" * 1000 + "\r\n" * 15375)):
        assert len(wire({"value": tagged(expected)})) == 65536
        assert convert_line_endings(value, "CRLF") == expected
        assert execute_convert(None, observations(value, "CRLF")) == {"value": tagged(expected)}
        assert_error(lambda: convert_line_endings(value + "a", "CRLF"), "size_limit",
                     "Line ending conversion exceeds the output limit")
    # This request fits exactly and shrinks on conversion, independently of the
    # result limit. A further byte must be refused by combined-request admission.
    overhead = len(wire({"input": "", "target": "LF"}))
    pairs, padding = divmod(65536 - overhead, 4)
    value = "\r\n" * pairs + "a" * padding
    assert len(wire({"input": value, "target": "LF"})) == 65536
    assert convert_line_endings(value, "LF") == "\n" * pairs + "a" * padding
    assert_error(lambda: convert_line_endings(value + "a", "LF"), "size_limit",
                 "Line ending conversion rejected: size_limit")
    assert_error(lambda: convert_line_endings("\U0001f9ed" * 16385, "LF"), "size_limit")


def test_complete_observation_validation_including_later_provenance():
    cycle = []
    cycle.append(cycle)
    for bad, code in ((cycle, "invalid_command"), ([float("nan")], "invalid_command"),
                      ([float("inf")], "invalid_command"),
                      ([StringSubclass("private-payload")], "invalid_command"),
                      (ListSubclass(), "invalid_command"),
                      (["private-payload\ud800"], "invalid_utf8"),
                      (["x" * 65536], "size_limit"), ([None] * 16384, "size_limit")):
        inputs = observations("", "LF")
        inputs["target"]["sources"] = bad
        assert_error(lambda: execute_convert(None, inputs), code)
    nested = []
    for _ in range(17):
        nested = [nested]
    inputs = observations()
    inputs["target"]["sources"] = nested
    assert_error(lambda: execute_convert(None, inputs), "size_limit")
    for inputs in (None, {}, DictSubclass(observations()), {**observations(), "extra": None},
                   {**observations(), "input": {"value": tagged("private-payload")}},
                   {**observations(), "target": {"value": tagged("LF"), "sources": {}}},
                   {**observations(), "target": {"value": {"kind": "json", "value": "LF"}, "sources": []}}):
        assert_error(lambda: execute_convert(None, inputs), "invalid_command")


def test_inputs_code_and_declarations_are_detached():
    inputs = observations()
    original = deepcopy(inputs)
    result = execute_convert(None, inputs)
    assert inputs == original
    result["value"]["value"] = "edited"
    assert execute_convert(None, inputs) == {"value": tagged("a\nb\nc\n\n")}
    code = {"source": {"workspace": "example", "object": "capture"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original_code = deepcopy(code)
    declaration = line_endings_definition(code)
    assert declaration == {"ports": [port("input", "in"), port("target", "in"),
                                      port("run", "in", action=True), port("value")],
        "defaults": {}, "state": EMPTY_STATE, "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**code, "entrypoint": "execute_convert"}}}
    expected = deepcopy(declaration)
    declaration["ports"][0]["type"].clear()
    declaration["implementation"]["code"]["source"].clear()
    declaration["state"]["initial"]["edit"] = True
    assert code == original_code and line_endings_definition(code) == expected
    cycle = {}
    cycle["source"] = cycle
    assert_error(lambda: line_endings_definition(cycle), "invalid_command")


def rows(runtime):
    """Observe real SQLite rows independently of Runtime's success claims."""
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


def graph(runtime, value="a\r\nb\rc\n\r\n", target="LF"):
    root = page(runtime)
    codes = {name: retain_module(runtime, root, name)
             for name in ("text", "text_line_endings", "node_library")}
    declarations = {"text": put(runtime, text_definition(codes["text"])),
        "convert": put(runtime, line_endings_definition(codes["text_line_endings"])),
        "encode": put(runtime, node_definition(codes["node_library"], "encode_text"))}
    assert execution_count(runtime) == 0
    refs = edit(runtime, root, [add("source", declarations["text"], initial={"text": value}),
        add("target", declarations["text"], initial={"text": target}),
        add("convert", declarations["convert"]), add("encode", declarations["encode"])])["refs"]
    assert execution_count(runtime) == 0
    edit(runtime, root, [binding(("source", "value"), ("convert", "input")),
        binding(("target", "value"), ("convert", "target")),
        binding(("convert", "value"), ("encode", "input"))])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    assert execution_count(runtime) == 0
    return refs, declarations, codes


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_text(runtime, node, value):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": value}})


def count_evaluations(runtime, monkeypatch):
    """Observe leaf evaluation while leaving actual loading and execution intact."""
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


def test_editable_graph_capture_consumer_reopen_and_replay(tmp_path, monkeypatch, installed_candidate):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        calls = count_evaluations(runtime, monkeypatch)
        refs, declarations, codes = graph(runtime)
        assert calls == []
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["convert"], "port": "value"})["value"] == tagged("a\nb\nc\n\n")
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "json", "value": [97, 10, 98, 10, 99, 10, 10]}
        assert rows(runtime) == before and execution_count(runtime) == 0
        original_command = request(runtime, refs["convert"], "original")
        receipt = runtime.invoke(original_command)
        assert receipt["error"] is None and receipt["disposition"] == "accepted"
        original = saved(runtime, receipt)
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and execution_count(runtime) == 1
        assert evidence["definition"] == declarations["convert"]
        assert original["value"] == tagged("a\nb\nc\n\n")
        for key, producer, value in (("input", "source", "a\r\nb\rc\n\r\n"), ("target", "target", "LF")):
            observation = evidence["inputs"][key]
            assert observation["value"] == tagged(value)
            assert observation["sources"][:2] == [
                {"kind": "state", "ref": refs[producer], "revision": "s0"},
                {"kind": "definition", **declarations["text"]}]
            assert len(observation["sources"]) == 3
            assert_input_capture(runtime, observation, value)
            assert all(source in original["sources"] for source in observation["sources"])
        assert {"kind": "definition", **declarations["convert"]} in original["sources"]
        for name, declaration in (("text", "text"), ("text_line_endings", "convert"), ("node_library", "encode")):
            code = runtime.inspect(declarations[declaration]["ref"])["body"]["implementation"]["code"]
            assert code["source"] == codes[name]["source"]
            assert code["sha256"] == codes[name]["sha256"]
            assert code["artifact_sha256"] == installed_candidate
        set_text(runtime, refs["source"], "revised\r\n\x00\u2028\rfinal")
        set_text(runtime, refs["target"], "CRLF")
        assert execution_count(runtime) == 1
        revised_command = request(runtime, refs["convert"], "revised")
        revised_receipt = runtime.invoke(revised_command)
        revised = saved(runtime, revised_receipt)
        assert revised["value"] == tagged("revised\r\n\x00\u2028\r\nfinal")
        revised_evidence = runtime.inspect(revised_receipt["refs"]["execution"])["body"]
        assert revised_evidence["inputs"]["input"]["value"] == tagged("revised\r\n\x00\u2028\rfinal")
        assert revised_evidence["inputs"]["target"]["value"] == tagged("CRLF")
        assert revised_evidence["inputs"]["input"]["sources"][0]["revision"] != "s0"
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
    with open_workspace(workspace) as runtime:
        calls = count_evaluations(runtime, monkeypatch)
        before = rows(runtime)
        assert saved(runtime, receipt) == original
        assert saved(runtime, revised_receipt) == revised
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert runtime.inspect(revised_receipt["refs"]["execution"])["body"] == revised_evidence
        assert runtime.invoke(original_command) == receipt
        assert runtime.invoke(revised_command) == revised_receipt
        assert rows(runtime) == before and calls == [] and execution_count(runtime) == 2
        for name, code in codes.items():
            assert runtime.read({"kind": "capture", "capture": code["source"]})["value"] == tagged(
                (ROOT / "src/plaina" / (name + ".py")).read_bytes().decode("utf-8"))
        assert_input_capture(runtime, evidence["inputs"]["input"], "a\r\nb\rc\n\r\n")
        assert_input_capture(runtime, revised_evidence["inputs"]["input"], "revised\r\n\x00\u2028\rfinal")


def test_semantic_failure_correction_and_original_evidence_survive_reopen(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        refs, _, _ = graph(runtime, value="private-payload\r\n", target="lf")
        before = rows(runtime)
        preview = runtime.evaluate({"node": refs["convert"], "port": "value"})
        assert preview == {"error": {"code": "invalid_selection",
            "message": "Line ending target must be LF, CRLF or CR", "refs": [], "evidence": []}}
        assert rows(runtime) == before and execution_count(runtime) == 0
        failed_command = request(runtime, refs["convert"], "bad-convention")
        failed = runtime.invoke(failed_command)
        assert failed["error"] is None and failed["disposition"] == "accepted"
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"] == preview["error"]
        assert evidence["inputs"]["target"]["value"] == tagged("lf")
        assert_input_capture(runtime, evidence["inputs"]["input"], "private-payload\r\n")
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        set_text(runtime, refs["target"], "CR")
        corrected_command = request(runtime, refs["convert"], "corrected-convention")
        corrected = runtime.invoke(corrected_command)
        assert saved(runtime, corrected)["value"] == tagged("private-payload\r")
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
    with open_workspace(workspace) as runtime:
        calls = count_evaluations(runtime, monkeypatch)
        before = rows(runtime)
        assert runtime.invoke(failed_command) == failed
        assert runtime.invoke(corrected_command) == corrected
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert saved(runtime, corrected)["value"] == tagged("private-payload\r")
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert rows(runtime) == before and calls == [] and execution_count(runtime) == 2


def test_wrong_tag_and_missing_input_refused_without_an_occurrence(tmp_path, monkeypatch):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        declaration = put(runtime, line_endings_definition(retain_module(runtime, root, "text_line_endings")))
        node = edit(runtime, root, [add("convert", declaration)])["refs"]["convert"]
        calls = count_evaluations(runtime, monkeypatch)
        for index, (inputs, code) in enumerate((({}, "missing_port"),
                ({"input": tagged("private-payload")}, "missing_port"),
                ({"input": {"kind": "json", "value": "private-payload"}, "target": tagged("LF")}, "invalid_command"),
                ({"input": tagged("private-payload"), "target": {"kind": "json", "value": "LF"}}, "invalid_command"))):
            before = rows(runtime)
            submitted = request(runtime, node, "refusal-" + str(index), inputs)
            refused = runtime.invoke(submitted)
            assert refused["disposition"] == "rejected" and refused["refs"] == {}
            assert refused["error"]["code"] == code and "private-payload" not in json.dumps(refused)
            expected = deepcopy(before)
            fingerprint = hashlib.sha256(wire(submitted)).hexdigest()
            expected["commands"] = sorted(before["commands"] + [(submitted["id"], fingerprint)], key=repr)
            expected["receipts"] = sorted(before["receipts"] + [(submitted["id"], fingerprint, wire(refused))], key=repr)
            assert rows(runtime) == expected
            assert calls == [] and execution_count(runtime) == 0
