"""Authored-coordinate alignment at codec, retained source and workspace boundaries."""

from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path

import pytest

from plaina import layout, node_library
from plaina.api import ApiError
from plaina.definitions import load_leaf
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from test_layout_node import (OBJECT, canonical_rows, change, records, retained,
                              submission, tagged)
from test_runtime import (TEXT, add, binding, definition, edit, page, port, put,
                          saved, submit)


# Independent literal oracles, including non-topological array order and metadata.
GRAPH = {
    "nodes": [
        {"id": "c", "label": "C", "x": 90, "y": 40, "ports": [],
         "metadata": {"tags": ["keep", {"enabled": True}]}},
        {"id": "a", "label": "A", "x": -5, "y": 12,
         "ports": [{"id": "out", "label": "Output", "direction": "out", "extra": [None]}]},
        {"id": "b", "label": "B", "x": 3, "y": 70,
         "ports": [{"id": "in", "label": "Input", "direction": "in"}]}],
    "edges": [{"id": "ab", "source": {"node": "a", "port": "out"},
               "target": {"node": "b", "port": "in"}, "style": ["curve", 2]}],
    "view": {"title": "Authored \u6771\u4eac", "zoom": 1.25}}
EXPECTED_X = {
    "nodes": [
        {"id": "c", "label": "C", "x": -5, "y": 40, "ports": [],
         "metadata": {"tags": ["keep", {"enabled": True}]}},
        {"id": "a", "label": "A", "x": -5, "y": 12,
         "ports": [{"id": "out", "label": "Output", "direction": "out", "extra": [None]}]},
        {"id": "b", "label": "B", "x": -5, "y": 70,
         "ports": [{"id": "in", "label": "Input", "direction": "in"}]}],
    "edges": [{"id": "ab", "source": {"node": "a", "port": "out"},
               "target": {"node": "b", "port": "in"}, "style": ["curve", 2]}],
    "view": {"title": "Authored \u6771\u4eac", "zoom": 1.25}}
EXPECTED_Y = {
    "nodes": [
        {"id": "c", "label": "C", "x": 90, "y": 12, "ports": [],
         "metadata": {"tags": ["keep", {"enabled": True}]}},
        {"id": "a", "label": "A", "x": -5, "y": 12,
         "ports": [{"id": "out", "label": "Output", "direction": "out", "extra": [None]}]},
        {"id": "b", "label": "B", "x": 3, "y": 12,
         "ports": [{"id": "in", "label": "Input", "direction": "in"}]}],
    "edges": [{"id": "ab", "source": {"node": "a", "port": "out"},
               "target": {"node": "b", "port": "in"}, "style": ["curve", 2]}],
    "view": {"title": "Authored \u6771\u4eac", "zoom": 1.25}}


def request(graph=GRAPH, node_ids=None, anchor_node_id="a", axis="x"):
    return deepcopy({"graph": graph, "node_ids": ["b", "c"] if node_ids is None else node_ids,
                     "anchor_node_id": anchor_node_id, "axis": axis})


def containers(value):
    if type(value) is dict:
        return {id(value)} | set().union(*(containers(child) for child in value.values()))
    if type(value) is list:
        return {id(value)} | set().union(*(containers(child) for child in value))
    return set()


@pytest.mark.parametrize("axis,expected", [("x", EXPECTED_X), ("y", EXPECTED_Y)])
def test_literal_alignment_preserves_authored_records_and_detaches(axis, expected):
    supplied = request(axis=axis)
    before = deepcopy(supplied)
    result = layout.align_graph(**supplied)
    assert result == expected
    assert supplied == before
    assert containers(result).isdisjoint(containers(supplied))
    assert layout.align_graph(**{**supplied, "node_ids": ["c", "b"]}) == expected
    assert layout.align_graph(**{**supplied, "graph": result}) == expected
    assert layout.align_graph(**{**supplied, "node_ids": ["b", "a", "c"]}) == expected
    unchanged = layout.align_graph(**{**supplied, "node_ids": []})
    assert unchanged == GRAPH
    assert containers(unchanged).isdisjoint(containers(supplied))


@pytest.mark.parametrize("coordinate", [-0.0, 0.0, 0, -5.25])
def test_exact_numeric_coordinate_and_deliberate_overlap(coordinate):
    for axis in ("x", "y"):
        supplied = request(node_ids=["b", "a", "c"], axis=axis)
        supplied["graph"]["nodes"][1][axis] = coordinate
        # Both axes coincide deliberately; alignment must not pack them apart.
        for node in supplied["graph"]["nodes"]:
            node["y" if axis == "x" else "x"] = 2
        result = layout.align_graph(**supplied)
        for node in result["nodes"]:
            assert type(node[axis]) is type(coordinate)
            assert node[axis] == coordinate
            assert math.copysign(1, node[axis]) == math.copysign(1, coordinate)
            assert node["y" if axis == "x" else "x"] == 2


class StringSubclass(str):
    pass


@pytest.mark.parametrize("field,value,code", [
    ("axis", "horizontal-private-marker", "invalid_axis"),
    ("axis", StringSubclass("x"), "unsupported_type"),
    ("node_ids", ("b",), "unsupported_type"),
    ("node_ids", None, "invalid_node_ids"),
    ("node_ids", ["b", "b"], "invalid_node_ids"),
    ("node_ids", [""], "invalid_node_ids"),
    ("node_ids", [True], "invalid_node_ids"),
    ("node_ids", ["private-marker"], "unknown_selected_node"),
    ("anchor_node_id", "private-marker", "unknown_anchor_node"),
    ("anchor_node_id", "", "invalid_anchor_node"),
    ("anchor_node_id", ["a"], "invalid_anchor_node"),
])
def test_selection_rejection_is_fixed_and_correctable(field, value, code):
    supplied = request()
    supplied[field] = value
    before = deepcopy(supplied)
    with pytest.raises(layout.LayoutError) as caught:
        layout.align_graph(**supplied)
    assert str(caught.value) == caught.value.code == code
    assert supplied == before
    assert layout.align_graph(**request()) == EXPECTED_X


@pytest.mark.parametrize("case,code", [
    ("dangling", "invalid_graph"), ("duplicate-node", "invalid_graph"),
    ("port", "invalid_graph"), ("coordinate", "non_finite_number"),
    ("cycle", "cyclic_value"), ("unsupported", "unsupported_type"),
    ("unicode", "invalid_unicode"),
])
def test_whole_graph_validation_even_outside_selection_and_when_empty(case, code):
    graph = deepcopy(GRAPH)
    if case == "dangling":
        graph["edges"][0]["target"]["node"] = "private-marker"
    elif case == "duplicate-node":
        graph["nodes"][2]["id"] = "a"
    elif case == "port":
        graph["nodes"][1]["ports"][0]["direction"] = "in"
    elif case == "coordinate":
        graph["nodes"][1]["x"] = float("inf")
    elif case == "cycle":
        graph["view"]["cycle"] = graph
    elif case == "unsupported":
        graph["view"]["private-marker"] = {1, 2}
    elif case == "unicode":
        graph["view"]["title"] = "private-marker\ud800"
    before = repr(graph)
    for selected in (["c"], []):
        with pytest.raises(layout.LayoutError) as caught:
            layout.align_graph(graph, node_ids=selected, anchor_node_id="c", axis="x")
        assert str(caught.value) == code
        assert repr(graph) == before
    assert layout.align_graph(**request()) == EXPECTED_X


def test_empty_selection_still_validates_anchor_and_axis():
    for field, value, code in (("anchor_node_id", "private-marker", "unknown_anchor_node"),
                               ("axis", "private-marker", "invalid_axis")):
        supplied = request(node_ids=[])
        supplied[field] = value
        with pytest.raises(layout.LayoutError, match="^" + code + "$"):
            layout.align_graph(**supplied)
    with pytest.raises(layout.LayoutError, match="^unknown_anchor_node$"):
        layout.align_graph({"nodes": [], "edges": []}, node_ids=[], anchor_node_id="a", axis="x")


def test_inclusive_graph_count_limits_and_correction():
    for field, limit in (("nodes", 1024), ("edges", 4096)):
        graph = deepcopy(GRAPH)
        if field == "nodes":
            graph["nodes"] += [{"id": str(i), "label": "", "x": 1, "y": 2, "ports": []}
                               for i in range(limit - 3)]
        else:
            graph["edges"] = [{**deepcopy(GRAPH["edges"][0]), "id": str(i)} for i in range(limit)]
        supplied = request(graph, node_ids=[])
        assert layout.align_graph(**supplied) == graph
        extra = deepcopy(graph[field][-1])
        extra["id"] = "over-limit"
        supplied["graph"][field].append(extra)
        before = deepcopy(supplied)
        with pytest.raises(layout.LayoutError, match="^graph_count_limit$"):
            layout.align_graph(**supplied)
        assert supplied == before
        supplied["graph"][field].pop()
        assert layout.align_graph(**supplied) == graph


def test_combined_request_byte_depth_and_value_limits_are_inclusive():
    # Empty selection still admits the whole combined tagged request, not just graph.
    supplied = request(node_ids=[])
    supplied["graph"]["padding"] = ""
    remaining = 1048576 - len(encode_json(tagged(supplied)))
    supplied["graph"]["padding"] = "x" * remaining
    assert len(encode_json(tagged(supplied))) == 1048576
    assert layout.align_graph(**supplied) == supplied["graph"]
    supplied["graph"]["padding"] += "x"
    with pytest.raises(layout.LayoutError, match="^byte_limit$"):
        layout.align_graph(**supplied)
    supplied["graph"]["padding"] = "corrected"
    assert layout.align_graph(**supplied) == supplied["graph"]

    supplied = request(node_ids=[])
    nested = None
    # Tagged envelope -> request -> graph -> 61 lists = exactly 64 containers.
    for _ in range(61):
        nested = [nested]
    supplied["graph"]["padding"] = nested
    assert layout.align_graph(**supplied) == supplied["graph"]
    supplied["graph"]["padding"] = [nested]
    with pytest.raises(layout.LayoutError, match="^depth_limit$"):
        layout.align_graph(**supplied)
    supplied["graph"].pop("padding")
    assert layout.align_graph(**supplied) == GRAPH

    # The tagged literal request has 30 value occurrences, counting object keys.
    supplied = request({"nodes": [{"id": "a", "label": "", "x": 0, "y": 0, "ports": []}],
                        "edges": [], "padding": []}, node_ids=[])
    supplied["graph"]["padding"] = [None] * (100000 - 30)
    assert layout.align_graph(**supplied) == supplied["graph"]
    supplied["graph"]["padding"].append(None)
    with pytest.raises(layout.LayoutError, match="^value_limit$"):
        layout.align_graph(**supplied)
    supplied["graph"]["padding"].pop()
    assert layout.align_graph(**supplied) == supplied["graph"]


def test_complete_output_budget_can_reject_an_admitted_request():
    graph = {"nodes": [{"id": str(i), "label": "", "x": 0, "y": 0, "ports": []}
                       for i in range(1024)], "edges": [], "padding": ""}
    graph["nodes"][0]["x"] = -1.7976931348623157e308
    supplied = request(graph, node_ids=[str(i) for i in range(1024)], anchor_node_id="0")
    supplied["graph"]["padding"] = "x" * (1048576 - len(encode_json(tagged(supplied))))
    assert len(encode_json(tagged(supplied))) == 1048576
    before = deepcopy(supplied)
    with pytest.raises(layout.LayoutError, match="^byte_limit$"):
        layout.align_graph(**supplied)
    assert supplied == before
    supplied["graph"]["padding"] = ""
    result = layout.align_graph(**supplied)
    assert all(node["x"] == -1.7976931348623157e308 for node in result["nodes"])


@pytest.mark.parametrize("case,code,detail", [
    ("anchor", "invalid_result", "unknown_anchor_node"),
    ("axis", "invalid_result", "invalid_axis"),
    ("fields", "invalid_result", "exactly graph, node_ids, anchor_node_id and axis"),
    ("count", "size_limit", "graph_count_limit"),
    ("values", "size_limit", "value_limit"),
    ("unicode", "invalid_result", "invalid_unicode"),
])
def test_adapter_uses_sanitized_layout_error_convention(case, code, detail):
    supplied = request()
    if case == "anchor":
        supplied["anchor_node_id"] = "private-marker"
    elif case == "axis":
        supplied["axis"] = "private-marker"
    elif case == "fields":
        supplied["private-marker"] = 1
    elif case == "count":
        supplied["graph"]["nodes"] *= 342
    elif case == "values":
        supplied["graph"]["padding"] = [None] * 100000
    elif case == "unicode":
        supplied["graph"]["private-marker"] = "\ud800"
    with pytest.raises(ApiError) as caught:
        layout.execute_alignment(None, {"request": {"value": tagged(supplied), "sources": []}})
    assert caught.value.error["code"] == code
    assert detail in caught.value.error["message"]
    assert "private-marker" not in json.dumps(caught.value.error)
    assert layout.execute_alignment(None, {"request": {"value": tagged(request()), "sources": []}}) == {
        "value": tagged(EXPECTED_X)}


def setup(runtime, sink, supplied):
    root = page(runtime)
    assert not Path(layout.__file__).resolve().is_relative_to(Path(__file__).resolve().parents[1])
    code = retained(runtime, root, layout)
    body = layout.alignment_definition(code)
    assert body["ports"] == [port("run", "in", action=True),
                             port("request", "in", schema=OBJECT), port("value", schema=OBJECT)]
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["defaults"] == {}
    assert body["implementation"]["code"] == {**code, "entrypoint": "execute_alignment"}
    assert code["entrypoint"] == "replaced"
    alignment = put(runtime, body)
    producer = definition(runtime, runtime.sources, '''
def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": state["value"]["value"]["request"]},
                      "sources": state["sources"]}}
''', [port("value", schema=OBJECT)], state={
        "schema": {"type": "object", "required": ["request"], "additionalProperties": False,
                   "properties": {"request": {"type": "object"}}}, "initial": {"request": supplied}})
    library = retained(runtime, root, node_library)
    select_body = node_library.node_definition(library, "select")
    select_body["ports"][0]["type"] = deepcopy(OBJECT)
    select = put(runtime, select_body)
    encoder = put(runtime, node_library.node_definition(library, "encode_json"))
    output = definition(runtime, runtime.sources, '''
from pathlib import Path
def execute(context, inputs):
    settings = context.runtime.inspect(context.instance)["body"]["settings"]
    with Path(settings["sink"]).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''', [port("run", "in", action=True), port("input", "in", schema=TEXT), port("value")],
        behavior="explicit", effects=["local_commit"])
    assert records(runtime) == {}
    assert sink.read_bytes() == b"sentinel\n"
    refs = edit(runtime, root, [add("producer", producer), add("alignment", alignment),
        add("select", select, {"path": tagged([])}), add("encode", encoder),
        add("sink", output, {"sink": str(sink)})])["refs"]
    assert records(runtime) == {}
    edit(runtime, root, [binding(("producer", "value"), ("alignment", "request")),
        binding(("alignment", "value"), ("select", "input")),
        binding(("select", "value"), ("encode", "input")),
        binding(("encode", "value"), ("sink", "input"))])
    assert records(runtime) == {}
    assert sink.read_bytes() == b"sentinel\n"
    return root, refs, code, alignment


def count_leaf(monkeypatch, runtime, code):
    source = runtime.read({"kind": "capture", "capture": code["source"]})["value"]["value"]
    leaf = load_leaf(code, source.encode("utf-8"))
    calls = []

    def counted(context, inputs):
        calls.append(True)
        return leaf(context, inputs)

    monkeypatch.setitem(leaf.__globals__, code["entrypoint"], counted)
    return calls


def test_retained_composition_revisions_reopen_and_replay(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"sentinel\n")
    presentation = tmp_path / "presentation.json"
    original_file = encode_json(GRAPH)
    presentation.write_bytes(original_file)
    initial = request()
    revised = request(node_ids=["b"])
    revised["graph"]["nodes"][1]["x"] = 33.5
    revised_expected = deepcopy(GRAPH)
    revised_expected["nodes"][1]["x"] = 33.5
    revised_expected["nodes"][2]["x"] = 33.5
    with open_workspace(workspace) as runtime:
        root, refs, code, declared = setup(runtime, sink, initial)
        topology = runtime.inspect(root)["body"]
        canonical = canonical_rows(runtime)
        for _ in range(2):
            assert runtime.evaluate({"node": refs["alignment"], "port": "value"})["value"] == tagged(EXPECTED_X)
            assert runtime.evaluate({"node": refs["select"], "port": "value"})["value"] == tagged(EXPECTED_X)
            encoded = runtime.evaluate({"node": refs["encode"], "port": "value"})["value"]
            assert encoded == {"kind": "text", "value": json.dumps(
                EXPECTED_X, ensure_ascii=False, sort_keys=True, separators=(",", ":"))}
        assert canonical_rows(runtime) == canonical
        assert records(runtime) == {}
        first_revision = runtime.inspect(refs["producer"])["body"]["state_revision"]
        first_command = submission(runtime, refs["alignment"], "first")
        first = runtime.invoke(first_command)
        assert first["error"] is None
        assert set(records(runtime)) == {"first"}
        evidence = records(runtime)["first"]
        assert evidence["status"] == "succeeded"
        assert evidence["outputs"]["value"]["value"] == tagged(EXPECTED_X)
        assert evidence["inputs"]["request"]["value"] == tagged(initial)
        sources = [{"kind": "state", "ref": refs["producer"], "revision": first_revision},
                   {"kind": "definition", **runtime.inspect(refs["producer"])["body"]["definition"]}]
        assert evidence["inputs"]["request"]["sources"] == sources
        original = saved(runtime, first)
        assert original == {"value": tagged(EXPECTED_X),
                            "sources": [*sources, {"kind": "definition", **declared}]}
        closure = runtime.inspect(evidence["closure"])["body"]
        captured = closure["nodes"][refs["alignment"]["object"]]
        assert captured["definition"] == runtime.inspect(declared["ref"])["body"]
        assert captured["instance"]["definition"] == declared
        change(runtime, refs["producer"], revised)
        second_revision = runtime.inspect(refs["producer"])["body"]["state_revision"]
        assert second_revision != first_revision
        assert runtime.evaluate({"node": refs["alignment"], "port": "value"})["value"] == tagged(revised_expected)
        second = submit(runtime, refs["alignment"], "second")
        second_evidence = records(runtime)["second"]
        assert second_evidence["inputs"]["request"]["value"] == tagged(revised)
        assert second_evidence["inputs"]["request"]["sources"][0] == {
            "kind": "state", "ref": refs["producer"], "revision": second_revision}
        assert saved(runtime, second)["value"] == tagged(revised_expected)
        assert saved(runtime, first) == original
        assert records(runtime)["first"] == evidence
        assert runtime.inspect(root)["body"] == topology
        assert sink.read_bytes() == b"sentinel\n"
        assert presentation.read_bytes() == original_file
        assert initial == request()

    with open_workspace(workspace) as runtime:
        alignment_calls = count_leaf(monkeypatch, runtime, {**code, "entrypoint": "execute_alignment"})
        producer_ref = runtime.inspect(refs["producer"])["body"]["definition"]["ref"]
        producer_code = runtime.inspect(producer_ref)["body"]["implementation"]["code"]
        producer_calls = count_leaf(monkeypatch, runtime, producer_code)
        before = canonical_rows(runtime)
        assert saved(runtime, first) == original
        assert saved(runtime, second)["value"] == tagged(revised_expected)
        assert records(runtime)["first"] == evidence
        assert records(runtime)["second"] == second_evidence
        source = runtime.read({"kind": "capture", "capture": code["source"]})
        assert source["value"]["value"].encode("utf-8") == Path(layout.__file__).read_bytes()
        assert hashlib.sha256(source["value"]["value"].encode("utf-8")).hexdigest() == code["sha256"]
        assert runtime.invoke(first_command) == first
        conflict = deepcopy(first_command)
        conflict["args"]["inputs"] = {"request": tagged(revised)}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert canonical_rows(runtime) == before
        assert producer_calls == alignment_calls == []
        # Positive control: these counters observe actual retained invocations.
        assert runtime.evaluate({"node": refs["alignment"], "port": "value"})["value"] == tagged(revised_expected)
        assert producer_calls == alignment_calls == [True]
        assert runtime.inspect(root)["body"] == topology
        assert sink.read_bytes() == b"sentinel\n"
        assert presentation.read_bytes() == original_file


def test_accepted_unknown_anchor_retains_failure_then_correction(tmp_path):
    sink = tmp_path / "sink.bin"
    sink.write_bytes(b"sentinel\n")
    invalid = request(anchor_node_id="private-marker")
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, refs, _, _ = setup(runtime, sink, invalid)
        topology = runtime.inspect(root)["body"]
        original_command = submission(runtime, refs["alignment"], "failed")
        receipt = runtime.invoke(original_command)
        assert receipt["error"] is None
        failed = records(runtime)["failed"]
        assert failed["status"] == "failed"
        assert failed["outputs"] is None
        assert failed["error"]["code"] == "invalid_result"
        assert failed["error"]["message"] == "Layout proposal rejected: unknown_anchor_node"
        assert "private-marker" not in json.dumps(failed["error"])
        assert failed["inputs"]["request"]["value"] == tagged(invalid)
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        change(runtime, refs["producer"], request(axis="y"))
        assert runtime.evaluate({"node": refs["alignment"], "port": "value"})["value"] == tagged(EXPECTED_Y)
        recovered = submit(runtime, refs["alignment"], "corrected")
        assert saved(runtime, recovered)["value"] == tagged(EXPECTED_Y)
        assert runtime.invoke(original_command) == receipt
        assert records(runtime)["failed"] == failed
        assert set(records(runtime)) == {"failed", "corrected"}
        assert runtime.inspect(root)["body"] == topology
        assert sink.read_bytes() == b"sentinel\n"
    with open_workspace(workspace) as runtime:
        assert records(runtime)["failed"] == failed
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, recovered)["value"] == tagged(EXPECTED_Y)


@pytest.mark.parametrize("inputs", [{}, {"request": {"kind": "text", "value": "private-marker"}},
                                   {"request": tagged([])}])
def test_pre_admission_refusal_creates_no_occurrence(tmp_path, monkeypatch, inputs):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = retained(runtime, root, layout)
        declared = put(runtime, layout.alignment_definition(code))
        target = edit(runtime, root, [add("alignment", declared)])["refs"]["alignment"]
        calls = count_leaf(monkeypatch, runtime, {**code, "entrypoint": "execute_alignment"})
        refused = runtime.invoke(submission(runtime, target, "refused", inputs))
        assert refused["disposition"] == "rejected"
        assert refused["refs"] == {}
        assert refused["error"]["code"] in {"missing_port", "invalid_command"}
        assert "private-marker" not in json.dumps(refused)
        assert records(runtime) == {}
        assert calls == []
        recovered = submit(runtime, target, "corrected", {"request": tagged(request())})
        assert saved(runtime, recovered)["value"] == tagged(EXPECTED_X)
        assert calls == [True]


def test_documented_literal_alignment_example_runs():
    guide = Path(__file__).resolve().parents[1] / "docs/layout.md"
    section = guide.read_text(encoding="utf-8").split("## Selected-node alignment\n", 1)[1]
    example = section.split("```python\n", 1)[1].split("```", 1)[0]
    namespace = {}
    exec(compile(example, str(guide), "exec"), namespace)
    assert namespace["proposal"]["edges"] == namespace["graph"]["edges"]
    assert namespace["proposal"]["metadata"] == {"tags": ["authored", {"visible": True}]}
    assert containers(namespace["proposal"]).isdisjoint(containers(namespace["graph"]))
