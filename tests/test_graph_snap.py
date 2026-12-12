"""Exact grid proposals and retained installed-source composition evidence."""

from contextlib import closing
from copy import deepcopy
import json
import math
from pathlib import Path
import sqlite3

import pytest

from plaina import graph_snap as snap, node_library
from plaina.api import ApiError, encode
from plaina.definitions import load_leaf
from plaina.graph_clipboard import ClipboardError, GRAPH_LIMITS
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from test_graph_selection_node import (
    OBJECT, change, databases, records, request_producer, retained, submission, tagged,
)
from test_runtime import add, binding, edit, page, port, put, saved, submit


PORTS = [{"id": "out", "label": "Sa\u00edda", "direction": "out"},
         {"id": "in", "label": "\u5165\u529b", "direction": "in"}]
GRAPH = {
    "nodes": [
        {"id": "c", "label": "\u6771\u4eac", "x": 3, "y": 7, "ports": PORTS,
         "metadata": {"flags": [None, False, 0]}},
        {"id": "a", "label": "Caf\u00e9", "x": 14, "y": -15, "ports": PORTS,
         "value": {"$ref": "missing/opaque.json", "node": "c"}},
        {"id": "b", "label": "\U0001f9ed", "x": -16, "y": 25, "ports": PORTS},
    ],
    "edges": [
        {"id": "boundary", "source": {"node": "c", "port": "out"},
         "target": {"node": "a", "port": "in"}},
        {"id": "a", "source": {"node": "a", "port": "out", "opaque": [False, 0]},
         "target": {"node": "b", "port": "in"}, "style": {"curve": True}},
        {"id": "self", "source": {"node": "b", "port": "out"},
         "target": {"node": "b", "port": "in"}},
        {"id": "cycle", "source": {"node": "b", "port": "out"},
         "target": {"node": "a", "port": "in"}},
    ],
    "viewport": {"x": 1.5, "y": -2, "zoom": 0.75}, "metadata": {"title": "Grid"},
}
EXPECTED = {**GRAPH, "nodes": [GRAPH["nodes"][0],
    {**GRAPH["nodes"][1], "x": 10, "y": -10},
    {**GRAPH["nodes"][2], "x": -20, "y": 30}]}


def request():
    return deepcopy({"graph": GRAPH, "selected_node_ids": ["b", "a"],
                     "spacing": 10, "origin": [0, 0]})


def execute(value):
    return snap.execute_snap(None, {"request": {"value": tagged(value), "sources": []}})


def standalone(runtime):
    root = page(runtime)
    code = retained(runtime, root, snap)
    declared = put(runtime, snap.snap_definition(code))
    target = edit(runtime, root, [add("snap", declared)])["refs"]["snap"]
    assert records(runtime) == {}
    return root, target, code, declared


def compose(runtime, value):
    root, target, code, declared = standalone(runtime)
    producer = request_producer(runtime, {})
    select_body = node_library.node_definition(retained(runtime, root, node_library), "select")
    # Runtime bindings require identical schemas; narrow the existing Select's
    # input declaration, keeping its installed source and implementation.
    next(p for p in select_body["ports"] if p["id"] == "input")["type"] = deepcopy(OBJECT)
    refs = edit(runtime, root, [add("producer", producer),
        add("coordinate", put(runtime, select_body),
            {"path": tagged(["nodes", 1, "y"])})])["refs"]
    refs["snap"] = target
    edit(runtime, root, [binding(("producer", "value"), ("snap", "request")),
                         binding(("snap", "value"), ("coordinate", "input"))])
    change(runtime, refs["producer"], value)
    assert records(runtime) == {}
    return root, refs, code, declared


def test_complete_proposal_order_ties_idempotence_and_detachment():
    value = request()
    original = deepcopy(value)
    first = snap.snap_selection(**value)
    assert first == EXPECTED
    assert execute(value) == {"value": tagged(EXPECTED)}
    assert snap.snap_selection(first, ["a", "b"], spacing=10, origin=[0, 0]) == EXPECTED
    assert snap.snap_selection(GRAPH, [], spacing=1, origin=[-1000000000, 1000000000]) == GRAPH
    assert snap.snap_selection(GRAPH, ["a", "b"], spacing=10, origin=[0, 0]) == first
    # Shared caller ports become independent trees even inside one result.
    first["nodes"][1]["ports"][0]["label"] = "edited"
    first["edges"][1]["source"]["opaque"].append("edited")
    assert first["nodes"][0]["ports"] == PORTS
    assert value == original
    second = execute(value)
    value["graph"]["nodes"][0]["metadata"]["flags"].append("caller edit")
    assert second == {"value": tagged(EXPECTED)}


def test_exact_float_ratios_on_both_sides_of_negative_and_positive_ties():
    graph = deepcopy(GRAPH)
    graph["nodes"][1].update(x=math.nextafter(-15.0, -math.inf),
                             y=math.nextafter(25.0, -math.inf))
    # A float subtraction/quotient rounds both values to exact halfways here.
    graph["nodes"][2].update(x=math.nextafter(-15.0, math.inf),
                             y=math.nextafter(25.0, math.inf))
    result = snap.snap_selection(graph, ["a", "b"], spacing=10,
                                 origin=[1000000000, 1000000000])
    assert [(n["x"], n["y"]) for n in result["nodes"]] == [(3, 7), (-20, 20), (-10, 30)]
    graph["nodes"][1].update(x=-25.5, y=-15.5)
    result = snap.snap_selection(graph, ["a"], spacing=10, origin=[-1, -1])
    assert (result["nodes"][1]["x"], result["nodes"][1]["y"]) == (-21, -11)


@pytest.mark.parametrize("field,value,code", [
    ("spacing", True, "invalid_spacing"), ("spacing", 10.0, "invalid_spacing"),
    ("spacing", 0, "invalid_spacing"), ("spacing", 1000000001, "invalid_spacing"),
    ("origin", [0], "invalid_origin"), ("origin", [False, 0], "invalid_origin"),
    ("origin", [0, 0.0], "invalid_origin"), ("origin", [-1000000001, 0], "invalid_origin"),
    ("selected_node_ids", ["a", "a"], "duplicate_selection"),
    ("selected_node_ids", ["private-marker"], "unknown_selection"),
    ("selected_node_ids", None, "invalid_selection"),
])
def test_invalid_options_and_selection_refuse_without_mutation(field, value, code):
    supplied = request()
    supplied[field] = value
    original = deepcopy(supplied)
    with pytest.raises(ClipboardError, match="^" + code + "$"):
        snap.snap_selection(**supplied)
    with pytest.raises(ApiError) as failure:
        execute(supplied)
    assert failure.value.error["message"] == "Grid proposal rejected: " + code
    assert supplied == original
    if field in {"spacing", "origin"}:
        supplied["selected_node_ids"] = []
        with pytest.raises(ClipboardError, match="^" + code + "$"):
            snap.snap_selection(**supplied)


@pytest.mark.parametrize("case,code", [
    ("later-node", "invalid_position"), ("endpoint", "invalid_endpoint"),
    ("nodes", "graph_limit"), ("ports", "invalid_ports"), ("id", "invalid_id"),
    ("overflow", "invalid_position"), ("unicode", "invalid_unicode"),
    ("nonfinite", "non_finite_number"), ("tuple", "unsupported_type"),
])
def test_full_original_graph_and_rounded_coordinates_are_validated(case, code):
    supplied = request()
    if case == "later-node":
        supplied["selected_node_ids"] = []
        supplied["graph"]["nodes"][-1]["x"] = True
    elif case == "endpoint":
        supplied["graph"]["edges"][-1]["target"]["port"] = "private-marker"
    elif case == "nodes":
        supplied["graph"]["nodes"] *= 334
    elif case == "ports":
        supplied["graph"]["nodes"][0]["ports"] *= 129
    elif case == "id":
        supplied["graph"]["nodes"][0]["id"] = "x" * 257
    elif case == "overflow":
        supplied["graph"]["nodes"][1]["x"] = 1000000000
        supplied.update(spacing=3, origin=[2, 0])
    else:
        supplied["selected_node_ids"] = []
        supplied["graph"]["nodes"][-1]["unused"] = {
            "unicode": "private-marker\ud800", "nonfinite": float("inf"), "tuple": (1, 2)}[case]
    with pytest.raises(ApiError) as failure:
        execute(supplied)
    assert failure.value.error["message"] == "Grid proposal rejected: " + code
    assert "private-marker" not in json.dumps(failure.value.error)


def test_definition_and_observation_boundaries_are_detached_and_strict():
    code = {"source": {"workspace": "w", "object": "source"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "original"}
    original = deepcopy(code)
    first, second = snap.snap_definition(code), snap.snap_definition(code)
    first["implementation"]["code"]["source"]["object"] = "edited"
    first["ports"][1]["type"]["properties"]["value"]["type"] = "array"
    assert code == original
    assert second["implementation"]["code"] == {**original, "entrypoint": "execute_snap"}
    assert second["ports"][1]["type"] == OBJECT
    for invalid in ({}, {"request": {}}, {"request": {"value": tagged(request()), "sources": [],
                                                    "private-marker": True}}):
        with pytest.raises(ApiError) as failure:
            snap.execute_snap(None, invalid)
        assert "private-marker" not in json.dumps(failure.value.error)
    for mutation in (lambda v: v.pop("origin"), lambda v: v.update(extra="private-marker")):
        value = request()
        mutation(value)
        with pytest.raises(ApiError) as failure:
            execute(value)
        assert "private-marker" not in json.dumps(failure.value.error)


def test_installed_composition_retains_original_revisions_after_correction_and_reopen(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    reference = tmp_path / "opaque.json"
    reference.write_bytes(b"original reference\x00\xff")
    supplied = request()
    supplied["graph"]["nodes"][0]["metadata"]["file"] = str(reference)
    expected = deepcopy(EXPECTED)
    expected["nodes"][0]["metadata"]["file"] = str(reference)
    original = deepcopy(supplied)
    with open_workspace(workspace) as runtime:
        root, refs, code, declared = compose(runtime, supplied)
        topology = runtime.inspect(root)["body"]
        body = runtime.inspect(declared["ref"])["body"]
        assert body["execution"] == {"behavior": "pure", "effects": []}
        assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
        assert body["defaults"] == {}
        assert body["ports"] == [port("run", "in", action=True),
                                  port("request", "in", schema=OBJECT), port("value", schema=OBJECT)]
        leaf = load_leaf({**code, "entrypoint": "execute_snap"}, Path(snap.__file__).read_bytes())
        actual = leaf.__globals__["snap_selection"]
        calls = []

        def counted(*args, **kwargs):
            calls.append(True)
            return actual(*args, **kwargs)

        monkeypatch.setitem(leaf.__globals__, "snap_selection", counted)
        before = databases(workspace)
        original_open = Path.open

        def guarded(path, *args, **kwargs):
            assert path != reference, "Opaque references must never be read"
            return original_open(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", guarded)
            preview = runtime.evaluate({"node": refs["snap"], "port": "value"})
            assert preview["value"] == tagged(expected)
            assert runtime.evaluate({"node": refs["coordinate"], "port": "value"})["value"] == tagged(-10)
        assert records(runtime) == {}
        assert databases(workspace) == before
        calls.clear()
        accepted_command = submission(runtime, refs["snap"], "original")
        receipt = runtime.invoke(accepted_command)
        assert receipt["disposition"] == "accepted"
        assert calls == [True]
        evidence = records(runtime)["original"]
        sources = [{"kind": "state", "ref": refs["producer"],
                    "revision": runtime.inspect(refs["producer"])["body"]["state_revision"]},
                   {"kind": "definition", **runtime.inspect(refs["producer"])["body"]["definition"]}]
        assert evidence["inputs"] == {"request": {"value": tagged(original), "sources": sources}}
        assert evidence["definition"] == declared
        assert evidence["status"] == "succeeded"
        assert evidence["dispatch"] == "not_dispatched"
        first = {"value": tagged(expected), "sources": [*sources, {"kind": "definition", **declared}]}
        assert evidence["outputs"] == {"value": first}
        assert saved(runtime, receipt) == first
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            assert db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                              (code["sha256"], code["artifact_sha256"])).fetchone()[0] == Path(snap.__file__).read_bytes()
        revised = request()
        revised["graph"]["nodes"][1]["y"] = 16
        change(runtime, refs["producer"], revised)
        assert set(records(runtime)) == {"original"}
        after_edit = databases(workspace)
        assert runtime.evaluate({"node": refs["coordinate"], "port": "value"})["value"] == tagged(20)
        assert databases(workspace) == after_edit
        assert saved(runtime, receipt) == first
        assert records(runtime) == {"original": evidence}
        assert runtime.inspect(root)["body"] == topology
        assert supplied == original
    with open_workspace(workspace) as runtime:
        calls.clear()
        before = databases(workspace)
        assert saved(runtime, receipt) == first
        assert runtime.invoke(accepted_command) == receipt
        assert records(runtime) == {"original": evidence}
        assert calls == []
        assert databases(workspace) == before
        corrected = submit(runtime, refs["snap"], "corrected")
        assert saved(runtime, corrected)["value"]["value"]["nodes"][1]["y"] == 20
        assert records(runtime)["corrected"]["inputs"]["request"]["sources"][0]["revision"] != sources[0]["revision"]
        observed = saved(runtime, receipt)
        observed["value"]["value"]["nodes"].clear()
        assert saved(runtime, receipt) == first
        assert runtime.inspect(root)["body"] == topology
    assert reference.read_bytes() == b"original reference\x00\xff"


@pytest.mark.parametrize("bad", [None, {"kind": "text", "value": "private-marker"},
                               {"kind": "json", "value": []}])
def test_admission_refuses_missing_or_wrong_tagged_inputs(tmp_path, bad):
    with open_workspace(tmp_path / "workspace") as runtime:
        _, target, _, _ = standalone(runtime)
        refused = runtime.invoke(submission(runtime, target, "refused",
                                            {} if bad is None else {"request": bad}))
        assert refused["disposition"] == "rejected"
        assert refused["error"]["code"] in {"missing_port", "invalid_command"}
        assert "private-marker" not in json.dumps(refused)
        assert records(runtime) == {}
        assert saved(runtime, submit(runtime, target, "corrected", {"request": tagged(request())}))["value"] == tagged(EXPECTED)


@pytest.mark.parametrize("case,detail", [("spacing", "invalid_spacing"),
    ("unselected", "invalid_position"), ("values", "value_limit"),
    ("depth", "depth_limit"), ("retention", "Retained output")])
def test_admitted_failure_retains_null_output_and_all_inputs_then_corrects(tmp_path, case, detail):
    invalid = request()
    if case == "spacing":
        invalid["spacing"] = False
    elif case == "unselected":
        invalid["graph"]["nodes"][0]["x"] = "private-marker"
    elif case == "values":
        invalid["graph"]["metadata"] = [None] * 100000
    elif case == "depth":
        nested = []
        for _ in range(32):
            nested = [nested]
        invalid["graph"]["metadata"] = nested
    else:
        invalid["graph"]["padding"] = "x" * 530000
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        # The producer/snap graph exposes both the evaluator's aggregate budget
        # and the separate retained output budget without changing either.
        root, target, _, _ = standalone(runtime)
        producer = edit(runtime, root, [add("producer", request_producer(runtime, {}))])["refs"]["producer"]
        edit(runtime, root, [binding(("producer", "value"), ("snap", "request"))])
        change(runtime, producer, invalid)
        before = databases(workspace)
        preview = runtime.evaluate({"node": target, "port": "value"})
        if case == "retention":
            assert preview["error"]["code"] == "size_limit"
            assert "cumulative value budget" in preview["error"]["message"]
        else:
            assert detail in preview["error"]["message"]
        assert databases(workspace) == before
        assert records(runtime) == {}
        receipt = submit(runtime, target, "failed")
        failed = records(runtime)["failed"]
        assert failed["status"] == "failed"
        assert failed["outputs"] is None
        assert detail in failed["error"]["message"]
        assert "private-marker" not in json.dumps(failed["error"])
        assert failed["inputs"]["request"]["value"] == tagged(invalid)
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        change(runtime, producer, request())
        recovered = submit(runtime, target, "corrected")
        assert saved(runtime, recovered)["value"] == tagged(EXPECTED)
        assert records(runtime)["failed"] == failed
    with open_workspace(workspace) as runtime:
        assert records(runtime)["failed"] == failed
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, recovered)["value"] == tagged(EXPECTED)


@pytest.mark.parametrize("field,code", [("sha256", "integrity_error"),
                                        ("artifact_sha256", "invalid_version"),
                                        ("source", "capture_missing")])
def test_publication_refuses_invalid_source_and_artifact(tmp_path, field, code):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        body = snap.snap_definition(retained(runtime, root, snap))
        body["implementation"]["code"][field] = (
            {"workspace": runtime.workspace.id, "object": "missing"} if field == "source" else "0" * 64)
        refused = runtime.invoke({"id": "invalid-source", "op": "definition.put", "args": {"body": body}})
        assert refused["disposition"] == "rejected"
        assert refused["error"]["code"] == code
        assert records(runtime) == {}


def test_combined_tagged_request_byte_boundary_includes_unselected_metadata():
    value = request()
    value["selected_node_ids"] = []
    value["graph"]["padding"] = ""
    value["graph"]["padding"] = "x" * (GRAPH_LIMITS.max_bytes - len(encode_json(tagged(value))))
    assert len(encode_json(tagged(value), limits=GRAPH_LIMITS)) == GRAPH_LIMITS.max_bytes
    # The direct helper admits the exact leaf boundary. Runtime Observations
    # have additional envelope bytes and remain subject to the host budget.
    assert snap.snap_selection(**value) == value["graph"]
    with pytest.raises(ApiError, match="retained byte limit"):
        execute(value)
    value["graph"]["padding"] = value["graph"]["padding"][:-64]
    assert execute(value)["value"]["value"] == value["graph"]
    value["graph"]["padding"] += "x" * 64
    value["graph"]["padding"] += "x"
    assert len(encode_json(value["graph"], limits=GRAPH_LIMITS)) < GRAPH_LIMITS.max_bytes
    with pytest.raises(ApiError) as failure:
        execute(value)
    assert failure.value.error["message"] == "Grid proposal rejected: byte_limit"
    with pytest.raises(ClipboardError, match="^byte_limit$"):
        snap.snap_selection(**value)


def test_complete_tagged_output_growth_refuses_without_mutation():
    graph = {"nodes": [{"id": str(i), "label": "", "x": 0, "y": 0, "ports": []}
                       for i in range(20)], "edges": [], "padding": ""}
    value = {"graph": graph, "selected_node_ids": [str(i) for i in range(20)],
             "spacing": 1000000000, "origin": [499999999, 499999999]}
    proposed = deepcopy(graph)
    for node in proposed["nodes"]:
        node.update(x=499999999, y=499999999)
    graph["padding"] = "x" * (GRAPH_LIMITS.max_bytes + 1 - len(encode_json(tagged(proposed))))
    # The bare output graph fits; only its complete tagged envelope overflows.
    proposed["padding"] = graph["padding"]
    encode_json(proposed, limits=GRAPH_LIMITS)
    encode({"value": tagged(value), "sources": []})
    encode_json(tagged(value), limits=GRAPH_LIMITS)
    graph["padding"] = graph["padding"][:-1]
    proposed["padding"] = graph["padding"]
    assert len(encode_json(tagged(proposed), limits=GRAPH_LIMITS)) == GRAPH_LIMITS.max_bytes
    assert execute(value) == {"value": tagged(proposed)}
    graph["padding"] += "x"
    original = deepcopy(value)
    with pytest.raises(ApiError) as failure:
        execute(value)
    assert failure.value.error["message"] == "Grid proposal rejected: byte_limit"
    assert value == original


def test_combined_request_depth_and_value_inclusive_boundaries():
    value = request()
    value["selected_node_ids"] = []
    # tagged -> request -> graph -> metadata followed by 28 nested lists.
    nested = []
    for _ in range(28):
        nested = [nested]
    value["graph"]["metadata"] = nested
    encode_json(tagged(value), limits=GRAPH_LIMITS)
    assert execute(value)["value"]["value"] == value["graph"]
    value["graph"]["metadata"] = [nested]
    with pytest.raises(ApiError, match="depth_limit"):
        execute(value)

    def occurrences(item):
        if type(item) is dict:
            return 1 + sum(1 + occurrences(v) for v in item.values())
        if type(item) is list:
            return 1 + sum(occurrences(v) for v in item)
        return 1

    value = request()
    value["selected_node_ids"] = []
    value["graph"]["metadata"] = []
    value["graph"]["metadata"] = [None] * (GRAPH_LIMITS.max_values - occurrences(tagged(value)))
    assert occurrences(tagged(value)) == GRAPH_LIMITS.max_values
    encode_json(tagged(value), limits=GRAPH_LIMITS)
    assert execute(value)["value"]["value"] == value["graph"]
    value["graph"]["metadata"].append(None)
    with pytest.raises(ApiError, match="value_limit"):
        execute(value)


def test_documented_request_and_proposal_through_installed_runtime(tmp_path):
    guide = (Path(__file__).resolve().parents[1] / "docs/graph-snapping.md").read_text(encoding="utf-8")
    supplied, expected = [json.loads(block.split("```", 1)[0])
                          for block in guide.split("```json\n")[1:]]
    with open_workspace(tmp_path / "workspace") as runtime:
        _, target, _, _ = standalone(runtime)
        receipt = submit(runtime, target, "documented", {"request": supplied})
        assert records(runtime)["documented"]["status"] == "succeeded"
        assert saved(runtime, receipt)["value"] == expected
