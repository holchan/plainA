"""Expected graph records exercise clipboard edits independently of the mapper."""

import builtins
import io
import json
import math
import subprocess
import sys
import uuid

import pytest

from plaina.edit_history import EditHistory
from plaina.graph_clipboard import (
    MAX_EDGES, ClipboardError, copy_selection, delete_edges, delete_selection, paste_selection,
    translate_selection,
)


def source_graph():
    return {
        "viewport": {"x": 7, "y": 9, "zoom": 1.5},
        "nodes": [
            {"id": "text", "label": "Text Ω", "x": -10, "y": 20,
             "ports": [{"id": "value", "label": "Value", "direction": "out", "type": "text"}],
             "value": {"lines": ["draft", None, False, 3], "reference": {"id": "external-file"}}},
            {"id": "join", "label": "Join", "x": 30.5, "y": 40,
             "ports": [{"id": "parts", "label": "Parts", "direction": "in"},
                       {"id": "value", "label": "Value", "direction": "out"}],
             "inputs": {"separator": "\n"}},
            {"id": "sink", "label": "Save", "x": 90, "y": 100,
             "ports": [{"id": "text", "label": "Text", "direction": "in"},
                       {"id": "value", "label": "Value", "direction": "out"}]},
        ],
        "edges": [
            {"id": "text-join", "source": {"node": "text", "port": "value", "note": "keep"},
             "target": {"node": "join", "port": "parts"}, "label": "content"},
            {"id": "join-sink", "source": {"node": "join", "port": "value"},
             "target": {"node": "sink", "port": "text"}},
            {"id": "sink-join", "source": {"node": "sink", "port": "value"},
             "target": {"node": "join", "port": "parts"}},
            {"id": "sink-loop", "source": {"node": "sink", "port": "value"},
             "target": {"node": "sink", "port": "text"}},
        ],
    }


def expected_copy():
    return {
        "nodes": [
            {"id": "text", "label": "Text Ω", "x": -10, "y": 20,
             "ports": [{"id": "value", "label": "Value", "direction": "out", "type": "text"}],
             "value": {"lines": ["draft", None, False, 3], "reference": {"id": "external-file"}}},
            {"id": "join", "label": "Join", "x": 30.5, "y": 40,
             "ports": [{"id": "parts", "label": "Parts", "direction": "in"},
                       {"id": "value", "label": "Value", "direction": "out"}],
             "inputs": {"separator": "\n"}},
        ],
        "edges": [
            {"id": "text-join", "source": {"node": "text", "port": "value", "note": "keep"},
             "target": {"node": "join", "port": "parts"}, "label": "content"},
        ],
    }


def expected_paste():
    return {
        "nodes": [
            {"id": "new-text", "label": "Text Ω", "x": 5, "y": 17.5,
             "ports": [{"id": "value", "label": "Value", "direction": "out", "type": "text"}],
             "value": {"lines": ["draft", None, False, 3], "reference": {"id": "external-file"}}},
            {"id": "new-join", "label": "Join", "x": 45.5, "y": 37.5,
             "ports": [{"id": "parts", "label": "Parts", "direction": "in"},
                       {"id": "value", "label": "Value", "direction": "out"}],
             "inputs": {"separator": "\n"}},
        ],
        "edges": [
            {"id": "new-text-join", "source": {"node": "new-text", "port": "value", "note": "keep"},
             "target": {"node": "new-join", "port": "parts"}, "label": "content"},
        ],
    }


def deletion_graph():
    graph = source_graph()
    graph["references"] = {"nodes": ["join", "sink"], "values": [True, False, None, 1, 0]}
    graph["edges"].extend([
        {"id": "join-sink-parallel", "source": {"node": "join", "port": "value"},
         "target": {"node": "sink", "port": "text"}},
        {"id": "join-loop", "source": {"node": "join", "port": "value"},
         "target": {"node": "join", "port": "parts"}},
        {"id": "text-sink", "source": {"node": "text", "port": "value", "ref": "join"},
         "target": {"node": "sink", "port": "text", "extra": [False, None, 0]},
         "metadata": {"reference": {"id": "join"}, "enabled": True}},
    ])
    return graph


def expected_join_deletion():
    return {
        "viewport": {"x": 7, "y": 9, "zoom": 1.5},
        "nodes": [
            {"id": "text", "label": "Text Ω", "x": -10, "y": 20,
             "ports": [{"id": "value", "label": "Value", "direction": "out", "type": "text"}],
             "value": {"lines": ["draft", None, False, 3], "reference": {"id": "external-file"}}},
            {"id": "sink", "label": "Save", "x": 90, "y": 100,
             "ports": [{"id": "text", "label": "Text", "direction": "in"},
                       {"id": "value", "label": "Value", "direction": "out"}]},
        ],
        "edges": [
            {"id": "sink-loop", "source": {"node": "sink", "port": "value"},
             "target": {"node": "sink", "port": "text"}},
            {"id": "text-sink", "source": {"node": "text", "port": "value", "ref": "join"},
             "target": {"node": "sink", "port": "text", "extra": [False, None, 0]},
             "metadata": {"reference": {"id": "join"}, "enabled": True}},
        ],
        "references": {"nodes": ["join", "sink"], "values": [True, False, None, 1, 0]},
    }


@pytest.mark.parametrize("selected,expected,removed_nodes,removed_edges", [
    (["join"], expected_join_deletion(), ("join",),
     ("text-join", "join-sink", "sink-join", "join-sink-parallel", "join-loop")),
    ([], deletion_graph(), (), ()),
    (["sink", "text", "join"],
     {"viewport": {"x": 7, "y": 9, "zoom": 1.5}, "nodes": [], "edges": [],
      "references": {"nodes": ["join", "sink"], "values": [True, False, None, 1, 0]}},
     ("text", "join", "sink"),
     ("text-join", "join-sink", "sink-join", "sink-loop", "join-sink-parallel",
      "join-loop", "text-sink")),
], ids=["partial", "empty", "complete"])
def test_delete_preserves_exact_survivors_and_reports_incident_edges_in_source_order(
    selected, expected, removed_nodes, removed_edges,
):
    graph = deletion_graph()
    original_selection = selected.copy()
    result = delete_selection(graph, selected)
    # JSON comparison also distinguishes booleans from Python's equal integers.
    assert json.dumps(result.graph) == json.dumps(expected)
    assert result.removed_node_ids == removed_nodes
    assert result.removed_edge_ids == removed_edges
    assert graph == deletion_graph()
    assert selected == original_selection
    history = EditHistory(graph)
    assert history.record(graph, result.graph, label="delete selection") is bool(selected)
    assert len(history) == int(bool(selected))
    if selected:
        assert json.dumps(history.undo()) == json.dumps(deletion_graph())
        assert json.dumps(history.redo()) == json.dumps(expected)
    else:
        assert history.current == deletion_graph()


def test_delete_multiple_nodes_removes_internal_cycle_parallel_and_self_edges():
    result = delete_selection(deletion_graph(), ["sink", "join"])
    assert result.graph == {
        "viewport": {"x": 7, "y": 9, "zoom": 1.5},
        "nodes": [
            {"id": "text", "label": "Text Ω", "x": -10, "y": 20,
             "ports": [{"id": "value", "label": "Value", "direction": "out", "type": "text"}],
             "value": {"lines": ["draft", None, False, 3], "reference": {"id": "external-file"}}},
        ],
        "edges": [],
        "references": {"nodes": ["join", "sink"], "values": [True, False, None, 1, 0]},
    }
    assert result.removed_node_ids == ("join", "sink")
    assert result.removed_edge_ids == (
        "text-join", "join-sink", "sink-join", "sink-loop", "join-sink-parallel",
        "join-loop", "text-sink",
    )


@pytest.mark.parametrize("selected", [[], ["join"]], ids=["empty", "partial"])
def test_delete_results_detach_all_nested_survivors_and_aliased_values(selected):
    graph = deletion_graph()
    graph["references"]["shared"] = graph["nodes"][0]["value"]
    original = json.dumps(graph)
    first = delete_selection(graph, selected)
    second = delete_selection(graph, selected)
    expected = json.dumps(second.graph)
    first.graph["nodes"][0]["value"]["lines"].clear()
    assert first.graph["references"]["shared"]["lines"] == ["draft", None, False, 3]
    first.graph["references"]["shared"]["reference"]["id"] = "changed"
    first.graph["nodes"][0]["ports"][0]["label"] = "changed"
    first.graph["edges"][-1]["target"]["extra"].append("changed")
    first.graph["edges"][-1]["metadata"]["reference"]["id"] = "changed"
    first.graph["viewport"]["zoom"] = 5
    first.graph["references"]["values"].clear()
    assert json.dumps(graph) == original
    assert json.dumps(second.graph) == expected
    graph["nodes"][0]["value"]["reference"].clear()
    graph["edges"][-1]["source"].clear()
    assert json.dumps(second.graph) == expected


def test_delete_and_history_leave_real_effect_and_referenced_file_untouched(tmp_path, monkeypatch):
    referenced = tmp_path / "reference.txt"
    referenced.write_bytes(b"keep referenced contents\r\n")
    effect = tmp_path / "effect.txt"
    script = tmp_path / "node.py"
    script.write_text(
        "from pathlib import Path\n"
        f"with Path({str(effect)!r}).open('a', encoding='utf-8') as output:\n"
        "    output.write('executed\\n')\n"
        f"Path({str(referenced)!r}).write_bytes(b'node changed reference')\n",
        encoding="utf-8",
    )
    command = [sys.executable, "-I", str(script)]
    # Establish that this exact scratch node really has an observable effect.
    ran = subprocess.run(command, capture_output=True, text=True, timeout=15,
                         creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert ran.returncode == 0, ran.stderr
    assert effect.read_text(encoding="utf-8") == "executed\n"
    assert referenced.read_bytes() == b"node changed reference"
    referenced.write_bytes(b"keep referenced contents\r\n")
    effect_bytes = effect.read_bytes()
    graph = deletion_graph()
    graph["nodes"][1].update(command=command, code=script.read_text(encoding="utf-8"),
                              file={"path": str(referenced), "id": "external-file"})
    original = json.dumps(graph)
    history = EditHistory(graph)
    allocator_calls = []

    def forbidden_allocator(*args, **kwargs):
        allocator_calls.append((args, kwargs))
        pytest.fail("presentation edit allocated an ID")

    def forbidden_execution(*args, **kwargs):
        pytest.fail("presentation edit launched a node")

    monkeypatch.setattr(uuid, "uuid4", forbidden_allocator)
    monkeypatch.setattr(subprocess, "Popen", forbidden_execution)
    result = delete_selection(graph, ["join"])
    assert json.dumps(result.graph) == json.dumps(expected_join_deletion())
    assert history.record(graph, result.graph, label="delete Join")
    assert len(history) == 1
    for _ in range(2):
        assert json.dumps(history.undo()) == original
        assert json.dumps(history.redo()) == json.dumps(expected_join_deletion())
        assert effect.read_bytes() == effect_bytes
        assert referenced.read_bytes() == b"keep referenced contents\r\n"
    assert allocator_calls == []
    assert json.dumps(graph) == original


def wire_graph():
    return {
        "title": "Composition", "metadata": {"values": [None, False, True, 0, 1, 1.0]},
        "nodes": [
            {"id": "shared", "label": "Text", "x": -12.5, "y": 20,
             "ports": [{"id": "out", "label": "Value", "direction": "out", "type": "text"},
                       {"id": "in", "label": "Input", "direction": "in"}],
             "value": {"draft": [None, False, 0, 1.0], "reference": {"id": "file"}}},
            {"id": "b", "label": "Capture", "x": 80, "y": 0.5,
             "ports": [{"id": "in", "label": "Input", "direction": "in"},
                       {"id": "out", "label": "Value", "direction": "out"}],
             "enabled": True},
        ],
        "edges": [
            {"id": "shared", "source": {"node": "shared", "port": "out", "extra": [False, 0]},
             "target": {"node": "b", "port": "in"}, "metadata": {"values": [None, True, 1]}},
            {"id": "parallel", "source": {"node": "shared", "port": "out"},
             "target": {"node": "b", "port": "in", "extra": [None, False, 0]},
             "metadata": {"reference": {"id": "shared"}}},
            {"id": "back", "source": {"node": "b", "port": "out"},
             "target": {"node": "shared", "port": "in"}, "active": False},
            {"id": "loop", "source": {"node": "b", "port": "out"},
             "target": {"node": "b", "port": "in"}, "value": None},
        ],
    }


def expected_wires():
    # Authored independently of wire_graph and the deletion implementation.
    return {
        "shared": {"id": "shared", "source": {"node": "shared", "port": "out", "extra": [False, 0]},
                   "target": {"node": "b", "port": "in"}, "metadata": {"values": [None, True, 1]}},
        "parallel": {"id": "parallel", "source": {"node": "shared", "port": "out"},
                     "target": {"node": "b", "port": "in", "extra": [None, False, 0]},
                     "metadata": {"reference": {"id": "shared"}}},
        "back": {"id": "back", "source": {"node": "b", "port": "out"},
                 "target": {"node": "shared", "port": "in"}, "active": False},
        "loop": {"id": "loop", "source": {"node": "b", "port": "out"},
                 "target": {"node": "b", "port": "in"}, "value": None},
    }


def expected_wire_graph(edges):
    return {
        "title": "Composition", "metadata": {"values": [None, False, True, 0, 1, 1.0]},
        "nodes": [
            {"id": "shared", "label": "Text", "x": -12.5, "y": 20,
             "ports": [{"id": "out", "label": "Value", "direction": "out", "type": "text"},
                       {"id": "in", "label": "Input", "direction": "in"}],
             "value": {"draft": [None, False, 0, 1.0], "reference": {"id": "file"}}},
            {"id": "b", "label": "Capture", "x": 80, "y": 0.5,
             "ports": [{"id": "in", "label": "Input", "direction": "in"},
                       {"id": "out", "label": "Value", "direction": "out"}],
             "enabled": True},
        ],
        "edges": edges,
    }


@pytest.mark.parametrize("selected,survivors,removed", [
    (["shared"], ("parallel", "back", "loop"), ("shared",)),
    (["loop", "parallel"], ("shared", "back"), ("parallel", "loop")),
    (["loop"], ("shared", "parallel", "back"), ("loop",)),
    (["back"], ("shared", "parallel", "loop"), ("back",)),
    ([], ("shared", "parallel", "back", "loop"), ()),
    (["loop", "back", "parallel", "shared"], (), ("shared", "parallel", "back", "loop")),
], ids=["shared-node-id", "reversed-multi-wire", "self", "cycle", "empty", "all"])
def test_delete_edges_preserves_exact_nodes_metadata_and_order(selected, survivors, removed):
    graph = wire_graph()
    original, selection_before = json.dumps(graph), selected.copy()
    records = expected_wires()
    expected = expected_wire_graph([records[identity] for identity in survivors])
    result = delete_edges(graph, selected)
    # JSON distinguishes null/booleans/integers/floats throughout every record.
    assert json.dumps(result.graph) == json.dumps(expected)
    assert result.removed_node_ids == ()
    assert result.removed_edge_ids == removed
    assert json.dumps(graph) == original
    assert selected == selection_before
    history = EditHistory(graph)
    assert history.record(graph, result.graph, label="Remove wires") is bool(selected)
    assert len(history) == int(bool(selected))
    if selected:
        assert json.dumps(history.undo()) == original
        assert json.dumps(history.redo()) == json.dumps(expected)


@pytest.mark.parametrize("selected", [[], ["loop"], ["loop", "back", "parallel", "shared"]])
def test_delete_edges_detaches_repeated_results_inputs_and_aliased_containers(selected):
    graph = wire_graph()
    graph["metadata"]["shared"] = graph["nodes"][0]["value"]
    original = json.dumps(graph)
    first, second = delete_edges(graph, selected), delete_edges(graph, selected)
    expected = json.dumps(second.graph)
    first.graph["nodes"][0]["value"]["draft"].clear()
    assert first.graph["metadata"]["shared"]["draft"] == [None, False, 0, 1.0]
    first.graph["metadata"]["shared"]["reference"].clear()
    first.graph["metadata"]["values"].clear()
    first.graph["nodes"][0]["ports"][0]["type"] = "changed"
    if first.graph["edges"]:
        first.graph["edges"][0]["source"]["extra"].append("changed")
        first.graph["edges"][0]["metadata"]["values"].clear()
    assert json.dumps(graph) == original
    assert json.dumps(second.graph) == expected
    graph["nodes"][0]["value"]["reference"].clear()
    graph["nodes"][1]["ports"].clear()
    graph["edges"][1]["target"]["extra"].clear()
    graph["metadata"]["values"].clear()
    assert json.dumps(second.graph) == expected


@pytest.mark.parametrize("selection,code", [
    (["b"], "unknown_selection"), (["absent"], "unknown_selection"),
    (["shared", "shared"], "duplicate_selection"), ("shared", "invalid_selection"),
    (None, "invalid_selection"), (("shared",), "unsupported_type"),
    ([None], "invalid_id"), ([True], "invalid_id"), ([""], "invalid_id"),
    (["bad\n"], "invalid_id"), (["x" * 257], "invalid_id"),
    (["\N{GREEK CAPITAL LETTER OMEGA}" * 129], "invalid_id"),
    ([str(index) for index in range(MAX_EDGES + 1)], "invalid_selection"),
    (["x" * 1_048_577], "byte_limit"), ([None] * 100_001, "value_limit"),
])
def test_delete_edges_refuses_invalid_selection_atomically_and_allows_correction(selection, code):
    graph = wire_graph()
    original, selected_before = json.dumps(graph), json.dumps(selection)
    history = EditHistory(graph)
    with pytest.raises(ClipboardError, match=f"^{code}$"):
        result = delete_edges(graph, selection)
        history.record(graph, result.graph)
    assert json.dumps(graph) == original
    assert json.dumps(selection) == selected_before
    assert len(history) == 0 and history.redo_count == 0
    assert json.dumps(history.current) == original
    corrected = delete_edges(graph, ["loop", "parallel"])
    expected = expected_wire_graph([expected_wires()["shared"], expected_wires()["back"]])
    assert json.dumps(corrected.graph) == json.dumps(expected)
    assert history.record(graph, corrected.graph)
    assert len(history) == 1


def test_delete_edges_accepts_max_edges_short_ids_and_preserves_selection_budgets():
    node = {"id": "a", "label": "A", "x": 0, "y": 0, "ports": [
        {"id": "out", "label": "Out", "direction": "out"},
        {"id": "in", "label": "In", "direction": "in"}]}
    graph = {"nodes": [node], "edges": [
        {"id": str(index), "source": {"node": "a", "port": "out"},
         "target": {"node": "a", "port": "in"}} for index in range(MAX_EDGES)
    ], "metadata": {"saved": None}}
    selection = [str(index) for index in reversed(range(MAX_EDGES))]
    result = delete_edges(graph, selection)
    assert result.graph == {"nodes": [{
        "id": "a", "label": "A", "x": 0, "y": 0, "ports": [
            {"id": "out", "label": "Out", "direction": "out"},
            {"id": "in", "label": "In", "direction": "in"}]}],
        "edges": [], "metadata": {"saved": None}}
    assert result.removed_node_ids == ()
    assert result.removed_edge_ids == tuple(str(index) for index in range(MAX_EDGES))
    assert len(graph["edges"]) == MAX_EDGES
    assert selection == [str(index) for index in reversed(range(MAX_EDGES))]
    nested = None
    for _ in range(33):
        nested = [nested]
    selected_before = json.dumps(nested)
    rejects("depth_limit", delete_edges, graph, nested)
    assert json.dumps(nested) == selected_before
    graph["edges"].append({"id": "overflow", "source": {"node": "a", "port": "out"},
                           "target": {"node": "a", "port": "in"}})
    original = json.dumps(graph)
    rejects("graph_limit", delete_edges, graph, [])
    assert json.dumps(graph) == original


def test_delete_edges_history_does_not_execute_or_change_real_files(tmp_path, monkeypatch):
    reference = tmp_path / "reference.txt"
    reference.write_bytes(b"retained source\r\n")
    effect, script = tmp_path / "effect.txt", tmp_path / "node.py"
    script.write_text(
        "from pathlib import Path\n"
        f"with Path({str(effect)!r}).open('a', encoding='utf-8') as output:\n"
        "    output.write('executed\\n')\n"
        f"Path({str(reference)!r}).write_bytes(b'node changed reference')\n",
        encoding="utf-8",
    )
    command = [sys.executable, "-I", str(script)]
    ran = subprocess.run(command, capture_output=True, text=True, timeout=15,
                         creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert ran.returncode == 0, ran.stderr
    assert effect.read_text(encoding="utf-8") == "executed\n"
    assert reference.read_bytes() == b"node changed reference"
    reference.write_bytes(b"retained source\r\n")
    effect_before, reference_before = effect.read_bytes(), reference.read_bytes()
    script_before = script.read_bytes()
    graph = wire_graph()
    node_data = {"command": command, "code": script.read_text(encoding="utf-8"),
                 "file": {"id": "file", "path": str(reference)}}
    graph["nodes"][0].update(node_data)
    expected = expected_wire_graph([expected_wires()["shared"], expected_wires()["back"]])
    expected["nodes"][0].update(node_data)
    original = json.dumps(graph)
    history = EditHistory(graph)

    def forbidden(*args, **kwargs):
        pytest.fail("presentation edit allocated, executed or read a source")

    monkeypatch.setattr(uuid, "uuid4", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    # Observe source reads while leaving independent read_bytes checks available.
    monkeypatch.setattr(type(script), "read_text", forbidden)
    with pytest.raises(ClipboardError, match="^unknown_selection$"):
        refused = delete_edges(graph, ["loop", "missing"])
        history.record(graph, refused.graph)
    assert len(history) == 0 and json.dumps(history.current) == original
    assert effect.read_bytes() == effect_before
    assert reference.read_bytes() == reference_before
    result = delete_edges(graph, ["loop", "parallel"])
    assert result.removed_node_ids == ()
    assert result.removed_edge_ids == ("parallel", "loop")
    assert json.dumps(result.graph) == json.dumps(expected)
    assert history.record(graph, result.graph, label="Remove two wires")
    assert (len(history), history.undo_count, history.redo_count) == (1, 1, 0)
    assert effect.read_bytes() == effect_before
    assert reference.read_bytes() == reference_before
    for _ in range(2):
        assert json.dumps(history.undo()) == original
        assert (history.undo_count, history.redo_count) == (0, 1)
        assert effect.read_bytes() == effect_before
        assert reference.read_bytes() == reference_before
        assert json.dumps(history.redo()) == json.dumps(expected)
        assert (history.undo_count, history.redo_count) == (1, 0)
        assert effect.read_bytes() == effect_before
        assert reference.read_bytes() == reference_before
    assert script.read_bytes() == script_before
    assert json.dumps(graph) == original


def fresh_id(kind, identity):
    return "new-" + identity


def paste(graph, selection, **kwargs):
    return paste_selection(graph, selection, id_factory=kwargs.get("id_factory", fresh_id),
                           offset=kwargs.get("offset", {"x": 15, "y": -2.5}))


def rejects(code, operation, *args, **kwargs):
    with pytest.raises(ClipboardError) as caught:
        operation(*args, **kwargs)
    assert caught.value.code == code
    assert str(caught.value) == code


def translation_graph():
    return {
        "viewport": {"x": 7, "y": 9, "zoom": 1.5},
        "metadata": {"values": [None, False, 0], "reference": {"node": "a"}},
        "nodes": [
            {"id": "a", "label": "Text", "x": -10, "y": 20,
             "ports": [{"id": "out", "label": "Value", "direction": "out",
                        "metadata": {"x": 8, "values": [None, False, 0]}}],
             "value": {"reference": {"id": "b", "path": "unresolved.txt"}, "x": 99}},
            {"id": "b", "label": "Join", "x": 30.5, "y": 40,
             "ports": [{"id": "in", "label": "Input", "direction": "in"},
                       {"id": "out", "label": "Value", "direction": "out"}]},
            {"id": "c", "label": "Capture", "x": 90, "y": 100,
             "ports": [{"id": "in", "label": "Input", "direction": "in"},
                       {"id": "out", "label": "Value", "direction": "out"}], "enabled": False},
        ],
        "edges": [
            {"id": "a", "source": {"node": "a", "port": "out", "x": 4},
             "target": {"node": "b", "port": "in", "values": [None, False, 0]}},
            {"id": "parallel", "source": {"node": "a", "port": "out"},
             "target": {"node": "b", "port": "in"}, "metadata": {"reference": "a"}},
            {"id": "boundary", "source": {"node": "b", "port": "out"},
             "target": {"node": "c", "port": "in"}},
            {"id": "back", "source": {"node": "c", "port": "out"},
             "target": {"node": "b", "port": "in"}},
            {"id": "loop", "source": {"node": "b", "port": "out"},
             "target": {"node": "b", "port": "in"}, "value": None},
        ],
    }


@pytest.mark.parametrize("selected,expected", [
    (["a", "b"], {
        "viewport": {"x": 7, "y": 9, "zoom": 1.5},
        "metadata": {"values": [None, False, 0], "reference": {"node": "a"}},
        "nodes": [
            {"id": "a", "label": "Text", "x": -12.5, "y": 17,
             "ports": [{"id": "out", "label": "Value", "direction": "out",
                        "metadata": {"x": 8, "values": [None, False, 0]}}],
             "value": {"reference": {"id": "b", "path": "unresolved.txt"}, "x": 99}},
            {"id": "b", "label": "Join", "x": 28.0, "y": 37,
             "ports": [{"id": "in", "label": "Input", "direction": "in"},
                       {"id": "out", "label": "Value", "direction": "out"}]},
            {"id": "c", "label": "Capture", "x": 90, "y": 100,
             "ports": [{"id": "in", "label": "Input", "direction": "in"},
                       {"id": "out", "label": "Value", "direction": "out"}], "enabled": False},
        ],
        "edges": [
            {"id": "a", "source": {"node": "a", "port": "out", "x": 4},
             "target": {"node": "b", "port": "in", "values": [None, False, 0]}},
            {"id": "parallel", "source": {"node": "a", "port": "out"},
             "target": {"node": "b", "port": "in"}, "metadata": {"reference": "a"}},
            {"id": "boundary", "source": {"node": "b", "port": "out"},
             "target": {"node": "c", "port": "in"}},
            {"id": "back", "source": {"node": "c", "port": "out"},
             "target": {"node": "b", "port": "in"}},
            {"id": "loop", "source": {"node": "b", "port": "out"},
             "target": {"node": "b", "port": "in"}, "value": None},
        ],
    }),
    (["a", "b", "c"], {
        "viewport": {"x": 7, "y": 9, "zoom": 1.5},
        "metadata": {"values": [None, False, 0], "reference": {"node": "a"}},
        "nodes": [
            {"id": "a", "label": "Text", "x": -12.5, "y": 17,
             "ports": [{"id": "out", "label": "Value", "direction": "out",
                        "metadata": {"x": 8, "values": [None, False, 0]}}],
             "value": {"reference": {"id": "b", "path": "unresolved.txt"}, "x": 99}},
            {"id": "b", "label": "Join", "x": 28.0, "y": 37,
             "ports": [{"id": "in", "label": "Input", "direction": "in"},
                       {"id": "out", "label": "Value", "direction": "out"}]},
            {"id": "c", "label": "Capture", "x": 87.5, "y": 97,
             "ports": [{"id": "in", "label": "Input", "direction": "in"},
                       {"id": "out", "label": "Value", "direction": "out"}], "enabled": False},
        ],
        "edges": [
            {"id": "a", "source": {"node": "a", "port": "out", "x": 4},
             "target": {"node": "b", "port": "in", "values": [None, False, 0]}},
            {"id": "parallel", "source": {"node": "a", "port": "out"},
             "target": {"node": "b", "port": "in"}, "metadata": {"reference": "a"}},
            {"id": "boundary", "source": {"node": "b", "port": "out"},
             "target": {"node": "c", "port": "in"}},
            {"id": "back", "source": {"node": "c", "port": "out"},
             "target": {"node": "b", "port": "in"}},
            {"id": "loop", "source": {"node": "b", "port": "out"},
             "target": {"node": "b", "port": "in"}, "value": None},
        ],
    }),
    ([], {
        "viewport": {"x": 7, "y": 9, "zoom": 1.5},
        "metadata": {"values": [None, False, 0], "reference": {"node": "a"}},
        "nodes": [
            {"id": "a", "label": "Text", "x": -10, "y": 20,
             "ports": [{"id": "out", "label": "Value", "direction": "out",
                        "metadata": {"x": 8, "values": [None, False, 0]}}],
             "value": {"reference": {"id": "b", "path": "unresolved.txt"}, "x": 99}},
            {"id": "b", "label": "Join", "x": 30.5, "y": 40,
             "ports": [{"id": "in", "label": "Input", "direction": "in"},
                       {"id": "out", "label": "Value", "direction": "out"}]},
            {"id": "c", "label": "Capture", "x": 90, "y": 100,
             "ports": [{"id": "in", "label": "Input", "direction": "in"},
                       {"id": "out", "label": "Value", "direction": "out"}], "enabled": False},
        ],
        "edges": [
            {"id": "a", "source": {"node": "a", "port": "out", "x": 4},
             "target": {"node": "b", "port": "in", "values": [None, False, 0]}},
            {"id": "parallel", "source": {"node": "a", "port": "out"},
             "target": {"node": "b", "port": "in"}, "metadata": {"reference": "a"}},
            {"id": "boundary", "source": {"node": "b", "port": "out"},
             "target": {"node": "c", "port": "in"}},
            {"id": "back", "source": {"node": "c", "port": "out"},
             "target": {"node": "b", "port": "in"}},
            {"id": "loop", "source": {"node": "b", "port": "out"},
             "target": {"node": "b", "port": "in"}, "value": None},
        ],
    }),
], ids=["partial-with-boundary", "all", "empty"])
def test_translate_preserves_complete_graph_and_records_one_reversible_edit(
    selected, expected, tmp_path, monkeypatch,
):
    effect, reference = tmp_path / "effect.txt", tmp_path / "reference.txt"
    effect.write_bytes(b"one prior effect\n")
    reference.write_bytes(b"opaque source\x00\xff")
    effect_before, reference_before = effect.read_bytes(), reference.read_bytes()
    original_open, original_io_open = builtins.open, io.open
    calls = []

    def assert_files_unchanged():
        # Independent real reads bypass the guarded product-facing open functions.
        with original_io_open(effect, "rb") as stream:
            assert stream.read() == effect_before
        with original_io_open(reference, "rb") as stream:
            assert stream.read() == reference_before

    def forbidden(*args, **kwargs):
        calls.append("effect or allocation")
        pytest.fail("presentation translation invoked an effect or allocated an ID")

    def guard_open(opener):
        def guarded(file, *args, **kwargs):
            if str(file) in (str(reference), str(effect), "unresolved.txt"):
                calls.append("referenced file access")
                pytest.fail("presentation translation accessed a referenced file")
            return opener(file, *args, **kwargs)
        return guarded

    graph = translation_graph()
    # Only scratch paths vary; author the expected reference separately.
    graph["effect"] = {"command": ["sentinel", str(effect)], "file": {"path": str(reference)}}
    expected["effect"] = {"command": ["sentinel", str(effect)], "file": {"path": str(reference)}}
    before = json.dumps(graph)
    offset = {"x": -2.5, "y": -3}
    with monkeypatch.context() as guarded:
        guarded.setattr(uuid, "uuid4", forbidden)
        guarded.setattr(subprocess, "Popen", forbidden)
        guarded.setattr(builtins, "open", guard_open(original_open))
        guarded.setattr(io, "open", guard_open(original_io_open))
        for selection in (selected, list(reversed(selected))):
            selection_before = selection.copy()
            history = EditHistory(graph)
            with pytest.raises(ClipboardError, match="^unknown_selection$"):
                refused = translate_selection(graph, ["a", "missing"], offset=offset)
                history.record(graph, refused)
            assert (len(history), history.undo_count, history.redo_count) == (0, 0, 0)
            assert json.dumps(history.current) == before
            assert_files_unchanged()
            result = translate_selection(graph, selection, offset=offset)
            assert json.dumps(result) == json.dumps(expected)
            assert history.record(graph, result, label="Move group") is bool(selected)
            assert len(history) == int(bool(selected))
            assert_files_unchanged()
            if selected:
                assert history.edits[0].label == "Move group"
                assert json.dumps(history.undo()) == before
                assert (history.undo_count, history.redo_count) == (0, 1)
                assert_files_unchanged()
                assert json.dumps(history.redo()) == json.dumps(expected)
                assert (history.undo_count, history.redo_count) == (1, 0)
                assert_files_unchanged()
            assert json.dumps(graph) == before
            assert selection == selection_before
    assert calls == []
    assert effect.read_bytes() == effect_before and reference.read_bytes() == reference_before
    assert offset == {"x": -2.5, "y": -3}


@pytest.mark.parametrize("selected", [[], ["a", "b"]])
def test_translation_detaches_nested_values_repeated_results_and_input_aliases(selected):
    graph = translation_graph()
    shared = {"values": [None, False, 0]}
    graph["metadata"] = graph["nodes"][0]["value"] = shared
    before = json.dumps(graph)
    first = translate_selection(graph, selected, offset={"x": 1, "y": 2})
    second = translate_selection(graph, selected, offset={"x": 1, "y": 2})
    second_before = json.dumps(second)
    first["metadata"]["values"].append("edit")
    assert first["nodes"][0]["value"] == {"values": [None, False, 0]}
    first["nodes"][0]["value"]["values"].clear()
    first["nodes"][0]["ports"][0]["metadata"]["values"].append("port edit")
    first["edges"][0]["target"]["values"].clear()
    first["viewport"]["x"] = 999
    assert json.dumps(graph) == before
    assert json.dumps(second) == second_before
    shared["values"].append("input edit")
    assert json.dumps(second) == second_before


@pytest.mark.parametrize("zero", [0, 0.0, -0.0])
@pytest.mark.parametrize("axis", ["x", "y"])
def test_translation_zero_axis_preserves_numeric_type_and_floating_sign(zero, axis):
    graph = {"nodes": [
        {"id": "negative", "label": "N", "x": -0.0, "y": -0.0, "ports": []},
        {"id": "positive", "label": "P", "x": 0.0, "y": 0.0, "ports": []},
        {"id": "integer", "label": "I", "x": 0, "y": 0, "ports": []},
    ], "edges": []}
    other = "y" if axis == "x" else "x"
    offset = {axis: zero, other: 0.25}
    result = translate_selection(graph, ["integer", "positive", "negative"], offset=offset)
    for node, kind, sign in zip(result["nodes"], (float, float, int), (-1, 1, 1)):
        assert type(node[axis]) is kind
        assert node[axis] == 0 and math.copysign(1, node[axis]) == sign
        assert type(node[other]) is float and node[other] == 0.25
    assert math.copysign(1, graph["nodes"][0][other]) == -1


def test_translation_uses_exact_integer_and_ordinary_float_addition_without_rounding():
    graph = {"nodes": [
        {"id": "a", "label": "A", "x": 999_999_999, "y": 0.1, "ports": []},
    ], "edges": []}
    result = translate_selection(graph, ["a"], offset={"x": -999_999_998, "y": 0.2})
    assert result == {"nodes": [
        {"id": "a", "label": "A", "x": 1, "y": 0.30000000000000004, "ports": []},
    ], "edges": []}
    assert type(result["nodes"][0]["x"]) is int
    assert type(result["nodes"][0]["y"]) is float


@pytest.mark.parametrize("sign", [-1, 1])
def test_translation_late_coordinate_overflow_is_atomic_and_correction_succeeds(sign):
    graph = {"nodes": [
        {"id": "a", "label": "A", "x": 0, "y": 0, "ports": []},
        {"id": "b", "label": "B", "x": sign * 999_999_999, "y": 0, "ports": []},
    ], "edges": []}
    before = json.dumps(graph)
    prior = translate_selection(graph, ["a", "b"], offset={"x": sign, "y": 0})
    prior_before = json.dumps(prior)
    history = EditHistory(graph)
    with pytest.raises(ClipboardError, match="^invalid_position$") as caught:
        refused = translate_selection(graph, ["b", "a"], offset={"x": sign * 2, "y": 1})
        history.record(graph, refused)
    assert caught.value.code == "invalid_position"
    assert (len(history), history.undo_count, history.redo_count) == (0, 0, 0)
    assert json.dumps(history.current) == before
    assert json.dumps(graph) == before and json.dumps(prior) == prior_before
    corrected = translate_selection(graph, ["b", "a"], offset={"x": sign, "y": 0})
    assert json.dumps(corrected) == prior_before
    assert corrected["nodes"][1]["x"] == sign * 1_000_000_000
    assert type(corrected["nodes"][1]["x"]) is int


@pytest.mark.parametrize("selection,code", [
    (["missing"], "unknown_selection"), (["a", "a"], "duplicate_selection"),
    ("a", "invalid_selection"), (None, "invalid_selection"),
    (("a",), "unsupported_type"), ([True], "invalid_id"), ([""], "invalid_id"),
    (["bad\n"], "invalid_id"), (["x" * 257], "invalid_id"),
    (["a"] * 1001, "invalid_selection"), (["x" * 1_048_577], "byte_limit"),
    ([None] * 100_001, "value_limit"),
])
def test_translation_refuses_invalid_selection_without_mutation(selection, code):
    graph = translation_graph()
    before, selected_before = json.dumps(graph), json.dumps(selection)
    rejects(code, translate_selection, graph, selection, offset={"x": 1, "y": 2})
    assert json.dumps(graph) == before and json.dumps(selection) == selected_before


@pytest.mark.parametrize("selected", [[], ["a", "b"]])
@pytest.mark.parametrize("offset,code", [
    (None, "invalid_offset"), ([], "invalid_offset"), ({}, "invalid_offset"),
    ({"x": 1}, "invalid_offset"), ({"x": 0, "y": 0, "extra": 0}, "invalid_offset"),
    ({"x": True, "y": 0}, "invalid_position"),
    ({"x": 0, "y": "1"}, "invalid_position"),
    ({"x": 1_000_000_001, "y": 0}, "invalid_position"),
    ({"x": 0, "y": -1_000_000_001}, "invalid_position"),
    ({"x": float("nan"), "y": 0}, "non_finite_number"),
    ({"x": 0, "y": float("inf")}, "non_finite_number"),
    ({"x": float("-inf"), "y": 0}, "non_finite_number"),
    ({"x": (1,), "y": 0}, "unsupported_type"),
    ({"x": "x" * 1_048_577, "y": 0}, "byte_limit"),
    ({"x": [None] * 100_001, "y": 0}, "value_limit"),
])
def test_translation_validates_offset_even_for_empty_selection(selected, offset, code):
    graph = translation_graph()
    before, offset_before = json.dumps(graph), json.dumps(offset)
    rejects(code, translate_selection, graph, selected, offset=offset)
    assert json.dumps(graph) == before and json.dumps(offset) == offset_before


def test_translation_inclusive_codec_depth_value_and_byte_budgets():
    graph = {"nodes": [], "edges": [], "metadata": None}
    nested = None
    for _ in range(31):
        nested = [nested]
    graph["metadata"] = nested  # Root plus 31 lists is exactly 32 containers.
    assert translate_selection(graph, [], offset={"x": 0, "y": 0}) == graph
    graph["metadata"] = [nested]
    rejects("depth_limit", translate_selection, graph, [], offset={"x": 0, "y": 0})
    rejects("depth_limit", translate_selection, translation_graph(), [[nested]],
            offset={"x": 0, "y": 0})
    rejects("depth_limit", translate_selection, translation_graph(), [],
            offset={"x": [nested], "y": 0})
    graph["metadata"] = [None] * 99_993  # Root, three keys and three values add seven.
    assert translate_selection(graph, [], offset={"x": 0, "y": 0}) == graph
    graph["metadata"].append(None)
    rejects("value_limit", translate_selection, graph, [], offset={"x": 0, "y": 0})

    graph = {"nodes": [{"id": "a", "label": "A", "x": 9, "y": 0, "ports": []}],
             "edges": [], "padding": ""}
    size = len(json.dumps(graph, separators=(",", ":")).encode("utf-8"))
    graph["padding"] = "p" * (1_048_576 - size)
    original = json.dumps(graph)
    assert len(json.dumps(graph, separators=(",", ":")).encode("utf-8")) == 1_048_576
    prior = translate_selection(graph, ["a"], offset={"x": 0, "y": 0})
    rejects("byte_limit", translate_selection, graph, ["a"], offset={"x": 1, "y": 0})
    assert json.dumps(graph) == original and json.dumps(prior) == original
    corrected = translate_selection(graph, ["a"], offset={"x": -1, "y": 0})
    assert corrected["nodes"][0]["x"] == 8 and type(corrected["nodes"][0]["x"]) is int
    assert corrected["padding"] == graph["padding"]
    graph["padding"] += "p"
    rejects("byte_limit", translate_selection, graph, [], offset={"x": 0, "y": 0})


def test_translation_offset_limits_and_noop_without_nodes():
    graph = {"nodes": [{"id": "a", "label": "A", "x": 0, "y": 0, "ports": []}],
             "edges": []}
    result = translate_selection(graph, ["a"], offset={"x": -1_000_000_000, "y": 1_000_000_000})
    assert result == {"nodes": [
        {"id": "a", "label": "A", "x": -1_000_000_000, "y": 1_000_000_000, "ports": []},
    ], "edges": []}
    assert translate_selection(result, ["a"], offset={"x": 1_000_000_000, "y": -1_000_000_000}) == graph
    empty = {"nodes": [], "edges": [], "metadata": [False, None, 0]}
    detached = translate_selection(empty, [], offset={"x": 1_000_000_000, "y": -1_000_000_000})
    assert detached == {"nodes": [], "edges": [], "metadata": [False, None, 0]}
    detached["metadata"].clear()
    assert empty["metadata"] == [False, None, 0]


def test_copy_preserves_records_and_reports_only_crossing_edges_in_source_order():
    graph = source_graph()
    selected = ["join", "text"]  # Selection order does not reorder graph records.
    result = copy_selection(graph, selected)
    assert result.graph == expected_copy()
    assert result.excluded_edge_ids == ("join-sink", "sink-join")
    assert graph == source_graph()
    assert selected == ["join", "text"]


def test_json_roundtrip_paste_and_recopy_have_independent_expected_records():
    clipboard = json.loads(json.dumps(copy_selection(source_graph(), ["text", "join"]).graph))
    calls = []

    def allocate(kind, old_id):
        calls.append((kind, old_id))
        return fresh_id(kind, old_id)

    result = paste({"nodes": [], "edges": []}, clipboard, id_factory=allocate)
    assert result.graph == expected_paste()
    assert result.node_ids == {"text": "new-text", "join": "new-join"}
    assert result.edge_ids == {"text-join": "new-text-join"}
    assert calls == [("node", "text"), ("node", "join"), ("edge", "text-join")]
    recopied = copy_selection(result.graph, ["new-text", "new-join"])
    assert recopied.graph == expected_paste()
    assert recopied.excluded_edge_ids == ()
    assert clipboard == expected_copy()


def test_paste_appends_to_destination_preserves_metadata_and_all_existing_records():
    target, clipboard = source_graph(), expected_copy()
    result = paste(target, clipboard)
    assert result.graph == {"viewport": {"x": 7, "y": 9, "zoom": 1.5},
                            "nodes": source_graph()["nodes"] + expected_paste()["nodes"],
                            "edges": source_graph()["edges"] + expected_paste()["edges"]}
    assert target == source_graph()
    assert clipboard == expected_copy()


def test_empty_selection_and_paste_are_detached_noops_without_allocator_calls():
    def forbidden(*args):
        pytest.fail("empty paste called the allocator")

    result = copy_selection(source_graph(), [])
    assert result.graph == {"nodes": [], "edges": []}
    assert result.excluded_edge_ids == ()
    target = source_graph()
    pasted = paste(target, result.graph, id_factory=forbidden, offset={"x": 0, "y": 0})
    assert pasted.graph == source_graph()
    assert pasted.node_ids == pasted.edge_ids == {}
    pasted.graph["viewport"]["x"] = 99
    assert target == source_graph()


def test_cycles_parallel_edges_and_self_edges_keep_their_exact_endpoints():
    graph = {"nodes": [
        {"id": "a", "label": "A", "x": 0, "y": 0, "ports": [
            {"id": "i", "label": "In", "direction": "in"},
            {"id": "o", "label": "Out", "direction": "out"}]},
    ], "edges": [
        {"id": "loop1", "source": {"node": "a", "port": "o"}, "target": {"node": "a", "port": "i"}},
        {"id": "loop2", "source": {"node": "a", "port": "o"}, "target": {"node": "a", "port": "i"}},
    ]}
    clipboard = copy_selection(graph, ["a"])
    assert clipboard.graph == graph
    result = paste({"nodes": [], "edges": []}, clipboard.graph, offset={"x": 0, "y": 0})
    assert result.graph == {"nodes": [
        {"id": "new-a", "label": "A", "x": 0, "y": 0, "ports": [
            {"id": "i", "label": "In", "direction": "in"},
            {"id": "o", "label": "Out", "direction": "out"}]},
    ], "edges": [
        {"id": "new-loop1", "source": {"node": "new-a", "port": "o"}, "target": {"node": "new-a", "port": "i"}},
        {"id": "new-loop2", "source": {"node": "new-a", "port": "o"}, "target": {"node": "new-a", "port": "i"}},
    ]}


def test_copy_and_paste_share_no_mutable_containers_even_for_aliased_source_values():
    source = source_graph()
    source["nodes"][1]["inputs"]["shared"] = source["nodes"][0]["value"]
    copied = copy_selection(source, ["text", "join"])
    copied.graph["nodes"][0]["value"]["lines"].append("copy edit")
    assert copied.graph["nodes"][1]["inputs"]["shared"] == {
        "lines": ["draft", None, False, 3], "reference": {"id": "external-file"}}
    source["nodes"][1]["inputs"].pop("shared")
    assert source == source_graph()

    clipboard, target = expected_copy(), source_graph()
    first = paste(target, clipboard)
    second = paste(target, clipboard)
    first.graph["nodes"][3]["value"]["lines"][0] = "changed"
    first.graph["nodes"][3]["ports"][0]["label"] = "changed"
    first.graph["edges"][4]["source"]["note"] = "changed"
    first.graph["nodes"][0]["value"]["lines"].clear()
    assert second.graph["nodes"][3:] == expected_paste()["nodes"]
    assert second.graph["edges"][4:] == expected_paste()["edges"]
    assert second.graph["nodes"][:3] == source_graph()["nodes"]
    assert target == source_graph()
    assert clipboard == expected_copy()
    clipboard["nodes"][0]["value"]["lines"].clear()
    target["edges"][0]["source"]["note"] = "target edit"
    assert second.graph["nodes"][3:] == expected_paste()["nodes"]
    assert second.graph["edges"][:4] == source_graph()["edges"]


@pytest.mark.parametrize("selection,code", [
    (["missing"], "unknown_selection"), (["text", "text"], "duplicate_selection"),
    ("text", "invalid_selection"), ([None], "invalid_id"), ([""], "invalid_id"),
    (["x" * 257], "invalid_id"), (["bad\n"], "invalid_id"), (["Ω" * 129], "invalid_id"),
])
@pytest.mark.parametrize("operation", [copy_selection, delete_selection])
def test_invalid_selection_is_rejected(selection, code, operation):
    graph = source_graph()
    before_selection = json.dumps(selection)
    history = EditHistory(graph)
    with pytest.raises(ClipboardError, match=f"^{code}$"):
        result = operation(graph, selection)
        history.record(graph, result.graph)
    assert graph == source_graph()
    assert json.dumps(selection) == before_selection
    assert len(history) == 0
    assert history.current == source_graph()


@pytest.mark.parametrize("selection,code", [
    (None, "invalid_selection"), (("text",), "unsupported_type"), ([True], "invalid_id"),
    (["text"] * 1001, "invalid_selection"), (["x" * 1_048_577], "byte_limit"),
    ([None] * 100_001, "value_limit"),
], ids=["null", "tuple", "boolean-id", "selection-count", "selection-bytes", "selection-values"])
def test_delete_invalid_or_oversized_selection_does_not_record_an_edit(selection, code):
    graph = source_graph()
    original = json.dumps(selection)
    history = EditHistory(graph)
    with pytest.raises(ClipboardError, match=f"^{code}$"):
        result = delete_selection(graph, selection)
        history.record(graph, result.graph)
    assert graph == source_graph()
    assert json.dumps(selection) == original
    assert len(history) == 0
    assert history.current == source_graph()


def test_delete_accepts_full_selection_at_node_limit_and_validates_selection_depth():
    graph = {"nodes": [{"id": str(index), "label": "Text", "x": 0, "y": 0, "ports": []}
                       for index in range(1000)], "edges": [], "metadata": {"saved": None}}
    selection = [str(index) for index in reversed(range(1000))]
    result = delete_selection(graph, selection)
    assert result.graph == {"nodes": [], "edges": [], "metadata": {"saved": None}}
    assert result.removed_node_ids == tuple(str(index) for index in range(1000))
    assert result.removed_edge_ids == ()
    nested = None
    for _ in range(33):
        nested = [nested]
    original = json.dumps(nested)
    rejects("depth_limit", delete_selection, graph, nested)
    assert json.dumps(nested) == original
    assert len(graph["nodes"]) == 1000
    assert selection == [str(index) for index in reversed(range(1000))]


@pytest.mark.parametrize("change,code", [
    (lambda g: g.pop("nodes"), "invalid_graph"),
    (lambda g: g.update(edges={}), "invalid_graph"),
    (lambda g: g["nodes"].append(g["nodes"][0]), "duplicate_node_id"),
    (lambda g: g["edges"].append(g["edges"][0]), "duplicate_edge_id"),
    (lambda g: g["nodes"][0].pop("label"), "invalid_node"),
    (lambda g: g["nodes"][0].update(label=9), "invalid_node"),
    (lambda g: g["nodes"][0].update(x=True), "invalid_position"),
    (lambda g: g["nodes"][0].update(y=1_000_000_001), "invalid_position"),
    (lambda g: g["nodes"][0].update(ports={}), "invalid_ports"),
    (lambda g: g["nodes"][0]["ports"].append(g["nodes"][0]["ports"][0]), "duplicate_port_id"),
    (lambda g: g["nodes"][0]["ports"][0].update(direction="sideways"), "invalid_ports"),
    (lambda g: g["edges"][0].pop("source"), "invalid_edge"),
    (lambda g: g["edges"][0].update(source="text.value"), "invalid_endpoint"),
    (lambda g: g["edges"][0]["source"].pop("port"), "invalid_endpoint"),
    (lambda g: g["edges"][0]["source"].update(node="missing"), "invalid_endpoint"),
    (lambda g: g["edges"][0]["source"].update(port="missing"), "invalid_endpoint"),
    (lambda g: g["edges"][0]["source"].update(node="join", port="parts"), "invalid_endpoint"),
    (lambda g: g["edges"][0]["target"].update(port="value"), "invalid_endpoint"),
    (lambda g: g["edges"][3]["source"].update(node="absent"), "invalid_endpoint"),
])
def test_malformed_graphs_are_rejected_even_outside_selection_before_id_allocation(change, code):
    graph = source_graph()
    change(graph)
    rejects(code, copy_selection, graph, ["text"])
    original = json.dumps(graph)
    for selection in ([], ["text"], ["sink", "join", "text"]):
        selected_before = selection.copy()
        rejects(code, translate_selection, graph, selection, offset={"x": 1, "y": 2})
        assert json.dumps(graph) == original and selection == selected_before
        history = EditHistory(graph)
        with pytest.raises(ClipboardError, match=f"^{code}$"):
            result = delete_selection(graph, selection)
            history.record(graph, result.graph)
        assert json.dumps(graph) == original
        assert selection == selected_before
        assert len(history) == 0
        assert json.dumps(history.current) == original

    for selection in ([], ["text-join"], ["sink-loop"]):
        selected_before = selection.copy()
        with pytest.raises(ClipboardError, match=f"^{code}$"):
            delete_edges(graph, selection)
        assert json.dumps(graph) == original
        assert selection == selected_before

    def forbidden(*args):
        pytest.fail("invalid graph called allocator")

    rejects(code, paste, graph, expected_copy(), id_factory=forbidden)
    rejects(code, paste, {"nodes": [], "edges": []}, graph, id_factory=forbidden)


@pytest.mark.parametrize("identity", ["text", "join", "text-join", "sink", "sink-loop", "new-text"])
def test_collisions_with_original_destination_or_generated_id_are_atomic(identity):
    target, clipboard, calls = source_graph(), expected_copy(), []

    def allocate(kind, old_id):
        calls.append((kind, old_id))
        return "new-text" if len(calls) == 1 else identity

    rejects("id_collision", paste, target, clipboard, id_factory=allocate)
    assert len(calls) == 2  # No hidden retry, including a cross-namespace collision.
    assert target == source_graph()
    assert clipboard == expected_copy()


def test_edge_id_collision_with_new_node_is_rejected_and_clipboard_ids_cannot_be_reused():
    outputs = iter(["new-text", "new-join", "new-text"])
    rejects("id_collision", paste, source_graph(), expected_copy(), id_factory=lambda *args: next(outputs))
    rejects("id_collision", paste, {"nodes": [], "edges": []}, expected_copy(),
            id_factory=lambda kind, old_id: old_id)


@pytest.mark.parametrize("value", [None, 3, True, "", "\ud800", "bad\x7f", "Ω" * 129])
def test_invalid_factory_results_fail_without_source_mutation(value):
    graph, clipboard = source_graph(), expected_copy()
    rejects("invalid_id", paste, graph, clipboard, id_factory=lambda *args: value)
    assert graph == source_graph()
    assert clipboard == expected_copy()


def test_allocator_exception_is_visible_without_partial_graph_changes():
    graph, clipboard = source_graph(), expected_copy()
    calls = []

    def allocate(kind, identity):
        calls.append(identity)
        if len(calls) == 2:
            raise RuntimeError("allocator unavailable")
        return "new-text"

    with pytest.raises(RuntimeError, match="allocator unavailable"):
        paste(graph, clipboard, id_factory=allocate)
    assert graph == source_graph()
    assert clipboard == expected_copy()


@pytest.mark.parametrize("offset,code", [
    (None, "invalid_offset"), ({"x": 0}, "invalid_offset"),
    ({"x": 0, "y": 0, "zoom": 1}, "invalid_offset"),
    ({"x": True, "y": 0}, "invalid_position"), ({"x": "1", "y": 0}, "invalid_position"),
    ({"x": 1_000_000_000, "y": 0}, "invalid_position"),
    ({"x": float("inf"), "y": 0}, "non_finite_number"),
])
def test_bad_offsets_and_shifted_positions_fail_before_allocator(offset, code):
    def forbidden(*args):
        pytest.fail("invalid offset called allocator")

    rejects(code, paste, source_graph(), expected_copy(), offset=offset, id_factory=forbidden)


def test_offset_is_mandatory_and_factory_must_be_callable():
    with pytest.raises(TypeError):
        paste_selection(source_graph(), expected_copy(), id_factory=fresh_id)
    rejects("invalid_factory", paste, source_graph(), expected_copy(), id_factory=None)


@pytest.mark.parametrize("value,code", [
    (float("nan"), "non_finite_number"), (float("inf"), "non_finite_number"),
    (b"bytes", "unsupported_type"), ((1, 2), "unsupported_type"),
    ({1: "not a string key"}, "unsupported_key"), ("\ud800", "invalid_unicode"),
    ("x" * 1_048_577, "byte_limit"), (lambda: pytest.fail("callback ran"), "unsupported_type"),
], ids=["nan", "infinity", "bytes", "tuple", "key", "unicode", "byte-budget", "callback"])
def test_hostile_or_unbounded_node_values_are_rejected_without_interpretation(value, code):
    graph = source_graph()
    graph["nodes"][0]["value"] = value
    rejects(code, copy_selection, graph, ["text"])
    rejects(code, paste, source_graph(), graph)
    rejects(code, delete_selection, graph, ["sink"])
    rejects(code, delete_edges, graph, [])
    rejects(code, translate_selection, graph, [], offset={"x": 0, "y": 0})
    assert graph["nodes"][0]["value"] is value


def test_cycles_depth_and_value_counts_have_visible_bounded_failures():
    graph = source_graph()
    cycle = []
    cycle.append(cycle)
    graph["nodes"][0]["value"] = cycle
    rejects("cyclic_value", copy_selection, graph, ["text"])
    rejects("cyclic_value", delete_selection, graph, ["sink"])
    rejects("cyclic_value", delete_edges, graph, ["sink-loop"])
    rejects("cyclic_value", translate_selection, graph, [], offset={"x": 0, "y": 0})
    assert graph["nodes"][0]["value"] is cycle and cycle[0] is cycle
    nested = None
    for _ in range(33):
        nested = [nested]
    graph["nodes"][0]["value"] = nested
    rejects("depth_limit", copy_selection, graph, ["text"])
    rejects("depth_limit", delete_selection, graph, ["sink"])
    rejects("depth_limit", delete_edges, graph, [])
    assert graph["nodes"][0]["value"] is nested
    graph["nodes"][0]["value"] = [None] * 100_001
    rejects("value_limit", copy_selection, graph, ["text"])
    rejects("value_limit", delete_selection, graph, ["sink"])
    rejects("value_limit", delete_edges, graph, ["sink-loop"])
    assert graph["nodes"][0]["value"] == [None] * 100_001


def test_custom_objects_never_run_conversion_copy_iteration_or_execution_hooks():
    class Hostile:
        def __deepcopy__(self, memo):
            pytest.fail("deepcopy hook ran")

        def __iter__(self):
            pytest.fail("iteration hook ran")

        def __repr__(self):
            pytest.fail("repr hook ran")

        def __call__(self):
            pytest.fail("node callback ran")

    class HostileDict(dict):
        def items(self):
            pytest.fail("mapping hook ran")

    for value in (Hostile(), HostileDict()):
        graph = source_graph()
        graph["nodes"][0]["value"] = value
        rejects("unsupported_type", copy_selection, graph, ["text"])
        rejects("unsupported_type", paste, {"nodes": [], "edges": []}, graph)
        rejects("unsupported_type", delete_selection, graph, ["sink"])
        rejects("unsupported_type", delete_edges, graph, ["sink-loop"])
        rejects("unsupported_type", delete_edges, source_graph(), value)
        rejects("unsupported_type", translate_selection, graph, [], offset={"x": 0, "y": 0})
        rejects("unsupported_type", translate_selection, source_graph(), value, offset={"x": 0, "y": 0})
        rejects("unsupported_type", translate_selection, source_graph(), [], offset=value)
        assert graph["nodes"][0]["value"] is value
    rejects("unsupported_type", copy_selection, HostileDict(), [])
    rejects("unsupported_type", delete_selection, HostileDict(), [])
    rejects("unsupported_type", delete_edges, HostileDict(), [])
    rejects("unsupported_type", translate_selection, HostileDict(), [], offset={"x": 0, "y": 0})


def test_graph_port_and_combined_destination_bounds():
    node = {"id": "a", "label": "A", "x": 0, "y": 0, "ports": []}
    graph = {"nodes": [dict(node, id=str(index)) for index in range(1000)], "edges": []}
    moved = translate_selection(graph, [str(index) for index in reversed(range(1000))],
                                offset={"x": 1, "y": -1})
    assert moved == {"nodes": [
        {"id": str(index), "label": "A", "x": 1, "y": -1, "ports": []}
        for index in range(1000)], "edges": []}
    assert copy_selection(graph, ["999"]).graph == {
        "nodes": [{"id": "999", "label": "A", "x": 0, "y": 0, "ports": []}], "edges": []}
    rejects("graph_limit", paste, graph, {"nodes": [node], "edges": []})
    graph["nodes"].append(dict(node, id="1000"))
    rejects("graph_limit", translate_selection, graph, [], offset={"x": 0, "y": 0})
    rejects("graph_limit", copy_selection, graph, [])
    rejects("graph_limit", delete_selection, graph, ["0"])
    rejects("graph_limit", delete_edges, graph, [])
    node["ports"] = [{"id": str(index), "label": "P", "direction": "out"} for index in range(257)]
    rejects("invalid_ports", translate_selection, {"nodes": [node], "edges": []}, [],
            offset={"x": 0, "y": 0})
    rejects("invalid_ports", copy_selection, {"nodes": [node], "edges": []}, ["a"])
    rejects("invalid_ports", delete_selection, {"nodes": [node], "edges": []}, ["a"])
    rejects("invalid_ports", delete_edges, {"nodes": [node], "edges": []}, [])
    graph = source_graph()
    graph["edges"] = [dict(graph["edges"][0], id=str(index)) for index in range(5001)]
    rejects("graph_limit", translate_selection, graph, [], offset={"x": 0, "y": 0})
    rejects("graph_limit", copy_selection, graph, [])
    rejects("graph_limit", delete_selection, graph, ["text"])


def test_output_byte_budget_is_checked_after_merging_and_generation():
    target = {"nodes": [], "edges": [], "title": "x" * 600_000}
    clipboard = expected_copy()
    clipboard["nodes"][0]["value"] = "y" * 600_000
    rejects("byte_limit", paste, target, clipboard)
    assert target == {"nodes": [], "edges": [], "title": "x" * 600_000}
    assert clipboard["nodes"][0]["value"] == "y" * 600_000


def test_inclusive_coordinate_port_and_edge_bounds_and_combined_edge_limit():
    graph = {"nodes": [
        {"id": "a", "label": "A", "x": -1_000_000_000, "y": 1_000_000_000,
         "ports": [{"id": str(index), "label": "P", "direction": "out"} for index in range(255)]
                  + [{"id": "in", "label": "Input", "direction": "in"}]},
    ], "edges": [
        {"id": str(index), "source": {"node": "a", "port": "0"},
         "target": {"node": "a", "port": "in"}} for index in range(5000)
    ]}
    assert copy_selection(graph, ["a"]).graph == graph
    moved = translate_selection(graph, ["a"], offset={"x": 1, "y": -1})
    assert moved["nodes"] == [
        {"id": "a", "label": "A", "x": -999_999_999, "y": 999_999_999,
         "ports": [{"id": str(index), "label": "P", "direction": "out"} for index in range(255)]
                  + [{"id": "in", "label": "Input", "direction": "in"}]},
    ]
    assert moved["edges"] == [
        {"id": str(index), "source": {"node": "a", "port": "0"},
         "target": {"node": "a", "port": "in"}} for index in range(5000)
    ]
    shifted = paste({"nodes": [], "edges": []}, graph, offset={"x": 1, "y": -1})
    assert shifted.graph["nodes"][0]["x"] == -999_999_999
    assert shifted.graph["nodes"][0]["y"] == 999_999_999
    assert shifted.graph["edges"][4999] == {
        "id": "new-4999", "source": {"node": "new-a", "port": "0"},
        "target": {"node": "new-a", "port": "in"}}
    rejects("graph_limit", paste, graph, expected_copy())


def test_markup_and_code_strings_remain_literal_node_values():
    graph = {"nodes": [{"id": "literal", "label": "<script>run()</script>", "x": 0, "y": 0,
                        "ports": [], "value": "__import__('os').system('never')"}], "edges": []}
    result = paste({"nodes": [], "edges": []}, copy_selection(graph, ["literal"]).graph,
                   offset={"x": 0, "y": 0})
    assert result.graph == {"nodes": [
        {"id": "new-literal", "label": "<script>run()</script>", "x": 0, "y": 0,
         "ports": [], "value": "__import__('os').system('never')"}], "edges": []}
