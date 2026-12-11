"""Literal repetition and installed, retained graph behavior at real boundaries."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib
import importlib.metadata
import json
import os
from pathlib import Path
import sqlite3
import sys
from urllib.parse import urlparse
from urllib.request import url2pathname

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.math_nodes import math_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from plaina.text_repeat import execute_repeat, repeat_definition, repeat_text
from test_runtime import add, binding, command, edit, page, put, saved


def tagged(value, kind="json"):
    return {"kind": kind, "value": value}


def supplied(value="ab", count=3):
    return {"input": tagged(value, "text"), "count": tagged(count)}


def observations(value="ab", count=3):
    return {key: {"value": item, "sources": []}
            for key, item in supplied(value, count).items()}


def wire_bytes(value):
    """Independent standard-library oracle for compact strict JSON sizes."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


@pytest.mark.parametrize("value,count,expected,octets", [
    ("ab", 3, "ababab", b"ababab"),
    ("x\r\n", 2, "x\r\nx\r\n", b"x\r\nx\r\n"),
    ("ignored", 0, "", b""),
    ("", 65536, "", b""),
    ("\U0001f9ed", 2, "\U0001f9ed\U0001f9ed", b"\xf0\x9f\xa7\xad\xf0\x9f\xa7\xad"),
    ("e\u0301", 2, "e\u0301e\u0301", b"e\xcc\x81e\xcc\x81"),
    ("\x00", 2, "\x00\x00", b"\x00\x00"),
    ('${x}\\"', 2, '${x}\\"${x}\\"', b'${x}\\"${x}\\"'),
])
def test_literal_repetition(value, count, expected, octets):
    assert repeat_text(value, count) == expected
    inputs = observations(value, count)
    before = deepcopy(inputs)
    result = execute_repeat(None, inputs)
    assert result == {"value": tagged(expected, "text")}
    assert result["value"]["value"].encode("utf-8") == octets
    assert inputs == before


class StringSubclass(str):
    pass


class IntegerSubclass(int):
    pass


def assert_error(call, code, message):
    with pytest.raises(ApiError) as caught:
        call()
    assert caught.value.error == {"code": code, "message": message,
                                 "refs": [], "evidence": []}


def test_invalid_types_cycles_and_nonfinite_counts_are_payload_free():
    cycle = []
    cycle.append(cycle)
    for value, count in [(None, 0), (b"private", 0), (StringSubclass("private"), 0),
                         (cycle, 0), ("private", cycle), ("private", {"later": float("nan")}),
                         ("private", False), ("private", True), ("private", 3.0),
                         ("private", 0.0), ("private", 1.5), ("private", "3"),
                         ("private", IntegerSubclass(3)), ("private", float("inf")),
                         ("private", float("-inf")), ("private", float("nan"))]:
        for call in (lambda: repeat_text(value, count),
                     lambda: execute_repeat(None, observations(value, count))):
            assert_error(call, "invalid_command",
                         "Text repetition requires built-in text and an integer count")


def test_out_of_range_counts_and_invalid_unicode_even_with_zero_count():
    for count in (-1, 65537, 1 << 100000):
        assert_error(lambda: repeat_text("private", count), "invalid_selection",
                     "Text repetition count must be from 0 to 65536")
    for value in ("private\ud800", "\udfffprivate", "ok\ud800later"):
        for count in (0, 2):
            assert_error(lambda: repeat_text(value, count), "invalid_utf8",
                         "Text repetition requires strict Unicode")


def test_complete_combined_request_has_an_inclusive_byte_limit():
    overhead = len(wire_bytes(supplied("", 0)))
    value = "x" * (65536 - overhead)
    assert len(wire_bytes(supplied(value, 0))) == 65536
    assert repeat_text(value, 0) == ""
    assert_error(lambda: repeat_text(value + "x", 0), "size_limit",
                 "Text repetition exceeds resource limits")
    for value in ("x" * 65537, "\U0001f9ed" * 16385, "\x00" * 11000):
        assert_error(lambda: repeat_text(value, 0), "size_limit",
                     "Text repetition exceeds resource limits")


def test_output_preflight_bounds_raw_utf8_and_complete_escaped_tag():
    # The complete tagged Value is exactly 65536 bytes; one further literal
    # byte fits raw UTF-8 but must be refused before allocating repeated text.
    exact = repeat_text("x", 65510)
    assert len(exact.encode("utf-8")) == 65510
    assert len(wire_bytes(tagged(exact, "text"))) == 65536
    for count in (65511, 65536):
        assert_error(lambda: repeat_text("x", count), "size_limit",
                     "Text repetition exceeds resource limits")
    # Exact raw 65536 bytes and one over are both refused by the tagged budget.
    for fragment, count in (("ab", 32768), ("x", 65536), ("xxx", 21846)):
        assert_error(lambda: repeat_text(fragment, count), "size_limit",
                     "Text repetition exceeds resource limits")
    for fragment, accepted, rejected in (("\U0001f9ed", 16377, 16378),
                                          ("e\u0301", 21836, 21837),
                                          ("\x00", 10918, 10919),
                                          ('"\\', 16377, 16378)):
        result = repeat_text(fragment, accepted)
        assert len(wire_bytes(tagged(result, "text"))) <= 65536
        assert_error(lambda: repeat_text(fragment, rejected), "size_limit",
                     "Text repetition exceeds resource limits")
    escaped = repeat_text("\x00" * 5459 + "x", 2)
    assert len(wire_bytes(tagged(escaped, "text"))) == 65536
    assert_error(lambda: repeat_text("\x00" * 5459 + '"', 2), "size_limit",
                 "Text repetition exceeds resource limits")


def test_entrypoint_rejects_malformed_observations_and_later_data():
    for change in (lambda x: x.pop("count"), lambda x: x.update(extra={}),
                   lambda x: x.update(count=tagged(3)),
                   lambda x: x["input"].update(sources=()),
                   lambda x: x["input"]["value"].update(kind="json"),
                   lambda x: x["count"]["value"].update(kind="text"),
                   lambda x: x["count"]["value"].update(extra="private\ud800")):
        inputs = observations()
        change(inputs)
        assert_error(lambda: execute_repeat(None, inputs), "invalid_command",
                     "Text repetition requires built-in text and an integer count")


def test_declaration_is_detached_and_matches_existing_text_and_math_schemas():
    code = {"source": {"workspace": "w", "object": "capture"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "old"}
    before = deepcopy(code)
    body = repeat_definition(code)
    ports = {item["id"]: item for item in body["ports"]}
    assert ports["count"]["type"] == math_definition(code, "add")["ports"][-1]["type"]
    assert ports["input"]["type"] == text_definition(code)["ports"][0]["type"]
    assert ports["value"]["type"] == ports["input"]["type"]
    for name in ("input", "count", "value"):
        assert ports[name]["cardinality"] == "one" and ports[name]["mode"] == "value"
        assert ports[name]["direction"] == ("out" if name == "value" else "in")
    assert ports["run"] == {"id": "run", "direction": "in", "mode": "action",
                            "cardinality": "one", "type": {"type": "null"}}
    assert body["defaults"] == {}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_repeat"}
    body["implementation"]["code"]["source"].clear()
    ports["input"]["type"].clear()
    assert ports["value"]["type"] != {}
    assert code == before
    assert repeat_definition(code)["ports"][0]["type"] != {}


def snapshot(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        tables = database.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(database.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def occurrences(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


@contextmanager
def repeat_calls():
    calls = []
    previous = sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name == "execute_repeat":
            calls.append(frame.f_code.co_filename)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def source_code(runtime, root, module_name):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    receipt = json.loads(importlib.metadata.distribution("plaina").read_text("direct_url.json"))
    wheel = Path(os.environ.get("PLAINA_REPEAT_WHEEL") or url2pathname(urlparse(receipt["url"]).path))
    assert artifact == hashlib.sha256(wheel.read_bytes()).hexdigest()
    source = Path(importlib.import_module(module_name).__file__).resolve()
    candidate = Path(__file__).resolve().parents[1] / "src" / Path(*module_name.split(".")).with_suffix(".py")
    assert source != candidate.resolve(), "Use an isolated installed candidate"
    data = source.read_bytes()
    assert data == candidate.read_bytes(), "Installed module bytes must match this candidate"
    file = command(runtime, "file.reference", {"owner": root, "path": str(source)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == tagged(data.decode("utf-8"), "text")
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_text(runtime, node, value):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": value}})
    return runtime.inspect(node)["body"]["state_revision"]


def evaluate(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def test_installed_graph_retains_revisions_failures_and_replay_after_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        codes = {name: source_code(runtime, root, "plaina." + name)
                 for name in ("text", "text_repeat", "node_library", "math_nodes")}
        defs = {"text": put(runtime, text_definition(codes["text"])),
                "join": put(runtime, text_definition(codes["text"], "join")),
                "repeat": put(runtime, repeat_definition(codes["text_repeat"])),
                "add": put(runtime, math_definition(codes["math_nodes"], "add"))}
        decode = node_definition(codes["node_library"], "decode_json")
        # Runtime requires identical wiring schemas. Narrow this ordinary
        # decoder declaration to a number; retain its existing implementation.
        decode["ports"][-1]["type"] = math_definition(codes["math_nodes"], "add")["ports"][-1]["type"]
        defs["decode"] = put(runtime, decode)
        assert occurrences(runtime) == 0
        refs = edit(runtime, root, [
            add("text", defs["text"], initial={"text": "draft"}),
            add("count_text", defs["text"], initial={"text": "2"}),
            add("decode", defs["decode"]), add("add", defs["add"], {"right": tagged(1)}),
            add("repeat", defs["repeat"]), add("suffix", defs["text"], initial={"text": "end"}),
            add("join", defs["join"], {"separator": "|"})])["refs"]
        assert occurrences(runtime) == 0
        edit(runtime, root, [binding(("text", "value"), ("repeat", "input")),
            binding(("count_text", "value"), ("decode", "input")),
            binding(("decode", "value"), ("add", "left")),
            binding(("add", "value"), ("repeat", "count")),
            binding(("suffix", "value"), ("join", "parts"), 1),
            binding(("repeat", "value"), ("join", "parts"), 0)])
        text_revision = set_text(runtime, refs["text"], "ab")
        before = snapshot(runtime)
        assert evaluate(runtime, refs["repeat"])["value"] == tagged("ababab", "text")
        assert evaluate(runtime, refs["join"])["value"] == tagged("ababab|end", "text")
        assert occurrences(runtime) == 0 and snapshot(runtime) == before
        accepted = request(runtime, refs["repeat"], "original")
        with repeat_calls() as calls:
            receipt = runtime.invoke(accepted)
        assert len(calls) == 1 and calls[0].startswith("capture:")
        assert receipt["error"] is None
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["definition"] == defs["repeat"]
        assert evidence["inputs"]["input"]["value"] == tagged("ab", "text")
        assert evidence["inputs"]["count"]["value"] == tagged(3)
        text_sources = evidence["inputs"]["input"]["sources"]
        assert {"kind": "state", "ref": refs["text"], "revision": text_revision} in text_sources
        assert {"kind": "definition", **defs["text"]} in text_sources
        capture, = [item for item in text_sources if item["kind"] == "capture"]
        assert capture["sha256"] == hashlib.sha256(b"ab").hexdigest()
        assert runtime.read({"kind": "capture", "capture": capture["ref"]})["value"] == tagged("ab", "text")
        count_sources = evidence["inputs"]["count"]["sources"]
        assert {"kind": "state", "ref": refs["count_text"], "revision": "s0"} in count_sources
        for key in ("count_text", "decode", "add"):
            declaration = defs["text" if key == "count_text" else key]
            assert {"kind": "definition", **declaration} in count_sources
        closure = runtime.inspect(evidence["closure"])["body"]
        assert closure["nodes"][refs["repeat"]["object"]]["definition"]["implementation"]["code"] == {
            **codes["text_repeat"], "entrypoint": "execute_repeat"}
        original = saved(runtime, receipt)
        assert original["value"] == tagged("ababab", "text")
        assert {"kind": "definition", **defs["repeat"]} in original["sources"]
        assert occurrences(runtime) == 1
        new_text_revision = set_text(runtime, refs["text"], "x\r\n")
        new_count_revision = set_text(runtime, refs["count_text"], "1")
        before = snapshot(runtime)
        assert evaluate(runtime, refs["join"])["value"] == tagged("x\r\nx\r\n|end", "text")
        assert snapshot(runtime) == before
        later = runtime.invoke(request(runtime, refs["repeat"], "later"))
        latest = saved(runtime, later)
        assert latest["value"] == tagged("x\r\nx\r\n", "text")
        assert {"kind": "state", "ref": refs["text"], "revision": new_text_revision} in latest["sources"]
        assert {"kind": "state", "ref": refs["count_text"], "revision": new_count_revision} in latest["sources"]
        assert saved(runtime, receipt) == original
        # A well-tagged number is schema-admissible but semantically invalid.
        set_text(runtime, refs["count_text"], "1.0")
        failure_request = request(runtime, refs["repeat"], "semantic-failure")
        failure = runtime.invoke(failure_request)
        assert failure["error"] is None and failure["disposition"] == "accepted"
        failed = runtime.inspect(failure["refs"]["execution"])["body"]
        assert failed["inputs"]["count"]["value"] == tagged(2.0)
        assert type(failed["inputs"]["count"]["value"]["value"]) is float
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == "invalid_command"
        assert saved(runtime, failure)["error"]["code"] == "execution_unsuccessful"
        set_text(runtime, refs["count_text"], "0")
        corrected = runtime.invoke(request(runtime, refs["repeat"], "corrected"))
        assert saved(runtime, corrected)["value"] == tagged("x\r\n", "text")
        assert occurrences(runtime) == 4
    with open_workspace(workspace) as runtime:
        before = snapshot(runtime)
        with repeat_calls() as calls:
            assert saved(runtime, receipt) == original
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
            assert saved(runtime, later) == latest
            assert runtime.inspect(failure["refs"]["execution"])["body"] == failed
            assert saved(runtime, corrected)["value"] == tagged("x\r\n", "text")
            assert runtime.invoke(accepted) == receipt
            assert runtime.invoke(failure_request) == failure
        assert calls == [] and snapshot(runtime) == before
        assert occurrences(runtime) == 4


def test_installed_admission_refusals_and_retained_output_limit_failure(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        declaration = put(runtime, repeat_definition(source_code(runtime, root, "plaina.text_repeat")))
        node = edit(runtime, root, [add("repeat", declaration)])["refs"]["repeat"]
        for index, inputs in enumerate(({}, {"input": tagged("ab", "text")},
                                        {"input": tagged("ab"), "count": tagged(3)},
                                        supplied("ab", True))):
            before = occurrences(runtime)
            with repeat_calls() as calls:
                receipt = runtime.invoke(request(runtime, node, f"refusal-{index}", inputs))
            assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
            assert receipt["error"]["code"] in ("missing_port", "invalid_command")
            assert occurrences(runtime) == before and calls == []
        accepted = request(runtime, node, "output-too-large", supplied("\x00", 10919))
        receipt = runtime.invoke(accepted)
        assert receipt["error"] is None and receipt["disposition"] == "accepted"
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"]["code"] == "size_limit"
        corrected = runtime.invoke(request(runtime, node, "smaller-output", supplied("ab", 3)))
        assert saved(runtime, corrected)["value"] == tagged("ababab", "text")
        conflict = runtime.invoke(request(runtime, node, "output-too-large", supplied("ab", 3)))
        assert conflict["error"]["code"] == "command_conflict"
        assert occurrences(runtime) == 2
    with open_workspace(tmp_path / "workspace") as runtime:
        with repeat_calls() as calls:
            assert runtime.invoke(accepted) == receipt
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
            assert saved(runtime, corrected)["value"] == tagged("ababab", "text")
        assert calls == [] and occurrences(runtime) == 2
