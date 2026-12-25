"""Select complete saved reports without confusing missing fields with nulls."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from plaina import external_nodes, json_mask, json_projection, node_library, saved_outputs, text
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_external_nodes import Provider, json_value
from test_host import api, command, inspect, play, serving
from test_json_projection import install_candidate
from test_retain_report_file import graph_edit, preview
from test_run_history import durable_rows
from test_runtime import add, binding
from test_saved_outputs import JSON, WorkspaceGraph, selection


REPORTS = [{"job": "A", "report": {"result": None}}, {"job": "B", "report": {}},
           {"job": "C", "report": {"result": False}}, {"job": "D", "report": {"result": 0}}]
PATH = ["report", "result"]
DECISIONS = [True, False, True, True]


def test_literal_paths_empty_values_and_wrong_containers():
    rows = [{"a.b": [value]} for value in (None, False, 0, "", [], {})]
    rows.extend([{"a": {"b": [1]}}, {"a.b": []}, {"a.b": {"0": 2}}, None])
    result = json_projection.project_presence(rows, ["a.b", 0])
    assert result == [True] * 6 + [False] * 4 and all(type(item) is bool for item in result)
    assert json_projection.project_presence([None] * 1024, []) == [True] * 1024
    assert json_projection.project_presence([], [0] * 32) == []
    assert json_projection.project_presence([{"handle": None}, {}], ["handle"]) == [True, False]


def test_validate_unused_data_and_complete_path_before_selecting():
    for rows, path, code in [([], ["missing", True], "invalid_command"),
                             ([{}], ["missing", -1], "invalid_command"),
                             ({}, [], "invalid_command"), ([], "field", "invalid_command"),
                             ([{}, {"unused": float("nan")}], PATH, "invalid_command"),
                             ([{"unused": "\udfff"}], PATH, "invalid_utf8"),
                             ([None] * 1025, [], "size_limit"), ([], [0] * 33, "size_limit"),
                             (["x" * 65510], PATH, "size_limit"), ([[0] * 16384], [], "size_limit")]:
        with pytest.raises(ApiError) as refused:
            json_projection.project_presence(rows, path)
        assert refused.value.error["code"] == code


class Reports(Provider):
    def __init__(self):
        super().__init__()
        self.description["outputs"] = {"reports": JSON, "empty": JSON}

    def invoke(self, request):
        self.calls.append(request)
        result = self.observation(request, "succeeded")
        result["outputs"] = {name: {"value": json_value(rows), "sources": []}
                             for name, rows in [("reports", REPORTS), ("empty", [])]}
        return result


def settings(child, **values):
    return {"kind": "settings", "child": child, "settings": values}


def read(server, execution, port="value"):
    return api(server, "POST", "/api/read", {"kind": "execution_output", **selection(execution, port)})


def exercise(workspace):
    provider = Reports()
    operation = ExternalOperation(provider, "transform")
    with open_workspace(workspace, capabilities={"tool": operation}) as runtime:
        graph = WorkspaceGraph(runtime)
        database = runtime.workspace.database
        producer = graph.put(external_nodes.external_definition(graph.code(external_nodes), operation, "tool"))
        tool = graph.place(producer, settings={"preconditions": json_value({"authorized": True})})
        execution = graph.run(tool, inputs={"in.text": {"kind": "text", "value": "jobs"}})
        original = runtime.inspect(execution)["body"]
        reports = original["outputs"]["out.reports"]
        assert reports["value"] == json_value(REPORTS) and len(provider.calls) == 1
        selector = selection(execution, "out.reports")
        literal = graph.put(text_definition(graph.code(text)))
        decode = graph.put(node_library.node_definition(graph.code(node_library), "decode_json"))
        reader = graph.put(saved_outputs.saved_output_definition(graph.code(saved_outputs), "json"))
        code = graph.code(json_projection)
        presence = graph.put(json_projection.presence_definition(code))
        optional = graph.put(json_projection.projection_or_definition(code))
        mask = graph.put(json_mask.mask_definition(graph.code(json_mask)))
        nodes = graph.edit([
            add("choice", literal, initial={"text": json.dumps(selector)}),
            add("selector", decode), add("saved", reader),
            binding(("choice", "value"), ("selector", "input")),
            add("projection", presence, {"path": json_value(["report", True])}),
            add("optional", optional, {"path": json_value(PATH), "fallback": json_value(None)}),
            add("mask", mask), binding(("selector", "value"), ("saved", "request")),
            *[binding(("saved", "value"), (child, "input")) for child in ("projection", "optional", "mask")],
            binding(("projection", "presence"), ("mask", "mask"))])

    with serving(workspace) as server:
        assert preview(server, nodes["mask"], expected=400)["error"]["code"] == "invalid_command"
        graph_edit(server, graph.root, [settings("projection", path=json_value(PATH))])
        assert preview(server, nodes["optional"])["value"] == json_value([None, None, False, 0])
        decisions = preview(server, nodes["projection"], "presence")
        selected = preview(server, nodes["mask"])
        assert decisions["value"] == json_value(DECISIONS)
        assert json.dumps(selected["value"], sort_keys=True) == json.dumps(
            json_value([REPORTS[0], REPORTS[2], REPORTS[3]]), sort_keys=True)
        selector_sources = [{"kind": "state", "ref": nodes["choice"], "revision": "s0"},
                            {"kind": "definition", **literal}, {"kind": "definition", **decode}]
        inputs = {"value": json_value(REPORTS), "sources": reports["sources"] + selector_sources + [
            {"kind": "definition", **reader}]}
        assert decisions["sources"] == inputs["sources"] + [{"kind": "definition", **presence}]
        assert selected["sources"] == decisions["sources"] + [{"kind": "definition", **mask}]
        retained = {key: play(server, nodes[key], "keep-" + key)["refs"]["execution"]
                    for key in ("selector", "saved", "projection", "mask")}
        other = selection(execution, "out.empty")
        assert command(server, "state.compare_set", {"instance": nodes["choice"], "expected_revision": "s0",
                       "value": {"text": json.dumps(other)}})["error"] is None
        assert preview(server, nodes["mask"])["value"] == json_value([])

    before = durable_rows(database)
    posts = []
    with serving(workspace) as server:
        class Trace(server.RequestHandlerClass):
            def do_POST(self):
                posts.append(self.path)
                super().do_POST()

        server.RequestHandlerClass = Trace
        assert read(server, retained["selector"])["value"] == json_value(selector)
        assert read(server, retained["saved"]) == inputs
        assert read(server, retained["projection"], "presence") == decisions
        assert read(server, retained["mask"]) == selected
        assert read(server, execution, "out.reports") == reports
        assert inspect(server, execution)["body"] == original
        assert inspect(server, retained["saved"])["body"]["inputs"]["request"] == {
            "value": json_value(selector), "sources": selector_sources}
        assert inspect(server, retained["projection"])["body"]["inputs"] == {
            "input": inputs, "path": {"value": json_value(PATH), "sources": []}}
        assert inspect(server, retained["mask"])["body"]["inputs"] == {"input": inputs, "mask": decisions}
        assert preview(server, nodes["projection"], "presence")["value"] == json_value([])
    assert posts == ["/api/read"] * 5 + ["/api/inspect"] * 4 + ["/api/evaluate"]
    assert durable_rows(database) == before
    assert len(provider.calls) == 1 and provider.reads == provider.cancels == []


def test_select_present_report_fields(tmp_path):
    source = Path(__file__).resolve().parents[1] / "src/plaina/json_projection.py"
    if Path(json_projection.__file__).resolve() == source:
        target, _ = install_candidate(tmp_path)
        subprocess.run([sys.executable, "-B", __file__, tmp_path / "workspace"], check=True,
                       cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(target)}, timeout=90,
                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    else:
        assert source.read_bytes() == Path(json_projection.__file__).read_bytes()
        exercise(tmp_path / "workspace")


if __name__ == "__main__":
    exercise(Path(sys.argv[1]))
