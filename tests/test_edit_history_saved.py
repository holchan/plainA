"""Acknowledged presentation comparison, independent of navigation and saving."""

import json

import pytest

from plaina.edit_history import Edit, EditHistory, EditHistoryError
from test_package import installed_package, run


def test_marker_is_explicit_even_for_empty_and_null_histories():
    history = EditHistory()
    assert not history.has_current and not history.has_saved and history.is_dirty
    with pytest.raises(TypeError):
        history.mark_saved()
    assert not history.has_saved and history.is_dirty
    assert history.mark_saved(None) is None
    assert history.has_saved and not history.has_current and history.is_dirty
    assert history.current is None and history.edits == ()
    assert history.record(None, None) is False
    assert history.has_current and not history.is_dirty

    history = EditHistory(None)
    assert not history.has_saved and history.is_dirty
    assert history.mark_saved(None) is None
    assert history.has_saved and not history.is_dirty
    assert history.record(None, {"value": 1})
    assert history.is_dirty
    assert history.undo() is None
    assert history.has_current and not history.is_dirty
    assert history.redo() == {"value": 1} and history.is_dirty


def test_acknowledged_value_tracks_undo_and_redo():
    history = EditHistory({"x": 0})
    assert history.is_dirty and not history.has_saved
    assert history.mark_saved({"x": 0}) == {"x": 0}
    assert history.has_saved and not history.is_dirty
    assert history.record({"x": 0}, {"x": 10}, label="move")
    assert history.is_dirty
    assert history.undo() == {"x": 0} and not history.is_dirty
    assert history.redo() == {"x": 10} and history.is_dirty


def test_delayed_acknowledgement_preserves_current_and_both_branches():
    history = EditHistory("A")
    assert history.record("A", "B", label="first")
    assert history.record("B", "C", label="second")
    assert history.undo() == "B"
    assert history.mark_saved("A") == "A"
    assert history.current == "B" and history.is_dirty
    assert (history.undo_count, history.redo_count, history.retained_bytes) == (1, 1, 23)
    assert history.edits == (Edit("A", "B", "first"), Edit("B", "C", "second"))
    assert history.redo() == "C" and history.is_dirty
    assert history.undo() == "B" and history.is_dirty
    assert history.undo() == "A" and not history.is_dirty


def test_new_acknowledgement_replaces_the_single_marker_and_detaches_both_copies():
    history = EditHistory({"positions": [0]})
    supplied = {"positions": [0]}
    returned = history.mark_saved(supplied)
    supplied["positions"][0] = 7
    returned["positions"][0] = 8
    assert history.current == {"positions": [0]} and not history.is_dirty
    assert history.record({"positions": [0]}, {"positions": [1]})
    assert history.mark_saved({"positions": [1]}) == {"positions": [1]}
    assert not history.is_dirty
    assert history.undo() == {"positions": [0]} and history.is_dirty
    assert history.redo() == {"positions": [1]} and not history.is_dirty


def test_saved_comparison_ignores_key_order_but_preserves_nested_types_and_list_order():
    history = EditHistory({"items": [True, 2], "name": "a"})
    history.mark_saved({"name": "a", "items": [True, 2]})
    assert not history.is_dirty
    assert history.record(history.current, {"items": [1, 2], "name": "a"})
    assert history.is_dirty
    history.mark_saved({"items": [1, 2], "name": "a"})
    assert not history.is_dirty
    assert history.record(history.current, {"items": [1.0, 2], "name": "a"})
    assert history.is_dirty
    history.mark_saved({"items": [1.0, 2], "name": "a"})
    assert not history.is_dirty
    assert history.record(history.current, {"items": [2, 1.0], "name": "a"})
    assert history.is_dirty
    assert history.undo() == {"items": [1.0, 2], "name": "a"}
    assert not history.is_dirty


def test_saved_comparison_preserves_nested_floating_zero_signs():
    history = EditHistory({"items": [{"x": 0.0}]})
    history.mark_saved({"items": [{"x": -0.0}]})
    assert history.is_dirty
    assert history.record({"items": [{"x": 0.0}]}, {"items": [{"x": -0.0}]})
    assert not history.is_dirty
    history.mark_saved({"items": [{"x": 0.0}]})
    assert history.is_dirty
    history.undo()
    assert not history.is_dirty
    history.redo()
    assert history.is_dirty


@pytest.mark.parametrize("options", [{"max_edits": 1}, {"max_history_bytes": 2}])
def test_return_to_saved_value_is_clean_after_original_transition_eviction(options):
    history = EditHistory(0, **options)
    history.mark_saved(0)
    assert history.record(0, 1) and history.record(1, 2)
    assert history.edits == (Edit(1, 2),) and history.is_dirty
    assert history.record(2, 0)
    assert history.edits == (Edit(2, 0),)
    assert history.retained_bytes == 2 and not history.is_dirty
    assert history.undo() == 2 and history.is_dirty
    assert history.redo() == 0 and not history.is_dirty


def test_group_preview_refusal_cancellation_and_commit_keep_marker_independent():
    history = EditHistory(0)
    history.mark_saved(0)
    assert history.record(0, 1, label="move")
    assert history.record(1, 2, label="later")
    assert history.undo() == 1 and history.is_dirty
    history.begin_group(label="drag")
    assert history.update_group(0) and not history.is_dirty
    with pytest.raises(EditHistoryError, match="^group_active$"):
        history.mark_saved(1)
    assert history.current == 0 and not history.is_dirty
    assert history.edits == (Edit(0, 1, "move"), Edit(1, 2, "later"))
    assert (history.undo_count, history.redo_count, history.retained_bytes) == (1, 1, 13)
    assert history.cancel_group() == 1 and history.is_dirty
    assert history.redo() == 2
    history.begin_group(label="return")
    assert history.update_group(0) and not history.is_dirty
    assert history.end_group()
    assert history.edits == (
        Edit(0, 1, "move"), Edit(1, 2, "later"), Edit(2, 0, "return"),
    )
    assert not history.is_dirty
    assert history.undo() == 2 and history.is_dirty
    assert history.redo() == 0 and not history.is_dirty
    history.begin_group()
    history.update_group(3)
    assert history.is_dirty
    assert history.cancel_group() == 0 and not history.is_dirty


def test_reset_clears_marker_even_when_the_replacement_equals_saved():
    history = EditHistory({"document": "A"})
    history.mark_saved({"document": "A"})
    assert not history.is_dirty
    assert history.reset({"document": "A"}) == {"document": "A"}
    assert not history.has_saved and history.is_dirty
    history.mark_saved({"document": "A"})
    assert history.reset({"document": "B"}) == {"document": "B"}
    assert not history.has_saved and history.is_dirty
    assert history.current == {"document": "B"} and history.edits == ()
    history.mark_saved({"document": "B"})
    with pytest.raises(EditHistoryError, match="^unsupported_type$"):
        history.reset(object())
    assert history.has_saved and not history.is_dirty


def test_invalid_acknowledgements_preserve_marker_and_navigation_until_corrected():
    cyclic = []
    cyclic.append(cyclic)
    invalid = [
        ({"bad": "\ud800"}, "invalid_unicode"),
        (float("nan"), "non_finite_number"),
        (float("inf"), "non_finite_number"),
        (cyclic, "cyclic_value"),
        ((1, 2), "unsupported_type"),
        ({1: "bad"}, "unsupported_key"),
    ]
    history = EditHistory("A")
    history.mark_saved("A")
    history.record("A", "B", label="first")
    history.record("B", "C", label="second")
    assert history.undo() == "B"
    for snapshot, code in invalid:
        with pytest.raises(EditHistoryError, match=f"^{code}$") as rejected:
            history.mark_saved(snapshot)
        assert rejected.value.code == code
        assert history.has_saved and history.is_dirty and history.current == "B"
        assert (history.undo_count, history.redo_count, history.retained_bytes) == (1, 1, 23)
        assert history.edits == (Edit("A", "B", "first"), Edit("B", "C", "second"))
        assert history.undo() == "A" and not history.is_dirty
        assert history.redo() == "B" and history.is_dirty
    assert history.mark_saved("B") == "B"
    assert not history.is_dirty
    assert history.redo() == "C" and history.is_dirty


def test_saved_snapshot_limits_are_inclusive_and_independent_of_transition_budget():
    exact_depth = None
    for _ in range(64):
        exact_depth = [exact_depth]
    cases = [
        ("x" * 1_048_574, "x" * 1_048_575, "byte_limit"),
        (exact_depth, [exact_depth], "depth_limit"),
        ([None] * 99_999, [None] * 100_000, "value_limit"),
    ]
    for accepted, refused, code in cases:
        history = EditHistory(accepted, max_history_bytes=1)
        assert history.mark_saved(accepted) == accepted
        assert history.has_saved and not history.is_dirty
        with pytest.raises(EditHistoryError, match=f"^{code}$"):
            history.mark_saved(refused)
        assert history.has_saved and not history.is_dirty
        assert history.current == accepted and history.edits == ()
        assert (history.undo_count, history.redo_count, history.retained_bytes) == (0, 0, 0)
        assert history.mark_saved(None) is None
        assert history.has_saved and history.is_dirty
        assert history.mark_saved(accepted) == accepted
        assert not history.is_dirty


def test_installed_host_acknowledges_readback_without_marker_or_navigation_effects(installed_package):
    python, scratch, _, _ = installed_package
    output = run(str(python), "-I", "-c", """
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import plaina.edit_history as module
from plaina.edit_history import EditHistory

assert Path(module.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
assert importlib.util.find_spec('pytest') is None
effect = Path('saved-marker-effect.txt')
subprocess.run([sys.executable, '-I', '-c',
    "from pathlib import Path; Path('saved-marker-effect.txt').write_bytes(b'once')"],
    check=True, creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0)
presentation = Path('saved-marker-presentation.json')
history = EditHistory({'x': 0})
submitted = history.current
assert submitted == {'x': 0}
presentation.write_bytes(b'{"x":0}')
accepted = json.loads(presentation.read_bytes())
assert accepted == {'x': 0}
assert not history.has_saved and history.is_dirty  # Disk acceptance alone changes nothing.
history.record({'x': 0}, {'x': 1}, label='move')

def refuse_effect(event, args):
    if event == 'open':
        mode, flags = args[1:3]
        if (mode and any(c in mode for c in 'wax+')) or flags & (
                os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            raise AssertionError('unexpected file write')
    if event in {'os.remove', 'os.rename', 'os.mkdir', 'os.rmdir', 'os.truncate',
                 'subprocess.Popen', 'os.system', 'os.exec', 'os.spawn', 'os.startfile'}:
        raise AssertionError('unexpected filesystem change or execution: ' + event)

sys.addaudithook(refuse_effect)
assert history.mark_saved(accepted) == {'x': 0}
assert history.current == {'x': 1} and history.is_dirty
assert history.undo() == {'x': 0} and not history.is_dirty
assert history.redo() == {'x': 1} and history.is_dirty
assert history.mark_saved(accepted) == {'x': 0} and history.is_dirty
assert presentation.read_bytes() == b'{"x":0}'
assert effect.read_bytes() == b'once'
print(json.dumps({'current': history.current, 'saved': history.has_saved,
                  'dirty': history.is_dirty, 'undo': history.undo_count,
                  'redo': history.redo_count, 'bytes': history.retained_bytes}))
""", cwd=scratch)
    assert json.loads(output) == {
        "current": {"x": 1}, "saved": True, "dirty": True, "undo": 1, "redo": 0, "bytes": 18,
    }
