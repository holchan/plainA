"""Literal pivot oracles and installed-source workflows over real files/SQLite."""

from contextlib import closing
from copy import deepcopy
from decimal import Decimal
import hashlib
import importlib
import json
from pathlib import Path
import sqlite3
import sys

import pytest

from plaina.api import ApiError, MAX_BYTES, MAX_DEPTH
from plaina.csv_encode import csv_encode_definition
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, SerializationError, encode_json
from plaina.sources import FileStore
from plaina.table_pivot import execute_pivot, pivot_definition, pivot_table
from plaina.table_records import records_definition
from test_runtime import add, binding, command, edit, page, port, put, saved


ROOT = Path(__file__).resolve().parents[1]
MESSAGE = "JSON table pivot rejected the request"
RECORDS = [{"name": "Ada", "quarter": "q2", "amount": "3"},
           {"name": "Lin", "quarter": "q1", "amount": "4"},
           {"name": "Ada", "quarter": "q1", "amount": "2"}]
TABLE = [["name", "q1", "q2"], ["Ada", "2", "3"], ["Lin", "4", "NA"]]
CSV = "name,q1,q2\r\nAda,2,3\r\nLin,4,NA\r\n"
PREIMAGE = b"independent scratch preimage"


def sample(**changes):
    return {"records": deepcopy(RECORDS), "row_key": "name", "column_key": "quarter",
            "value_key": "amount", "columns": ["q1", "q2"], "fill": "NA", **changes}


def tagged(value):
    return {"kind": "json", "value": value}


def text(value):
    return {"kind": "text", "value": value}


def wire(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def refused(request, code):
    original = repr(request)
    with pytest.raises(ApiError) as failure:
        pivot_table(request)
    assert failure.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}
    assert repr(request) == original


def test_literal_first_seen_rows_explicit_columns_and_absent_vs_empty():
    assert pivot_table(sample()) == TABLE
    assert pivot_table(sample(columns=["q2", "q1"])) == [
        ["name", "q2", "q1"], ["Ada", "3", "2"], ["Lin", "NA", "4"]]
    request = sample()
    request["records"][1]["amount"] = ""
    assert pivot_table(request) == [["name", "q1", "q2"], ["Ada", "2", "3"], ["Lin", "", "NA"]]
    assert pivot_table(sample(records=[])) == [["name", "q1", "q2"]]
    assert pivot_table(sample(records=[], columns=[])) == [["name"]]
    refused(sample(columns=[]), "invalid_selection")


def test_literal_empty_paths_unicode_and_detached_containers():
    request = sample(row_key="", column_key="a.b", value_key="a/b", columns=["", "é", "e\u0301"],
        records=[{"": "e\u0301", "a.b": "é", "a/b": "first", "unused": {"ok": [None, False, 1.0]}},
                 {"": "é", "a.b": "", "a/b": ""},
                 {"": "", "a.b": "e\u0301", "a/b": "last"}])
    # The header collision is deliberate here; an empty row_key may not also be a column.
    refused(request, "invalid_selection")
    request["row_key"] = "r/s"
    for record in request["records"]:
        record["r/s"] = record.pop("")
    original = deepcopy(request)
    expected = [["r/s", "", "é", "e\u0301"], ["e\u0301", "NA", "first", "NA"],
                ["é", "", "NA", "NA"], ["", "NA", "NA", "last"]]
    result = pivot_table(request)
    assert result == expected and request == original
    result[0].clear()
    result[1][1] = "caller edit"
    assert request == original and result[2] == expected[2]
    request["columns"].clear()
    request["records"][0].clear()
    assert result[3] == expected[3]
    assert pivot_table(sample(row_key="", records=[{"": "", "quarter": "q1", "amount": ""}])) == [
        ["", "q1", "q2"], ["", "", "NA"]]


def test_ambiguous_or_missing_cells_reject_the_whole_selection():
    for duplicate in ("3", "different"):
        refused(sample(records=RECORDS + [{"name": "Ada", "quarter": "q2", "amount": duplicate}]),
                "invalid_selection")
    refused(sample(columns=["q1", "q1"]), "invalid_selection")
    refused(sample(columns=["q1", "name"]), "invalid_selection")
    refused(sample(column_key="name"), "invalid_selection")
    refused(sample(value_key="quarter"), "invalid_selection")
    for field in ("name", "quarter", "amount"):
        request = sample()
        del request["records"][-1][field]
        refused(request, "invalid_selection")
        for value in (None, 42, [], {}):
            request = sample()
            request["records"][-1][field] = value
            refused(request, "invalid_selection")
    refused(sample(records=RECORDS + [{"name": "private", "quarter": "unknown", "amount": "private"}]),
            "invalid_selection")


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


@pytest.mark.parametrize("bad", [b"private", (), {1: "private"}, Decimal("1"),
    float("nan"), float("inf"), float("-inf"), StringSubclass("private"),
    IntSubclass(1), ListSubclass([]), DictSubclass(x=1)])
def test_complete_unused_later_data_is_strict_json_before_selection(bad):
    request = sample()
    request["records"][-1]["unused"] = bad
    refused(request, "invalid_command")
    # Even a duplicate earlier in the input cannot conceal invalid later JSON.
    request["records"].insert(1, deepcopy(request["records"][0]))
    refused(request, "invalid_command")


def test_strict_request_shape_containers_cycles_and_unicode():
    for bad in (None, [], (), DictSubclass(sample()), {**sample(), "extra": 0}):
        refused(bad, "invalid_command")
    for key in sample():
        request = sample()
        del request[key]
        refused(request, "invalid_command")
    for changes in ({"records": ()}, {"columns": ()}, {"records": ListSubclass([])},
                    {"records": [DictSubclass(RECORDS[0])]}, {"records": [None]},
                    {"fill": False}, {"columns": [None]}, {"row_key": StringSubclass("name")},
                    {"row_key": None}, {"column_key": []}, {"value_key": 42}):
        refused(sample(**changes), "invalid_command")
    cycle = []
    cycle.append(cycle)
    request = sample()
    request["records"][-1]["unused"] = cycle
    refused(request, "invalid_command")
    for changes in ({"fill": "\ud800"}, {"columns": ["\udfff"]}, {"row_key": "\ud800"}):
        refused(sample(**changes), "invalid_utf8")
    request = sample()
    request["records"][-1]["unused"] = {"\ud800": "private"}
    refused(request, "invalid_utf8")


def sparse(rows, columns):
    return sample(row_key="r", column_key="c", value_key="v", fill="",
                  columns=[str(i) for i in range(columns)],
                  records=[{"r": str(i), "c": "0", "v": ""} for i in range(rows)])


def test_exact_record_column_distinct_row_and_rectangle_limits():
    exact = sparse(1023, 2)
    exact["records"].append({"r": "0", "c": "1", "v": ""})
    result = pivot_table(exact)
    assert len(result) == 1024 and result[1] == ["0", "", ""]
    refused({**exact, "records": exact["records"] + [exact["records"][0]]}, "size_limit")
    refused(sparse(1024, 1), "size_limit")
    assert pivot_table(sparse(0, 256)) == [["r", *map(str, range(256))]]
    refused(sparse(0, 257), "size_limit")
    result = pivot_table(sparse(1023, 15))
    assert len(result) * len(result[0]) == 16384
    assert result[0] == ["r", *map(str, range(15))] and result[-1] == ["1022"] + [""] * 15
    # Exactly 16385 output cells; under the independent row/column/input bounds.
    request = sparse(112, 144)
    assert (112 + 1) * (144 + 1) == 16385 and len(wire(request)) < 65536
    refused(request, "size_limit")


@pytest.mark.parametrize("unit", ["x", "\x00", "🚀"])
def test_exact_complete_request_byte_limit_and_one_over(unit):
    request = sample(records=[])
    overhead = len(wire(request))
    cost = len(wire(unit)) - 2
    count, remainder = divmod(65536 - overhead, cost)
    request["fill"] = "NA" + unit * count + "x" * remainder
    assert len(wire(request)) == 65536
    assert pivot_table(request) == [["name", "q1", "q2"]]
    request["fill"] += "x"
    assert len(wire(request)) == 65537
    refused(request, "size_limit")


@pytest.mark.parametrize("unit", ["x", "\x00", "🚀"])
def test_exact_complete_tagged_result_byte_limit_and_one_over(unit):
    # Fill expansion, not the supplied request, governs this boundary.
    expected = [["r", "0", "1"], ["0", "", ""], ["1", "", ""]]
    cost = len(wire(unit)) - 2
    count, remainder = divmod((65536 - len(wire(tagged(expected)))) // 2, cost)
    fill = unit * count + "x" * remainder
    request = sparse(2, 2)
    request["fill"] = fill
    expected[1][2] = expected[2][2] = fill
    # Parity is adjusted with one supplied value, independently measured.
    padding = 65536 - len(wire(tagged(expected)))
    request["records"][0]["v"] = expected[1][1] = "x" * padding
    assert len(wire(request)) < 65536
    assert len(wire(tagged(expected))) == 65536
    assert pivot_table(request) == expected
    request["records"][0]["v"] += "x"
    expected[1][1] += "x"
    assert len(wire(tagged(expected))) == 65537
    refused(request, "size_limit")


def nested(depth):
    value = 0
    for _ in range(depth):
        value = [value]
    return value


def test_complete_request_depth_and_value_budgets():
    request = sparse(1, 1)
    request["records"][0]["unused"] = nested(13)
    assert pivot_table(request) == [["r", "0"], ["0", ""]]
    request["records"][0]["unused"] = nested(14)
    refused(request, "size_limit")
    request["records"][0]["unused"] = []

    def count(value):
        if type(value) is dict:
            return 1 + sum(1 + count(v) for v in value.values())
        if type(value) is list:
            return 1 + sum(map(count, value))
        return 1

    request["records"][0]["unused"] = [0] * (32768 - count(request))
    assert count(request) == 32768
    # At this many values, the request's required field names force the byte
    # budget to fail first. A wider byte-only oracle isolates the value bound.
    assert len(wire(request)) > 65536
    wider = Limits(max_bytes=len(wire(request)) + 2, max_depth=16, max_values=32768)
    assert encode_json(request, limits=wider) == wire(request)
    refused(request, "size_limit")
    request["records"][0]["unused"].append(0)
    assert count(request) == 32769
    with pytest.raises(SerializationError) as failure:
        encode_json(request, limits=wider)
    assert failure.value.code == "value_limit"
    refused(request, "size_limit")
    assert MAX_BYTES == 1048576 and MAX_DEPTH == 64


def test_detached_definition_exact_schemas_and_observation_contract():
    code = {"source": {"workspace": "example", "object": "source"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = pivot_definition(code)
    assert code == original
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_pivot"}
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
        ("input", "in", "value", "one"), ("run", "in", "action", "one"), ("value", "out", "value", "one")]
    assert body["ports"][1]["type"] == {"type": "null"}
    generic = node_definition(code, "decode_json")["ports"][-1]["type"]
    assert body["ports"][0]["type"] == body["ports"][2]["type"] == generic
    assert csv_encode_definition(code)["ports"][0]["type"] == generic
    assert records_definition(code)["ports"][0]["type"] == generic
    clean = deepcopy(body)
    body["ports"][0]["type"].clear()
    body["implementation"]["code"]["source"].clear()
    assert pivot_definition(code) == clean
    inputs = {"input": {"value": tagged(sample()), "sources": []}}
    before = deepcopy(inputs)
    output = execute_pivot(None, inputs)
    assert output == {"value": tagged(TABLE)}
    output["value"]["value"][0].clear()
    assert inputs == before


@pytest.mark.parametrize("inputs", [None, [], {}, {"input": tagged(sample())},
    {"input": {"value": text("private"), "sources": []}},
    {"input": {"value": tagged(sample()), "sources": [], "extra": 1}},
    {"input": {"value": tagged(sample()), "sources": [None]}},
    {"input": {"value": {"kind": "json", "value": sample(), "extra": 1}, "sources": []}},
    {"input": {"value": tagged(sample(fill=StringSubclass("private"))), "sources": []}}])
def test_direct_leaf_refuses_malformed_observations_without_payload(inputs):
    with pytest.raises(ApiError) as failure:
        execute_pivot(None, inputs)
    assert failure.value.error == {"code": "invalid_command", "message": MESSAGE, "refs": [], "evidence": []}


def database_rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: sorted(db.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                for (name,) in tables}


def occurrences(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM objects WHERE kind='execution'").fetchone()[0]


def capture_code(runtime, root, module_name):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Run against an isolated installed wheel"
    installed = Path(importlib.import_module(module_name).__file__).resolve()
    candidate = ROOT / "src" / "plaina" / installed.name
    assert installed != candidate.resolve()
    data = installed.read_bytes()
    assert data == candidate.read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(installed)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    digest = hashlib.sha256(data).hexdigest()
    assert runtime.read({"kind": "capture", "capture": capture}) == {
        "value": text(data.decode("utf-8")), "sources": [{"kind": "capture", "ref": capture,
            "revision": digest, "sha256": digest, "encoding": "utf-8"}]}
    return {"source": capture, "sha256": digest, "artifact_sha256": artifact, "entrypoint": "unused"}


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_text(runtime, node, value):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": value}})


@pytest.fixture
def evaluations():
    """Count real retained calls without replacing the loader or persistence."""
    calls = []
    monitoring = sys.monitoring
    monitoring.use_tool_id(5, "pivot-evidence")

    def observe(code, offset):
        if code.co_name == "execute_pivot":
            calls.append(code.co_filename)
        else:
            return monitoring.DISABLE

    monitoring.register_callback(5, monitoring.events.PY_START, observe)
    monitoring.set_events(5, monitoring.events.PY_START)
    try:
        yield calls
    finally:
        monitoring.set_events(5, 0)
        monitoring.register_callback(5, monitoring.events.PY_START, None)
        monitoring.free_tool_id(5)


def composition(runtime, sink, value):
    root = page(runtime)
    codes = {name: capture_code(runtime, root, "plaina." + name)
             for name in ("table_pivot", "csv_encode", "table_records", "node_library", "text")}
    definitions = {
        "text": put(runtime, text_definition(codes["text"])),
        "decode": put(runtime, node_definition(codes["node_library"], "decode_json")),
        "pivot": put(runtime, pivot_definition(codes["table_pivot"])),
        "csv": put(runtime, csv_encode_definition(codes["csv_encode"])),
        "records": put(runtime, records_definition(codes["table_records"])),
    }
    sink_source = '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]["value"]}
'''
    file = command(runtime, "file.create", {"owner": root, "relative_path": "sink.py",
        "content": sink_source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    sink_body = text_definition({"source": capture, "sha256": hashlib.sha256(sink_source.encode()).hexdigest(),
        "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute"})
    sink_body["implementation"]["code"]["entrypoint"] = "execute"
    sink_body["ports"] = [port("run", "in", action=True), port("input", "in"), port("value")]
    sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink_body["state"] = {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    definitions["sink"] = put(runtime, sink_body)
    assert occurrences(runtime) == 0 and sink.read_bytes() == PREIMAGE
    refs = edit(runtime, root, [add("producer", definitions["text"], initial={"text": "draft"}),
        add("delimiter", definitions["text"], initial={"text": ","}),
        *[add(name, definitions[name]) for name in ("decode", "pivot", "csv", "records")],
        add("sink", definitions["sink"], {"sink": str(sink)})])["refs"]
    assert occurrences(runtime) == 0 and sink.read_bytes() == PREIMAGE
    edges = [("producer", "decode", "input"), ("decode", "pivot", "input"),
             ("pivot", "csv", "input"), ("delimiter", "csv", "delimiter"),
             ("pivot", "records", "input"), ("csv", "sink", "input")]
    edit(runtime, root, [binding((source, "value"), (target, name)) for source, target, name in edges])
    graph = runtime.inspect(root)["body"]["graph"]
    assert graph["actions"] == []
    assert graph["bindings"] == [binding((source, "value"), (target, name))["binding"]
                                 for source, target, name in edges]
    assert occurrences(runtime) == 0 and sink.read_bytes() == PREIMAGE
    set_text(runtime, refs["producer"], json.dumps(value, ensure_ascii=False))
    assert occurrences(runtime) == 0 and sink.read_bytes() == PREIMAGE
    return refs, definitions, codes


def sources(runtime, refs, definitions):
    return [{"kind": "state", "ref": refs["producer"],
             "revision": runtime.inspect(refs["producer"])["body"]["state_revision"]},
            {"kind": "definition", **definitions["text"]},
            {"kind": "definition", **definitions["decode"]}]


def test_installed_composition_retains_revisions_edits_reopens_and_replays(tmp_path, evaluations):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(PREIMAGE)
    with open_workspace(workspace) as runtime:
        refs, definitions, codes = composition(runtime, sink, sample())
        assert evaluations == []
        before = database_rows(runtime)
        assert runtime.evaluate({"node": refs["pivot"], "port": "value"})["value"] == tagged(TABLE)
        assert runtime.evaluate({"node": refs["csv"], "port": "value"})["value"] == text(CSV)
        assert runtime.evaluate({"node": refs["records"], "port": "value"})["value"] == tagged([
            {"name": "Ada", "q1": "2", "q2": "3"}, {"name": "Lin", "q1": "4", "q2": "NA"}])
        assert database_rows(runtime) == before and len(evaluations) == 3
        assert occurrences(runtime) == 0 and sink.read_bytes() == PREIMAGE
        original_request = request(runtime, refs["pivot"], "original")
        receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        assert len(evaluations) == 4
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        consumed = sources(runtime, refs, definitions)
        assert evidence["status"] == "succeeded" and evidence["error"] is None
        assert evidence["inputs"] == {"input": {"value": tagged(sample()), "sources": consumed}}
        assert evidence["definition"] == definitions["pivot"]
        original = saved(runtime, receipt)
        assert original == {"value": tagged(TABLE), "sources": consumed + [
            {"kind": "definition", **definitions["pivot"]}]}
        assert evidence["outputs"] == {"value": original}
        assert runtime.inspect(definitions["pivot"]["ref"])["body"]["implementation"]["code"] == {
            **codes["table_pivot"], "entrypoint": "execute_pivot"}
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            retained = db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?", (
                codes["table_pivot"]["sha256"], codes["table_pivot"]["artifact_sha256"])).fetchone()[0]
        assert retained == (ROOT / "src/plaina/table_pivot.py").read_bytes()
        mutated = saved(runtime, receipt)
        mutated["value"]["value"][0].clear()
        assert saved(runtime, receipt) == original
        revised = sample(records=[{"name": "Grace", "quarter": "q2", "amount": 'line one, "quoted"\r\nline two'}])
        set_text(runtime, refs["producer"], json.dumps(revised))
        before = database_rows(runtime)
        revised_table = [["name", "q1", "q2"], ["Grace", "NA", 'line one, "quoted"\r\nline two']]
        assert runtime.evaluate({"node": refs["pivot"], "port": "value"})["value"] == tagged(revised_table)
        assert runtime.evaluate({"node": refs["csv"], "port": "value"})["value"] == text(
            'name,q1,q2\r\nGrace,NA,"line one, ""quoted""\r\nline two"\r\n')
        assert runtime.evaluate({"node": refs["records"], "port": "value"})["value"] == tagged([
            {"name": "Grace", "q1": "NA", "q2": 'line one, "quoted"\r\nline two'}])
        assert database_rows(runtime) == before
        later = runtime.invoke(request(runtime, refs["pivot"], "revised"))
        later_evidence = runtime.inspect(later["refs"]["execution"])["body"]
        later_sources = sources(runtime, refs, definitions)
        assert later_sources[0] != consumed[0] and later_sources[1:] == consumed[1:]
        assert later_evidence["status"] == "succeeded"
        assert later_evidence["inputs"] == {"input": {"value": tagged(revised), "sources": later_sources}}
        later_output = saved(runtime, later)
        assert later_output == {"value": tagged(revised_table), "sources": later_sources + [
            {"kind": "definition", **definitions["pivot"]}]}
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
    with open_workspace(workspace) as runtime:
        before, count = database_rows(runtime), len(evaluations)
        assert saved(runtime, receipt) == original and saved(runtime, later) == later_output
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert runtime.inspect(later["refs"]["execution"])["body"] == later_evidence
        assert runtime.invoke(original_request) == receipt
        conflict = deepcopy(original_request)
        conflict["args"]["inputs"] = {"input": tagged(sample(records=[]))}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert database_rows(runtime) == before and len(evaluations) == count
        assert occurrences(runtime) == 2 and sink.read_bytes() == PREIMAGE


@pytest.mark.parametrize("settings,inputs,code,registered", [
    ({}, {}, "missing_port", True), ({"input": text("private")}, {}, "invalid_result", True),
    ({}, {"input": text("private")}, "invalid_command", True),
    ({}, {"input": {"value": []}}, "invalid_command", False),
])
def test_real_admission_boundaries(tmp_path, evaluations, settings, inputs, code, registered):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf = put(runtime, pivot_definition(capture_code(runtime, root, "plaina.table_pivot")))
        node = edit(runtime, root, [add("pivot", leaf, settings)])["refs"]["pivot"]
        before = database_rows(runtime)
        refused_request = request(runtime, node, "refused", inputs)
        result = runtime.invoke(refused_request)
        assert result["disposition"] == "rejected" and result["error"]["code"] == code
        assert result["refs"] == {} and evaluations == [] and occurrences(runtime) == 0
        after = database_rows(runtime)
        assert {name for name in before if before[name] != after[name]} == (
            {"commands", "receipts"} if registered else set())
        assert runtime.invoke(refused_request) == result and database_rows(runtime) == after


@pytest.mark.parametrize("value,code", [
    (sample(records=RECORDS + [RECORDS[0]]), "invalid_selection"),
    (sample(columns=["q1"]), "invalid_selection"),
    (sample(fill="private" * 10000), "size_limit"),
    (sparse(112, 144), "size_limit"),
    ({**sparse(2, 2), "fill": "private" * 5000}, "size_limit"),
], ids=["duplicate-later-cell", "unknown-column", "request-budget", "rectangle-budget", "output-budget"])
def test_failure_correction_fresh_run_and_reopen(tmp_path, evaluations, value, code):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(PREIMAGE)
    with open_workspace(workspace) as runtime:
        refs, definitions, _ = composition(runtime, sink, value)
        before = database_rows(runtime)
        assert runtime.evaluate({"node": refs["pivot"], "port": "value"})["error"] == {
            "code": code, "message": MESSAGE, "refs": [], "evidence": []}
        assert database_rows(runtime) == before and occurrences(runtime) == 0
        failed_request = request(runtime, refs["pivot"], "failed")
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        consumed = sources(runtime, refs, definitions)
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"] == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}
        assert evidence["inputs"] == {"input": {"value": tagged(value), "sources": consumed}}
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        set_text(runtime, refs["producer"], json.dumps(sample()))
        before = database_rows(runtime)
        assert runtime.evaluate({"node": refs["pivot"], "port": "value"})["value"] == tagged(TABLE)
        assert database_rows(runtime) == before
        count = len(evaluations)
        assert runtime.invoke(failed_request) == failed
        assert len(evaluations) == count and database_rows(runtime) == before
        corrected = runtime.invoke(request(runtime, refs["pivot"], "corrected"))
        corrected_evidence = runtime.inspect(corrected["refs"]["execution"])["body"]
        assert corrected_evidence["status"] == "succeeded"
        corrected_sources = sources(runtime, refs, definitions)
        assert corrected_sources[0] != consumed[0]
        assert corrected_evidence["inputs"] == {"input": {"value": tagged(sample()), "sources": corrected_sources}}
        output = saved(runtime, corrected)
        assert output["value"] == tagged(TABLE)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
    with open_workspace(workspace) as runtime:
        before, count = database_rows(runtime), len(evaluations)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert runtime.inspect(corrected["refs"]["execution"])["body"] == corrected_evidence
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, corrected) == output
        assert runtime.invoke(failed_request) == failed
        assert database_rows(runtime) == before and len(evaluations) == count
        assert occurrences(runtime) == 2 and sink.read_bytes() == PREIMAGE


@pytest.mark.parametrize("field,code", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_publication_checks_actual_digest_and_installed_artifact(tmp_path, field, code):
    with open_workspace(tmp_path / "workspace") as runtime:
        captured = capture_code(runtime, page(runtime), "plaina.table_pivot")
        captured[field] = "0" * 64
        result = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": {
            "body": pivot_definition(captured)}})
        assert result["disposition"] == "rejected" and result["error"]["code"] == code
        assert occurrences(runtime) == 0


def test_documented_publication_and_recovery_example(tmp_path, monkeypatch):
    document = ROOT / "docs/table-pivot.md"
    examples = document.read_text(encoding="utf-8").split("```python\n")[1:]
    assert len(examples) == 1
    monkeypatch.chdir(tmp_path)
    exec(compile(examples[0].split("```", 1)[0], str(document), "exec"), {})
