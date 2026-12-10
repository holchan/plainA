"""File polling behavior at real filesystem and installed import boundaries."""

from dataclasses import FrozenInstanceError
from hashlib import sha256
import itertools
import os
from pathlib import Path
import subprocess
import sys

import pytest

from plaina.file_watch import FileState, poll
import plaina.file_watch as file_watch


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
