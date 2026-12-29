"""Data-only paste proposals and adoption across real installed workspace tabs."""

from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

from plaina import graph_clipboard as clipboard
from plaina.api import ApiError
from plaina.host import WorkspaceServer
from plaina.serialization import encode_json

if __name__ != "__main__":
    import pytest
    from test_graph_selection_node import A, AB, B, C, OBJECT, SELF, request, tagged
    from test_package import installed_package


def observed(value):
    return {"value": tagged(value), "sources": []}


def inputs():
    selection = clipboard.execute_selection(None, {"request": observed(request())})["value"]
    return {"selection": {"value": selection, "sources": []}, "request": observed({
        "destination": deepcopy({"nodes": [C], "edges": [SELF], "view": {"zoom": 2}}),
        "node_ids": {"b": "second", "a": "first"}, "edge_ids": {"a": "wire"},
        "offset": {"x": 10, "y": 20}})}


def test_crossings_stay_excluded_and_only_corrected_proposal_is_adopted():
    supplied = inputs()
    payload = supplied["request"]["value"]["value"]
    destination = payload["destination"]
    payload["edge_ids"]["a"] = "c"
    before = deepcopy(supplied)
    with pytest.raises(ApiError, match="id_collision"):
        clipboard.execute_paste(None, supplied)
    assert supplied == before
    payload["edge_ids"]["a"] = "wire"
    expected = {"nodes": [C, {**A, "id": "first", "x": 7.75, "y": 23.5},
                          {**B, "id": "second", "x": 21, "y": 19.5}],
                "edges": [SELF, {**AB, "id": "wire", "source": {**AB["source"], "node": "first"},
                                 "target": {**AB["target"], "node": "second"}}], "view": {"zoom": 2}}
    proposal = clipboard.execute_paste(None, supplied)
    assert proposal == {"value": tagged({"graph": expected, "excluded_edge_ids": ["enter", "leave"],
        "node_ids": {"a": "first", "b": "second"}, "edge_ids": {"a": "wire"}})}
    assert destination == before["request"]["value"]["value"]["destination"]
    destination = proposal["value"]["value"]["graph"]
    destination["nodes"][1]["value"]["flags"].clear()
    proposal["value"]["value"]["node_ids"].clear()
    proposal["value"]["value"]["excluded_edge_ids"].clear()
    assert supplied == inputs()


def test_exact_observations_maps_crossings_and_coordinates():
    for port, changes in [
        ("selection", {"excluded_edge_ids": ["a"]}), ("selection", {"excluded_edge_ids": ["x", "x"]}),
        ("selection", {"excluded_edge_ids": [False]}), ("selection", {"excluded_edge_ids": "enter"}),
        ("selection", {"extra": None}), ("request", {"id_factory": "not executable"}),
        ("request", {"node_ids": {"a": "first"}}), ("request", {"edge_ids": {}}),
        ("request", {"edge_ids": {"a": "wire", "enter": "outside"}}),
        ("request", {"node_ids": {"a": "one", "b": "one"}}),
        ("request", {"edge_ids": {"a": "first"}}), ("request", {"edge_ids": {"a": "leave"}}),
        ("request", {"edge_ids": {"a": "a"}}), ("request", {"edge_ids": {"a": []}}),
        ("request", {"offset": {"x": 1_000_000_000, "y": 0}}),
    ]:
        supplied = inputs()
        supplied[port]["value"]["value"].update(changes)
        original = deepcopy(supplied)
        with pytest.raises(ApiError) as failure:
            clipboard.execute_paste(None, supplied)
        assert failure.value.error["code"] == "invalid_result", changes
        assert supplied == original
    supplied = inputs()
    supplied["selection"]["sources"] = [{}]
    with pytest.raises(ApiError):
        clipboard.execute_paste(None, supplied)


def test_rejects_executable_data_and_impossible_crossing_count():
    def forbidden(*args):
        pytest.fail("Data supplied an allocator")

    supplied = inputs()
    supplied["request"]["value"]["value"]["node_ids"]["a"] = forbidden
    with pytest.raises(ApiError, match="unsupported_type"):
        clipboard.execute_paste(None, supplied)
    supplied = inputs()
    copied = supplied["selection"]["value"]["value"]
    copied["excluded_edge_ids"] = [str(index) for index in range(clipboard.MAX_EDGES)]
    with pytest.raises(ApiError, match="graph_limit"):
        clipboard.execute_paste(None, supplied)


def test_input_and_returned_map_budgets_include_more_than_the_graph():
    supplied = inputs()
    payload = supplied["request"]["value"]["value"]
    graph = payload["destination"]
    graph["padding"] = "x" * (clipboard.GRAPH_LIMITS.max_bytes - len(encode_json(supplied)))
    encode_json(graph, limits=clipboard.GRAPH_LIMITS)
    with pytest.raises(ApiError, match="byte_limit"):
        clipboard.execute_paste(None, supplied)
    payload["node_ids"] = {"a": "1" * 256, "b": "2" * 256}
    payload["edge_ids"] = {"a": "3" * 256}
    graph["padding"] = ""
    pasted = clipboard.paste_selection(graph, supplied["selection"]["value"]["value"]["graph"],
        id_factory=lambda kind, old: payload[kind + "_ids"][old], offset=payload["offset"])
    graph["padding"] = pasted.graph["padding"] = "x" * (clipboard.GRAPH_LIMITS.max_bytes - len(encode_json(pasted.graph)))
    encode_json(supplied, limits=clipboard.GRAPH_LIMITS)
    encode_json(pasted.graph, limits=clipboard.GRAPH_LIMITS)
    with pytest.raises(ApiError, match="byte_limit") as failure:
        clipboard.execute_paste(None, supplied)
    assert failure.value.error["code"] == "size_limit"


def test_paste_definition_matches_the_selection_wire():
    code = {"entrypoint": "original", "source": {"object": "capture"}}
    definition = clipboard.paste_definition(code)
    assert definition["execution"] == {"behavior": "pure", "effects": []}
    assert definition["ports"] == [
        {"id": "run", "direction": "in", "cardinality": "one", "mode": "action", "type": {"type": "null"}},
        *[{"id": key, "direction": direction, "cardinality": "one", "mode": "value", "type": OBJECT}
          for key, direction in [("selection", "in"), ("request", "in"), ("value", "out")]]]
    assert definition["implementation"]["code"]["entrypoint"] == "execute_paste"
    definition["implementation"]["code"]["source"].clear()
    assert code == {"entrypoint": "original", "source": {"object": "capture"}}


def test_paste_across_real_tabs(installed_package, tmp_path):
    python, scratch, extracted, _ = installed_package
    result = subprocess.run(
        ["node", "--test", "--test-reporter=tap", extracted / "tests/browser/test_graph_paste_tabs.mjs"],
        cwd=scratch, env={**os.environ, "PLAINA_PYTHON": str(python), "PLAINA_TEST_TMPDIR": str(tmp_path)},
        capture_output=True, text=True, encoding="utf-8", timeout=100,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    print(result.stdout, result.stderr)
    assert result.returncode == 0
    assert "# pass 1\n" in result.stdout and "# skipped 0\n" in result.stdout


def publish(runtime):
    def command(identity, operation, **args):
        receipt = runtime.invoke({"op": operation, "args": args, "id": identity})
        assert receipt["disposition"] == "accepted", receipt
        return receipt["refs"]

    root = command("compose", "composition.create", name="Reuse notes")["composition"]
    path = Path(clipboard.__file__)
    assert path.is_relative_to(sys.prefix)
    assert path.read_bytes() == (Path(__file__).parents[1] / "src/plaina/graph_clipboard.py").read_bytes()
    file = command("reference", "file.reference", owner=root, path=str(path))["file"]
    capture = command("capture", "source.capture", file=file)["capture"]
    code = {"source": capture, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}
    definitions = {}
    for key, factory in [("selection", clipboard.selection_definition), ("paste", clipboard.paste_definition)]:
        ref = command(key, "definition.put", body=factory(code))["definition"]
        definitions[key] = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}
    return {"root": root, "definitions": definitions, "code": code}


@contextmanager
def serving(workspace):
    with WorkspaceServer(workspace, port=0) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    workspace = Path(sys.argv[1]) / "workspace"
    with serving(workspace) as host:
        print(json.dumps({"url": host.url, **publish(host.runtime)}), flush=True)
        if sys.stdin.readline().strip() != "reopen":
            sys.exit(0)
    with serving(workspace) as host:
        print(json.dumps({"url": host.url}), flush=True)
        sys.stdin.readline()
