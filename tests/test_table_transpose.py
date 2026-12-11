"""Literal table oracles and installed-source workflows over real SQLite/files."""

from contextlib import closing
from copy import deepcopy
from decimal import Decimal
import hashlib
import importlib
import json
import math
from pathlib import Path
import sqlite3
import sys

import pytest

from plaina.api import ApiError, MAX_BYTES, MAX_DEPTH
from plaina.csv_nodes import csv_definition
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, SerializationError, encode_json
from plaina.sources import FileStore
from plaina.table_transpose import execute_transpose, transpose_definition, transpose_rows
from test_runtime import add, binding, command, edit, page, port, put, saved


ROOT = Path(__file__).resolve().parents[1]
MESSAGE = "JSON table transpose rejected the request"
CSV = 'name,note\r\nAda,"line one\r\nline two"\r\nLin,""\r\n'
ROWS = [["name", "note"], ["Ada", "line one\r\nline two"], ["Lin", ""]]
COLUMNS = [["name", "Ada", "Lin"], ["note", "line one\r\nline two", ""]]
PREIMAGE = b"independent scratch preimage"


def tagged(value):
    return {"kind": "json", "value": value}


def text(value):
    return {"kind": "text", "value": value}


def refused(rows, code):
    with pytest.raises(ApiError) as failure:
        transpose_rows(rows)
    assert failure.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


@pytest.mark.parametrize("rows,expected", [
    (ROWS, COLUMNS),
    ([[1, 2], [3, 4]], [[1, 3], [2, 4]]),
    ([[1, 2, 3], [4, 5, 6]], [[1, 4], [2, 5], [3, 6]]),
    ([["a", "b", "c"]], [["a"], ["b"], ["c"]]),
    ([["a"], ["b"], ["c"]], [["a", "b", "c"]]),
    ([], []), ([[]], []), ([[], []], []), ([[None, False, ""]], [[None], [False], [""]]),
])
def test_complete_literal_columns(rows, expected):
    assert transpose_rows(rows) == expected


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


@pytest.mark.parametrize("rows", [
    None, False, 1, "private", {}, (), iter([]), ListSubclass([]),
    [()], [None], [ListSubclass([])], [[], ()],
    [["valid"], [float("nan")]], [[float("inf")]], [[float("-inf")]],
    [[Decimal("1")]], [[b"private"]], [[{1: "private"}]], [[{StringSubclass("x"): 1}]],
    [[StringSubclass("private")]], [[IntSubclass(1)]], [[FloatSubclass(1.0)]],
    [[DictSubclass(a=1)]], [[ListSubclass([])]],
    [[], [object()]],
])
def test_strict_containers_and_every_later_cell(rows):
    refused(rows, "invalid_command")


def test_cycles_reject_without_recursion_or_payload():
    row = []
    row.append(row)
    refused([row], "invalid_command")
    cell = {"private": []}
    cell["private"].append(cell)
    refused([[0], [cell]], "invalid_command")


@pytest.mark.parametrize("rows", [[[1, 2], [3, 4], [5]], [[1], [2, 3]], [[], [0]], [[0], []]])
def test_ragged_later_rows_return_no_partial_columns(rows):
    refused(rows, "invalid_selection")


@pytest.mark.parametrize("rows", [[["ok"], ["\ud800"]], [[{"\udfff": 0}]], [[], ["\ud800"]]])
def test_invalid_unicode_even_after_zero_width_row(rows):
    refused(rows, "invalid_utf8")


def test_aliases_and_complete_cells_are_detached():
    cell = {"nested": [None, False, {"keep": [1, -0.0]}]}
    rows = [[cell, cell], [cell, cell]]
    original = deepcopy(rows)
    result = transpose_rows(rows)
    result[0][0]["nested"][2]["keep"].append("edit")
    assert rows == original
    assert result[0][1] == original[0][0]
    assert result[1][0] == original[0][0]
    cell["nested"].clear()
    assert result[1][1] == original[0][0]


def test_exact_row_column_and_cell_counts_and_one_over():
    assert transpose_rows([[] for _ in range(1024)]) == []
    refused([[] for _ in range(1025)], "size_limit")
    assert transpose_rows([[0] * 1024]) == [[0] for _ in range(1024)]
    refused([[0] * 1025], "size_limit")
    assert transpose_rows([[0] * 1024 for _ in range(16)]) == [[0] * 16 for _ in range(1024)]
    # 16385 cells exactly, within both row and per-row column bounds.
    refused([[0] * 145 for _ in range(113)], "size_limit")
    refused([[0] * 1024 for _ in range(17)], "size_limit")


@pytest.mark.parametrize("unit", ["x", "\x00", "\U0001f680"])
def test_exact_complete_tagged_output_byte_limit_and_one_over(unit):
    # Independent standard-library wire measurement includes kind/value fields.
    overhead = len(json.dumps(tagged([[""]]), ensure_ascii=False, separators=(",", ":")).encode())
    cost = len(json.dumps(unit, ensure_ascii=False).encode()) - 2
    count, remainder = divmod(65536 - overhead, cost)
    exact = unit * count + "x" * remainder
    assert len(json.dumps(tagged([[exact]]), ensure_ascii=False, separators=(",", ":")).encode()) == 65536
    assert transpose_rows([[exact]]) == [[exact]]
    refused([[exact + "x"]], "size_limit")


def nested(value, depth):
    for _ in range(depth):
        value = [value]
    return value


def test_wide_output_container_overhead_is_bounded():
    overhead = len(json.dumps(tagged([[""]] + [[0]] * 1023), separators=(",", ":")).encode())
    exact = "x" * (65536 - overhead)
    assert transpose_rows([[exact] + [0] * 1023]) == [[exact]] + [[0]] * 1023
    refused([[exact + "x"] + [0] * 1023], "size_limit")


def test_input_codec_and_output_depth_and_value_budgets():
    limits = Limits(max_bytes=65536, max_depth=16, max_values=32768)
    assert transpose_rows([[nested(0, 13)]]) == [[nested(0, 13)]]
    # Fourteen cell containers fit the raw table but exceed tagged output depth.
    encode_json([[nested(0, 14)]], limits=limits)
    refused([[nested(0, 14)]], "size_limit")
    refused([[nested(0, 15)]], "size_limit")
    # Raw table: outer + row + cell container + 32765 zeros = 32768 values.
    exact = [[[0] * 32765]]
    assert len(encode_json(exact, limits=limits)) == 65535
    with pytest.raises(SerializationError) as failure:
        encode_json([[[0] * 32766]], limits=limits)
    assert failure.value.code == "value_limit"
    # Even the raw exact-value case exceeds the complete output byte budget.
    refused(exact, "size_limit")
    refused([[[0] * 32766]], "size_limit")
    assert len(encode_json([["x" * 65530]], limits=limits)) == 65536
    refused([["x" * 65530]], "size_limit")
    refused([["x" * 65531]], "size_limit")
    assert MAX_BYTES == 1048576 and MAX_DEPTH == 64


def test_definition_and_direct_observation_contracts_are_detached():
    code = {"source": {"workspace": "example", "object": "source"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = transpose_definition(code)
    assert code == original
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_transpose"}
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
        ("input", "in", "value", "one"), ("run", "in", "action", "one"), ("value", "out", "value", "one")]
    assert body["ports"][1]["type"] == {"type": "null"}
    generic = node_definition(code, "select")["ports"][0]["type"]
    assert body["ports"][0]["type"] == body["ports"][2]["type"] == generic
    assert csv_definition(code)["ports"][-1]["type"] == generic
    clean = deepcopy(body)
    body["ports"][0]["type"].clear()
    body["implementation"]["code"]["source"].clear()
    assert transpose_definition(code) == clean
    inputs = {"input": {"value": tagged(ROWS), "sources": []}}
    before = deepcopy(inputs)
    output = execute_transpose(None, inputs)
    assert output == {"value": tagged(COLUMNS)}
    output["value"]["value"][0].clear()
    assert inputs == before


@pytest.mark.parametrize("inputs", [None, [], {}, {"input": tagged([])},
    {"input": {"value": text("private"), "sources": []}},
    {"input": {"value": tagged([]), "sources": [], "extra": 1}},
    {"input": {"value": tagged([]), "sources": [None]}},
    {"input": {"value": tagged([[ListSubclass([])]]), "sources": []}}])
def test_direct_leaf_rejects_malformed_observations(inputs):
    with pytest.raises(ApiError) as failure:
        execute_transpose(None, inputs)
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
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == text(data.decode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def request(runtime, node, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def set_text(runtime, node, value):
    return command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": value}})


@pytest.fixture
def evaluations():
    """Observe real retained calls without replacing the loader or any boundary."""
    calls = []
    monitoring = sys.monitoring
    tool = 5
    monitoring.use_tool_id(tool, "transpose-evidence")

    def observe(code, offset):
        if code.co_name == "execute_transpose":
            calls.append(code.co_filename)
        else:
            return monitoring.DISABLE

    monitoring.register_callback(tool, monitoring.events.PY_START, observe)
    monitoring.set_events(tool, monitoring.events.PY_START)
    try:
        yield calls
    finally:
        monitoring.set_events(tool, 0)
        monitoring.register_callback(tool, monitoring.events.PY_START, None)
        monitoring.free_tool_id(tool)


def composition(runtime, sink, value=CSV, decoder="csv"):
    root = page(runtime)
    codes = {name: capture_code(runtime, root, "plaina." + name)
             for name in ("table_transpose", "csv_nodes", "node_library", "text")}
    definitions = {
        "text": put(runtime, text_definition(codes["text"])),
        "decode": put(runtime, csv_definition(codes["csv_nodes"]) if decoder == "csv" else
                      node_definition(codes["node_library"], "decode_json")),
        "transpose": put(runtime, transpose_definition(codes["table_transpose"])),
        "select": put(runtime, node_definition(codes["node_library"], "select")),
        "encode": put(runtime, node_definition(codes["node_library"], "encode_json")),
    }
    # A genuine effectful consumer of both original source and derived value.
    sink_source = '''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["source"]["value"]["value"].encode("utf-8"))
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]["value"]}
'''
    file = command(runtime, "file.create", {"owner": root, "relative_path": "sink.py",
        "content": sink_source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    sink_body = text_definition({"source": capture, "sha256": hashlib.sha256(sink_source.encode()).hexdigest(),
        "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute"})
    sink_body["implementation"]["code"]["entrypoint"] = "execute"
    sink_body["ports"] = [port("run", "in", action=True), port("source", "in"), port("input", "in"), port("value")]
    sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink_body["state"] = {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    definitions["sink"] = put(runtime, sink_body)
    assert occurrences(runtime) == 0 and sink.read_bytes() == PREIMAGE
    refs = edit(runtime, root, [add("producer", definitions["text"], initial={"text": "draft"}),
        add("decode", definitions["decode"], {"delimiter": text(",")} if decoder == "csv" else {}),
        add("transpose", definitions["transpose"]),
        add("select", definitions["select"], {"path": tagged([1, 1])}),
        add("encode", definitions["encode"]), add("sink", definitions["sink"], {"sink": str(sink)})])["refs"]
    assert occurrences(runtime) == 0 and sink.read_bytes() == PREIMAGE
    edit(runtime, root, [binding(("producer", "value"), ("decode", "input")),
        binding(("decode", "value"), ("transpose", "input")),
        binding(("transpose", "value"), ("select", "input")),
        binding(("select", "value"), ("encode", "input")),
        binding(("encode", "value"), ("sink", "input")),
        binding(("producer", "value"), ("sink", "source"))])
    assert runtime.inspect(root)["body"]["graph"]["actions"] == []
    assert occurrences(runtime) == 0 and sink.read_bytes() == PREIMAGE
    set_text(runtime, refs["producer"], value)
    assert occurrences(runtime) == 0 and sink.read_bytes() == PREIMAGE
    return refs, definitions, codes


def consumed_sources(runtime, refs, definitions, evidence, original):
    observation = evidence["inputs"]["input"]
    state = runtime.read({"kind": "state_current", "instance": refs["producer"]})
    assert state["value"] == tagged({"text": original})
    # Text -> Decode consumes a state revision and two immutable definitions.
    # Runtime captures direct text inputs only; this leaf consumes decoded JSON.
    # Independently resolve the consumed definitions' actual source revisions.
    for name, module in (("text", "text"), ("decode", "csv_nodes")):
        code = runtime.inspect(definitions[name]["ref"])["body"]["implementation"]["code"]
        captured = runtime.read({"kind": "capture", "capture": code["source"]})
        data = (ROOT / "src" / "plaina" / (module + ".py")).read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        assert captured == {"value": text(data.decode("utf-8")), "sources": [{
            "kind": "capture", "ref": code["source"], "revision": digest,
            "sha256": digest, "encoding": "utf-8"}]}
    return [
        {"kind": "state", "ref": refs["producer"],
         "revision": runtime.inspect(refs["producer"])["body"]["state_revision"]},
        {"kind": "definition", **definitions["text"]},
        {"kind": "definition", **definitions["decode"]},
    ]


def test_editable_csv_composition_capture_revise_reopen_replay(tmp_path, evaluations):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(PREIMAGE)
    with open_workspace(workspace) as runtime:
        refs, definitions, codes = composition(runtime, sink)
        assert evaluations == []
        before = database_rows(runtime)
        for _ in range(3):
            assert runtime.evaluate({"node": refs["transpose"], "port": "value"})["value"] == tagged(COLUMNS)
            assert runtime.evaluate({"node": refs["select"], "port": "value"})["value"] == tagged("line one\r\nline two")
            assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == text('"line one\\r\\nline two"')
        assert database_rows(runtime) == before
        assert len(evaluations) == 9
        assert occurrences(runtime) == 0 and sink.read_bytes() == PREIMAGE
        original_request = request(runtime, refs["transpose"], "original-table")
        receipt = runtime.invoke(original_request)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        assert len(evaluations) == 10
        evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert evidence["status"] == "succeeded" and evidence["error"] is None
        sources = consumed_sources(runtime, refs, definitions, evidence, CSV)
        assert evidence["inputs"] == {"input": {"value": tagged(ROWS), "sources": sources}}
        assert evidence["definition"] == definitions["transpose"]
        original = saved(runtime, receipt)
        assert original == {"value": tagged(COLUMNS), "sources": sources + [
            {"kind": "definition", **definitions["transpose"]}]}
        assert evidence["outputs"] == {"value": original}
        assert runtime.inspect(definitions["transpose"]["ref"])["body"]["implementation"]["code"] == {
            **codes["table_transpose"], "entrypoint": "execute_transpose"}
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            data = db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?", (
                codes["table_transpose"]["sha256"], codes["table_transpose"]["artifact_sha256"])).fetchone()[0]
        assert data == (ROOT / "src/plaina/table_transpose.py").read_bytes()
        assert occurrences(runtime) == 1 and sink.read_bytes() == PREIMAGE
        mutated = saved(runtime, receipt)
        mutated["value"]["value"][0].clear()
        assert saved(runtime, receipt) == original
        revised = 'name,note\r\nGrace,revised\r\n'
        set_text(runtime, refs["producer"], revised)
        before = database_rows(runtime)
        assert runtime.evaluate({"node": refs["transpose"], "port": "value"})["value"] == tagged([
            ["name", "Grace"], ["note", "revised"]])
        assert database_rows(runtime) == before
        later = runtime.invoke(request(runtime, refs["transpose"], "revised-table"))
        later_evidence = runtime.inspect(later["refs"]["execution"])["body"]
        assert later_evidence["status"] == "succeeded"
        later_sources = consumed_sources(runtime, refs, definitions, later_evidence, revised)
        assert later_sources[0] != sources[0] and later_sources[1:] == sources[1:]
        assert later_evidence["inputs"] == {"input": {"value": tagged([
            ["name", "note"], ["Grace", "revised"]]), "sources": later_sources}}
        later_output = saved(runtime, later)
        assert later_output == {"value": tagged([["name", "Grace"], ["note", "revised"]]),
            "sources": later_sources + [{"kind": "definition", **definitions["transpose"]}]}
        before, count = database_rows(runtime), len(evaluations)
        assert saved(runtime, receipt) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert runtime.invoke(original_request) == receipt
        assert database_rows(runtime) == before and len(evaluations) == count
    with open_workspace(workspace) as runtime:
        before, count = database_rows(runtime), len(evaluations)
        assert saved(runtime, receipt) == original
        assert saved(runtime, later) == later_output
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
        assert runtime.invoke(original_request) == receipt
        conflict = deepcopy(original_request)
        conflict["args"]["inputs"] = {"input": tagged([])}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert database_rows(runtime) == before and len(evaluations) == count
        assert occurrences(runtime) == 2 and sink.read_bytes() == PREIMAGE


def test_decoded_json_complete_nested_opaque_and_numeric_cells(tmp_path):
    document = '[[{"nested":[null,false,{"x":[0,1.0,-0.0]}]},null,false,0,1.0,-0.0],[[1,{"keep":[]}],{"workspace":"missing","object":"unread"},{"kind":"ref","value":{"workspace":"missing","object":"unread"}},true,"",{"value":[2]}]]'
    expected = [
        [{"nested": [None, False, {"x": [0, 1.0, -0.0]}]}, [1, {"keep": []}]],
        [None, {"workspace": "missing", "object": "unread"}],
        [False, {"kind": "ref", "value": {"workspace": "missing", "object": "unread"}}],
        [0, True], [1.0, ""], [-0.0, {"value": [2]}],
    ]
    sink = tmp_path / "sink.bin"
    sink.write_bytes(PREIMAGE)
    with open_workspace(tmp_path / "workspace") as runtime:
        refs, _, _ = composition(runtime, sink, document, "json")
        before = database_rows(runtime)
        result = runtime.evaluate({"node": refs["transpose"], "port": "value"})
        assert "error" not in result and result["value"] == tagged(expected)
        output = result["value"]["value"]
        assert output[1][0] is None and output[2][0] is False and output[3][1] is True
        assert type(output[3][0]) is int
        assert type(output[4][0]) is float and output[4][0] == 1.0
        assert type(output[5][0]) is float and math.copysign(1, output[5][0]) == -1
        nested_numbers = output[0][0]["nested"][2]["x"]
        assert [type(v) for v in nested_numbers] == [int, float, float]
        assert math.copysign(1, nested_numbers[2]) == -1
        assert database_rows(runtime) == before
        receipt = runtime.invoke(request(runtime, refs["transpose"], "nested-json"))
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert saved(runtime, receipt)["value"] == tagged(expected)
        assert occurrences(runtime) == 1 and sink.read_bytes() == PREIMAGE


@pytest.mark.parametrize("settings,inputs,code,registered", [
    ({}, {}, "missing_port", True), ({"input": text("private")}, {}, "invalid_result", True),
    ({}, {"input": text("private")}, "invalid_command", True),
    ({}, {"input": {"value": []}}, "invalid_command", False),
])
def test_real_pre_admission_refusals(tmp_path, evaluations, settings, inputs, code, registered):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf = put(runtime, transpose_definition(capture_code(runtime, root, "plaina.table_transpose")))
        node = edit(runtime, root, [add("transpose", leaf, settings)])["refs"]["transpose"]
        before = database_rows(runtime)
        result = runtime.invoke(request(runtime, node, "refused", inputs))
        assert result["disposition"] == "rejected" and result["error"]["code"] == code
        assert result["refs"] == {} and evaluations == [] and occurrences(runtime) == 0
        after = database_rows(runtime)
        changed = {name for name in before if before[name] != after[name]}
        # Schema-valid refusals retain command/receipt deduplication facts;
        # malformed command envelopes are rejected before registration.
        assert changed == ({"commands", "receipts"} if registered else set())
        if changed:
            assert len(after["commands"]) == len(before["commands"]) + 1
            assert len(after["receipts"]) == len(before["receipts"]) + 1
        assert runtime.invoke(request(runtime, node, "refused", inputs)) == result
        assert database_rows(runtime) == after


@pytest.mark.parametrize("document,code", [
    ('{"private":0}', "invalid_command"),
    ('[[1,2],[3,4],[5]]', "invalid_selection"),
    ('[[],[1]]', "invalid_selection"),
    (json.dumps([["x" * 65507]]), "size_limit"),
    (json.dumps([[]] * 1025), "size_limit"),
], ids=["scalar", "ragged-later", "zero-width-ragged", "tagged-output-overflow", "rows-overflow"])
def test_accepted_leaf_failure_correction_and_reopen(tmp_path, evaluations, document, code):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.bin"
    sink.write_bytes(PREIMAGE)
    with open_workspace(workspace) as runtime:
        refs, _, _ = composition(runtime, sink, document, "json")
        before = database_rows(runtime)
        for _ in range(2):
            preview = runtime.evaluate({"node": refs["transpose"], "port": "value"})
            assert preview["error"] == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}
        assert database_rows(runtime) == before
        assert len(evaluations) == 2
        failed_request = request(runtime, refs["transpose"], "accepted-failed")
        failed = runtime.invoke(failed_request)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        assert len(evaluations) == 3
        evidence = runtime.inspect(failed["refs"]["execution"])["body"]
        assert evidence["status"] == "failed" and evidence["outputs"] is None
        assert evidence["error"] == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}
        assert evidence["inputs"]["input"]["value"] == tagged(json.loads(document))
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert occurrences(runtime) == 1 and sink.read_bytes() == PREIMAGE
        set_text(runtime, refs["producer"], '[["a","b"],["c","d"]]')
        before = database_rows(runtime)
        assert runtime.evaluate({"node": refs["transpose"], "port": "value"})["value"] == tagged([["a", "c"], ["b", "d"]])
        assert database_rows(runtime) == before
        count = len(evaluations)
        assert runtime.invoke(failed_request) == failed
        assert len(evaluations) == count and database_rows(runtime) == before
        corrected = runtime.invoke(request(runtime, refs["transpose"], "corrected-fresh-id"))
        assert runtime.inspect(corrected["refs"]["execution"])["body"]["status"] == "succeeded"
        assert saved(runtime, corrected)["value"] == tagged([["a", "c"], ["b", "d"]])
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
    with open_workspace(workspace) as runtime:
        before, count = database_rows(runtime), len(evaluations)
        assert runtime.inspect(failed["refs"]["execution"])["body"] == evidence
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, corrected)["value"] == tagged([["a", "c"], ["b", "d"]])
        assert runtime.invoke(failed_request) == failed
        assert database_rows(runtime) == before and len(evaluations) == count
        assert occurrences(runtime) == 2 and sink.read_bytes() == PREIMAGE


@pytest.mark.parametrize("field,code", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_publication_preserves_digest_and_installed_artifact_checks(tmp_path, field, code):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        captured = capture_code(runtime, root, "plaina.table_transpose")
        captured[field] = "0" * 64
        result = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": {
            "body": transpose_definition(captured)}})
        assert result["disposition"] == "rejected" and result["error"]["code"] == code
        assert occurrences(runtime) == 0


def test_documented_public_capture_example(tmp_path, monkeypatch):
    document = ROOT / "docs/table-transpose.md"
    examples = document.read_text(encoding="utf-8").split("```python\n")[1:]
    monkeypatch.chdir(tmp_path)
    for example in examples:
        exec(compile(example.split("```", 1)[0], str(document), "exec"), {})
