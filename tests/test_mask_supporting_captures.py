"""Use retained scores to select corresponding entries in a captured manifest."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from plaina import capture_nodes, external_nodes, json_mask, json_threshold, node_library, saved_outputs
from plaina.api import ApiError
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_external_nodes import Provider
from test_host import api, inspect, play, serving
from test_json_pointer import code, rows, tagged
from test_report_pointer_path import captured_text, definition_source
from test_retain_report_file import graph_edit, preview
from test_runtime import add, binding, command, edit, page, put, saved, submit
from test_saved_outputs import JSON


SCORES = [2, 12, 2, 12]
FILES = ["a.txt", "b.txt", "c.txt", "d.txt"]


def test_decisions_keep_positions_and_exact_comparisons():
    boundary = 2**200
    values = [boundary - 1, boundary, boundary + 1, boundary + 1]
    decisions = json_threshold.threshold_decisions(values, [], float(boundary), "gt")
    assert decisions == [False, False, True, True]
    assert all(type(item) is bool for item in decisions)
    assert json_mask.mask_values(["a", "b", "c", "c"], decisions) == ["c", "c"]
    assert json_threshold.threshold_values(values, [], float(boundary), "gt") == values[2:]
    records = [{"x": ["Z"]}, {"x": ["a"]}]
    assert json_threshold.threshold_decisions(records, ["x", 0], "Z", "le") == [True, False]
    assert json_threshold.threshold_decisions([], [], 0, "lt") == []


@pytest.mark.parametrize("later, error", [
    ({}, "invalid_selection"), ({"score": "12"}, "invalid_selection"),
    ({"score": True}, "invalid_selection"), ({"score": 2, "unused": "\udfff"}, "invalid_utf8"),
    ({"score": 2, "unused": "x" * 65536}, "size_limit"),
])
def test_bad_later_row_refuses_the_entire_array(later, error):
    with pytest.raises(ApiError) as refused:
        json_threshold.threshold_decisions([{"score": 12}, later], ["score"], 10, "ge")
    assert refused.value.error["code"] == error


class ReportProvider(Provider):
    def __init__(self):
        super().__init__()
        self.description["outputs"] = {"scores": JSON, "bad": JSON}

    def invoke(self, request):
        self.calls.append(request)
        return {**self.observation(request, "succeeded"), "outputs": {
            "scores": {"value": tagged(SCORES), "sources": []},
            "bad": {"value": tagged([2, 12, 2, "12"]), "sources": []}}}


def capture_manifest(runtime, root, name, names):
    content = json.dumps(names)
    file = command(runtime, "file.create", {"owner": root, "relative_path": name,
        "content": content, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    digest = hashlib.sha256(content.encode()).hexdigest()
    return {"kind": "capture", "ref": capture, "revision": digest, "sha256": digest, "encoding": "utf-8"}


def comparison(limit):
    return {"path": tagged([]), "threshold": tagged(limit), "relation": tagged("ge", "text")}


def prepare(workspace, provider):
    operation = ExternalOperation(provider, "transform")
    with open_workspace(workspace, capabilities={"tool": operation}) as runtime:
        root = page(runtime)
        producer = put(runtime, external_nodes.external_definition(
            code(runtime, root, external_nodes), operation, "tool"))
        settings = {"preconditions": tagged({"authorized": True})}
        tool = edit(runtime, root, [add("tool", producer, settings)])["refs"]["tool"]
        receipt = submit(runtime, tool, "measure", {"in.text": tagged("inspect", "text")})
        execution = receipt["refs"]["execution"]
        original = runtime.inspect(execution)["body"]
        assert original["status"] == "succeeded" and original["definition"] == producer
        job = captured_text(runtime, {"value": tagged("inspect", "text"), "sources": []},
                            original["inputs"]["in.text"])
        report = {"value": tagged(SCORES), "sources": job["sources"] + [definition_source(producer)]}
        assert saved(runtime, receipt, "out.scores") == report

        full = capture_manifest(runtime, root, "manifest.json", FILES)
        short = capture_manifest(runtime, root, "short.json", FILES[:-1])
        reader = put(runtime, saved_outputs.saved_output_definition(code(runtime, root, saved_outputs), "json"))
        manifest = put(runtime, capture_nodes.capture_definition(code(runtime, root, capture_nodes), "text"))
        decode = put(runtime, node_library.node_definition(code(runtime, root, node_library), "decode_json"))
        pinned = code(runtime, root, json_threshold)
        declaration = json_threshold.threshold_decisions_definition(pinned)
        assert declaration["ports"] == json_threshold.threshold_definition(pinned)["ports"]
        assert declaration["execution"] == {"behavior": "pure", "effects": []}
        assert declaration["implementation"]["code"] == {**pinned, "entrypoint": "execute_threshold_decisions"}
        decisions = put(runtime, declaration)
        mask = put(runtime, json_mask.mask_definition(code(runtime, root, json_mask)))
        nodes = edit(runtime, root, [
            add("scores", reader, {"request": tagged({"execution": execution, "port": "out.scores"})}),
            add("manifest", manifest, {"capture": tagged(full["ref"], "capture")}),
            add("decode", decode), add("decisions", decisions, comparison(10)), add("mask", mask),
            binding(("scores", "value"), ("decisions", "input")),
            binding(("manifest", "value"), ("decode", "input")),
            binding(("decode", "value"), ("mask", "input")),
            binding(("decisions", "value"), ("mask", "mask"))])["refs"]
        scores = {"value": tagged(SCORES), "sources": report["sources"] + [definition_source(reader)]}
        files = {"value": tagged(FILES), "sources": [full, definition_source(manifest), definition_source(decode)]}
        return SimpleNamespace(root=root, nodes=nodes, execution=execution, original=original,
                               scores=scores, files=files, short=short, full=full, decisions=decisions, mask=mask)


def preview_selection(server, graph, wire, result):
    posts = []

    class Trace(server.RequestHandlerClass):
        def do_POST(self):
            posts.append(self.path)
            super().do_POST()

    before = rows(server.runtime)
    assert preview(server, graph.nodes["decisions"]) == wire
    with patch.object(server, "RequestHandlerClass", Trace):
        assert preview(server, graph.nodes["mask"]) == result
    assert posts == ["/api/evaluate"]
    assert rows(server.runtime) == before
    directory = server.runtime.sources.storage / "files"
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == {
        "manifest.json": json.dumps(FILES).encode(), "short.json": json.dumps(FILES[:-1]).encode()}


def retain_selection(server, graph, limit, flags, selected):
    decision_source = definition_source(graph.decisions)
    wire = {"value": tagged(flags), "sources": graph.scores["sources"] + [decision_source]}
    result = {"value": tagged(selected),
              "sources": graph.files["sources"] + wire["sources"] + [definition_source(graph.mask)]}
    preview_selection(server, graph, wire, result)

    decision_run = play(server, graph.nodes["decisions"], f"decide-{limit}")["refs"]["execution"]
    inputs = {name: {"value": value, "sources": []} for name, value in comparison(limit).items()}
    inputs["input"] = graph.scores
    consumed = inspect(server, decision_run)["body"]["inputs"]["relation"]
    inputs["relation"] = captured_text(server.runtime, inputs["relation"], consumed)
    retained = {"value": tagged(flags),
                "sources": graph.scores["sources"] + consumed["sources"] + [decision_source]}
    mask_run = play(server, graph.nodes["mask"], f"select-{limit}")["refs"]["execution"]
    return [(decision_run, graph.decisions, inputs, retained),
            (mask_run, graph.mask, {"input": graph.files, "mask": wire}, result)]


def check_history(server, execution, definition, inputs, output):
    body = inspect(server, execution)["body"]
    assert body["status"] == "succeeded" and body["definition"] == definition
    assert body["inputs"] == inputs and body["outputs"] == {"value": output}
    assert api(server, "POST", "/api/read", {
        "kind": "execution_output", "execution": execution, "port": "value"}) == output


def exercise(workspace):
    provider = ReportProvider()
    graph = prepare(workspace, provider)
    nodes = graph.nodes
    with serving(workspace) as server:
        history = retain_selection(server, graph, 10, [False, True, False, True], ["b.txt", "d.txt"])
        graph_edit(server, graph.root, [{"kind": "settings", "child": "manifest",
                                        "settings": {"capture": tagged(graph.short["ref"], "capture")}}])
        assert preview(server, nodes["decode"])["value"] == tagged(FILES[:-1])
        assert preview(server, nodes["mask"], expected=400)["error"]["code"] == "invalid_selection"
        graph_edit(server, graph.root, [{"kind": "settings", "child": "scores",
            "settings": {"request": tagged({"execution": graph.execution, "port": "out.bad"})}}])
        assert preview(server, nodes["decisions"], expected=400)["error"]["code"] == "invalid_selection"
        graph_edit(server, graph.root, [
            {"kind": "settings", "child": "manifest", "settings": {"capture": tagged(graph.full["ref"], "capture")}},
            {"kind": "settings", "child": "scores",
             "settings": {"request": tagged({"execution": graph.execution, "port": "out.scores"})}},
            {"kind": "settings", "child": "decisions", "settings": comparison(13)}])
        history += retain_selection(server, graph, 13, [False] * 4, [])

    with serving(workspace) as server:
        before = rows(server.runtime)
        assert preview(server, nodes["mask"])["value"] == tagged([])
        assert inspect(server, graph.execution)["body"] == graph.original
        assert api(server, "POST", "/api/read", {"kind": "execution_output", "execution": graph.execution,
                   "port": "out.scores"}) == graph.original["outputs"]["out.scores"]
        for entry in history:
            check_history(server, *entry)
        assert rows(server.runtime) == before
    assert (len(provider.calls), provider.reads, provider.cancels) == (1, [], [])


def test_mask_supporting_captures(tmp_path):
    source = Path(__file__).resolve().parents[1] / "src/plaina/json_threshold.py"
    if Path(json_threshold.__file__).resolve() == source:
        from test_base64_nodes import install_candidate

        target = install_candidate(tmp_path / "wheel")
        subprocess.run([sys.executable, "-B", __file__, tmp_path / "workspace"], cwd=tmp_path,
                       env={**os.environ, "PYTHONPATH": str(target)}, timeout=90, check=True,
                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    else:
        exercise(tmp_path / "workspace")


if __name__ == "__main__":
    exercise(Path(sys.argv[1]))
