"""Quoted records, retained source identity, real persistence and explicit capture."""

from contextlib import closing
from copy import deepcopy
import csv
import hashlib
import importlib
from pathlib import Path
import sqlite3

import pytest

from plaina.api import ApiError
import plaina.csv_nodes as csv_nodes
from plaina.csv_nodes import csv_definition, execute_decode, parse_csv
from plaina.definitions import text_definition
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from test_runtime import add, binding, command, definition, edit, page, port, put, saved, submit


def text(value):
    return {"kind": "text", "value": value}


def json_value(value):
    return {"kind": "json", "value": value}


@pytest.mark.parametrize("value,delimiter,expected", [
    ('a,"b,c","d""e"\r\n', ",", [["a", "b,c", 'd"e']]),
    ('a\t"b\tc"\t"d""e"\r\n', "\t", [["a", "b\tc", 'd"e']]),
    ('name,note\r\nAda,"line one\r\nline two"\r\n', ",",
     [["name", "note"], ["Ada", "line one\r\nline two"]]),
    ('"a\nb","c\rd","e\r\nf"\r\nx,y\nz\rw', ",",
     [["a\nb", "c\rd", "e\r\nf"], ["x", "y"], ["z"], ["w"]]),
    ('"a\nb"\t"c\rd"\t"e\r\nf"', "\t", [["a\nb", "c\rd", "e\r\nf"]]),
    ("\ufeffname,e\u0301,\U0001f680,\x00\r\n", ",", [["\ufeffname", "e\u0301", "\U0001f680", "\x00"]]),
    (' left ," right ",\tend\t', ",", [[" left ", " right ", "\tend\t"]]),
    ('"\ufeff\x00"\t e\u0301 \t\U0001f680', "\t", [["\ufeff\x00", " e\u0301 ", "\U0001f680"]]),
    ("", ",", []), ("", "\t", []),
    ("\n", ",", [[]]), ("\r", ",", [[]]), ("\r\n", "\t", [[]]),
    ('""', ",", [[""]]), (",", ",", [["", ""]]),
    ("a,\r\n", ",", [["a", ""]]), ("a\t\n", "\t", [["a", ""]]),
    ("a,b\na,b\n\nc\nd,e,f\n", ",", [["a", "b"], ["a", "b"], [], ["c"], ["d", "e", "f"]]),
    # csv.reader strict=True does not forbid quotes within an unquoted field.
    ('a"b,c', ",", [['a"b', "c"]]),
    (' "b",c', ",", [[' "b"', "c"]]),
])
def test_literal_rows(value, delimiter, expected):
    assert parse_csv(value, delimiter=delimiter) == expected


def test_quoted_delimiters_and_records_are_distinct_from_literal_splitting():
    value = 'a,"b,c"\n"line one\nline two",d'
    assert parse_csv(value) == [["a", "b,c"], ["line one\nline two", "d"]]
    assert value.split(",") == ['a', '"b', 'c"\n"line one\nline two"', 'd']
    assert value.split("\n") == ['a,"b,c"', '"line one', 'line two",d']


class StringSubclass(str):
    pass


@pytest.mark.parametrize("value", [None, True, 4, 1.5, b"a,b", bytearray(b"a"), [], {}, StringSubclass("a")])
def test_requires_builtin_text(value):
    with pytest.raises(ApiError) as failure:
        parse_csv(value)
    assert failure.value.error == {"code": "invalid_command",
        "message": "CSV requires text and a comma or tab delimiter", "refs": [], "evidence": []}


@pytest.mark.parametrize("delimiter", [None, True, 1, b",", [], {}, "", ";", "||", "\r", StringSubclass(",")])
def test_requires_exact_supported_delimiter(delimiter):
    with pytest.raises(ApiError) as failure:
        parse_csv("private", delimiter=delimiter)
    assert failure.value.error["code"] == "invalid_command"
    assert "private" not in str(failure.value)


@pytest.mark.parametrize("value", ['"private', 'ok,row\r\n"private', 'ok,row\n"private"x', '"private" ,x'])
def test_invalid_later_records_return_no_partial_rows_or_diagnostics(value):
    with pytest.raises(ApiError) as failure:
        parse_csv(value)
    assert failure.value.error == {"code": "invalid_command", "message": "CSV record syntax is invalid",
                                  "refs": [], "evidence": []}


@pytest.mark.parametrize("value", ["\ud800", "ok,\udfff", '"\ud800"'])
def test_invalid_unicode_uses_public_api_category(value):
    with pytest.raises(ApiError) as failure:
        parse_csv(value)
    assert failure.value.error["code"] == "invalid_utf8"
    assert failure.value.error["message"] == "CSV serialization rejected: invalid_utf8"


def test_exact_output_byte_limit_and_one_over():
    # Six JSON punctuation bytes surround a single string cell.
    assert parse_csv("x" * 65530) == [["x" * 65530]]
    assert parse_csv("\U0001f680" * 16382 + "xx") == [["\U0001f680" * 16382 + "xx"]]
    # NUL expands to six JSON bytes, though its input costs one UTF-8 byte.
    assert parse_csv("\x00" * 10921 + "xxxx") == [["\x00" * 10921 + "xxxx"]]
    for value in ("x" * 65531, "\U0001f680" * 16382 + "xxx", "\x00" * 10921 + "xxxxx"):
        with pytest.raises(ApiError) as failure:
            parse_csv(value)
        assert failure.value.error["code"] == "size_limit"


def test_input_byte_limit_precedes_reader_and_counts_utf8(monkeypatch):
    real_reader = csv.reader
    calls = []

    def observed_reader(*args, **kwargs):
        calls.append(True)
        return real_reader(*args, **kwargs)

    monkeypatch.setattr(csv, "reader", observed_reader)
    for exact, over in [("x" * 65536, "x" * 65537),
                        ("\U0001f680" * 16384, "\U0001f680" * 16384 + "x")]:
        calls.clear()
        # At the input boundary the reader is reached; the larger JSON output
        # subsequently fails. One extra input byte is refused before any reading.
        with pytest.raises(ApiError, match="CSV serialization rejected: size_limit"):
            parse_csv(exact)
        assert calls == [True]
        with pytest.raises(ApiError, match="CSV serialization rejected: size_limit"):
            parse_csv(over)
        assert calls == [True]


def test_exact_row_and_cell_limits_and_stop_before_later_bad_record(monkeypatch):
    assert parse_csv("\n" * 1024) == [[] for _ in range(1024)]
    assert parse_csv("," * 16383) == [[""] * 16384]
    assert parse_csv(("," * 15 + "\n") * 1024) == [[""] * 16 for _ in range(1024)]
    real_reader = csv.reader
    yielded = []

    def observed_reader(*args, **kwargs):
        for row in real_reader(*args, **kwargs):
            yielded.append(len(row))
            yield row

    monkeypatch.setattr(csv, "reader", observed_reader)
    for value, expected_yields in [("\n" * 1025 + '"private', [0] * 1025),
                                   ("," * 16384 + '\n"private', [16385]),
                                   ("," * 16383 + '\nx\n"private', [16384, 1])]:
        yielded.clear()
        with pytest.raises(ApiError) as failure:
            parse_csv(value)
        assert failure.value.error["code"] == "size_limit"
        assert yielded == expected_yields


def test_results_inputs_declarations_and_global_csv_configuration_are_independent():
    field_limit, dialects = csv.field_size_limit(), csv.list_dialects()
    source = {"workspace": "unread", "object": "unread"}
    code = {"source": source, "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original_code = deepcopy(code)
    declaration = csv_definition(code)
    assert code == original_code
    assert declaration["implementation"]["code"] == {**code, "entrypoint": "execute_decode"}
    assert declaration["defaults"] == {}
    assert declaration["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert declaration["execution"] == {"behavior": "pure", "effects": []}
    assert [(p["id"], p["direction"], p["cardinality"], p["mode"]) for p in declaration["ports"]] == [
        ("input", "in", "one", "value"), ("delimiter", "in", "one", "value"),
        ("run", "in", "one", "action"), ("value", "out", "one", "value")]
    assert declaration["ports"][2]["type"] == {"type": "null"}
    select = library.node_definition(code, "select")
    assert declaration["ports"][-1]["type"] == select["ports"][0]["type"]
    clean = deepcopy(declaration)
    declaration["ports"][0]["type"]["properties"].clear()
    declaration["implementation"]["code"]["source"].clear()
    declaration["state"]["initial"]["changed"] = True
    assert csv_definition(code) == clean
    source["object"] = "caller edit"
    assert csv_definition(original_code) == clean
    inputs = {"input": {"value": text("a,b\na,b"), "sources": []},
              "delimiter": {"value": text(","), "sources": []}}
    untouched = deepcopy(inputs)
    result = execute_decode(None, inputs)
    assert result == {"value": json_value([["a", "b"], ["a", "b"]])}
    result["value"]["value"][0][0] = "edit"
    assert result["value"]["value"][1] == ["a", "b"]
    assert inputs == untouched
    assert execute_decode(None, inputs) == {"value": json_value([["a", "b"], ["a", "b"]])}
    assert csv.field_size_limit() == field_limit and csv.list_dialects() == dialects


@pytest.mark.parametrize("inputs", [None, [], {}, {"input": text("a")},
    {"input": {"value": json_value("a"), "sources": []}, "delimiter": {"value": text(","), "sources": []}}])
def test_direct_leaf_rejects_malformed_observations(inputs):
    with pytest.raises(ApiError) as failure:
        execute_decode(None, inputs)
    assert failure.value.error["code"] == "invalid_command"


def database_rows(runtime):
    """Independent complete canonical SQLite preimage, including receipts/code."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def executions(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


def captured_code(runtime, root, module_name):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "These checks require the candidate installed wheel"
    installed = Path(importlib.import_module(module_name).__file__).resolve()
    checkout = Path(__file__).resolve().parents[1] / "src" / "plaina" / installed.name
    assert installed != checkout.resolve()
    data = installed.read_bytes()
    assert data == checkout.read_bytes(), "Installed candidate differs from assigned source bytes"
    file = command(runtime, "file.reference", {"owner": root, "path": str(installed)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == text(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_text(runtime, node, value):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": value}})


def retained_text_source(runtime, observation, value):
    captures = [source for source in observation["sources"] if source["kind"] == "capture"]
    assert len(captures) == 1
    capture = captures[0]
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    assert capture == {"kind": "capture", "ref": capture["ref"], "revision": digest,
                       "sha256": digest, "encoding": "utf-8"}
    assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
        "value": text(value), "sources": [capture]}
    return capture


def composition(runtime, sink, value, delimiter):
    root = page(runtime)
    codes = {name: captured_code(runtime, root, "plaina." + name) for name in ("csv_nodes", "text", "node_library")}
    declarations = {"csv": put(runtime, csv_definition(codes["csv_nodes"])),
                    "text": put(runtime, text_definition(codes["text"]))}
    declarations.update({op: put(runtime, library.node_definition(codes["node_library"], op))
                         for op in ("select", "encode_json")})
    sink_definition = definition(runtime, runtime.sources, '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in"), port("value")],
        behavior="explicit", effects=["local_commit"])
    assert executions(runtime) == 0 and sink.read_bytes() == b"independent scratch preimage"
    refs = edit(runtime, root, [add("producer", declarations["text"], initial={"text": "draft"}),
        add("delimiter", declarations["text"], initial={"text": delimiter}),
        add("csv", declarations["csv"]), add("select", declarations["select"], {"path": json_value([1, 1])}),
        add("encode", declarations["encode_json"]), add("sink", sink_definition, {"sink": str(sink)})])["refs"]
    assert executions(runtime) == 0 and sink.read_bytes() == b"independent scratch preimage"
    edit(runtime, root, [binding(("producer", "value"), ("csv", "input")),
        binding(("delimiter", "value"), ("csv", "delimiter")), binding(("csv", "value"), ("select", "input")),
        binding(("select", "value"), ("encode", "input")), binding(("encode", "value"), ("sink", "input"))])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    assert executions(runtime) == 0 and sink.read_bytes() == b"independent scratch preimage"
    set_text(runtime, refs["producer"], value)
    assert executions(runtime) == 0 and sink.read_bytes() == b"independent scratch preimage"
    return refs, declarations, codes


def observe_csv_calls(monkeypatch, runtime):
    """Count genuine retained CSV delegation; keep loader and transformation real."""
    calls = []
    real_leaf = runtime._leaf

    def observed_leaf(code):
        function = real_leaf(code)
        if code["entrypoint"] != "execute_decode":
            return function

        def execute(context, inputs):
            calls.append(code["sha256"])
            return function(context, inputs)

        return execute

    monkeypatch.setattr(runtime, "_leaf", observed_leaf)
    return calls


@pytest.mark.parametrize("delimiter,value,rows,cell,encoded", [
    (",", 'name,note\r\nAda,"line one\r\nline two"\r\n',
     [["name", "note"], ["Ada", "line one\r\nline two"]], "line one\r\nline two", '"line one\\r\\nline two"'),
    ("\t", 'name\tnote\r\nLin\t"tab\tand ""quote""\nnext"\r\n',
     [["name", "note"], ["Lin", 'tab\tand "quote"\nnext']], 'tab\tand "quote"\nnext', '"tab\\tand \\"quote\\"\\nnext"'),
])
def test_real_composition_capture_revisions_reopen_and_replay(tmp_path, monkeypatch, delimiter, value, rows, cell, encoded):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"independent scratch preimage")
    with open_workspace(workspace) as runtime:
        refs, declarations, codes = composition(runtime, sink, value, delimiter)
        calls = observe_csv_calls(monkeypatch, runtime)
        before = database_rows(runtime)
        for _ in range(3):
            assert runtime.evaluate({"node": refs["csv"], "port": "value"})["value"] == json_value(rows)
            assert runtime.evaluate({"node": refs["select"], "port": "value"})["value"] == json_value(cell)
            assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == text(encoded)
        assert database_rows(runtime) == before
        assert executions(runtime) == 0 and sink.read_bytes() == b"independent scratch preimage"
        original_request = request(runtime, refs["csv"], "capture-original")
        receipt = runtime.invoke(original_request)
        assert receipt["error"] is None and receipt["disposition"] == "accepted"
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["error"] is None
        assert evidence["target"] == {"node": refs["csv"], "port": "run"}
        expected_sources = [
            {"kind": "state", "ref": refs["producer"], "revision": runtime.inspect(refs["producer"])["body"]["state_revision"]},
            {"kind": "definition", **declarations["text"]},
            retained_text_source(runtime, evidence["inputs"]["input"], value)]
        delimiter_sources = [{"kind": "state", "ref": refs["delimiter"], "revision": "s0"},
                             {"kind": "definition", **declarations["text"]},
                             retained_text_source(runtime, evidence["inputs"]["delimiter"], delimiter)]
        assert evidence["inputs"] == {"input": {"value": text(value), "sources": expected_sources},
                                     "delimiter": {"value": text(delimiter), "sources": delimiter_sources}}
        original = saved(runtime, receipt)
        # Persisted input maps use canonical key order: delimiter, then input.
        assert original == {"value": json_value(rows), "sources": delimiter_sources + [expected_sources[0], expected_sources[2]] + [
            {"kind": "definition", **declarations["csv"]}]}
        assert evidence["definition"] == declarations["csv"]
        assert runtime.inspect(declarations["csv"]["ref"])["body"]["implementation"]["code"] == {
            **codes["csv_nodes"], "entrypoint": "execute_decode"}
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            retained = db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                                  (codes["csv_nodes"]["sha256"], codes["csv_nodes"]["artifact_sha256"])).fetchone()[0]
        assert retained == Path(csv_nodes.__file__).read_bytes()
        assert executions(runtime) == 1 and sink.read_bytes() == b"independent scratch preimage"
        # Mutating a returned observation cannot rewrite persisted evidence.
        mutated = saved(runtime, receipt)
        mutated["value"]["value"][0][0] = "caller mutation"
        assert saved(runtime, receipt) == original
        set_text(runtime, refs["producer"], "name" + delimiter + "note\r\nGrace" + delimiter + '"revised"\r\n')
        before = database_rows(runtime)
        assert runtime.evaluate({"node": refs["csv"], "port": "value"})["value"] == json_value([["name", "note"], ["Grace", "revised"]])
        assert database_rows(runtime) == before
        later = submit(runtime, refs["csv"], "capture-revised")
        later_output = saved(runtime, later)
        assert later_output["value"] == json_value([["name", "note"], ["Grace", "revised"]])
        later_execution = runtime.inspect(later["refs"]["execution"])["body"]
        assert later_execution["status"] == "succeeded"
        # Each deliberate submission retains its own text capture, even when
        # the delimiter bytes/state revision have stayed the same.
        later_delimiter_sources = delimiter_sources[:2] + [retained_text_source(
            runtime, later_execution["inputs"]["delimiter"], delimiter)]
        assert later_output["sources"][:3] == later_delimiter_sources
        assert later_output["sources"][3] == {"kind": "state", "ref": refs["producer"],
            "revision": runtime.inspect(refs["producer"])["body"]["state_revision"]}
        assert later_output["sources"][3] != expected_sources[0]
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        count = len(calls)
        before = database_rows(runtime)
        assert runtime.invoke(original_request) == receipt
        assert database_rows(runtime) == before and len(calls) == count
        assert executions(runtime) == 2 and sink.read_bytes() == b"independent scratch preimage"
    with open_workspace(workspace) as runtime:
        calls = observe_csv_calls(monkeypatch, runtime)
        before = database_rows(runtime)
        assert saved(runtime, receipt) == original
        assert saved(runtime, later) == later_output
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert runtime.invoke(original_request) == receipt
        assert calls == [] and database_rows(runtime) == before
        conflict = deepcopy(original_request)
        conflict["args"]["inputs"] = {"delimiter": text(",")}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert calls == [] and database_rows(runtime) == before
        assert executions(runtime) == 2 and sink.read_bytes() == b"independent scratch preimage"


@pytest.mark.parametrize("settings,inputs,error", [
    ({}, {}, "missing_port"), ({"input": text("a")}, {}, "missing_port"),
    ({"delimiter": text(",")}, {}, "missing_port"),
    ({"input": json_value("a"), "delimiter": text(",")}, {}, "invalid_result"),
    ({"input": text("a"), "delimiter": json_value(",")}, {}, "invalid_result"),
    ({}, {"input": json_value("a"), "delimiter": text(",")}, "invalid_command"),
    ({}, {"input": text("a"), "delimiter": json_value(",")}, "invalid_command"),
])
def test_real_pre_admission_refusals(tmp_path, monkeypatch, settings, inputs, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf = put(runtime, csv_definition(captured_code(runtime, root, "plaina.csv_nodes")))
        node = edit(runtime, root, [add("csv", leaf, settings)])["refs"]["csv"]
        calls = observe_csv_calls(monkeypatch, runtime)
        result = runtime.invoke(request(runtime, node, "refused", inputs))
        assert result["disposition"] == "rejected" and result["error"]["code"] == error
        assert result["refs"] == {} and calls == [] and executions(runtime) == 0


@pytest.mark.parametrize("value,delimiter,code,message", [
    ('ok,row\r\n"private', ",", "invalid_command", "CSV record syntax is invalid"),
    ("private,row", ";", "invalid_command", "CSV requires text and a comma or tab delimiter"),
    ("\x00" * 10922, ",", "size_limit", "CSV serialization rejected: size_limit"),
], ids=["unterminated", "delimiter", "output-overflow"])
def test_accepted_transformation_failure_correct_then_fresh_submit(tmp_path, monkeypatch, value, delimiter, code, message):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"independent scratch preimage")
    with open_workspace(workspace) as runtime:
        refs, _, _ = composition(runtime, sink, value, delimiter)
        calls = observe_csv_calls(monkeypatch, runtime)
        before = database_rows(runtime)
        preview = runtime.evaluate({"node": refs["csv"], "port": "value"})
        assert preview["error"]["code"] == code and preview["error"]["message"] == message
        assert database_rows(runtime) == before and executions(runtime) == 0
        failed_request = request(runtime, refs["csv"], "accepted-failed")
        failed = runtime.invoke(failed_request)
        assert failed["error"] is None and failed["disposition"] == "accepted"
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"] == {"code": code, "message": message, "refs": [], "evidence": []}
        assert evidence["inputs"]["input"]["value"] == text(value)
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert executions(runtime) == 1 and sink.read_bytes() == b"independent scratch preimage"
        set_text(runtime, refs["producer"], 'name,note\nAda,"corrected"\n')
        set_text(runtime, refs["delimiter"], ",")
        count = len(calls)
        before = database_rows(runtime)
        assert runtime.invoke(failed_request) == failed
        assert len(calls) == count and database_rows(runtime) == before
        recovered = submit(runtime, refs["csv"], "corrected-fresh-id")
        expected = json_value([["name", "note"], ["Ada", "corrected"]])
        assert saved(runtime, recovered)["value"] == expected
        assert runtime.inspect(recovered["refs"]["execution"])["body"]["status"] == "succeeded"
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
    with open_workspace(workspace) as runtime:
        before = database_rows(runtime)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, recovered)["value"] == expected
        assert runtime.invoke(failed_request) == failed
        assert database_rows(runtime) == before
        assert executions(runtime) == 2 and sink.read_bytes() == b"independent scratch preimage"


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_real_source_and_artifact_integrity_refusals(tmp_path, field, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = captured_code(runtime, root, "plaina.csv_nodes")
        code[field] = "0" * 64
        result = runtime.invoke({"id": "bad-source", "op": "definition.put", "args": {"body": csv_definition(code)}})
        assert result["disposition"] == "rejected" and result["error"]["code"] == error
        assert executions(runtime) == 0


def test_documented_capture_example(tmp_path, monkeypatch):
    document = Path(__file__).resolve().parents[1] / "docs" / "csv-nodes.md"
    example = document.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    monkeypatch.chdir(tmp_path)
    exec(compile(example, str(document), "exec"), {})
