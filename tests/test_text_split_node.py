"""Literal Split through the candidate wheel, retained source and real SQLite."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import importlib.metadata
import json
from pathlib import Path
import sqlite3
from urllib.parse import urlparse
from urllib.request import url2pathname

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from plaina.text import split_definition, split_text
from test_runtime import (EMPTY_STATE, JSON, TEXT, add, binding, command,
                          definition, edit, page, port, put, saved, submit)


# Expected arrays, selections and JSON strings are authored independently of Split.
LITERALS = [
    ("a||b|", "|", ["a", "", "b", ""], 2, "b", '"b"'),
    ("", ",", [""], 0, "", '""'),
    ("a\r\nb\r\n", "\r\n", ["a", "b", ""], 1, "b", '"b"'),
    ("é|e\u0301|東京|🧭", "|", ["é", "e\u0301", "東京", "🧭"],
     1, "e\u0301", '"e\u0301"'),
    ("北\x00🧭\x00", "\x00", ["北", "🧭", ""], 1, "🧭", '"🧭"'),
    ("::same::::same::", "::", ["", "same", "", "same", ""], 3, "same", '"same"'),
    ("ababa", "aba", ["", "ba"], 1, "ba", '"ba"'),
    ("aaaaa", "aa", ["", "", "a"], 2, "a", '"a"'),
    (" \r\n\x00e\u0301 ", "absent", [" \r\n\x00e\u0301 "], 0,
     " \r\n\x00e\u0301 ", '" \\r\\n\\u0000e\u0301 "'),
    ('a.*b.*"\n', ".*", ["a", "b", '"\n'], 2, '"\n', '"\\"\\n"'),
    ('"a,b",c', ",", ['"a', 'b"', "c"], 1, 'b"', '"b\\\""'),
    ("🧭\x00e\u0301🧭", "🧭", ["", "\x00e\u0301", ""],
     1, "\x00e\u0301", '"\\u0000e\u0301"'),
]


def rows(runtime):
    """Read every complete canonical row, including the FileStore tables."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables.fetchall()}


def occurrences(runtime):
    return [row for row in rows(runtime)["objects"] if row[1] == "execution"]


def preview(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def state(runtime, node, value):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": value}})


def retained_code(runtime, root, module_name):
    assert isinstance(runtime.sources, FileStore)
    source = Path(importlib.import_module(module_name).__file__).resolve()
    checkout = Path(__file__).resolve().parents[1]
    assert not source.is_relative_to(checkout), "Use the isolated installed candidate wheel"
    data = source.read_bytes()
    assert data == (checkout / "src" / "plaina" / source.name).read_bytes()
    artifact = runtime.describe()["artifact_sha256"]
    receipt = json.loads(importlib.metadata.distribution("plaina").read_text("direct_url.json"))
    wheel = Path(url2pathname(urlparse(receipt["url"]).path))
    assert artifact == hashlib.sha256(wheel.read_bytes()).hexdigest()
    file = command(runtime, "file.reference", {"owner": root, "path": str(source)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": data.decode("utf-8")}
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def graph(runtime, sink, value, separator, index=0):
    root = page(runtime)
    code = retained_code(runtime, root, "plaina.text")
    library = retained_code(runtime, root, "plaina.node_library")
    definitions = {"text": put(runtime, text_definition(code)),
                   "split": put(runtime, split_definition(code)),
                   "select": put(runtime, node_definition(library, "select")),
                   "encode": put(runtime, node_definition(library, "encode_json"))}
    sink_definition = definition(runtime, runtime.sources, '''
from pathlib import Path

def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in"), port("value")],
        behavior="explicit", effects=["local_commit"])
    assert occurrences(runtime) == [] and sink.read_bytes() == b"untouched\n"
    refs = edit(runtime, root, [
        add("text", definitions["text"], initial={"text": value}),
        add("separator", definitions["text"], initial={"text": separator}),
        add("split", definitions["split"]),
        add("select", definitions["select"], {"path": {"kind": "json", "value": [index]}}),
        add("encode", definitions["encode"]), add("encode_list", definitions["encode"]),
        add("sink", sink_definition, {"sink": str(sink)})])["refs"]
    assert occurrences(runtime) == [] and sink.read_bytes() == b"untouched\n"
    edit(runtime, root, [binding(("text", "value"), ("split", "input")),
        binding(("separator", "value"), ("split", "separator")),
        binding(("split", "value"), ("select", "input")),
        binding(("select", "value"), ("encode", "input")),
        binding(("split", "value"), ("encode_list", "input")),
        binding(("encode", "value"), ("sink", "input"))])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    assert occurrences(runtime) == [] and sink.read_bytes() == b"untouched\n"
    return root, refs, definitions, code


def assert_only_submission_records(before, after, receipt, terminal="succeeded"):
    """Account for every explicit-operation row while protecting unrelated data."""
    execution = receipt["refs"]["execution"]["object"]
    evidence, = [json.loads(row[3]) for row in after["objects"] if row[0] == execution]
    assert evidence["status"] == terminal
    assert set(after) == set(before)
    added = {}
    for table in before:
        if table != "sqlite_sequence":
            assert set(before[table]) <= set(after[table]), table
            added[table] = set(after[table]) - set(before[table])

    closure = evidence["closure"]["object"]
    expected_counts = {"commands": 1, "receipts": 1, "objects": 2,
                       "revisions": 4, "events": 4, "executions": 1,
                       "source_captures": 2}
    bodies = set()
    captures = set()
    for observation in evidence["inputs"].values():
        data = observation["value"]["value"].encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        bodies.add((digest, data))
        capture, = [source for source in observation["sources"] if source["kind"] == "capture"]
        captures.add((capture["ref"]["object"], None, digest, None, None, "[]"))
    assert added.pop("source_bodies") == bodies - set(before["source_bodies"])
    assert added["source_captures"] == captures
    for table, rows in added.items():
        assert len(rows) == expected_counts.get(table, 0), table

    command_row, = added["commands"]
    receipt_row, = added["receipts"]
    assert command_row[0] == receipt["command_id"]
    assert receipt_row[:2] == command_row
    assert json.loads(receipt_row[2]) == receipt
    assert {(row[0], row[1]) for row in added["objects"]} == {
        (execution, "execution"), (closure, "closure")}
    execution_row, = [row for row in added["objects"] if row[0] == execution]
    assert json.loads(execution_row[3]) == evidence
    budget_row, = added["executions"]
    assert budget_row[:4] == (execution, execution, 0, 0)
    assert budget_row[4] > 0 and budget_row[5] > 0

    events = sorted(added["events"])
    old_sequence = dict(before["sqlite_sequence"])["events"]
    assert [row[0] for row in events] == list(range(old_sequence + 1, old_sequence + 5))
    assert after["sqlite_sequence"] == [("events", old_sequence + 4)]
    assert [(row[1], row[3], row[4]) for row in events] == [
        (closure, "closure", receipt["command_id"]),
        *[(execution, "execution", receipt["command_id"])] * 3]
    history = {(row[0], row[1], row[2]): row[3] for row in added["revisions"]}
    assert set(history) == {(row[1], row[3], row[2]) for row in events}
    # Accepted/running/final are legitimate evidence; all consumed inputs stay exact.
    for event, status in zip(events[1:], ["accepted", "running", evidence["status"]], strict=True):
        body = json.loads(history[(execution, "execution", event[2])])
        assert body == {**evidence, "status": status,
                       "outputs": evidence["outputs"] if status == evidence["status"] else None,
                       "error": evidence["error"] if status == evidence["status"] else None}
    for row in added["objects"]:
        assert row[3] == history[(row[0], row[1], row[2])]


@pytest.mark.parametrize("value,separator,expected,index,selected,encoded", LITERALS)
def test_literal_fields_compose_and_retain(tmp_path, value, separator, expected, index, selected, encoded):
    assert split_text(value, separator) == expected
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"untouched\n")
    with open_workspace(tmp_path / "workspace") as runtime:
        _, refs, _, _ = graph(runtime, sink, value, separator, index)
        before = rows(runtime)
        for _ in range(3):
            assert preview(runtime, refs["split"])["value"] == {"kind": "json", "value": expected}
            assert preview(runtime, refs["select"])["value"] == {"kind": "json", "value": selected}
            assert preview(runtime, refs["encode"])["value"] == {"kind": "text", "value": encoded}
        assert rows(runtime) == before and sink.read_bytes() == b"untouched\n"
        receipt = submit(runtime, refs["split"], "retain")
        assert saved(runtime, receipt)["value"] == {"kind": "json", "value": expected}
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and len(occurrences(runtime)) == 1
        assert_only_submission_records(before, rows(runtime), receipt)
        assert sink.read_bytes() == b"untouched\n"


def test_state_edits_capture_reopen_and_replay_have_distinct_ownership(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"untouched\n")
    calls = []

    def observe_split(runtime):
        load = runtime._leaf

        def observed(code):
            function = load(code)
            if code["entrypoint"] != "execute_split":
                return function

            def execute(context, inputs):
                calls.append(context.execution)
                return function(context, inputs)
            return execute
        monkeypatch.setattr(runtime, "_leaf", observed)

    with open_workspace(workspace) as runtime:
        _, refs, definitions, _ = graph(runtime, sink, "first\r\n北\x00\r\n", "\r\n", 1)
        observe_split(runtime)
        state(runtime, refs["text"], "first\r\n北\x00\r\n")
        original_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        before = rows(runtime)
        for _ in range(3):
            assert preview(runtime, refs["encode_list"])["value"] == {
                "kind": "text", "value": '["first","北\\u0000",""]'}
        assert len(calls) == 3 and calls == [None, None, None]
        assert rows(runtime) == before and occurrences(runtime) == []
        original_request = request(runtime, refs["split"], "original")
        receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        assert calls == [None, None, None, receipt["refs"]["execution"]]
        original = saved(runtime, receipt)
        assert original["value"] == {"kind": "json", "value": ["first", "北\x00", ""]}
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["parent"] is None
        for key, text, node, revision in [
            ("input", "first\r\n北\x00\r\n", refs["text"], original_revision),
            ("separator", "\r\n", refs["separator"], "s0")]:
            observation = evidence["inputs"][key]
            assert observation["value"] == {"kind": "text", "value": text}
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            capture = observation["sources"][2]
            assert observation["sources"] == [
                {"kind": "state", "ref": node, "revision": revision},
                {"kind": "definition", **definitions["text"]},
                {"kind": "capture", "ref": capture["ref"], "revision": digest,
                 "sha256": digest, "encoding": "utf-8"}]
            assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
                "value": observation["value"], "sources": [capture]}
        input_sources = evidence["inputs"]["input"]["sources"]
        separator_sources = evidence["inputs"]["separator"]["sources"]
        assert original["sources"] == input_sources + [separator_sources[0], separator_sources[2],
            {"kind": "definition", **definitions["split"]}]
        assert evidence["outputs"] == {"value": original}
        assert_only_submission_records(before, rows(runtime), receipt)
        assert sink.read_bytes() == b"untouched\n"

        state(runtime, refs["text"], "later\r\ne\u0301🧭")
        before = rows(runtime)
        assert preview(runtime, refs["split"])["value"] == {"kind": "json", "value": ["later", "e\u0301🧭"]}
        assert rows(runtime) == before and len(occurrences(runtime)) == 1
        later = submit(runtime, refs["split"], "later")
        assert saved(runtime, later)["value"] == {"kind": "json", "value": ["later", "e\u0301🧭"]}
        assert_only_submission_records(before, rows(runtime), later)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert saved(runtime, receipt) == original
        assert sink.read_bytes() == b"untouched\n" and len(occurrences(runtime)) == 2
        sink_receipt = submit(runtime, refs["sink"], "deliberate-sink")
        assert saved(runtime, sink_receipt)["value"] == {"kind": "text", "value": '"e\u0301🧭"'}
        assert sink.read_bytes() == b'untouched\n"e\xcc\x81\xf0\x9f\xa7\xad"'
        assert len(occurrences(runtime)) == 3

    with open_workspace(workspace) as runtime:
        observe_split(runtime)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert saved(runtime, receipt) == original
        for observation in evidence["inputs"].values():
            capture = observation["sources"][2]
            assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
                "value": observation["value"], "sources": [capture]}
        before, count = rows(runtime), len(calls)
        assert runtime.invoke(original_request) == receipt
        assert rows(runtime) == before and len(calls) == count
        conflict = deepcopy(original_request)
        conflict["args"]["target"]["node"] = refs["sink"]
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert rows(runtime) == before and len(calls) == count
        assert sink.read_bytes() == b'untouched\n"e\xcc\x81\xf0\x9f\xa7\xad"'


class StringSubclass(str):
    pass


@pytest.mark.parametrize("bad", [None, 1, True, b"private", [], {}, StringSubclass("private"),
                                  "private\ud800", "private\udfff"])
@pytest.mark.parametrize("argument", ["value", "separator"])
def test_direct_validation_rejects_types_and_invalid_unicode_without_payload(bad, argument):
    args = {"value": "private", "separator": "|", argument: bad}
    with pytest.raises(ApiError) as error:
        split_text(**args)
    assert error.value.error == {"code": "invalid_command", "message": "Split requires Unicode scalar strings",
                                 "refs": [], "evidence": []}


# Repetition is only fixture notation; no expected value invokes Split or str.split.
BOUNDARIES = [
    ("|" * 1023, "|", [""] * 1024),
    ("a" * 65536, "a" * 65536, ["", ""]),
    ("🧭" * 16384, "🧭" * 16384, ["", ""]),
    ("x", "a" * 65536, ["x"]),
    ("x", "🧭" * 16384, ["x"]),
    ("a" * 65532, "|", ["a" * 65532]),
    ("🧭" * 16383, "|", ["🧭" * 16383]),
    ("\x00" * 10922, "|", ["\x00" * 10922]),
]
OVERFLOWS = [
    ("|" * 1024, "|"), ("a" * 65537, "a" * 65536),
    ("🧭" * 16384 + "a", "a"), ("x", "a" * 65537),
    ("x", "🧭" * 16384 + "a"), ("a" * 65533, "|"),
    ("🧭" * 16383 + "a", "|"), ("\x00" * 10922 + "a", "|"),
]


@pytest.mark.parametrize("value,separator,expected", BOUNDARIES, ids=[
    "1024-parts", "input-ascii-bytes", "input-astral-bytes", "separator-ascii-bytes",
    "separator-astral-bytes", "json-ascii-bytes", "json-astral-bytes", "json-escaped-bytes"])
def test_exact_part_and_utf8_json_boundaries_are_retained(tmp_path, value, separator, expected):
    assert split_text(value, separator) == expected
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf = put(runtime, split_definition(retained_code(runtime, root, "plaina.text")))
        node = edit(runtime, root, [add("split", leaf, {
            "input": {"kind": "text", "value": value},
            "separator": {"kind": "text", "value": separator}})])["refs"]["split"]
        assert preview(runtime, node)["value"] == {"kind": "json", "value": expected}
        result = submit(runtime, node, "boundary")
        assert saved(runtime, result)["value"] == {"kind": "json", "value": expected}


@pytest.mark.parametrize("value,separator", OVERFLOWS, ids=[
    "1025-parts", "input-ascii-byte-over", "input-astral-byte-over", "separator-ascii-byte-over",
    "separator-astral-byte-over", "json-ascii-byte-over", "json-astral-byte-over", "json-escaped-byte-over"])
def test_one_over_bounds_fail_without_a_truncated_success(value, separator):
    with pytest.raises(ApiError) as error:
        split_text(value, separator)
    assert error.value.error["code"] == "size_limit"
    assert "a" * 20 not in str(error.value) and error.value.error["refs"] == []


@pytest.mark.parametrize("settings,inputs,code", [
    ({}, {}, "missing_port"),
    ({"input": {"kind": "text", "value": "private"}}, {}, "missing_port"),
    ({"separator": {"kind": "text", "value": "|"}}, {}, "missing_port"),
    ({}, {"input": {"kind": "json", "value": "private"},
          "separator": {"kind": "text", "value": "|"}}, "invalid_command"),
    ({}, {"input": {"kind": "text", "value": "private"},
          "separator": {"kind": "json", "value": "|"}}, "invalid_command"),
    ({"input": {"kind": "json", "value": "private"},
      "separator": {"kind": "text", "value": "|"}}, {}, "invalid_result"),
    ({"input": {"kind": "text", "value": "private"},
      "separator": {"kind": "json", "value": "|"}}, {}, "invalid_result"),
])
def test_pre_admission_refusal_only_records_the_command_and_receipt(tmp_path, settings, inputs, code):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf = put(runtime, split_definition(retained_code(runtime, root, "plaina.text")))
        node = edit(runtime, root, [add("split", leaf, settings)])["refs"]["split"]
        before = rows(runtime)
        refused = runtime.invoke(request(runtime, node, "refuse", inputs))
        assert refused["disposition"] == "rejected" and refused["refs"] == {}
        assert refused["error"]["code"] == code and "private" not in json.dumps(refused)
        after = rows(runtime)
        for table in before:
            if table in ("commands", "receipts"):
                assert set(before[table]) <= set(after[table])
                assert len(after[table]) == len(before[table]) + 1
            else:
                assert after[table] == before[table], table
        assert occurrences(runtime) == []
        success = submit(runtime, node, "corrected", {
            "input": {"kind": "text", "value": "ok|"},
            "separator": {"kind": "text", "value": "|"}})
        assert saved(runtime, success)["value"] == {"kind": "json", "value": ["ok", ""]}
        assert runtime.invoke(request(runtime, node, "refuse", inputs)) == refused


@pytest.mark.parametrize("value,separator,code", [
    ("private|text", "", "invalid_command"),
    *[(value, separator, "size_limit") for value, separator in OVERFLOWS],
], ids=["empty-delimiter", "1025-parts", "input-ascii-byte-over", "input-astral-byte-over",
        "separator-ascii-byte-over", "separator-astral-byte-over", "json-ascii-byte-over",
        "json-astral-byte-over", "json-escaped-byte-over"])
def test_accepted_transformation_failure_preserves_evidence_after_correction_and_reopen(
        tmp_path, value, separator, code):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"untouched\n")
    with open_workspace(workspace) as runtime:
        _, refs, _, _ = graph(runtime, sink, value, separator)
        before = rows(runtime)
        assert preview(runtime, refs["split"])["error"]["code"] == code
        assert rows(runtime) == before and sink.read_bytes() == b"untouched\n"
        failed_request = request(runtime, refs["split"], "failed")
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"]["code"] == code
        assert "private" not in json.dumps(evidence["error"])
        assert evidence["inputs"]["input"]["value"] == {"kind": "text", "value": value}
        assert evidence["inputs"]["separator"]["value"] == {"kind": "text", "value": separator}
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert_only_submission_records(before, rows(runtime), failed, "failed")
        assert len(occurrences(runtime)) == 1 and sink.read_bytes() == b"untouched\n"
        # Source state edits and a fresh command explicitly authorize a new attempt.
        state(runtime, refs["text"], "fixed|value|")
        state(runtime, refs["separator"], "|")
        before = rows(runtime)
        assert preview(runtime, refs["split"])["value"] == {"kind": "json", "value": ["fixed", "value", ""]}
        assert rows(runtime) == before
        success = submit(runtime, refs["split"], "corrected")
        assert saved(runtime, success)["value"] == {"kind": "json", "value": ["fixed", "value", ""]}
        assert_only_submission_records(before, rows(runtime), success)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert len(occurrences(runtime)) == 2 and sink.read_bytes() == b"untouched\n"
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        before = rows(runtime)
        assert runtime.invoke(failed_request) == failed
        assert rows(runtime) == before and sink.read_bytes() == b"untouched\n"


def test_definition_is_detached_and_uses_generic_json_and_the_leaf_abi(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = retained_code(runtime, root, "plaina.text")
        original = deepcopy(code)
        expected = {"ports": [port("input", "in"), port("separator", "in"),
                               port("run", "in", action=True), port("value", schema=JSON)],
            "defaults": {}, "state": EMPTY_STATE,
            "execution": {"behavior": "pure", "effects": []},
            "implementation": {"kind": "python", "code": {**original, "entrypoint": "execute_split"}}}
        body = split_definition(code)
        assert body == expected and code == original
        leaf = put(runtime, body)
        body["ports"][0]["type"]["properties"].clear()
        assert body["ports"][1]["type"] == TEXT
        body["implementation"]["code"]["source"].clear()
        body["state"]["initial"]["unrelated"] = True
        assert code == original and split_definition(code) == expected
        code["source"].clear()
        assert runtime.inspect(leaf["ref"])["body"] == expected


def test_retained_file_text_preserves_original_bytes_after_external_edit(tmp_path):
    external = tmp_path / "fields.txt"
    external.write_bytes(b'first\r\n\x00\r\n')
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf = put(runtime, split_definition(retained_code(runtime, root, "plaina.text")))
        file = command(runtime, "file.reference", {"owner": root, "path": str(external)})["refs"]["file"]
        capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        observation = runtime.read({"kind": "capture", "capture": capture})
        external.write_bytes(b"changed")
        node = edit(runtime, root, [add("split", leaf, {"input": observation["value"],
            "separator": {"kind": "text", "value": "\r\n"}})])["refs"]["split"]
        receipt = submit(runtime, node, "retained-file")
        assert saved(runtime, receipt)["value"] == {"kind": "json", "value": ["first", "\x00", ""]}
        assert runtime.read({"kind": "capture", "capture": capture}) == observation
        assert external.read_bytes() == b"changed"
    with open_workspace(tmp_path / "workspace") as runtime:
        assert runtime.read({"kind": "capture", "capture": capture}) == observation
        assert saved(runtime, receipt)["value"] == {"kind": "json", "value": ["first", "\x00", ""]}


def test_empty_literal_delimiter_is_a_payload_free_invalid_command():
    with pytest.raises(ApiError) as error:
        split_text("private", "")
    assert error.value.error == {"code": "invalid_command", "message": "Split requires a nonempty separator",
                                 "refs": [], "evidence": []}


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_candidate_source_digest_and_installed_artifact_are_enforced(tmp_path, field, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = retained_code(runtime, root, "plaina.text")
        code[field] = "0" * 64
        refused = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": {
            "body": split_definition(code)}})
        assert refused["disposition"] == "rejected" and refused["error"]["code"] == error
        assert occurrences(runtime) == []


def test_guide_example_runs_with_the_candidate_wheel(tmp_path, monkeypatch):
    document = Path(__file__).resolve().parents[1] / "docs" / "text-splitting.md"
    example = document.read_text(encoding="utf-8").split("<!-- split-example -->")[1].split(
        "```python\n", 1)[1].split("```", 1)[0]
    monkeypatch.chdir(tmp_path)
    exec(compile(example, str(document), "exec"), {})
