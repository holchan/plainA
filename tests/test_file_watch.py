"""File polling behavior at real filesystem and installed import boundaries."""

from dataclasses import FrozenInstanceError
from contextlib import closing
from hashlib import sha256
import itertools
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from plaina.api import ApiError, detached
from plaina.definitions import load_leaf
from plaina.file_watch import FileState, execute, file_watch_definition, poll
from plaina.runtime import open_workspace
from plaina.sources import FileStore
import plaina.file_watch as file_watch
from test_runtime import (EMPTY_STATE, JSON, add, binding, command, edit, page, port,
                          put, saved, submit)


def test_content_revisions_detect_same_length_edits_with_restored_mtime(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_bytes(b"abc")
    stamp = path.stat()
    first = poll([path])
    assert first.observations[0].status == "appeared"
    assert first.observations[0].previous_revision is None
    assert first.observations[0].current_revision == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
    assert poll([path], first.state).observations[0].status == "unchanged"

    path.write_bytes(b"xyz")
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    changed = poll([path], first.state)
    observation = changed.observations[0]
    assert observation.status == "changed"
    assert observation.previous_revision == sha256(b"abc").hexdigest()
    assert observation.current_revision == sha256(b"xyz").hexdigest()
    assert observation.error is None
    assert poll([path], changed.state).observations[0].status == "unchanged"
    # Replaying an old baseline is explicit and produces the same observation.
    assert poll([path], first.state) == changed


def test_missing_deletion_and_recreation_have_distinct_transitions(tmp_path):
    path = tmp_path / "input.bin"
    missing = poll([path])
    assert missing.observations[0].status == "missing"
    assert missing.state == (FileState(os.path.normcase(str(path)), None),)
    assert poll([path], missing.state).observations[0].status == "unchanged"
    path.write_bytes(b"original")
    appeared = poll([path], missing.state)
    assert appeared.observations[0].status == "appeared"
    path.unlink()
    deleted = poll([path], appeared.state)
    assert deleted.observations[0].status == "missing"
    assert deleted.observations[0].previous_revision == sha256(b"original").hexdigest()
    assert deleted.observations[0].current_revision is None
    path.write_bytes(b"original")
    recreated = poll([path], deleted.state)
    assert recreated.observations[0].status == "appeared"
    assert recreated.observations[0].current_revision == appeared.state[0].revision


def test_metadata_edits_and_atomic_replacement_with_equal_bytes_are_unchanged(tmp_path):
    path, staged = tmp_path / "input", tmp_path / "staged"
    path.write_bytes(b"same")
    first = poll([path])
    stamp = path.stat()
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
    assert poll([path], first.state).observations[0].status == "unchanged"
    staged.write_bytes(b"same")
    staged.replace(path)
    assert poll([path], first.state).observations[0].status == "unchanged"
    staged.write_bytes(b"next")
    staged.replace(path)
    changed = poll([path], first.state).observations[0]
    assert changed.status == "changed"
    assert changed.current_revision == sha256(b"next").hexdigest()


def test_empty_binary_and_multichunk_files_are_hashed_without_decoding(tmp_path):
    paths = [tmp_path / name for name in ("empty", "binary", "large")]
    bodies = [b"", b"\xff\x00\xfe", bytes(range(256)) * 600]
    for path, body in zip(paths, bodies):
        path.write_bytes(body)
    result = poll(paths)
    assert [item.status for item in result.observations] == ["appeared"] * 3
    assert [item.current_revision for item in result.observations] == [
        sha256(body).hexdigest() for body in bodies]
    assert all(item.status == "unchanged" for item in poll(paths, result.state).observations)
    assert poll([paths[0]], max_bytes=0).observations[0].status == "appeared"


def test_bounds_fail_before_file_access_and_do_not_consume_unbounded_iterables(tmp_path, monkeypatch):
    consumed = []

    def paths():
        for index in itertools.count():
            consumed.append(index)
            yield tmp_path / str(index)

    def forbidden(*args, **kwargs):
        raise AssertionError("Invalid selection must not read files")

    monkeypatch.setattr(Path, "stat", forbidden)
    with pytest.raises(ValueError, match="count"):
        poll(paths(), max_paths=2)
    assert consumed == [0, 1, 2]
    with pytest.raises(ValueError, match="unique"):
        poll([tmp_path / "a", tmp_path / "." / "a"])
    with pytest.raises(ValueError, match="count"):
        poll([], itertools.repeat(FileState(str(tmp_path / "a"), None)), max_paths=2)


@pytest.mark.parametrize("options", [
    {"max_paths": 0}, {"max_paths": 257}, {"max_paths": True}, {"max_paths": 1.5},
    {"max_bytes": -1}, {"max_bytes": 16_777_217}, {"max_bytes": False}, {"max_bytes": 1.5},
])
def test_invalid_bounds_are_refused(options):
    with pytest.raises(ValueError):
        poll([], **options)


@pytest.mark.parametrize("paths, error", [
    ("single", TypeError), ([b"bytes"], TypeError), ([""], ValueError),
    (["bad\x00path"], ValueError), (["a" * 4097], ValueError), ([None], TypeError),
])
def test_invalid_paths_are_refused(paths, error):
    with pytest.raises(error):
        poll(paths)


def test_baseline_validation_is_complete_before_reading(tmp_path, monkeypatch):
    path = os.path.normcase(str(tmp_path / "a"))

    def forbidden(*args, **kwargs):
        raise AssertionError("Invalid baseline must not read files")

    monkeypatch.setattr(Path, "stat", forbidden)
    for previous, exception in [
        ([{}], TypeError), ([FileState(path, "bad")], ValueError),
        ([FileState("relative", None)], ValueError),
        ([FileState(path, None), FileState(path, None)], ValueError),
    ]:
        with pytest.raises(exception):
            poll([path], previous)


def test_size_limit_is_per_file_and_errors_do_not_hide_other_observations(tmp_path):
    large, small = tmp_path / "large", tmp_path / "small"
    large.write_bytes(b"12345")
    small.write_bytes(b"1234")
    previous = poll([large, small]).state
    result = poll([large, small], previous, max_bytes=4)
    assert result.observations[0].status == "error"
    assert result.observations[0].error == "size_limit"
    assert result.observations[0].current_revision is None
    assert result.state == previous
    assert result.observations[1].status == "unchanged"


def test_nonregular_and_injected_access_failure_preserve_last_confirmed_revision(tmp_path, monkeypatch):
    path = tmp_path / "input"
    path.write_bytes(b"old")
    previous = poll([path]).state
    original_open = os.open

    def denied(selected, flags, *args, **kwargs):
        if Path(selected) == path:
            raise PermissionError("synthetic access refusal")
        return original_open(selected, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(file_watch.os, "open", denied)
        result = poll([path], previous)
    assert result.observations[0].error == "unreadable"
    assert result.state == previous
    path.unlink()
    path.mkdir()
    directory = poll([path], previous)
    assert directory.observations[0].error == "not_regular"
    assert directory.state == previous
    path.rmdir()
    path.write_bytes(b"new")
    recovered = poll([path], directory.state)
    assert recovered.observations[0].status == "changed"
    assert recovered.observations[0].previous_revision == sha256(b"old").hexdigest()


def test_edit_during_real_read_is_uncertain_and_does_not_advance_baseline(tmp_path, monkeypatch):
    path = tmp_path / "input"
    path.write_bytes(b"abc")
    previous = poll([path]).state
    original_read = os.read
    stamp = path.stat()
    edited = False

    def read_and_edit(descriptor, size):
        nonlocal edited
        data = original_read(descriptor, size)
        if not edited:
            edited = True
            path.write_bytes(b"xyz")
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
        return data

    with monkeypatch.context() as patch:
        patch.setattr(file_watch.os, "read", read_and_edit)
        result = poll([path], previous)
    assert result.observations[0].status == "error"
    assert result.observations[0].error == "uncertain"
    assert result.observations[0].current_revision is None
    assert result.state == previous
    assert poll([path], result.state).observations[0].current_revision == sha256(b"xyz").hexdigest()


@pytest.mark.parametrize("replacement", [True, False])
def test_replacement_or_deletion_after_close_is_uncertain(tmp_path, monkeypatch, replacement):
    path = tmp_path / "input"
    path.write_bytes(b"old")
    previous = poll([path]).state
    staged = tmp_path / "replacement"
    staged.write_bytes(b"new")
    original_close = os.close

    def close_and_replace(descriptor):
        original_close(descriptor)
        if replacement:
            staged.replace(path)
        else:
            path.unlink()

    with monkeypatch.context() as patch:
        patch.setattr(file_watch.os, "close", close_and_replace)
        result = poll([path], previous)
    assert result.observations[0].error == "uncertain"
    assert result.state == previous


def test_growth_during_read_is_bounded_and_descriptor_is_closed(tmp_path, monkeypatch):
    path = tmp_path / "input"
    path.write_bytes(b"abcd")
    original_read = os.read
    original_open = os.open
    descriptors, requested = [], []

    def open_and_grow(selected, flags):
        descriptor = original_open(selected, flags)
        descriptors.append(descriptor)
        return descriptor

    def read_and_grow(descriptor, size):
        requested.append(size)
        with path.open("ab") as stream:
            stream.write(b"0123456789")
        return original_read(descriptor, size)

    with monkeypatch.context() as patch:
        patch.setattr(file_watch.os, "open", open_and_grow)
        patch.setattr(file_watch.os, "read", read_and_grow)
        result = poll([path], max_bytes=4)
    assert result.observations[0].error == "size_limit"
    assert result.state == ()
    assert requested == [5]
    with pytest.raises(OSError):
        os.fstat(descriptors[0])


def test_selection_baselines_are_detached_and_only_selected_paths_are_retained(tmp_path, monkeypatch):
    path = tmp_path / "input"
    path.write_bytes(b"abc")
    monkeypatch.chdir(tmp_path)
    selected = ["input"]
    first = poll(selected)
    selected.clear()
    assert first.observations[0].path == os.path.normcase(str(path))
    with pytest.raises(FrozenInstanceError):
        first.state[0].revision = None
    assert poll([], first.state).state == ()
    assert poll([path]).observations[0].status == "appeared"


def test_import_and_poll_do_not_write_execute_or_start_background_work(tmp_path):
    path = tmp_path / "input"
    path.write_bytes(b"abc")
    script = '''
import os, subprocess, sys, threading
def forbidden(*args, **kwargs):
    raise AssertionError("Implicit execution/background work")
threading.Thread.start = forbidden
subprocess.Popen = forbidden
def audit(event, args):
    if event == "open":
        mode, flags = args[1:]
        assert not (isinstance(mode, str) and any(c in mode for c in "wax+"))
        assert not (isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))
    assert event not in {"os.remove", "os.rename", "os.mkdir", "os.rmdir", "os.system", "socket.connect"}
sys.addaudithook(audit)
from plaina.file_watch import poll
result = poll([sys.argv[1]])
assert result.observations[0].status == "appeared"
assert poll([sys.argv[1]], result.state).observations[0].status == "unchanged"
assert "plaina.runtime" not in sys.modules
'''
    result = subprocess.run([sys.executable, "-B", "-c", script, str(path)],
                            cwd=tmp_path, capture_output=True, text=True, timeout=20,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    assert path.read_bytes() == b"abc"
    assert list(tmp_path.iterdir()) == [path]


def retain_code(runtime, root, name, source):
    file = command(runtime, "file.create", {"owner": root, "relative_path": name,
        "content": source.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    return {"source": capture, "sha256": sha256(source).hexdigest(), "entrypoint": "execute",
            "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64}


def node_inputs(paths, previous=(), **bounds):
    values = {"paths": [str(path) for path in paths], "previous": list(previous),
              "max_paths": 64, "max_bytes": 1_048_576, **bounds}
    return {name: {"kind": "json", "value": value} for name, value in values.items()}


@pytest.fixture(scope="module")
def observer_template(tmp_path_factory):
    """Publish the real source once; each case gets a closed database copy."""
    workspace = tmp_path_factory.mktemp("observer-template") / "workspace"
    source = Path(file_watch.__file__).read_bytes()
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = page(runtime)
        code = retain_code(runtime, root, "file_watch.py", source)
        original_code = detached(code)
        body = file_watch_definition(code)
        assert code == original_code
        leaf = put(runtime, body)
        assert execution_count(runtime) == 0
    return SimpleNamespace(workspace=workspace, source=source, root=root, body=body, leaf=leaf)


@pytest.fixture
def observer(tmp_path, monkeypatch, observer_template):
    template = observer_template
    workspace = tmp_path / "workspace"
    shutil.copytree(template.workspace, workspace)
    paths = [tmp_path / name for name in ("binary.bin", "notes-研究.txt", "absent")]
    bodies = [bytes(range(256)) * 300, "Résumé 🧭\r\n研究".encode("utf-8")]
    for path, body in zip(paths, bodies):
        path.write_bytes(body)
    selected = {os.path.normcase(str(path)) for path in paths}
    counts = {"poll": 0, "stat": 0, "open": 0}
    original_stat, original_open = Path.stat, os.open

    def counted_stat(path, *args, **kwargs):
        if os.path.normcase(str(path)) in selected:
            counts["stat"] += 1
        return original_stat(path, *args, **kwargs)

    def counted_open(path, *args, **kwargs):
        if os.path.normcase(os.fspath(path)) in selected:
            counts["open"] += 1
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", counted_stat)
    monkeypatch.setattr(os, "open", counted_open)
    body = file_watch_definition(template.body["implementation"]["code"])
    assert body == template.body
    assert counts == {"poll": 0, "stat": 0, "open": 0}
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        root, leaf = template.root, template.leaf
        assert runtime.inspect(leaf["ref"])["body"] == body
        captured = load_leaf(body["implementation"]["code"], template.source)
        actual_poll = captured.__globals__["poll"]

        def counted_poll(*args, **kwargs):
            counts["poll"] += 1
            return actual_poll(*args, **kwargs)

        monkeypatch.setitem(captured.__globals__, "poll", counted_poll)
        node = edit(runtime, root, [add("observer", leaf, node_inputs(paths))])["refs"]["observer"]
        yield SimpleNamespace(runtime=runtime, root=root, node=node, leaf=leaf, body=body,
                              paths=paths, bodies=bodies, counts=counts)


def expected_result(paths, statuses, old, current, errors=None, state=None):
    names = [os.path.normcase(str(path)) for path in paths]
    return {"observations": [
        {"path": path, "status": status, "previous_revision": before,
         "current_revision": after, "error": error}
        for path, status, before, after, error in zip(
            names, statuses, old, current, errors or [None] * len(paths))],
        "state": state if state is not None else [
            {"path": path, "revision": revision} for path, revision in zip(names, current)]}


def execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return database.execute("SELECT count(*) FROM executions").fetchone()[0]


def test_node_observes_only_on_explicit_submission_and_retains_original_result(observer, tmp_path):
    host = observer
    runtime = host.runtime
    assert host.body["execution"] == {"behavior": "explicit", "effects": ["local_read"]}
    assert host.body["state"] == EMPTY_STATE
    assert host.body["defaults"] == {}
    # Connect a real effectful consumer without giving it an activation.
    marker = tmp_path / "downstream-effect"
    sink_source = b'''from pathlib import Path
def execute(context, inputs):
    target = context.runtime.inspect(context.instance)["body"]["settings"]["target"]
    Path(target).write_bytes(b"activated")
    return {}
'''
    sink = put(runtime, {"ports": [port("run", "in", action=True), port("input", "in", schema=JSON)],
        "defaults": {}, "state": EMPTY_STATE,
        "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "python", "code": retain_code(runtime, host.root, "sink.py", sink_source)}})
    edit(runtime, host.root, [add("sink", sink, {"target": str(marker)}),
                             binding(("observer", "result"), ("sink", "input"))])
    assert runtime.evaluate({"node": host.node, "port": "result"})["error"]["code"] == "activation_required"
    assert execution_count(runtime) == 0
    assert host.counts == {"poll": 0, "stat": 0, "open": 0}

    receipt = submit(runtime, host.node, "first-observation")
    result = saved(runtime, receipt, "result")
    digests = [sha256(body).hexdigest() for body in host.bodies] + [None]
    assert result["value"] == {"kind": "json", "value": expected_result(
        host.paths, ["appeared", "appeared", "missing"], [None] * 3, digests)}
    assert {"kind": "definition", **host.leaf} in result["sources"]
    assert host.counts == {"poll": 1, "stat": 5, "open": 2}
    assert execution_count(runtime) == 1
    for path, body in zip(host.paths, host.bodies):
        assert path.read_bytes() == body
    assert not marker.exists()
    assert runtime.inspect(host.node)["body"]["state"] == {}
    assert runtime.inspect(host.node)["body"]["state_revision"] == "s0"

    # Persisted evidence and command replay cannot turn into a fresh observation.
    host.paths[0].write_bytes(b"new source bytes")
    before = dict(host.counts)
    workspace = runtime.workspace.path
    runtime.close()
    with open_workspace(workspace) as reopened:
        assert saved(reopened, receipt, "result") == result
        assert submit(reopened, host.node, "first-observation") == receipt
        assert reopened.evaluate({"node": host.node, "port": "result"})["error"]["code"] == "activation_required"
        assert host.counts == before
        fresh = submit(reopened, host.node, "new-observation", {
            "previous": {"kind": "json", "value": result["value"]["value"]["state"]}})
        expected = [sha256(b"new source bytes").hexdigest(), digests[1], None]
        assert saved(reopened, fresh, "result")["value"]["value"] == expected_result(
            host.paths, ["changed", "unchanged", "unchanged"], digests, expected)
        assert host.counts["poll"] == 2
        assert execution_count(reopened) == 2
        assert not marker.exists()


def test_node_reuses_saved_baseline_for_same_length_edit_deletion_and_recreation(observer):
    host = observer
    first = saved(host.runtime, submit(host.runtime, host.node, "initial"), "result")["value"]["value"]
    old = [sha256(body).hexdigest() for body in host.bodies] + [None]
    replacement = b"x" * len(host.bodies[0])
    stamp = host.paths[0].stat()
    host.paths[0].write_bytes(replacement)
    os.utime(host.paths[0], ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    host.paths[1].unlink()
    second = saved(host.runtime, submit(host.runtime, host.node, "edited", {
        "previous": {"kind": "json", "value": first["state"]}}), "result")["value"]["value"]
    changed = [sha256(replacement).hexdigest(), None, None]
    assert second == expected_result(host.paths, ["changed", "missing", "unchanged"], old, changed)
    host.paths[1].write_bytes(host.bodies[1])
    host.paths[2].write_bytes(b"created")
    third = saved(host.runtime, submit(host.runtime, host.node, "recreated", {
        "previous": {"kind": "json", "value": second["state"]}}), "result")["value"]["value"]
    recreated = [changed[0], old[1], sha256(b"created").hexdigest()]
    assert third == expected_result(host.paths, ["unchanged", "appeared", "appeared"], changed, recreated)
    fourth = saved(host.runtime, submit(host.runtime, host.node, "unchanged", {
        "previous": {"kind": "json", "value": third["state"]}}), "result")["value"]["value"]
    assert fourth == expected_result(host.paths, ["unchanged"] * 3, recreated, recreated)
    assert first["state"] == expected_result(host.paths, ["appeared"] * 3, [None] * 3, old)["state"]
    assert host.counts["poll"] == 4


@pytest.mark.parametrize("failure", ["size_limit", "unreadable", "not_regular"])
def test_node_read_errors_preserve_confirmed_state_and_other_paths_recover(observer, monkeypatch, failure):
    host = observer
    baseline = saved(host.runtime, submit(host.runtime, host.node, "confirmed"), "result")["value"]["value"]["state"]
    old = [sha256(body).hexdigest() for body in host.bodies] + [None]
    inputs = {"previous": {"kind": "json", "value": baseline}}
    if failure == "size_limit":
        inputs["max_bytes"] = {"kind": "json", "value": len(host.bodies[1])}
    elif failure == "not_regular":
        host.paths[0].unlink()
        host.paths[0].mkdir()
    actual_open = os.open

    def denied(path, *args, **kwargs):
        if os.path.normcase(os.fspath(path)) == os.path.normcase(str(host.paths[0])):
            raise PermissionError("synthetic-private-access-detail")
        return actual_open(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        if failure == "unreadable":
            patch.setattr(os, "open", denied)
        failed = saved(host.runtime, submit(host.runtime, host.node, "read-failure", inputs), "result")["value"]["value"]
    assert failed == expected_result(host.paths, ["error", "unchanged", "unchanged"],
        old, [None, old[1], None], errors=[failure, None, None], state=baseline)
    if failure == "not_regular":
        host.paths[0].rmdir()
    host.paths[0].write_bytes(b"corrected")
    recovered = saved(host.runtime, submit(host.runtime, host.node, "corrected", {
        "previous": {"kind": "json", "value": failed["state"]}}), "result")["value"]["value"]
    assert recovered == expected_result(host.paths, ["changed", "unchanged", "unchanged"],
        old, [sha256(b"corrected").hexdigest(), old[1], None])
    assert host.counts["poll"] == 3


@pytest.mark.parametrize("name,value", [
    ("paths", "single"), ("paths", ["relative"]), ("paths", [None]),
    ("paths", [""]), ("paths", ["bad\x00path"]),
    ("previous", None), ("previous", [{}]), ("previous", [{"path": "relative", "revision": None}]),
    ("max_paths", 0), ("max_paths", 257), ("max_paths", True), ("max_paths", 1.5),
    ("max_bytes", -1), ("max_bytes", 16_777_217), ("max_bytes", False), ("max_bytes", 1.5),
])
def test_node_malformed_requests_fail_without_selected_file_inspection(observer, name, value):
    host = observer
    receipt = submit(host.runtime, host.node, "malformed", {name: {"kind": "json", "value": value}})
    execution = host.runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "failed"
    assert execution["error"]["code"] == "invalid_selection"
    assert execution["outputs"] is None
    assert host.counts["stat"] == host.counts["open"] == 0
    assert "relative" not in execution["error"]["message"]


@pytest.mark.parametrize("bad_baseline", ["valid", "digest", "duplicate", "extra", "missing", "unnormalized", "count"])
def test_node_validates_baseline_resolved_through_a_wire(observer, bad_baseline):
    host = observer
    path = os.path.normcase(str(host.paths[0]))
    baseline = [{"path": path, "revision": sha256(host.bodies[0]).hexdigest()}]
    if bad_baseline == "digest":
        baseline.append({"path": os.path.normcase(str(host.paths[1])), "revision": "private-invalid-digest"})
    elif bad_baseline == "duplicate":
        baseline *= 2
    elif bad_baseline == "extra":
        baseline[0]["extra"] = True
    elif bad_baseline == "missing":
        del baseline[0]["revision"]
    elif bad_baseline == "unnormalized":
        baseline[0]["path"] = str(host.paths[0].parent) + os.sep + "." + os.sep + host.paths[0].name
    elif bad_baseline == "count":
        baseline *= 65
    producer_source = b'def execute(context, inputs): return {"value": inputs["baseline"]}'
    producer = put(host.runtime, {"ports": [port("baseline", "in", schema=JSON), port("value", schema=JSON)],
        "defaults": {}, "state": EMPTY_STATE, "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": retain_code(host.runtime, host.root, "baseline.py", producer_source)}})
    edit(host.runtime, host.root, [add("baseline", producer, {"baseline": {"kind": "json", "value": baseline}}),
                                  binding(("baseline", "value"), ("observer", "previous"))])
    receipt = submit(host.runtime, host.node, "invalid-wire-baseline")
    execution = host.runtime.inspect(receipt["refs"]["execution"])["body"]
    if bad_baseline == "valid":
        assert execution["status"] == "succeeded"
        revisions = [sha256(body).hexdigest() for body in host.bodies] + [None]
        assert saved(host.runtime, receipt, "result")["value"]["value"] == expected_result(
            host.paths, ["unchanged", "appeared", "missing"], [revisions[0], None, None], revisions)
        return
    assert execution["status"] == "failed"
    assert execution["error"]["code"] == "invalid_selection"
    assert "private-invalid-digest" not in execution["error"]["message"]
    assert host.counts["stat"] == host.counts["open"] == 0


@pytest.mark.parametrize("selection", ["duplicate", "count", "nul", "length"])
def test_node_refuses_invalid_absolute_selections_before_inspection(observer, selection):
    host = observer
    inputs = node_inputs(host.paths)
    if selection == "duplicate":
        inputs["paths"]["value"].append(str(host.paths[0].parent) + os.sep + "." + os.sep + host.paths[0].name)
    elif selection == "count":
        inputs["max_paths"]["value"] = 2
    elif selection == "nul":
        inputs["paths"]["value"].append(str(host.paths[0]) + "\x00private")
    else:
        inputs["paths"]["value"].append(str(host.paths[0]) + "x" * 4097)
    receipt = submit(host.runtime, host.node, "invalid-selection", inputs)
    execution = host.runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "failed"
    assert execution["error"]["code"] == "invalid_selection"
    assert host.counts["stat"] == host.counts["open"] == 0


@pytest.mark.parametrize("missing", ["paths", "previous", "max_paths", "max_bytes"])
def test_node_requires_every_input_without_implicit_defaults(observer, missing):
    host = observer
    node = edit(host.runtime, host.root, [add("unconfigured", host.leaf)])["refs"]["unconfigured"]
    inputs = node_inputs(host.paths)
    del inputs[missing]
    receipt = host.runtime.invoke({"id": "missing-input", "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "expected_definition": host.leaf["revision"],
        "inputs": inputs, "parent": None}})
    assert receipt["disposition"] == "rejected"
    assert receipt["error"]["code"] == "missing_port"
    assert host.counts == {"poll": 0, "stat": 0, "open": 0}
    assert execution_count(host.runtime) == 0


def test_entrypoint_requires_activation_and_sanitizes_malformed_envelopes():
    with pytest.raises(ApiError) as failure:
        execute(SimpleNamespace(execution=None), {})
    assert failure.value.error["code"] == "activation_required"
    for inputs in ({}, {"paths": {"value": {"kind": "text", "value": "private-value"}}}):
        with pytest.raises(ApiError) as failure:
            execute(SimpleNamespace(execution={}), inputs)
        assert failure.value.error["code"] == "invalid_selection"
        assert "private-value" not in failure.value.error["message"]
