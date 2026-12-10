"""Behavioral checks for local graph-edit undo/redo."""

import json
import math
from pathlib import Path
import re
import subprocess
import sys

import pytest

from plaina.edit_history import Edit, EditHistory, EditHistoryError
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


def assert_zero(value, sign):
    assert type(value) is float and value == 0.0
    assert math.copysign(1.0, value) == sign


def history_preimage(history):
    # Standard-library bytes retain signs that Python container equality aliases.
    return json.dumps({
        "current": history.current,
        "edits": [[edit.before, edit.after, edit.label] for edit in history],
        "counts": [len(history), history.undo_count, history.redo_count],
        "flags": [history.has_current, history.can_undo, history.can_redo],
        "retained_bytes": history.retained_bytes,
    }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@pytest.mark.parametrize("sign", [1.0, -1.0], ids=["positive-to-negative", "negative-to-positive"])
@pytest.mark.parametrize("path", [(), ("value",), (0,), ("values", 0, "value"), (0, "values", 0)])
def test_signed_zero_records_one_reversible_edit_at_root_and_nested_locations(sign, path):
    before, after = math.copysign(0.0, sign), math.copysign(0.0, -sign)
    for key in reversed(path):
        before = [before] if key == 0 else {key: before}
        after = [after] if key == 0 else {key: after}

    def check(snapshot, expected_sign):
        for key in path:
            snapshot = snapshot[key]
        assert_zero(snapshot, expected_sign)

    history = EditHistory(before)
    assert history.record(before, after, label="zero sign") is True
    assert (len(history), history.undo_count, history.redo_count) == (1, 1, 0)
    edit, = history.edits
    assert edit.label == "zero sign"
    check(edit.before, sign)
    check(edit.after, -sign)
    check(history.current, -sign)
    check(history.undo(), sign)
    check(history.current, sign)
    check(history.redo(), -sign)


@pytest.mark.parametrize("sign", [1.0, -1.0])
@pytest.mark.parametrize("operation", ["record", "begin_group", "grouped_record"])
def test_opposite_zero_sign_is_stale_and_preserves_complete_preimage_until_corrected(sign, operation):
    start = {"value": math.copysign(0.0, sign)}
    changed = {"value": math.copysign(0.0, -sign)}
    history = EditHistory({"value": 2.0})
    assert history.record({"value": 2.0}, start, label="first")
    assert history.record(start, {"value": 3.0}, label="retained redo")
    assert_zero(history.undo()["value"], sign)
    if operation == "grouped_record":
        history.begin_group()
    preimage = history_preimage(history)
    with pytest.raises(EditHistoryError, match="^stale_before$") as rejected:
        if operation == "begin_group":
            history.begin_group(changed, label="rejected")
        else:
            history.record(changed, changed, label="rejected")
    assert rejected.value.code == "stale_before"
    assert history_preimage(history) == preimage
    if operation == "begin_group":
        history.begin_group(start, label="corrected")
        assert history.end_group(changed)
    else:
        assert history.record(start, changed, label="corrected")
        if operation == "grouped_record":
            assert history.end_group()
    assert [edit.label for edit in history] == ["first", "corrected"]
    assert (history.undo_count, history.redo_count) == (2, 0)
    assert_zero(history.undo()["value"], sign)
    assert_zero(history.redo()["value"], -sign)


@pytest.mark.parametrize("sign", [1.0, -1.0])
def test_same_sign_noop_preserves_redo_and_sign_change_after_undo_replaces_branch(sign):
    start = math.copysign(0.0, sign)
    changed = math.copysign(0.0, -sign)
    history = EditHistory(start)
    assert history.record(start, 1.0, label="old branch")
    assert_zero(history.undo(), sign)
    preimage = history_preimage(history)
    assert history.record(start, start, label="ignored") is False
    assert history_preimage(history) == preimage
    assert history.redo() == 1.0
    assert_zero(history.undo(), sign)
    assert history.record(start, changed, label="new branch") is True
    assert history.redo() is None
    assert [edit.label for edit in history] == ["new branch"]
    assert_zero(history.undo(), sign)
    assert_zero(history.redo(), -sign)


@pytest.mark.parametrize("completion", ["preview", "final", "context"])
def test_grouped_sign_only_changes_commit_one_transition_and_discard_redo(completion):
    history = EditHistory(0.0)
    assert history.record(0.0, 1.0, label="old branch")
    assert_zero(history.undo(), 1.0)
    preimage = history_preimage(history)
    if completion == "context":
        with history.group(label="sign") as group:
            assert group.update_group(-0.0) is True
            assert group.update_group(-0.0) is False
            assert_zero(group.current, -1.0)
            assert (group.undo_count, group.redo_count) == (0, 1)
    else:
        history.begin_group()
        assert history.record(0.0, -0.0, label="sign") is True
        assert history.record(-0.0, -0.0) is False
        assert history.update_group(0.0) is True
        assert history_preimage(history) == preimage
        if completion == "preview":
            assert history.update_group(-0.0) is True
            assert history.end_group() is True
        else:
            assert history.end_group(-0.0) is True
    assert (len(history), history.undo_count, history.redo_count) == (1, 1, 0)
    assert history.edits[0].label == "sign"
    assert history.retained_bytes == len(b'0.0') + len(b'-0.0') + len(b'sign')
    assert_zero(history.undo(), 1.0)
    assert_zero(history.redo(), -1.0)


@pytest.mark.parametrize("completion", ["round-trip", "cancel", "exception"])
@pytest.mark.parametrize("sign", [1.0, -1.0])
def test_sign_group_round_trip_or_cancellation_restores_start_and_retained_branch(sign, completion):
    start = {"value": math.copysign(0.0, sign)}
    changed = {"value": math.copysign(0.0, -sign)}
    history = EditHistory(start)
    assert history.record(start, {"value": 1.0}, label="retained branch")
    assert_zero(history.undo()["value"], sign)
    preimage = history_preimage(history)
    if completion == "exception":
        with pytest.raises(RuntimeError, match="cancelled"):
            with history.group(label="sign"):
                assert history.update_group(changed) is True
                raise RuntimeError("cancelled")
    else:
        history.begin_group(label="sign")
        assert history.update_group(changed) is True
        changed["value"] = 42.0  # The group owns its detached preview.
        assert_zero(history.current["value"], -sign)
        if completion == "round-trip":
            assert history.update_group(start) is True
            assert history.end_group() is False
        else:
            restored = history.cancel_group()
            assert_zero(restored["value"], sign)
            restored["value"] = 42.0
    assert history_preimage(history) == preimage
    assert history.redo() == {"value": 1.0}


@pytest.mark.parametrize("before,after", [(0.0, 0.0), (-0.0, -0.0), (1.25, 1.25), (-2.5, -2.5)])
def test_equal_floats_remain_noops_with_reordered_object_keys(before, after):
    history = EditHistory({"value": before, "other": [1, True]})
    preimage = history_preimage(history)
    assert history.record({"other": [1, True], "value": before},
                          {"value": after, "other": [1, True]}) is False
    assert history_preimage(history) == preimage


@pytest.mark.parametrize("before,after", [(0, 0.0), (0, -0.0), (False, -0.0), (1, 1.0),
                                         ([0.0, -0.0], [-0.0, 0.0]), (1.25, -1.25)])
def test_scalar_types_nonzero_values_and_signed_zero_list_order_remain_distinct(before, after):
    history = EditHistory(before)
    assert history.record(before, after) is True
    assert json.dumps(history.undo()) == json.dumps(before)
    assert json.dumps(history.redo()) == json.dumps(after)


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


def test_history_byte_budget_defaults_and_accounting_are_read_only():
    history = EditHistory()
    assert history.max_history_bytes == 16_777_216
    assert history.retained_bytes == 0
    assert EditHistory("a current snapshot", max_history_bytes=1).retained_bytes == 0
    assert history.record(None, None) is False
    assert history.has_current and history.retained_bytes == 0
    for name in ("max_history_bytes", "retained_bytes"):
        with pytest.raises(AttributeError):
            setattr(history, name, 1)


class IntegerSubclass(int):
    pass


@pytest.mark.parametrize("budget", [0, -1, True, False, 1.5, "2", None, IntegerSubclass(8)])
def test_invalid_history_byte_budgets_are_visible_and_valid_construction_recovers(budget):
    with pytest.raises(EditHistoryError, match="^invalid_max_history_bytes$") as rejected:
        EditHistory(max_history_bytes=budget)
    assert rejected.value.code == "invalid_max_history_bytes"
    history = EditHistory(max_history_bytes=2)
    assert history.record(0, 1)
    assert history.retained_bytes == 2
    assert history.undo() == 0 and history.redo() == 1


@pytest.mark.parametrize("before,after,label,before_wire,after_wire,label_wire", [
    (None, True, None, b"null", b"true", b""),
    (True, 1, "", b"true", b"1", b""),
    (False, 0, None, b"false", b"0", b""),
    (1, 1.0, "\u00e9\n", b"1", b"1.0", b"\xc3\xa9\n"),
    ({"\u00e9": ['"\n\\', None, False, -2, 1.5]}, {"\U0001f680": "\x00"}, '\u03a9\n"\\',
     b'{"\xc3\xa9":["\\\"\\n\\\\",null,false,-2,1.5]}',
     b'{"\xf0\x9f\x9a\x80":"\\u0000"}', b'\xce\xa9\n"\\'),
])
def test_literal_utf8_cost_is_inclusive_and_one_byte_over_is_atomic(
    before, after, label, before_wire, after_wire, label_wire,
):
    # Independent literal wire fixtures include JSON syntax/escaping but raw label bytes.
    assert json.loads(before_wire) == before
    assert json.loads(after_wire) == after
    assert label_wire == (b"" if label is None else label.encode("utf-8"))
    cost = len(before_wire) + len(after_wire) + len(label_wire)
    history = EditHistory(max_history_bytes=cost - 1)
    with pytest.raises(EditHistoryError, match="^history_byte_limit$") as rejected:
        history.record(before, after, label=label)
    assert rejected.value.code == "history_byte_limit"
    assert not history.has_current and history.current is None
    assert history.edits == () and history.retained_bytes == 0
    assert history.undo() is None and history.redo() is None

    history = EditHistory(max_history_bytes=cost)
    assert history.record(before, after, label=label)
    assert history.edits == (Edit(before, after, label),)
    assert history.current == after and type(history.current) is type(after)
    assert history.retained_bytes == cost
    restored = history.undo()
    assert restored == before and type(restored) is type(before)
    assert (history.undo_count, history.redo_count, history.retained_bytes) == (0, 1, cost)
    restored = history.redo()
    assert restored == after and type(restored) is type(after)
    assert (history.undo_count, history.redo_count, history.retained_bytes) == (1, 0, cost)


@pytest.mark.parametrize("before,after", [(0.0, -0.0), (-0.0, 0.0)])
@pytest.mark.parametrize("label,label_wire", [(None, b''), ("\u03a9", b'\xce\xa9')])
@pytest.mark.parametrize("completion", ["record", "preview", "final", "context"])
def test_signed_zero_literal_byte_budget_is_exact_and_refusal_preserves_branch(
    before, after, label, label_wire, completion,
):
    cost = len(b'0.0') + len(b'-0.0') + len(label_wire)
    assert cost == 7 + len(label_wire)
    before_sign, after_sign = math.copysign(1.0, before), math.copysign(1.0, after)

    def commit(history):
        if completion == "record":
            return history.record(before, after, label=label)
        if completion == "context":
            with history.group(label=label):
                assert history.update_group(after) is True
            return True
        history.begin_group(label=label)
        if completion == "preview":
            assert history.update_group(after) is True
            return history.end_group()
        return history.end_group(after)

    for budget in (cost - 1, cost):
        history = EditHistory(before, max_history_bytes=budget)
        assert history.record(before, 0)  # Distinct int, a smaller retained branch.
        assert_zero(history.undo(), before_sign)
        preimage = history_preimage(history)
        if budget < cost:
            with pytest.raises(EditHistoryError, match="^history_byte_limit$") as rejected:
                commit(history)
            assert rejected.value.code == "history_byte_limit"
            assert history_preimage(history) == preimage
            history.begin_group()  # A refused completion also clears its group.
            assert_zero(history.cancel_group(), before_sign)
            assert type(history.redo()) is int
            assert_zero(history.undo(), before_sign)
        else:
            assert commit(history) is True
            assert (len(history), history.undo_count, history.redo_count) == (1, 1, 0)
            assert history.retained_bytes == cost
            edit, = history.edits
            assert edit.label == label
            assert_zero(edit.before, before_sign)
            assert_zero(edit.after, after_sign)
            assert_zero(history.current, after_sign)
            assert_zero(history.undo(), before_sign)
            assert_zero(history.redo(), after_sign)
            assert history.retained_bytes == cost


def test_signed_zero_byte_refusal_does_not_establish_an_initial_snapshot():
    history = EditHistory(max_history_bytes=len(b'0.0') + len(b'-0.0') - 1)
    preimage = history_preimage(history)
    with pytest.raises(EditHistoryError, match="^history_byte_limit$"):
        history.record(0.0, -0.0)
    assert history_preimage(history) == preimage
    assert not history.has_current


@pytest.mark.parametrize("max_edits,budget,expected", [
    (2, 100, [(b'-0.0', b'0.0', "b"), (b'0.0', b'-0.0', "c")]),
    (10, 16, [(b'-0.0', b'0.0', "b"), (b'0.0', b'-0.0', "c")]),
    (10, 15, [(b'0.0', b'-0.0', "c")]),
])
def test_signed_zero_count_and_byte_eviction_retain_exact_entries_and_signs(max_edits, budget, expected):
    history = EditHistory(0.0, max_edits=max_edits, max_history_bytes=budget)
    for before, after, label in ((0.0, -0.0, "a"), (-0.0, 0.0, "b"), (0.0, -0.0, "c")):
        assert history.record(before, after, label=label)
    observed = [(json.dumps(edit.before).encode(), json.dumps(edit.after).encode(), edit.label)
                for edit in history]
    assert observed == expected
    cost = len(expected) * (len(b'0.0') + len(b'-0.0') + 1)
    assert (history.undo_count, history.redo_count, history.retained_bytes) == (len(expected), 0, cost)
    assert_zero(history.current, -1.0)
    for before_wire, _, _ in reversed(expected):
        assert json.dumps(history.undo()).encode() == before_wire
        assert history.retained_bytes == cost
    assert history.undo() is None
    assert json.dumps(history.current).encode() == expected[0][0]
    for _, after_wire, _ in expected:
        assert json.dumps(history.redo()).encode() == after_wire
        assert history.retained_bytes == cost
    assert history.redo() is None
    assert_zero(history.current, -1.0)


def test_detached_signed_zero_mutation_preserves_evicted_history_signs_labels_and_cost():
    # Independent literal compact payloads: 11 and 12 bytes, plus one label byte.
    positive_wire, negative_wire = b'{"v":[0.0]}', b'{"v":[-0.0]}'
    cost = len(positive_wire) + len(negative_wire) + len(b's')
    positive, negative = {"v": [0.0]}, {"v": [-0.0]}
    history = EditHistory(positive, max_history_bytes=2 * cost)
    for before, after in ((positive, negative), (negative, positive), (positive, negative)):
        assert history.record(before, after, label="s")
    expected = history_preimage(history)
    assert (len(history), history.undo_count, history.retained_bytes) == (2, 2, 2 * cost)
    positive["v"][0] = -0.0
    negative["v"][0] = 0.0
    history.current["v"][0] = 0.0
    history.edits[0].before["v"][0] = 0.0
    next(iter(history)).after["v"][0] = -0.0
    assert history_preimage(history) == expected
    entries = [(json.dumps(edit.before, separators=(",", ":")).encode(),
                json.dumps(edit.after, separators=(",", ":")).encode(), edit.label) for edit in history]
    assert entries == [(negative_wire, positive_wire, "s"), (positive_wire, negative_wire, "s")]
    restored = history.undo()
    assert_zero(restored["v"][0], 1.0)
    restored["v"][0] = -0.0
    assert_zero(history.current["v"][0], 1.0)
    assert_zero(history.undo()["v"][0], -1.0)
    assert history.undo() is None
    restored = history.redo()
    restored["v"][0] = -0.0
    assert_zero(history.current["v"][0], 1.0)
    assert_zero(history.redo()["v"][0], -1.0)
    assert history_preimage(history) == expected


@pytest.mark.parametrize("max_edits,budget,expected,cost", [
    (10, 15, (Edit(1, 22), Edit(22, 333), Edit(333, 4444)), 15),
    (2, 15, (Edit(22, 333), Edit(333, 4444)), 12),
    (3, 11, (Edit(333, 4444),), 7),
    (1, 100, (Edit(333, 4444),), 7),
])
def test_oldest_transitions_are_evicted_until_count_and_byte_budgets_both_hold(
    max_edits, budget, expected, cost,
):
    # Literal compact JSON: 0, 1, 22, 333, 4444; transition costs: 2, 3, 5, 7.
    history = EditHistory(0, max_edits=max_edits, max_history_bytes=budget)
    for before, after in ((0, 1), (1, 22), (22, 333), (333, 4444)):
        assert history.record(before, after)
    assert history.edits == expected
    assert history.current == 4444
    assert (history.undo_count, history.redo_count, history.retained_bytes) == (len(expected), 0, cost)
    for edit in reversed(expected):
        assert history.undo() == edit.before
        assert history.retained_bytes == cost
    assert history.undo() is None and history.current == expected[0].before
    for edit in expected:
        assert history.redo() == edit.after
        assert history.retained_bytes == cost
    assert history.redo() is None and history.current == 4444


def test_byte_eviction_counts_repeated_snapshots_and_detached_mutation_cannot_change_cost():
    # Each of b'{"v":[0]}' and b'{"v":[1]}' is 9 bytes, repeated in every edit.
    a, b = {"v": [0]}, {"v": [1]}
    history = EditHistory(a, max_history_bytes=36)
    assert history.record(a, b) and history.record(b, a)
    assert history.retained_bytes == 36
    assert history.record(a, b)
    expected = (Edit({"v": [1]}, {"v": [0]}), Edit({"v": [0]}, {"v": [1]}))
    assert history.edits == expected
    a["v"].clear()
    b["v"].append("detached input")
    history.current["v"].clear()
    history.edits[0].before["v"].clear()
    next(iter(history)).after["v"].append("detached inspection")
    restored = history.undo()
    assert restored == {"v": [0]}
    restored["v"].clear()
    assert history.retained_bytes == 36 and history.edits == expected
    assert history.undo() == {"v": [1]}
    assert history.undo() is None
    assert history.redo() == {"v": [0]}
    assert history.redo() == {"v": [1]}
    assert history.current == {"v": [1]} and history.retained_bytes == 36


def test_byte_refused_record_preserves_redo_and_successful_branch_replacement_releases_bytes():
    history = EditHistory(None, max_history_bytes=8)
    assert history.record(None, 0) and history.record(0, 1)  # 5 + 2 bytes.
    assert history.undo() == 0
    expected = (Edit(None, 0), Edit(0, 1))
    with pytest.raises(EditHistoryError, match="^history_byte_limit$"):
        history.record(0, 12345678)  # 9 bytes; must not evict committed history.
    assert history.edits == expected and history.current == 0
    assert (history.undo_count, history.redo_count, history.retained_bytes) == (1, 1, 7)
    assert history.redo() == 1 and history.undo() == 0
    # No-ops do not admit an entry or charge even an otherwise oversized label.
    assert history.record(0, 0, label="x" * 256) is False
    with pytest.raises(EditHistoryError, match="^unsupported_type$"):
        history.record(0, object())
    with pytest.raises(EditHistoryError, match="^stale_before$"):
        history.record(9, 2)
    assert history.edits == expected and history.current == 0
    assert (history.undo_count, history.redo_count, history.retained_bytes) == (1, 1, 7)
    assert history.record(0, 22)
    assert history.edits == (Edit(None, 0), Edit(0, 22))
    assert (history.undo_count, history.redo_count, history.retained_bytes) == (2, 0, 8)
    assert history.current == 22 and history.redo() is None
    assert history.undo() == 0 and history.undo() is None  # Successful restore of null.
    assert history.can_redo and history.redo() == 0 and history.redo() == 22
    assert history.retained_bytes == 8


@pytest.mark.parametrize("completion", ["preview", "final", "context"])
def test_byte_refused_group_completion_restores_start_and_preserves_committed_history(completion):
    history = EditHistory(0, max_history_bytes=5)
    assert history.record(0, 1) and history.record(1, 22)  # 2 + 3 bytes.
    assert history.undo() == 1
    expected = (Edit(0, 1), Edit(1, 22))
    with pytest.raises(EditHistoryError, match="^history_byte_limit$"):
        if completion == "context":
            with history.group(label="x"):
                history.update_group(1234)  # 1 + 4 + 1 label byte is one over.
                assert history.retained_bytes == 5
        else:
            history.begin_group(label="x")
            preview = 1234 if completion == "preview" else 2
            history.update_group(preview)
            assert history.current == preview and history.retained_bytes == 5
            if completion == "preview":
                history.end_group()
            else:
                history.end_group(1234)
    assert history.edits == expected and history.current == 1
    assert (history.undo_count, history.redo_count, history.retained_bytes) == (1, 1, 5)
    assert history.redo() == 22 and history.undo() == 1  # Group was cleared.
    history.begin_group()
    history.update_group(2)
    assert history.end_group()
    assert history.edits == (Edit(0, 1), Edit(1, 2))
    assert history.current == 2 and history.retained_bytes == 4
    assert history.undo() == 1 and history.redo() == 2


def test_groups_charge_only_the_final_transition_and_evict_at_commit():
    history = EditHistory(0, max_history_bytes=5)
    assert history.record(0, 1) and history.record(1, 22)
    assert history.undo() == 1
    expected = (Edit(0, 1), Edit(1, 22))
    history.begin_group(label="x" * 256)
    history.update_group("preview larger than the aggregate budget")
    assert history.retained_bytes == 5 and history.edits == expected
    with pytest.raises(EditHistoryError, match="^byte_limit$"):
        history.update_group("x" * 1_048_576)
    assert history.current == "preview larger than the aggregate budget"
    assert history.cancel_group() == 1
    history.begin_group(label="x" * 256)
    history.update_group(123456)
    history.update_group(1)
    assert history.end_group() is False
    assert history.edits == expected and history.retained_bytes == 5
    assert history.redo() == 22 and history.undo() == 1
    history.begin_group(label="x" * 256)
    assert history.record(1, 123456)  # No aggregate charge for record previews either.
    assert history.retained_bytes == 5
    assert history.end_group(22, label="x")  # 1 + 2 + 1 = 4 bytes; evicts 0 -> 1.
    assert history.edits == (Edit(1, 22, "x"),)
    assert history.current == 22
    assert (history.undo_count, history.redo_count, history.retained_bytes) == (1, 0, 4)
    assert history.undo() == 1 and history.undo() is None
    assert history.redo() == 22 and history.retained_bytes == 4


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
    # Independent standard-library encoding for the machine-specific paths/code.
    payload_cost = len(json.dumps(before, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    payload_cost += len(b'{"nodes":[],"edges":[]}')
    label_cost = len(b"delete tool node")
    history = EditHistory(before, max_history_bytes=payload_cost + label_cost)
    assert history.record(before, after, label="delete tool node")
    assert history.retained_bytes == payload_cost + label_cost
    assert history.undo() == before
    assert effect.read_text(encoding="utf-8") == "published\n"
    assert history.redo() == after
    assert effect.read_text(encoding="utf-8") == "published\n"
    assert history.record(after, before)
    assert history.edits == (Edit(after, before),)  # Byte eviction of the deletion.
    assert history.retained_bytes == payload_cost
    assert history.current == before
    assert effect.read_text(encoding="utf-8") == "published\n"
    assert history.undo() == after and history.undo() is None
    assert history.redo() == before and history.redo() is None
    assert history.retained_bytes == payload_cost
    assert effect.read_text(encoding="utf-8") == "published\n"


def test_documented_examples_work_in_an_isolated_installed_wheel(installed_package):
    python, scratch, _, _ = installed_package
    guide = Path(__file__).resolve().parents[1] / "docs/edit-history.md"
    examples = re.findall(r"```python\n(.*?)```", guide.read_text(encoding="utf-8"), re.DOTALL)
    assert len(examples) == 5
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
