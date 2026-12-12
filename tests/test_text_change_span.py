"""Literal span oracles and retained installed-node behavior at real boundaries."""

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
from plaina.text_change_span import change_span, change_span_definition, execute_change_span
from test_runtime import JSON, TEXT, add, binding, command, edit, page, port, put, saved, submit


def tagged(value, kind="json"):
    return {"kind": kind, "value": value}


def request_values(before, after):
    return {"before": tagged(before, "text"), "after": tagged(after, "text")}


def observations(before="AoldZ", after="AnewZ"):
    return {key: {"value": value, "sources": []}
            for key, value in request_values(before, after).items()}


@pytest.mark.parametrize("before,after,expected", [
    ("AoldZ", "AnewZ", {"start": 1, "delete_count": 3, "removed": "old", "inserted": "new"}),
    ("abc", "abXc", {"start": 2, "delete_count": 0, "removed": "", "inserted": "X"}),
    ("abXc", "abc", {"start": 2, "delete_count": 1, "removed": "X", "inserted": ""}),
    ("abc", "abc", {"start": 3, "delete_count": 0, "removed": "", "inserted": ""}),
    ("", "", {"start": 0, "delete_count": 0, "removed": "", "inserted": ""}),
    ("", "abc", {"start": 0, "delete_count": 0, "removed": "", "inserted": "abc"}),
    ("abc", "", {"start": 0, "delete_count": 3, "removed": "abc", "inserted": ""}),
    ("aaaa", "aaa", {"start": 3, "delete_count": 1, "removed": "a", "inserted": ""}),
    ("aaa", "aaaa", {"start": 3, "delete_count": 0, "removed": "", "inserted": "a"}),
    ("Aold/keep/oldZ", "Anew/keep/newZ",
     {"start": 1, "delete_count": 12, "removed": "old/keep/old", "inserted": "new/keep/new"}),
    ("\U0001f9edold\r\n", "\U0001f9ednew\r\n",
     {"start": 1, "delete_count": 3, "removed": "old", "inserted": "new"}),
    ("e\u0301", "e\u0300", {"start": 1, "delete_count": 1, "removed": "\u0301", "inserted": "\u0300"}),
    ("\u00e9", "e\u0301", {"start": 0, "delete_count": 1, "removed": "\u00e9", "inserted": "e\u0301"}),
    ("X\r\x00\nY", "X\n\x00\rY",
     {"start": 1, "delete_count": 3, "removed": "\r\x00\n", "inserted": "\n\x00\r"}),
])
def test_literal_prefix_first_spans_and_reconstruction(before, after, expected):
    result = change_span(before, after)
    assert result == expected
    assert execute_change_span(None, observations(before, after)) == {"value": tagged(expected)}
    start, count = result["start"], result["delete_count"]
    assert before[start:start + count] == result["removed"]
    assert before[:start] + result["inserted"] + before[start + count:] == after


class StringSubclass(str):
    pass


@pytest.mark.parametrize("before,after,code", [
    (None, "", "invalid_command"), ("", b"", "invalid_command"),
    (False, "", "invalid_command"), ("", StringSubclass(""), "invalid_command"),
    (StringSubclass(""), "", "invalid_command"),
    ("private\ud800", "private\ud800", "invalid_utf8"),
    ("", "private\udfff", "invalid_utf8"),
    ("a" * 33000, "a" * 33000, "size_limit"),
    ("\x00" * 5500, "\x00" * 5500, "size_limit"),
    ("\U0001f9ed" * 9000, "\U0001f9ed" * 9000, "size_limit"),
], ids=["none", "bytes", "boolean", "after-subclass", "before-subclass",
        "equal-surrogates", "after-surrogate", "combined-text", "combined-escaping",
        "combined-astral"])
def test_validate_complete_inputs_even_when_equal(before, after, code):
    for invoke in (lambda: change_span(before, after),
                   lambda: execute_change_span(None, observations(before, after))):
        with pytest.raises(ApiError) as caught:
            invoke()
        assert caught.value.error == {"code": code, "message": {
            "invalid_command": "Text change span requires two built-in Text values",
            "invalid_utf8": "Text change span requires strict Unicode",
            "size_limit": "Text change span exceeds resource limits"}[code],
            "refs": [], "evidence": []}
        assert "private" not in str(caught.value)


def wire_size(value):
    # Independent compact JSON oracle, including envelope and escaping bytes.
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def test_inclusive_combined_request_budget_and_no_mutation():
    overhead = wire_size(request_values("", ""))
    before = "a" * ((65536 - overhead) // 2)
    after = "a" * (65536 - overhead - len(before))
    assert wire_size(request_values(before, after)) == 65536
    supplied = observations(before, after)
    original = deepcopy(supplied)
    result = execute_change_span(None, supplied)
    assert result == {"value": tagged({"start": len(before), "delete_count": 0,
                                      "removed": "", "inserted": after[len(before):]})}
    assert supplied == original
    result["value"]["value"]["removed"] = "caller edit"
    assert execute_change_span(None, supplied)["value"]["value"]["removed"] == ""
    supplied["after"]["value"]["value"] += "a"
    rejected = deepcopy(supplied)
    with pytest.raises(ApiError) as caught:
        execute_change_span(None, supplied)
    assert caught.value.error["code"] == "size_limit"
    assert supplied == rejected


def test_complete_tagged_output_has_its_own_inclusive_budget():
    empty = {"start": 0, "delete_count": 0, "removed": "", "inserted": ""}
    # A full replacement keeps all text in the output, whose field names and
    # integer coordinates consume more bytes than the two tagged input envelopes.
    count = 32700
    total = 65536 - wire_size(tagged({**empty, "delete_count": count}))
    before, after = "a" * count, "b" * (total - count)
    expected = {"start": 0, "delete_count": count, "removed": before, "inserted": after}
    assert wire_size(request_values(before, after)) < 65536
    assert wire_size(tagged(expected)) == 65536
    assert change_span(before, after) == expected
    assert wire_size(request_values(before, after + "b")) <= 65536
    with pytest.raises(ApiError) as caught:
        change_span(before, after + "b")
    assert caught.value.error["code"] == "size_limit"


@pytest.mark.parametrize("change", [
    lambda x: x.pop("after"),
    lambda x: x.update(extra={}),
    lambda x: x.update(before=tagged("abc", "text")),
    lambda x: x["before"].update(sources=()),
    lambda x: x["after"].update(sources=[{"kind": "invented"}]),
    lambda x: x["before"]["value"].update(kind="json"),
    lambda x: x["after"]["value"].update(extra=True),
])
def test_malformed_observations_are_payload_free_refusals(change):
    supplied = observations()
    change(supplied)
    original = deepcopy(supplied)
    with pytest.raises(ApiError) as caught:
        execute_change_span(None, supplied)
    assert caught.value.error["code"] == "invalid_command"
    assert supplied == original


def snapshot(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def occurrence_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


@contextmanager
def leaf_calls():
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name == "execute_change_span":
            calls.append(frame.f_code.co_filename)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def source_code(runtime, root, module_name):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Use an isolated installed candidate wheel"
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


def declarations(runtime, root):
    text = source_code(runtime, root, "plaina.text")
    span = source_code(runtime, root, "plaina.text_change_span")
    library = source_code(runtime, root, "plaina.node_library")
    before = snapshot(runtime)
    original = deepcopy(span)
    body = change_span_definition(span)
    assert body["ports"] == [port("before", "in", schema=TEXT), port("after", "in", schema=TEXT),
                             port("value", schema=JSON), port("run", "in", action=True)]
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"] == {**span, "entrypoint": "execute_change_span"}
    body["implementation"]["code"]["source"].clear()
    body["ports"][0]["type"].clear()
    assert span == original
    assert change_span_definition(span)["ports"][0]["type"] == TEXT
    assert snapshot(runtime) == before
    return {"text": put(runtime, text_definition(text)),
            "span": put(runtime, change_span_definition(span)),
            "select": put(runtime, node_definition(library, "select")),
            "encode": put(runtime, node_definition(library, "encode_json"))}, span


def graph(runtime, root, defs, before, after):
    return edit(runtime, root, [
        add("before", defs["text"], initial={"text": before}),
        add("after", defs["text"], initial={"text": after}), add("span", defs["span"]),
        add("select", defs["select"], {"path": tagged(["inserted"])}),
        add("encode", defs["encode"]),
        binding(("before", "value"), ("span", "before")),
        binding(("after", "value"), ("span", "after")),
        binding(("span", "value"), ("select", "input")),
        binding(("span", "value"), ("encode", "input")),
    ])["refs"]


def set_text(runtime, node, text):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": text}})
    return runtime.inspect(node)["body"]["state_revision"]


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def test_installed_graph_preview_retention_revision_and_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    expected = {"start": 1, "delete_count": 3, "removed": "old", "inserted": "new"}
    later_expected = {"start": 1, "delete_count": 3, "removed": "old", "inserted": "fresh"}
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        defs, code = declarations(runtime, root)
        refs = graph(runtime, root, defs, "draft", "\U0001f9ednew\r\n")
        revision = set_text(runtime, refs["before"], "\U0001f9edold\r\n")
        before = snapshot(runtime)
        assert runtime.evaluate({"node": refs["span"], "port": "value"})["value"] == tagged(expected)
        assert runtime.evaluate({"node": refs["select"], "port": "value"})["value"] == tagged("new")
        encoded = runtime.evaluate({"node": refs["encode"], "port": "value"})["value"]
        assert encoded == tagged('{"delete_count":3,"inserted":"new","removed":"old","start":1}', "text")
        assert snapshot(runtime) == before and occurrence_count(runtime) == 0
        original_request = request(runtime, refs["span"], "retain-original")
        with leaf_calls() as calls:
            receipt = runtime.invoke(original_request)
        assert len(calls) == 1 and calls[0].startswith("capture:")
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        original = saved(runtime, receipt)
        assert original["value"] == tagged(expected)
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["definition"] == defs["span"]
        closure = runtime.inspect(evidence["closure"])["body"]
        captured = closure["nodes"][refs["span"]["object"]]["definition"]["implementation"]["code"]
        assert captured == {**code, "entrypoint": "execute_change_span"}
        for key, text, state_revision in (("before", "\U0001f9edold\r\n", revision),
                                          ("after", "\U0001f9ednew\r\n", "s0")):
            consumed = evidence["inputs"][key]
            capture = consumed["sources"][-1]
            assert consumed == {"value": tagged(text, "text"), "sources": [
                {"kind": "state", "ref": refs[key], "revision": state_revision},
                {"kind": "definition", **defs["text"]}, capture]}
            octets = (b"\xf0\x9f\xa7\xadold\r\n" if key == "before" else b"\xf0\x9f\xa7\xadnew\r\n")
            assert capture == {"kind": "capture", "ref": capture["ref"], "encoding": "utf-8",
                               "revision": hashlib.sha256(octets).hexdigest(),
                               "sha256": hashlib.sha256(octets).hexdigest()}
            assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
                "value": tagged(text, "text"), "sources": [capture]}
        assert len(snapshot(runtime)["source_captures"]) == len(before["source_captures"]) + 2
        assert occurrence_count(runtime) == 1
        detached = saved(runtime, receipt)
        detached["value"]["value"].clear()
        assert saved(runtime, receipt) == original
        set_text(runtime, refs["after"], "\U0001f9edfresh\r\n")
        before = snapshot(runtime)
        assert runtime.evaluate({"node": refs["span"], "port": "value"})["value"] == tagged(later_expected)
        assert snapshot(runtime) == before and occurrence_count(runtime) == 1
        later = submit(runtime, refs["span"], "retain-later")
        assert saved(runtime, later)["value"] == tagged(later_expected)
        assert saved(runtime, receipt) == original
    with open_workspace(workspace) as runtime:
        before = snapshot(runtime)
        with leaf_calls() as calls:
            assert saved(runtime, receipt) == original
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
            assert saved(runtime, later)["value"] == tagged(later_expected)
            assert runtime.invoke(original_request) == receipt
        assert calls == [] and snapshot(runtime) == before and occurrence_count(runtime) == 2


def test_combined_budget_failure_retains_inputs_and_fresh_correction(tmp_path):
    workspace = tmp_path / "workspace"
    oversized = "\x00" * 5500
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        defs, _ = declarations(runtime, root)
        refs = graph(runtime, root, defs, oversized, oversized)
        # Both inputs individually fit the leaf budget and Runtime admission.
        assert wire_size(tagged(oversized, "text")) < 65536
        assert wire_size(request_values(oversized, oversized)) > 65536
        accepted_request = request(runtime, refs["span"], "failed-span")
        failed = runtime.invoke(accepted_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"] == {"code": "size_limit", "message": "Text change span exceeds resource limits",
                                      "refs": [], "evidence": []}
        assert {key: value["value"] for key, value in evidence["inputs"].items()} == request_values(oversized, oversized)
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        set_text(runtime, refs["after"], "corrected")
        success = submit(runtime, refs["span"], "corrected-span")
        expected = {"start": 0, "delete_count": 5500, "removed": oversized, "inserted": "corrected"}
        assert saved(runtime, success)["value"] == tagged(expected)
        assert occurrence_count(runtime) == 2
    with open_workspace(workspace) as runtime:
        before = snapshot(runtime)
        with leaf_calls() as calls:
            assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
            assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
            assert saved(runtime, success)["value"] == tagged(expected)
            assert runtime.invoke(accepted_request) == failed
        assert calls == [] and snapshot(runtime) == before


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_publication_checks_real_source_and_artifact_identity(tmp_path, field, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = source_code(runtime, root, "plaina.text_change_span")
        code[field] = "0" * 64
        receipt = runtime.invoke({"id": "bad-code", "op": "definition.put",
                                  "args": {"body": change_span_definition(code)}})
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert occurrence_count(runtime) == 0


def test_required_text_ports_refuse_invalid_admission_without_leaf_call(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = source_code(runtime, root, "plaina.text_change_span")
        leaf = put(runtime, change_span_definition(code))
        node = edit(runtime, root, [add("span", leaf)])["refs"]["span"]
        for identity, supplied, error in (
                ("missing", {"before": tagged("abc", "text")}, "missing_port"),
                ("wrong-kind", {"before": tagged("abc"), "after": tagged("abc", "text")}, "invalid_command")):
            captures = snapshot(runtime)["source_captures"]
            with leaf_calls() as calls:
                receipt = runtime.invoke(request(runtime, node, identity, supplied))
            assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
            assert calls == [] and occurrence_count(runtime) == 0
            assert snapshot(runtime)["source_captures"] == captures
