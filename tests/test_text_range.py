"""Exact ranges, installed leaf composition and durable evidence at real boundaries."""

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
from plaina.text_range import execute_slice, range_definition, slice_text
from test_runtime import add, binding, command, edit, page, port, put, saved, submit


# Literal Unicode and octets are independently authored; no helper computes an oracle.
TEXT = "A🧭é\r\nZ"
EXCERPT = "🧭é\r\n"
OCTETS = b"\xf0\x9f\xa7\xade\xcc\x81\r\n"
TEXT_OCTETS = b"A\xf0\x9f\xa7\xade\xcc\x81\r\nZ"
JOINED = "🧭é\r\n|é\x00!"
JOINED_OCTETS = b"\xf0\x9f\xa7\xade\xcc\x81\r\n|\xc3\xa9\x00!"
TEXT_TYPE = {"type": "object", "required": ["kind", "value"],
    "additionalProperties": False,
    "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
START_TYPE = {"type": "object", "required": ["kind", "value"],
    "additionalProperties": False,
    "properties": {"kind": {"const": "json"}, "value": {"type": "integer", "minimum": 0}}}
COUNT_TYPE = {"type": "object", "required": ["kind", "value"],
    "additionalProperties": False,
    "properties": {"kind": {"const": "json"},
                   "value": {"type": "integer", "minimum": 0, "maximum": 65536}}}


def tagged(value, kind="json"):
    return {"kind": kind, "value": value}


def inputs(value=TEXT, start=1, count=5):
    return {"input": tagged(value, "text"), "start": tagged(start), "count": tagged(count)}


def observations(value=TEXT, start=1, count=5):
    return {key: {"value": value, "sources": []}
            for key, value in inputs(value, start, count).items()}


@pytest.mark.parametrize("value,start,count,expected,octets", [
    (TEXT, 1, 5, EXCERPT, OCTETS),
    (TEXT, 3, 1, "́", b"\xcc\x81"),
    ("abc", 2, 5, "c", b"c"),
    ("abc", 3, 1, "", b""),
    ("abc", 0, 3, "abc", b"abc"),
    ("abc", 0, 0, "", b""),
    ("abc", (1 << 256) - 1, 65536, "", b""),
    ("", 0, 65536, "", b""),
    ("", (1 << 256) - 1, 0, "", b""),
    ("a\x00b", 1, 1, "\x00", b"\x00"),
    ("a\rb\nc\r\nd", 1, 6, "\rb\nc\r\n", b"\rb\nc\r\n"),
    ("\r\n", 0, 1, "\r", b"\r"),
    ("\r\n", 1, 1, "\n", b"\n"),
    ("🚀🧭", 1, 1, "🧭", b"\xf0\x9f\xa7\xad"),
    ("é/é", 0, 4, "é/é", b"\xc3\xa9/e\xcc\x81"),
    ("é/é", 2, 1, "e", b"e"),
])
def test_literal_codepoint_ranges(value, start, count, expected, octets):
    assert slice_text(value, start=start, count=count) == expected
    result = execute_slice(None, observations(value, start, count))
    assert result == {"value": tagged(expected, "text")}
    assert result["value"]["value"].encode("utf-8") == octets


class StringSubclass(str):
    pass


class IntegerSubclass(int):
    pass


@pytest.mark.parametrize("value,start,count,code", [
    (None, 0, 0, "invalid_command"),
    (b"", 0, 0, "invalid_command"),
    (StringSubclass(""), 0, 0, "invalid_command"),
    ("", True, 0, "invalid_command"),
    ("", 0, False, "invalid_command"),
    ("", IntegerSubclass(0), 0, "invalid_command"),
    ("", 0, IntegerSubclass(0), "invalid_command"),
    ("", 0.0, 0, "invalid_command"),
    ("", 0, "0", "invalid_command"),
    ("", -1, 0, "invalid_command"),
    ("", 999, -1, "invalid_command"),
    ("", 1 << 256, 0, "size_limit"),
    ("", 1 << 100000, 0, "size_limit"),
    ("", 999, 65537, "size_limit"),
    ("", 0, 1 << 100000, "size_limit"),
    ("private\ud800", 999, 0, "invalid_utf8"),
    ("\udfffprivate", 0, 0, "invalid_utf8"),
    ("a" * 65537, 999999, 0, "size_limit"),
    ("🧭" * 16385, 999999, 0, "size_limit"),
    ("\x00" * 11000, 999999, 0, "size_limit"),
    ('"' * 33000, 0, 0, "size_limit"),
    ("a" * 65536, 0, 0, "size_limit"),
], ids=["none", "bytes", "string-subclass", "boolean-start", "boolean-count",
        "start-subclass", "count-subclass", "float-start", "string-count",
        "negative-start", "negative-count", "257-bit-start", "huge-start",
        "count-excess", "huge-count", "high-surrogate", "low-surrogate",
        "text-byte-excess", "supplementary-byte-excess", "nul-json-escaping",
        "quote-json-escaping", "combined-envelope-excess"])
def test_complete_validation_before_empty_selection(value, start, count, code):
    for invoke in (lambda: slice_text(value, start=start, count=count),
                   lambda: execute_slice(None, observations(value, start, count))):
        with pytest.raises(ApiError) as caught:
            invoke()
        assert caught.value.error == {
            "code": code,
            "message": {"invalid_command": "Text range requires strict text and nonnegative integer selectors",
                        "invalid_utf8": "Text range requires strict Unicode",
                        "size_limit": "Text range exceeds resource limits"}[code],
            "refs": [], "evidence": []}


def test_inclusive_combined_compact_json_budget_and_detached_leaf_result():
    # Independent stdlib wire oracle for the complete tagged request, including selectors.
    overhead = len(json.dumps(inputs("", 0, 65536), ensure_ascii=False,
                              separators=(",", ":")).encode("utf-8"))
    value = "a" * (65536 - overhead)
    supplied = observations(value, 0, 65536)
    original = deepcopy(supplied)
    result = execute_slice(None, supplied)
    assert result == {"value": tagged(value, "text")}
    assert supplied == original
    supplied["input"]["value"]["value"] = "changed"
    result["value"]["value"] = "returned change"
    assert execute_slice(None, original) == {"value": tagged(value, "text")}
    with pytest.raises(ApiError) as caught:
        slice_text(value + "a", start=0, count=65536)
    assert caught.value.error["code"] == "size_limit"


@pytest.mark.parametrize("change", [
    lambda x: x.pop("count"),
    lambda x: x.update(extra={}),
    lambda x: x.update(start=tagged(1)),
    lambda x: x["start"].update(sources=()),
    lambda x: x["input"]["value"].update(kind="json"),
    lambda x: x["count"]["value"].update(kind="text"),
    lambda x: x["start"]["value"].update(extra=True),
])
def test_direct_leaf_refuses_malformed_tagged_inputs(change):
    supplied = observations()
    change(supplied)
    with pytest.raises(ApiError) as caught:
        execute_slice(None, supplied)
    assert caught.value.error["code"] == "invalid_command"


def snapshot(runtime):
    """Independent complete canonical SQLite readback, including source/command tables."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def occurrence_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


@contextmanager
def range_calls():
    """Observe actual retained range evaluations without replacing any leaf or Runtime."""
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name == "execute_slice":
            calls.append(frame.f_code.co_filename)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def source_code(runtime, root, module_name):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "An isolated installed candidate wheel is required"
    source = Path(importlib.import_module(module_name).__file__).resolve()
    candidate = Path(__file__).resolve().parents[1] / "src" / Path(*module_name.split(".")).with_suffix(".py")
    data = source.read_bytes()
    assert source != candidate.resolve()
    assert data == candidate.read_bytes(), "Installed bytes must match this candidate"
    file = command(runtime, "file.reference", {"owner": root, "path": str(source)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == tagged(data.decode("utf-8"), "text")
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def authored_code(runtime, root, name, source):
    file = command(runtime, "file.create", {"owner": root, "relative_path": name,
        "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    return {"source": capture, "sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute"}


def request(runtime, node, identity, supplied=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": supplied or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_state(runtime, node, value):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": value})
    return runtime.inspect(node)["body"]["state_revision"]


def state_source(node, revision="s0"):
    return {"kind": "state", "ref": node, "revision": revision}


def definition_source(declaration):
    return {"kind": "definition", **declaration}


def evaluate(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def declarations(runtime, root):
    text_code = source_code(runtime, root, "plaina.text")
    range_code = source_code(runtime, root, "plaina.text_range")
    library_code = source_code(runtime, root, "plaina.node_library")
    before = snapshot(runtime)
    caller = deepcopy(range_code)
    body = range_definition(range_code)
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["ports"] == [port("input", "in", schema=TEXT_TYPE),
        port("start", "in", schema=START_TYPE), port("count", "in", schema=COUNT_TYPE),
        port("value", schema=TEXT_TYPE), port("run", "in", action=True)]
    assert body["implementation"]["code"] == {**range_code, "entrypoint": "execute_slice"}
    body["ports"][0]["type"].clear()
    body["implementation"]["code"]["source"].clear()
    assert range_code == caller
    assert range_definition(range_code)["ports"][0]["type"] == TEXT_TYPE
    assert snapshot(runtime) == before
    result = {"text": put(runtime, text_definition(text_code)),
              "join": put(runtime, text_definition(text_code, "join")),
              "range": put(runtime, range_definition(range_code)),
              "encode": put(runtime, node_definition(library_code, "encode_text"))}
    assert occurrence_count(runtime) == 0
    return result, range_code


def sink_definition(runtime, root):
    code = authored_code(runtime, root, "sink.py", '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''')
    return put(runtime, {"ports": [port("input", "in"), port("value"), port("run", "in", action=True)],
        "defaults": {}, "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "python", "code": code}})


def assert_sinks(paths):
    assert [path.read_bytes() for path in paths] == [b"original sink\x00\r\n", b"value sink\xff\n"]


def test_installed_composition_retains_only_range_and_survives_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    sinks = [tmp_path / "original.bin", tmp_path / "value.bin"]
    sinks[0].write_bytes(b"original sink\x00\r\n")
    sinks[1].write_bytes(b"value sink\xff\n")
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        defs, code = declarations(runtime, root)
        sink = sink_definition(runtime, root)
        refs = edit(runtime, root, [add("text", defs["text"], initial={"text": "draft"}),
            add("range", defs["range"], {"start": tagged(1), "count": tagged(5)}),
            add("suffix", defs["text"], initial={"text": "é\x00!"}),
            add("join", defs["join"], {"separator": "|"}), add("encode", defs["encode"]),
            add("original_sink", sink, {"path": str(sinks[0])}),
            add("value_sink", sink, {"path": str(sinks[1])})])["refs"]
        assert occurrence_count(runtime) == 0
        assert_sinks(sinks)
        edit(runtime, root, [binding(("suffix", "value"), ("join", "parts"), 1),
            binding(("range", "value"), ("join", "parts"), 0),
            binding(("text", "value"), ("range", "input")),
            binding(("join", "value"), ("encode", "input")),
            binding(("text", "value"), ("original_sink", "input")),
            binding(("join", "value"), ("value_sink", "input"))])
        assert occurrence_count(runtime) == 0
        revision = set_state(runtime, refs["text"], {"text": TEXT})
        assert runtime.inspect(root)["body"]["graph"]["actions"] == []
        before = snapshot(runtime)
        for _ in range(3):
            excerpt = evaluate(runtime, refs["range"])
            assert excerpt == {"value": tagged(EXCERPT, "text"), "sources": [
                state_source(refs["text"], revision), definition_source(defs["text"]),
                definition_source(defs["range"])]}
            assert evaluate(runtime, refs["join"])["value"] == tagged(JOINED, "text")
            assert evaluate(runtime, refs["encode"])["value"] == tagged(list(JOINED_OCTETS))
        assert snapshot(runtime) == before
        assert occurrence_count(runtime) == 0
        assert_sinks(sinks)
        original_request = request(runtime, refs["range"], "retain-original")
        with range_calls() as calls:
            receipt = runtime.invoke(original_request)
        assert len(calls) == 1 and calls[0].startswith("capture:")
        assert receipt["error"] is None and receipt["disposition"] == "accepted"
        original = saved(runtime, receipt)
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["parent"] is None
        assert evidence["definition"] == defs["range"]
        closure = runtime.inspect(evidence["closure"])["body"]
        assert closure["nodes"][refs["range"]["object"]]["definition"]["implementation"]["code"] == {
            **code, "entrypoint": "execute_slice"}
        consumed = evidence["inputs"]["input"]
        capture = consumed["sources"][-1]
        assert consumed == {"value": tagged(TEXT, "text"), "sources": [
            state_source(refs["text"], revision), definition_source(defs["text"]), capture]}
        assert capture == {"kind": "capture", "ref": capture["ref"], "encoding": "utf-8",
            "revision": hashlib.sha256(TEXT_OCTETS).hexdigest(), "sha256": hashlib.sha256(TEXT_OCTETS).hexdigest()}
        assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
            "value": tagged(TEXT, "text"), "sources": [capture]}
        assert evidence["inputs"]["start"] == {"value": tagged(1), "sources": []}
        assert evidence["inputs"]["count"] == {"value": tagged(5), "sources": []}
        assert original == {"value": tagged(EXCERPT, "text"),
            "sources": consumed["sources"] + [definition_source(defs["range"])]}
        assert original["value"]["value"].encode("utf-8") == OCTETS
        assert len(snapshot(runtime)["source_captures"]) == len(before["source_captures"]) + 1
        assert occurrence_count(runtime) == 1
        assert_sinks(sinks)
        # Mutating callers and returned records cannot rewrite canonical evidence.
        detached = saved(runtime, receipt)
        detached["value"]["value"] = "changed returned value"
        detached["sources"][0]["revision"] = "changed"
        inspected = runtime.inspect(receipt["refs"]["execution"])
        inspected["body"]["inputs"].clear()
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        set_state(runtime, refs["text"], {"text": "Q🚀é\x00\rX"})
        edit(runtime, root, [{"kind": "settings", "child": "range", "settings": {
            "start": tagged(2), "count": tagged(2)}}])
        before_preview = snapshot(runtime)
        assert evaluate(runtime, refs["range"])["value"] == tagged("é\x00", "text")
        assert snapshot(runtime) == before_preview
        assert occurrence_count(runtime) == 1
        later = submit(runtime, refs["range"], "retain-later")
        assert saved(runtime, later)["value"] == tagged("é\x00", "text")
        assert saved(runtime, receipt) == original
        assert_sinks(sinks)
    with open_workspace(workspace) as runtime:
        before = snapshot(runtime)
        with range_calls() as calls:
            assert saved(runtime, receipt) == original
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
            assert saved(runtime, later)["value"] == tagged("é\x00", "text")
            assert runtime.invoke(original_request) == receipt
            conflict = deepcopy(original_request)
            conflict["args"]["inputs"] = {"count": tagged(0)}
            assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert calls == []
        assert snapshot(runtime) == before
        assert occurrence_count(runtime) == 2
        assert_sinks(sinks)
        assert evaluate(runtime, refs["range"])["value"] == tagged("é\x00", "text")


def selector_definition(runtime, root):
    code = authored_code(runtime, root, "selectors.py", '''def execute(context, inputs):
    observation = context.runtime.read({"kind": "state_current", "instance": context.instance})
    if "error" in observation:
        from plaina.api import ApiError
        raise ApiError("invalid_state", "Selector state is unavailable")
    state = observation["value"]["value"]
    return {key: {"value": {"kind": "json", "value": state[key]}, "sources": observation["sources"]}
            for key in ("start", "count")}
''')
    return put(runtime, {"ports": [port("start", schema=START_TYPE), port("count", schema=COUNT_TYPE)],
        "defaults": {}, "execution": {"behavior": "pure", "effects": []},
        "state": {"schema": {"type": "object", "additionalProperties": False,
            "required": ["start", "count"], "properties": {
                "start": {"type": "integer", "minimum": 0},
                "count": {"type": "integer", "minimum": 0, "maximum": 65536}}},
            "initial": {"start": 1, "count": 5}},
        "implementation": {"kind": "python", "code": code}})


def test_typed_state_selector_wiring_and_consumed_revisions(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        defs, _ = declarations(runtime, root)
        selector = selector_definition(runtime, root)
        refs = edit(runtime, root, [add("text", defs["text"], initial={"text": TEXT}),
            add("selector", selector), add("range", defs["range"]),
            binding(("text", "value"), ("range", "input")),
            binding(("selector", "start"), ("range", "start")),
            binding(("selector", "count"), ("range", "count"))])["refs"]
        before = snapshot(runtime)
        assert evaluate(runtime, refs["range"])["value"] == tagged(EXCERPT, "text")
        assert snapshot(runtime) == before and occurrence_count(runtime) == 0
        first = submit(runtime, refs["range"], "first")
        original = saved(runtime, first)
        evidence = runtime.inspect(first["refs"]["execution"])["body"]
        for key, value in (("start", 1), ("count", 5)):
            assert evidence["inputs"][key] == {"value": tagged(value), "sources": [
                state_source(refs["selector"]), definition_source(selector)]}
        # Retained input maps use canonical JSON key order: count, input, start.
        # The selector's count evidence is therefore inherited first and deduped
        # when the start Observation names the same state/definition revisions.
        assert original["sources"] == [state_source(refs["selector"]), definition_source(selector)] + \
            evidence["inputs"]["input"]["sources"] + [definition_source(defs["range"])]
        revision = set_state(runtime, refs["selector"], {"start": 3, "count": 1})
        before = snapshot(runtime)
        assert evaluate(runtime, refs["range"])["value"] == tagged("́", "text")
        assert snapshot(runtime) == before and occurrence_count(runtime) == 1
        second = submit(runtime, refs["range"], "second")
        latest = saved(runtime, second)
        assert latest["value"] == tagged("́", "text")
        assert state_source(refs["selector"], revision) in latest["sources"]
        assert state_source(refs["selector"]) not in latest["sources"]
        assert occurrence_count(runtime) == 2
    with open_workspace(workspace) as runtime:
        before = snapshot(runtime)
        assert saved(runtime, first) == original
        assert runtime.inspect(first["refs"]["execution"])["body"] == evidence
        assert saved(runtime, second) == latest
        assert snapshot(runtime) == before


@pytest.mark.parametrize("supplied,error", [
    ({}, "missing_port"),
    ({"input": tagged("", "text"), "start": tagged(0)}, "missing_port"),
    ({**inputs(), "input": tagged("abc")}, "invalid_command"),
    ({**inputs(), "start": tagged("1", "text")}, "invalid_command"),
    ({**inputs(), "start": tagged(True)}, "invalid_command"),
    ({**inputs(), "start": tagged(-1)}, "invalid_command"),
    ({**inputs(), "start": tagged(1.5)}, "invalid_command"),
    ({**inputs(), "count": tagged(-1)}, "invalid_command"),
    ({**inputs(), "count": tagged(65537)}, "invalid_command"),
    ({**inputs(), "count": tagged(None)}, "invalid_command"),
])
def test_real_pre_admission_refusals_create_no_occurrence(tmp_path, supplied, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = source_code(runtime, root, "plaina.text_range")
        leaf = put(runtime, range_definition(code))
        node = edit(runtime, root, [add("range", leaf)])["refs"]["range"]
        captures = snapshot(runtime)["source_captures"]
        with range_calls() as calls:
            receipt = runtime.invoke(request(runtime, node, "invalid", supplied))
        assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
        assert receipt["error"]["code"] == error
        assert occurrence_count(runtime) == 0 and calls == []
        assert snapshot(runtime)["source_captures"] == captures


def test_admissible_combined_budget_failure_retains_evidence_and_correction(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        defs, _ = declarations(runtime, root)
        refs = edit(runtime, root, [add("text", defs["text"], initial={"text": "\x00" * 11000}),
            add("range", defs["range"], {"start": tagged(1), "count": tagged(5)}),
            binding(("text", "value"), ("range", "input"))])["refs"]
        # Each input is schema-valid and well below Runtime's 1 MiB Observation
        # budget. Only the leaf's complete 64 KiB strict-JSON request fails.
        accepted_request = request(runtime, refs["range"], "accepted-failure")
        failed = runtime.invoke(accepted_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"] == {"code": "size_limit", "message": "Text range exceeds resource limits",
                                      "refs": [], "evidence": []}
        assert evidence["inputs"]["input"]["value"] == tagged("\x00" * 11000, "text")
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        set_state(runtime, refs["text"], {"text": "corrected"})
        success = submit(runtime, refs["range"], "corrected")
        assert saved(runtime, success)["value"] == tagged("orrec", "text")
        assert occurrence_count(runtime) == 2
    with open_workspace(workspace) as runtime:
        before = snapshot(runtime)
        with range_calls() as calls:
            assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
            assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
            assert saved(runtime, success)["value"] == tagged("orrec", "text")
            assert runtime.invoke(accepted_request) == failed
        assert calls == [] and snapshot(runtime) == before


@pytest.mark.parametrize("start,count,error", [
    (1.0, 0, "invalid_command"),
    (0, 0.0, "invalid_command"),
    (1 << 256, 0, "size_limit"),
])
def test_schema_admissible_selectors_still_require_strict_leaf_validation(tmp_path, start, count, error):
    # JSON Schema treats integral floats as integers. Do not pretend stricter
    # pre-admission rejection or bypass admission to manufacture a leaf failure.
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = source_code(runtime, root, "plaina.text_range")
        leaf = put(runtime, range_definition(code))
        node = edit(runtime, root, [add("range", leaf)])["refs"]["range"]
        receipt = runtime.invoke(request(runtime, node, "strict-selector", inputs("", start, count)))
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"]["code"] == error
        assert occurrence_count(runtime) == 1


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_real_source_and_artifact_identity_checks_remain_enforced(tmp_path, field, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = source_code(runtime, root, "plaina.text_range")
        code[field] = "0" * 64
        receipt = runtime.invoke({"id": "invalid-code", "op": "definition.put",
                                  "args": {"body": range_definition(code)}})
        assert receipt["disposition"] == "rejected"
        assert receipt["error"]["code"] == error
        assert occurrence_count(runtime) == 0
