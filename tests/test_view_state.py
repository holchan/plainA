"""Real-file presentation persistence, independent wire fixtures and crash windows."""

from copy import deepcopy
from contextlib import closing
import errno
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from plaina.view_state import MAX_BYTES, ViewStateError, ViewStateStore


def state():
    return {
        "tabs": ["page-notes", "page-files"], "active_tab": "page-files",
        "selected_node": "node-text",
        "viewport": {"x": -125.5, "y": 48, "zoom": 1.25},
        "panels": {"inspector": True, "telemetry": False},
    }


def document(value=None, **changes):
    result = {"format": "plaina.view-state", "version": 1, "revision": "a" * 32,
              "state": state() if value is None else value}
    result.update(changes)
    return result


def assert_error(code, operation, *args, **kwargs):
    with pytest.raises(ViewStateError) as caught:
        operation(*args, **kwargs)
    assert caught.value.code == code
    return caught.value


def child(script, *args):
    # Match the module under test even when pytest itself uses a source checkout.
    import plaina.view_state
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(Path(plaina.view_state.__file__).resolve().parents[1])
    return subprocess.Popen(
        [sys.executable, "-B", "-c", script, *map(str, args)], env=environment,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )


def finish(process, expected=0):
    try:
        out, err = process.communicate(timeout=15)
    except BaseException:
        process.kill()
        process.communicate(timeout=5)
        raise
    assert process.returncode == expected, (out, err)
    return out


def test_absent_load_and_construction_create_nothing(tmp_path):
    store = ViewStateStore(tmp_path / "not-created" / "view.json")
    first = store.load()
    assert first.revision is None
    assert first.state == {"tabs": [], "active_tab": None, "selected_node": None,
                           "viewport": {"x": 0, "y": 0, "zoom": 1}, "panels": {}}
    first.state["panels"]["inspector"] = True
    assert store.load().state["panels"] == {}
    assert list(tmp_path.iterdir()) == []


@pytest.fixture
def nonregular_path(tmp_path):
    path = tmp_path / "private-view.json"
    if os.name == "posix":
        os.mkfifo(path)
    else:
        # Windows cannot create a POSIX FIFO; exercise its native open refusal.
        path.mkdir()
    try:
        yield path
    finally:
        if path.exists():
            if os.name == "posix":
                path.unlink()
            else:
                path.rmdir()


@pytest.mark.parametrize("operation", ["load", "save"],
                         ids=[f"{'fifo' if os.name == 'posix' else 'directory'}-{operation}"
                              for operation in ("load", "save")])
def test_nonregular_path_refusal_and_explicit_path_recovery(nonregular_path, operation):
    before = nonregular_path.lstat()
    expected_type = stat.S_ISFIFO if os.name == "posix" else stat.S_ISDIR
    assert expected_type(before.st_mode)
    proposed = state()
    # No process opens a FIFO writer. finish() only kills/reaps a hung regression.
    process = child("""
import json, sys
from plaina.view_state import ViewStateError, ViewStateStore

stages = []
def audit(event, arguments):
    if event == 'tempfile.mkstemp':
        stages.append(event)
sys.addaudithook(audit)
store = ViewStateStore(sys.argv[1])
try:
    if sys.argv[2] == 'load':
        store.load()
    else:
        store.save(json.loads(sys.argv[3]), expected_revision=None)
except ViewStateError as error:
    result = [error.code, error.reason, str(error), stages]
except PermissionError as error:
    # Windows refuses opening a directory before a descriptor can be inspected.
    if sys.platform != 'win32':
        raise
    result = [type(error).__name__, error.errno, stages]
else:
    raise AssertionError('nonregular path was not refused')
if sys.argv[2] == 'save':
    # Acquire from a separate open description before this child exits, so process
    # teardown cannot hide a lock leaked by the failed save.
    with store.path.with_name(store.path.name + '.lock').open('a+b') as handle:
        if sys.platform == 'win32':
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
print(json.dumps(result))
""", nonregular_path, operation, json.dumps(proposed))
    expected_error = (["corrupt", "not_regular_file", "corrupt: not_regular_file", []]
                      if os.name == "posix" else ["PermissionError", errno.EACCES, []])
    assert json.loads(finish(process)) == expected_error
    after = nonregular_path.lstat()
    assert expected_type(after.st_mode)
    assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
    lock = nonregular_path.with_name(nonregular_path.name + ".lock")
    assert set(nonregular_path.parent.iterdir()) == (
        {nonregular_path, lock} if operation == "save" else {nonregular_path})
    if operation == "save":
        assert stat.S_ISREG(lock.lstat().st_mode)

    # Only the test host removes its fixture and explicitly selects a normal path.
    if os.name == "posix":
        nonregular_path.unlink()
    else:
        nonregular_path.rmdir()
    corrected = nonregular_path.with_name("corrected-view.json")
    saved = ViewStateStore(corrected).save(proposed, expected_revision=None)
    assert ViewStateStore(corrected).load() == saved
    assert json.loads(corrected.read_text("utf-8")) == {
        "format": "plaina.view-state", "version": 1,
        "revision": saved.revision, "state": proposed,
    }
    assert not list(corrected.parent.glob(".view-state-*.tmp"))


def test_save_reopen_and_independent_wire_readback(tmp_path):
    path = tmp_path / "local" / "view.json"
    proposed = state()
    proposed["tabs"] = ["notes-\u6771\u4eac", "files-\u00e9"]
    proposed["active_tab"] = "notes-\u6771\u4eac"
    snapshot = ViewStateStore(path).save(proposed, expected_revision=None)
    assert len(snapshot.revision) == 32
    assert json.loads(path.read_text("utf-8")) == {
        "format": "plaina.view-state", "version": 1,
        "revision": snapshot.revision, "state": proposed,
    }
    assert len(path.read_bytes()) <= 65_536
    assert ViewStateStore(path).load() == snapshot
    assert ViewStateStore(path).load().state["tabs"] == ["notes-\u6771\u4eac", "files-\u00e9"]
    proposed["viewport"]["x"] = 999
    snapshot.state["panels"]["inspector"] = False
    assert ViewStateStore(path).load().state["viewport"]["x"] == -125.5
    assert ViewStateStore(path).load().state["panels"]["inspector"] is True
    loaded = ViewStateStore(path).load()
    assert json.loads(finish(child(
        "from plaina.view_state import ViewStateStore; import json,sys; "
        "s=ViewStateStore(sys.argv[1]).load(); print(json.dumps([s.revision,s.state]))", path
    ))) == [loaded.revision, loaded.state]


def test_independent_supported_fixture_and_same_state_gets_new_revision(tmp_path):
    path = tmp_path / "view.json"
    path.write_text(json.dumps(document()), encoding="utf-8")
    store = ViewStateStore(path)
    assert store.load().state == state()
    saved = store.save(state(), expected_revision="a" * 32)
    assert saved.revision != "a" * 32
    assert store.load() == saved


def test_stale_create_update_delete_and_recreate_conflicts_preserve_bytes(tmp_path):
    path = tmp_path / "view.json"
    first, second = ViewStateStore(path), ViewStateStore(path)
    absent = first.load()
    created = second.save(state(), expected_revision=None)
    before = path.read_bytes()
    assert_error("conflict", first.save, absent.state, expected_revision=None)
    assert path.read_bytes() == before
    other = first.load()
    other.state["tabs"].reverse()
    updated = first.save(other.state, expected_revision=created.revision)
    before = path.read_bytes()
    assert_error("conflict", second.save, created.state, expected_revision=created.revision)
    assert path.read_bytes() == before
    path.unlink()
    assert_error("conflict", first.save, updated.state, expected_revision=updated.revision)
    assert not path.exists()
    recreated = second.save(state(), expected_revision=None)
    assert recreated.revision not in (created.revision, updated.revision)
    assert_error("conflict", first.save, updated.state, expected_revision=updated.revision)


INVALID_STATES = [
    None, [], {"tabs": []},
    dict(state(), execution={"status": "running"}),
    dict(state(), tabs="page-notes"), dict(state(), tabs=["duplicate", "duplicate"]),
    dict(state(), tabs=[str(i) for i in range(257)]),
    dict(state(), active_tab="missing"), dict(state(), active_tab=False),
    dict(state(), selected_node=12), dict(state(), selected_node=""),
    dict(state(), selected_node="x" * 257), dict(state(), selected_node="\u00e9" * 129),
    dict(state(), selected_node="bad\x00id"), dict(state(), selected_node="\ud800"),
    dict(state(), panels={"inspector": 1}), dict(state(), panels={"": False}),
    dict(state(), panels={str(i): True for i in range(65)}),
    dict(state(), panels=[]), dict(state(), viewport={"x": 0, "y": 1}),
    *[dict(state(), viewport={"x": x, "y": 0, "zoom": 1})
      for x in (True, "0", None, float("nan"), float("inf"), 1e9 + 1, -1e9 - 1, 10**500)],
    *[dict(state(), viewport={"x": 0, "y": 0, "zoom": zoom})
      for zoom in (0, -1, 0.009, 100.001, float("-inf"))],
    dict(state(), selected_node="x" * (MAX_BYTES + 1)),
]


@pytest.mark.parametrize("invalid", INVALID_STATES)
def test_invalid_proposals_are_rejected_before_disk_effects(tmp_path, invalid):
    directory = tmp_path / "absent"
    store = ViewStateStore(directory / "view.json")
    assert_error("invalid_state", store.save, invalid, expected_revision=None)
    assert not directory.exists()


@pytest.mark.parametrize("revision", ["", "old", 1, True, "a" * 31, "A" * 32, "\ud800" * 32])
def test_invalid_expected_revision_has_no_disk_effects(tmp_path, revision):
    assert_error("invalid_revision", ViewStateStore(tmp_path / "view.json").save,
                 state(), expected_revision=revision)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("invalid", INVALID_STATES)
def test_invalid_proposal_preserves_existing_snapshot(tmp_path, invalid):
    path = tmp_path / "view.json"
    store = ViewStateStore(path)
    saved = store.save(state(), expected_revision=None)
    before = path.read_bytes()
    assert_error("invalid_state", store.save, invalid, expected_revision=saved.revision)
    assert path.read_bytes() == before
    assert store.load() == saved


@pytest.mark.parametrize("wire,code", [
    (b"", "corrupt"), (b"{", "corrupt"), (b"null", "corrupt"),
    (b"\xff", "corrupt"), (b"\xef\xbb\xbf{}", "corrupt"),
    (b'{"version":1,"version":2}', "corrupt"),
    (b" " * (MAX_BYTES + 1), "corrupt"),
    (b"[" * 2000 + b"0" + b"]" * 2000, "corrupt"),
    (b"[" + b"0," * 5000 + b"0]", "corrupt"),
    *[(json.dumps(document(**changes)).encode(), code) for changes, code in (
        ({"version": 2}, "incompatible"), ({"version": 0}, "incompatible"),
        ({"format": "unrelated"}, "incompatible"),
        ({"version": True}, "corrupt"), ({"version": "1"}, "corrupt"),
        ({"revision": ""}, "corrupt"), ({"revision": 1}, "corrupt"),
        ({"extra": None}, "corrupt"), ({"state": {}}, "corrupt"),
        ({"state": dict(state(), viewport={"x": float("nan"), "y": 0, "zoom": 1})}, "corrupt"),
        ({"state": dict(state(), selected_node="\ud800")}, "corrupt"),
    )],
], ids=lambda value: f"bytes-{len(value)}" if type(value) is bytes else value)
def test_corrupt_or_incompatible_file_is_never_silently_reset(tmp_path, wire, code):
    path = tmp_path / "view.json"
    path.write_bytes(wire)
    store = ViewStateStore(path)
    assert_error(code, store.load)
    assert_error(code, store.save, state(), expected_revision=None)
    assert_error(code, store.save, state(), expected_revision="a" * 32)
    assert path.read_bytes() == wire
    assert not list(tmp_path.glob("*.tmp"))


def test_exact_byte_limit_includes_envelope_and_rejects_one_extra_byte(tmp_path):
    # This fixture reaches exactly 64 KiB with valid, bounded Unicode identifiers.
    value = state()
    value["tabs"] = [f"{i:03}-" + "x" * 240 for i in range(256)]
    value["active_tab"] = value["tabs"][0]
    value["panels"] = {str(i): True for i in range(64)}
    wire = json.dumps(document(value), ensure_ascii=False, separators=(",", ":")).encode()
    # Whitespace is part of the file's byte budget.
    assert len(wire) < MAX_BYTES
    path = tmp_path / "view.json"
    path.write_bytes(wire + b" " * (MAX_BYTES - len(wire)))
    assert ViewStateStore(path).load().state == value
    path.write_bytes(path.read_bytes() + b" ")
    assert_error("corrupt", ViewStateStore(path).load)
    # Individually valid identifiers can still exceed the aggregate save budget.
    value["tabs"] = [f"{i:03}-" + "x" * 252 for i in range(256)]
    value["active_tab"] = None
    before = path.read_bytes()
    assert_error("invalid_state", ViewStateStore(path).save, value, expected_revision=None)
    assert path.read_bytes() == before


@pytest.mark.parametrize("boundary", ["fsync", "replace"])
@pytest.mark.parametrize("existing", [False, True])
def test_failed_staging_or_replacement_preserves_prior_state(tmp_path, monkeypatch, boundary, existing):
    import plaina.view_state as module
    path = tmp_path / "view.json"
    store = ViewStateStore(path)
    saved = store.save(state(), expected_revision=None) if existing else store.load()
    before = path.read_bytes() if existing else None
    proposal = deepcopy(saved.state)
    proposal["selected_node"] = "unpublished-node"

    def fail(*args):
        if boundary == "replace":
            staged, destination = args
            assert destination == path
            assert json.loads(Path(staged).read_text("utf-8"))["state"] == proposal
        raise OSError("injected boundary failure")

    monkeypatch.setattr(module.os, boundary, fail)
    with pytest.raises(OSError, match="injected boundary failure"):
        store.save(proposal, expected_revision=saved.revision)
    assert store.load() == saved
    assert (path.read_bytes() if existing else None) == before
    assert not list(tmp_path.glob("*.tmp"))
    monkeypatch.undo()
    assert store.save(proposal, expected_revision=saved.revision).state == proposal


@pytest.mark.parametrize("after_replace", [False, True])
def test_process_crash_around_replace_has_complete_old_or_new_state(tmp_path, after_replace):
    path = tmp_path / "view.json"
    store = ViewStateStore(path)
    before = store.save(state(), expected_revision=None)
    process = child("""
import os, sys
import plaina.view_state as module
store = module.ViewStateStore(sys.argv[1])
saved = store.load()
saved.state['selected_node'] = 'crash-proposal'
replace = os.replace
def crash(source, destination):
    if sys.argv[2] == 'True':
        replace(source, destination)
    os._exit(73)
module.os.replace = crash
store.save(saved.state, expected_revision=saved.revision)
""", path, after_replace)
    finish(process, expected=73)
    reopened = store.load()
    if after_replace:
        assert reopened.revision != before.revision
        assert reopened.state == dict(state(), selected_node="crash-proposal")
        assert not list(tmp_path.glob("*.tmp"))
    else:
        assert reopened == before
        stages = list(tmp_path.glob("*.tmp"))
        assert len(stages) == 1
        assert json.loads(stages[0].read_text("utf-8"))["state"]["selected_node"] == "crash-proposal"
    # OS lock is released by process exit; no stale-lock-file deadlock.
    assert store.save(reopened.state, expected_revision=reopened.revision).revision != reopened.revision


@pytest.mark.parametrize("existing", [False, True])
def test_cross_process_writers_cannot_both_publish_the_same_revision(tmp_path, existing):
    import socket
    path = tmp_path / "view.json"
    store = ViewStateStore(path)
    initial = store.save(state(), expected_revision=None) if existing else store.load()
    # A loopback handshake places the second writer at the actual replace window.
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(15)
        process = child(r"""
import os, socket, sys
import plaina.view_state as module
store = module.ViewStateStore(sys.argv[1])
saved = store.load()
saved.state['selected_node'] = 'winning-node'
replace = os.replace
def pause(source, destination):
    with socket.create_connection(('127.0.0.1', int(sys.argv[2])), timeout=15) as connection:
        with connection.makefile('rwb', buffering=0) as stream:
            stream.write(b'staged\n')
            assert stream.readline() == b'publish\n'
    replace(source, destination)
module.os.replace = pause
store.save(saved.state, expected_revision=saved.revision)
""", path, listener.getsockname()[1])
        try:
            connection, _ = listener.accept()
            with connection:
                connection.settimeout(15)
                with connection.makefile("rwb", buffering=0) as stream:
                    assert stream.readline() == b"staged\n"
                    contender = ViewStateStore(path)
                    assert contender.load() == initial
                    assert_error("busy", contender.save, state(), expected_revision=initial.revision)
                    stream.write(b"publish\n")
            finish(process)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)
    final = ViewStateStore(path).load()
    assert final.state["selected_node"] == "winning-node"
    assert final.revision != initial.revision
    before = path.read_bytes()
    assert_error("conflict", contender.save, state(), expected_revision=initial.revision)
    assert path.read_bytes() == before


def test_import_and_construction_have_no_file_or_network_effects(tmp_path):
    script = """
import sys
def audit(event, arguments):
    if event == 'open':
        flags = arguments[2] or 0
        import os
        if flags & (os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_RDWR):
            raise AssertionError('unexpected disk effect')
    if event.startswith('socket.') or event in ('subprocess.Popen', 'os.mkdir', 'os.rename', 'os.remove'):
        raise AssertionError('unexpected external effect')
sys.addaudithook(audit)
from plaina.view_state import ViewStateStore
ViewStateStore(sys.argv[1])
"""
    finish(child(script, tmp_path / "absent" / "view.json"))
    assert list(tmp_path.iterdir()) == []


def test_view_changes_do_not_mutate_real_workspace_records_or_publish_execution(tmp_path):
    from plaina.workspace import Workspace
    root = tmp_path / "workspace"
    with closing(Workspace(root)) as workspace:
        with workspace.write() as connection:
            workspace.put(connection, "page-notes", "instance", {"name": "Notes"})
            workspace.put(connection, "definition-text", "definition", {"name": "Text"})
        with workspace.read() as connection:
            before = list(connection.iterdump())
            cursor = workspace.cursor(connection)
        store = ViewStateStore(root / ".plaina" / "view.json")
        saved = store.save(state(), expected_revision=None)
        saved.state["tabs"] = []
        saved.state["active_tab"] = None
        saved.state["selected_node"] = None
        store.save(saved.state, expected_revision=saved.revision)
        assert store.load().state["tabs"] == []
        with workspace.read() as connection:
            assert list(connection.iterdump()) == before
            assert workspace.cursor(connection) == cursor
            assert connection.execute("SELECT count(*) FROM executions").fetchone()[0] == 0
