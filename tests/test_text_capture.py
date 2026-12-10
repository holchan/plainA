"""Explicit text capture through installed leaves, FileStore and real SQLite."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
from pathlib import Path
import sqlite3

import pytest

from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from test_runtime import (add, binding, command, definition, edit, page,
                          port, put, saved, submit)


def text_code(runtime, root):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Run these checks against an installed wheel"
    source = Path(importlib.import_module("plaina.text").__file__).resolve()
    data = source.read_bytes()
    file = command(runtime, "file.reference", {
        "owner": root, "path": str(source)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": data.decode("utf-8")}
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "plaina.text:text"}


def executions(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


def database_rows(runtime):
    """Compare every canonical table, including FileStore evidence and receipts."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def request(runtime, node, command_id, inputs=None):
    return {"id": command_id, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def state(runtime, node, value):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": value}})


def state_source(node, revision="s0"):
    return {"kind": "state", "ref": node, "revision": revision}


def definition_source(declaration):
    return {"kind": "definition", **declaration}


def assert_capture(runtime, observation, expected):
    captures = [s for s in observation["sources"] if s["kind"] == "capture"]
    assert len(captures) == 1
    capture = captures[0]
    digest = hashlib.sha256(expected["value"].encode("utf-8")).hexdigest()
    assert capture == {"kind": "capture", "ref": capture["ref"], "revision": digest,
                       "sha256": digest, "encoding": "utf-8"}
    assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
        "value": expected, "sources": captures}


@pytest.mark.parametrize("operation,parts,settings,expected", [
    ("text", ["café e\u0301 東京 🧭\x00\r\n\r\n"], {},
     {"kind": "text", "value": "café e\u0301 東京 🧭\x00\r\n\r\n"}),
    ("text", [""], {}, {"kind": "text", "value": ""}),
    ("join", [], {"separator": "|"}, {"kind": "text", "value": ""}),
    ("join", ["", "北\x00\r\n", "北\x00\r\n", ""], {"separator": "|"},
     {"kind": "text", "value": "|北\x00\r\n|北\x00\r\n|"}),
    ("template", [], {"pattern": {"kind": "text", "value": "$name/${name}/$name"},
                      "values": {"kind": "json", "value": {"name": "é\x00\r\n"}}},
     {"kind": "text", "value": "é\x00\r\n/é\x00\r\n/é\x00\r\n"}),
    ("template", [], {"pattern": {"kind": "text", "value": "a${empty}b"},
                      "values": {"kind": "json", "value": {"empty": ""}}},
     {"kind": "text", "value": "ab"}),
    ("template", [], {"pattern": {"kind": "text", "value": "$$ $${name} ${name}"},
                      "values": {"kind": "json", "value": {"name": "${other}", "other": "unused"}}},
     {"kind": "text", "value": "$ ${name} ${other}"}),
    ("template", [], {"pattern": {"kind": "text", "value": ""},
                      "values": {"kind": "json", "value": {}}},
     {"kind": "text", "value": ""}),
])
def test_direct_run_retains_exact_values_and_consumed_observations(tmp_path, operation, parts, settings, expected):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = text_code(runtime, root)
        leaf = put(runtime, text_definition(code, operation))
        text = put(runtime, text_definition(code))
        refs = edit(runtime, root, [add("leaf", leaf, settings,
            {"text": parts[0]} if operation == "text" else None),
            *[add(f"part{i}", text, initial={"text": value})
              for i, value in enumerate(parts) if operation == "join"]])["refs"]
        if operation == "join" and parts:
            # Insert edges backwards: declared order, not edit order, governs consumption.
            edit(runtime, root, [binding((f"part{i}", "value"), ("leaf", "parts"), i)
                                 for i in reversed(range(len(parts)))])
        for _ in range(3):
            assert runtime.evaluate({"node": refs["leaf"], "port": "value"})["value"] == expected
        assert executions(runtime) == 0
        receipt = submit(runtime, refs["leaf"], "retain-result")
        assert receipt["disposition"] == "accepted"
        result = saved(runtime, receipt)
        assert result["value"] == expected
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["parent"] is None
        assert executions(runtime) == 1
        if operation == "text":
            assert execution["inputs"] == {}
            assert result["sources"] == [state_source(refs["leaf"]), definition_source(leaf)]
        elif operation == "join":
            sources = []
            for i in range(len(parts)):
                sources.append(state_source(refs[f"part{i}"]))
                if i == 0:
                    sources.append(definition_source(text))
            assert execution["inputs"] == {"parts": {
                "value": {"kind": "json", "value": [{"kind": "text", "value": v} for v in parts]},
                "sources": sources}}
            assert result["sources"] == sources + [definition_source(leaf)]
        else:
            assert execution["inputs"]["pattern"]["value"] == settings["pattern"]
            assert execution["inputs"]["values"] == {"value": settings["values"], "sources": []}
            assert_capture(runtime, execution["inputs"]["pattern"], settings["pattern"])
            assert result["sources"] == execution["inputs"]["pattern"]["sources"] + [definition_source(leaf)]


def composed_graph(runtime, sink, replacement="北\x00"):
    root = page(runtime)
    code = text_code(runtime, root)
    text = put(runtime, text_definition(code))
    template = put(runtime, text_definition(code, "template"))
    join = put(runtime, text_definition(code, "join"))
    output = definition(runtime, runtime.sources, '''
from pathlib import Path

def execute(context, inputs):
    sink = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(sink).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in"), port("value")],
        behavior="explicit", effects=["local_commit"])
    assert executions(runtime) == 0 and not sink.exists()
    refs = edit(runtime, root, [
        add("pattern", text, initial={"text": "draft ${name}"}),
        add("template", template, {"values": {"kind": "json", "value": {"name": replacement}}}),
        add("suffix", text, initial={"text": "fin 東京"}),
        add("join", join, {"separator": "\r\n"}),
        add("sink", output, {"sink": str(sink)})])["refs"]
    assert executions(runtime) == 0 and not sink.exists()
    edit(runtime, root, [binding(("suffix", "value"), ("join", "parts"), 1),
        binding(("pattern", "value"), ("template", "pattern")),
        binding(("template", "value"), ("join", "parts"), 0),
        binding(("join", "value"), ("sink", "input"))])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    state(runtime, refs["pattern"], "Review: ${name}\r\n")
    assert executions(runtime) == 0 and not sink.exists()
    return refs, {"text": text, "template": template, "join": join}


def test_composition_capture_edit_reopen_replay_and_separately_authorized_sink(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    original_value = {"kind": "text", "value": "Review: 北\x00\r\n\r\nfin 東京"}
    later_value = {"kind": "text", "value": "Changed 北\x00\n\r\nfin 東京"}
    with open_workspace(workspace) as runtime:
        refs, declarations = composed_graph(runtime, sink)
        original_state_revision = runtime.inspect(refs["pattern"])["body"]["state_revision"]
        for _ in range(3):
            assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"] == original_value
        assert executions(runtime) == 0 and not sink.exists()
        original_request = request(runtime, refs["join"], "capture-original")
        receipt = runtime.invoke(original_request)
        assert receipt["error"] is None
        original = saved(runtime, receipt)
        assert original["value"] == original_value
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        consumed = execution["inputs"]["parts"]
        assert consumed == {"value": {"kind": "json", "value": [
            {"kind": "text", "value": "Review: 北\x00\r\n"},
            {"kind": "text", "value": "fin 東京"}]}, "sources": [
                state_source(refs["pattern"], original_state_revision), definition_source(declarations["text"]),
                definition_source(declarations["template"]), state_source(refs["suffix"])]}
        assert original["sources"] == consumed["sources"] + [definition_source(declarations["join"])]
        assert executions(runtime) == 1 and not sink.exists()
        # The original result stays readable even while a new current value exists.
        state(runtime, refs["pattern"], "Changed ${name}\n")
        later_state_revision = runtime.inspect(refs["pattern"])["body"]["state_revision"]
        assert later_state_revision != original_state_revision
        assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"] == later_value
        later = submit(runtime, refs["join"], "capture-later")
        assert saved(runtime, later)["value"] == later_value
        assert state_source(refs["pattern"], later_state_revision) in saved(runtime, later)["sources"]
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert executions(runtime) == 2 and not sink.exists()
        # A separate explicit authorization consumes the then-current value.
        sink_request = request(runtime, refs["sink"], "write-once")
        sink_receipt = runtime.invoke(sink_request)
        sink_result = saved(runtime, sink_receipt)
        assert sink_result["value"] == later_value
        assert_capture(runtime, sink_result, later_value)
        assert sink.read_bytes() == b"Changed \xe5\x8c\x97\x00\n\r\nfin \xe6\x9d\xb1\xe4\xba\xac"
        assert executions(runtime) == 3
        before = database_rows(runtime)
        assert runtime.invoke(original_request) == receipt
        assert runtime.invoke(sink_request) == sink_receipt
        assert database_rows(runtime) == before
    with open_workspace(workspace) as runtime:
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert saved(runtime, sink_receipt) == sink_result
        assert_capture(runtime, sink_result, later_value)
        before = database_rows(runtime)
        assert runtime.invoke(original_request) == receipt
        assert runtime.invoke(sink_request) == sink_receipt
        assert database_rows(runtime) == before
        assert executions(runtime) == 3
        assert sink.read_bytes() == b"Changed \xe5\x8c\x97\x00\n\r\nfin \xe6\x9d\xb1\xe4\xba\xac"
        conflict = deepcopy(original_request)
        conflict["args"]["target"]["node"] = refs["sink"]
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert database_rows(runtime) == before


@pytest.mark.parametrize("operation,expected,later_expected", [
    ("text", {"kind": "text", "value": "first ${name}\r\n"},
     {"kind": "text", "value": "later ${name}\n"}),
    ("template", {"kind": "text", "value": "first ${other}\r\n"},
     {"kind": "text", "value": "later ${other}\n"}),
])
def test_saved_state_definition_and_capture_evidence_survives_edit_adoption_and_reopen(
        tmp_path, operation, expected, later_expected):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        code = text_code(runtime, root)
        text = put(runtime, text_definition(code))
        template = put(runtime, text_definition(code, "template"))
        refs = edit(runtime, root, [add("source", text, initial={"text": "first ${name}\r\n"}),
            add("template", template, {"values": {"kind": "json", "value": {"name": "${other}"}}}),
            binding(("source", "value"), ("template", "pattern"))])["refs"]
        node = refs["source"] if operation == "text" else refs["template"]
        original_request = request(runtime, node, "original")
        receipt = runtime.invoke(original_request)
        assert receipt["error"] is None
        original = saved(runtime, receipt)
        assert original["value"] == expected
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded"
        assert state_source(refs["source"]) in original["sources"]
        assert definition_source(text) in original["sources"]
        if operation == "template":
            pattern = evidence["inputs"]["pattern"]
            assert pattern["value"] == {"kind": "text", "value": "first ${name}\r\n"}
            assert pattern["sources"][:2] == [state_source(refs["source"]), definition_source(text)]
            assert_capture(runtime, pattern, {"kind": "text", "value": "first ${name}\r\n"})
            assert evidence["inputs"]["values"] == {
                "value": {"kind": "json", "value": {"name": "${other}"}}, "sources": []}
            assert original["sources"] == pattern["sources"] + [definition_source(template)]
        original_definition = runtime.inspect(text["ref"])["body"]
        state(runtime, refs["source"], "later ${name}\n")
        new_body = text_definition(code)
        new_body["defaults"]["label"] = "revised source"
        edit(runtime, root, [{"kind": "adopt", "child": "source", "definition": put(runtime, new_body)}])
        assert runtime.evaluate({"node": node, "port": "value"})["value"] == later_expected
        later = submit(runtime, node, "later")
        assert saved(runtime, later)["value"] == later_expected
        assert state_source(refs["source"]) not in saved(runtime, later)["sources"]
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert runtime.inspect(text["ref"])["body"] == original_definition
    with open_workspace(workspace) as runtime:
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert runtime.inspect(text["ref"])["body"] == original_definition
        if operation == "template":
            assert_capture(runtime, pattern, {"kind": "text", "value": "first ${name}\r\n"})
        assert runtime.evaluate({"node": node, "port": "value"})["value"] == later_expected
        before = database_rows(runtime)
        assert runtime.invoke(original_request) == receipt
        assert database_rows(runtime) == before
        assert executions(runtime) == 2


def test_text_reads_state_at_consumption_after_admission(tmp_path, monkeypatch):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        text = put(runtime, text_definition(text_code(runtime, root)))
        node = edit(runtime, root, [add("text", text, initial={"text": "at acceptance"})])["refs"]["text"]
        publish = runtime._publish
        consumed_revisions = []

        def edit_after_running_publication(execution, changes):
            # Schedule the edit after the real SQLite status write, before the
            # real retained leaf runs. No persistence or execution is replaced.
            publish(execution, changes)
            if changes == {"status": "running"}:
                assert runtime.inspect(execution)["body"]["inputs"] == {}
                state(runtime, node, "at consumption\x00\r\n")
                consumed_revisions.append(runtime.inspect(node)["body"]["state_revision"])

        monkeypatch.setattr(runtime, "_publish", edit_after_running_publication)
        receipt = submit(runtime, node, "read-at-consumption")
        assert len(consumed_revisions) == 1 and consumed_revisions[0] != "s0"
        assert saved(runtime, receipt) == {
            "value": {"kind": "text", "value": "at consumption\x00\r\n"},
            "sources": [state_source(node, consumed_revisions[0]), definition_source(text)]}
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert executions(runtime) == 1


@pytest.mark.parametrize("settings,inputs,error", [
    ({}, {}, "missing_port"),
    ({"pattern": {"kind": "text", "value": "x"}}, {}, "missing_port"),
    ({"values": {"kind": "json", "value": {}}}, {}, "missing_port"),
    ({"pattern": {"kind": "json", "value": "x"},
      "values": {"kind": "json", "value": {}}}, {}, "invalid_result"),
    ({"pattern": {"kind": "text", "value": "x"},
      "values": {"kind": "text", "value": "x"}}, {}, "invalid_result"),
    ({}, {"pattern": {"kind": "json", "value": "x"},
          "values": {"kind": "json", "value": {}}}, "invalid_command"),
    ({}, {"pattern": {"kind": "text", "value": "x"},
          "values": {"kind": "text", "value": "x"}}, "invalid_command"),
])
def test_pre_admission_refusals_keep_no_occurrence(tmp_path, settings, inputs, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf = put(runtime, text_definition(text_code(runtime, root), "template"))
        node = edit(runtime, root, [add("template", leaf, settings)])["refs"]["template"]
        result = runtime.invoke(request(runtime, node, "invalid", inputs))
        assert result["disposition"] == "rejected"
        assert result["error"]["code"] == error
        assert result["refs"] == {}
        assert executions(runtime) == 0


def test_join_many_override_is_refused(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf = put(runtime, text_definition(text_code(runtime, root), "join"))
        node = edit(runtime, root, [add("join", leaf)])["refs"]["join"]
        result = runtime.invoke(request(runtime, node, "override", {
            "parts": {"kind": "json", "value": [{"kind": "text", "value": "x"}]}}))
        assert result["disposition"] == "rejected"
        assert result["error"]["code"] == "unsupported_operation"
        assert executions(runtime) == 0


@pytest.mark.parametrize("pattern", ["private ${missing}", "private ${name"])
def test_accepted_template_failure_is_sanitized_and_recoverable(tmp_path, pattern):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        code = text_code(runtime, root)
        text = put(runtime, text_definition(code))
        template = put(runtime, text_definition(code, "template"))
        refs = edit(runtime, root, [add("pattern", text, initial={"text": pattern}),
            add("template", template, {"values": {"kind": "json", "value": {"name": "private replacement"}}}),
            binding(("pattern", "value"), ("template", "pattern"))])["refs"]
        failed = submit(runtime, refs["template"], "accepted-but-failed")
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"] == {"code": "invalid_result", "message": "Template pattern or values are invalid",
                                     "refs": [], "evidence": []}
        assert evidence["inputs"]["pattern"]["value"] == {"kind": "text", "value": pattern}
        assert_capture(runtime, evidence["inputs"]["pattern"], {"kind": "text", "value": pattern})
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        state(runtime, refs["pattern"], "ok $$ ${name}")
        success = submit(runtime, refs["template"], "corrected")
        assert saved(runtime, success)["value"] == {"kind": "text", "value": "ok $ private replacement"}
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert executions(runtime) == 2
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, success)["value"] == {"kind": "text", "value": "ok $ private replacement"}


def test_output_budget_failure_has_no_partial_result_or_sink_effect(tmp_path):
    sink = tmp_path / "sink.bin"
    with open_workspace(tmp_path / "workspace") as runtime:
        refs, _ = composed_graph(runtime, sink, replacement="0123456789" * 100)
        # One small input is expanded enough to exceed the real output budget.
        state(runtime, refs["pattern"], "${name}" * 2000)
        failed = submit(runtime, refs["template"], "too-large")
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed"
        assert evidence["error"]["code"] == "size_limit"
        assert evidence["outputs"] is None
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert not sink.exists()
        state(runtime, refs["pattern"], "small")
        success = submit(runtime, refs["template"], "reduced-input")
        assert saved(runtime, success)["value"] == {"kind": "text", "value": "small"}
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert executions(runtime) == 2 and not sink.exists()


def legacy_definition(code, operation):
    """Literal pre-action contract, authored independently of the factory."""
    code = deepcopy(code)
    code["entrypoint"] = "plaina.text:" + operation
    result = {"ports": [port("value")], "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}}
    if operation == "text":
        result["state"] = {"schema": {"type": "object", "required": ["text"],
            "additionalProperties": False, "properties": {"text": {"type": "string"}}},
            "initial": {"text": ""}}
    elif operation == "join":
        result["ports"] = [port("parts", "in", many=True), port("value")]
        result["defaults"] = {"separator": ""}
    else:
        values_type = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
            "properties": {"kind": {"const": "json"}, "value": {
                "type": "object", "additionalProperties": {"type": "string"}}}}
        result["ports"] = [port("pattern", "in"), port("values", "in", schema=values_type), port("value")]
    return result


@pytest.mark.parametrize("operation", ["text", "join", "template"])
def test_legacy_definitions_reopen_unchanged_until_revision_checked_adoption(tmp_path, operation):
    workspace = tmp_path / "workspace"
    expected = {"kind": "text", "value": "legacy é\x00\r\n"}
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        code = text_code(runtime, root)
        legacy = legacy_definition(code, operation)
        fresh = text_definition(code, operation)
        assert fresh == {**legacy, "ports": legacy["ports"] + [port("run", "in", action=True)]}
        untouched_code = deepcopy(code)
        fresh["ports"][0]["type"].clear()
        fresh["implementation"]["code"]["source"].clear()
        fresh["state"]["initial"]["unrelated"] = True
        assert code == untouched_code
        assert text_definition(code, operation) == {**legacy,
            "ports": legacy["ports"] + [port("run", "in", action=True)]}
        old = put(runtime, legacy)
        old_text = put(runtime, legacy_definition(code, "text"))
        settings = {"pattern": expected, "values": {"kind": "json", "value": {}}} if operation == "template" else {}
        refs = edit(runtime, root, [add("leaf", old, settings,
            {"text": "initial"} if operation == "text" else None),
            add("source", old_text, initial={"text": "legacy é\x00\r\n"})])["refs"]
        if operation == "join":
            edit(runtime, root, [binding(("source", "value"), ("leaf", "parts"))])
        if operation == "text":
            state(runtime, refs["leaf"], "legacy é\x00\r\n")
        before = runtime.inspect(refs["leaf"])["body"]
        assert runtime.evaluate({"node": refs["leaf"], "port": "value"})["value"] == expected
        denied = runtime.invoke(request(runtime, refs["leaf"], "legacy-run"))
        assert denied["error"]["code"] == "missing_port"
        assert denied["disposition"] == "rejected" and executions(runtime) == 0
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(old["ref"])["body"] == legacy
        assert runtime.inspect(refs["leaf"])["body"] == before
        assert runtime.evaluate({"node": refs["leaf"], "port": "value"})["value"] == expected
        replacement = put(runtime, text_definition(code, operation))
        stale = runtime.invoke({"id": "stale-adoption", "op": "graph.edit", "args": {
            "composition": root, "expected_revision": "stale", "edits": [
                {"kind": "adopt", "child": "leaf", "definition": replacement}]}})
        assert stale["error"]["code"] == "conflict"
        assert runtime.inspect(refs["leaf"])["body"] == before
        edit(runtime, root, [{"kind": "adopt", "child": "leaf", "definition": replacement}])
        adopted = runtime.inspect(refs["leaf"])["body"]
        assert runtime.inspect(root)["body"]["children"]["leaf"] == refs["leaf"]
        assert (adopted["state"], adopted["state_revision"]) == (before["state"], before["state_revision"])
        captured = submit(runtime, refs["leaf"], "adopted-run")
        original = saved(runtime, captured)
        assert original["value"] == expected
        assert runtime.inspect(old["ref"])["body"] == legacy
        # Later adoption does not rewrite earlier declaration or execution evidence.
        newer = text_definition(code, operation)
        newer["defaults"]["label"] = "new revision"
        edit(runtime, root, [{"kind": "adopt", "child": "leaf", "definition": put(runtime, newer)}])
        assert saved(runtime, captured) == original
        assert runtime.inspect(old["ref"])["body"] == legacy
        assert executions(runtime) == 1


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_capture_digest_and_artifact_rejection_remain_visible(tmp_path, field, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = text_code(runtime, root)
        code[field] = "0" * 64
        rejected = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": {
            "body": text_definition(code)}})
        assert rejected["disposition"] == "rejected"
        assert rejected["error"]["code"] == error
        assert executions(runtime) == 0


def test_development_capture_example(tmp_path, monkeypatch):
    document = Path(__file__).resolve().parents[1] / "docs" / "development.md"
    example = document.read_text(encoding="utf-8").split("<!-- text-capture-example -->")[1].split("```python\n", 1)[1].split("```", 1)[0]
    monkeypatch.chdir(tmp_path)
    exec(compile(example, str(document), "exec"), {})
