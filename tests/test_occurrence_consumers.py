"""Inspect direct output destinations through a retained reader and a reopened host."""

from plaina import external_nodes, occurrence_source, runtime as runtime_module
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_catalog_workflow_ports import ReportProvider, report_graph
from test_external_nodes import json_value, text
from test_host import api, serving
from test_runtime import add, binding, repeat_graph
from test_saved_output_schema_wire import installed_code, recorded_host
from test_saved_outputs import WorkspaceGraph, port, read, rows


def consumers(graph):
    code = installed_code(graph, occurrence_source)
    return graph.put(occurrence_source.occurrence_consumers_definition(code))


def prepare_reports(workspace, provider):
    operation = ExternalOperation(provider, "report")
    with open_workspace(workspace, capabilities={"report": operation}) as runtime:
        graph = WorkspaceGraph(runtime)
        report = graph.put(external_nodes.external_definition(
            installed_code(graph, external_nodes), operation, "report"))
        sink = graph.leaf(b'def execute(context, inputs): raise AssertionError("not dispatched")', [
            port("run", "in", action=True), port("document", "in"), port("copy", "in"),
            port("metadata", "in", schema={})])
        settings = {"preconditions": json_value({"approved": True}), "in.manifest": text("parts")}
        output = ("op", "out.report")
        wires = [binding(output, ("sink", "document"), order=9, read="result"),
                 binding(output, ("archive", "copy"), order=2),
                 binding(output, ("sink", "copy"), order=2, read="result")]
        refs = graph.edit([
            add("op", report, settings), add("other", report, settings),
            add("archive", sink), add("sink", sink), add("later", sink),
            wires[0], binding(("op", "evidence"), ("sink", "metadata"), read="result"),
            binding(("other", "out.report"), ("archive", "document")), *wires[1:],
            {"kind": "route", "route": {"edge": "notify", "gate": None,
                "source": {"child": "op", "port": "$succeeded"},
                "target": {"child": "later", "port": "run"}}}])
        owner = runtime.inspect(graph.root)["body"]["definition"]
        original = graph.run(refs["op"])
        assert read(runtime, original, "out.report")["value"] == text("reports-v1: parts")
        closure = runtime.inspect(original)["body"]["closure"]
        graph.edit([{**wire, "kind": "disconnect"} for wire in wires] + [
            binding(output, ("later", "document"), read="result")])
        later = graph.run(refs["op"])
        assert read(runtime, later, "out.report")["value"] == text("reports-v1: parts")
        assert runtime.inspect(later)["body"]["closure"] != closure

        inspection = WorkspaceGraph(runtime)
        definition = consumers(inspection)
        selection = {"execution": original, "node": refs["op"], "port": "out.report"}
        reader = inspection.place(definition, settings={"request": json_value(selection)})
        expected = {"value": json_value({
            "execution": original, "closure": closure,
            "owner": {"node": graph.root, "definition": owner},
            "source": {"child": "op", "node": refs["op"], "definition": report, "port": "out.report"},
            "bindings": [
                {"child": "sink", "node": refs["sink"], "definition": sink,
                 "port": "document", "read": "result", "order": 9},
                {"child": "archive", "node": refs["archive"], "definition": sink,
                 "port": "copy", "read": "current", "order": 2},
                {"child": "sink", "node": refs["sink"], "definition": sink,
                 "port": "copy", "read": "result", "order": 2}]}),
            "sources": [{"kind": "definition", **item} for item in (owner, report, sink, definition)]}
        return reader, expected


def test_captured_output_consumers_survive_rewire_and_reopen(tmp_path, monkeypatch):
    provider = ReportProvider("reports-v1")
    reader, expected = prepare_reports(tmp_path, provider)
    assert len(provider.invocations) == 2
    with recorded_host(tmp_path, monkeypatch) as (server, paths):
        before = rows(server.runtime)
        loaded, inspected = [], []
        load, inspect = runtime_module.load_leaf, server.runtime.inspect

        def record_load(code, source):
            loaded.append(code["entrypoint"])
            return load(code, source)

        def record_inspect(ref):
            inspected.append(ref)
            return inspect(ref)

        monkeypatch.setattr(runtime_module, "load_leaf", record_load)
        monkeypatch.setattr(server.runtime, "inspect", record_inspect)
        actual = api(server, "POST", "/api/evaluate", {
            "port": {"node": reader, "port": "value"}, "frame": None})
        assert paths == ["/api/evaluate"]
        assert actual == expected
        assert loaded == ["execute_occurrence_consumers"]
        payload = expected["value"]["value"]
        assert inspected == [payload["execution"], payload["closure"]]
        assert rows(server.runtime) == before
    assert len(provider.invocations) == 2 and not provider.inspections and not provider.cancellations


def test_exposed_report_without_direct_wires_and_invalid_selections(tmp_path):
    with open_workspace(tmp_path) as runtime:
        graph = WorkspaceGraph(runtime)
        operation = ExternalOperation(ReportProvider("unused"), "report")
        report = graph.put(external_nodes.external_definition(
            installed_code(graph, external_nodes), operation, "report"))
        nested = graph.place(report_graph(runtime, graph.root, report))
        producer = runtime.inspect(nested)["body"]["children"]["provider"]
        marker = graph.place(graph.leaf(b'def execute(context, inputs): return {}', [
            port("run", "in", action=True), port("done", action=True)]))
        execution = graph.run(marker)
        assert runtime.inspect(execution)["body"]["status"] == "succeeded"
        definition = consumers(graph)
        selection = {"execution": execution, "node": producer, "port": "out.report"}

        def place(request):
            reader = graph.place(definition, settings={"request": json_value(request)})
            return {"node": reader, "port": "value"}

        empty = place(selection)
        invalid = [(place({**selection, **change}), expected) for change, expected in [
            ({"port": "in.manifest"}, "missing_port"), ({"port": "report"}, "missing_port"),
            ({"node": marker, "port": "done"}, "missing_port"),
            ({"node": graph.root}, "invalid_selection"), ({"node": empty["node"]}, "missing_reference"),
            ({"node": {**producer, "workspace": "foreign"}}, "missing_reference"),
            ({"execution": {**execution, "workspace": "foreign"}}, "missing_reference"),
            ({"execution": producer}, "missing_reference"), ({"node": {}}, "invalid_selection"),
            ({"port": ["out.report"]}, "invalid_selection"), ({"port": ""}, "invalid_selection"),
            ({"extra": True}, "invalid_selection")]]
        before = rows(runtime)
        payload = runtime.evaluate(empty)["value"]["value"]
        assert payload["owner"]["node"] == nested and payload["bindings"] == []
        for target, expected in invalid:
            failure = runtime.evaluate(target)
            assert set(failure) == {"error"} and failure["error"]["code"] == expected, failure
        assert rows(runtime) == before


def test_repeat_body_step_is_not_a_direct_wire(tmp_path):
    marker = tmp_path / "body.txt"
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        loop = repeat_graph(runtime, runtime.sources, marker, again=False)
        owner = runtime.inspect(loop)["body"]
        body = owner["children"]["body"]
        definition = runtime.inspect(body)["body"]["definition"]
        graph = WorkspaceGraph(runtime)
        execution = graph.run(loop, inputs={"seed": json_value({})})
        assert read(runtime, execution, "result")["value"] == text("finished")
        closure = runtime.inspect(execution)["body"]["closure"]
        outputs = consumers(graph)
        inputs = graph.put(occurrence_source.occurrence_wiring_definition(
            installed_code(graph, occurrence_source)))

        def select(reader, name):
            selection = {"execution": execution, "node": body, "port": name}
            node = graph.place(reader, settings={"request": json_value(selection)})
            return {"port": {"node": node, "port": "value"}, "frame": None}

        step = select(outputs, "step")
        unknown = select(outputs, "undeclared")
        carry = select(inputs, "carry")
        before = rows(runtime)

    with serving(workspace) as server:
        result = api(server, "POST", "/api/evaluate", step)
        assert result["value"] == json_value({
            "execution": execution, "closure": closure,
            "owner": {"node": loop, "definition": owner["definition"]},
            "source": {"child": "body", "node": body, "definition": definition, "port": "step"},
            "bindings": []})
        for request, code in [(unknown, "missing_port"), (carry, "invalid_selection")]:
            failure = api(server, "POST", "/api/evaluate", request, expected=400)
            assert failure["error"]["code"] == code
        assert rows(server.runtime) == before
    assert marker.read_text() == "body\n"


def test_oversized_consumer_list_fails_without_partial_result(tmp_path):
    with open_workspace(tmp_path) as runtime:
        graph = WorkspaceGraph(runtime)
        producer = graph.leaf(b'def execute(context, inputs): return {}')
        sink = graph.leaf(b'def execute(context, inputs): return {}', [
            {**port("items", "in"), "cardinality": "many"}])
        refs = graph.edit([add("source", producer), add("sink", sink)] + [
            binding(("source", "value"), ("sink", "items"), order=order) for order in range(160)])
        execution = graph.run(refs["source"])
        assert runtime.inspect(execution)["body"]["status"] == "succeeded"
        request = {"execution": execution, "node": refs["source"], "port": "value"}
        reader = graph.place(consumers(graph), settings={"request": json_value(request)})
        before = rows(runtime)
        failure = runtime.evaluate({"node": reader, "port": "value"})
        assert set(failure) == {"error"} and failure["error"]["code"] == "size_limit"
        assert rows(runtime) == before
