"""Literal indentation through an isolated wheel, FileStore and real SQLite."""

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
from plaina.text_indent import execute_indent, indent_definition, indent_text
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
    assert not installed.is_relative_to(ROOT / "src"), "Use the isolated wheel on PYTHONPATH"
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


def observations(text="A\r\n\rB\n", prefix=">"):
    return {key: {"value": tagged(value), "sources": []}
            for key, value in (("input", text), ("prefix", prefix))}


def wire(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


@pytest.mark.parametrize("text,prefix,expected,expected_bytes", [
    ("A\r\n\rB\n", ">", ">A\r\n>\r>B\n", b">A\r\n>\r>B\n"),
    ("\n", ">", ">\n", b">\n"),
    ("A\nB", ">", ">A\n>B", b">A\n>B"),
    ("", ">", "", b""),
    ("\r\r\n\nZ\r", "  ", "  \r  \r\n  \n  Z\r", b"  \r  \r\n  \n  Z\r"),
    ("\x00\U0001f9ed/e\u0301/\u00e9\u0085\u2028\u2029\v\f\n", "\t> ",
     "\t> \x00\U0001f9ed/e\u0301/\u00e9\u0085\u2028\u2029\v\f\n",
     b"\t> \x00\xf0\x9f\xa7\xad/e\xcc\x81/\xc3\xa9\xc2\x85\xe2\x80\xa8\xe2\x80\xa9\v\f\n"),
    ("A\r\n\rB\n", "", "A\r\n\rB\n", b"A\r\n\rB\n"),
    ("x\ny", "\x00\U0001f9ed\u2028", "\x00\U0001f9ed\u2028x\n\x00\U0001f9ed\u2028y",
     b"\x00\xf0\x9f\xa7\xad\xe2\x80\xa8x\n\x00\xf0\x9f\xa7\xad\xe2\x80\xa8y"),
])
def test_literal_lines_and_independent_utf8(text, prefix, expected, expected_bytes):
    result = indent_text(text, prefix)
    assert result == expected and result.encode("utf-8") == expected_bytes
    assert execute_indent(None, observations(text, prefix)) == {"value": tagged(expected)}


class StringSubclass(str):
    pass


class DictSubclass(dict):
    pass


class ListSubclass(list):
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


def test_builtin_types_unicode_and_empty_input_validation():
    for bad in (None, True, 3, float("nan"), b"private-payload", {}, [],
                StringSubclass("private-payload")):
        assert_error(lambda: indent_text(bad, ">"), "invalid_command")
        assert_error(lambda: indent_text("", bad), "invalid_command")
    for text, prefix in (("", "private-payload\ud800"), ("private-payload\udfff", "")):
        assert_error(lambda: indent_text(text, prefix), "invalid_utf8")
    for bad in ("\r", "\n", "private-payload\r\n"):
        assert_error(lambda: indent_text("", bad), "invalid_selection",
                     "Text indentation prefix cannot contain CR or LF")


def test_inclusive_escaped_output_and_one_over_preflight():
    assert len(b'{"value":{"kind":"text","value":""}}') == 36
    # 13,100 lines each cost three JSON bytes for content/ending, plus two
    # for an escaped prefix. Other cases exercise NUL, UTF-8 and quote costs.
    for text, prefix, expected in (
        ("a\n" * 13100, "\\", "\\a\n" * 13100),
        ("a\n" * 13100, '"', '"a\n' * 13100),
        ("\n" * 8186 + "abcdef", "\x00", "\x00\n" * 8186 + "\x00abcdef"),
        ("\n" * 10915 + "\U0001f9edab", "\U0001f9ed", "\U0001f9ed\n" * 10915 + "\U0001f9ed\U0001f9edab"),
    ):
        assert len(wire({"value": tagged(expected)})) == 65536
        assert indent_text(text, prefix) == expected
        assert execute_indent(None, observations(text, prefix)) == {"value": tagged(expected)}
        # Add content within the last existing line, so expansion is exactly
        # one byte over rather than introducing another prefixed line.
        oversized = text[:-1] + "a\n" if text.endswith("\n") else text + "a"
        expected_over = expected[:-1] + "a\n" if expected.endswith("\n") else expected + "a"
        assert len(wire({"value": tagged(expected_over)})) == 65537
        assert_error(lambda: indent_text(oversized, prefix), "size_limit",
                     "Text indentation exceeds the output limit")
        assert_error(lambda: execute_indent(None, observations(oversized, prefix)), "size_limit")
    assert_error(lambda: indent_text("\U0001f9ed" * 16385, ""), "size_limit")
    assert_error(lambda: indent_text("", "a" * 65537), "size_limit")


def test_complete_tagged_request_and_complete_observation_budgets():
    # A validated no-op can hit request admission before the smaller result.
    overhead = len(wire({"input": tagged(""), "prefix": tagged("")}))
    text = "a" * (65536 - overhead)
    assert len(wire({"input": tagged(text), "prefix": tagged("")})) == 65536
    assert indent_text(text, "") == text
    assert_error(lambda: indent_text(text + "a", ""), "size_limit")
    overhead = len(wire(observations("", "")))
    text = "a" * (65536 - overhead)
    assert len(wire(observations(text, ""))) == 65536
    assert execute_indent(None, observations(text, "")) == {"value": tagged(text)}
    assert_error(lambda: execute_indent(None, observations(text + "a", "")), "size_limit")
    cycle = []
    cycle.append(cycle)
    nested = []
    for _ in range(17):
        nested = [nested]
    for bad, code in ((cycle, "invalid_command"), ([float("nan")], "invalid_command"),
                      ([float("inf")], "invalid_command"), (ListSubclass(), "invalid_command"),
                      ([StringSubclass("private-payload")], "invalid_command"),
                      (["private-payload\ud800"], "invalid_utf8"),
                      ([None] * 16384, "size_limit"), (nested, "size_limit"),
                      (["x" * 65536], "size_limit")):
        inputs = observations("", "")
        inputs["prefix"]["sources"] = bad
        assert_error(lambda: execute_indent(None, inputs), code)
    for inputs in (None, {}, DictSubclass(observations()), {**observations(), "extra": None},
                   {**observations(), "input": {"value": tagged("private-payload")}},
                   {**observations(), "prefix": {"value": tagged(">"), "sources": {}}},
                   {**observations(), "prefix": {"value": {"kind": "json", "value": ">"}, "sources": []}}):
        assert_error(lambda: execute_indent(None, inputs), "invalid_command")


def test_detached_inputs_code_and_ordinary_declaration():
    inputs = observations()
    original = deepcopy(inputs)
    result = execute_indent(None, inputs)
    result["value"]["value"] = "edited"
    assert inputs == original
    assert execute_indent(None, inputs) == {"value": tagged(">A\r\n>\r>B\n")}
    code = {"source": {"workspace": "example", "object": "capture"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original_code = deepcopy(code)
    declaration = indent_definition(code)
    assert declaration == {"ports": [port("input", "in"), port("prefix", "in"),
                                      port("run", "in", action=True), port("value")],
        "defaults": {}, "state": EMPTY_STATE, "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": {**code, "entrypoint": "execute_indent"}}}
    expected = deepcopy(declaration)
    declaration["ports"][0]["type"].clear()
    declaration["implementation"]["code"]["source"].clear()
    declaration["state"]["initial"]["edit"] = True
    assert code == original_code and indent_definition(code) == expected
    cycle = {}
    cycle["source"] = cycle
    assert_error(lambda: indent_definition(cycle), "invalid_command")
    assert_error(lambda: indent_definition([]), "invalid_command")


def rows(runtime):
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


def graph(runtime, sink_path):
    root = page(runtime)
    codes = {name: retain_module(runtime, root, name)
             for name in ("text", "text_indent", "node_library")}
    declarations = {"text": put(runtime, text_definition(codes["text"])),
        "indent": put(runtime, indent_definition(codes["text_indent"])),
        "encode": put(runtime, node_definition(codes["node_library"], "encode_text"))}
    # The explicit sink has a real observable effect if it is accidentally run.
    sink_source = ('from pathlib import Path\n'
        'def execute(context, inputs):\n'
        '    settings = context.runtime.inspect(context.instance)["body"]["settings"]\n'
        '    Path(settings["path"]).write_bytes(inputs["input"]["value"]["value"].encode("utf-8"))\n'
        '    return {"value": inputs["input"]["value"]}\n')
    file = command(runtime, "file.create", {"owner": root, "relative_path": "sink.py",
        "content": sink_source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    declarations["sink"] = put(runtime, {"ports": [port("input", "in"),
        port("run", "in", action=True), port("value")], "defaults": {}, "state": EMPTY_STATE,
        "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "python", "code": {"source": capture,
            "sha256": hashlib.sha256(sink_source.encode("utf-8")).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute"}}})
    assert execution_count(runtime) == 0
    refs = edit(runtime, root, [add("source", declarations["text"], initial={"text": "A\r\n\rB\n"}),
        add("prefix", declarations["text"], initial={"text": ">"}),
        add("indent", declarations["indent"]), add("encode", declarations["encode"]),
        add("sink", declarations["sink"], {"path": str(sink_path)})])["refs"]
    assert execution_count(runtime) == 0
    edit(runtime, root, [binding(("source", "value"), ("indent", "input")),
        binding(("prefix", "value"), ("indent", "prefix")),
        binding(("indent", "value"), ("encode", "input")),
        binding(("indent", "value"), ("sink", "input"))])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    assert execution_count(runtime) == 0 and not sink_path.exists()
    return root, refs, declarations, codes


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_text(runtime, node, value):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": value}})
    return runtime.inspect(node)["body"]["state_revision"]


def count_evaluations(runtime, monkeypatch):
    calls = []
    original = runtime._leaf

    def observe(code):
        calls.append(code)
        return original(code)

    monkeypatch.setattr(runtime, "_leaf", observe)
    return calls


def assert_input_capture(runtime, observation, expected, producer, revision, definition):
    assert observation["value"] == tagged(expected)
    assert observation["sources"][:2] == [
        {"kind": "state", "ref": producer, "revision": revision},
        {"kind": "definition", **definition}]
    assert len(observation["sources"]) == 3
    capture = observation["sources"][-1]
    digest = hashlib.sha256(expected.encode("utf-8")).hexdigest()
    assert capture == {"kind": "capture", "ref": capture["ref"], "revision": digest,
                       "sha256": digest, "encoding": "utf-8"}
    assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
        "value": tagged(expected), "sources": [capture]}


def test_editable_composition_correction_retention_and_reopen(tmp_path, monkeypatch, installed_candidate):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "unsent.txt"
    records = []
    with open_workspace(workspace) as runtime:
        calls = count_evaluations(runtime, monkeypatch)
        root, refs, declarations, codes = graph(runtime, sink)
        assert calls == []
        before = rows(runtime)
        assert runtime.evaluate({"node": refs["indent"], "port": "value"})["value"] == tagged(">A\r\n>\r>B\n")
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "json", "value": [62, 65, 13, 10, 62, 13, 62, 66, 10]}
        assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert rows(runtime) == before and execution_count(runtime) == 0 and not sink.exists()
        # A successful original, a revised input with an invalid prefix, then
        # correction of that prefix: each explicit command retains its own facts.
        cases = [("original", "A\r\n\rB\n", ">", ">A\r\n>\r>B\n"),
                 ("invalid-prefix", "revised\r\n\x00\U0001f9ed/e\u0301", "private-payload\n", None),
                 ("corrected-prefix", "revised\r\n\x00\U0001f9ed/e\u0301", "  ",
                  "  revised\r\n  \x00\U0001f9ed/e\u0301")]
        for index, (identity, text, prefix, expected) in enumerate(cases):
            if index == 1:
                set_text(runtime, refs["source"], text)
            if index:
                set_text(runtime, refs["prefix"], prefix)
            revisions = {key: runtime.inspect(refs[key])["body"]["state_revision"] for key in ("source", "prefix")}
            assert execution_count(runtime) == index and not sink.exists()
            before = rows(runtime)
            preview = runtime.evaluate({"node": refs["indent"], "port": "value"})
            assert rows(runtime) == before and execution_count(runtime) == index
            submitted = request(runtime, refs["indent"], identity)
            receipt = runtime.invoke(submitted)
            assert receipt["error"] is None and receipt["disposition"] == "accepted"
            evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
            output = saved(runtime, receipt)
            if expected is None:
                assert evidence["status"] == "failed" and evidence["outputs"] is None
                assert evidence["error"] == preview["error"] == {
                    "code": "invalid_selection", "message": "Text indentation prefix cannot contain CR or LF",
                    "refs": [], "evidence": []}
                assert output["error"]["code"] == "execution_unsuccessful"
            else:
                assert evidence["status"] == "succeeded" and output["value"] == tagged(expected)
                assert preview["value"] == tagged(expected)
                assert all(source in output["sources"] for item in evidence["inputs"].values()
                           for source in item["sources"])
            for key, producer, value in (("input", "source", text), ("prefix", "prefix", prefix)):
                assert_input_capture(runtime, evidence["inputs"][key], value, refs[producer],
                                     revisions[producer], declarations["text"])
            closure = runtime.inspect(evidence["closure"])["body"]
            for name, key in (("text", "source"), ("text_indent", "indent"), ("node_library", "encode")):
                code = closure["nodes"][refs[key]["object"]]["definition"]["implementation"]["code"]
                assert code == {**codes[name], "entrypoint": {
                    "text": "plaina.text:text", "text_indent": "execute_indent", "node_library": "execute_encode_text"}[name]}
                assert code["artifact_sha256"] == installed_candidate
            topology = closure["nodes"][root["object"]]["definition"]["implementation"]
            assert topology["bindings"] == runtime.inspect(root)["body"]["graph"]["bindings"]
            records.append((submitted, receipt, evidence, output, closure))
            assert execution_count(runtime) == index + 1 and not sink.exists()
        # Change authored topology too; the first captured closure is immutable.
        selected = runtime.inspect(root)["body"]["graph"]["bindings"][0]
        edit(runtime, root, [{"kind": "disconnect", "binding": selected}])
        for _, receipt, evidence, output, closure in records:
            assert saved(runtime, receipt) == output
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
            assert runtime.inspect(evidence["closure"])["body"] == closure
    with open_workspace(workspace) as runtime:
        calls = count_evaluations(runtime, monkeypatch)
        before = rows(runtime)
        for submitted, receipt, evidence, output, closure in records:
            assert runtime.invoke(submitted) == receipt
            assert saved(runtime, receipt) == output
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
            assert runtime.inspect(evidence["closure"])["body"] == closure
            for observation in evidence["inputs"].values():
                capture = observation["sources"][-1]
                assert runtime.read({"kind": "capture", "capture": capture["ref"]})["value"] == observation["value"]
        assert calls == [] and rows(runtime) == before
        assert execution_count(runtime) == 3 and not sink.exists()
        # Positive control for the observable sink: only its own deliberate
        # activation writes, using the corrected source and prefix after rewire.
        edit(runtime, root, [binding(("source", "value"), ("indent", "input"))])
        sent = runtime.invoke(request(runtime, refs["sink"], "deliberate-sink"))
        assert sent["error"] is None
        assert sink.read_bytes() == b"  revised\r\n  \x00\xf0\x9f\xa7\xad/e\xcc\x81"
        assert execution_count(runtime) == 4


def test_code_and_artifact_pins_and_missing_or_wrong_inputs(tmp_path, monkeypatch):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = retain_module(runtime, root, "text_indent")
        declaration = indent_definition(code)
        published = put(runtime, declaration)
        calls = count_evaluations(runtime, monkeypatch)
        for key, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            changed = deepcopy(declaration)
            changed["implementation"]["code"][key] = "0" * 64
            before = execution_count(runtime)
            refused = runtime.invoke({"id": "bad-" + key, "op": "definition.put", "args": {"body": changed}})
            assert refused["disposition"] == "rejected" and refused["refs"] == {}
            assert refused["error"]["code"] == error
            assert execution_count(runtime) == before and calls == []
        node = edit(runtime, root, [add("indent", published)])["refs"]["indent"]
        for index, (inputs, error) in enumerate((({}, "missing_port"),
                ({"input": tagged("private-payload")}, "missing_port"),
                ({"input": {"kind": "json", "value": "private-payload"}, "prefix": tagged(">")}, "invalid_command"),
                ({"input": tagged("private-payload"), "prefix": {"kind": "json", "value": ">"}}, "invalid_command"))):
            refused = runtime.invoke(request(runtime, node, "refusal-" + str(index), inputs))
            assert refused["disposition"] == "rejected" and refused["refs"] == {}
            assert refused["error"]["code"] == error
            assert "private-payload" not in json.dumps(refused)
            assert execution_count(runtime) == 0 and calls == []
        # Oversized expansion is admitted but produces no partial saved result.
        failed = runtime.invoke(request(runtime, node, "too-large", {"input": tagged("\n" * 10000), "prefix": tagged("\x00")}))
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failed["error"] is None and evidence["status"] == "failed"
        assert evidence["outputs"] is None and evidence["error"]["code"] == "size_limit"
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
