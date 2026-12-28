"""Select retained provider facts, then deliberately publish a bounded CSV report."""

import csv
from hashlib import sha256
from io import StringIO
import json

import pytest

from plaina.api import ApiError
from plaina.capture_nodes import retain_text_definition
from plaina.csv_encode import csv_encode_definition
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.saved_outputs import saved_output_definition
from plaina.table_records import path_table_definition, path_table_from_records
from test_capture_derivation import evaluate, place, requests
from test_capture_nodes import installed_code
from test_csv_encode import definition_source, occurrences, request
from test_external_nodes import Provider, json_value, text
from test_host import api, command, inspect, serving
from test_runtime import add, binding, edit, put, saved, submit


COLUMNS = [{"header": "Provider", "path": ["request", "provider_id"]},
           {"header": "Dispatch", "path": ["dispatch"]},
           {"header": "State", "path": ["native", "status"]}]
ROWS = [["Provider", "Dispatch", "State"], ["A", "observed", "running"],
        ["B", "observed", "succeeded"]]
CSV = "Provider,Dispatch,State\r\nA,observed,running\r\nB,observed,succeeded\r\n"
NAME = "reports/status.csv"


class ReportProvider(Provider):
    def observation(self, request, status):
        result = super().observation(request, status)
        result["handle"] = {"job": "same-id", "note": "private note",
                            "label": "started" if self.active else None}
        return result


def retain_evidence(runtime, root, operations, providers):
    code = installed_code(runtime, root, "plaina.external_nodes")
    selections, records, sources = [], [], []
    for key, operation in operations.items():
        declaration = put(runtime, external_definition(code, operation, key))
        node = edit(runtime, root, [add(key, declaration, {
            "preconditions": json_value({"authorized": True})})])["refs"][key]
        body = "private request " + key
        receipt = submit(runtime, node, "invoke-" + key, {"in.text": text(body)})
        execution = receipt["refs"]["execution"]
        observation = saved(runtime, receipt, "evidence")
        record = observation["value"]["value"]
        assert providers[key].calls == [record["request"]]
        assert record["request"]["invocation_id"] == execution["object"]
        capture, = record["request"]["inputs"]["text"]["sources"]
        assert capture["sha256"] == sha256(body.encode()).hexdigest()
        assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == {
            "value": text(body), "sources": [capture]}
        assert record["native"]["handle"]["note"] == "private note"
        assert observation == {"value": json_value(record),
                               "sources": [capture, definition_source(declaration)]}
        selections.append({"execution": execution, "port": "evidence"})
        records.append(record)
        sources.append(observation["sources"])
    return selections, records, sources


def report_graph(workspace, providers, columns):
    with serving(workspace) as server:
        root = command(server, "composition.create", {"name": "Report"})["refs"]["composition"]
        artifact = api(server)["artifact_sha256"]
        assert artifact is not None
    operations = {key: ExternalOperation(provider, "transform") for key, provider in providers.items()}
    with open_workspace(workspace, capabilities=operations) as runtime:
        assert runtime.describe()["artifact_sha256"] == artifact
        selections, records, sources = retain_evidence(runtime, root, operations, providers)

        def code(module):
            return installed_code(runtime, root, "plaina." + module)

        definitions = {
            "reader": put(runtime, saved_output_definition(code("saved_outputs"), "json")),
            "collect": put(runtime, node_definition(code("node_library"), "collect")),
            "table": put(runtime, path_table_definition(code("table_records"))),
            "csv": put(runtime, csv_encode_definition(code("csv_encode"))),
            "writer": put(runtime, retain_text_definition(code("capture_nodes")))}
    with serving(workspace) as server:
        refs = place(server, root, [
            add("first", definitions["reader"], {"request": json_value(selections[0])}),
            add("second", definitions["reader"], {"request": json_value(selections[1])}),
            add("collect", definitions["collect"]),
            add("table", definitions["table"], {"columns": json_value(columns)}),
            add("csv", definitions["csv"], {"delimiter": text(",")}),
            add("writer", definitions["writer"], {"relative_path": text(NAME)}),
            binding(("second", "value"), ("collect", "items"), order=1),
            binding(("first", "value"), ("collect", "items"), order=0),
            binding(("collect", "value"), ("table", "input")),
            binding(("table", "value"), ("csv", "input")),
            binding(("csv", "value"), ("writer", "content"))])
        assert occurrences(server.runtime) == 2
    inherited = (sources[0] + [definition_source(definitions["reader"])] + sources[1]
                 + [definition_source(definitions["collect"])])
    return root, refs, definitions, {"value": json_value(records), "sources": inherited}


def check_capture(server, capture, expected_csv, rows):
    result = api(server, "POST", "/api/read", {"kind": "capture", "capture": capture})
    digest = sha256(expected_csv.encode()).hexdigest()
    assert result == {"value": text(expected_csv), "sources": [{
        "kind": "capture", "ref": capture, "sha256": digest, "revision": digest, "encoding": "utf-8"}]}
    assert list(csv.reader(StringIO(result["value"]["value"], newline=""), strict=True)) == rows


def test_report_table_and_file_reopen(tmp_path, requests, monkeypatch):
    workspace = tmp_path / "workspace"
    destination = workspace / ".plaina" / "files" / NAME
    providers = {"firstTool": ReportProvider("A", active=True), "secondTool": ReportProvider("B")}
    invalid = COLUMNS[:2] + [{"header": "State", "path": ["native", "handle", "label"]}]
    root, refs, definitions, collected = report_graph(workspace, providers, invalid)
    records = collected["value"]["value"]
    assert [record["native"]["handle"]["label"] for record in records] == ["started", None]
    expected = {"value": json_value(ROWS),
                "sources": collected["sources"] + [definition_source(definitions["table"])]}
    with serving(workspace) as server:
        runtime = server.runtime
        bad = request(runtime, refs["table"], "bad-selection")
        failed = api(server, "POST", "/api/command", bad)
        assert failed["disposition"] == "accepted"
        failure = inspect(server, failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"]["code"] == "invalid_selection"
        assert failure["inputs"] == {"input": collected, "columns": {"value": json_value(invalid), "sources": []}}
        blocked = api(server, "POST", "/api/command", request(runtime, refs["writer"], "blocked"), 400)
        assert blocked["disposition"] == "rejected" and blocked["error"]["code"] == "invalid_selection"
        assert occurrences(runtime) == 3 and not destination.exists()

        place(server, root, [{"kind": "settings", "child": "table", "settings": {"columns": json_value(COLUMNS)}}])
        requests.clear()
        assert evaluate(server, refs["table"]) == expected
        assert evaluate(server, refs["csv"]) == {"value": text(CSV),
            "sources": expected["sources"] + [definition_source(definitions["csv"])]}
        assert requests == [("POST", "/api/evaluate", 200)] * 2
        assert occurrences(runtime) == 3 and runtime.sources.query(owned=True)["total"] == 0
        assert not destination.exists()

        retain = request(runtime, refs["table"], "retain-table")
        table = api(server, "POST", "/api/command", retain)
        execution = table["refs"]["execution"]
        evidence = inspect(server, execution)["body"]
        assert evidence["definition"] == definitions["table"] and evidence["status"] == "succeeded"
        assert evidence["inputs"] == {"input": collected, "columns": {"value": json_value(COLUMNS), "sources": []}}
        assert evidence["outputs"] == {"value": expected} and not destination.exists()
        publish = request(runtime, refs["writer"], "publish")
        requests.clear()
        writer = api(server, "POST", "/api/command", publish)
        assert requests == [("POST", "/api/command", 200)]
        written = inspect(server, writer["refs"]["execution"])["body"]
        assert written["status"] == "succeeded" and written["definition"] == definitions["writer"]
        content = written["inputs"]["content"]
        consumed = content["sources"][-1]["ref"]
        digest = sha256(CSV.encode()).hexdigest()
        assert content == {"value": text(CSV), "sources": expected["sources"] + [
            definition_source(definitions["csv"]), {"kind": "capture", "ref": consumed,
                "sha256": digest, "revision": digest, "encoding": "utf-8"}]}
        file = written["outputs"]["file"]["value"]["value"]
        capture = written["outputs"]["capture"]["value"]["value"]
        assert destination.read_bytes() == CSV.encode() and occurrences(runtime) == 5

    with serving(workspace) as server:
        runtime = server.runtime
        loads = []
        original = runtime._leaf

        def observe(code):
            loads.append(code["entrypoint"])
            return original(code)

        monkeypatch.setattr(runtime, "_leaf", observe)
        requests.clear()
        assert api(server, "POST", "/api/read", {
            "kind": "execution_output", "execution": execution, "port": "value"}) == expected
        assert requests == [("POST", "/api/read", 200)]
        assert inspect(server, execution)["body"] == evidence
        assert inspect(server, failed["refs"]["execution"])["body"] == failure
        assert inspect(server, file)["body"]["immutable"] is True
        assert consumed != capture
        check_capture(server, consumed, CSV, ROWS)
        check_capture(server, capture, CSV, ROWS)
        requests.clear()
        assert api(server, "POST", "/api/command", retain) == table
        assert api(server, "POST", "/api/command", publish) == writer
        assert requests == [("POST", "/api/command", 200)] * 2
        assert not loads and occurrences(runtime) == 5
        assert inspect(server, writer["refs"]["execution"])["body"] == written
        assert runtime.sources.query(owned=True)["total"] == 1
        captures = runtime.sources.query_captures(file=file)
        assert captures["total"] == 1 and captures["entries"][0]["ref"] == capture
        assert destination.read_bytes() == CSV.encode()
    for provider in providers.values():
        assert len(provider.calls) == 1 and not provider.reads and not provider.cancels


def test_quoted_provider_cell(tmp_path):
    providers = {"firstTool": ReportProvider("A, East", active=True), "secondTool": ReportProvider("B")}
    _, refs, _, _ = report_graph(tmp_path, providers, COLUMNS)
    with serving(tmp_path) as server:
        publish = request(server.runtime, refs["writer"], "publish")
        writer = api(server, "POST", "/api/command", publish)
        capture = saved(server.runtime, writer, "capture")["value"]["value"]
        check_capture(server, capture, 'Provider,Dispatch,State\r\n"A, East",observed,running\r\nB,observed,succeeded\r\n',
                      [ROWS[0], ["A, East", "observed", "running"], ROWS[2]])
    assert [len(provider.calls) for provider in providers.values()] == [1, 1]


def test_literal_segments_headers_and_detachment():
    columns = [{"header": "", "path": ["native.status"]},
               {"header": "State", "path": ["native", 1, "0"]},
               {"header": "state", "path": ["native", 1, "0"]}]
    records = [{"native.status": "literal", "native": [None, {"0": "nested"}]}]
    header = ["", "State", "state"]
    assert path_table_from_records([], columns) == [header]
    assert path_table_from_records(records, []) == [[], []]
    rows = path_table_from_records(records, columns)
    columns[0]["header"] = "changed"
    records[0]["native"][1]["0"] = "later"
    assert rows == [header, ["literal", "nested", "nested"]]


def refused(records, columns, code):
    with pytest.raises(ApiError) as caught:
        path_table_from_records(records, columns)
    assert caught.value.error["code"] == code
    assert "private" not in str(caught.value.error)


def test_selection_is_checked_even_without_rows():
    refused([], COLUMNS + [COLUMNS[0]], "invalid_selection")
    for path in [[], "native.status", [True], [-1], [1.0], [None], ["native", {}]]:
        refused([], [{"header": "private", "path": path}], "invalid_command")
    for column in [{"header": "State"}, {**COLUMNS[0], "extra": True}, {**COLUMNS[0], "header": 1}]:
        refused([], [column], "invalid_command")
    for invalid in [{}, {"native": []}, {"native": {"status": None}}, {"native": {"status": 1}}]:
        refused([{"native": {"status": "private"}}, invalid], [COLUMNS[-1]], "invalid_selection")
    for index in [1, "0"]:
        refused([{"items": ["private"]}], [{"header": "X", "path": ["items", index]}], "invalid_selection")


def compact_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def test_complete_input_limits_include_unselected_data():
    columns = [{"header": "X", "path": ["x"]}]
    record = {"x": "", "ignored": ""}
    available = 65536 - compact_size({"records": [record], "columns": columns})
    record["ignored"] = "a" * available
    assert path_table_from_records([record], columns) == [["X"], [""]]
    record["ignored"] += "a"
    refused([record], columns, "size_limit")
    record["ignored"] = [0] * (16384 - 16)
    assert path_table_from_records([record], columns) == [["X"], [""]]
    record["ignored"].append(0)
    refused([record], columns, "size_limit")
    record["ignored"] = None
    for _ in range(13):
        record["ignored"] = [record["ignored"]]
    assert path_table_from_records([record], columns) == [["X"], [""]]
    record["ignored"] = [record["ignored"]]
    refused([record], columns, "size_limit")
    for ignored, code in [(float("nan"), "invalid_command"), ("\ud800", "invalid_utf8")]:
        refused([{"x": "ok", "ignored": ignored}], columns, code)


def test_dimensions_and_complete_tagged_output_limits():
    columns = [{"header": str(index), "path": ["x"]} for index in range(1025)]
    records = [{"x": ""}] * 1023
    assert len(path_table_from_records(records, columns[:1])) == 1024
    refused(records + [{}], [], "size_limit")
    assert path_table_from_records([], columns[:-1]) == [[str(index) for index in range(1024)]]
    refused([], columns, "size_limit")
    refused(records, columns[:17], "size_limit")
    assert len(path_table_from_records(records[:-1], columns[:15])) == 1023
    refused(records, columns[:15], "size_limit")

    selected = columns[:2] + [{"header": "z", "path": ["z"]}]
    header = ["0", "1", "z"]
    available = 65536 - compact_size(json_value([header, ["", "", ""]]))
    record = {"x": "a" * (available // 2), "z": "b" * (available % 2)}
    assert path_table_from_records([record], selected) == [header, [record["x"], record["x"], record["z"]]]
    record["z"] += "b"
    refused([record], selected, "size_limit")
