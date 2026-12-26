"""Follow historical report wiring through an installed, reopened workspace host."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from plaina import external_nodes, node_library, occurrence_source, runtime as runtime_module
from plaina.api import ApiError
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_catalog_workflow_ports import ReportProvider
from test_external_nodes import json_value, text
from test_host import api
from test_runtime import add, binding
from test_saved_output_schema_wire import installed_code, recorded_host
from test_saved_outputs import WorkspaceGraph, port, read, rows


def preparation(label):
    return (f'# manifest {label}\n'
            'def execute(context, inputs):\n'
            f'    return {{"value": {{"kind": "text", "value": "{label}"}}}}\n').encode()


def request(execution, node, name="in.manifest"):
    return {"execution": execution, "node": node, "port": name}


def test_trace_capture_after_rewire(tmp_path, monkeypatch):
    provider = ReportProvider("reports-v1")
    operation = ExternalOperation(provider, "report")
    with open_workspace(tmp_path, capabilities={"report": operation}) as runtime:
        graph = WorkspaceGraph(runtime)
        first = graph.leaf(preparation("A"), [port("value")], behavior="pure")
        second = graph.leaf(preparation("B"), [port("value")], behavior="pure")
        operation_code = installed_code(graph, external_nodes)
        report = graph.put(external_nodes.external_definition(operation_code, operation, "report"))
        wire = binding(("prep-a", "value"), ("op", "in.manifest"))
        refs = graph.edit([add("prep-a", first), add("prep-b", second),
                           add("op", report, {"preconditions": json_value({"approved": True})}), wire])
        for name in ("prep-a", "prep-b"):
            node = refs[name]
            graph.command("object.rename", {"target": node, "name": "Prepare manifest",
                "expected_revision": runtime.inspect(node)["body"]["metadata_revision"]})
            assert runtime.inspect(node)["body"]["name"] == "Prepare manifest"
        original_owner = runtime.inspect(graph.root)["body"]["definition"]
        original = graph.run(refs["op"])
        assert read(runtime, original, "out.report")["value"] == text("reports-v1: A")
        closure = runtime.inspect(original)["body"]["closure"]

        code = installed_code(graph, occurrence_source)
        wiring = graph.put(occurrence_source.occurrence_wiring_definition(code))
        trace = graph.place(wiring, key="trace", settings={
            "request": json_value(request(original, refs["op"]))})
        saved = graph.run(trace)
        retained = read(runtime, saved)
        assert retained == {"value": json_value({
            "execution": original, "closure": closure,
            "owner": {"node": graph.root, "definition": original_owner},
            "target": {"node": refs["op"], "definition": report, "child": "op", "port": "in.manifest"},
            "bindings": [{"child": "prep-a", "node": refs["prep-a"], "definition": first,
                          "port": "value", "read": "current", "order": 0,
                          "request": {"execution": original, "node": refs["prep-a"]}}]}),
            "sources": [{"kind": "definition", **definition}
                        for definition in (original_owner, report, first, wiring)]}

        graph.edit([{**wire, "kind": "disconnect"}, binding(("prep-b", "value"), ("op", "in.manifest"))])
        later_owner = runtime.inspect(graph.root)["body"]["definition"]
        assert later_owner != original_owner
        later = graph.run(refs["op"])
        override = graph.run(refs["op"], inputs={"in.manifest": text("manual")})
        assert read(runtime, later, "out.report")["value"] == text("reports-v1: B")
        assert read(runtime, override, "out.report")["value"] == text("reports-v1: manual")
        submitted = runtime.inspect(override)["body"]["inputs"]["in.manifest"]
        assert submitted["value"] == text("manual")
        capture, = submitted["sources"]
        assert capture["kind"] == "capture"
        assert runtime.read({"kind": "capture", "capture": capture["ref"]}) == submitted
        newer = [graph.place(wiring, settings={"request": json_value(request(run, refs["op"]))})
                 for run in (later, override)]
        select = graph.put(node_library.node_definition(installed_code(graph, node_library), "select"))
        graph.place(select, key="select", settings={"path": json_value(["bindings", 0, "request"])})
        reader = graph.place(graph.put(occurrence_source.occurrence_source_definition(code)), key="source")
        graph.wire("trace", "select", "input")
        graph.wire("select", "source")
        inspected = {runtime.inspect(item["ref"])["body"]["implementation"]["code"]["sha256"]
                     for item in (first, second, report)}
        calls = deepcopy(provider.invocations)
        assert [call["invocation_id"] for call in calls] == [run["object"] for run in (original, later, override)]

    with recorded_host(tmp_path, monkeypatch) as (server, paths):
        before = rows(server.runtime)
        loaded = []
        load = runtime_module.load_leaf

        def observe_load(code, source):
            loaded.append(code["sha256"])
            return load(code, source)

        monkeypatch.setattr(runtime_module, "load_leaf", observe_load)

        def preview(node, name="value"):
            return api(server, "POST", "/api/evaluate", {"port": {"node": node, "port": name}, "frame": None})

        assert api(server, "POST", "/api/read", {
            "kind": "execution_output", "execution": saved, "port": "value"}) == retained
        assert preview(trace) == retained
        source = preview(reader, "text")
        assert source["value"] == text(preparation("A").decode())
        assert source["value"]["value"].startswith("# manifest A")
        assert {"kind": "definition", **first} in source["sources"]
        identity = preview(reader, "identity")["value"]["value"]
        assert identity["node"] == refs["prep-a"] and identity["definition"] == first
        assert identity["execution"] == original and identity["closure"] == closure
        for node, run in zip(newer, (later, override), strict=True):
            observed = preview(node)
            assert observed["value"]["value"]["bindings"] == [{
                "child": "prep-b", "node": refs["prep-b"], "definition": second,
                "port": "value", "read": "current", "order": 0,
                "request": {"execution": run, "node": refs["prep-b"]}}]
            assert observed["sources"][:3] == [{"kind": "definition", **definition}
                                             for definition in (later_owner, report, second)]
        assert paths == ["/api/read"] + ["/api/evaluate"] * 5
        assert loaded and inspected.isdisjoint(loaded)
        assert rows(server.runtime) == before
    assert provider.invocations == calls and not provider.inspections and not provider.cancellations


def test_ordered_and_unbound_inputs_and_invalid_selections(tmp_path):
    with open_workspace(tmp_path) as runtime:
        graph = WorkspaceGraph(runtime)
        producer = graph.leaf(preparation("A"), [port("value")], behavior="pure")
        many = {**port("items", "in"), "cardinality": "many"}
        consumer = graph.leaf(b"def execute(context, inputs): return {}", [
            port("run", "in", action=True), many, port("unbound", "in"), port("output")])
        refs = graph.edit([add("one", producer), add("two", producer), add("sink", consumer),
                           binding(("one", "value"), ("sink", "items"), order=9),
                           binding(("two", "value"), ("sink", "items"), order=2, read="result")])
        marker = graph.place(graph.leaf(b"def execute(context, inputs): return {}"))
        run = graph.run(marker)
        code = installed_code(graph, occurrence_source)
        definition = graph.put(occurrence_source.occurrence_wiring_definition(code))
        trace = graph.place(definition)
        selection = request(run, refs["sink"], "items")

        def inspect_input(payload):
            saved = graph.run(trace, inputs={"request": json_value(payload)})
            return runtime.inspect(saved)["body"]

        result = inspect_input(selection)["outputs"]["value"]["value"]["value"]
        assert [(row["child"], row["node"], row["read"], row["order"]) for row in result["bindings"]] == [
            ("two", refs["two"], "result", 2), ("one", refs["one"], "current", 9)]
        empty = inspect_input({**selection, "port": "unbound"})
        assert empty["outputs"]["value"]["value"]["value"]["bindings"] == []
        for change, expected in [
                ({"port": "run"}, "missing_port"), ({"port": "output"}, "missing_port"),
                ({"port": "absent"}, "missing_port"),
                ({"node": trace}, "missing_reference"),
                ({"node": {**refs["sink"], "workspace": "elsewhere"}}, "missing_reference"),
                ({"execution": {**run, "workspace": "elsewhere"}}, "missing_reference"),
                ({"extra": True}, "invalid_selection"), ({"port": 1}, "invalid_selection"),
                ({"port": "x" * 65536}, "size_limit")]:
            failed = inspect_input({**selection, **change})
            assert failed["status"] == "failed" and failed["outputs"] is None
            assert failed["error"]["code"] == expected


def test_complete_observation_bounds_and_inconsistent_source(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        graph = WorkspaceGraph(runtime)
        producer = graph.leaf(preparation("A"), [port("value")], behavior="pure")
        consumer = graph.leaf(b"def execute(context, inputs): return {}", [
            port("run", "in", action=True), {**port("items", "in"), "cardinality": "many"}])
        refs = graph.edit([add("source", producer), add("sink", consumer),
                           binding(("source", "value"), ("sink", "items"))])
        run = graph.run(refs["sink"])
        closure = runtime.inspect(run)["body"]["closure"]
        trace = graph.place(graph.put(occurrence_source.occurrence_wiring_definition(
            installed_code(graph, occurrence_source))), settings={
                "request": json_value(request(run, refs["sink"], "items"))})
        inspect = runtime.inspect

        def damaged(ref):
            snapshot = inspect(ref)
            if ref == closure:
                graph_body = snapshot["body"]["nodes"][graph.root["object"]]["definition"]["implementation"]
                graph_body["bindings"].append(binding(("sink", "items"), ("sink", "items"), order=1)["binding"])
            return snapshot

        with monkeypatch.context() as patch:
            patch.setattr(runtime, "inspect", damaged)
            failure = runtime.evaluate({"node": trace, "port": "value"})
            assert set(failure) == {"error"} and failure["error"]["code"] == "integrity_error"
        graph.edit([binding(("source", "value"), ("sink", "items"), order=order) for order in range(1, 90)])
        large = graph.run(refs["sink"])
        assert runtime.inspect(large)["body"]["status"] == "succeeded"
        failed = graph.run(trace, inputs={"request": json_value(request(large, refs["sink"], "items"))})
        body = runtime.inspect(failed)["body"]
        assert body["outputs"] is None and body["error"]["code"] == "size_limit"
        inputs = {"request": {"value": json_value(request(run, refs["sink"], "items")),
                              "sources": [{"kind": "state", "ref": trace, "revision": "r" * 65536}]}}
        with pytest.raises(ApiError) as rejected:
            occurrence_source.execute_occurrence_wiring(SimpleNamespace(runtime=runtime), inputs)
        assert rejected.value.error["code"] == "size_limit"
