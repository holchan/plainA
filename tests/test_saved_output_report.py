"""Ordered reviews through installed leaves, loopback HTTP and real workspace reopens."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from plaina import external_nodes, json_projection, node_library, output_comparison, text
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_external_nodes import Provider, json_value
from test_host import api, command, inspect, play, serving
from test_saved_output_schema_wire import installed_code, recorded_host
from test_saved_outputs import JSON, WorkspaceGraph, port, read, read_calls, selection


class ReportProvider(Provider):
    def invoke(self, request):
        self.calls.append(deepcopy(request))
        if self.active:
            return {**self.observation(request, "accepted"), "handle": {"job": "J7"}}
        result = self.observation(request, "succeeded")
        result["outputs"]["text"]["value"]["value"] = "B-ready"
        return result


def place_report(graph):
    code = installed_code(graph, output_comparison)
    definition = graph.put(output_comparison.saved_output_report_definition(code))
    return graph.place(definition, key="report")


def prepare(workspace):
    first = ReportProvider("fixture.A", active=True, revision="rA")
    second = ReportProvider("fixture.B", revision="rB")
    bindings = {"first": ExternalOperation(first, "transform"),
                "second": ExternalOperation(second, "transform")}
    with open_workspace(workspace, capabilities=bindings) as runtime:
        graph = WorkspaceGraph(runtime)
        source = graph.place(graph.put(text_definition(graph.code(text))), key="source",
                             state={"text": "initial manifest"})
        code = installed_code(graph, external_nodes)
        original = graph.put(external_definition(code, bindings["first"], "first"))
        invoke = graph.place(original, key="invoke",
                             settings={"preconditions": json_value({"authorized": True})})
        graph.wire("source", "invoke", "in.text")
        pending = graph.run(invoke)
        graph.state(source, {"text": "revised manifest"})
        revision = runtime.read({"kind": "state_current", "instance": source})["sources"][0]["revision"]
        assert revision != "s0"
        replacement = graph.put(external_definition(code, bindings["second"], "second"))
        graph.edit([{"kind": "adopt", "child": "invoke", "definition": replacement}])
        complete = graph.run(invoke)
        graph.state(source, {"text": "not sent"})

        chosen = [selection(complete, "evidence"), selection(pending, "evidence"),
                  selection(complete, "evidence")]
        selector = graph.selector({"chosen": [chosen[0], selection(pending, "absent")]})
        graph.place(graph.put(node_library.node_definition(graph.code(node_library), "select")),
                    key="list", settings={"path": json_value(["chosen"])})
        report = place_report(graph)
        projection = graph.place(graph.put(json_projection.projection_definition(
            installed_code(graph, json_projection))), key="projection", settings={
                "path": json_value(["observation", "value", "value", "native", "status"])})
        graph.wire("selector", "list", "input")
        graph.wire("list", "report", "requests")
        graph.wire("report", "projection", "input")
        return SimpleNamespace(first=first, second=second, source=source, revision=revision,
                               pending=pending, complete=complete, chosen=chosen, selector=selector,
                               original=original, replacement=replacement, report=report, projection=projection)


def evaluate(server, node, expected=200):
    return api(server, "POST", "/api/evaluate", {
        "port": {"node": node, "port": "value"}, "frame": None}, expected)


def output(server, execution, port_name="evidence"):
    return api(server, "POST", "/api/read", {"kind": "execution_output", "execution": execution,
                                             "port": port_name})


def choose(server, selector, selections, revision):
    receipt = command(server, "state.compare_set", {"instance": selector,
                      "expected_revision": revision, "value": {"chosen": selections}})
    assert receipt["error"] is None


def test_reopen_chosen_operation_results(tmp_path, monkeypatch):
    case = prepare(tmp_path)
    with recorded_host(tmp_path, monkeypatch) as (server, failed_paths):
        refused = evaluate(server, case.report, 400)
        assert set(refused) == {"error"} and refused["error"]["code"] == "missing_port"
        assert refused["error"]["refs"] == [case.pending]
        assert failed_paths == ["/api/evaluate"]

    with serving(tmp_path) as server:
        choose(server, case.selector, case.chosen, "s0")

    with recorded_host(tmp_path, monkeypatch) as (server, review_paths):
        pending = output(server, case.pending)
        complete = output(server, case.complete)
        for execution, observation, provider, revision, definition in (
                (case.pending, pending, case.first, "s0", case.original),
                (case.complete, complete, case.second, case.revision, case.replacement)):
            evidence = observation["value"]["value"]
            assert provider.calls == [evidence["request"]]
            assert evidence["request"]["expected_revision"] == provider.description["revision"]
            for record in (evidence["request"], evidence["native"]):
                assert record["provider_id"] == provider.description["provider_id"]
                assert record["invocation_id"] == execution["object"]
            assert {"kind": "state", "ref": case.source, "revision": revision} in observation["sources"]
            assert {"kind": "definition", **definition} in observation["sources"]
            assert inspect(server, execution)["body"]["definition"] == definition
        assert pending["value"]["value"]["native"]["handle"] == {"job": "J7"}
        assert complete["value"]["value"]["native"]["outputs"]["text"]["value"]["value"] == "B-ready"
        report = evaluate(server, case.report)
        assert report["value"] == json_value([
            {**chosen, "observation": observation} for chosen, observation in
            zip(case.chosen, [complete, pending, complete], strict=True)])
        for source in complete["sources"] + pending["sources"]:
            assert report["sources"].count(source) == 1
        current = api(server, "POST", "/api/read", {"kind": "state_current", "instance": case.selector})
        assert current["sources"][0] in report["sources"]
        assert evaluate(server, case.projection)["value"] == json_value(["succeeded", "accepted", "succeeded"])
        assert review_paths.count("/api/evaluate") == 2 and "/api/command" not in review_paths

    with serving(tmp_path) as server:
        saved = play(server, case.report, "retain-review")["refs"]["execution"]
        choose(server, case.selector, [case.chosen[1]], current["sources"][0]["revision"])

    with recorded_host(tmp_path, monkeypatch) as (server, reopened_paths):
        assert evaluate(server, case.projection)["value"] == json_value(["accepted"])
        captured = inspect(server, saved)["body"]["inputs"]["requests"]
        assert captured["value"] == json_value(case.chosen)
        assert current["sources"][0] in captured["sources"]
        assert output(server, saved, "value") == report
        assert output(server, case.pending) == pending
        assert "/api/command" not in reopened_paths
    for provider in (case.first, case.second):
        assert len(provider.calls) == 1 and provider.reads == provider.cancels == []


def test_whole_list_preflight_before_first_read(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        calls = read_calls(monkeypatch, runtime)
        context = SimpleNamespace(runtime=runtime)
        execution = {"workspace": runtime.workspace.id, "object": "would-fail-if-read"}
        valid = selection(execution)
        for selections, code in (
                ([], "invalid_selection"), ([valid] * 33, "size_limit"),
                ([valid, {**valid, "latest": True}], "invalid_selection"),
                ([valid, selection({**execution, "extra": True})], "invalid_selection"),
                ([valid, selection(execution, "")], "invalid_selection"),
                ([valid, selection({**execution, "workspace": "foreign"})], "missing_reference"),
                ([valid, selection(execution, "\ud800")], "invalid_utf8"),
                ([selection(execution, "é" * 17000)] * 2, "size_limit")):
            with pytest.raises(ApiError) as failure:
                output_comparison.execute_report(context, {
                    "requests": {"value": json_value(selections), "sources": []}})
            assert failure.value.error["code"] == code
            assert calls == []


def test_failed_member_and_repeated_bytes_never_retain_a_prefix(tmp_path):
    with open_workspace(tmp_path) as runtime:
        graph = WorkspaceGraph(runtime)
        report = place_report(graph)
        producer = graph.place(graph.leaf(b'''def execute(context, inputs):
    return {"small": {"kind": "json", "value": {"empty": [], "optional": None}},
            "large": {"kind": "json", "value": "x" * 34000},
            "text": {"kind": "text", "value": "not JSON"}}
''', [port("run", "in", action=True), port("small", schema=JSON), port("large", schema=JSON), port("text")]))
        success = graph.run(producer)
        failed = graph.run(graph.place(graph.leaf(b'def execute(context, inputs): raise TimeoutError()')))
        assert runtime.inspect(failed)["body"]["status"] == "failed"
        small = selection(success, "small")
        large = selection(success, "large")
        for selections, code in (([small, selection(failed)], "execution_unsuccessful"),
                                 ([small, selection(success, "text")], "invalid_result"),
                                 ([large] * 32, "size_limit")):
            occurrence = graph.run(report, inputs={"requests": json_value(selections)})
            record = runtime.inspect(occurrence)["body"]
            assert record["status"] == "failed" and record["outputs"] is None
            assert record["error"]["code"] == code
        for selections in ([large], [small] * 32):
            occurrence = graph.run(report, inputs={"requests": json_value(selections)})
            original = read(runtime, success, selections[0]["port"])
            assert read(runtime, occurrence)["value"] == json_value([
                {**entry, "observation": original} for entry in selections])
