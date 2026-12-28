"""Measured enclosure, retained extraction and read-only browser recovery."""

from contextlib import closing
from copy import deepcopy
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from plaina import graph_bounds, graph_clipboard
from plaina.api import ApiError
from test_graph_bounds import artifact, databases, retained, submission, tagged
from test_host import api, serving
from test_runtime import JSON, add, binding, command, definition, edit, page, port, put


def report(result_x=430):
    output = {"id": "value", "label": "Value", "direction": "out"}
    incoming = {"id": "input", "label": "Input", "direction": "in"}
    graph = {"nodes": [
        {"id": "manifest", "label": "Manifest", "x": 20, "y": 30, "ports": [output],
         "metadata": {"file": "literal.json", "flags": [False, None]}},
        {"id": "operation", "label": "Operation", "x": 240, "y": 30, "ports": [incoming, output]},
        {"id": "result", "label": "Result", "x": result_x, "y": 30, "ports": [incoming]}],
        "edges": [{"id": "input", "source": {"node": "manifest", "port": "value"},
                   "target": {"node": "operation", "port": "input"}, "style": [1, None]},
                  {"id": "reply", "source": {"node": "operation", "port": "value"},
                   "target": {"node": "result", "port": "input"}}],
        "metadata": {"title": "Report"}}
    return {"graph": graph, "rect": [20, 30, 400, 90],
            "node_dimensions": {key: [180, 90] for key in ("result", "operation", "manifest")}}


def execute(payload, sources=None):
    return graph_bounds.execute_area_selection(None, {"request": {
        "value": tagged(payload), "sources": [] if sources is None else sources}})["value"]


def test_inclusive_order_detachment_and_empty_area():
    supplied = report(410)
    supplied["graph"]["nodes"].reverse()
    original = deepcopy(supplied)
    result = execute(supplied)
    assert result == tagged({"graph": original["graph"], "selected_node_ids": ["operation", "manifest"]})
    result["value"]["graph"]["edges"][-1]["target"]["port"] = "changed"
    assert supplied == original
    for rect, expected in [([20, 30, 400, 89.99], []), ([20.5, 30, 400, 90], ["operation"]),
                           ([20, 31, 400, 100], []), ([-10, -20, 600, 140], ["result", "operation", "manifest"])]:
        assert execute({**supplied, "rect": rect}) == tagged({"graph": original["graph"],
                                                             "selected_node_ids": expected})
    assert execute({**supplied, "graph": {"nodes": [], "edges": []}, "node_dimensions": {}}) == tagged({
        "graph": {"nodes": [], "edges": []}, "selected_node_ids": []})


def test_invalid_later_geometry_graph_and_sources_are_atomic():
    supplied = report()
    sizes = supplied["node_dimensions"]
    invalid = deepcopy(supplied)
    invalid["graph"]["edges"][-1]["target"]["node"] = "missing"
    cases = [invalid, None, {**supplied, "extra": 1}, {**supplied, "node_dimensions": {**sizes, "X": [1, 1]}},
             {**supplied, "node_dimensions": {key: sizes[key] for key in ("manifest", "operation")}}]
    cases.extend({**supplied, "rect": rect} for rect in (
        [0, 0, 0, 1], [True, 0, 1, 1], [0, 0, 1, float("inf")], [1, 0, 10**9, 1], [0, 1, 2]))
    cases.extend({**supplied, "node_dimensions": {**sizes, "result": size}} for size in (
        [True, 90], [180, -1], [180], [180, float("nan")], [10**9, 1], [1, 10**400], [1e-20, 1]))
    for payload in cases:
        original = deepcopy(payload)
        with pytest.raises(ApiError, match="Graph bounds request rejected"):
            execute(payload)
        assert payload == original
    source = {"kind": "state", "ref": {"workspace": "w", "object": "n"}, "revision": "s0"}
    for later, code in [({**source, "extra": True}, "invalid_command"),
                        ({**source, "revision": "x" * 65536}, "size_limit")]:
        with pytest.raises(ApiError) as failure:
            execute(supplied, [source, later])
        assert failure.value.error["code"] == code


def occurrences(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return sorted(json.loads(body)["command_id"] for body, in database.execute(
            "SELECT body FROM objects WHERE kind='execution'"))


def browser(server, directory, phase, cases):
    suite = Path(__file__).parent / "browser" / "test_workflow_area.mjs"
    config = directory / f"{phase}.json"
    config.write_text(json.dumps({"url": server.url.rstrip("/") + "/", "phase": phase, "cases": cases}),
                      encoding="utf-8")
    result = subprocess.run(["node", "--test", "--test-reporter=tap", str(suite)],
        env={**os.environ, "PLAINA_AREA_CASE": str(config)}, timeout=75,
        capture_output=True, text=True, encoding="utf-8",
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    print(result.stdout)
    assert result.returncode == 0 and "# pass 1" in result.stdout, result.stdout + result.stderr


def test_reopen_enclosed_report_branch(tmp_path, artifact):
    workspace = tmp_path / "workspace"
    cases = []
    evidence = []
    with serving(workspace) as server:
        runtime = server.runtime
        assert api(server)["artifact_sha256"] == artifact
        supplied = [report(430), report(410)]
        browser(server, tmp_path, "measure", [{"payload": payload} for payload in supplied])
        measurements = json.loads((tmp_path / "measurements.json").read_text(encoding="utf-8"))
        assert measurements == supplied
        root = page(runtime)
        producer = definition(runtime, runtime.sources, """
def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": state["value"]["value"]["request"]},
                      "sources": state["sources"]}}
""", [port("value", schema=JSON)], state={"schema": {"type": "object", "required": ["request"],
        "properties": {"request": {"type": "object"}}}, "initial": {"request": measurements[0]}})
        area_code = retained(runtime, root, graph_bounds)
        area = put(runtime, graph_bounds.area_selection_definition(area_code))
        published = runtime.inspect(area["ref"])
        assert published["revision"] == area["revision"]
        assert published["body"]["implementation"]["code"] == {**area_code, "entrypoint": "execute_area_selection"}
        selection = put(runtime, graph_clipboard.selection_definition(retained(runtime, root, graph_clipboard)))
        ports = {port["id"]: port for port in published["body"]["ports"]}
        selection_ports = runtime.inspect(selection["ref"])["body"]["ports"]
        assert ports["value"]["type"] == next(port["type"] for port in selection_ports if port["id"] == "request")
        assert ports["request"]["type"] == JSON and ports["run"]["type"] == {"type": "null"}
        assert published["body"]["execution"] == {"behavior": "pure", "effects": []}
        nodes = edit(runtime, root, [add("measurements", producer), add("area", area),
                                     add("selection", selection)])["refs"]
        edit(runtime, root, [binding(("measurements", "value"), ("area", "request")),
                             binding(("area", "value"), ("selection", "request"))])
        topology = runtime.inspect(root)["body"]
        assert occurrences(runtime) == []
        for position, payload in zip((430, 410), measurements, strict=True):
            if position == 410:
                command(runtime, "state.compare_set", {"instance": nodes["measurements"],
                        "expected_revision": "s0", "value": {"request": payload}})
            current = runtime.inspect(nodes["measurements"])["body"]["state_revision"]
            assert (current == "s0") == (position == 430)
            sources = [{"kind": "state", "ref": nodes["measurements"], "revision": current},
                       {"kind": "definition", **producer}]
            graph = payload["graph"]
            selected = tagged({"graph": graph, "selected_node_ids": ["manifest", "operation"]})
            extracted = tagged({"graph": {"nodes": graph["nodes"][:2], "edges": graph["edges"][:1]},
                                "excluded_edge_ids": ["reply"]})
            consumed = {"value": tagged(payload), "sources": sources}
            case = {"payload": payload}
            for name, declared, expected in [("area", area, selected), ("selection", selection, extracted)]:
                action = submission(runtime, nodes[name], f"{name}-{position}")
                receipt = api(server, "POST", "/api/command", action)
                assert receipt["disposition"] == "accepted" and receipt["error"] is None
                ref = receipt["refs"]["execution"]
                execution = api(server, "POST", "/api/inspect", ref)
                assert execution["body"]["status"] == "succeeded", execution["body"].get("error")
                assert execution["body"]["inputs"] == {"request": consumed}
                sources = [*sources, {"kind": "definition", **declared}]
                consumed = {"value": expected, "sources": sources}
                read = {"kind": "execution_output", "execution": ref, "port": "value"}
                assert api(server, "POST", "/api/read", read) == consumed
                case[name] = {"read": read, "expected": consumed}
                evidence.append((action, receipt, execution, read, consumed))
            state = runtime.read({"kind": "state_current", "instance": nodes["measurements"]})
            assert state["value"]["value"] == {"request": payload}
            cases.append(case)
        assert occurrences(runtime) == ["area-410", "area-430", "selection-410", "selection-430"]
        at_close = [api(server, "POST", "/api/inspect", read["execution"])
                    for _, _, _, read, _ in evidence]
        for snapshot, (_, _, original, _, _) in zip(at_close, evidence, strict=True):
            assert snapshot == {**original, "cursor": at_close[-1]["cursor"]}

    with serving(workspace) as reopened:
        before = databases(workspace)
        for snapshot, (_, _, _, read, expected) in zip(at_close, evidence, strict=True):
            assert api(reopened, "POST", "/api/inspect", read["execution"]) == snapshot
            assert api(reopened, "POST", "/api/read", read) == expected
        browser(reopened, tmp_path, "readback", cases)
        assert databases(workspace) == before
        for action, receipt, execution, read, expected in evidence:
            assert api(reopened, "POST", "/api/command", action) == receipt
        assert occurrences(reopened.runtime) == ["area-410", "area-430", "selection-410", "selection-430"]
        assert reopened.runtime.inspect(root)["body"] == topology
        assert databases(workspace) == before
