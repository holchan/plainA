"""Literal table oracles and installed retained execution through real storage."""

from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import sqlite3

import pytest

from plaina.api import ApiError
from plaina.csv_nodes import csv_definition
from plaina.definitions import text_definition
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
import plaina.table_records as records_module
from plaina.table_records import execute_records, records_definition, records_from_table
from test_csv_nodes import (
    captured_code, database_rows, executions, json_value, request,
    set_text, text,
)
from test_runtime import add, binding, command, definition, edit, page, port, put, saved, submit


@pytest.mark.parametrize("rows,expected", [
    ([], []), ([[]], []), ([[], []], [{}]), ([[], [], []], [{}, {}]),
    ([["name", "note"]], []),
    ([["name", "note"], ["Ada", "line one\r\nline two"], ["Lin", ""]],
     [{"name": "Ada", "note": "line one\r\nline two"}, {"name": "Lin", "note": ""}]),
    ([["", "a.b", "a/b", "__proto__", "é", "e\u0301", " Name "],
      ["0", "01", "true", "null", "🚀\r\n", "\ufeff\x00", "  kept  "]],
     [{"": "0", "a.b": "01", "a/b": "true", "__proto__": "null",
       "é": "🚀\r\n", "e\u0301": "\ufeff\x00", " Name ": "  kept  "}]),
    ([["name"], ["Ada"], ["Ada"]], [{"name": "Ada"}, {"name": "Ada"}]),
    ([["name"], ['a,"b"\tc\r\nd']], [{"name": 'a,"b"\tc\r\nd'}]),
])
def test_literal_tables(rows, expected):
    original = deepcopy(rows)
    assert records_from_table(rows) == expected
    assert rows == original


class ListSubclass(list):
    pass


class StringSubclass(str):
    pass


@pytest.mark.parametrize("rows", [None, {}, (), "private", ListSubclass([]),
    [()], [ListSubclass(["private"])], [[StringSubclass("private")]],
    [["name"], [True]], [["name"], [None]], [["name"], [1]],
    [["name"], [b"private"]], [["name"], [{}]],
    [["name"], ["good"], ["private", False]],
    # Malformed later cells are validated even when a prior width is wrong.
    [["name"], [], [False]], [["x", "x"], [False, "private"]],
])
def test_rejects_all_non_builtin_text_cells_without_payloads(rows):
    with pytest.raises(ApiError) as failure:
        records_from_table(rows)
    assert failure.value.error == {"code": "invalid_command",
        "message": "Table requires built-in string row lists", "refs": [], "evidence": []}


def test_cycles_and_nested_detachment():
    cyclic = []
    cyclic.append(cyclic)
    for rows in (cyclic, [["name"], [cyclic]]):
        with pytest.raises(ApiError) as failure:
            records_from_table(rows)
        assert failure.value.error["code"] == "invalid_command"
    shared = ["Ada"]
    rows = [["name"], shared, shared]
    result = records_from_table(rows)
    result[0]["name"] = "edited"
    shared[0] = "caller"
    assert result == [{"name": "edited"}, {"name": "Ada"}]
    assert records_from_table(rows) == [{"name": "caller"}, {"name": "caller"}]


@pytest.mark.parametrize("rows", [[["private", "private"]], [["", ""]],
    [["x"], ["good"], []], [["x"], ["good"], ["private", "extra"]], [[], ["private"]]])
def test_duplicates_and_ragged_later_rows_fail_without_partial_records(rows):
    with pytest.raises(ApiError) as failure:
        records_from_table(rows)
    assert failure.value.error["code"] == "invalid_selection"
    assert "private" not in str(failure.value)


@pytest.mark.parametrize("rows", [[["\ud800"]], [["name"], ["good"], ["\udfff"]],
    [["name"], [], ["\ud800"]]])
def test_whole_table_unicode_is_validated_before_conversion(rows):
    with pytest.raises(ApiError) as failure:
        records_from_table(rows)
    assert failure.value.error == {"code": "invalid_utf8",
        "message": "Table serialization rejected: invalid_utf8", "refs": [], "evidence": []}


def test_exact_input_byte_limit_and_one_over():
    # Header-only: output is small, so only the complete input budget binds.
    for exact, over in [("x" * 65530, "x" * 65531),
                        ("🚀" * 16382 + "xx", "🚀" * 16382 + "xxx")]:
        assert len(encode_json([[exact]])) == 65536
        assert records_from_table([[exact]]) == []
        with pytest.raises(ApiError, match="Table serialization rejected: size_limit"):
            records_from_table([[over]])


def test_complete_tagged_output_byte_limit_and_one_over():
    # The tag and object consume 34 bytes; NULs and Unicode count as encoded.
    for exact in ("x" * 65502, "🚀" * 16375 + "xx", "\x00" * 10917):
        expected = [{"k": exact}]
        assert len(encode_json(json_value(expected))) == 65536
        assert records_from_table([["k"], [exact]]) == expected
        with pytest.raises(ApiError, match="Table serialization rejected: size_limit"):
            records_from_table([["k"], [exact + "x"]])


def test_repeated_header_keys_and_object_wrappers_count_toward_output():
    # Compact tagged output includes three repeated keys of 21829 bytes.
    # The input contains the long key only once.
    key = "x" * 21829
    rows = [[key], [""], [""], [""]]
    expected = [{key: ""}, {key: ""}, {key: ""}]
    assert len(encode_json(json_value(expected))) == 65536
    assert records_from_table(rows) == expected
    with pytest.raises(ApiError, match="Table serialization rejected: size_limit"):
        records_from_table([[key], [""], [""], ["x"]])


def test_row_and_cell_counts_are_inclusive_and_never_truncate(monkeypatch):
    assert records_from_table([[] for _ in range(1024)]) == [{}] * 1023
    with pytest.raises(ApiError, match="Table exceeds row or cell limit"):
        records_from_table([[] for _ in range(1025)])
    # At 16384 cells the input fits, but output key repetition exceeds bytes.
    # Observe the real public codec to distinguish this from count refusal.
    rows = [[str(i) for i in range(16)]] + [[""] * 16 for _ in range(1023)]
    real_encode = records_module.encode_json

    def observed_encode(value, *, limits):
        seen = (type(value), limits)
        calls.append(seen)
        return real_encode(value, limits=limits)

    calls = []
    monkeypatch.setattr(records_module, "encode_json", observed_encode)
    with pytest.raises(ApiError, match="Table serialization rejected: size_limit"):
        records_from_table(rows)
    assert calls == [(list, Limits(max_bytes=65536, max_depth=16, max_values=32768)),
                     (dict, Limits(max_bytes=65536, max_depth=16, max_values=32768))]
    calls.clear()
    rows[-1].append("")
    with pytest.raises(ApiError, match="Table exceeds row or cell limit"):
        records_from_table(rows)
    assert calls == []


def test_definition_ports_empty_state_and_code_detachment():
    code = {"source": {"workspace": "w", "object": "source"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    declaration = records_definition(code)
    schema = library.node_definition(code, "select")["ports"][0]["type"]
    assert declaration["ports"] == [
        {"id": "input", "direction": "in", "type": schema, "cardinality": "one", "mode": "value"},
        {"id": "run", "direction": "in", "type": {"type": "null"}, "cardinality": "one", "mode": "action"},
        {"id": "value", "direction": "out", "type": schema, "cardinality": "one", "mode": "value"}]
    assert declaration["defaults"] == {}
    assert declaration["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert declaration["execution"] == {"behavior": "pure", "effects": []}
    assert declaration["implementation"]["code"] == {**original, "entrypoint": "execute_records"}
    clean = deepcopy(declaration)
    code["source"]["object"] = "caller edit"
    declaration["implementation"]["code"]["source"].clear()
    declaration["ports"][0]["type"].clear()
    assert records_definition(original) == clean
    inputs = {"input": {"value": json_value([["name"], ["Ada"], ["Ada"]]), "sources": []}}
    result = execute_records(None, inputs)
    assert result == {"value": json_value([{"name": "Ada"}, {"name": "Ada"}])}
    result["value"]["value"][0]["name"] = "edit"
    assert result["value"]["value"][1] == {"name": "Ada"}
    assert inputs["input"]["value"]["value"] == [["name"], ["Ada"], ["Ada"]]


@pytest.mark.parametrize("inputs", [None, [], {}, {"input": json_value([])},
    {"input": {"value": text("private"), "sources": []}}])
def test_direct_leaf_requires_json_observation(inputs):
    with pytest.raises(ApiError) as failure:
        execute_records(None, inputs)
    assert failure.value.error["code"] == "invalid_command"


def composition(runtime, sink, value, delimiter=",", decoder="csv"):
    root = page(runtime)
    modules = ["table_records", "text", "node_library"]
    if decoder == "csv":
        modules.append("csv_nodes")
    codes = {name: captured_code(runtime, root, "plaina." + name) for name in modules}
    definitions = {"records": put(runtime, records_definition(codes["table_records"])),
                   "text": put(runtime, text_definition(codes["text"]))}
    definitions["decode"] = put(runtime, csv_definition(codes["csv_nodes"]) if decoder == "csv"
        else library.node_definition(codes["node_library"], "decode_json"))
    definitions.update({op: put(runtime, library.node_definition(codes["node_library"], op))
                        for op in ("select", "encode_json")})
    sink_definition = definition(runtime, runtime.sources, '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in"), port("source", "in"), port("value")],
        behavior="explicit", effects=["local_commit"])
    assert executions(runtime) == 0 and sink.read_bytes() == b"scratch preimage"
    refs = edit(runtime, root, [add("producer", definitions["text"], initial={"text": "draft"}),
        add("decode", definitions["decode"], {"delimiter": text(delimiter)} if decoder == "csv" else {}),
        add("records", definitions["records"]), add("select", definitions["select"], {"path": json_value([0, "note"])}),
        add("encode", definitions["encode_json"]), add("sink", sink_definition, {"sink": str(sink)})])["refs"]
    assert executions(runtime) == 0 and sink.read_bytes() == b"scratch preimage"
    edit(runtime, root, [binding(("producer", "value"), ("decode", "input")),
        binding(("decode", "value"), ("records", "input")), binding(("records", "value"), ("select", "input")),
        binding(("select", "value"), ("encode", "input")), binding(("encode", "value"), ("sink", "input")),
        binding(("producer", "value"), ("sink", "source"))])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    set_text(runtime, refs["producer"], value)
    assert executions(runtime) == 0 and sink.read_bytes() == b"scratch preimage"
    return refs, definitions, codes


def observe_records_calls(monkeypatch, runtime):
    calls, real_leaf = [], runtime._leaf

    def observed_leaf(code):
        function = real_leaf(code)
        if code["entrypoint"] != "execute_records":
            return function

        def execute(context, inputs):
            calls.append(code["sha256"])
            return function(context, inputs)

        return execute

    monkeypatch.setattr(runtime, "_leaf", observed_leaf)
    return calls


@pytest.mark.parametrize("decoder,delimiter,value,rows,expected,cell,encoded", [
    ("csv", ",", 'name,note\r\nAda,"🚀 line one\r\nline two"\r\nLin,\r\n',
     [["name", "note"], ["Ada", "🚀 line one\r\nline two"], ["Lin", ""]],
     [{"name": "Ada", "note": "🚀 line one\r\nline two"}, {"name": "Lin", "note": ""}],
     "🚀 line one\r\nline two", '"🚀 line one\\r\\nline two"'),
    ("csv", "\t", 'name\tnote\r\nAda\t"tab\tand ""quote""\nnext"\r\n',
     [["name", "note"], ["Ada", 'tab\tand "quote"\nnext']],
     [{"name": "Ada", "note": 'tab\tand "quote"\nnext'}],
     'tab\tand "quote"\nnext', '"tab\\tand \\"quote\\"\\nnext"'),
    ("json", ",", '[["name","note"],["Ada","literal,tab\\tand\\r\\n🚀"]]',
     [["name", "note"], ["Ada", "literal,tab\tand\r\n🚀"]],
     [{"name": "Ada", "note": "literal,tab\tand\r\n🚀"}],
     "literal,tab\tand\r\n🚀", '"literal,tab\\tand\\r\\n🚀"'),
])
def test_installed_composition_capture_revisions_reopen_and_replay(
        tmp_path, monkeypatch, decoder, delimiter, value, rows, expected, cell, encoded):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"scratch preimage")
    with open_workspace(workspace) as runtime:
        refs, definitions, codes = composition(runtime, sink, value, delimiter, decoder)
        calls = observe_records_calls(monkeypatch, runtime)
        before = database_rows(runtime)
        for _ in range(3):
            assert records_definition(codes["table_records"])["execution"] == {"behavior": "pure", "effects": []}
            assert runtime.evaluate({"node": refs["records"], "port": "value"})["value"] == json_value(expected)
            assert runtime.evaluate({"node": refs["select"], "port": "value"})["value"] == json_value(cell)
            assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == text(encoded)
        assert database_rows(runtime) == before
        assert executions(runtime) == 0 and sink.read_bytes() == b"scratch preimage"
        original_request = request(runtime, refs["records"], "original")
        receipt = runtime.invoke(original_request)
        assert receipt["error"] is None and receipt["disposition"] == "accepted"
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["error"] is None
        assert evidence["target"] == {"node": refs["records"], "port": "run"}
        assert evidence["definition"] == definitions["records"]
        sources = [{"kind": "state", "ref": refs["producer"],
                    "revision": runtime.inspect(refs["producer"])["body"]["state_revision"]},
                   {"kind": "definition", **definitions["text"]},
                   {"kind": "definition", **definitions["decode"]}]
        assert evidence["inputs"] == {"input": {"value": json_value(rows), "sources": sources}}
        original = saved(runtime, receipt)
        assert original == {"value": json_value(expected), "sources": sources + [
            {"kind": "definition", **definitions["records"]}]}
        assert evidence["outputs"] == {"value": original}
        # Actual code revisions for the new leaf and every unchanged consumer.
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            for module_name, code in codes.items():
                retained = db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                    (code["sha256"], code["artifact_sha256"])).fetchone()[0]
                installed = __import__("plaina." + module_name, fromlist=[module_name])
                assert retained == Path(installed.__file__).read_bytes()
        assert runtime.inspect(definitions["records"]["ref"])["body"]["implementation"]["code"] == {
            **codes["table_records"], "entrypoint": "execute_records"}
        changed = saved(runtime, receipt)
        changed["value"]["value"][0]["note"] = "caller mutation"
        assert saved(runtime, receipt) == original
        set_text(runtime, refs["producer"], '[["name","note"],["Grace","revised"]]' if decoder == "json"
                 else "name" + delimiter + "note\r\nGrace" + delimiter + "revised\r\n")
        before = database_rows(runtime)
        assert runtime.evaluate({"node": refs["records"], "port": "value"})["value"] == json_value(
            [{"name": "Grace", "note": "revised"}])
        assert database_rows(runtime) == before
        later = submit(runtime, refs["records"], "revised")
        later_output = saved(runtime, later)
        assert later_output["value"] == json_value([{"name": "Grace", "note": "revised"}])
        later_evidence = runtime.inspect(later["refs"]["execution"])["body"]
        later_sources = [
            {"kind": "state", "ref": refs["producer"],
             "revision": runtime.inspect(refs["producer"])["body"]["state_revision"]}, sources[1], sources[2]]
        assert later_sources[0] != sources[0]
        assert later_evidence["status"] == "succeeded"
        assert later_evidence["definition"] == definitions["records"]
        assert later_evidence["inputs"] == {"input": {"value": json_value(
            [["name", "note"], ["Grace", "revised"]]), "sources": later_sources}}
        assert later_output["sources"] == later_sources + [{"kind": "definition", **definitions["records"]}]
        count, before = len(calls), database_rows(runtime)
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert runtime.invoke(original_request) == receipt
        assert len(calls) == count and database_rows(runtime) == before
        assert executions(runtime) == 2 and sink.read_bytes() == b"scratch preimage"
    with open_workspace(workspace) as runtime:
        calls = observe_records_calls(monkeypatch, runtime)
        before = database_rows(runtime)
        assert saved(runtime, receipt) == original and saved(runtime, later) == later_output
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert runtime.invoke(original_request) == receipt
        conflict = deepcopy(original_request)
        conflict["args"]["inputs"] = {"input": json_value([])}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert calls == [] and database_rows(runtime) == before
        assert executions(runtime) == 2 and sink.read_bytes() == b"scratch preimage"


@pytest.mark.parametrize("settings,inputs,error", [({}, {}, "missing_port"),
    ({"input": text("private")}, {}, "invalid_result"),
    ({}, {"input": text("private")}, "invalid_command")])
def test_missing_and_wrong_tags_are_refused_before_admission(tmp_path, monkeypatch, settings, inputs, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        declaration = put(runtime, records_definition(captured_code(runtime, root, "plaina.table_records")))
        node = edit(runtime, root, [add("records", declaration, settings)])["refs"]["records"]
        calls = observe_records_calls(monkeypatch, runtime)
        before = database_rows(runtime)
        result = runtime.invoke(request(runtime, node, "refused", inputs))
        assert result["disposition"] == "rejected" and result["error"]["code"] == error
        assert result["refs"] == {} and calls == [] and executions(runtime) == 0
        after = database_rows(runtime)
        # Refusals persist exactly their own command and receipt, no work.
        for table in before:
            if table in ("commands", "receipts"):
                added = [row for row in after[table] if row not in before[table]]
                assert len(added) == 1 and added[0][0] == "refused"
                assert len(after[table]) == len(before[table]) + 1
            else:
                assert after[table] == before[table]


@pytest.mark.parametrize("rows,code,message", [
    ([["private", "private"]], "invalid_selection", "Table header names must be unique"),
    ([["name", "note"], ["Ada", "good"], ["private"]], "invalid_selection", "Table rows must match header width"),
    ([["name", "note"], ["Ada", "good"], ["private", False]], "invalid_command", "Table requires built-in string row lists"),
    ([["x" * 1000]] + [[""]] * 70, "size_limit", "Table serialization rejected: size_limit"),
])
def test_admissible_leaf_failure_correct_fresh_id_and_preserve_evidence(tmp_path, monkeypatch, rows, code, message):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"scratch preimage")
    with open_workspace(workspace) as runtime:
        refs, _, _ = composition(runtime, sink, json.dumps(rows, ensure_ascii=False), decoder="json")
        calls = observe_records_calls(monkeypatch, runtime)
        before = database_rows(runtime)
        preview = runtime.evaluate({"node": refs["records"], "port": "value"})
        assert preview["error"]["code"] == code and preview["error"]["message"] == message
        assert database_rows(runtime) == before and executions(runtime) == 0
        failed_request = request(runtime, refs["records"], "failed")
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"] == {"code": code, "message": message, "refs": [], "evidence": []}
        assert evidence["inputs"]["input"]["value"] == json_value(rows)
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        set_text(runtime, refs["producer"], '[["name","note"],["Ada","corrected"]]')
        before = database_rows(runtime)
        assert runtime.evaluate({"node": refs["records"], "port": "value"})["value"] == json_value(
            [{"name": "Ada", "note": "corrected"}])
        assert database_rows(runtime) == before
        count = len(calls)
        assert runtime.invoke(failed_request) == failed
        assert len(calls) == count and database_rows(runtime) == before
        corrected = submit(runtime, refs["records"], "corrected-fresh-id")
        output = saved(runtime, corrected)
        assert output["value"] == json_value([{"name": "Ada", "note": "corrected"}])
        assert runtime.inspect(corrected["refs"]["execution"])["body"]["status"] == "succeeded"
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
    with open_workspace(workspace) as runtime:
        calls = observe_records_calls(monkeypatch, runtime)
        before = database_rows(runtime)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, corrected) == output
        assert runtime.invoke(failed_request) == failed
        assert database_rows(runtime) == before and calls == []
        assert executions(runtime) == 2 and sink.read_bytes() == b"scratch preimage"


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_real_source_digest_and_artifact_refusal(tmp_path, field, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        code = captured_code(runtime, page(runtime), "plaina.table_records")
        code[field] = "0" * 64
        result = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": {"body": records_definition(code)}})
        assert result["disposition"] == "rejected" and result["error"]["code"] == error
        assert executions(runtime) == 0


def test_documented_examples(tmp_path, monkeypatch):
    document = Path(__file__).resolve().parents[1] / "docs" / "table-records.md"
    examples = document.read_text(encoding="utf-8").split("```python\n")[1:]
    assert len(examples) == 2
    monkeypatch.chdir(tmp_path)
    for example in examples:
        exec(compile(example.split("```", 1)[0], str(document), "exec"), {})
