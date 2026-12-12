"""Literal partition oracles and real installed-source composition/retention."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

import pytest

from plaina import text, text_partition
from plaina.api import ApiError, validate_record
from plaina.definitions import text_definition
from plaina.math_nodes import math_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from plaina.text_partition import (
    execute_first, execute_last, partition_definition, partition_text,
)
from test_runtime import (
    EMPTY_STATE, TEXT, add, binding, command, edit, page, port, put, saved,
)


def tagged(value):
    return {"kind": "json" if type(value) is bool else "text", "value": value}


def result(before, match, after, found):
    return {"before": before, "match": match, "after": after, "found": found}


def request_values(value, separator):
    return {"input": tagged(value), "separator": tagged(separator)}


def observations(value, separator):
    return {key: {"value": value, "sources": []}
            for key, value in request_values(value, separator).items()}


def wire(value):
    """Independent standard-library compact UTF-8 JSON byte oracle."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@pytest.mark.parametrize("value,separator,first,last", [
    ("name=value=tail", "=", ("name", "=", "value=tail", True),
     ("name=value", "=", "tail", True)),
    ("body", "=", ("body", "", "", False), ("", "", "body", False)),
    ("", "=", ("", "", "", False), ("", "", "", False)),
    ("ababa", "aba", ("", "aba", "ba", True), ("ab", "aba", "", True)),
    ("=", "=", ("", "=", "", True), ("", "=", "", True)),
    ("=a=", "=", ("", "=", "a=", True), ("=a", "=", "", True)),
    ("a.*b.*c", ".*", ("a", ".*", "b.*c", True), ("a.*b", ".*", "c", True)),
    ("abc", ".*", ("abc", "", "", False), ("", "", "abc", False)),
    ("\ufeffA\r\nB\x00e\u0301\U0001f680", "\r\n",
     ("\ufeffA", "\r\n", "B\x00e\u0301\U0001f680", True),
     ("\ufeffA", "\r\n", "B\x00e\u0301\U0001f680", True)),
    ("e\u0301", "\u00e9", ("e\u0301", "", "", False), ("", "", "e\u0301", False)),
    ("x\x00\U0001f680y", "\x00\U0001f680", ("x", "\x00\U0001f680", "y", True),
     ("x", "\x00\U0001f680", "y", True)),
])
def test_first_and_last_literal_boundaries(value, separator, first, last):
    for side, expected, execute in (("first", first, execute_first), ("last", last, execute_last)):
        expected = result(*expected)
        assert partition_text(value, separator, side=side) == expected
        assert execute(None, observations(value, separator)) == {
            key: tagged(value) for key, value in expected.items()}
    assert partition_text(value, separator) == result(*first)


def test_more_than_1024_occurrences_still_partition_once():
    value = "a=" * 2048 + "z"
    assert partition_text(value, "=") == result("a", "=", "a=" * 2047 + "z", True)
    assert partition_text(value, "=", side="last") == result("a=" * 2047 + "a", "=", "z", True)


class StringSubclass(str):
    def __str__(self):
        raise AssertionError("Text subclasses must not be coerced")


def refuse(function, code):
    with pytest.raises(ApiError) as caught:
        function()
    error = caught.value.error
    assert error["code"] == code
    assert error["refs"] == [] and error["evidence"] == []
    assert "private" not in str(caught.value)
    return error


def test_strict_operand_and_side_types_without_coercion_or_payloads():
    for bad in (None, True, 2, 1.0, b"private", [], {}, StringSubclass("private")):
        for value, separator in ((bad, "="), ("", bad)):
            refuse(lambda: partition_text(value, separator), "invalid_command")
            refuse(lambda: execute_last(None, observations(value, separator)), "invalid_command")
    for side in (None, False, "middle", "FIRST", StringSubclass("first")):
        refuse(lambda: partition_text("private", "=", side=side), "invalid_command")
        refuse(lambda: partition_definition(code_record(), side), "invalid_declaration")


def test_empty_separator_and_invalid_later_unicode_cannot_be_hidden_by_nonmatch():
    for value in ("", "private"):
        refuse(lambda: partition_text(value, ""), "invalid_command")
    for bad in ("private\ud800", "private\udfff", "private\ud83d\ude80"):
        for value, separator in ((bad, "="), ("", bad)):
            refuse(lambda: partition_text(value, separator), "invalid_utf8")
            refuse(lambda: execute_first(None, observations(value, separator)), "invalid_utf8")


@pytest.mark.parametrize("unit", ["x", "\x00", "\U0001f680"])
def test_inclusive_request_json_limit_and_one_over_for_unmatchable_separator(unit):
    framing = len(wire(request_values("", "")))
    count, padding = divmod(65536 - framing, len(wire(unit)) - 2)
    separator = unit * count + "q" * padding
    assert len(wire(request_values("", separator))) == 65536
    assert partition_text("", separator) == result("", "", "", False)
    assert execute_last(None, observations("", separator)) == {
        key: tagged(value) for key, value in result("", "", "", False).items()}
    assert len(wire(request_values("", separator + "x"))) == 65537
    refuse(lambda: partition_text("", separator + "x"), "size_limit")
    refuse(lambda: execute_first(None, observations("", separator + "x")), "size_limit")


@pytest.mark.parametrize("found", [False, True])
def test_inclusive_complete_output_json_limit_and_one_over(found):
    framing = {key: tagged(value) for key, value in result("", "", "", found).items()}
    # A present delimiter consumes one byte of the total result payload.
    value = "x" * (65536 - len(wire(framing)) - int(found)) + ("=" if found else "")
    expected = result(value[:-1], "=", "", True) if found else result(value, "", "", False)
    output = {key: tagged(item) for key, item in expected.items()}
    assert len(wire(output)) == 65536
    assert len(wire(request_values(value, "="))) < 65536
    assert partition_text(value, "=") == expected
    assert execute_first(None, observations(value, "=")) == output
    for side, execute in (("first", execute_first), ("last", execute_last)):
        assert len(wire(request_values("x" + value, "="))) < 65536
        over = deepcopy(output)
        over["before"]["value"] = "x" + over["before"]["value"]
        assert len(wire(over)) == 65537
        refuse(lambda: partition_text("x" + value, "=", side=side), "size_limit")
        refuse(lambda: execute(None, observations("x" + value, "=")), "size_limit")


def test_individual_text_utf8_budgets_and_escaping_are_not_character_budgets():
    for value in ("x" * 65536, "x" * 65537, "\U0001f680" * 16384 + "x", "\x00" * 11000):
        refuse(lambda: partition_text(value, "="), "size_limit")
        refuse(lambda: partition_text("", value), "size_limit")


def code_record():
    return {"source": {"workspace": "unread", "object": "unread"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}


def test_declarations_validate_code_and_detach_all_authored_state():
    code = code_record()
    for operation in ("first", "last"):
        body = partition_definition(code, operation)
        assert body == {"ports": [port("run", "in", action=True), port("input", "in"),
            port("separator", "in"), port("before"), port("match"), port("after"),
            {**math_definition(code, "equal")["ports"][-1], "id": "found"}],
            "defaults": {}, "state": EMPTY_STATE,
            "execution": {"behavior": "pure", "effects": []},
            "implementation": {"kind": "python", "code": {**code, "entrypoint": "execute_" + operation}}}
        validate_record("Definition", body)
        body["ports"][1]["type"].clear()
        assert body["ports"][2]["type"] == TEXT
        body["implementation"]["code"]["source"].clear()
        assert code == code_record()
        assert partition_definition(code, operation)["ports"][1]["type"] == TEXT
    for bad in (None, [], {}, {**code, "sha256": "bad"}, {**code, "extra": True},
                {**code, "entrypoint": ""}, {**code, "source": {"object": "missing"}}):
        refuse(lambda: partition_definition(bad, "first"), "invalid_declaration")


def test_observation_validation_and_detachment_preserve_host_limits():
    supplied = observations("a=b", "=")
    source = {"kind": "state", "ref": {"workspace": "w", "object": "o"}, "revision": "s0"}
    supplied["input"]["sources"] = [source]
    original = deepcopy(supplied)
    output = execute_first(None, supplied)
    output["before"]["value"] = "changed"
    assert supplied == original
    supplied["input"]["value"]["value"] = "changed"
    assert execute_first(None, original)["before"] == tagged("a")
    for change in (lambda x: x.pop("separator"), lambda x: x.update(extra={}),
                   lambda x: x["separator"].update(sources=[{}]),
                   lambda x: x["input"]["value"].update(kind="json"),
                   lambda x: x["input"].update(extra=True)):
        bad = deepcopy(original)
        change(bad)
        refuse(lambda: execute_first(None, bad), "invalid_command")
    # Provenance is validated under the unchanged default Observation budget,
    # separately from the 64 KiB payload map. It must not be silently discarded.
    supplied = observations("a=b", "=")
    supplied["input"]["sources"] = [{**source, "revision": "r" * 70000}]
    assert execute_last(None, supplied)["before"] == tagged("a")
    supplied["input"]["sources"][0]["revision"] = "r" * 1048576
    refuse(lambda: execute_first(None, supplied), "size_limit")


def sql(runtime, query, parameters=()):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute(query, parameters).fetchall()


def snapshot(runtime):
    return {name: sorted(sql(runtime, 'SELECT * FROM "' + name + '"'), key=repr)
            for (name,) in sql(runtime, "SELECT name FROM sqlite_master WHERE type='table'")}


def occurrences(runtime):
    return sql(runtime, "SELECT count(*) FROM objects WHERE kind='execution'")[0][0]


@contextmanager
def retained_calls():
    """Observe real captured Python calls without substituting execution/persistence."""
    calls, previous = [], sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_filename.startswith("capture:"):
            calls.append(frame.f_code.co_name)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def publish_source(runtime, root, name, data):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Install the exact candidate wheel into an isolated target"
    file = command(runtime, "file.create", {"owner": root, "relative_path": name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == tagged(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "execute"}


def publish_leaves(runtime, operation):
    root = page(runtime)
    codes = {}
    for name, module in (("text", text), ("partition", text_partition)):
        installed = Path(module.__file__).resolve()
        candidate = Path(__file__).resolve().parents[1] / "src/plaina" / installed.name
        assert not installed.is_relative_to(candidate.parent)
        assert installed.read_bytes() == candidate.read_bytes()
        codes[name] = publish_source(runtime, root, installed.name, installed.read_bytes())
    before = snapshot(runtime)
    bodies = {"text": text_definition(codes["text"]),
              "join": text_definition(codes["text"], "join"),
              "partition": partition_definition(codes["partition"], operation)}
    assert snapshot(runtime) == before
    declarations = {key: put(runtime, body) for key, body in bodies.items()}
    for key, body in bodies.items():
        code = body["implementation"]["code"]
        expected = Path((text_partition if key == "partition" else text).__file__).read_bytes()
        assert sql(runtime, "SELECT source FROM code WHERE sha256=? AND artifact=?",
                   (code["sha256"], code["artifact_sha256"])) == [(expected,)]
        assert runtime.inspect(declarations[key]["ref"])["body"] == body
    assert occurrences(runtime) == 0
    return root, declarations, codes


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_text(runtime, node, value):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": value}})
    return runtime.inspect(node)["body"]["state_revision"]


def consumed(runtime, observation, value, node, revision, definition):
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    capture = observation["sources"][-1]["ref"]
    assert observation == {"value": tagged(value), "sources": [
        {"kind": "state", "ref": node, "revision": revision}, {"kind": "definition", **definition},
        {"kind": "capture", "ref": capture, "revision": digest, "sha256": digest, "encoding": "utf-8"}]}
    assert runtime.read({"kind": "capture", "capture": capture}) == {
        "value": tagged(value), "sources": [observation["sources"][-1]]}


def outputs(runtime, receipt):
    return {key: saved(runtime, receipt, key) for key in ("before", "match", "after", "found")}


@pytest.mark.parametrize("operation,expected,joined,absent_joined", [
    ("first", ("\ufeffname", "=", "value=tail\x00\r\ne\u0301\U0001f680", True),
     "\ufeffname|value=tail\x00\r\ne\u0301\U0001f680", "body|"),
    ("last", ("\ufeffname=value", "=", "tail\x00\r\ne\u0301\U0001f680", True),
     "\ufeffname=value|tail\x00\r\ne\u0301\U0001f680", "|body"),
])
def test_installed_wired_ports_gate_retained_revisions_reopen_and_replay(
        tmp_path, operation, expected, joined, absent_joined):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"sentinel\n")
    value = "\ufeffname=value=tail\x00\r\ne\u0301\U0001f680"
    with open_workspace(workspace) as runtime:
        root, defs, codes = publish_leaves(runtime, operation)
        sink_code = publish_source(runtime, root, "sink.py", b'''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {}
''')
        sink_def = put(runtime, {"ports": [port("run", "in", action=True), port("input", "in")],
            "defaults": {}, "state": EMPTY_STATE,
            "execution": {"behavior": "explicit", "effects": ["local_commit"]},
            "implementation": {"kind": "python", "code": sink_code}})
        parent = put(runtime, {"ports": [port("run", "in", action=True)], "defaults": {},
            "state": EMPTY_STATE, "execution": {"behavior": "explicit", "effects": ["local_commit"]},
            "implementation": {"kind": "composition", "children": [
                add("text", defs["text"], initial={"text": "draft"})["child"],
                add("separator", defs["text"], initial={"text": "="})["child"],
                add("partition", defs["partition"])["child"],
                add("join", defs["join"], {"separator": "|"})["child"],
                add("sink", sink_def, {"path": str(sink)})["child"]],
                "bindings": [change["binding"] for change in [
                    binding(("text", "value"), ("partition", "input")),
                    binding(("separator", "value"), ("partition", "separator")),
                    binding(("partition", "before"), ("join", "parts"), 0),
                    binding(("partition", "after"), ("join", "parts"), 1),
                    binding(("join", "value"), ("sink", "input"))]], "exposed": {},
                "actions": [{"edge": "allow", "source": {"child": "$entry", "port": "run"},
                    "target": {"child": "sink", "port": "run"},
                    "gate": {"source": {"child": "partition", "port": "found"}, "equals": True}}]}})
        node = edit(runtime, root, [add("parent", parent)])["refs"]["parent"]
        refs = runtime.inspect(node)["body"]["children"]
        revision = set_text(runtime, refs["text"], value)
        assert occurrences(runtime) == 0 and sink.read_bytes() == b"sentinel\n"
        before = snapshot(runtime)
        for key, item in result(*expected).items():
            assert runtime.evaluate({"node": refs["partition"], "port": key})["value"] == tagged(item)
        assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"] == tagged(joined)
        assert snapshot(runtime) == before
        original_request = request(runtime, refs["partition"], "retain-original")
        receipt = runtime.invoke(original_request)
        assert receipt["error"] is None and receipt["disposition"] == "accepted"
        original = outputs(runtime, receipt)
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["definition"] == defs["partition"]
        assert evidence["outputs"] == original
        assert {key: item["value"] for key, item in original.items()} == {
            key: tagged(item) for key, item in result(*expected).items()}
        consumed(runtime, evidence["inputs"]["input"], value, refs["text"], revision, defs["text"])
        consumed(runtime, evidence["inputs"]["separator"], "=", refs["separator"], "s0", defs["text"])
        expected_sources = evidence["inputs"]["input"]["sources"] + [
            evidence["inputs"]["separator"]["sources"][0],
            evidence["inputs"]["separator"]["sources"][-1], {"kind": "definition", **defs["partition"]}]
        assert all(item["sources"] == expected_sources for item in original.values())
        closure = runtime.inspect(evidence["closure"])["body"]
        assert closure["nodes"][refs["partition"]["object"]]["definition"]["implementation"]["code"] == {
            **codes["partition"], "entrypoint": "execute_" + operation}
        assert occurrences(runtime) == 1 and sink.read_bytes() == b"sentinel\n"
        changed = outputs(runtime, receipt)
        changed["before"]["value"]["value"] = "changed"
        changed["found"]["sources"].clear()
        assert outputs(runtime, receipt) == original
        allowed_request = request(runtime, node, "deliberate-effect")
        allowed = runtime.invoke(allowed_request)
        assert runtime.inspect(allowed["refs"]["execution"])["body"]["status"] == "succeeded"
        assert sink.read_bytes() == b"sentinel\n" + joined.encode("utf-8")
        assert occurrences(runtime) == 3
        slots = sql(runtime, "SELECT parent,edge,iteration,child FROM slots")
        assert len(slots) == 1 and slots[0][:3] == (allowed["refs"]["execution"]["object"], "allow", 0)
        later_revision = set_text(runtime, refs["text"], "body")
        before = snapshot(runtime)
        assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"] == tagged(absent_joined)
        assert runtime.evaluate({"node": refs["partition"], "port": "found"})["value"] == tagged(False)
        assert snapshot(runtime) == before
        later_request = request(runtime, refs["partition"], "retain-correction")
        later = runtime.invoke(later_request)
        latest = outputs(runtime, later)
        assert {key: item["value"] for key, item in latest.items()} == {
            key: tagged(item) for key, item in (
                result("body", "", "", False) if operation == "first" else result("", "", "body", False)).items()}
        assert {"kind": "state", "ref": refs["text"], "revision": later_revision} in latest["found"]["sources"]
        denied_request = request(runtime, node, "deliberate-absent")
        denied = runtime.invoke(denied_request)
        assert runtime.inspect(denied["refs"]["execution"])["body"]["status"] == "succeeded"
        assert occurrences(runtime) == 5
        assert sql(runtime, "SELECT parent,edge,iteration,child FROM slots") == slots
        assert outputs(runtime, receipt) == original
        assert sink.read_bytes() == b"sentinel\n" + joined.encode("utf-8")
        before = snapshot(runtime)
    with open_workspace(workspace) as runtime, retained_calls() as calls:
        assert outputs(runtime, receipt) == original
        assert outputs(runtime, later) == latest
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        stored = sql(runtime, "SELECT body FROM objects WHERE id=?", (receipt["refs"]["execution"]["object"],))
        assert json.loads(stored[0][0]) == evidence
        for original_command, original_receipt in ((original_request, receipt), (later_request, later),
                (allowed_request, allowed), (denied_request, denied)):
            assert runtime.invoke(original_command) == original_receipt
        assert calls == [] and snapshot(runtime) == before
        assert occurrences(runtime) == 5
        assert sink.read_bytes() == b"sentinel\n" + joined.encode("utf-8")


@pytest.mark.parametrize("operation", ["first", "last"])
def test_admitted_empty_separator_failure_survives_correction_and_reopen(tmp_path, operation):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, defs, _ = publish_leaves(runtime, operation)
        refs = edit(runtime, root, [add("text", defs["text"], initial={"text": "name=value"}),
            add("separator", defs["text"], initial={"text": ""}), add("partition", defs["partition"]),
            binding(("text", "value"), ("partition", "input")),
            binding(("separator", "value"), ("partition", "separator"))])["refs"]
        before = snapshot(runtime)
        preview = runtime.evaluate({"node": refs["partition"], "port": "before"})
        assert preview["error"]["code"] == "invalid_command"
        assert snapshot(runtime) == before and occurrences(runtime) == 0
        failed_request = request(runtime, refs["partition"], "empty-separator")
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"] == preview["error"]
        consumed(runtime, evidence["inputs"]["separator"], "", refs["separator"], "s0", defs["text"])
        revision = set_text(runtime, refs["separator"], "=")
        corrected_request = request(runtime, refs["partition"], "corrected-separator")
        corrected = runtime.invoke(corrected_request)
        output = outputs(runtime, corrected)
        assert {key: item["value"] for key, item in output.items()} == {
            key: tagged(item) for key, item in result("name", "=", "value", True).items()}
        assert {"kind": "state", "ref": refs["separator"], "revision": revision} in output["found"]["sources"]
        assert occurrences(runtime) == 2
    with open_workspace(workspace) as runtime, retained_calls() as calls:
        before = snapshot(runtime)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert all(item["error"]["code"] == "execution_unsuccessful" for item in outputs(runtime, failed).values())
        assert outputs(runtime, corrected) == output
        assert runtime.invoke(failed_request) == failed
        assert runtime.invoke(corrected_request) == corrected
        assert snapshot(runtime) == before and calls == []


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_publication_verifies_real_source_and_installed_artifact(tmp_path, field, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = publish_source(runtime, root, "text_partition.py", Path(text_partition.__file__).read_bytes())
        code[field] = "0" * 64
        receipt = runtime.invoke({"id": "bad-pin", "op": "definition.put", "args": {
            "body": partition_definition(code, "first")}})
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert occurrences(runtime) == 0
