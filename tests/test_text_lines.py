"""Lossless line records, isolated installed leaves and real durable executions."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib
import importlib.metadata
import json
from pathlib import Path
import sqlite3
import sys
from urllib.parse import urlparse
from urllib.request import url2pathname

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore
from plaina.text_lines import execute_lines, line_records, lines_definition
from test_runtime import (EMPTY_STATE, JSON, TEXT, add, binding, command,
                          edit, page, port, put, saved, submit)


MESSAGE = "A\r\n\nB\rC"
RECORDS = [
    {"number": 1, "start": 0, "text": "A", "ending": "\r\n"},
    {"number": 2, "start": 3, "text": "", "ending": "\n"},
    {"number": 3, "start": 4, "text": "B", "ending": "\r"},
    {"number": 4, "start": 6, "text": "C", "ending": ""},
]
UNICODE = "\U0001f9ade\u0301\x00\u2028\r\n\rZ\n"
UNICODE_RECORDS = [
    {"number": 1, "start": 0, "text": "\U0001f9ade\u0301\x00\u2028", "ending": "\r\n"},
    {"number": 2, "start": 7, "text": "", "ending": "\r"},
    {"number": 3, "start": 8, "text": "Z", "ending": "\n"},
]


def tagged(value, kind="json"):
    return {"kind": kind, "value": value}


def observations(value):
    return {"input": {"value": tagged(value, "text"), "sources": []}}


def wire_bytes(value):
    """Independent compact strict-JSON byte oracle."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def assert_refused(invoke, code):
    with pytest.raises(ApiError) as caught:
        invoke()
    assert caught.value.error == {"code": code, "message": "Text lines rejected: " + code,
                                  "refs": [], "evidence": []}


@pytest.mark.parametrize("text,expected", [
    (MESSAGE, RECORDS),
    (UNICODE, UNICODE_RECORDS),
    ("", []),
    ("\n", [{"number": 1, "start": 0, "text": "", "ending": "\n"}]),
    ("x\r\n", [{"number": 1, "start": 0, "text": "x", "ending": "\r\n"}]),
    ("\r\r\n\n", [
        {"number": 1, "start": 0, "text": "", "ending": "\r"},
        {"number": 2, "start": 1, "text": "", "ending": "\r\n"},
        {"number": 3, "start": 3, "text": "", "ending": "\n"}]),
    (" \t\v\f\x85\u2028\u2029 ", [
        {"number": 1, "start": 0, "text": " \t\v\f\x85\u2028\u2029 ", "ending": ""}]),
])
def test_literal_lossless_records_and_codepoint_offsets(text, expected):
    assert line_records(text) == expected
    result = execute_lines(None, observations(text))
    assert result == {"value": tagged(expected)}
    assert "".join(record["text"] + record["ending"] for record in expected) == text
    for record in result["value"]["value"]:
        assert set(record) == {"number", "start", "text", "ending"}
        assert type(record["number"]) is int and type(record["start"]) is int
        assert text[record["start"]:record["start"] + len(record["text"])] == record["text"]


class StringSubclass(str):
    pass


def test_strict_types_and_complete_unicode_validation():
    for value in (None, b"private", True, 1, [], {}, StringSubclass("private")):
        assert_refused(lambda: line_records(value), "invalid_command")
        assert_refused(lambda: execute_lines(None, observations(value)), "invalid_command")
    # Invalid late content must not be hidden by earlier valid lines or count limits.
    for value in ("private\ud800", "\udfffprivate", "\n" * 1024 + "late\ud800"):
        assert_refused(lambda: line_records(value), "invalid_utf8")
        assert_refused(lambda: execute_lines(None, observations(value)), "invalid_utf8")


def test_complete_tagged_shapes_and_detached_results():
    supplied = observations(MESSAGE)
    original = deepcopy(supplied)
    result = execute_lines(None, supplied)
    assert supplied == original
    result["value"]["value"][0]["text"] = "mutated"
    result["value"]["value"].append({})
    supplied["input"]["value"]["value"] = "changed"
    assert execute_lines(None, original) == {"value": tagged(RECORDS)}
    assert line_records(MESSAGE) == RECORDS
    malformed = [None, {}, {**original, "later": {}},
                 {"input": tagged(MESSAGE, "text")},
                 {"input": {"value": tagged(MESSAGE, "text"), "sources": ()}},
                 {"input": {"value": tagged(MESSAGE, "text"), "sources": [], "extra": 1}},
                 observations(MESSAGE)]
    malformed[-1]["input"]["value"]["extra"] = "private"
    malformed += [observations(MESSAGE), observations(MESSAGE)]
    malformed[-2]["input"]["value"]["kind"] = "json"
    malformed[-1]["input"]["value"].pop("value")
    for value in malformed:
        assert_refused(lambda: execute_lines(None, value), "invalid_command")


def test_record_count_inclusive_and_no_truncated_success():
    records = line_records("\n" * 1024)
    assert len(records) == 1024
    assert records[0] == {"number": 1, "start": 0, "text": "", "ending": "\n"}
    assert records[-1] == {"number": 1024, "start": 1023, "text": "", "ending": "\n"}
    assert "".join(r["text"] + r["ending"] for r in records) == "\n" * 1024
    # A final unterminated record counts too, whereas the terminal LF does not add one.
    for value in ("\n" * 1025, "\n" * 1024 + "last", "\r\n" * 1025):
        assert_refused(lambda: line_records(value), "size_limit")
    limits = Limits(max_bytes=65536, max_depth=16, max_values=16384)
    assert encode_json(tagged(records), limits=limits) == wire_bytes(tagged(records))


def test_complete_request_and_expanded_output_byte_boundaries():
    # Output includes the whole tagged JSON Value; ignoring its envelope admits
    # the extra byte below. Raw text and the complete request still fit.
    empty_record = [{"number": 1, "start": 0, "text": "", "ending": ""}]
    overhead = len(wire_bytes(tagged(empty_record)))
    for character in ("a", "\x00", '"', "\U0001f9ad"):
        width = len(wire_bytes(character)) - 2
        count, padding = divmod(65536 - overhead, width)
        value = character * count + "a" * padding
        expected = [{"number": 1, "start": 0, "text": value, "ending": ""}]
        assert len(wire_bytes(tagged(expected))) == 65536
        assert len(value.encode("utf-8")) <= 65536
        assert len(wire_bytes({"input": tagged(value, "text")})) < 65536
        assert line_records(value) == expected
        assert_refused(lambda: line_records(value + "a"), "size_limit")
        assert_refused(lambda: execute_lines(None, observations(value + "a")), "size_limit")
    # Even a raw 64 KiB Text is too large once the complete request is tagged.
    request_overhead = len(wire_bytes({"input": tagged("", "text")}))
    at_request_limit = "a" * (65536 - request_overhead)
    assert len(wire_bytes({"input": tagged(at_request_limit, "text")})) == 65536
    for value in (at_request_limit, at_request_limit + "a", "a" * 65536,
                  "a" * 65537, "\U0001f9ad" * 16385, "\x00" * 11000):
        assert_refused(lambda: line_records(value), "size_limit")


def rows(runtime):
    """Independent readback of every canonical table, including FileStore."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables.fetchall()}


def occurrence_count(runtime):
    return sum(row[1] == "execution" for row in rows(runtime)["objects"])


@contextmanager
def leaf_calls():
    """Observe real retained leaf calls without substituting execution or storage."""
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_filename.startswith("capture:"):
            calls.append(frame.f_code.co_name)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def retained_code(runtime, root, module):
    assert isinstance(runtime.sources, FileStore)
    source = Path(importlib.import_module(module).__file__).resolve()
    checkout = Path(__file__).resolve().parents[1]
    assert not source.is_relative_to(checkout), "Use an isolated installed candidate wheel"
    data = source.read_bytes()
    assert data == (checkout / "src" / "plaina" / source.name).read_bytes()
    receipt = json.loads(importlib.metadata.distribution("plaina").read_text("direct_url.json"))
    wheel = Path(url2pathname(urlparse(receipt["url"]).path))
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None and artifact == hashlib.sha256(wheel.read_bytes()).hexdigest()
    file = command(runtime, "file.reference", {"owner": root, "path": str(source)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == tagged(data.decode("utf-8"), "text")
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def request(runtime, node, identity, supplied=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": supplied or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def state(runtime, node, text):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": text}})
    return runtime.inspect(node)["body"]["state_revision"]


def preview(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def graph(runtime, sink, text=MESSAGE):
    root = page(runtime)
    text_code = retained_code(runtime, root, "plaina.text")
    code = retained_code(runtime, root, "plaina.text_lines")
    library = retained_code(runtime, root, "plaina.node_library")
    before = rows(runtime)
    body = lines_definition(code)
    assert rows(runtime) == before
    assert body["ports"] == [port("input", "in", schema=TEXT), port("value", schema=JSON),
                              port("run", "in", action=True)]
    assert body["defaults"] == {} and body["state"] == EMPTY_STATE
    assert body["execution"] == {"behavior": "pure", "effects": []}
    original = deepcopy(code)
    body["implementation"]["code"]["source"].clear()
    body["ports"][0]["type"].clear()
    body["state"]["initial"]["extra"] = 1
    assert code == original and lines_definition(code)["state"] == EMPTY_STATE
    definitions = {"text": put(runtime, text_definition(text_code)),
                   "lines": put(runtime, lines_definition(code)),
                   "select": put(runtime, node_definition(library, "select")),
                   "encode": put(runtime, node_definition(library, "encode_json"))}
    # A real explicit downstream filesystem leaf makes accidental effects visible.
    source = '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
'''
    file = command(runtime, "file.create", {"owner": root, "relative_path": "sink.py",
        "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    sink_definition = put(runtime, {"ports": [port("input", "in"), port("value"),
        port("run", "in", action=True)], "defaults": {}, "state": EMPTY_STATE,
        "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "python", "code": {"source": capture,
            "sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
            "artifact_sha256": code["artifact_sha256"], "entrypoint": "execute"}}})
    assert occurrence_count(runtime) == 0
    refs = edit(runtime, root, [add("text", definitions["text"], initial={"text": "draft"}),
        add("lines", definitions["lines"]),
        add("select", definitions["select"], {"path": tagged([2, "text"])}),
        add("encode", definitions["encode"]), add("sink", sink_definition, {"path": str(sink)})])["refs"]
    assert occurrence_count(runtime) == 0
    edit(runtime, root, [binding(("text", "value"), ("lines", "input")),
        binding(("lines", "value"), ("select", "input")),
        binding(("select", "value"), ("encode", "input")),
        binding(("encode", "value"), ("sink", "input"))])
    revision = state(runtime, refs["text"], text)
    assert occurrence_count(runtime) == 0 and sink.read_bytes() == b"untouched\n"
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    return refs, definitions, code, revision


def test_installed_editable_composition_retains_exact_evidence_across_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"untouched\n")
    with open_workspace(workspace) as runtime:
        refs, definitions, code, revision = graph(runtime, sink)
        before = rows(runtime)
        for _ in range(3):
            assert preview(runtime, refs["lines"])["value"] == tagged(RECORDS)
            assert preview(runtime, refs["select"])["value"] == tagged("B")
            assert json.loads(preview(runtime, refs["encode"])["value"]["value"]) == "B"
            assert preview(runtime, refs["encode"])["value"] == tagged('"B"', "text")
        assert rows(runtime) == before and occurrence_count(runtime) == 0
        assert sink.read_bytes() == b"untouched\n"
        original_request = request(runtime, refs["lines"], "original")
        with leaf_calls() as calls:
            receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        assert calls.count("execute_lines") == 1 and "execute" not in calls
        original = saved(runtime, receipt)
        assert original["value"] == tagged(RECORDS)
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["definition"] == definitions["lines"]
        assert evidence["outputs"]["value"] == original and evidence["parent"] is None
        consumed = evidence["inputs"]["input"]
        capture, = [s for s in consumed["sources"] if s["kind"] == "capture"]
        assert capture["sha256"] == hashlib.sha256(b"A\r\n\nB\rC").hexdigest()
        assert consumed == {"value": tagged(MESSAGE, "text"), "sources": [
            {"kind": "state", "ref": refs["text"], "revision": revision},
            {"kind": "definition", **definitions["text"]}, capture]}
        assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
            "value": tagged(MESSAGE, "text"), "sources": [capture]}
        assert original["sources"] == consumed["sources"] + [{"kind": "definition", **definitions["lines"]}]
        closure = runtime.inspect(evidence["closure"])["body"]
        assert closure["nodes"][refs["lines"]["object"]]["definition"]["implementation"]["code"] == {
            **code, "entrypoint": "execute_lines"}
        assert occurrence_count(runtime) == 1
        assert len(rows(runtime)["source_captures"]) == len(before["source_captures"]) + 1
        returned = saved(runtime, receipt)
        returned["value"]["value"][0]["text"] = "mutated"
        returned["sources"].clear()
        inspected = runtime.inspect(receipt["refs"]["execution"])
        inspected["body"]["inputs"].clear()
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        new_revision = state(runtime, refs["text"], UNICODE)
        before = rows(runtime)
        assert preview(runtime, refs["lines"])["value"] == tagged(UNICODE_RECORDS)
        assert rows(runtime) == before and occurrence_count(runtime) == 1
        later = submit(runtime, refs["lines"], "later")
        latest = saved(runtime, later)
        assert latest["value"] == tagged(UNICODE_RECORDS)
        assert {"kind": "state", "ref": refs["text"], "revision": new_revision} in latest["sources"]
        assert saved(runtime, receipt) == original
        assert sink.read_bytes() == b"untouched\n"
    with open_workspace(workspace) as runtime:
        before = rows(runtime)
        with leaf_calls() as calls:
            assert saved(runtime, receipt) == original
            assert saved(runtime, later) == latest
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
            assert runtime.invoke(original_request) == receipt
        assert calls == [] and rows(runtime) == before
        assert occurrence_count(runtime) == 2 and sink.read_bytes() == b"untouched\n"


def test_admitted_failure_correction_and_command_replay_survive_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"untouched\n")
    with open_workspace(workspace) as runtime:
        # Well-typed Text passes Runtime admission but cannot fit the line budget.
        refs, _, _, _ = graph(runtime, sink, "\n" * 1024 + "private")
        before = rows(runtime)
        assert preview(runtime, refs["lines"])["error"]["code"] == "size_limit"
        assert rows(runtime) == before
        failed_request = request(runtime, refs["lines"], "failed")
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"] == {"code": "size_limit", "message": "Text lines rejected: size_limit",
                                    "refs": [], "evidence": []}
        assert failure["inputs"]["input"]["value"] == tagged("\n" * 1024 + "private", "text")
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        state(runtime, refs["text"], MESSAGE)
        corrected_request = request(runtime, refs["lines"], "corrected")
        corrected = runtime.invoke(corrected_request)
        original = saved(runtime, corrected)
        assert original["value"] == tagged(RECORDS)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        conflict = deepcopy(failed_request)
        conflict["args"]["inputs"] = {"input": tagged("corrected", "text")}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert occurrence_count(runtime) == 2 and sink.read_bytes() == b"untouched\n"
    with open_workspace(workspace) as runtime:
        before = rows(runtime)
        with leaf_calls() as calls:
            assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
            assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
            assert saved(runtime, corrected) == original
            assert runtime.invoke(failed_request) == failed
            assert runtime.invoke(corrected_request) == corrected
        assert calls == [] and rows(runtime) == before
        assert occurrence_count(runtime) == 2 and sink.read_bytes() == b"untouched\n"


def test_public_admission_and_retained_source_identity_checks(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = retained_code(runtime, root, "plaina.text_lines")
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            bad_code = {**code, field: "0" * 64}
            refused = runtime.invoke({"id": field, "op": "definition.put",
                "args": {"body": lines_definition(bad_code)}})
            assert refused["disposition"] == "rejected" and refused["error"]["code"] == error
        leaf = put(runtime, lines_definition(code))
        node = edit(runtime, root, [add("lines", leaf)])["refs"]["lines"]
        for identity, supplied in (("missing", {}), ("wrong-kind", {"input": tagged("private")}),
                                  ("unicode", {"input": tagged("late\ud800", "text")})):
            before = rows(runtime)
            with leaf_calls() as calls:
                refused = runtime.invoke(request(runtime, node, identity, supplied))
            assert refused["disposition"] == "rejected" and refused["refs"] == {}
            assert calls == [] and occurrence_count(runtime) == 0
            assert rows(runtime)["source_captures"] == before["source_captures"]


def test_documented_example(tmp_path, monkeypatch):
    document = Path(__file__).resolve().parents[1] / "docs" / "text-lines.md"
    example = document.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    monkeypatch.chdir(tmp_path)
    exec(compile(example, str(document), "exec"), {})
