"""Ordered export tables with literal wires and real installed retention."""

from contextlib import closing, contextmanager
from copy import deepcopy
import csv
import importlib
import io
import json
from pathlib import Path
import sqlite3
import sys

import pytest

from plaina.api import ApiError
import plaina.csv_encode as encoder
from plaina.definitions import text_definition
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits, SerializationError, encode_json
import plaina.table_records as tables
from test_csv_encode import (
    compact, database_rows, definition_source, json_value, module_code,
    occurrences, request, set_text, state_source, text_value,
)
from test_runtime import add, binding, definition, edit, page, port, put, saved


RECORDS = [{"name": "Ada", "note": "x,y", "extra": False},
           {"name": "Lin", "note": 'say "hi"', "extra": None}]
COLUMNS = ["note", "name"]
ROWS = [["note", "name"], ["x,y", "Ada"], ['say "hi"', "Lin"]]
DOCUMENT = '[{"name":"Ada","note":"x,y","extra":false},{"name":"Lin","note":"say \\"hi\\"","extra":null}]'


def rejects(code, records, columns):
    with pytest.raises(ApiError) as failure:
        tables.table_from_records(records, columns)
    assert failure.value.error["code"] == code
    assert "private" not in str(failure.value)
    assert failure.value.error["refs"] == failure.value.error["evidence"] == []


@pytest.mark.parametrize("records,columns,expected", [
    (RECORDS, COLUMNS, ROWS),
    ([], ["note", "name"], [["note", "name"]]),
    ([], [], [[]]), ([{}, {}], [], [[], [], []]),
    ([{"k": "same"}, {"k": "same"}], ["k"], [["k"], ["same"], ["same"]]),
    ([{"": "empty", "a.b": "dot", "a/b": "slash", "__proto__": "literal",
       "\u00e9": "\U0001f680\x00\r\n", "e\u0301": "distinct", " name ": " spaced "}],
     ["__proto__", "", "a/b", "a.b", "e\u0301", "\u00e9", " name "],
     [["__proto__", "", "a/b", "a.b", "e\u0301", "\u00e9", " name "],
      ["literal", "empty", "slash", "dot", "distinct", "\U0001f680\x00\r\n", " spaced "]]),
])
def test_literal_order_and_empty_tables(records, columns, expected):
    before = deepcopy((records, columns))
    actual = tables.table_from_records(records, columns)
    assert actual == expected and (records, columns) == before
    actual[0].append("caller edit")
    assert (records, columns) == before


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


@pytest.mark.parametrize("records,columns", [
    (None, []), ({}, []), ((), []), (ListSubclass(), []),
    ([], None), ([], ()), ([], ListSubclass()),
    ([DictSubclass(k="private")], ["k"]), ([[]], []),
    ([], [StringSubclass("private")]), ([], [1]),
    ([{"k": "ok", "u": StringSubclass("private")}], ["k"]),
    ([{"k": "ok", "u": IntSubclass(1)}], ["k"]),
    ([{"k": "ok", "u": ListSubclass()}], ["k"]),
    ([{"k": "ok", "u": DictSubclass()}], ["k"]),
    ([{"k": "ok", 1: "private"}], ["k"]),
    ([{"k": "ok", "u": b"private"}], ["k"]),
    ([{"k": "ok", "u": float("nan")}], ["k"]),
    ([{"k": "ok"}, {"k": "private", "u": float("inf")}], ["k"]),
])
def test_rejects_malformed_complete_request(records, columns):
    rejects("invalid_command", records, columns)


@pytest.mark.parametrize("records,columns", [
    ([], ["k", "k"]), ([], ["", ""]),
    ([{"a": "ok", "b": "ok"}, {"a": "private"}], ["a", "b"]),
    ([{"k": "ok"}, {"k": False}], ["k"]),
    ([{"k": None}], ["k"]), ([{"k": 1}], ["k"]),
    ([{"k": []}], ["k"]), ([{"k": {}}], ["k"]),
])
def test_missing_duplicate_later_names_and_nontext_selection(records, columns):
    rejects("invalid_selection", records, columns)


@pytest.mark.parametrize("records,columns", [
    ([], ["\ud800"]), ([{"k": "\udfff"}], ["k"]),
    ([{"k": "ok", "u": {"\ud800": "private"}}], ["k"]),
    ([{"k": "ok"}, {"k": "private", "u": "\ud800"}], ["k"]),
    # Even an earlier selection failure cannot hide malformed omitted data.
    ([{}, {"u": "\ud800"}], ["k"]),
])
def test_validates_all_unicode_even_omitted_fields(records, columns):
    rejects("invalid_utf8", records, columns)


def test_cycles_repeated_references_and_omitted_valid_json():
    cyclic = {"k": "ok"}
    cyclic["u"] = cyclic
    rejects("invalid_command", [cyclic], ["k"])
    loop = []
    loop.append(loop)
    rejects("invalid_command", [{"k": "ok", "u": loop}], [])
    record = {"k": "ok", "u": [None, True, False, 1, 1.5, {"nested": []}]}
    rows = tables.table_from_records([record, record], ["k"])
    assert rows == [["k"], ["ok"], ["ok"]]
    rows[1][0] = "edited"
    assert rows[2] == ["ok"] and record["k"] == "ok"


def test_request_byte_boundary_counts_omitted_fields_and_columns_together():
    overhead = len(compact({"records": [{"u": ""}], "columns": []}))
    for unit, suffix in [("x", ""), ("\U0001f680", "a"), ("\x00", "a")]:
        available = 65536 - overhead
        width = len(compact(unit)) - 2
        cell = unit * (available // width) + suffix * (available % width)
        records = [{"u": cell}]
        assert len(compact({"records": records, "columns": []})) == 65536
        assert tables.table_from_records(records, []) == [[], []]
        rejects("size_limit", [{"u": cell + "a"}], [])


def test_complete_tagged_output_boundary_and_one_over():
    # For a header-only table, the tagged output is larger than the request.
    overhead = len(compact(json_value([[""]])))
    for unit in ("a", "\U0001f680", "\x00"):
        width = len(compact(unit)) - 2
        available = 65536 - overhead
        name = unit * (available // width) + "a" * (available % width)
        assert len(compact(json_value([[name]]))) == 65536
        assert len(compact({"records": [], "columns": [name + "a"]})) <= 65536
        assert tables.table_from_records([], [name]) == [[name]]
        rejects("size_limit", [], [name + "a"])


def test_inclusive_rows_columns_and_cells_with_tighter_serialization_bounds(monkeypatch):
    assert tables.table_from_records([{}] * 1023, []) == [[]] * 1024
    rejects("size_limit", [{}] * 1024, [])
    columns = [str(i) for i in range(1024)]
    assert tables.table_from_records([], columns) == [columns]
    rejects("size_limit", [], columns + ["later"])
    # 16384 cells fit the count but the complete request exceeds bytes. Observe
    # the real codec without replacing its validation or changing its budgets.
    columns = [str(i) for i in range(16)]
    records = [dict.fromkeys(columns, "")] * 1023
    calls, real_encode = [], tables.encode_json

    def observed(value, *, limits):
        calls.append(limits)
        return real_encode(value, limits=limits)

    monkeypatch.setattr(tables, "encode_json", observed)
    rejects("size_limit", records, columns)
    assert calls == [Limits(65536, 16, 32768)]
    calls.clear()
    # 145 rows including the header times 113 columns is exactly 16385 cells.
    over_columns = [str(i) for i in range(113)]
    rejects("size_limit", [dict.fromkeys(over_columns, "")] * 144, over_columns)
    assert calls == []


def test_depth_value_and_number_conversion_limits_in_unselected_data():
    # Combined request root, records list, record, and 13 nested lists = 16.
    nested = 0
    for _ in range(13):
        nested = [nested]
    assert tables.table_from_records([{"u": nested}], []) == [[], []]
    rejects("size_limit", [{"u": [nested]}], [])
    # Eight structural/key values plus 32760 leaves reach max_values exactly.
    # Byte limits are tighter here; neither boundary may silently truncate.
    for count in (32760, 32761):
        records = [{"u": [0] * count}]
        if count == 32760:
            encode_json({"records": records, "columns": []}, limits=Limits(100000, 16, 32768))
        else:
            with pytest.raises(SerializationError, match="value_limit"):
                encode_json({"records": records, "columns": []}, limits=Limits(100000, 16, 32768))
        rejects("size_limit", records, [])
    digits = sys.get_int_max_str_digits()
    assert digits > 0
    assert tables.table_from_records([{"u": 10 ** (digits - 1)}], []) == [[], []]
    rejects("size_limit", [{"u": 10 ** digits}], [])


def test_declaration_and_direct_abi_are_detached():
    code = {"source": {"workspace": "w", "object": "source"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = tables.table_definition(code)
    schema = library.node_definition(code, "decode_json")["ports"][-1]["type"]
    assert body["ports"] == [
        {"id": "input", "direction": "in", "type": schema, "cardinality": "one", "mode": "value"},
        {"id": "columns", "direction": "in", "type": schema, "cardinality": "one", "mode": "value"},
        {"id": "run", "direction": "in", "type": {"type": "null"}, "cardinality": "one", "mode": "action"},
        {"id": "value", "direction": "out", "type": schema, "cardinality": "one", "mode": "value"}]
    assert schema == encoder.csv_encode_definition(code)["ports"][0]["type"]
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {} and body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"] == {**original, "entrypoint": "execute_table"}
    expected = deepcopy(body)
    body["ports"][0]["type"].clear()
    body["implementation"]["code"]["source"].clear()
    assert tables.table_definition(code) == expected and code == original
    inputs = {"input": {"value": json_value(RECORDS), "sources": []},
              "columns": {"value": json_value(COLUMNS), "sources": []}}
    before = deepcopy(inputs)
    result = tables.execute_table(None, inputs)
    assert result == {"value": json_value(ROWS)}
    result["value"]["value"][0].clear()
    assert inputs == before


@pytest.mark.parametrize("inputs", [None, [], {}, {"input": json_value(RECORDS)},
    {"input": {"value": text_value("private"), "sources": []},
     "columns": {"value": json_value(COLUMNS), "sources": []}}])
def test_direct_abi_rejects_missing_or_wrong_observations(inputs):
    with pytest.raises(ApiError) as failure:
        tables.execute_table(None, inputs)
    assert failure.value.error["code"] == "invalid_command"


@contextmanager
def evaluations():
    """Count real retained calls, including upstream producers, without fakes."""
    calls, previous = [], sys.getprofile()

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_filename.startswith("capture:"):
            calls.append(frame.f_code.co_name)
        if previous:
            previous(frame, event, arg)

    sys.setprofile(profile)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def composition(runtime, sink, delimiter, document=DOCUMENT, columns='["note","name"]'):
    root = page(runtime)
    modules = {"table": tables, "csv": encoder, "data": library,
               "text": importlib.import_module("plaina.text")}
    # Independent installed/candidate comparison: no source-checkout imports.
    candidate = Path(__file__).resolve().parents[1] / "src" / "plaina"
    for module in modules.values():
        installed = Path(module.__file__).resolve()
        assert installed.parent != candidate
        assert installed.read_bytes() == (candidate / installed.name).read_bytes()
    codes = {key: module_code(runtime, root, module) for key, module in modules.items()}
    before = database_rows(runtime)
    bodies = {"text": text_definition(codes["text"]),
              "decode": library.node_definition(codes["data"], "decode_json"),
              "table": tables.table_definition(codes["table"]),
              "csv": encoder.csv_encode_definition(codes["csv"]),
              "utf8": library.node_definition(codes["data"], "encode_text")}
    assert database_rows(runtime) == before
    declarations = {key: put(runtime, body) for key, body in bodies.items()}
    declarations["sink"] = definition(runtime, runtime.sources, '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in"), port("source", "in"), port("value")],
        behavior="explicit", effects=["local_commit"])
    assert occurrences(runtime) == 0 and sink.read_bytes() == b"scratch preimage"
    refs = edit(runtime, root, [
        add("records", declarations["text"], initial={"text": "unsent records"}),
        add("columns", declarations["text"], initial={"text": "unsent columns"}),
        add("decode_records", declarations["decode"]), add("decode_columns", declarations["decode"]),
        add("table", declarations["table"]), add("csv", declarations["csv"], {"delimiter": text_value(delimiter)}),
        add("utf8", declarations["utf8"]), add("sink", declarations["sink"], {"sink": str(sink)})])["refs"]
    assert occurrences(runtime) == 0 and sink.read_bytes() == b"scratch preimage"
    edit(runtime, root, [binding(("records", "value"), ("decode_records", "input")),
        binding(("columns", "value"), ("decode_columns", "input")),
        binding(("decode_records", "value"), ("table", "input")),
        binding(("decode_columns", "value"), ("table", "columns")),
        binding(("table", "value"), ("csv", "input")),
        binding(("csv", "value"), ("utf8", "input")),
        binding(("csv", "value"), ("sink", "input")),
        binding(("records", "value"), ("sink", "source"))])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    set_text(runtime, refs["records"], document)
    set_text(runtime, refs["columns"], columns)
    assert occurrences(runtime) == 0 and sink.read_bytes() == b"scratch preimage"
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        for key, code in codes.items():
            assert db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                (code["sha256"], code["artifact_sha256"])).fetchall() == [(Path(modules[key].__file__).read_bytes(),)]
    return refs, declarations, codes


def consumed(runtime, refs, declarations, records, columns):
    return {"input": {"value": json_value(records), "sources": [
                state_source(refs["records"], runtime.inspect(refs["records"])["body"]["state_revision"]),
                definition_source(declarations["text"]), definition_source(declarations["decode"])]},
            "columns": {"value": json_value(columns), "sources": [
                state_source(refs["columns"], runtime.inspect(refs["columns"])["body"]["state_revision"]),
                definition_source(declarations["text"]), definition_source(declarations["decode"])]}}


@pytest.mark.parametrize("delimiter,wire,octets", [
    (",", 'note,name\r\n"x,y",Ada\r\n"say ""hi""",Lin\r\n',
     b'note,name\r\n"x,y",Ada\r\n"say ""hi""",Lin\r\n'),
    ("\t", 'note\tname\r\nx,y\tAda\r\n"say ""hi"""\tLin\r\n',
     b'note\tname\r\nx,y\tAda\r\n"say ""hi"""\tLin\r\n'),
])
def test_installed_capture_edit_reopen_and_replay(tmp_path, delimiter, wire, octets):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"scratch preimage")
    source_preimages = {Path(module.__file__): Path(module.__file__).read_bytes()
                       for module in (tables, encoder, library, importlib.import_module("plaina.text"))}
    with open_workspace(workspace) as runtime:
        refs, declarations, codes = composition(runtime, sink, delimiter)
        sources = consumed(runtime, refs, declarations, RECORDS, COLUMNS)
        before = database_rows(runtime)
        for _ in range(3):
            assert runtime.evaluate({"node": refs["table"], "port": "value"})["value"] == json_value(ROWS)
            assert runtime.evaluate({"node": refs["csv"], "port": "value"})["value"] == text_value(wire)
            assert runtime.evaluate({"node": refs["utf8"], "port": "value"})["value"] == json_value(list(octets))
        assert list(csv.reader(io.StringIO(wire, newline=""), delimiter=delimiter)) == ROWS
        assert database_rows(runtime) == before and occurrences(runtime) == 0
        original_request = request(runtime, refs["table"], "original")
        with evaluations() as calls:
            receipt = runtime.invoke(original_request)
        assert calls.count("execute_table") == 1
        assert "execute_encode" not in calls
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        output = saved(runtime, receipt)
        assert evidence["status"] == "succeeded" and evidence["outputs"] == {"value": output}
        assert evidence["inputs"] == sources and evidence["definition"] == declarations["table"]
        # Runtime retains first-seen ordered sources, deduplicating the shared
        # Text/Decode definitions while keeping both distinct producer states.
        assert output == {"value": json_value(ROWS), "sources": sources["columns"]["sources"] +
                          [sources["input"]["sources"][0], definition_source(declarations["table"])]}
        closure = runtime.inspect(evidence["closure"])["body"]
        captured = closure["nodes"][refs["table"]["object"]]
        assert captured["definition"]["implementation"]["code"] == {**codes["table"], "entrypoint": "execute_table"}
        assert occurrences(runtime) == 1 and sink.read_bytes() == b"scratch preimage"
        # Revise both ordinary producers through the public compare-and-set API.
        set_text(runtime, refs["records"], '[{"name":"Grace","note":"revised"}]')
        set_text(runtime, refs["columns"], '["name","note"]')
        later_sources = consumed(runtime, refs, declarations, [{"name": "Grace", "note": "revised"}], ["name", "note"])
        assert later_sources["input"]["sources"][0] != sources["input"]["sources"][0]
        assert later_sources["columns"]["sources"][0] != sources["columns"]["sources"][0]
        before = database_rows(runtime)
        assert runtime.evaluate({"node": refs["table"], "port": "value"})["value"] == json_value(
            [["name", "note"], ["Grace", "revised"]])
        assert database_rows(runtime) == before
        later = runtime.invoke(request(runtime, refs["table"], "later"))
        later_output = saved(runtime, later)
        assert later_output["value"] == json_value([["name", "note"], ["Grace", "revised"]])
        later_evidence = runtime.inspect(later["refs"]["execution"])["body"]
        assert later_evidence["status"] == "succeeded" and later_evidence["inputs"] == later_sources
        assert later_evidence["outputs"] == {"value": later_output}
        assert later_output["sources"] == later_sources["columns"]["sources"] + [
            later_sources["input"]["sources"][0], definition_source(declarations["table"])]
        before = database_rows(runtime)
    with open_workspace(workspace) as runtime:
        assert database_rows(runtime) == before
        with evaluations() as calls:
            for _ in range(3):
                assert saved(runtime, receipt) == output and saved(runtime, later) == later_output
                assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
                assert runtime.invoke(original_request) == receipt
            conflict = deepcopy(original_request)
            conflict["args"]["inputs"] = {"columns": json_value([])}
            assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert calls == [] and database_rows(runtime) == before
        changed = saved(runtime, receipt)
        changed["value"]["value"][0].clear()
        assert saved(runtime, receipt) == output
        assert occurrences(runtime) == 2 and sink.read_bytes() == b"scratch preimage"
        assert {path: path.read_bytes() for path in source_preimages} == source_preimages


@pytest.mark.parametrize("document,columns,rows,wire,octets", [
    ('[{"k":"a\\r\\nb\\u0000\\ud83d\\ude80"}]', '["k"]', [["k"], ["a\r\nb\x00\U0001f680"]],
     'k\r\n"a\r\nb\x00\U0001f680"\r\n', b'k\r\n"a\r\nb\x00\xf0\x9f\x9a\x80"\r\n'),
    ('[]', '["note","name"]', [["note", "name"]], 'note,name\r\n', b'note,name\r\n'),
    ('[]', '[]', [[]], '\r\n', b'\r\n'),
    ('[{},{}]', '[]', [[], [], []], '\r\n\r\n\r\n', b'\r\n\r\n\r\n'),
])
def test_installed_special_cells_and_empty_wires(tmp_path, document, columns, rows, wire, octets):
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"scratch preimage")
    with open_workspace(tmp_path / "workspace") as runtime:
        refs, _, _ = composition(runtime, sink, ",", document, columns)
        before = database_rows(runtime)
        assert runtime.evaluate({"node": refs["table"], "port": "value"})["value"] == json_value(rows)
        assert runtime.evaluate({"node": refs["csv"], "port": "value"})["value"] == text_value(wire)
        assert runtime.evaluate({"node": refs["utf8"], "port": "value"})["value"] == json_value(list(octets))
        assert database_rows(runtime) == before and occurrences(runtime) == 0
        assert sink.read_bytes() == b"scratch preimage"


@pytest.mark.parametrize("settings,inputs,error", [
    ({}, {}, "missing_port"), ({"input": json_value([])}, {}, "missing_port"),
    ({"columns": json_value([])}, {}, "missing_port"),
    ({"input": text_value("private"), "columns": json_value([])}, {}, "invalid_result"),
    ({"input": json_value([]), "columns": text_value("private")}, {}, "invalid_result"),
    ({}, {"input": text_value("private"), "columns": json_value([])}, "invalid_command"),
    ({}, {"input": json_value([]), "columns": text_value("private")}, "invalid_command"),
    ({}, {"input": {"value": []}, "columns": json_value([])}, "invalid_command"),
])
def test_real_admission_refusals(tmp_path, settings, inputs, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        declaration = put(runtime, tables.table_definition(module_code(runtime, root, tables)))
        node = edit(runtime, root, [add("table", declaration, settings)])["refs"]["table"]
        before = database_rows(runtime)
        with evaluations() as calls:
            receipt = runtime.invoke(request(runtime, node, "refused", inputs))
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert receipt["refs"] == {} and calls == [] and occurrences(runtime) == 0
        after = database_rows(runtime)
        if inputs.get("input") == {"value": []}:
            # A malformed Value envelope fails command validation itself, before
            # there is an admissible command to journal. All tables stay exact.
            assert after == before
            return
        for table in before:
            if table in ("commands", "receipts"):
                added = [row for row in after[table] if row not in before[table]]
                assert len(added) == 1 and added[0][0] == "refused"
                assert len(after[table]) == len(before[table]) + 1
            else:
                assert after[table] == before[table]


@pytest.mark.parametrize("records,columns,error,message", [
    ([{"note": "ok", "name": "Ada"}, {"note": "private"}], COLUMNS,
     "invalid_selection", "Table selected fields must exist and contain strings"),
    (RECORDS, ["note", "name", "note"], "invalid_selection", "Table column names must be unique"),
    ([{"note": "ok", "name": "Ada"}, {"note": False, "name": "private"}], COLUMNS,
     "invalid_selection", "Table selected fields must exist and contain strings"),
    ({"private": "not records"}, COLUMNS, "invalid_command", "Table requires built-in records and column lists"),
    ([{"u": "a" * 65500}], ["u"], "size_limit", "Table serialization rejected: size_limit"),
])
def test_admissible_failures_correct_with_fresh_id_and_preserve_history(tmp_path, records, columns, error, message):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(b"scratch preimage")
    with open_workspace(workspace) as runtime:
        refs, declarations, _ = composition(runtime, sink, ",", json.dumps(records), json.dumps(columns))
        sources = consumed(runtime, refs, declarations, records, columns)
        before = database_rows(runtime)
        for _ in range(3):
            preview = runtime.evaluate({"node": refs["table"], "port": "value"})
            assert preview["error"]["code"] == error and preview["error"]["message"] == message
        assert database_rows(runtime) == before and occurrences(runtime) == 0
        failed_request = request(runtime, refs["table"], "failed")
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["inputs"] == sources
        assert evidence["error"] == {"code": error, "message": message, "refs": [], "evidence": []}
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        set_text(runtime, refs["records"], DOCUMENT)
        set_text(runtime, refs["columns"], '["note","name"]')
        before = database_rows(runtime)
        assert runtime.evaluate({"node": refs["table"], "port": "value"})["value"] == json_value(ROWS)
        assert database_rows(runtime) == before
        corrected = runtime.invoke(request(runtime, refs["table"], "corrected"))
        output = saved(runtime, corrected)
        assert output["value"] == json_value(ROWS)
        assert runtime.inspect(corrected["refs"]["execution"])["body"]["status"] == "succeeded"
        before = database_rows(runtime)
    with open_workspace(workspace) as runtime:
        assert database_rows(runtime) == before
        with evaluations() as calls:
            assert runtime.invoke(failed_request) == failed
            assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
            assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
            assert saved(runtime, corrected) == output
        assert database_rows(runtime) == before and calls == [] and occurrences(runtime) == 2
        assert sink.read_bytes() == b"scratch preimage"


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_real_digest_and_artifact_refusals(tmp_path, field, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        code = module_code(runtime, page(runtime), tables)
        code[field] = "0" * 64
        receipt = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": {
            "body": tables.table_definition(code)}})
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert occurrences(runtime) == 0
