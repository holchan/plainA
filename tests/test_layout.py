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


@pytest.mark.parametrize("pin_options", [{}, {"pinned_node_ids": []}])
def test_custom_dimensions_spacing_origin_and_inclusive_bounds(pin_options):
    graph = graph_for(["a", "b", "c"], [("a", "c"), ("b", "c")])
    sizes = {"a": (53, 17), "b": (11, 31), "c": (23, 29)}
    snapshot = deepcopy(sizes)
    options = dict(node_dimensions=sizes, horizontal_spacing=7, vertical_spacing=5,
                   origin=(-10, -20), bounds=(-10, -20, 83, 53), **pin_options)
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


@pytest.mark.parametrize("direction", ["left_to_right", "top_to_bottom"])
@pytest.mark.parametrize("pin_options", [{}, {"pinned_node_ids": ["read"]}])
def test_preserves_every_field_except_coordinates_and_owns_returned_containers(pin_options, direction):
    graph = graph_for(["read", "write"], [("read", "write")])
    graph["title"] = "Notes \u03b1"
    graph["viewport"] = {"zoom": 1.25, "selection": ["write"]}
    graph["nodes"][0]["inputs"] = {"text": "\r\n  literal\x00", "enabled": False}
    graph["nodes"][0]["width"] = "unrelated authored field"
    graph["nodes"][0]["ports"][0]["schema"] = {"type": "string"}
    graph["edges"][0]["source"]["extra"] = [None, 13]
    graph["edges"][0]["style"] = {"color": "blue"}
    before = deepcopy(graph)
    result = layout_graph(graph, direction=direction, **pin_options)
    assert graph == before
    if pin_options:
        assert coordinates(result)["read"] == (-17, 23)
    restored = deepcopy(result)
    for old, node in zip(graph["nodes"], restored["nodes"], strict=True):
        node["x"], node["y"] = old["x"], old["y"]
    assert restored == before
    result["viewport"]["selection"].clear()
    result["nodes"][0]["inputs"]["text"] = "edited"
    result["nodes"][0]["ports"][0]["schema"]["type"] = "number"
    result["edges"][0]["source"]["extra"].append(99)
    assert graph == before


@pytest.mark.parametrize("pin_options", [{}, {"pinned_node_ids": []}])
def test_empty_and_single_node_graphs_return_new_graphs(pin_options):
    graph = {"nodes": [], "edges": [], "metadata": {"name": "empty"}}
    assert layout_graph(graph, **pin_options) == graph
    assert layout_graph(graph, **pin_options) is not graph
    with pytest.raises(LayoutError, match="invalid_geometry"):
        layout_graph(graph, bounds=(0, 0, -1, 20), **pin_options)
    single = graph_for(["only"])
    single["nodes"][0]["ports"] = []
    result = layout_graph(single, origin=(2.5, -3.5), **pin_options)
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


@pytest.mark.parametrize("direction", ["left_to_right", "top_to_bottom"])
def test_representative_generated_dag_has_no_overlap_with_unequal_dimensions(direction):
    rng = random.Random(71)
    ids = [f"step-{index:03d}" for index in range(80)]
    connections = [(source, target) for index, source in enumerate(ids)
                   for target in ids[index + 1:] if rng.random() < 0.04]
    sizes = {node: (rng.randrange(20, 150), rng.randrange(10, 90)) for node in ids}
    graph = graph_for(ids, connections)
    result = layout_graph(graph, direction=direction, node_dimensions=sizes,
                          horizontal_spacing=13, vertical_spacing=17)
    points = coordinates(result)
    assert_rectangles(result, sizes)
    for source, target in connections:
        if direction == "left_to_right":
            assert points[source][0] + sizes[source][0] + 13 <= points[target][0]
        else:
            assert points[source][1] + sizes[source][1] + 17 <= points[target][1]


@pytest.mark.parametrize("direction", ["left_to_right", "top_to_bottom"])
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
def test_rejects_invalid_geometry_without_mutating_input(options, direction):
    graph = graph_for(["a"])
    before = deepcopy(graph)
    with pytest.raises(LayoutError) as caught:
        layout_graph(graph, direction=direction, **options)
    assert caught.value.code == "invalid_geometry"
    assert str(caught.value) == "invalid_geometry"
    assert graph == before


@pytest.mark.parametrize("direction", ["left_to_right", "top_to_bottom"])
@pytest.mark.parametrize("axis", ["x", "y"])
@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, True, "0", None, 10 ** 1000])
def test_rejects_invalid_existing_coordinates(axis, value, direction):
    graph = graph_for(["a"])
    graph["nodes"][0][axis] = value
    with pytest.raises(LayoutError, match="invalid_geometry"):
        layout_graph(graph, direction=direction)
    assert graph["nodes"][0][axis] is value


@pytest.mark.parametrize("direction", ["left_to_right", "top_to_bottom"])
@pytest.mark.parametrize("options", [
    {"node_width": 1e308, "horizontal_spacing": 1e308},
    {"node_height": 1e308, "vertical_spacing": 1e308},
    {"origin": (1e308, 0)},
    {"bounds": (1e308, 0, 1, 1)},
    {"bounds": (1e308, 0, 1e308, 1)},
])
def test_rejects_overflow_and_unrepresentable_rectangles(options, direction):
    graph = graph_for(["a", "b", "c"], [("a", "c")])
    before = deepcopy(graph)
    with pytest.raises(LayoutError, match="geometry_range"):
        layout_graph(graph, direction=direction, **options)
    assert graph == before


@pytest.mark.parametrize("direction", ["left_to_right", "top_to_bottom"])
def test_rejects_unknown_dimension_ids_instead_of_ignoring_typo(direction):
    with pytest.raises(LayoutError, match="unknown_node_dimension"):
        layout_graph(graph_for(["a"]), direction=direction, node_dimensions={"typo": (10, 10)})


@pytest.mark.parametrize("graph", [None, [], {}, {"nodes": [], "edges": {}},
                                        {"nodes": [None], "edges": []}])
def test_rejects_malformed_graph_containers(graph):
    with pytest.raises(LayoutError, match="invalid_graph"):
        layout_graph(graph)


@pytest.mark.parametrize("direction", ["left_to_right", "top_to_bottom"])
@pytest.mark.parametrize("defect", [
    "duplicate_node", "duplicate_edge", "duplicate_port", "empty_node_id", "label",
    "ports", "port_label", "direction", "missing_node", "missing_port", "reverse_edge",
    "endpoint", "empty_edge_id", "missing_coordinate",
])
def test_rejects_ambiguous_or_dangling_graph_records(defect, direction):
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
        layout_graph(graph, direction=direction)
    assert graph == before


def test_out_of_bounds_failure_is_atomic_and_errors_do_not_echo_payloads():
    graph = graph_for(["PRIVATE_INPUT_SENTINEL"])
    before = deepcopy(graph)
    with pytest.raises(LayoutError) as caught:
        layout_graph(graph, bounds=(0, 0, 1, 1))
    assert caught.value.code == "bounds_exceeded"
    assert str(caught.value) == "bounds_exceeded"
    assert graph == before


def test_multiple_pins_clear_successive_obstacles_with_variable_dimensions():
    graph = graph_for(["m1", "a-fixed", "m2", "z-fixed", "m3"])
    nodes = {node["id"]: node for node in graph["nodes"]}
    nodes["z-fixed"].update(x=-12.0, y=-18)
    nodes["a-fixed"].update(x=-6, y=0.0)
    sizes = {"m1": (8, 7), "m2": (10, 6), "m3": (12, 4),
             "z-fixed": (18, 10), "a-fixed": (5, 8)}
    overrides = {node: size for node, size in sizes.items() if node != "m2"}
    pins = ["a-fixed", "z-fixed"]
    before, sizes_before, pins_before = deepcopy(graph), deepcopy(overrides), pins.copy()
    bounds = (-12, -20, 18, 51)
    result = layout_graph(
        graph, pinned_node_ids=pins, node_width=10, node_height=6,
        node_dimensions=overrides, vertical_spacing=2, origin=(-10, -20), bounds=bounds,
    )
    assert coordinates(result) == {
        "m1": (-10, 10), "m2": (-10, 19), "m3": (-10, 27),
        "z-fixed": (-12.0, -18), "a-fixed": (-6, 0.0),
    }
    assert type(result["nodes"][3]["x"]) is float
    assert type(result["nodes"][3]["y"]) is int
    assert type(result["nodes"][1]["x"]) is int
    assert type(result["nodes"][1]["y"]) is float
    assert_rectangles(result, sizes, bounds=bounds)
    assert graph == before
    assert overrides == sizes_before
    assert pins == pins_before


def test_wide_pin_blocks_multiple_columns_and_can_reverse_its_incident_edge():
    graph = graph_for(["start", "next", "pin"], [("start", "next"), ("next", "pin")])
    graph["nodes"][2].update(x=5, y=-2)
    sizes = {"start": (10, 4), "next": (15, 7), "pin": (100, 11)}
    result = layout_graph(graph, pinned_node_ids=["pin"], node_dimensions=sizes,
                          horizontal_spacing=3, vertical_spacing=2)
    assert coordinates(result) == {"start": (0, 11), "next": (13, 11), "pin": (5, -2)}
    assert_rectangles(result, sizes)


def test_pinned_columns_keep_their_nominal_width_even_when_all_members_are_fixed():
    graph = graph_for(["source", "middle", "end"], [("source", "middle"), ("middle", "end")])
    graph["nodes"][0].update(x=-40, y=-10)
    graph["nodes"][1].update(x=100, y=50)
    sizes = {"source": (13, 7), "middle": (21, 9), "end": (5, 3)}
    result = layout_graph(graph, pinned_node_ids=["middle", "source"], node_dimensions=sizes,
                          horizontal_spacing=4, origin=(-10, -20))
    assert coordinates(result) == {"source": (-40, -10), "middle": (100, 50), "end": (32, -20)}
    assert_rectangles(result, sizes)


def test_pins_with_cycles_and_disconnected_nodes_are_idempotent_and_permutation_stable():
    graph = graph_for(
        ["before", "a", "b", "c", "after", "self", "island", "other", "tail"],
        [("before", "a"), ("a", "b"), ("b", "c"), ("c", "a"),
         ("c", "after"), ("self", "self"), ("other", "tail")],
    )
    graph["nodes"][1].update(x=3, y=-7)
    graph["nodes"][5].update(x=-50, y=12)
    sizes = {node["id"]: (10, 8) for node in graph["nodes"]}
    sizes["a"] = (15, 17)
    bounds = (-50, -10, 83, 53)
    options = dict(node_dimensions=sizes, horizontal_spacing=4, vertical_spacing=3,
                   origin=(-10, -10), bounds=bounds, pinned_node_ids=["self", "a"])
    expected = {
        "before": (-10, -10), "a": (3, -7), "b": (4, 13), "c": (4, 24),
        "after": (23, -10), "self": (-50, 12), "island": (-10, 1),
        "other": (-10, 12), "tail": (4, 35),
    }
    before = deepcopy(graph)
    result = layout_graph(graph, **options)
    assert coordinates(result) == expected
    assert_rectangles(result, sizes, bounds=bounds)
    assert layout_graph(result, **options) == result
    assert graph == before
    rng = random.Random(113)
    for _ in range(12):
        shuffled = deepcopy(graph)
        rng.shuffle(shuffled["nodes"])
        rng.shuffle(shuffled["edges"])
        pins = ["a", "self"]
        rng.shuffle(pins)
        dimension_items = list(sizes.items())
        rng.shuffle(dimension_items)
        for node in shuffled["nodes"]:
            rng.shuffle(node["ports"])
            if node["id"] not in pins:
                node.update(x=rng.randrange(-100, 100), y=rng.randrange(-100, 100))
        placed = layout_graph(shuffled, **{**options, "pinned_node_ids": pins,
                                          "node_dimensions": dict(dimension_items)})
        assert coordinates(placed) == expected
        assert_rectangles(placed, sizes, bounds=bounds)
        assert [node["id"] for node in placed["nodes"]] == [node["id"] for node in shuffled["nodes"]]
        assert placed["edges"] == shuffled["edges"]


@pytest.mark.parametrize("direction", ["left_to_right", "top_to_bottom"])
def test_all_pinned_rectangles_can_touch_each_other_and_every_bound_exactly(direction):
    graph = graph_for(["a", "b", "c", "d"], [("a", "d"), ("d", "a")])
    for node, point in zip(graph["nodes"], [(-10, -20), (-5.0, -20), (-10, -13), (-5, -13.0)], strict=True):
        node["x"], node["y"] = point
    sizes = {"a": (5, 7), "b": (7, 7), "c": (5, 11), "d": (7, 11)}
    bounds = (-10, -20, 12, 18)
    before, sizes_before = deepcopy(graph), deepcopy(sizes)
    result = layout_graph(graph, direction=direction, pinned_node_ids=["d", "b", "a", "c"], node_dimensions=sizes,
                          bounds=bounds, origin=(1e308, -1e308))
    assert result == before
    assert coordinates(result) == {"a": (-10, -20), "b": (-5.0, -20),
                                   "c": (-10, -13), "d": (-5, -13.0)}
    assert_rectangles(result, sizes, bounds=bounds)
    result["nodes"][0]["ports"].clear()
    assert graph == before
    assert sizes == sizes_before


@pytest.mark.parametrize("direction", ["left_to_right", "top_to_bottom"])
@pytest.mark.parametrize("pin_position", [(10, 0), (-10, 0), (0, 10), (0, -10)])
def test_movable_rectangles_can_touch_pins_without_being_displaced(pin_position, direction):
    graph = graph_for(["movable", "pin"])
    graph["nodes"][1]["x"], graph["nodes"][1]["y"] = pin_position
    result = layout_graph(graph, direction=direction, pinned_node_ids=["pin"], node_width=10, node_height=10,
                          bounds=(-10, -10, 30, 30))
    assert coordinates(result) == {"movable": (0, 0), "pin": pin_position}
    assert_rectangles(result, {"movable": (10, 10), "pin": (10, 10)}, bounds=(-10, -10, 30, 30))


@pytest.mark.parametrize("pins, code", [
    ("PRIVATE_PIN_SENTINEL", "invalid_pinned_nodes"),
    (("PRIVATE_PIN_SENTINEL",), "invalid_pinned_nodes"),
    ({"PRIVATE_PIN_SENTINEL"}, "invalid_pinned_nodes"),
    ({"PRIVATE_PIN_SENTINEL": True}, "invalid_pinned_nodes"),
    (True, "invalid_pinned_nodes"), (42, "invalid_pinned_nodes"),
    ([None], "invalid_pinned_nodes"), ([""], "invalid_pinned_nodes"),
    ([False], "invalid_pinned_nodes"), ([1], "invalid_pinned_nodes"),
    ([["PRIVATE_PIN_SENTINEL"]], "invalid_pinned_nodes"),
    (["PRIVATE_PIN_SENTINEL", "PRIVATE_PIN_SENTINEL"], "invalid_pinned_nodes"),
    (["PRIVATE_UNKNOWN_SENTINEL"], "unknown_pinned_node"),
])
def test_pin_selection_errors_are_payload_free_atomic_and_recoverable(pins, code):
    graph = graph_for(["PRIVATE_PIN_SENTINEL"])
    sizes = {"PRIVATE_PIN_SENTINEL": [10, 12]}
    before, sizes_before, pins_before = deepcopy(graph), deepcopy(sizes), deepcopy(pins)
    with pytest.raises(LayoutError) as caught:
        layout_graph(graph, pinned_node_ids=pins, node_dimensions=sizes)
    assert caught.value.code == str(caught.value) == code
    assert graph == before
    assert sizes == sizes_before
    assert pins == pins_before
    result = layout_graph(graph, pinned_node_ids=["PRIVATE_PIN_SENTINEL"], node_dimensions=sizes)
    assert coordinates(result) == {"PRIVATE_PIN_SENTINEL": (-17, 23)}
    assert_rectangles(result, sizes)


def test_unknown_pins_are_rejected_even_for_an_empty_graph():
    with pytest.raises(LayoutError) as caught:
        layout_graph({"nodes": [], "edges": []}, pinned_node_ids=["PRIVATE_UNKNOWN_SENTINEL"])
    assert caught.value.code == str(caught.value) == "unknown_pinned_node"


@pytest.mark.parametrize("second_position", [(0, 0), (9, 0), (0, 9), (5, 5), (-9, 0)])
def test_overlapping_pins_fail_and_correcting_selection_recovers(second_position):
    graph = graph_for(["PRIVATE_PIN_SENTINEL", "movable"])
    graph["nodes"][0].update(x=0, y=0)
    graph["nodes"][1]["x"], graph["nodes"][1]["y"] = second_position
    sizes = {"PRIVATE_PIN_SENTINEL": (10, 10), "movable": (10, 10)}
    pins = ["movable", "PRIVATE_PIN_SENTINEL"]
    before, sizes_before, pins_before = deepcopy(graph), deepcopy(sizes), pins.copy()
    with pytest.raises(LayoutError) as caught:
        layout_graph(graph, pinned_node_ids=pins, node_dimensions=sizes)
    assert caught.value.code == str(caught.value) == "overlapping_pinned_nodes"
    assert graph == before
    assert sizes == sizes_before
    assert pins == pins_before
    result = layout_graph(graph, pinned_node_ids=["PRIVATE_PIN_SENTINEL"], node_dimensions=sizes,
                          vertical_spacing=0)
    assert coordinates(result) == {"PRIVATE_PIN_SENTINEL": (0, 0), "movable": (0, 10)}
    assert_rectangles(result, sizes)


@pytest.mark.parametrize("pin_position", [(-1, 0), (0, -1), (1, 0), (0, 1)])
def test_pins_outside_each_bound_fail_and_larger_bounds_recover(pin_position):
    graph = graph_for(["PRIVATE_PIN_SENTINEL"])
    graph["nodes"][0]["x"], graph["nodes"][0]["y"] = pin_position
    sizes = {"PRIVATE_PIN_SENTINEL": (10, 10)}
    before, sizes_before = deepcopy(graph), deepcopy(sizes)
    with pytest.raises(LayoutError) as caught:
        layout_graph(graph, pinned_node_ids=["PRIVATE_PIN_SENTINEL"], node_dimensions=sizes,
                     bounds=(0, 0, 10, 10))
    assert caught.value.code == str(caught.value) == "bounds_exceeded"
    assert graph == before
    assert sizes == sizes_before
    result = layout_graph(graph, pinned_node_ids=["PRIVATE_PIN_SENTINEL"], node_dimensions=sizes,
                          bounds=(-1, -1, 12, 12))
    assert coordinates(result) == {"PRIVATE_PIN_SENTINEL": pin_position}
    assert_rectangles(result, sizes, bounds=(-1, -1, 12, 12))


def test_obstacle_placement_failure_returns_no_partial_graph_and_larger_bounds_recover():
    graph = graph_for(["pin", "movable"])
    graph["nodes"][0].update(x=0, y=0)
    sizes = {"pin": [10, 10], "movable": [10, 10]}
    pins = ["pin"]
    before, sizes_before, pins_before = deepcopy(graph), deepcopy(sizes), pins.copy()
    result = None
    with pytest.raises(LayoutError) as caught:
        result = layout_graph(graph, pinned_node_ids=pins, node_dimensions=sizes,
                              vertical_spacing=0, bounds=(0, 0, 10, 19))
    assert caught.value.code == str(caught.value) == "bounds_exceeded"
    assert result is None
    assert graph == before
    assert sizes == sizes_before
    assert pins == pins_before
    result = layout_graph(graph, pinned_node_ids=pins, node_dimensions=sizes,
                          vertical_spacing=0, bounds=(0, 0, 10, 20))
    assert coordinates(result) == {"pin": (0, 0), "movable": (0, 10)}
    assert_rectangles(result, sizes, bounds=(0, 0, 10, 20))
    assert graph == before
    assert sizes == sizes_before


@pytest.mark.parametrize("direction", ["left_to_right", "top_to_bottom"])
@pytest.mark.parametrize("options, code", [
    ({"node_width": 0}, "invalid_geometry"),
    ({"vertical_spacing": -1}, "invalid_geometry"),
    ({"origin": (math.inf, 0)}, "invalid_geometry"),
    ({"bounds": (0, 0, 0, 10)}, "invalid_geometry"),
    ({"node_dimensions": {"pin": (1, 0)}}, "invalid_geometry"),
    ({"node_dimensions": {"PRIVATE_UNKNOWN_SENTINEL": (1, 1)}}, "unknown_node_dimension"),
])
def test_all_pinned_graphs_still_validate_geometry_options(options, code, direction):
    graph = graph_for(["pin"])
    before, options_before = deepcopy(graph), deepcopy(options)
    with pytest.raises(LayoutError) as caught:
        layout_graph(graph, direction=direction, pinned_node_ids=["pin"], **options)
    assert caught.value.code == str(caught.value) == code
    assert graph == before
    assert options == options_before


@pytest.mark.parametrize("direction", ["left_to_right", "top_to_bottom"])
@pytest.mark.parametrize("axis", ["x", "y"])
@pytest.mark.parametrize("value, code", [
    (math.inf, "invalid_geometry"), (True, "invalid_geometry"),
    ("0", "invalid_geometry"), (1e308, "geometry_range"),
    (-1e308, "geometry_range"),
])
def test_all_pinned_graphs_validate_original_coordinate_geometry(axis, value, code, direction):
    graph = graph_for(["pin"])
    graph["nodes"][0][axis] = value
    before = deepcopy(graph)
    with pytest.raises(LayoutError) as caught:
        layout_graph(graph, direction=direction, pinned_node_ids=["pin"])
    assert caught.value.code == str(caught.value) == code
    assert graph == before


def test_vertical_fork_has_literal_physical_coordinates_in_authored_order():
    graph = graph_for(["d", "c", "a", "b"],
                      [("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")])
    options = dict(node_width=10, node_height=6, horizontal_spacing=3, vertical_spacing=4)
    result = layout_graph(graph, direction="top_to_bottom", **options)
    assert coordinates(result) == {"a": (0, 0), "b": (0, 10), "c": (13, 10), "d": (0, 20)}
    assert [node["id"] for node in result["nodes"]] == ["d", "c", "a", "b"]
    assert_rectangles(result, {node: (10, 6) for node in "abcd"}, bounds=(0, 0, 23, 26))
    horizontal = layout_graph(graph, direction="left_to_right", **options)
    assert coordinates(horizontal) == {"a": (0, 0), "b": (13, 0), "c": (13, 10), "d": (26, 0)}
    assert layout_graph(graph, **options) == horizontal


def test_vertical_asymmetric_sccs_unicode_and_disconnected_rows_are_stable():
    graph = graph_for(["\u03a9", "z", "a", "b", "c", "tail", "root", "i"],
                      [("root", "a"), ("a", "b"), ("b", "a"), ("b", "c"),
                       ("z", "tail"), ("\u03a9", "\u03a9")])
    sizes = {"i": (4, 9), "root": (13, 5), "z": (7, 11), "\u03a9": (3, 6),
             "a": (8, 17), "b": (11, 6), "tail": (5, 12), "c": (20, 7)}
    expected = {"i": (-10, -20), "root": (-3, -20), "z": (13, -20), "\u03a9": (23, -20),
                "a": (-10, -5), "b": (1, -5), "tail": (15, -5), "c": (-10, 16)}
    options = dict(direction="top_to_bottom", node_dimensions=sizes, horizontal_spacing=3,
                   vertical_spacing=4, origin=(-10, -20), bounds=(-10, -20, 36, 43))
    before = deepcopy(graph)
    result = layout_graph(graph, **options)
    assert coordinates(result) == expected
    assert_rectangles(result, sizes, bounds=options["bounds"])
    # Independently specified distinct movable SCC edges must advance physically down.
    for source, target in [("root", "a"), ("b", "c"), ("z", "tail")]:
        assert expected[source][1] + sizes[source][1] + 4 <= expected[target][1]
        points = coordinates(result)
        assert points[source][1] + sizes[source][1] + 4 <= points[target][1]
    assert layout_graph(result, **options) == result
    rng = random.Random(91)
    for _ in range(12):
        shuffled = deepcopy(graph)
        rng.shuffle(shuffled["nodes"])
        rng.shuffle(shuffled["edges"])
        items = list(sizes.items())
        rng.shuffle(items)
        for node in shuffled["nodes"]:
            rng.shuffle(node["ports"])
            node.update(x=rng.randrange(-100, 100), y=rng.randrange(-100, 100))
        placed = layout_graph(shuffled, **{**options, "node_dimensions": dict(items)})
        assert coordinates(placed) == expected
        assert [node["id"] for node in placed["nodes"]] == [node["id"] for node in shuffled["nodes"]]
        assert placed["edges"] == shuffled["edges"]
        assert_rectangles(placed, sizes, bounds=options["bounds"])
    assert graph == before


def test_vertical_pins_clear_in_left_edge_order_preserving_numeric_representations():
    graph = graph_for(["m1", "a-fixed", "m2", "z-fixed", "m3"])
    graph["nodes"][1].update(x=10, y=-19.0)
    graph["nodes"][3].update(x=-12.0, y=-18)
    sizes = {"m1": (8, 7), "m2": (10, 6), "m3": (12, 4),
             "z-fixed": (18, 10), "a-fixed": (5, 8)}
    options = dict(direction="top_to_bottom", pinned_node_ids=["a-fixed", "z-fixed"],
                   node_dimensions=sizes, horizontal_spacing=2, vertical_spacing=4,
                   origin=(-10, -20), bounds=(-12, -20, 63, 12))
    before, options_before = deepcopy(graph), deepcopy(options)
    result = layout_graph(graph, **options)
    expected = {"m1": (17, -20), "m2": (27, -20), "m3": (39, -20),
                "a-fixed": (10, -19.0), "z-fixed": (-12.0, -18)}
    assert coordinates(result) == expected
    assert type(result["nodes"][1]["x"]) is int
    assert type(result["nodes"][1]["y"]) is float
    assert type(result["nodes"][3]["x"]) is float
    assert type(result["nodes"][3]["y"]) is int
    assert_rectangles(result, sizes, bounds=options["bounds"])
    assert layout_graph(result, **options) == result
    for width, height in [(62, 12), (63, 11)]:
        refused = None
        with pytest.raises(LayoutError, match="^bounds_exceeded$"):
            refused = layout_graph(graph, **{**options, "bounds": (-12, -20, width, height)})
        assert refused is None
        assert graph == before and options == options_before
    # A separate proposal with corrected bounds succeeds after each refusal.
    assert coordinates(layout_graph(graph, **options)) == expected
    shuffled = deepcopy(graph)
    shuffled["nodes"].reverse()
    assert coordinates(layout_graph(shuffled, **{**options, "pinned_node_ids": ["z-fixed", "a-fixed"]})) == expected


def test_vertical_tall_wide_pin_blocks_multiple_rows_and_may_reverse_incident_edge():
    graph = graph_for(["start", "next", "pin"], [("start", "next"), ("next", "pin")])
    graph["nodes"][2].update(x=5, y=-2)
    sizes = {"start": (10, 4), "next": (15, 7), "pin": (100, 35)}
    result = layout_graph(graph, direction="top_to_bottom", pinned_node_ids=["pin"],
                          node_dimensions=sizes, horizontal_spacing=3, vertical_spacing=2,
                          bounds=(0, -2, 123, 35))
    assert coordinates(result) == {"start": (108, 0), "next": (108, 6), "pin": (5, -2)}
    assert_rectangles(result, sizes, bounds=(0, -2, 123, 35))


def test_vertical_fully_pinned_rows_reserve_nominal_tallest_dimensions():
    graph = graph_for(["source", "middle", "end"], [("source", "middle"), ("middle", "end")])
    graph["nodes"][0].update(x=-40, y=-10)
    graph["nodes"][1].update(x=100, y=50)
    sizes = {"source": (13, 7), "middle": (21, 9), "end": (5, 3)}
    result = layout_graph(graph, direction="top_to_bottom", pinned_node_ids=["middle", "source"],
                          node_dimensions=sizes, vertical_spacing=4, origin=(-10, -20))
    assert coordinates(result) == {"source": (-40, -10), "middle": (100, 50), "end": (-10, 4)}
    assert_rectangles(result, sizes)


def test_vertical_mixed_row_uses_tall_pin_nominal_height_without_using_its_position():
    graph = graph_for(["next", "pin", "start"], [("start", "next")])
    graph["nodes"][1].update(x=100, y=50)
    sizes = {"start": (10, 4), "pin": (3, 35), "next": (15, 7)}
    result = layout_graph(graph, direction="top_to_bottom", pinned_node_ids=["pin"],
                          node_dimensions=sizes, horizontal_spacing=3, vertical_spacing=2)
    assert coordinates(result) == {"start": (0, 0), "pin": (100, 50), "next": (0, 37)}
    assert_rectangles(result, sizes)


def test_vertical_zero_gaps_allow_touching_and_empty_pins_are_detached():
    graph = graph_for(["z", "a", "m"])
    options = dict(direction="top_to_bottom", node_width=5, node_height=3,
                   vertical_spacing=0, horizontal_spacing=0, bounds=(0, 0, 15, 3))
    result = layout_graph(graph, pinned_node_ids=[], **options)
    assert coordinates(result) == {"a": (0, 0), "m": (5, 0), "z": (10, 0)}
    assert_rectangles(result, {node: (5, 3) for node in "amz"}, bounds=options["bounds"])
    empty = {"nodes": [], "edges": [], "metadata": []}
    copied = layout_graph(empty, direction="top_to_bottom", pinned_node_ids=[])
    assert copied == empty and copied is not empty
    copied["metadata"].append(1)
    assert empty["metadata"] == []


class DirectionString(str):
    pass


@pytest.mark.parametrize("direction", [None, True, 1, [], {}, b"top_to_bottom", "", "TOP_TO_BOTTOM",
                                      "top-to-bottom", "PRIVATE_DIRECTION", DirectionString("top_to_bottom")])
@pytest.mark.parametrize("selection", ["empty", "all-pins", "movable"])
def test_invalid_direction_is_fixed_payload_free_even_without_placement(direction, selection):
    graph = graph_for([] if selection == "empty" else ["a"])
    pins = ["a"] if selection == "all-pins" else []
    before = deepcopy(graph)
    with pytest.raises(LayoutError) as error:
        layout_graph(graph, direction=direction, pinned_node_ids=pins)
    assert error.value.code == str(error.value) == "invalid_direction"
    assert graph == before


@pytest.mark.parametrize("defect,code", [("overlap", "overlapping_pinned_nodes"),
                                       ("unselected", "invalid_graph"),
                                       ("pin-bounds", "bounds_exceeded")])
def test_vertical_pin_refusals_validate_complete_graph_and_recover(defect, code):
    graph = graph_for(["a", "b"])
    graph["nodes"][0].update(x=0, y=0)
    graph["nodes"][1].update(x=0, y=0)
    options = dict(direction="top_to_bottom", pinned_node_ids=["a"], node_width=10,
                   node_height=6, horizontal_spacing=0, bounds=(0, 0, 20, 6))
    if defect == "overlap":
        options["pinned_node_ids"] = ["a", "b"]
    elif defect == "unselected":
        graph["nodes"][1]["ports"][0]["direction"] = "PRIVATE_DIRECTION"
    else:
        graph["nodes"][0]["x"] = -1
    before, options_before = deepcopy(graph), deepcopy(options)
    refused = None
    with pytest.raises(LayoutError) as error:
        refused = layout_graph(graph, **options)
    assert error.value.code == str(error.value) == code
    assert refused is None and graph == before and options == options_before
    corrected = deepcopy(graph)
    corrected["nodes"][0]["x"] = 0
    corrected["nodes"][1]["ports"][0]["direction"] = "in"
    result = layout_graph(corrected, **{**options, "pinned_node_ids": ["a"]})
    assert coordinates(result) == {"a": (0, 0), "b": (10, 0)}
    assert_rectangles(result, {"a": (10, 6), "b": (10, 6)}, bounds=options["bounds"])
