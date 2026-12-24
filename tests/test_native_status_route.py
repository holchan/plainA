"""Installed host and persistent composition with deterministic provider replies."""

from copy import deepcopy
from http.client import HTTPConnection
from pathlib import Path

import pytest

from plaina import external_nodes, json_lookup
from plaina.api import ApiError
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_host import api, inspect, serving
from test_json_lookup import installed_candidate, publish, tagged
from test_runtime import (EMPTY_STATE, JSON, add, binding, definition, edit, page,
                          port, put, submit)


def test_only_input_adopts_the_complete_detached_schema():
    schema = deepcopy(JSON)
    schema["$defs"] = {"payload": {"type": "object"}}
    schema["properties"]["value"] = {"$ref": "#/$defs/payload"}
    schema["required"].reverse()
    expected = deepcopy(schema)
    body = json_lookup.lookup_definition({}, input_schema=schema)
    schema["$defs"].clear()
    generic = json_lookup.lookup_definition({})
    generic["ports"][0]["type"] = expected
    assert body == generic
    for invalid in (schema, {**expected, "$defs": {**expected["$defs"], "unused": {"bogus": 1}}}):
        with pytest.raises(ApiError) as caught:
            json_lookup.lookup_definition({}, input_schema=invalid)
        assert caught.value.error["code"] == "unsupported_schema"


def test_reject_incomplete_open_or_non_json_envelopes():
    for invalid in ({}, True, {**JSON, "type": "array"}, {**JSON, "required": ["value"]},
                    {**JSON, "additionalProperties": True},
                    {**JSON, "properties": {"kind": {"const": "json"}}},
                    {**JSON, "properties": {**JSON["properties"], "other": {}}},
                    {**JSON, "properties": {"kind": {"const": "text"}, "value": {}}}):
        with pytest.raises(ApiError) as caught:
            json_lookup.lookup_definition({}, input_schema=invalid)
        assert caught.value.error["code"] == "invalid_declaration"


class ReportProvider:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def describe(self, operation_id):
        return {"provider_id": "fixture.reports", "operation_id": operation_id, "revision": "v1",
                "inputs": {}, "outputs": {}, "preconditions": {"type": "object"},
                "execution": {"behavior": "explicit", "effects": ["local_commit"]},
                "capabilities": {"inspect": False, "cancel": False}}

    def invoke(self, request):
        self.calls.append(request)
        status = next(self.replies)
        if status is None:
            return None
        return {**{key: request[key] for key in ("provider_id", "operation_id", "invocation_id")},
                "revision": "native-1", "handle": "job-7", "status": status,
                "outputs": {} if status == "succeeded" else None, "error": None}


def publish_report(runtime, operation):
    root = page(runtime)
    provider = put(runtime, external_nodes.external_definition(
        publish(runtime, root, external_nodes), operation, "reports"))
    ports = runtime.inspect(provider["ref"])["body"]["ports"]
    evidence_type = next(port["type"] for port in ports if port["id"] == "evidence")
    lookup = put(runtime, json_lookup.lookup_definition(
        publish(runtime, root, json_lookup), input_schema=evidence_type))
    marker = definition(runtime, runtime.sources,
        'def execute(context, inputs):\n    return {"value": inputs["label"]["value"]}\n',
        [port("run", "in", action=True), port("label", "in"), port("value")], "explicit")
    children = [add("provider", provider, {"preconditions": tagged({})})["child"],
                add("lookup", lookup, {"path": tagged(["native", "status"]),
                                        "fallback": tagged("unreported")})["child"]]
    actions = [{"edge": "invoke", "source": {"child": "$entry", "port": "run"},
                "target": {"child": "provider", "port": "run"}, "gate": None}]
    selection = {"child": "lookup", "port": "value"}
    for name, status in (("pending", "running"), ("complete", "succeeded")):
        children.append(add(name, marker, {"label": {"kind": "text", "value": name}})["child"])
        actions.append({"edge": name, "source": {"child": "provider", "port": "$succeeded"},
                        "target": {"child": name, "port": "run"},
                        "gate": {"source": selection, "equals": status}})
    wire = binding(("provider", "evidence"), ("lookup", "input"), read="result")["binding"]
    report = put(runtime, {
        "ports": [port("run", "in", action=True), port("status", schema=JSON)],
        "defaults": {}, "state": EMPTY_STATE,
        "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "composition", "children": children, "bindings": [wire],
                           "actions": actions, "exposed": {"status": [
                               {"source": selection, "read": "current", "gate": None}]}}})
    placed = edit(runtime, root, [add("report", report)])["refs"]["report"]
    return placed, runtime.inspect(placed)["body"]["children"], lookup


def preview(server, children):
    result = api(server, "POST", "/api/evaluate", {
        "port": {"node": children["lookup"], "port": "value"}, "frame": None}, expected=400)
    assert result["error"]["code"] == "activation_required"


def output(server, execution, name):
    return api(server, "POST", "/api/read", {
        "kind": "execution_output", "execution": execution, "port": name})


def check_occurrence(server, records, parent, children, lookup, call, status, markers):
    assert inspect(server, parent)["body"]["status"] == "succeeded"
    selected = output(server, parent, "status")
    assert selected["value"] == tagged(status)
    source = {"kind": "definition", **lookup}
    assert source in selected["sources"]
    executed = []
    for record in records:
        if not record["parent"] or record["parent"]["execution"] != parent:
            continue
        execution = record["ref"]
        body = inspect(server, execution)["body"]
        edge = body["parent"]["edge"]
        assert body["parent"] == {"execution": parent, "edge": edge, "iteration": 0}
        assert body["status"] == "succeeded"
        executed.append(edge)
        if edge == "invoke":
            assert body["target"] == {"node": children["provider"], "port": "run"}
            evidence = output(server, execution, "evidence")["value"]["value"]
            assert evidence["request"] == call
            assert call["invocation_id"] == execution["object"]
            assert evidence["dispatch"] == ("unknown" if status == "unknown" else "observed")
            assert evidence["native"]["status"] == status
            assert evidence["native"]["handle"] == (None if status == "unknown" else "job-7")
        else:
            assert body["target"] == {"node": children[edge], "port": "run"}
            result = output(server, execution, "value")
            assert result["value"] == {"kind": "text", "value": edge}
            assert source in result["sources"]
    assert sorted(executed) == sorted(["invoke", *markers])


@pytest.fixture
def http_paths(monkeypatch):
    paths = []
    request = HTTPConnection.request

    def record(connection, method, url, *args, **kwargs):
        paths.append(url)
        return request(connection, method, url, *args, **kwargs)

    monkeypatch.setattr(HTTPConnection, "request", record)
    return paths


def exercise(workspace, artifact, http_paths, scenarios):
    provider = ReportProvider(reply for reply, _, _ in scenarios)
    operation = ExternalOperation(provider, "report")
    with open_workspace(workspace) as runtime:
        report, children, lookup = publish_report(runtime, operation)
    with serving(workspace) as server:
        assert api(server)["artifact_sha256"] == artifact
        preview(server, children)
        assert api(server, path="/api/telemetry")["executions"] == []
    assert provider.calls == []
    receipts = []
    with open_workspace(workspace, capabilities={"reports": operation}) as runtime:
        for index in range(len(scenarios)):
            receipts.append(submit(runtime, report, f"report-{index}"))
            assert len(provider.calls) == index + 1
    with serving(workspace) as server:
        preview(server, children)
        definition_snapshot = inspect(server, lookup["ref"])
        assert definition_snapshot["revision"] == lookup["revision"]
        code = definition_snapshot["body"]["implementation"]["code"]
        capture = api(server, "POST", "/api/read", {"kind": "capture", "capture": code["source"]})
        assert capture["value"]["value"].encode() == Path(json_lookup.__file__).read_bytes()
        records = api(server, path="/api/telemetry")["executions"]
        assert len(records) == sum(2 + len(markers) for _, _, markers in scenarios)
        for receipt, call, (_, status, markers) in zip(receipts, provider.calls, scenarios, strict=True):
            check_occurrence(server, records, receipt["refs"]["execution"], children,
                             lookup, call, status, markers)
    assert "/api/command" not in http_paths
    with open_workspace(workspace, capabilities={"reports": operation}) as runtime:
        for index, receipt in enumerate(receipts):
            assert submit(runtime, report, f"report-{index}") == receipt
    assert len(provider.calls) == len(scenarios)


def test_gate_on_this_external_result(tmp_path, installed_candidate, http_paths):
    exercise(tmp_path, installed_candidate, http_paths, [
        ("running", "running", ["pending"]), ("succeeded", "succeeded", ["complete"])])


def test_unknown_skips_both_routes(tmp_path, installed_candidate, http_paths):
    exercise(tmp_path, installed_candidate, http_paths, [(None, "unknown", [])])
