"""Geometry and preservation oracles for the public canvas layout boundary."""

from copy import deepcopy
from itertools import combinations
import math
import random

import pytest

from plaina.layout import LayoutError, layout_graph


def graph_for(ids, connections=()):
    return {
        "nodes": [
            {"id": identity, "label": identity, "x": -17, "y": 23,
             "ports": [{"id": "in", "label": "Input", "direction": "in"},
                       {"id": "out", "label": "Output", "direction": "out"}]}
            for identity in ids
        ],
        "edges": [
            {"id": f"edge-{index}", "source": {"node": source, "port": "out"},
             "target": {"node": target, "port": "in"}}
            for index, (source, target) in enumerate(connections)
        ],
    }


def coordinates(graph):
    return {node["id"]: (node["x"], node["y"]) for node in graph["nodes"]}


def assert_rectangles(graph, sizes, *, bounds=None):
    """Check occupied rectangles directly, without deriving layers or SCCs."""
    rectangles = []
    for node in graph["nodes"]:
        width, height = sizes[node["id"]]
        x, y = node["x"], node["y"]
        rectangle = x, y, x + width, y + height
        assert all(math.isfinite(value) for value in rectangle)
        assert rectangle[2] > x and rectangle[3] > y
        if bounds:
            left, top, bound_width, bound_height = bounds
            assert left <= x and top <= y
            assert rectangle[2] <= left + bound_width
            assert rectangle[3] <= top + bound_height
        rectangles.append(rectangle)
    for (ax, ay, ar, ab), (bx, by, br, bb) in combinations(rectangles, 2):
        assert ar <= bx or br <= ax or ab <= by or bb <= ay, "overlapping nodes"


def test_dag_flows_left_to_right_with_layered_forks_and_joins():
    graph = graph_for(
        ["result", "right", "source", "left", "end"],
        [("source", "left"), ("source", "right"), ("left", "result"),
         ("right", "result"), ("result", "end"), ("source", "end")],
    )
    result = layout_graph(graph)
    positions = coordinates(result)
    for edge in graph["edges"]:
        source, target = edge["source"]["node"], edge["target"]["node"]
        assert positions[source][0] + 200 + 80 <= positions[target][0]
    assert positions["left"][0] == positions["right"][0]
    assert positions["source"] == (0, 0)
    assert_rectangles(result, {node["id"]: (200, 120) for node in result["nodes"]})


def test_custom_dimensions_spacing_origin_and_inclusive_bounds():
    graph = graph_for(["a", "b", "c"], [("a", "c"), ("b", "c")])
    sizes = {"a": (53, 17), "b": (11, 31), "c": (23, 29)}
    snapshot = deepcopy(sizes)
    options = dict(node_dimensions=sizes, horizontal_spacing=7, vertical_spacing=5,
                   origin=(-10, -20), bounds=(-10, -20, 83, 53))
    result = layout_graph(graph, **options)
    assert coordinates(result) == {"a": (-10, -20), "b": (-10, 2), "c": (50, -20)}
    assert sizes == snapshot
    assert_rectangles(result, sizes, bounds=options["bounds"])
    with pytest.raises(LayoutError, match="bounds_exceeded"):
        layout_graph(graph, **{**options, "bounds": (-10, -20, 82, 53)})
    with pytest.raises(LayoutError, match="bounds_exceeded"):
        layout_graph(graph, **{**options, "bounds": (-10, -20, 83, 52)})


def test_default_dimensions_apply_only_to_nodes_without_overrides():
    graph = graph_for(["small", "large"], [("small", "large")])
    result = layout_graph(graph, node_width=75, node_height=41,
                          node_dimensions={"small": (12, 8)}, horizontal_spacing=9)
    assert coordinates(result)["large"][0] == 21
    assert_rectangles(result, {"small": (12, 8), "large": (75, 41)})


def test_cycles_self_loops_and_disconnected_regions_keep_valid_geometry():
    graph = graph_for(
        ["before", "a", "b", "c", "after", "self", "island", "other", "tail"],
        [("before", "a"), ("a", "b"), ("b", "c"), ("c", "a"),
         ("c", "after"), ("self", "self"), ("other", "tail")],
    )
    result = layout_graph(graph, node_width=27, node_height=19)
    positions = coordinates(result)
    assert positions["before"][0] < positions["a"][0] < positions["after"][0]
    assert positions["a"][0] == positions["b"][0] == positions["c"][0]
    assert positions["other"][0] < positions["tail"][0]
    assert set(positions) == {node["id"] for node in graph["nodes"]}
    assert result["edges"] == graph["edges"]
    assert_rectangles(result, {node["id"]: (27, 19) for node in result["nodes"]})


def test_isolated_nodes_are_stable_and_zero_spacing_allows_touching():
    graph = graph_for(["z", "a", "m"])
    result = layout_graph(graph, node_width=5, node_height=3, vertical_spacing=0,
                          horizontal_spacing=0)
    assert coordinates(result) == {"z": (0, 6), "a": (0, 0), "m": (0, 3)}
    assert_rectangles(result, {"a": (5, 3), "m": (5, 3), "z": (5, 3)})


def test_repeated_layout_is_idempotent_and_array_permutations_do_not_move_ids():
    graph = graph_for(
        ["a", "b", "c", "d", "e", "f", "g", "h"],
        [("a", "b"), ("b", "c"), ("c", "b"), ("c", "d"), ("a", "d"),
         ("f", "g"), ("f", "g"), ("h", "h")],
    )
    result = layout_graph(graph)
    assert layout_graph(result) == result
    expected = coordinates(result)
    rng = random.Random(42)
    for _ in range(12):
        shuffled = deepcopy(graph)
        rng.shuffle(shuffled["nodes"])
        rng.shuffle(shuffled["edges"])
        for node in shuffled["nodes"]:
            rng.shuffle(node["ports"])
        placed = layout_graph(shuffled)
        assert coordinates(placed) == expected
        assert [node["id"] for node in placed["nodes"]] == [node["id"] for node in shuffled["nodes"]]
        assert placed["edges"] == shuffled["edges"]


def test_preserves_every_field_except_coordinates_and_owns_returned_containers():
    graph = graph_for(["read", "write"], [("read", "write")])
    graph["title"] = "Notes \u03b1"
    graph["viewport"] = {"zoom": 1.25, "selection": ["write"]}
    graph["nodes"][0]["inputs"] = {"text": "\r\n  literal\x00", "enabled": False}
    graph["nodes"][0]["width"] = "unrelated authored field"
    graph["nodes"][0]["ports"][0]["schema"] = {"type": "string"}
    graph["edges"][0]["source"]["extra"] = [None, 13]
    graph["edges"][0]["style"] = {"color": "blue"}
    before = deepcopy(graph)
    result = layout_graph(graph)
    assert graph == before
    restored = deepcopy(result)
    for old, node in zip(graph["nodes"], restored["nodes"], strict=True):
        node["x"], node["y"] = old["x"], old["y"]
    assert restored == before
    result["viewport"]["selection"].clear()
    result["nodes"][0]["inputs"]["text"] = "edited"
    result["nodes"][0]["ports"][0]["schema"]["type"] = "number"
    result["edges"][0]["source"]["extra"].append(99)
    assert graph == before


def test_empty_and_single_node_graphs_return_new_graphs():
    graph = {"nodes": [], "edges": [], "metadata": {"name": "empty"}}
    assert layout_graph(graph) == graph
    assert layout_graph(graph) is not graph
    with pytest.raises(LayoutError, match="invalid_geometry"):
        layout_graph(graph, bounds=(0, 0, -1, 20))
    single = graph_for(["only"])
    single["nodes"][0]["ports"] = []
    result = layout_graph(single, origin=(2.5, -3.5))
    assert coordinates(result) == {"only": (2.5, -3.5)}


@pytest.mark.parametrize("cycle", [False, True])
def test_large_chains_and_cycles_do_not_depend_on_recursion_depth(cycle):
    ids = [f"node-{index:04d}" for index in range(1500)]
    connections = list(zip(ids, ids[1:]))
    if cycle:
        connections.append((ids[-1], ids[0]))
    result = layout_graph(graph_for(ids, connections), node_width=1, node_height=1,
                          horizontal_spacing=0, vertical_spacing=0)
    points = coordinates(result)
    assert len(points) == 1500
    if cycle:
        assert set(x for x, _ in points.values()) == {0}
        assert sorted(y for _, y in points.values()) == list(range(1500))
    else:
        assert [points[node][0] for node in ids] == list(range(1500))
        assert set(y for _, y in points.values()) == {0}


def test_representative_generated_dag_has_no_overlap_with_unequal_dimensions():
    rng = random.Random(71)
    ids = [f"step-{index:03d}" for index in range(80)]
    connections = [(source, target) for index, source in enumerate(ids)
                   for target in ids[index + 1:] if rng.random() < 0.04]
    sizes = {node: (rng.randrange(20, 150), rng.randrange(10, 90)) for node in ids}
    graph = graph_for(ids, connections)
    result = layout_graph(graph, node_dimensions=sizes, horizontal_spacing=13, vertical_spacing=17)
    points = coordinates(result)
    assert_rectangles(result, sizes)
    for source, target in connections:
        assert points[source][0] + sizes[source][0] + 13 <= points[target][0]


@pytest.mark.parametrize("options", [
    {"horizontal_spacing": -1}, {"vertical_spacing": math.nan},
    {"horizontal_spacing": True}, {"node_width": 0}, {"node_height": -1},
    {"node_width": math.inf}, {"node_height": "12"}, {"node_width": 10 ** 1000},
    {"origin": (0,)}, {"origin": (0, -math.inf)}, {"origin": "00"},
    {"bounds": (0, 0, 0, 10)}, {"bounds": (0, 0, 10, -1)},
    {"bounds": (0, 0, 10, math.inf)}, {"bounds": (0, 0, 10)},
    {"node_dimensions": []}, {"node_dimensions": {"a": (0, 10)}},
    {"node_dimensions": {"a": (10, math.nan)}},
    {"node_dimensions": {"a": (10,)}},
])
def test_rejects_invalid_geometry_without_mutating_input(options):
    graph = graph_for(["a"])
    before = deepcopy(graph)
    with pytest.raises(LayoutError) as caught:
        layout_graph(graph, **options)
    assert caught.value.code == "invalid_geometry"
    assert str(caught.value) == "invalid_geometry"
    assert graph == before


@pytest.mark.parametrize("axis", ["x", "y"])
@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, True, "0", None, 10 ** 1000])
def test_rejects_invalid_existing_coordinates(axis, value):
    graph = graph_for(["a"])
    graph["nodes"][0][axis] = value
    with pytest.raises(LayoutError, match="invalid_geometry"):
        layout_graph(graph)
    assert graph["nodes"][0][axis] is value


@pytest.mark.parametrize("options", [
    {"node_width": 1e308, "horizontal_spacing": 1e308},
    {"node_height": 1e308, "vertical_spacing": 1e308},
    {"origin": (1e308, 0)},
    {"bounds": (1e308, 0, 1, 1)},
    {"bounds": (1e308, 0, 1e308, 1)},
])
def test_rejects_overflow_and_unrepresentable_rectangles(options):
    graph = graph_for(["a", "b", "c"], [("a", "c")])
    before = deepcopy(graph)
    with pytest.raises(LayoutError, match="geometry_range"):
        layout_graph(graph, **options)
    assert graph == before


def test_rejects_unknown_dimension_ids_instead_of_ignoring_typo():
    with pytest.raises(LayoutError, match="unknown_node_dimension"):
        layout_graph(graph_for(["a"]), node_dimensions={"typo": (10, 10)})


@pytest.mark.parametrize("graph", [None, [], {}, {"nodes": [], "edges": {}},
                                        {"nodes": [None], "edges": []}])
def test_rejects_malformed_graph_containers(graph):
    with pytest.raises(LayoutError, match="invalid_graph"):
        layout_graph(graph)


@pytest.mark.parametrize("defect", [
    "duplicate_node", "duplicate_edge", "duplicate_port", "empty_node_id", "label",
    "ports", "port_label", "direction", "missing_node", "missing_port", "reverse_edge",
    "endpoint", "empty_edge_id", "missing_coordinate",
])
def test_rejects_ambiguous_or_dangling_graph_records(defect):
    graph = graph_for(["a", "b"], [("a", "b")])
    node, edge = graph["nodes"][0], graph["edges"][0]
    if defect == "duplicate_node":
        graph["nodes"].append(deepcopy(node))
    elif defect == "duplicate_edge":
        graph["edges"].append(deepcopy(edge))
    elif defect == "duplicate_port":
        node["ports"].append(deepcopy(node["ports"][0]))
    elif defect == "empty_node_id":
        node["id"] = ""
    elif defect == "label":
        node["label"] = 12
    elif defect == "ports":
        node["ports"] = None
    elif defect == "port_label":
        node["ports"][0]["label"] = None
    elif defect == "direction":
        node["ports"][0]["direction"] = "sideways"
    elif defect == "missing_node":
        edge["target"]["node"] = "absent"
    elif defect == "missing_port":
        edge["target"]["port"] = "absent"
    elif defect == "reverse_edge":
        edge["source"]["port"] = "in"
    elif defect == "endpoint":
        edge["target"] = "b"
    elif defect == "empty_edge_id":
        edge["id"] = ""
    else:
        del node["x"]
    # Missing coordinates are geometry failures; identity/reference errors are structural.
    expected = "invalid_geometry" if defect == "missing_coordinate" else "invalid_graph"
    before = deepcopy(graph)
    with pytest.raises(LayoutError, match=expected):
        layout_graph(graph)
    assert graph == before


def test_out_of_bounds_failure_is_atomic_and_errors_do_not_echo_payloads():
    graph = graph_for(["PRIVATE_INPUT_SENTINEL"])
    before = deepcopy(graph)
    with pytest.raises(LayoutError) as caught:
        layout_graph(graph, bounds=(0, 0, 1, 1))
    assert caught.value.code == "bounds_exceeded"
    assert str(caught.value) == "bounds_exceeded"
    assert graph == before
