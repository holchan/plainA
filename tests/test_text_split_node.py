"""Literal splitting through candidate wheel leaves and real retained workspaces."""

from copy import deepcopy
import hashlib
import importlib
import json
from pathlib import Path

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from plaina.text import split_definition, split_text
from test_runtime import add, binding, command, definition, edit, page, port, put, saved, submit
from test_text_capture import (assert_capture, database_rows, definition_source, executions,
                               request, state, state_source, text_code)


# Independently authored arrays and selected/encoded fields; no split oracle.
LITERALS = [
    ("a||b|", "|", ["a", "", "b", ""], 2, "b", '"b"'),
    ("", ",", [""], 0, "", '""'),
    ("a\r\nb\r\n", "\r\n", ["a", "b", ""], 1, "b", '"b"'),
    ("caf\u00e9::Cafe\u0301::\U0001f680::\x00", "::",
     ["caf\u00e9", "Cafe\u0301", "\U0001f680", "\x00"], 1, "Cafe\u0301", '"Cafe\u0301"'),
    ("\U0001f680\x00e\u0301\U0001f680", "\U0001f680", ["", "\x00e\u0301", ""],
     1, "\x00e\u0301", '"\\u0000e\u0301"'),
    ("aaaaa", "aa", ["", "", "a"], 2, "a", '"a"'),
    ("::x::::x::", "::", ["", "x", "", "x", ""], 3, "x", '"x"'),
    (" a\r\nb\n\x00 ", "missing", [" a\r\nb\n\x00 "], 0,
     " a\r\nb\n\x00 ", '" a\\r\\nb\\n\\u0000 "'),
    ('"a,b",c', ",", ['"a', 'b"', "c"], 1, 'b"', '"b\\\""'),
]


def candidate_code(runtime, root, module_name="plaina.text"):
    module = importlib.import_module(module_name)
    source = Path(module.__file__).resolve()
    candidate = Path(__file__).resolve().parents[1] / "src" / "plaina" / source.name
    assert source != candidate.resolve(), "Use the isolated installed candidate wheel"
    assert source.read_bytes() == candidate.read_bytes()
    if module_name == "plaina.text":
        return text_code(runtime, root)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None
    file = command(runtime, "file.reference", {"owner": root, "path": str(source)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": source.read_bytes().decode("utf-8")}
    return {"source": capture, "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def graph(runtime, sink, value, separator, index=0):
    root = page(runtime)
    code = candidate_code(runtime, root)
    library = candidate_code(runtime, root, "plaina.node_library")
    declarations = {"text": put(runtime, text_definition(code)),
                    "split": put(runtime, split_definition(code)),
                    "select": put(runtime, node_definition(library, "select")),
                    "encode": put(runtime, node_definition(library, "encode_json"))}
    output = definition(runtime, runtime.sources, '''from pathlib import Path
def execute(context, inputs):
    sink = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(sink).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', [port("input", "in"), port("value"), port("run", "in", action=True)],
        behavior="explicit", effects=["local_commit"])
    assert executions(runtime) == 0 and sink.read_bytes() == b"untouched\x00"
    refs = edit(runtime, root, [
        add("text", declarations["text"], initial={"text": value}),
        add("separator", declarations["text"], initial={"text": separator}),
        add("split", declarations["split"]),
        add("select", declarations["select"], {"path": {"kind": "json", "value": [index]}}),
        add("encode", declarations["encode"]), add("sink", output, {"sink": str(sink)})])["refs"]
    assert executions(runtime) == 0 and sink.read_bytes() == b"untouched\x00"
    edit(runtime, root, [binding(("text", "value"), ("split", "input")),
        binding(("separator", "value"), ("split", "separator")),
        binding(("split", "value"), ("select", "input")),
        binding(("select", "value"), ("encode", "input")),
        binding(("encode", "value"), ("sink", "input"))])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    assert executions(runtime) == 0 and sink.read_bytes() == b"untouched\x00"
    return root, refs, declarations


def preview(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def assert_split_records(runtime, before, receipt, evidence):
    """Account for the explicit leaf's records; forbid unrelated writes."""
    after = database_rows(runtime)
    assert set(after) == set(before)
    added = {}
    for table in before:
        if table != "sqlite_sequence":
            assert set(before[table]) <= set(after[table]), table
            added[table] = set(after[table]) - set(before[table])

    execution = receipt["refs"]["execution"]["object"]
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
def test_literal_composition_and_explicit_retention(tmp_path, value, separator, expected, index, selected, encoded):
    assert split_text(value, separator) == expected
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"untouched\x00")
    with open_workspace(tmp_path / "workspace") as runtime:
        _, refs, declarations = graph(runtime, sink, "draft", separator, index)
        state(runtime, refs["text"], value)
        revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        before = database_rows(runtime)
        for _ in range(3):
            assert preview(runtime, refs["split"])["value"] == {"kind": "json", "value": expected}
            assert preview(runtime, refs["select"])["value"] == {"kind": "json", "value": selected}
            assert preview(runtime, refs["encode"])["value"] == {"kind": "text", "value": encoded}
        assert database_rows(runtime) == before
        assert executions(runtime) == 0 and sink.read_bytes() == b"untouched\x00"
        receipt = submit(runtime, refs["split"], "retain-split")
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert receipt["disposition"] == "accepted"
        assert evidence["status"] == "succeeded" and evidence["target"] == {"node": refs["split"], "port": "run"}
        assert evidence["parent"] is None
        assert set(evidence["inputs"]) == {"input", "separator"}
        for key, producer, content, version in [("input", "text", value, revision),
                                                   ("separator", "separator", separator, "s0")]:
            observation = evidence["inputs"][key]
            assert observation["value"] == {"kind": "text", "value": content}
            assert observation["sources"][:2] == [state_source(refs[producer], version),
                                                   definition_source(declarations["text"])]
            assert_capture(runtime, observation, {"kind": "text", "value": content})
            assert len(observation["sources"]) == 3
        assert saved(runtime, receipt) == {"value": {"kind": "json", "value": expected},
            "sources": [*evidence["inputs"]["input"]["sources"],
                state_source(refs["separator"]), evidence["inputs"]["separator"]["sources"][2],
                definition_source(declarations["split"])]}
        assert_split_records(runtime, before, receipt, evidence)
        assert executions(runtime) == 1 and sink.read_bytes() == b"untouched\x00"


@pytest.mark.parametrize("value,separator,expected", [
    ("," * 1023, ",", [""] * 1024),
    ("a" * 65536, "a" * 65536, ["", ""]),
    ("", "a" * 65536, [""]),
    ("a" * 65532, "|", ["a" * 65532]),
    ("\x00" * 10922, "|", ["\x00" * 10922]),
    ("\U0001f680" * 16383, "|", ["\U0001f680" * 16383]),
], ids=["parts-1024", "both-arguments-65536", "separator-65536", "json-65536",
        "escaped-json-65536", "astral-json-65536"])
def test_inclusive_part_and_utf8_and_json_byte_boundaries(tmp_path, value, separator, expected):
    assert split_text(value, separator) == expected
    assert len(encode_json(expected)) <= 65536
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf = put(runtime, split_definition(candidate_code(runtime, root)))
        node = edit(runtime, root, [add("split", leaf, {
            "input": {"kind": "text", "value": value},
            "separator": {"kind": "text", "value": separator}})])["refs"]["split"]
        assert preview(runtime, node)["value"] == {"kind": "json", "value": expected}
        receipt = submit(runtime, node, "boundary")
        assert saved(runtime, receipt)["value"] == {"kind": "json", "value": expected}
        assert executions(runtime) == 1


class StringSubclass(str):
    def split(self, *args):
        pytest.fail("A string subclass must never be transformed")


@pytest.mark.parametrize("value,separator", [
    (None, ","), (1, ","), (b"a", ","), ([], ","), ("a", None), ("a", 1),
    ("a", b","), (StringSubclass("a"), ","), ("a", StringSubclass(",")),
    ("\ud800", ","), ("a", "\udfff"), ("", ""),
    ("," * 1024, "\ud800"),  # Validate even unused/overflowing requests in full.
])
def test_direct_invalid_requests_are_fixed_payload_free_errors(value, separator):
    with pytest.raises(ApiError) as rejected:
        split_text(value, separator)
    assert rejected.value.error["code"] == "invalid_command"
    assert rejected.value.error["refs"] == [] and rejected.value.error["evidence"] == []
    assert str(rejected.value) in {"Split requires a nonempty literal separator",
                                  "Split requires Unicode scalar built-in strings"}


@pytest.mark.parametrize("value,separator", [
    ("," * 1024, ","), ("a" * 65537, "a" * 65536), ("", "a" * 65537),
    ("a" * 65533, "|"), ("\x00" * 10922 + "a", "|"),
    ("\U0001f680" * 16384 + "a", "|"),
    ("\U0001f680" * 16383 + "a", "|"),
], ids=["parts-1025", "input-bytes-65537", "separator-bytes-65537", "json-bytes-65537",
        "escaped-json-bytes-65537", "astral-input-bytes-65537", "astral-json-bytes-65537"])
def test_direct_overflow_never_returns_a_truncated_list(value, separator):
    with pytest.raises(ApiError) as rejected:
        split_text(value, separator)
    assert rejected.value.error == {"code": "size_limit", "message": str(rejected.value),
                                     "refs": [], "evidence": []}
    assert str(rejected.value) in {"Split exceeds its part limit", "Split exceeds its byte limit"}


def test_declaration_is_detached_and_publication_keeps_real_integrity_checks(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        code = candidate_code(runtime, page(runtime))
        original = deepcopy(code)
        body = split_definition(code)
        assert code == original
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["defaults"] == {}
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["implementation"]["code"] == {**original, "entrypoint": "execute_split"}
        assert body["ports"] == [port("input", "in"), port("separator", "in"),
                                   port("run", "in", action=True),
                                   port("value", schema={"type": "object", "required": ["kind", "value"],
                                       "additionalProperties": False, "properties": {
                                           "kind": {"const": "json"}, "value": {}}})]
        published = put(runtime, body)
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
        assert body["ports"][1]["type"]["properties"]["kind"]["const"] == "text"
        body["implementation"]["code"]["source"].clear()
        body["state"]["initial"]["extra"] = True
        assert code == original
        assert runtime.inspect(published["ref"])["body"] == split_definition(code)
        for key, bad, error in [("sha256", "0" * 64, "integrity_error"),
                                 ("artifact_sha256", "0" * 64, "invalid_version")]:
            invalid = split_definition(code)
            invalid["implementation"]["code"][key] = bad
            receipt = runtime.invoke({"id": key, "op": "definition.put", "args": {"body": invalid}})
            assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        code["source"].clear()
        assert split_definition(original) == runtime.inspect(published["ref"])["body"]
        assert executions(runtime) == 0


def test_edit_reopen_replay_and_separate_sink_authorization(tmp_path, monkeypatch):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"untouched\x00")
    with open_workspace(workspace) as runtime:
        _, refs, _ = graph(runtime, sink, "first|\r\n|", "|", 1)
        original_request = request(runtime, refs["split"], "first")
        receipt = runtime.invoke(original_request)
        original = saved(runtime, receipt)
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert original["value"] == {"kind": "json", "value": ["first", "\r\n", ""]}
        state(runtime, refs["text"], "second|\U0001f680\x00|")
        before = database_rows(runtime)
        assert preview(runtime, refs["split"])["value"] == {"kind": "json", "value": ["second", "\U0001f680\x00", ""]}
        assert database_rows(runtime) == before
        second = submit(runtime, refs["split"], "second")
        assert saved(runtime, second)["value"] == {"kind": "json", "value": ["second", "\U0001f680\x00", ""]}
        assert state_source(refs["text"], "s0") not in saved(runtime, second)["sources"]
        assert executions(runtime) == 2 and sink.read_bytes() == b"untouched\x00"
        # A deliberately separate action proves the independent effect oracle works.
        sink_request = request(runtime, refs["sink"], "sink-once")
        sink_receipt = runtime.invoke(sink_request)
        assert saved(runtime, sink_receipt)["value"] == {"kind": "text", "value": '"\U0001f680\\u0000"'}
        assert sink.read_bytes() == b'untouched\x00"\xf0\x9f\x9a\x80\\u0000"'
        assert executions(runtime) == 3
    with open_workspace(workspace) as runtime:
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert_capture(runtime, evidence["inputs"]["input"], {"kind": "text", "value": "first|\r\n|"})
        before = database_rows(runtime)

        def unexpected(*args, **kwargs):
            pytest.fail("Accepted command replay must not evaluate or read/retain sources")

        with monkeypatch.context() as guard:
            guard.setattr(runtime, "evaluate", unexpected)
            guard.setattr(runtime, "_leaf", unexpected)
            guard.setattr(runtime.sources, "read", unexpected)
            guard.setattr(runtime.sources, "retain", unexpected)
            assert runtime.invoke(original_request) == receipt
            assert runtime.invoke(sink_request) == sink_receipt
        assert database_rows(runtime) == before
        conflicting = deepcopy(original_request)
        conflicting["args"]["inputs"] = {"separator": {"kind": "text", "value": "/"}}
        assert runtime.invoke(conflicting)["error"]["code"] == "command_conflict"
        assert database_rows(runtime) == before
        assert executions(runtime) == 3 and sink.read_bytes() == b'untouched\x00"\xf0\x9f\x9a\x80\\u0000"'


@pytest.mark.parametrize("settings,inputs,error", [
    ({}, {}, "missing_port"),
    ({"input": {"kind": "text", "value": "a"}}, {}, "missing_port"),
    ({"input": {"kind": "json", "value": "a"}, "separator": {"kind": "text", "value": ","}}, {}, "invalid_result"),
    ({}, {"input": {"kind": "text", "value": "a"}, "separator": {"kind": "json", "value": ","}}, "invalid_command"),
    ({}, {"input": {"kind": "json", "value": "a"}, "separator": {"kind": "text", "value": ","}}, "invalid_command"),
])
def test_pre_admission_refusals_add_only_command_and_receipt_records(tmp_path, settings, inputs, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf = put(runtime, split_definition(candidate_code(runtime, root)))
        node = edit(runtime, root, [add("split", leaf, settings)])["refs"]["split"]
        before = database_rows(runtime)
        rejected = runtime.invoke(request(runtime, node, "refused", inputs))
        assert rejected["disposition"] == "rejected" and rejected["error"]["code"] == error
        assert rejected["refs"] == {} and executions(runtime) == 0
        after = database_rows(runtime)
        assert set(before) == set(after)
        for table in before:
            if table in {"commands", "receipts"}:
                assert len(after[table]) == len(before[table]) + 1
                assert all(row in after[table] for row in before[table])
            else:
                assert after[table] == before[table], table


@pytest.mark.parametrize("value,separator,error", [
    ("private|payload", "", "invalid_command"),
    ("," * 1024, ",", "size_limit"),
    ("a" * 65533, "|", "size_limit"),
    ("a" * 65537, "|", "size_limit"),
    ("", "a" * 65537, "size_limit"),
], ids=["empty-separator", "excess-parts", "excess-json", "excess-input", "excess-separator"])
def test_accepted_transformation_failure_survives_correction_and_reopen(tmp_path, value, separator, error):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"untouched\x00")
    with open_workspace(workspace) as runtime:
        _, refs, _ = graph(runtime, sink, value, separator)
        before_preview = database_rows(runtime)
        assert preview(runtime, refs["split"])["error"]["code"] == error
        assert database_rows(runtime) == before_preview
        failed_request = request(runtime, refs["split"], "accepted-failure")
        before = database_rows(runtime)
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"]["code"] == error
        assert evidence["error"]["message"] in {"Split requires a nonempty literal separator",
            "Split exceeds its part limit", "Split exceeds its byte limit"}
        assert_capture(runtime, evidence["inputs"]["input"], {"kind": "text", "value": value})
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert_split_records(runtime, before, failed, evidence)
        assert executions(runtime) == 1 and sink.read_bytes() == b"untouched\x00"
        state(runtime, refs["text"], "fixed|value|")
        state(runtime, refs["separator"], "|")
        before = database_rows(runtime)
        assert preview(runtime, refs["split"])["value"] == {
            "kind": "json", "value": ["fixed", "value", ""]}
        assert database_rows(runtime) == before
        success = submit(runtime, refs["split"], "corrected-fresh-id")
        assert saved(runtime, success)["value"] == {"kind": "json", "value": ["fixed", "value", ""]}
        assert_split_records(runtime, before, success,
                             runtime.inspect(success["refs"]["execution"])["body"])
        assert executions(runtime) == 2 and sink.read_bytes() == b"untouched\x00"
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert saved(runtime, success)["value"] == {"kind": "json", "value": ["fixed", "value", ""]}
        before = database_rows(runtime)
        assert runtime.invoke(failed_request) == failed
        assert database_rows(runtime) == before
        assert executions(runtime) == 2 and sink.read_bytes() == b"untouched\x00"


def test_retained_file_text_is_an_ordinary_submitted_split_input(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        file = command(runtime, "file.create", {"owner": root, "relative_path": "fields.txt",
            "content": "one\r\n\U0001f680\r\n", "encoding": "utf-8", "immutable": True})["refs"]["file"]
        capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        retained = runtime.read({"kind": "capture", "capture": capture})
        leaf = put(runtime, split_definition(candidate_code(runtime, root)))
        node = edit(runtime, root, [add("split", leaf, {
            "separator": {"kind": "text", "value": "\r\n"}})])["refs"]["split"]
        receipt = submit(runtime, node, "split-file", {"input": retained["value"]})
        assert saved(runtime, receipt)["value"] == {"kind": "json", "value": ["one", "\U0001f680", ""]}
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert_capture(runtime, evidence["inputs"]["input"], retained["value"])
    with open_workspace(workspace) as runtime:
        assert runtime.read({"kind": "capture", "capture": capture}) == retained
        assert saved(runtime, receipt)["value"] == {"kind": "json", "value": ["one", "\U0001f680", ""]}


def test_guide_examples_use_the_installed_candidate(tmp_path, monkeypatch):
    document = Path(__file__).resolve().parents[1] / "docs" / "text-splitting.md"
    examples = document.read_text(encoding="utf-8").split("```python\n")[1:]
    assert len(examples) == 2
    monkeypatch.chdir(tmp_path)
    for example in examples:
        exec(compile(example.split("```", 1)[0], str(document), "exec"), {})
