"""Literal padding oracles and installed retained workflows over real storage."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib
import json
from pathlib import Path
import sqlite3
import sys

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from plaina.text_padding import execute_left, execute_right, pad_text, padding_definition
from test_runtime import (EMPTY_STATE, JSON, TEXT, add, binding, command, edit,
                          page, port, put, saved, submit)


def tagged(value, kind="text"):
    return {"kind": kind, "value": value}


def observations(text="7", width=4, fill="0"):
    return {key: {"value": tagged(value, kind), "sources": []}
            for key, value, kind in (("input", text, "text"),
                                     ("width", width, "json"), ("fill", fill, "text"))}


def assert_error(call, code):
    with pytest.raises(ApiError) as caught:
        call()
    error = caught.value.error
    assert error["code"] == code
    assert error["refs"] == [] and error["evidence"] == []
    assert "private" not in json.dumps(error)


@pytest.mark.parametrize("text,width,fill,side,expected,octets", [
    ("7", 4, "0", "left", "0007", b"0007"),
    ("?", 3, ".", "right", "?..", b"?.."),
    ("e\u0301", 3, ".", "right", "e\u0301.", b"e\xcc\x81."),
    ("\U0001f9ed", 2, "\U0001f680", "left", "\U0001f680\U0001f9ed", b"\xf0\x9f\x9a\x80\xf0\x9f\xa7\xad"),
    ("\u00e9", 2, "\u0301", "right", "\u00e9\u0301", b"\xc3\xa9\xcc\x81"),
    ("a\x00\r\n", 6, "\x00", "left", "\x00\x00a\x00\r\n", b"\x00\x00a\x00\r\n"),
    ("$x.*", 6, "$", "right", "$x.*$$", b"$x.*$$"),
    ("", 0, ".", "left", "", b""),
    ("", 3, " ", "right", "   ", b"   "),
    ("longer", 0, "0", "left", "longer", b"longer"),
    ("longer", 3, "0", "right", "longer", b"longer"),
    ("same", 4, "0", "left", "same", b"same"),
    ("", 1024, "0", "left", "0" * 1024, b"0" * 1024),
    ("", 1024, "\U0001f680", "right", "\U0001f680" * 1024, b"\xf0\x9f\x9a\x80" * 1024),
])
def test_literal_codepoint_padding(text, width, fill, side, expected, octets):
    assert pad_text(text, width, fill, side) == expected
    execute = execute_left if side == "left" else execute_right
    supplied = observations(text, width, fill)
    original = deepcopy(supplied)
    result = execute(None, supplied)
    assert result == {"value": tagged(expected)}
    assert result["value"]["value"].encode("utf-8") == octets
    assert supplied == original
    result["value"]["value"] = "returned edit"
    assert execute(None, supplied) == {"value": tagged(expected)}


class StringSubclass(str):
    pass


class IntegerSubclass(int):
    pass


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


@pytest.mark.parametrize("field,bad,code", [
    ("text", None, "invalid_command"), ("text", b"private", "invalid_command"),
    ("text", StringSubclass("private"), "invalid_command"),
    ("text", "private\ud800", "invalid_utf8"),
    ("width", True, "invalid_command"), ("width", False, "invalid_command"),
    ("width", 0.0, "invalid_command"), ("width", 4.0, "invalid_command"),
    ("width", "4", "invalid_command"), ("width", None, "invalid_command"),
    ("width", IntegerSubclass(0), "invalid_command"),
    ("width", -1, "invalid_command"), ("width", 1025, "invalid_command"),
    ("width", float("nan"), "invalid_command"),
    ("width", float("inf"), "invalid_command"),
    ("fill", "", "invalid_command"), ("fill", "ab", "invalid_command"),
    ("fill", "e\u0301", "invalid_command"),
    ("fill", StringSubclass("0"), "invalid_command"),
    ("fill", b"0", "invalid_command"), ("fill", None, "invalid_command"),
    ("fill", "\ud800", "invalid_utf8"), ("fill", "\udfff", "invalid_utf8"),
    ("fill", "\ud83d\ude80", "invalid_utf8"),
    ("side", "center", "invalid_command"), ("side", "LEFT", "invalid_command"),
    ("side", StringSubclass("left"), "invalid_command"),
    ("side", None, "invalid_command"), ("side", "private\ud800", "invalid_utf8"),
])
def test_validate_even_when_no_padding_is_needed(field, bad, code):
    args = {"text": "already-long", "width": 0, "fill": "0", "side": "left"}
    args[field] = bad
    assert_error(lambda: pad_text(**args), code)
    if field != "side":
        for execute in (execute_left, execute_right):
            assert_error(lambda: execute(None, observations(args["text"], args["width"], args["fill"])), code)


def wire_size(value):
    # An independent stdlib oracle counts compact JSON punctuation and escaping.
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


@pytest.mark.parametrize("character", ["a", "\x00", '"', "\U0001f680"])
def test_inclusive_combined_request_byte_limit(character):
    base = {"input": "", "width": 0, "fill": "0", "side": "left"}
    unit = wire_size(character) - 2
    count, remainder = divmod(65536 - wire_size(base), unit)
    text = character * count + "a" * remainder
    assert wire_size({**base, "input": text}) == 65536
    assert pad_text(text, 0, "0", "left") == text
    assert_error(lambda: pad_text(text + "a", 0, "0", "left"), "size_limit")


def test_complete_observation_limits_include_unused_sources_and_detach():
    supplied = observations()
    overhead = wire_size(supplied)
    supplied["fill"]["sources"] = ["a" * (65536 - overhead - 2)]
    assert wire_size(supplied) == 65536
    assert execute_left(None, supplied) == {"value": tagged("0007")}
    supplied["fill"]["sources"][0] += "a"
    assert_error(lambda: execute_left(None, supplied), "size_limit")

    supplied = observations()
    # Root + three groups of ten (including object keys, tags and sources).
    supplied["fill"]["sources"] = [0] * (16384 - 31)
    assert execute_left(None, supplied) == {"value": tagged("0007")}
    supplied["fill"]["sources"].append(0)
    assert_error(lambda: execute_left(None, supplied), "size_limit")

    supplied = observations()
    nested = None
    # Root, observation and sources occupy three container levels.
    for _ in range(13):
        nested = [nested]
    supplied["fill"]["sources"] = [nested]
    assert execute_left(None, supplied) == {"value": tagged("0007")}
    supplied["fill"]["sources"] = [[nested]]
    assert_error(lambda: execute_left(None, supplied), "size_limit")


@pytest.mark.parametrize("bad,code", [
    (object(), "invalid_command"), ((), "invalid_command"),
    (ListSubclass(), "invalid_command"), (DictSubclass(), "invalid_command"),
    (float("nan"), "invalid_command"), (float("-inf"), "invalid_command"),
    ("private\ud800", "invalid_utf8"), ({1: "private"}, "invalid_command"),
])
def test_unused_later_data_cannot_escape_validation(bad, code):
    supplied = observations("longer", 0, "0")
    supplied["fill"]["sources"] = ["first", bad]
    assert_error(lambda: execute_left(None, supplied), code)


def test_cycles_and_malformed_observations_are_refused():
    cycle = []
    cycle.append(cycle)
    supplied = observations()
    supplied["fill"]["sources"] = cycle
    assert_error(lambda: execute_right(None, supplied), "invalid_command")
    assert_error(lambda: pad_text("longer", cycle, ".", "right"), "invalid_command")
    for malformed in (None, [], {}, {**observations(), "extra": {}},
                      DictSubclass(observations())):
        assert_error(lambda: execute_left(None, malformed), "invalid_command")
    for change in (lambda x: x["input"].update(sources=()),
                   lambda x: x["input"].update(extra=True),
                   lambda x: x["input"]["value"].update(kind="json"),
                   lambda x: x["width"]["value"].update(kind="text"),
                   lambda x: x["fill"]["value"].update(extra=True),
                   lambda x: x.update(fill=tagged("0"))):
        supplied = observations()
        change(supplied)
        assert_error(lambda: execute_right(None, supplied), "invalid_command")


def code_record():
    return {"source": {"workspace": "w", "object": "capture"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}


@pytest.mark.parametrize("operation", ["left", "right"])
def test_detached_factory_uses_exact_existing_port_contracts(operation):
    code = code_record()
    body = padding_definition(code, operation)
    assert body["ports"] == [port("input", "in"), port("width", "in", schema=JSON),
        port("fill", "in"), port("run", "in", action=True), port("value")]
    library = node_definition(code, "decode_json")
    assert body["ports"][0]["type"] == library["ports"][0]["type"] == TEXT
    assert body["ports"][1]["type"] == library["ports"][-1]["type"] == JSON
    assert body["defaults"] == {} and body["state"] == EMPTY_STATE
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_" + operation}
    body["ports"][0]["type"].clear()
    body["implementation"]["code"]["source"].clear()
    assert code == code_record()
    assert padding_definition(code, operation)["ports"][0]["type"] == TEXT


@pytest.mark.parametrize("operation", ["center", "LEFT", "", None, False, StringSubclass("left")])
def test_factory_refuses_other_operations(operation):
    assert_error(lambda: padding_definition(code_record(), operation), "invalid_declaration")


def snapshot(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def occurrence_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


def source_code(runtime, owner, module_name):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "An isolated installed candidate wheel is required"
    source = Path(importlib.import_module(module_name).__file__).resolve()
    candidate = Path(__file__).resolve().parents[1] / "src" / Path(*module_name.split(".")).with_suffix(".py")
    data = source.read_bytes()
    assert source != candidate.resolve() and data == candidate.read_bytes()
    file = command(runtime, "file.reference", {"owner": owner, "path": str(source)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == tagged(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_text(runtime, node, text):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": text}})
    return runtime.inspect(node)["body"]["state_revision"]


def evaluate(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


@contextmanager
def padding_calls():
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name in {"execute_left", "execute_right"}:
            calls.append(frame.f_code.co_filename)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


@pytest.mark.parametrize("operation,initial,expected,after", [
    ("left", "7", "0007", "000007"),
    ("right", "e\u0301", "e\u030100", "e\u03010000"),
])
def test_installed_editable_composition_retains_exact_revisions(tmp_path, operation, initial, expected, after):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        owner = page(runtime)
        text_code = source_code(runtime, owner, "plaina.text")
        library_code = source_code(runtime, owner, "plaina.node_library")
        padding_code = source_code(runtime, owner, "plaina.text_padding")
        before = snapshot(runtime)
        body = padding_definition(padding_code, operation)
        assert snapshot(runtime) == before
        defs = {"text": put(runtime, text_definition(text_code)),
                "decode": put(runtime, node_definition(library_code, "decode_json")),
                "padding": put(runtime, body),
                "join": put(runtime, text_definition(text_code, "join")),
                "template": put(runtime, text_definition(text_code, "template"))}
        assert occurrence_count(runtime) == 0
        refs = edit(runtime, owner, [
            add("text", defs["text"], initial={"text": "draft"}),
            add("width", defs["text"], initial={"text": "4"}),
            add("fill", defs["text"], initial={"text": "0"}),
            add("decode", defs["decode"]), add("padding", defs["padding"]),
            add("suffix", defs["text"], initial={"text": "!\r\n\x00"}),
            add("join", defs["join"], {"separator": "|"}),
            add("template", defs["template"], {"values": tagged({}, "json")})])["refs"]
        assert occurrence_count(runtime) == 0
        edit(runtime, owner, [
            binding(("text", "value"), ("padding", "input")),
            binding(("width", "value"), ("decode", "input")),
            binding(("decode", "value"), ("padding", "width")),
            binding(("fill", "value"), ("padding", "fill")),
            binding(("padding", "value"), ("join", "parts"), 0),
            binding(("suffix", "value"), ("join", "parts"), 1),
            binding(("join", "value"), ("template", "pattern"))])
        revision = set_text(runtime, refs["text"], initial)
        assert runtime.inspect(owner)["body"]["graph"]["actions"] == []
        before = snapshot(runtime)
        assert evaluate(runtime, refs["padding"])["value"] == tagged(expected)
        assert evaluate(runtime, refs["template"])["value"] == tagged(expected + "|!\r\n\x00")
        assert snapshot(runtime) == before and occurrence_count(runtime) == 0
        original_request = request(runtime, refs["padding"], "retain-original")
        with padding_calls() as calls:
            receipt = runtime.invoke(original_request)
        assert receipt["error"] is None and receipt["disposition"] == "accepted"
        assert len(calls) == 1 and calls[0].startswith("capture:")
        assert occurrence_count(runtime) == 1
        original = saved(runtime, receipt)
        assert original["value"] == tagged(expected)
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["definition"] == defs["padding"]
        assert evidence["outputs"]["value"] == original
        assert {"kind": "definition", **defs["padding"]} in original["sources"]
        closure = runtime.inspect(evidence["closure"])["body"]
        assert closure["nodes"][refs["padding"]["object"]]["definition"]["implementation"]["code"] == {
            **padding_code, "entrypoint": "execute_" + operation}
        for producer in ("text", "width", "fill"):
            assert closure["nodes"][refs[producer]["object"]]["definition"]["implementation"]["code"] == {
                **text_code, "entrypoint": "plaina.text:text"}
        assert closure["nodes"][refs["decode"]["object"]]["definition"]["implementation"]["code"] == {
            **library_code, "entrypoint": "execute_decode_json"}
        for key, value, producer, state_revision in (
            ("input", tagged(initial), "text", revision),
            ("width", tagged(4, "json"), "width", "s0"),
            ("fill", tagged("0"), "fill", "s0")):
            consumed = evidence["inputs"][key]
            assert consumed["value"] == value
            assert {"kind": "state", "ref": refs[producer], "revision": state_revision} in consumed["sources"]
            assert {"kind": "definition", **defs["text"]} in consumed["sources"]
            assert all(source in original["sources"] for source in consumed["sources"])
            if key != "width":
                capture = consumed["sources"][-1]
                assert capture["kind"] == "capture"
                assert runtime.read({"kind": "capture", "capture": capture["ref"]})["value"] == value
        assert {"kind": "definition", **defs["decode"]} in evidence["inputs"]["width"]["sources"]
        set_text(runtime, refs["width"], "6")
        before = snapshot(runtime)
        assert evaluate(runtime, refs["padding"])["value"] == tagged(after)
        assert saved(runtime, receipt) == original and snapshot(runtime) == before
        later_request = request(runtime, refs["padding"], "retain-later")
        later = runtime.invoke(later_request)
        assert saved(runtime, later)["value"] == tagged(after)
        assert occurrence_count(runtime) == 2
        assert {"kind": "state", "ref": refs["width"], "revision": "s0"} not in saved(runtime, later)["sources"]
        # Returned observations and inspections cannot rewrite canonical records.
        saved(runtime, receipt)["sources"].clear()
        runtime.inspect(receipt["refs"]["execution"])["body"]["inputs"].clear()
        assert saved(runtime, receipt) == original
    with open_workspace(workspace) as runtime:
        before = snapshot(runtime)
        with padding_calls() as calls:
            assert runtime.invoke(original_request) == receipt
            assert runtime.invoke(later_request) == later
            assert saved(runtime, receipt) == original
            assert saved(runtime, later)["value"] == tagged(after)
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert calls == [] and snapshot(runtime) == before


@pytest.mark.parametrize("operation,bad_text,width,fill,code,corrected", [
    ("left", "7", 4, "private", "invalid_command", "0007"),
    ("right", "?", True, ".", "invalid_command", "?..."),
    ("left", "7", 1025, "0", "invalid_command", "0007"),
    ("right", "\x00" * 11000, 0, ".", "size_limit", "7..."),
], ids=["invalid-fill", "boolean-width", "width-excess", "combined-byte-excess"])
def test_retained_failure_correction_and_replay(tmp_path, operation, bad_text, width, fill, code, corrected):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        owner = page(runtime)
        leaf = put(runtime, padding_definition(source_code(runtime, owner, "plaina.text_padding"), operation))
        node = edit(runtime, owner, [add("padding", leaf)])["refs"]["padding"]
        bad_inputs = {key: value["value"] for key, value in observations(bad_text, width, fill).items()}
        bad_request = request(runtime, node, "failed", bad_inputs)
        failure = runtime.invoke(bad_request)
        assert failure["error"] is None and failure["disposition"] == "accepted"
        evidence = runtime.inspect(failure["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"]["code"] == code
        assert "private" not in json.dumps(evidence["error"])
        for key, tagged_value in bad_inputs.items():
            assert evidence["inputs"][key]["value"] == tagged_value
        assert saved(runtime, failure)["error"]["code"] == "execution_unsuccessful"
        good_inputs = {key: value["value"] for key, value in observations(
            "?" if corrected == "?..." else "7", 4, "0" if operation == "left" else ".").items()}
        assert runtime.invoke(request(runtime, node, "failed", good_inputs))["error"]["code"] == "command_conflict"
        good_request = request(runtime, node, "corrected", good_inputs)
        success = runtime.invoke(good_request)
        assert success["error"] is None and saved(runtime, success)["value"] == tagged(corrected)
        assert occurrence_count(runtime) == 2
    with open_workspace(workspace) as runtime:
        before = snapshot(runtime)
        with padding_calls() as calls:
            assert runtime.invoke(bad_request) == failure
            assert runtime.invoke(good_request) == success
            assert runtime.inspect(failure["refs"]["execution"])["body"] == evidence
            assert saved(runtime, failure)["error"]["code"] == "execution_unsuccessful"
            assert saved(runtime, success)["value"] == tagged(corrected)
        assert calls == [] and snapshot(runtime) == before


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_publication_checks_source_and_installed_artifact(tmp_path, field, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        owner = page(runtime)
        code = source_code(runtime, owner, "plaina.text_padding")
        code[field] = "0" * 64
        result = runtime.invoke({"id": "bad-source", "op": "definition.put",
                                 "args": {"body": padding_definition(code, "left")}})
        assert result["disposition"] == "rejected" and result["error"]["code"] == error
        assert occurrence_count(runtime) == 0


@pytest.mark.parametrize("inputs,error", [
    ({}, "missing_port"),
    ({"input": tagged("7"), "width": tagged(4, "json")}, "missing_port"),
    ({"input": tagged("7", "json"), "width": tagged(4, "json"), "fill": tagged("0")}, "invalid_command"),
    ({"input": tagged("private\ud800"), "width": tagged(4, "json"), "fill": tagged("0")}, "invalid_utf8"),
])
def test_invalid_runtime_admission_creates_no_occurrence(tmp_path, inputs, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        owner = page(runtime)
        leaf = put(runtime, padding_definition(source_code(runtime, owner, "plaina.text_padding"), "left"))
        node = edit(runtime, owner, [add("padding", leaf)])["refs"]["padding"]
        with padding_calls() as calls:
            result = runtime.invoke(request(runtime, node, "invalid", inputs))
        assert result["disposition"] == "rejected" and result["error"]["code"] == error
        assert result["refs"] == {} and calls == [] and occurrence_count(runtime) == 0
        assert "private" not in json.dumps(result["error"])


def test_documented_composition_and_correction_are_executable():
    document = Path(__file__).resolve().parents[1] / "docs" / "text-padding.md"
    example = document.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(document), "exec"), {})
