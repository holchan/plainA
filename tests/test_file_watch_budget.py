"""Aggregate file-watch limits at real read and retained Runtime boundaries."""

from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sqlite3

import pytest

import plaina.file_watch as file_watch
from plaina.file_watch import FileState, file_watch_definition, poll
from plaina.runtime import open_workspace
from test_runtime import EMPTY_STATE, JSON, add, binding, command, edit, page, port, put, saved, submit


EMPTY_DIGEST = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
ABC_DIGEST = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
ROOT = Path(__file__).resolve().parents[1]


def normalized(path):
    return os.path.normcase(os.path.abspath(path))


def test_aggregate_budget_orders_observations_and_keeps_partial_baselines(tmp_path, monkeypatch):
    first, limited, empty = (tmp_path / name for name in ("first", "limited", "empty"))
    first.write_bytes(b"abc")
    limited.write_bytes(b"def")
    empty.write_bytes(b"")
    paths = (first, limited, empty)
    old_limited = sha256(b"previous def").hexdigest()
    previous = (
        FileState(normalized(first), ABC_DIGEST),
        FileState(normalized(limited), old_limited),
        FileState(normalized(empty), EMPTY_DIGEST),
    )

    original_open, original_read, original_close = os.open, os.read, os.close
    descriptors, opened, closed, requests = {}, [], [], []
    remaining = [5]
    consumed = [0]

    def counted_open(selected, flags, *args, **kwargs):
        descriptor = original_open(selected, flags, *args, **kwargs)
        if normalized(os.fspath(selected)) in {normalized(path) for path in paths}:
            descriptors[descriptor] = normalized(os.fspath(selected))
            opened.append(descriptor)
        return descriptor

    def counted_read(descriptor, size):
        if descriptor in descriptors:
            assert size <= remaining[0], "read request exceeded the invocation budget"
            requests.append(size)
            data = original_read(descriptor, size)
            remaining[0] -= len(data)
            consumed[0] += len(data)
            return data
        return original_read(descriptor, size)

    def counted_close(descriptor):
        if descriptor in descriptors:
            closed.append(descriptor)
            del descriptors[descriptor]
        return original_close(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(file_watch.os, "open", counted_open)
        patch.setattr(file_watch.os, "read", counted_read)
        patch.setattr(file_watch.os, "close", counted_close)
        result = poll(paths, previous, max_total_bytes=5)

    assert [item.path for item in result.observations] == [normalized(path) for path in paths]
    assert [(item.status, item.error, item.current_revision) for item in result.observations] == [
        ("unchanged", None, ABC_DIGEST),
        ("error", "total_size_limit", None),
        ("unchanged", None, EMPTY_DIGEST),
    ]
    assert result.observations[1].previous_revision == old_limited
    assert result.state == (
        FileState(normalized(first), ABC_DIGEST),
        FileState(normalized(limited), old_limited),
        FileState(normalized(empty), EMPTY_DIGEST),
    )
    assert consumed == [5]
    assert requests == [5, 2, 2]
    assert len(opened) == len(closed) == 3
    for descriptor in opened:
        with pytest.raises(OSError):
            os.fstat(descriptor)


def test_exact_and_insufficient_boundaries_can_be_corrected_explicitly(tmp_path):
    path = tmp_path / "three-bytes"
    path.write_bytes(b"abc")

    exact = poll([path], max_total_bytes=3)
    assert exact.observations[0].status == "appeared"
    assert exact.observations[0].current_revision == ABC_DIGEST
    assert poll([path], max_total_bytes=None) == poll([path])

    short = poll([path], max_total_bytes=2)
    assert short.observations[0].status == "error"
    assert short.observations[0].error == "total_size_limit"
    assert short.observations[0].current_revision is None
    assert short.state == ()

    corrected = poll([path], short.state, max_total_bytes=3)
    assert corrected.observations[0].status == "appeared"
    assert corrected.observations[0].current_revision == ABC_DIGEST
    assert corrected.state == (FileState(normalized(path), ABC_DIGEST),)


def test_later_uncertain_read_uses_remaining_budget_and_keeps_baseline(tmp_path, monkeypatch):
    first, changing, empty = (tmp_path / name for name in ("first", "changing", "empty"))
    first.write_bytes(b"abc")
    changing.write_bytes(b"def")
    empty.write_bytes(b"")
    paths = (first, changing, empty)
    old = (
        FileState(normalized(first), ABC_DIGEST),
        FileState(normalized(changing), sha256(b"old def").hexdigest()),
        FileState(normalized(empty), EMPTY_DIGEST),
    )

    original_open, original_read, original_close = os.open, os.read, os.close
    descriptors, opened, closed, consumed = {}, [], [], [0]
    grew = [False]

    def tracked_open(selected, flags, *args, **kwargs):
        descriptor = original_open(selected, flags, *args, **kwargs)
        if normalized(os.fspath(selected)) in {normalized(path) for path in paths}:
            descriptors[descriptor] = normalized(os.fspath(selected))
            opened.append(descriptor)
        return descriptor

    def grow_then_read(descriptor, size):
        if descriptor in descriptors and descriptors[descriptor] == normalized(changing) and not grew[0]:
            grew[0] = True
            with changing.open("ab") as stream:
                stream.write(b"growth")
        data = original_read(descriptor, size)
        if descriptor in descriptors:
            assert len(data) <= 5 - consumed[0]
            consumed[0] += len(data)
        return data

    def tracked_close(descriptor):
        if descriptor in descriptors:
            closed.append(descriptor)
            del descriptors[descriptor]
        return original_close(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(file_watch.os, "open", tracked_open)
        patch.setattr(file_watch.os, "read", grow_then_read)
        patch.setattr(file_watch.os, "close", tracked_close)
        uncertain = poll(paths, old, max_total_bytes=5)

    assert grew == [True]
    assert consumed == [5]
    assert [item.path for item in uncertain.observations] == [normalized(path) for path in paths]
    assert [item.status for item in uncertain.observations] == ["unchanged", "error", "unchanged"]
    assert [item.error for item in uncertain.observations] == [None, "uncertain", None]
    assert uncertain.observations[1].previous_revision == old[1].revision
    assert uncertain.state == old
    assert len(opened) == len(closed) == 3
    for descriptor in opened:
        with pytest.raises(OSError):
            os.fstat(descriptor)

    corrected = poll(paths, uncertain.state, max_total_bytes=64)
    assert [item.status for item in corrected.observations] == ["unchanged", "changed", "unchanged"]
    assert corrected.observations[1].current_revision == sha256(b"defgrowth").hexdigest()


def test_replacement_at_exact_budget_boundary_keeps_prior_baseline(tmp_path, monkeypatch):
    path, replacement = tmp_path / "input", tmp_path / "replacement"
    path.write_bytes(b"abc")
    replacement.write_bytes(b"xyz")
    previous = poll([path]).state
    original_read, original_close = os.read, os.close
    consumed = [0]
    replaced = [False]

    def counted_read(descriptor, size):
        data = original_read(descriptor, size)
        consumed[0] += len(data)
        return data

    def close_then_replace(descriptor):
        original_close(descriptor)
        if not replaced[0]:
            replaced[0] = True
            replacement.replace(path)

    with monkeypatch.context() as patch:
        patch.setattr(file_watch.os, "read", counted_read)
        patch.setattr(file_watch.os, "close", close_then_replace)
        result = poll([path], previous, max_total_bytes=3)

    assert consumed == [3]
    assert replaced == [True]
    assert result.observations[0].status == "error"
    assert result.observations[0].error == "uncertain"
    assert result.observations[0].current_revision is None
    assert result.state == previous


@pytest.mark.parametrize("budget", [True, False, -1, 4_294_967_553, 1.0, "5"])
def test_invalid_aggregate_budget_is_refused_before_selected_access(tmp_path, monkeypatch, budget):
    path = tmp_path / "input"
    path.write_bytes(b"abc")
    accesses = []

    def forbidden(*args, **kwargs):
        accesses.append(args)
        raise AssertionError("Invalid aggregate budget inspected a selected source")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", forbidden)
        patch.setattr(file_watch.os, "open", forbidden)
        with pytest.raises(ValueError, match="max_total_bytes"):
            poll([path], max_total_bytes=budget)
    assert accesses == []


def test_file_watch_factory_keeps_default_ports_and_requires_opted_in_budget():
    code = {"source": "capture", "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    default = file_watch_definition(code)
    extended = file_watch_definition(code, include_max_total_bytes=True)
    default_inputs = [item["id"] for item in default["ports"] if item["direction"] == "in"]
    extended_inputs = [item["id"] for item in extended["ports"] if item["direction"] == "in"]
    assert default_inputs == ["run", "paths", "previous", "max_paths", "max_bytes"]
    assert extended_inputs == default_inputs + ["max_total_bytes"]
    with pytest.raises(ValueError, match="boolean"):
        file_watch_definition(code, include_max_total_bytes=1)


def _retain_observer_source(runtime, owner):
    source_path = Path(file_watch.__file__).resolve()
    source = source_path.read_bytes()
    file = command(runtime, "file.create", {"owner": owner, "relative_path": "file_watch.py",
        "content": source.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    return {"source": capture, "sha256": sha256(source).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64,
            "entrypoint": "execute"}


def test_extended_node_reads_once_and_replays_retained_inputs_and_result(tmp_path, monkeypatch):
    first, limited = tmp_path / "first", tmp_path / "limited"
    first.write_bytes(b"abc")
    limited.write_bytes(b"def")
    names = {normalized(first), normalized(limited)}
    original_open, original_read, original_close = os.open, os.read, os.close
    descriptors, opened, closed, budget = {}, [], [], [5]
    consumed = [0]

    def tracked_open(selected, flags, *args, **kwargs):
        descriptor = original_open(selected, flags, *args, **kwargs)
        if normalized(os.fspath(selected)) in names:
            descriptors[descriptor] = normalized(os.fspath(selected))
            opened.append(descriptor)
        return descriptor

    def tracked_read(descriptor, size):
        if descriptor in descriptors:
            assert size <= budget[0], "runtime file-watch read crossed its selected budget"
            data = original_read(descriptor, size)
            consumed[0] += len(data)
            budget[0] -= len(data)
            return data
        return original_read(descriptor, size)

    def tracked_close(descriptor):
        if descriptor in descriptors:
            closed.append(descriptor)
            del descriptors[descriptor]
        return original_close(descriptor)

    workspace = tmp_path / "workspace"
    with monkeypatch.context() as patch:
        patch.setattr(file_watch.os, "open", tracked_open)
        patch.setattr(file_watch.os, "read", tracked_read)
        patch.setattr(file_watch.os, "close", tracked_close)
        with open_workspace(workspace) as runtime:
            owner = page(runtime)
            code = _retain_observer_source(runtime, owner)
            default = put(runtime, file_watch_definition(code))
            extended_body = file_watch_definition(code, include_max_total_bytes=True)
            leaf = put(runtime, extended_body)
            # The ordinary source node emits one JSON envelope for the selected bound.
            producer_source = command(runtime, "file.create", {"owner": owner,
                "relative_path": "budget_source.py",
                "content": 'def execute(context, inputs):\n    return {"value": {"kind": "json", "value": 5}}\n',
                "encoding": "utf-8", "immutable": True})["refs"]["file"]
            producer_capture = command(runtime, "source.capture", {"file": producer_source})["refs"]["capture"]
            producer_bytes = b'def execute(context, inputs):\n    return {"value": {"kind": "json", "value": 5}}\n'
            producer_code = {"source": producer_capture, "sha256": sha256(producer_bytes).hexdigest(),
                             "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64,
                             "entrypoint": "execute"}
            budget_source = put(runtime, {"ports": [port("value", "out", schema=JSON)],
                "defaults": {}, "state": EMPTY_STATE,
                "execution": {"behavior": "pure", "effects": []},
                "implementation": {"kind": "python", "code": producer_code}})
            sink_file = command(runtime, "file.create", {"owner": owner,
                "relative_path": "result_sink.py",
                "content": 'def execute(context, inputs):\n    return {"value": inputs["input"]}\n',
                "encoding": "utf-8", "immutable": True})["refs"]["file"]
            sink_capture = command(runtime, "source.capture", {"file": sink_file})["refs"]["capture"]
            sink_bytes = b'def execute(context, inputs):\n    return {"value": inputs["input"]}\n'
            sink_code = {"source": sink_capture, "sha256": sha256(sink_bytes).hexdigest(),
                         "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64,
                         "entrypoint": "execute"}
            sink = put(runtime, {"ports": [port("input", "in", schema=JSON),
                                                    port("value", "out", schema=JSON)],
                "defaults": {}, "state": EMPTY_STATE,
                "execution": {"behavior": "pure", "effects": []},
                "implementation": {"kind": "python", "code": sink_code}})
            prior_digest = sha256(b"prior def").hexdigest()
            previous = [{"path": normalized(limited), "revision": prior_digest}]
            settings = {name: {"kind": "json", "value": value} for name, value in {
                "paths": [str(first), str(limited)], "previous": previous,
                "max_paths": 64, "max_bytes": 1_048_576,
            }.items()}
            refs = edit(runtime, owner, [
                add("budget", budget_source), add("observer", leaf, settings),
                add("sink", sink),
                binding(("budget", "value"), ("observer", "max_total_bytes")),
                binding(("observer", "result"), ("sink", "input")),
            ])["refs"]
            watch_node = refs["observer"]
            assert runtime.inspect(default["ref"])["body"]["ports"] == file_watch_definition(code)["ports"]
            assert runtime.evaluate({"node": watch_node, "port": "result"})["error"]["code"] == "activation_required"
            assert consumed == [0] and not descriptors

            receipt = submit(runtime, watch_node, "aggregate-budget-run")
            assert receipt["disposition"] == "accepted"
            result = saved(runtime, receipt, "result")
            expected = {"observations": [
                {"path": normalized(first), "status": "appeared", "previous_revision": None,
                 "current_revision": ABC_DIGEST, "error": None},
                {"path": normalized(limited), "status": "error", "previous_revision": prior_digest,
                 "current_revision": None, "error": "total_size_limit"}],
                "state": [{"path": normalized(first), "revision": ABC_DIGEST},
                          {"path": normalized(limited), "revision": prior_digest}]}
            assert result["value"] == {"kind": "json", "value": expected}
            execution = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert execution["inputs"]["max_total_bytes"]["value"]["value"] == 5
            assert execution["inputs"]["previous"]["value"]["value"] == previous
            assert consumed == [5]
            assert len(opened) == len(closed) == 2
            for descriptor in opened:
                with pytest.raises(OSError):
                    os.fstat(descriptor)

        # The exact receipt, inputs and partial-but-confirmed baseline survive reopen.
        limited.write_bytes(b"new bytes after saved run")
        with open_workspace(workspace) as reopened:
            assert saved(reopened, receipt, "result") == result
            assert submit(reopened, watch_node, "aggregate-budget-run") == receipt
            assert consumed == [5]
            assert len(opened) == 2
            with closing(sqlite3.connect(reopened.workspace.database)) as database:
                assert database.execute("SELECT count(*) FROM executions").fetchone()[0] == 1


def test_isolated_installed_candidate_enforces_aggregate_budget(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    for name in ("pyproject.toml", "README.md", "MANIFEST.in"):
        shutil.copy2(ROOT / name, source / name)
    shutil.copytree(ROOT / "src", source / "src",
                    ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    subprocess.run([sys.executable, "-I", "-c",
        "from setuptools.build_meta import build_wheel; build_wheel('wheels')"],
        cwd=source, check=True, capture_output=True, text=True, timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    wheel, = (source / "wheels").glob("*.whl")
    target = tmp_path / "target"
    subprocess.run([sys.executable, "-m", "pip", "install", "--no-index", "--no-deps",
        "--no-compile", "--target", str(target), str(wheel)], cwd=tmp_path, check=True,
        capture_output=True, text=True, timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    first, second, empty = (tmp_path / name for name in ("abc", "def", "empty"))
    first.write_bytes(b"abc")
    second.write_bytes(b"def")
    empty.write_bytes(b"")
    script = '''
import hashlib, json, os, sys
from pathlib import Path
from plaina.file_watch import poll
import plaina.file_watch as module
target = Path(sys.argv[1])
paths = [Path(value) for value in sys.argv[2:]]
assert Path(module.__file__).is_relative_to(target / 'plaina')
result = poll(paths, max_total_bytes=5)
assert [item.path for item in result.observations] == [os.path.normcase(os.path.abspath(path)) for path in paths]
assert [(item.status, item.error, item.current_revision) for item in result.observations] == [
    ('appeared', None, hashlib.sha256(b'abc').hexdigest()),
    ('error', 'total_size_limit', None),
    ('appeared', None, hashlib.sha256(b'').hexdigest())]
assert [item.revision for item in result.state] == [hashlib.sha256(b'abc').hexdigest(), hashlib.sha256(b'').hexdigest()]
print(json.dumps({'module': module.__file__, 'statuses': [item.status for item in result.observations]}))
'''
    environment = {**os.environ, "PYTHONPATH": str(target), "PYTHONNOUSERSITE": "1"}
    completed = subprocess.run([sys.executable, "-c", script, str(target), str(first), str(second), str(empty)],
        cwd=tmp_path, env=environment, check=True, capture_output=True, text=True, timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    observed = json.loads(completed.stdout)
    assert Path(observed["module"]).is_relative_to(target / "plaina")
    assert observed["statuses"] == ["appeared", "error", "appeared"]
