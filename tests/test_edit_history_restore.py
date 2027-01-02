"""Restore an acknowledged presentation after local history eviction."""

from itertools import pairwise
from math import copysign

import pytest

from plaina.edit_history import Edit, EditHistory, EditHistoryError
from plaina.view_state import ViewStateError, ViewStateStore
from test_package import installed_package, run


def presentation(position):
    return {
        "tabs": ["workflow"], "active_tab": "workflow", "selected_node": None,
        "viewport": {"x": position, "y": 0, "zoom": 1}, "panels": {},
    }


def test_restore_saved_after_eviction(tmp_path, capsys, request):
    path = tmp_path / "presentation.json"
    store = ViewStateStore(path)
    history = EditHistory(presentation(0), max_edits=1)
    assert history.record(presentation(0), presentation(10))
    saved = store.save(history.current, expected_revision=None)
    accepted = store.load()
    assert accepted == saved and accepted.state == presentation(10)
    original = path.read_bytes()
    history.mark_saved(accepted.state)
    accepted.state["viewport"]["x"] = 77

    assert history.record(presentation(10), presentation(20))
    assert history.record(presentation(20), presentation(30))
    assert history.edits == (Edit(presentation(20), presentation(30)),)
    assert history.restore_saved() is True
    restored = history.current["viewport"]["x"]
    assert not history.is_dirty
    undone = history.undo()["viewport"]["x"]
    assert history.is_dirty
    redone = history.redo()["viewport"]["x"]
    assert (restored, undone, redone) == (10, 30, 10)
    assert history.current == presentation(10) and not history.is_dirty
    assert history.edits == (Edit(presentation(30), presentation(10)),)
    assert path.read_bytes() == original and b'"x":10' in original

    invocation = request.config.invocation_params
    if (
        request.config.args == [request.node.nodeid]
        and ("-o", "pythonpath=src") in pairwise(invocation.args)
        and invocation.dir == request.config.rootpath
        and not (invocation.dir / ".git").exists()
    ):
        output = invocation.dir / "presentation.json"
        with output.open("xb") as destination:
            destination.write(original)
        with capsys.disabled():
            print(f"restored={restored} undo={undone} redo={redone}")


def test_restore_saved_preserves_another_writers_revision(tmp_path):
    path = tmp_path / "presentation.json"
    editor = ViewStateStore(path)
    other = ViewStateStore(path)
    saved = editor.save(presentation(10), expected_revision=None)
    accepted = editor.load()
    assert accepted == saved and accepted.state == presentation(10)
    assert accepted.revision is not None
    history = EditHistory(accepted.state)
    history.mark_saved(accepted.state)
    assert history.record(presentation(10), presentation(30))
    newer = other.save(presentation(99), expected_revision=accepted.revision)
    assert newer.revision != accepted.revision
    original = path.read_bytes()

    assert history.restore_saved() is True
    assert history.current == presentation(10) and not history.is_dirty
    assert history.undo() == presentation(30)
    assert history.redo() == presentation(10)
    assert path.read_bytes() == original
    assert editor.load() == newer and newer.state == presentation(99)
    with pytest.raises(ViewStateError) as refused:
        editor.save(history.current, expected_revision=accepted.revision)
    assert refused.value.code == "conflict"
    assert path.read_bytes() == original and other.load() == newer


def test_restore_saved_keeps_signed_zero_and_grouped_edits():
    history = EditHistory({"x": 1.0}, max_edits=1)
    with history.group(label="drag"):
        history.update_group({"x": -0.0})
    history.mark_saved(history.current)
    assert history.record({"x": -0.0}, {"x": 2.0})
    with history.group(label="drag"):
        history.update_group({"x": 3.0})
        with pytest.raises(EditHistoryError, match="^group_active$"):
            history.restore_saved()
        assert history.current == {"x": 3.0}
        history.update_group({"x": 0.0})
    assert history.edits == (Edit({"x": 2.0}, {"x": 0.0}, "drag"),)
    assert history.restore_saved() is True
    assert copysign(1.0, history.current["x"]) == -1.0
    assert copysign(1.0, history.undo()["x"]) == 1.0
    assert copysign(1.0, history.redo()["x"]) == -1.0


def test_restore_only_replaces_redo_for_a_changed_acknowledgement():
    history = EditHistory()
    history.mark_saved(None)
    assert history.restore_saved() is False and not history.has_current
    history.reset(0)
    assert history.record(0, 1)
    assert history.undo() == 0
    assert history.restore_saved() is False
    assert history.current == 0 and history.redo() == 1
    assert history.undo() == 0
    history.mark_saved(0)
    assert history.restore_saved() is False
    assert history.current == 0 and history.edits == (Edit(0, 1),)
    assert (history.undo_count, history.redo_count, history.retained_bytes) == (0, 1, 2)
    history.mark_saved(None)
    assert history.restore_saved() is True
    assert history.has_current and history.current is None and not history.is_dirty
    assert history.edits == (Edit(0, None),) and not history.can_redo


def test_oversized_restore_preserves_both_branches_and_saved_bytes(tmp_path):
    path = tmp_path / "presentation.json"
    store = ViewStateStore(path)
    store.save(presentation(12345), expected_revision=None)
    original = path.read_bytes()
    history = EditHistory(1, max_history_bytes=5)
    history.mark_saved(store.load().state["viewport"]["x"])
    assert history.record(1, 2)
    assert history.record(2, 3)
    assert history.undo() == 2

    def snapshot():
        return (history.current, history.edits, history.undo_count, history.redo_count,
                history.retained_bytes, path.read_bytes())

    before = snapshot()
    assert before == (2, (Edit(1, 2), Edit(2, 3)), 1, 1, 4, original)
    with pytest.raises(EditHistoryError, match="^history_byte_limit$"):
        history.restore_saved()
    assert snapshot() == before
    assert history.has_saved and history.is_dirty
    assert history.redo() == 3


def test_installed_restore_and_navigation_do_no_storage_or_execution_io(installed_package):
    python, scratch, _, _ = installed_package
    run(str(python), "-I", "-c", """
import sys
from plaina.edit_history import EditHistory

history = EditHistory({"x": 1})
history.mark_saved(history.current)
assert history.record({"x": 1}, {"x": 2})

def refuse_io(event, args):
    if event in {
        "open", "os.remove", "os.rename", "os.mkdir", "os.rmdir", "os.truncate",
        "subprocess.Popen", "os.system", "os.exec", "os.spawn", "os.startfile",
        "sqlite3.connect", "socket.connect",
    }:
        raise AssertionError(f"unexpected restore side effect: {event}")

sys.addaudithook(refuse_io)
assert history.restore_saved() is True
assert history.current == {"x": 1}
assert history.undo() == {"x": 2}
assert history.redo() == {"x": 1}
""", cwd=scratch)
