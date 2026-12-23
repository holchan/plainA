"""Template composition through real source captures, Runtime and persistence."""

from contextlib import closing
import hashlib
import importlib
import json
from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from test_runtime import (add, binding, command, definition, edit, page, port, put,
                          saved, submit)


def retained_text_code(runtime, root):
    source = Path(importlib.import_module("plaina.text").__file__).resolve()
    data = source.read_bytes()
    file = command(runtime, "file.reference", {
        "owner": root, "path": str(source)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"]["value"].encode("utf-8") == data
    # Source-tree checks have no installed wheel identity; this is a declared pin,
    # not evidence that an installed artifact was exercised.
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64,
            "entrypoint": "plaina.text:template"}


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


def test_execution_count_closes_its_reader(tmp_path, monkeypatch):
    with open_workspace(tmp_path / "workspace") as runtime:
        with closing(sqlite3.connect(runtime.workspace.database)) as reader:
            with monkeypatch.context() as patch:
                patch.setattr(sqlite3, "connect", lambda database: reader)
                assert execution_count(runtime) == 0
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                reader.execute("SELECT 1")


def values_definition(runtime, schema):
    return definition(runtime, runtime.sources,
        'def execute(context, inputs): return {"value": inputs["input"]}',
        [port("input", "in", schema=schema), port("value", schema=schema)])


def template_graph(runtime, sink, settings, *, bind_inputs=False):
    assert isinstance(runtime.sources, FileStore)
    root = page(runtime)
    code = retained_text_code(runtime, root)
    body = text_definition(code, "template")
    template = put(runtime, body)
    text = put(runtime, text_definition(code))
    join = put(runtime, text_definition(code, "join"))
    output = definition(runtime, runtime.sources, '''
from pathlib import Path

def execute(context, inputs):
    settings = context.runtime.inspect(context.instance)["body"]["settings"]
    with Path(settings["sink"]).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in"), port("value")],
        behavior="explicit", effects=["local_commit"])
    assert execution_count(runtime) == 0
    assert not sink.exists()
    refs = edit(runtime, root, [
        add("template", template, settings), add("join", join, {"separator": "\r\n"}),
        add("suffix", text, initial={"text": "fin 東京"}),
        add("output", output, {"sink": str(sink)})])["refs"]
    assert execution_count(runtime) == 0
    assert not sink.exists()
    edit(runtime, root, [binding(("template", "value"), ("join", "parts"), 0),
        binding(("suffix", "value"), ("join", "parts"), 1),
        binding(("join", "value"), ("output", "input"))])
    graph = {"root": root, "refs": refs, "code": code, "text": text,
             "values_schema": body["ports"][1]["type"]}
    if bind_inputs:
        bind_template_inputs(runtime, graph, settings["pattern"]["value"], settings["values"]["value"])
    assert execution_count(runtime) == 0
    assert not sink.exists()
    return graph


def bind_template_inputs(runtime, graph, pattern, values):
    values_node = values_definition(runtime, graph["values_schema"])
    refs = edit(runtime, graph["root"], [
        add("pattern", graph["text"], initial={"text": pattern}),
        add("values", values_node, {"input": {"kind": "json", "value": values}}),
        binding(("pattern", "value"), ("template", "pattern")),
        binding(("values", "value"), ("template", "values"))])["refs"]
    graph["refs"].update(refs)


@pytest.mark.parametrize("bind_inputs", [False, True], ids=["settings", "ports"])
@pytest.mark.parametrize("pattern,values,expected", [
    ("café e\u0301 東京 🧭\r\n${name}\n", {"name": "北\r南\n"}, "café e\u0301 東京 🧭\r\n北\r南\n\n"),
    ("$name/${name}/$name", {"name": "é"}, "é/é/é"),
    ("a${empty}b", {"empty": ""}, "ab"),
    ("$$ $${name} ${name}", {"name": "$5"}, "$ ${name} $5"),
    ("${name}", {"name": "${another_name}", "another_name": "must stay literal"}, "${another_name}"),
    ("", {}, ""),
])
def test_template_ports_settings_and_explicit_sink_bytes(tmp_path, bind_inputs, pattern, values, expected):
    sink = tmp_path / "output.bin"
    with open_workspace(tmp_path / "workspace") as runtime:
        graph = template_graph(runtime, sink, {
            "pattern": {"kind": "text", "value": pattern},
            "values": {"kind": "json", "value": values}}, bind_inputs=bind_inputs)
        refs = graph["refs"]
        assert runtime.evaluate({"node": refs["template"], "port": "value"})["value"] == {
            "kind": "text", "value": expected}
        assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"] == {
            "kind": "text", "value": expected + "\r\nfin 東京"}
        assert execution_count(runtime) == 0
        assert not sink.exists()
        receipt = submit(runtime, refs["output"], "write-once")
        assert saved(runtime, receipt)["value"] == {"kind": "text", "value": expected + "\r\nfin 東京"}
        assert execution_count(runtime) == 1
        assert sink.read_bytes() == (expected + "\r\nfin 東京").encode("utf-8")


@pytest.mark.parametrize("settings,error_code", [
    ({"pattern": {"kind": "text", "value": "private-pattern ${missing}"},
      "values": {"kind": "json", "value": {"name": "private-value"}}}, "invalid_result"),
    ({"pattern": {"kind": "text", "value": "private-pattern $Name"},
      "values": {"kind": "json", "value": {"name": "private-value"}}}, "invalid_result"),
    *[({"pattern": {"kind": "text", "value": "private-pattern " + pattern},
        "values": {"kind": "json", "value": {}}}, "invalid_result")
      for pattern in ("${name", "$9", "$")],
    *[({"pattern": {"kind": "text", "value": "private-pattern"},
        "values": {"kind": "json", "value": {name: "private-value"}}}, "invalid_result")
      for name in ("bad-name", "9name", "café", "")],
    ({"pattern": {"kind": "text", "value": "private-pattern"}}, "missing_port"),
    ({"values": {"kind": "json", "value": {}}}, "missing_port"),
    ({}, "missing_port"),
    *[({"pattern": {"kind": "text", "value": "private-pattern"},
        "values": {"kind": "json", "value": {"unused": member}}}, "invalid_result")
      for member in (1, True, None, [], {})],
    ({"pattern": {"kind": "text", "value": "private-pattern"},
      "values": {"kind": "json", "value": ["private-value"]}}, "invalid_result"),
    ({"pattern": {"kind": "json", "value": "private-pattern"},
      "values": {"kind": "json", "value": {}}}, "invalid_result"),
    ({"pattern": {"kind": "text", "value": 7},
      "values": {"kind": "json", "value": {}}}, "invalid_command"),
    ({"pattern": {"kind": "text", "value": "private-pattern"},
      "values": {"kind": "json", "value": {}, "extra": "private-value"}}, "invalid_command"),
    ({"pattern": "private-pattern", "values": {"kind": "json", "value": {}}}, "invalid_command"),
])
def test_invalid_inputs_refuse_sink_and_recover_through_bindings(tmp_path, settings, error_code):
    sink = tmp_path / "output.bin"
    with open_workspace(tmp_path / "workspace") as runtime:
        graph = template_graph(runtime, sink, settings)
        refs = graph["refs"]
        for node in (refs["template"], refs["join"]):
            result = runtime.evaluate({"node": node, "port": "value"})
            assert set(result) == {"error"}
            assert result["error"]["code"] == error_code
            assert "private-" not in json.dumps(result)
        rejected = runtime.invoke({"id": "invalid-submit", "op": "execution.submit", "args": {
            "target": {"node": refs["output"], "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": runtime.inspect(refs["output"])["body"]["definition"]["revision"]}})
        assert rejected["disposition"] == "rejected"
        assert rejected["refs"] == {}
        assert rejected["error"]["code"] == error_code
        assert "private-" not in json.dumps(rejected)
        assert execution_count(runtime) == 0
        assert not sink.exists()

        # Ordinary bindings take precedence over the invalid/missing settings.
        bind_template_inputs(runtime, graph, "${name}", {"name": "recovered"})
        assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"]["value"] == "recovered\r\nfin 東京"
        assert execution_count(runtime) == 0
        assert not sink.exists()
        receipt = submit(runtime, refs["output"], "corrected-submit")
        assert saved(runtime, receipt)["value"]["value"] == "recovered\r\nfin 東京"
        assert execution_count(runtime) == 1
        assert sink.read_bytes() == "recovered\r\nfin 東京".encode("utf-8")


def test_original_output_sources_digest_rejection_and_reopen_replay(tmp_path):
    sink = tmp_path / "output.bin"
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        graph = template_graph(runtime, sink, {
            "pattern": {"kind": "text", "value": "first ${name}"},
            "values": {"kind": "json", "value": {"name": "北"}}}, bind_inputs=True)
        refs = graph["refs"]
        body = text_definition(graph["code"], "template")
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
            ("pattern", "in", "value", "one"), ("values", "in", "value", "one"), ("value", "out", "value", "one"),
            ("run", "in", "action", "one")]
        body["implementation"]["code"]["sha256"] = "0" * 64
        rejected = runtime.invoke({"id": "bad-digest", "op": "definition.put", "args": {"body": body}})
        assert rejected["disposition"] == "rejected"
        assert rejected["error"]["code"] == "integrity_error"
        assert execution_count(runtime) == 0
        assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"]["value"] == "first 北\r\nfin 東京"

        request = {"id": "original-submit", "op": "execution.submit", "args": {
            "target": {"node": refs["output"], "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": runtime.inspect(refs["output"])["body"]["definition"]["revision"]}}
        receipt = runtime.invoke(request)
        assert receipt["error"] is None
        original = saved(runtime, receipt)
        assert original["value"] == {"kind": "text", "value": "first 北\r\nfin 東京"}
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        consumed = execution["inputs"]["input"]
        assert consumed["value"] == original["value"]
        assert {"kind": "state", "ref": refs["pattern"], "revision": "s0"} in consumed["sources"]
        captures = [s for s in consumed["sources"] if s["kind"] == "capture"]
        assert captures
        for source in captures:
            assert source["sha256"] == hashlib.sha256("first 北\r\nfin 東京".encode("utf-8")).hexdigest()
            assert runtime.read({"kind": "capture", "capture": source["ref"]})["value"] == original["value"]
        command(runtime, "state.compare_set", {"instance": refs["pattern"], "expected_revision": "s0",
            "value": {"text": "changed ${name}\n"}})
        assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"]["value"] == "changed 北\n\r\nfin 東京"
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert execution_count(runtime) == 1
        assert sink.read_bytes() == "first 北\r\nfin 東京".encode("utf-8")

    with open_workspace(workspace) as runtime:
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"]["value"] == "changed 北\n\r\nfin 東京"
        assert runtime.invoke(request) == receipt
        assert execution_count(runtime) == 1
        assert sink.read_bytes() == "first 北\r\nfin 東京".encode("utf-8")
        for source in captures:
            assert runtime.read({"kind": "capture", "capture": source["ref"]})["value"] == original["value"]
