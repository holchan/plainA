"""Snap a decoded presentation as a unit through the installed workspace host."""

from copy import deepcopy
from hashlib import sha256
from importlib.metadata import distribution
import json
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest

from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.graph_clipboard import ClipboardError, GRAPH_LIMITS, MAX_COORDINATE
from plaina.graph_snap import branch_snap_definition, execute_branch_snap, snap_branch
from plaina.node_library import node_definition
from plaina.serialization import encode_json
from test_capture_nodes import installed_code, request
from test_graph_selection_node import databases, records, tagged
from test_host import api, command, inspect, serving
from test_runtime import add, binding, edit, page, put


GRAPH = {
    "nodes": [
        {"id": "prepare", "label": "Prepare", "x": 14, "y": 80,
         "ports": [{"id": "out", "label": "Request", "direction": "out"}]},
        {"id": "report", "label": "Report", "x": 199, "y": 80,
         "ports": [{"id": "in", "label": "Input", "direction": "in"}]},
        {"id": "note", "label": "Review first", "x": 13, "y": 221, "ports": [],
         "metadata": {"file": {"$ref": "notes.txt"}}},
    ],
    "edges": [{"id": "request", "source": {"node": "prepare", "port": "out", "slot": 1},
               "target": {"node": "report", "port": "in", "labels": ["original"]}}],
    "viewport": {"zoom": 0.75, "x": 25, "y": -30},
}
REQUEST = {"graph": GRAPH, "selected_node_ids": ["report", "prepare"],
           "anchor_id": "prepare", "spacing": 20, "origin": [0, 0]}
PROPOSAL = {**GRAPH, "nodes": [{**GRAPH["nodes"][0], "x": 20},
                              {**GRAPH["nodes"][1], "x": 205}, GRAPH["nodes"][2]]}


def wire(runtime):
    receipt = json.loads(distribution("plaina").read_text("direct_url.json"))
    wheel = Path(url2pathname(urlsplit(receipt["url"]).path))
    assert sha256(wheel.read_bytes()).hexdigest() == runtime.describe()["artifact_sha256"]
    root = page(runtime)
    library = installed_code(runtime, root, "plaina.node_library")
    code = installed_code(runtime, root, "plaina.graph_snap")
    bodies = {"text": text_definition(installed_code(runtime, root, "plaina.text")),
              "decode": node_definition(library, "decode_json"),
              "snap": branch_snap_definition(code), "select": node_definition(library, "select")}
    definitions = {name: put(runtime, body) for name, body in bodies.items()}
    snap = runtime.inspect(definitions["snap"]["ref"])["body"]
    assert snap["execution"] == {"behavior": "pure", "effects": []}
    assert snap["implementation"]["code"] == {**code, "entrypoint": "execute_branch_snap"}
    nodes = edit(runtime, root, [
        add("text", definitions["text"], initial={"text": json.dumps(REQUEST)}),
        add("decode", definitions["decode"]), add("snap", definitions["snap"]),
        add("select", definitions["select"], {"path": tagged(["nodes", 1, "x"])}),
        binding(("text", "value"), ("decode", "input")),
        binding(("decode", "value"), ("snap", "request")),
        binding(("snap", "value"), ("select", "input")),
    ])["refs"]
    return root, nodes, definitions


def change(server, text, value):
    revision = inspect(server, text)["body"]["state_revision"]
    result = command(server, "state.compare_set", {"instance": text, "expected_revision": revision,
                                                    "value": {"text": json.dumps(value)}})
    assert result["disposition"] == "accepted"


def preview(server, node, status=200):
    return api(server, "POST", "/api/evaluate", {"port": {"node": node, "port": "value"},
                                                  "frame": None}, expected=status)


def test_snap_workflow_branch(tmp_path, monkeypatch):
    with serving(tmp_path) as server:
        runtime = server.runtime
        root, nodes, definitions = wire(runtime)
        topology = inspect(server, root)
        overflow = deepcopy(REQUEST)
        overflow["graph"]["nodes"][1]["x"] = MAX_COORDINATE
        for invalid, reason in [({**REQUEST, "anchor_id": "note"}, "invalid_anchor"),
                                (overflow, "invalid_position")]:
            change(server, nodes["text"], invalid)
            before = databases(tmp_path)
            refused = preview(server, nodes["snap"], 400)
            assert set(refused) == {"error"}
            assert refused["error"]["code"] == "invalid_result"
            assert reason in refused["error"]["message"]
            assert databases(tmp_path) == before

        change(server, nodes["text"], REQUEST)
        revision = inspect(server, nodes["text"])["body"]["state_revision"]
        sources = [{"kind": "state", "ref": nodes["text"], "revision": revision},
                   {"kind": "definition", **definitions["text"]},
                   {"kind": "definition", **definitions["decode"]}]
        output = {"value": tagged(PROPOSAL), "sources": [*sources, {"kind": "definition", **definitions["snap"]}]}
        before = databases(tmp_path)
        posts = []

        class Trace(server.RequestHandlerClass):
            def do_POST(self):
                posts.append(self.path)
                super().do_POST()

        with monkeypatch.context() as trace:
            trace.setattr(server, "RequestHandlerClass", Trace)
            assert preview(server, nodes["snap"]) == output
        assert posts == ["/api/evaluate"]
        assert preview(server, nodes["select"])["value"] == tagged(205)
        assert databases(tmp_path) == before
        assert records(runtime) == {}

        run = request(runtime, nodes["snap"], "keep-proposal")
        accepted = api(server, "POST", "/api/command", run)
        assert accepted["disposition"] == "accepted"
        execution = accepted["refs"]["execution"]
        evidence = inspect(server, execution)["body"]
        assert evidence["status"] == "succeeded" and evidence["dispatch"] == "not_dispatched"
        assert evidence["inputs"] == {"request": {"value": tagged(REQUEST), "sources": sources}}
        assert evidence["outputs"] == {"value": output}
        assert evidence["definition"] == definitions["snap"]
        revised = deepcopy(REQUEST)
        revised["anchor_id"] = "report"
        revised["graph"]["nodes"][1]["x"] = 219
        change(server, nodes["text"], revised)
        after_edit = inspect(server, root)
        assert after_edit["cursor"] != topology["cursor"]
        assert after_edit == {**topology, "cursor": after_edit["cursor"]}

    with serving(tmp_path) as reopened:
        assert inspect(reopened, root) == after_edit
        assert inspect(reopened, nodes["text"])["body"]["state_revision"] != revision
        assert preview(reopened, nodes["select"])["value"] == tagged(220)
        assert inspect(reopened, execution)["body"] == evidence
        assert api(reopened, "POST", "/api/read", {"kind": "execution_output", "execution": execution,
                                                   "port": "value"}) == output
        assert records(reopened.runtime) == {"keep-proposal": evidence}


def test_fractional_anchor_lands_on_grid_without_moving_peers_again():
    value = deepcopy(REQUEST)
    value["origin"] = [1, 0]
    anchor, peer, _ = value["graph"]["nodes"]
    anchor["x"], peer["x"] = -0.4, -1.4
    proposal = snap_branch(**value)
    assert [node["x"] for node in proposal["nodes"]] == [1, 0.0, 13]
    repeated = snap_branch(**{**value, "graph": proposal})
    assert encode_json(repeated) == encode_json(proposal)
    assert (anchor["x"], peer["x"]) == (-0.4, -1.4)


def test_negative_ties_and_unchanged_axes_keep_their_representation():
    value = deepcopy(REQUEST)
    value["origin"] = [3, -2]
    anchor, peer, _ = value["graph"]["nodes"]
    anchor.update(x=-27, y=-12)
    peer.update(x=158, y=8)
    moved = snap_branch(**value)
    assert [(node["x"], node["y"]) for node in moved["nodes"]] == [(-17, -2), (168, 18), (13, 221)]
    value["origin"] = [0, 0]
    anchor.update(x=-0.0, y=80.0)
    peer.update(x=185, y=-0.0)
    unchanged = snap_branch(**value)
    assert encode_json(unchanged) == encode_json(value["graph"])
    unchanged["edges"][0]["target"]["labels"].clear()
    assert value["graph"]["edges"] == GRAPH["edges"]


def test_selection_and_entire_graph_must_be_valid():
    for selected, reason in [([], "invalid_anchor"), (["prepare", "prepare"], "duplicate_selection"),
                             (["prepare", "missing"], "unknown_selection")]:
        with pytest.raises(ClipboardError, match=reason):
            snap_branch(**{**REQUEST, "selected_node_ids": selected})
    value = deepcopy(REQUEST)
    value["graph"]["nodes"][2]["y"] = True
    with pytest.raises(ClipboardError, match="invalid_position"):
        snap_branch(**value)


def execute(value):
    return execute_branch_snap(None, {"request": {"value": tagged(value), "sources": []}})


def test_request_shape_and_complete_input_budget():
    for invalid in [None, [], {**REQUEST, "offset": {}},
                    {key: item for key, item in REQUEST.items() if key != "anchor_id"}]:
        with pytest.raises(ApiError) as failure:
            execute(invalid)
        assert failure.value.error["code"] == "invalid_result"
    value = deepcopy(REQUEST)
    note = value["graph"]["nodes"][2]
    note["padding"] = ""
    note["padding"] = "x" * (GRAPH_LIMITS.max_bytes - len(encode_json(tagged(value))))
    assert snap_branch(**value)["nodes"][2] == note
    note["padding"] += "x"
    with pytest.raises(ClipboardError, match="byte_limit"):
        snap_branch(**value)
    with pytest.raises(ApiError) as failure:
        execute(value)
    assert failure.value.error["code"] == "size_limit"


def test_two_axis_fractional_move_counts_only_the_exact_tagged_result():
    ports = [{"id": side, "label": side, "direction": side} for side in ("in", "out")]
    nodes = [{"id": str(index), "label": "Step", "ports": ports,
              "x": 0.2 if index else -0.4, "y": 80 * index if index else -0.4}
             for index in range(12)]
    edges = [{"id": str(index), "source": {"node": str(index), "port": "out"},
              "target": {"node": str(index + 1), "port": "in"}} for index in range(11)]
    graph = {"nodes": nodes, "edges": edges, "padding": ""}
    value = {"graph": graph, "selected_node_ids": [node["id"] for node in nodes],
             "anchor_id": "0", "spacing": 20, "origin": [1, 1]}
    expected = deepcopy(graph)
    expected["nodes"][0].update(x=1, y=1)
    for peer in expected["nodes"][1:]:
        peer.update(x=1.5999999999999999, y=peer["y"] + 1.4)
    limit = GRAPH_LIMITS.max_bytes
    graph["padding"] = expected["padding"] = "z" * (limit - len(encode_json(tagged(expected))))
    assert len(encode_json(tagged(expected), limits=GRAPH_LIMITS)) == limit
    assert snap_branch(**value) == expected
    assert execute(value) == {"value": tagged(expected)}

    graph["padding"] += "z"
    encode_json({"value": tagged(value), "sources": []}, limits=GRAPH_LIMITS)
    original = deepcopy(value)
    with pytest.raises(ClipboardError, match="byte_limit"):
        snap_branch(**value)
    with pytest.raises(ApiError) as failure:
        execute(value)
    assert failure.value.error["code"] == "size_limit"
    assert value == original


def test_growing_coordinates_must_fit_tagged_output():
    nodes = [{"id": str(index), "label": "", "ports": [], "x": 0, "y": 0} for index in range(24)]
    graph = {"nodes": nodes, "edges": [], "padding": ""}
    value = {"graph": graph, "selected_node_ids": [node["id"] for node in nodes], "anchor_id": "0",
             "spacing": MAX_COORDINATE, "origin": [499999999, 499999999]}
    result = {**graph, "nodes": [{**node, "x": 499999999, "y": 499999999} for node in nodes]}
    graph["padding"] = result["padding"] = "x" * (GRAPH_LIMITS.max_bytes - len(encode_json(tagged(result))))
    assert execute(value) == {"value": tagged(result)}
    graph["padding"] += "x"
    encode_json(tagged(value), limits=GRAPH_LIMITS)
    original = deepcopy(value)
    with pytest.raises(ApiError) as failure:
        execute(value)
    assert failure.value.error["code"] == "size_limit"
    assert value == original
