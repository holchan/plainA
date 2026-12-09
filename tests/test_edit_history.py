"""Behavioral checks for local graph-edit undo/redo."""

import json
from pathlib import Path
import re
import subprocess
import sys

import pytest

from plaina.edit_history import EditHistory, EditHistoryError
from test_package import installed_package, run


def graph(*, nodes=(), edges=()):
    return {"nodes": list(nodes), "edges": list(edges)}


def node(identity, x=0):
    return {"id": identity, "x": x, "ports": []}


def test_record_undo_redo_use_detached_snapshots():
    initial = graph(nodes=[node("a")])
    moved = graph(nodes=[node("a", 12)])
    history = EditHistory(initial)

    assert history.record(initial, moved, label="move") is True
    moved["nodes"][0]["x"] = 99
    returned = history.undo()
    assert returned == graph(nodes=[node("a")])
    returned["nodes"][0]["x"] = 77
    assert history.redo() == graph(nodes=[node("a", 12)])
    assert history.edits[0].label == "move"
    assert history.can_undo is True and history.can_redo is False


def test_drag_group_is_one_edit_and_noop_group_is_coalesced():
    start = graph(nodes=[node("a", 0)])
    history = EditHistory(start)
    history.begin_group(label="drag")
    assert history.update_group(graph(nodes=[node("a", 4)])) is True
    assert history.update_group(graph(nodes=[node("a", 9)])) is True
    assert history.end_group() is True
    assert len(history) == 1
    assert history.undo() == start
    assert history.redo() == graph(nodes=[node("a", 9)])

    history.begin_group()
    assert history.end_group() is False
    assert len(history) == 1

    history.begin_group()
    assert history.record(graph(nodes=[node("a", 9)]), graph(nodes=[node("a", 11)])) is True
    assert history.record(graph(nodes=[node("a", 11)]), graph(nodes=[node("a", 13)])) is True
    assert history.end_group() is True
    assert len(history) == 2
    assert history.undo() == graph(nodes=[node("a", 9)])
    assert history.redo() == graph(nodes=[node("a", 13)])


def test_deleted_node_connections_restore_as_part_of_snapshot():
    before = graph(
        nodes=[node("source"), node("target")],
        edges=[{"id": "wire", "source": {"node": "source", "port": "out"},
                "target": {"node": "target", "port": "in"}}],
    )
    after = graph(nodes=[node("source")], edges=[])
    history = EditHistory(before)
    assert history.record(before, after, label="delete target")
    assert history.undo() == before
    assert history.redo() == after


def test_deletion_restores_all_incident_connections_and_preserves_other_edges():
    before = {
        "nodes": [{"id": "text"}, {"id": "join"}, {"id": "file"}],
        "edges": [
            {"id": "in", "source": {"node": "text", "port": "out"},
             "target": {"node": "join", "port": "parts"}},
            {"id": "out", "source": {"node": "join", "port": "value"},
             "target": {"node": "file", "port": "text"}},
            {"id": "other", "source": {"node": "text", "port": "out"},
             "target": {"node": "file", "port": "label"}},
        ],
    }
    after = {
        "nodes": [{"id": "text"}, {"id": "file"}],
        "edges": [{"id": "other", "source": {"node": "text", "port": "out"},
                   "target": {"node": "file", "port": "label"}}],
    }
    history = EditHistory(before)
    assert history.record(before, after)
    assert history.undo() == before
    assert history.redo() == after


def test_new_edit_after_undo_discards_redo_branch():
    a = graph(nodes=[node("a", 0)])
    b = graph(nodes=[node("a", 1)])
    c = graph(nodes=[node("a", 2)])
    branch = graph(nodes=[node("a", 3)])
    history = EditHistory(a)
    history.record(a, b)
    history.record(b, c)
    assert history.undo() == b
    assert history.record(b, branch) is True
    assert history.redo() is None
    assert history.current == branch


def test_bound_discards_oldest_undo_steps():
    snapshots = [graph(nodes=[node("a", position)]) for position in range(4)]
    history = EditHistory(snapshots[0], max_edits=2)
    history.record(snapshots[0], snapshots[1])
    history.record(snapshots[1], snapshots[2])
    history.record(snapshots[2], snapshots[3])
    assert len(history) == 2
    assert history.undo() == snapshots[2]
    assert history.undo() == snapshots[1]
    assert history.undo() is None


def test_noop_and_invalid_edits_do_not_change_history():
    state = graph(nodes=[node("a")])
    history = EditHistory(state)
    assert history.record(state, state) is False
    assert len(history) == 0
    with pytest.raises(EditHistoryError) as stale:
        history.record(graph(nodes=[node("other")]), state)
    assert stale.value.code == "stale_before"
    with pytest.raises(EditHistoryError) as invalid:
        history.record(state, {"nodes": [{"id": "a", "metadata": {"bad": {1, 2}}}], "edges": []})
    assert invalid.value.code == "unsupported_type"
    assert history.current == state


def test_group_exception_restores_start_without_recording():
    state = graph(nodes=[node("a")])
    changed = graph(nodes=[node("a", 5)])
    history = EditHistory(state)
    with pytest.raises(RuntimeError):
        with history.group(label="drag"):
            history.update_group(changed)
            raise RuntimeError("cancelled local edit")
    assert history.current == state
    assert len(history) == 0


def test_invalid_group_completion_restores_start_and_clears_group():
    state = graph(nodes=[node("a")])
    changed = graph(nodes=[node("a", 5)])
    history = EditHistory(state)
    history.begin_group()
    history.update_group(changed)
    with pytest.raises(EditHistoryError) as rejected:
        history.end_group({"nodes": object(), "edges": []})
    assert rejected.value.code == "unsupported_type"
    assert history.current == state
    assert len(history) == 0
    assert history.record(state, changed)


def test_json_null_is_a_valid_snapshot_distinct_from_empty_history():
    empty = EditHistory()
    null_state = EditHistory(None)
    assert empty.has_current is False
    assert null_state.has_current is True
    assert null_state.current is None


def test_json_boolean_and_number_are_distinct_snapshots():
    history = EditHistory({"value": True})
    assert history.record({"value": True}, {"value": 1}) is True
    assert history.undo()["value"] is True
    assert type(history.redo()["value"]) is int


def test_object_key_order_is_a_noop_but_nested_scalar_type_changes_are_edits():
    history = EditHistory({"nodes": [{"value": True}], "edges": []})
    assert history.record(
        {"edges": [], "nodes": [{"value": True}]},
        {"nodes": [{"value": True}], "edges": []},
    ) is False
    assert history.record(
        {"nodes": [{"value": True}], "edges": []},
        {"edges": [], "nodes": [{"value": 1}]},
    ) is True
    with pytest.raises(EditHistoryError, match="^stale_before$"):
        history.record({"nodes": [{"value": True}], "edges": []}, {})
    assert history.undo()["nodes"][0]["value"] is True
    assert type(history.redo()["nodes"][0]["value"]) is int


def test_initial_current_and_inspected_edits_do_not_share_mutable_values():
    initial = graph(nodes=[node("a")])
    history = EditHistory(initial)
    initial["nodes"].clear()
    assert history.current == graph(nodes=[node("a")])
    current = history.current
    current["nodes"][0]["ports"].append("unsaved")
    assert history.record(graph(nodes=[node("a")]), graph(nodes=[node("a", 2)]))
    history.edits[0].before["nodes"].clear()
    next(iter(history)).after["nodes"][0]["x"] = 200
    assert history.undo() == graph(nodes=[node("a")])
    returned = history.redo()
    returned["nodes"].clear()
    assert history.current == graph(nodes=[node("a", 2)])


def test_empty_and_null_snapshots_use_counts_to_distinguish_history_ends():
    history = EditHistory()
    assert history.undo() is None and history.redo() is None
    assert (history.undo_count, history.redo_count) == (0, 0)
    assert history.record(None, {"nodes": [], "edges": []})
    assert history.has_current
    assert history.undo() is None  # A successful restore of JSON null.
    assert history.can_undo is False and history.can_redo is True
    assert history.current is None
    assert history.redo() == {"nodes": [], "edges": []}
    assert history.redo() is None


def test_noop_and_cancelled_group_preserve_existing_redo_branch():
    history = EditHistory({"x": 0})
    history.record({"x": 0}, {"x": 1})
    history.record({"x": 1}, {"x": 2})
    assert history.undo() == {"x": 1}
    assert history.record({"x": 1}, {"x": 1}) is False
    history.begin_group()
    history.update_group({"x": 8})
    history.update_group({"x": 1})
    assert history.end_group() is False
    assert (history.undo_count, history.redo_count) == (1, 1)
    history.begin_group()
    history.update_group({"x": 9})
    returned = history.cancel_group()
    assert returned == {"x": 1}
    returned["x"] = 100
    assert history.redo() == {"x": 2}


def test_group_commit_after_undo_invalidates_branch_and_obeys_bound():
    history = EditHistory({"x": 0}, max_edits=1)
    history.record({"x": 0}, {"x": 1})
    assert history.undo() == {"x": 0}
    with history.group(label="drag") as edit:
        edit.update_group({"x": 3})
        edit.update_group({"x": 4})
        assert edit.current == {"x": 4}
        assert len(edit) == 1  # The old branch stays until commit.
    assert history.redo_count == 0
    assert history.undo() == {"x": 0}
    assert history.redo() == {"x": 4}
    history.begin_group()
    history.update_group({"x": 6})
    assert history.end_group({"x": 7}, label="final position")
    assert len(history) == 1
    assert history.edits[0].label == "final position"
    assert history.undo() == {"x": 4}
    assert history.undo() is None
    assert history.redo() == {"x": 7}


def test_group_inputs_are_detached_and_failed_update_preserves_preview():
    start = {"position": [0, 0]}
    history = EditHistory()
    history.begin_group(start, label="drag")
    start["position"].clear()
    moved = {"position": [12, 8]}
    assert history.update_group(moved)
    assert history.update_group(moved) is False
    moved["position"].clear()
    with pytest.raises(EditHistoryError, match="^unsupported_type$"):
        history.update_group({"position": object()})
    with pytest.raises(EditHistoryError, match="^stale_before$"):
        history.record({"position": [0, 0]}, {"position": [9, 9]})
    assert history.current == {"position": [12, 8]}
    assert history.end_group()
    assert history.undo() == {"position": [0, 0]}
    assert history.redo() == {"position": [12, 8]}


@pytest.mark.parametrize("operation", ["undo", "redo", "begin_group"])
def test_active_group_rejects_navigation_and_nesting_without_losing_preview(operation):
    history = EditHistory({"x": 0})
    history.record({"x": 0}, {"x": 1})
    history.begin_group()
    history.update_group({"x": 2})
    with pytest.raises(EditHistoryError, match="^group_active$"):
        getattr(history, operation)()
    assert history.current == {"x": 2}
    assert history.cancel_group() == {"x": 1}
    assert history.undo() == {"x": 0}


@pytest.mark.parametrize("operation", ["update_group", "end_group", "cancel_group"])
def test_missing_group_is_an_explicit_failure(operation):
    history = EditHistory()
    args = ({},) if operation == "update_group" else ()
    with pytest.raises(EditHistoryError, match="^no_group$"):
        getattr(history, operation)(*args)
    assert not history.has_current


def test_group_requires_an_initial_snapshot():
    history = EditHistory()
    with pytest.raises(EditHistoryError, match="^missing_initial$"):
        history.begin_group()
    history.begin_group(None)
    assert history.end_group({"nodes": []})
    assert history.undo() is None and history.can_redo


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_group_exception_preserves_redo_and_propagates_original_error(error):
    history = EditHistory({"x": 0})
    history.record({"x": 0}, {"x": 1})
    history.undo()
    with pytest.raises(error, match="cancelled"):
        with history.group():
            history.update_group({"x": 2})
            raise error("cancelled")
    assert history.current == {"x": 0}
    assert history.redo() == {"x": 1}


@pytest.mark.parametrize("max_edits", [0, -1, True, 1.5, "2", None])
def test_invalid_bounds_are_rejected(max_edits):
    with pytest.raises(EditHistoryError, match="^invalid_max_edits$"):
        EditHistory(max_edits=max_edits)


@pytest.mark.parametrize("value,code", [
    ({1: "bad key"}, "unsupported_key"), ((1, 2), "unsupported_type"),
    ({1, 2}, "unsupported_type"), (b"bytes", "unsupported_type"),
    (float("nan"), "non_finite_number"), (float("inf"), "non_finite_number"),
    ("\ud800", "invalid_unicode"), ("x" * 1_048_577, "byte_limit"),
], ids=["key", "tuple", "set", "bytes", "nan", "infinity", "unicode", "size"])
def test_invalid_snapshot_rejection_is_atomic_including_redo(value, code):
    with pytest.raises(EditHistoryError, match=f"^{code}$"):
        EditHistory(value)
    empty = EditHistory()
    with pytest.raises(EditHistoryError, match=f"^{code}$"):
        empty.record(None, value)
    assert not empty.has_current
    history = EditHistory({"x": 0})
    history.record({"x": 0}, {"x": 1})
    history.undo()
    for before, after in (({"x": 0}, value), (value, {"x": 2})):
        with pytest.raises(EditHistoryError, match=f"^{code}$"):
            history.record(before, after)
        assert history.current == {"x": 0}
        assert (history.undo_count, history.redo_count) == (0, 1)
    history.begin_group()
    history.update_group({"x": 3})
    with pytest.raises(EditHistoryError, match=f"^{code}$"):
        history.end_group(value)
    assert history.current == {"x": 0}
    assert history.redo() == {"x": 1}


@pytest.mark.parametrize("label", [1, True, "x" * 257, "\N{GREEK CAPITAL LETTER OMEGA}" * 129, "\ud800"])
def test_invalid_labels_do_not_mutate_history_and_abort_group_completion(label):
    history = EditHistory({"x": 0})
    for operation in (
        lambda: history.record({"x": 0}, {"x": 1}, label=label),
        lambda: history.begin_group(label=label),
    ):
        with pytest.raises(EditHistoryError, match="^invalid_label$"):
            operation()
        assert history.current == {"x": 0} and len(history) == 0
    history.begin_group()
    history.update_group({"x": 2})
    with pytest.raises(EditHistoryError, match="^invalid_label$"):
        history.end_group(label=label)
    assert history.current == {"x": 0} and len(history) == 0
    assert history.record({"x": 0}, {"x": 3})


def test_inclusive_snapshot_and_label_budgets_and_cycle_rejection():
    history = EditHistory("x" * 1_048_574)  # Quotes occupy the final two bytes.
    assert len(history.current) == 1_048_574
    nested = None
    for _ in range(64):
        nested = [nested]
    assert EditHistory(nested).has_current
    with pytest.raises(EditHistoryError, match="^depth_limit$"):
        EditHistory([nested])
    assert EditHistory([None] * 99_999).has_current  # Includes the root value.
    with pytest.raises(EditHistoryError, match="^value_limit$"):
        EditHistory([None] * 100_000)
    cycle = []
    cycle.append(cycle)
    with pytest.raises(EditHistoryError, match="^cyclic_value$"):
        EditHistory(cycle)
    history = EditHistory({"x": 0})
    assert history.record({"x": 0}, {"x": 1}, label="\N{GREEK CAPITAL LETTER OMEGA}" * 128)


def test_custom_values_are_rejected_without_copy_conversion_or_execution_hooks():
    class Hostile:
        def __deepcopy__(self, memo):
            pytest.fail("copy hook executed")

        def __repr__(self):
            pytest.fail("conversion hook executed")

        def __eq__(self, other):
            pytest.fail("comparison hook executed")

        def __call__(self):
            pytest.fail("node/tool callback executed")

    class HostileDict(dict):
        def items(self):
            pytest.fail("mapping hook executed")

    for value in (Hostile(), HostileDict()):
        with pytest.raises(EditHistoryError, match="^unsupported_type$"):
            EditHistory({"node": value})


def test_undo_and_redo_neither_repeat_a_process_nor_reverse_its_real_file_effect(tmp_path):
    effect = tmp_path / "effect.txt"
    script = tmp_path / "tool.py"
    script.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "with Path(sys.argv[1]).open('a', encoding='utf-8') as output:\n"
        "    output.write('published\\n')\n",
        encoding="utf-8",
    )
    command = [sys.executable, "-I", str(script), str(effect)]
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=15,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    assert result.returncode == 0, result.stderr
    assert effect.read_text(encoding="utf-8") == "published\n"
    before = graph(nodes=[{"id": "tool", "command": command, "code": script.read_text(encoding="utf-8")}])
    after = graph()
    history = EditHistory(before)
    assert history.record(before, after, label="delete tool node")
    assert history.undo() == before
    assert effect.read_text(encoding="utf-8") == "published\n"
    assert history.redo() == after
    assert effect.read_text(encoding="utf-8") == "published\n"


def test_documented_examples_work_in_an_isolated_installed_wheel(installed_package):
    python, scratch, _, _ = installed_package
    guide = Path(__file__).resolve().parents[1] / "docs/edit-history.md"
    examples = re.findall(r"```python\n(.*?)```", guide.read_text(encoding="utf-8"), re.DOTALL)
    assert len(examples) == 3
    output = run(str(python), "-I", "-c", "\n".join([
        "from pathlib import Path",
        "import importlib.util, json, sys",
        "import plaina.edit_history",
        "assert Path(plaina.edit_history.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())",
        "assert importlib.util.find_spec('pytest') is None",
        *examples,
        "print(json.dumps({'current': history.current, 'undo': history.undo_count, 'redo': history.redo_count}))",
    ]), cwd=scratch)
    assert json.loads(output) == {
        "current": {"nodes": [{"id": "n1", "x": 240}], "edges": []},
        "undo": 3, "redo": 0,
    }
