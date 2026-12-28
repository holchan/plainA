"""Compare retained provider-local jobs through the installed loopback host."""

from copy import deepcopy
import json
from unittest.mock import patch

import pytest

from plaina import external_nodes, json_group, node_library, saved_outputs, text
from plaina.api import ApiError
from plaina.definitions import ports, text_definition
from plaina.external_operations import ExternalOperation
from plaina.json_group import group_by_paths
from plaina.runtime import open_workspace
from test_external_nodes import json_value
from test_host import api, command, inspect
from test_runtime import JSON, add, binding, edit, submit
from test_saved_output_schema_wire import installed_code, recorded_host
from test_saved_outputs import WorkspaceGraph, occurrences, read, rows, selection


PATHS = [["request", "provider_id"], ["request", "operation_id"], ["native", "handle", "job"]]


def test_component_identity_order_and_detachment():
    values = [False, 0, 0.0, -0.0, None, 1, 1.0, 2**53, 2**53 + 1]
    records = [["x", value] for value in values] + [["a:b", "c"], ["a", "b:c"]]
    expected = [{"key": list(record), "items": [record]} for record in records]
    records.append(["x", False])
    expected[0]["items"].append(["x", False])
    grouped = group_by_paths(records, [[0], [1]])
    assert json.dumps(grouped) == json.dumps(expected)
    grouped[0]["items"][0][0] = "changed"
    assert records[0] == grouped[0]["items"][1] == grouped[0]["key"] == ["x", False]
    assert group_by_paths([None], [[]]) == [{"key": [None], "items": [None]}]
    assert group_by_paths([list(range(8))], [[index] for index in reversed(range(8))]) == [
        {"key": list(reversed(range(8))), "items": [list(range(8))]}]
    assert group_by_paths([{"a.b": [3]}], [["a.b", 0]])[0]["key"] == [3]


@pytest.mark.parametrize("paths, code", [
    ([], "invalid_command"), ([["a"], ["a"]], "invalid_command"),
    (["a"], "invalid_command"), ([[True]], "invalid_command"), ([[-1]], "invalid_command"),
    ([[index] for index in range(9)], "size_limit"), ([[0] * 33], "size_limit"),
    ([[2**256]], "size_limit"), ([["\udfff"]], "invalid_utf8"),
])
def test_invalid_selectors_even_without_rows(paths, code):
    with pytest.raises(ApiError) as failure:
        group_by_paths([], paths)
    assert failure.value.error["code"] == code


def test_complete_request_and_tagged_result_limits():
    def refused(records, code):
        with pytest.raises(ApiError) as failure:
            group_by_paths(records, [[0]])
        assert failure.value.error["code"] == code

    assert group_by_paths([[0]] * 1024, [[0]]) == [{"key": [0], "items": [[0]] * 1024}]
    refused([[0]] * 1025, "size_limit")
    refused([[0], [[]]], "invalid_selection")
    refused([[0], [{}]], "invalid_selection")
    refused([[], [1, float("nan")]], "invalid_command")
    refused([[0, [0] * 16384]], "size_limit")
    nested = 0
    for _ in range(12):
        nested = [nested]
    refused([[0, nested]], "size_limit")
    base = len(json.dumps(json_value([{"key": [0], "items": [[0, ""]]}]), separators=(",", ":")))
    padding = "x" * (65536 - base)
    assert group_by_paths([[0, padding]], [[0]]) == [{"key": [0], "items": [[0, padding]]}]
    refused([[0, padding + "x"]], "size_limit")
    key = "k" * 33000
    with pytest.raises(ApiError) as failure:
        group_by_paths([{key: 0}], [[key]])
    assert failure.value.error["code"] == "size_limit"


class ReportProvider:
    def __init__(self, name, calls):
        self.name = name
        self.calls = calls

    def describe(self, operation_id):
        assert operation_id == "report"
        return {"provider_id": self.name, "operation_id": "report", "revision": "v1",
                "inputs": {}, "outputs": {}, "preconditions": {"type": "object"},
                "execution": {"behavior": "explicit", "effects": ["local_commit"]},
                "capabilities": {"inspect": True, "cancel": False}}

    def invoke(self, request):
        self.calls.append((self.name, "invoke", deepcopy(request)))
        return self.reply(request, "accepted")

    def inspect(self, request):
        self.calls.append((self.name, "inspect", deepcopy(request)))
        return self.reply(request, "running")

    def reply(self, request, status):
        return {"provider_id": self.name, "operation_id": "report", "revision": "native-1",
                "invocation_id": request["invocation_id"], "handle": {"job": "J7"},
                "status": status, "outputs": None, "error": None}


def publish(server, operations):
    graph = WorkspaceGraph(server.runtime)
    adapter = installed_code(graph, external_nodes)
    reader = installed_code(graph, saved_outputs)
    library = installed_code(graph, node_library)
    inspector = external_nodes.external_definition(adapter, operations["A"], "A", action="inspect")
    definitions = {name: graph.put(external_nodes.external_definition(adapter, operation, name))
                   for name, operation in operations.items()}
    definitions.update(
        inspector=graph.put(inspector),
        prior=graph.put(saved_outputs.saved_output_definition(
            reader, "json", value_schema=ports(inspector)["prior"]["type"])),
        reader=graph.put(saved_outputs.saved_output_definition(reader, "json")),
        collect=graph.put(node_library.node_definition(library, "collect")),
        selectors=graph.put(text_definition(installed_code(graph, text))),
        decode=graph.put(node_library.node_definition(library, "decode_json")),
        group=graph.put(json_group.paths_definition(installed_code(graph, json_group))))
    nodes = graph.edit([add("operation", definitions["A"], {"preconditions": json_value({})}),
                        add("inspector", definitions["inspector"])])
    return graph.root, nodes, definitions


def observe(workspace, operations, root, nodes, definitions):
    with open_workspace(workspace, capabilities=operations) as runtime:
        first = submit(runtime, nodes["operation"], "first")["refs"]["execution"]
        edit(runtime, root, [
            {"kind": "adopt", "child": "operation", "definition": definitions["B"]},
            add("prior", definitions["prior"], {"request": json_value(selection(first, "evidence"))}),
            binding(("prior", "value"), ("inspector", "prior"))])
        second = submit(runtime, nodes["operation"], "second")["refs"]["execution"]
        later = submit(runtime, nodes["inspector"], "inspect-A")["refs"]["execution"]
        executions = [first, second, later]
        originals = [read(runtime, ref, "evidence") for ref in executions]
        for ref, key, original in zip(executions, ("A", "B", "inspector"), originals, strict=True):
            body = runtime.inspect(ref)["body"]
            assert body["definition"] == definitions[key]
            assert body["outputs"] == {"evidence": original}
        assert runtime.inspect(later)["body"]["inputs"]["prior"] == {
            "value": originals[0]["value"], "sources": [*originals[0]["sources"],
                                                      {"kind": "definition", **definitions["prior"]}]}
        return executions, originals


def wire_report(server, root, definitions, executions):
    edits = [add("collect", definitions["collect"]), add("group", definitions["group"]),
             add("selectors", definitions["selectors"], initial={"text": json.dumps(PATHS)}),
             add("decode", definitions["decode"]),
             binding(("selectors", "value"), ("decode", "input")),
             binding(("decode", "value"), ("group", "paths")),
             binding(("collect", "value"), ("group", "input"))]
    for order, execution in enumerate(executions):
        key = f"saved-{order}"
        edits.extend([add(key, definitions["reader"], {
            "request": json_value(selection(execution, "evidence"))}),
            binding((key, "value"), ("collect", "items"), order)])
    return command(server, "graph.edit", {"composition": root, "edits": edits,
        "expected_revision": inspect(server, root)["body"]["graph_revision"]})["refs"]


def test_job_groups_after_switch(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    calls = []
    operations = {name: ExternalOperation(ReportProvider(name, calls), "report") for name in ("A", "B")}
    with recorded_host(workspace, monkeypatch) as (server, paths):
        root, nodes, definitions = publish(server, operations)
        assert calls == [] and occurrences(server.runtime) == 0
    executions, originals = observe(workspace, operations, root, nodes, definitions)
    records = [original["value"]["value"] for original in originals]
    first, second, later = records
    requests = [{"provider_id": name, "operation_id": "report", "invocation_id": ref["object"],
                 "expected_revision": "v1", "inputs": {}, "preconditions": {}}
                for name, ref in zip(("A", "B"), executions[:2])]
    expected_calls = [("A", "invoke", requests[0]), ("B", "invoke", requests[1]),
                      ("A", "inspect", {**requests[0], "handle": {"job": "J7"}})]
    assert calls == expected_calls
    assert [record["request"] for record in records] == [*requests, requests[0]]
    assert all(record["dispatch"] == "observed" for record in records)
    buckets = [{"key": ["A", "report", "J7"], "items": [first, later]},
               {"key": ["B", "report", "J7"], "items": [second]}]

    def sources(*keys):
        return [{"kind": "definition", **definitions[key]} for key in keys]

    assert [original["sources"] for original in originals] == [
        sources("A"), sources("B"), sources("A", "prior", "inspector")]
    contributors = sources("A", "reader", "B", "prior", "inspector", "collect")
    with recorded_host(workspace, monkeypatch) as (server, paths):
        report = wire_report(server, root, definitions, executions)
        assert paths == ["/api/inspect", "/api/command"]
        selectors = [{"kind": "state", "ref": report["selectors"], "revision": "s0"},
                     *sources("selectors", "decode")]
        expected = {"value": json_value(buckets), "sources": contributors + selectors + sources("group")}
        inputs = {"input": {"value": json_value(records), "sources": contributors},
                  "paths": {"value": json_value(PATHS), "sources": selectors}}
        preview = {"port": {"node": report["group"], "port": "value"}, "frame": None}
        before = rows(server.runtime)
        paths.clear()
        result = api(server, "POST", "/api/evaluate", preview)
        assert paths == ["/api/evaluate"] and rows(server.runtime) == before
        assert result == expected
        assert [[item["native"]["status"] for item in bucket["items"]]
                for bucket in result["value"]["value"]] == [["accepted", "running"], ["accepted"]]
        args = {"target": {"node": report["group"], "port": "run"}, "inputs": {}, "parent": None,
                "expected_definition": definitions["group"]["revision"]}
        paths.clear()
        receipt = command(server, "execution.submit", args, "group")
        saved = receipt["refs"]["execution"]
        assert paths == ["/api/command"] and occurrences(server.runtime) == 4
        incomplete = deepcopy(records)
        del incomplete[-1]["native"]["handle"]
        supplied = {**args, "inputs": {"input": json_value(incomplete)}}
        paths.clear()
        refused = command(server, "execution.submit", supplied, "missing")["refs"]["execution"]
        failure = inspect(server, refused)["body"]
        assert paths == ["/api/command", "/api/inspect"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"]["code"] == "invalid_selection"
        assert failure["inputs"] == {**inputs, "input": {"value": json_value(incomplete), "sources": []}}
        paths.clear()
        command(server, "state.compare_set", {"instance": report["selectors"], "expected_revision": "s0",
                                            "value": {"text": json.dumps(PATHS[:2])}})
        revision = inspect(server, report["selectors"])["body"]["state_revision"]
        assert revision != "s0"
        assert paths == ["/api/command", "/api/inspect"]
        paths.clear()
        fixed = command(server, "execution.submit", supplied, "corrected")["refs"]["execution"]
        corrected = inspect(server, fixed)["body"]
        assert paths == ["/api/command", "/api/inspect"]
        assert corrected["status"] == "succeeded"
        changed = [{**selectors[0], "revision": revision}, *sources("selectors", "decode")]
        assert corrected["inputs"] == {**failure["inputs"], "paths": {
            "value": json_value(PATHS[:2]), "sources": changed}}
        assert corrected["outputs"] == {"value": {"value": json_value([
            {"key": ["A", "report"], "items": [first, incomplete[-1]]},
            {"key": ["B", "report"], "items": [second]}]), "sources": changed + sources("group")}}

    with recorded_host(workspace, monkeypatch) as (server, paths):
        before = rows(server.runtime)
        with patch.object(server.runtime, "_leaf", wraps=server.runtime._leaf) as leaf:
            original = api(server, "POST", "/api/read", {"kind": "execution_output", **selection(saved)})
            assert paths == ["/api/read"]
            assert original == expected
            paths.clear()
            assert command(server, "execution.submit", args, "group") == receipt
            assert paths == ["/api/command"]
            leaf.assert_not_called()
        paths.clear()
        body = inspect(server, saved)["body"]
        assert body["inputs"] == inputs and body["definition"] == definitions["group"]
        assert body["outputs"] == {"value": expected} and body["status"] == "succeeded"
        assert inspect(server, refused)["body"] == failure
        assert inspect(server, report["selectors"])["body"]["state_revision"] == revision
        assert inspect(server, fixed)["body"] == corrected
        assert paths == ["/api/inspect"] * 4
        paths.clear()
        for ref, original in zip(executions, originals, strict=True):
            assert api(server, "POST", "/api/read", {
                "kind": "execution_output", **selection(ref, "evidence")}) == original
        assert paths == ["/api/read"] * 3 and rows(server.runtime) == before
    assert calls == expected_calls


def test_paths_leaf_is_pure_with_generic_values():
    code = {"source": {"object": "source"}}
    definition = json_group.paths_definition(code)
    definition["implementation"]["code"]["source"]["object"] = "changed"
    assert code == {"source": {"object": "source"}}
    assert definition["execution"] == {"behavior": "pure", "effects": []}
    assert definition["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert definition["defaults"] == {}
    assert definition["ports"] == [
        {"id": key, "direction": "out" if key == "value" else "in", "cardinality": "one",
         "mode": "action" if key == "run" else "value", "type": {"type": "null"} if key == "run" else JSON}
        for key in ("input", "paths", "run", "value")]
