"""Saved observations through installed, retained leaves and real persistence."""

from contextlib import closing
from copy import deepcopy
from dataclasses import fields, is_dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys

import pytest

from plaina import node_library, view_state
from plaina.api import ApiError
from plaina.definitions import load_leaf
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from test_runtime import (EMPTY_STATE, TEXT, add, binding, command, definition,
                          edit, page, port, put, saved, submit)


ROOT = Path(__file__).resolve().parents[1]
OBJECT = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
          "properties": {"kind": {"const": "json"}, "value": {"type": "object"}}}
STATE = {"tabs": ["notes-東京", "files-é"], "active_tab": "files-é",
         "selected_node": "node-text", "viewport": {"x": -125.5, "y": 48, "zoom": 1.25},
         "panels": {"inspector": True, "telemetry": False}}
DEFAULTS = {"tabs": [], "active_tab": None, "selected_node": None,
            "viewport": {"x": 0, "y": 0, "zoom": 1}, "panels": {}}
# Independent native fixture, not produced by ViewStateStore or the adapter.
NATIVE = ('{"format":"plaina.view-state","version":1,'
          '"revision":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","state":{'
          '"tabs":["notes-東京","files-é"],"active_tab":"files-é",'
          '"selected_node":"node-text","viewport":{"x":-125.5,"y":48,"zoom":1.25},'
          '"panels":{"inspector":true,"telemetry":false}}}').encode("utf-8")


def tagged(value):
    return {"kind": "json", "value": value}


def run_process(arguments, cwd, environment=None):
    result = subprocess.run([sys.executable, "-B", *arguments], cwd=cwd, env=environment,
        capture_output=True, text=True, encoding="utf-8", timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_build_and_install_exact_candidate_wheel(tmp_path):
    source, wheels, target = (tmp_path / name for name in ("source", "wheels", "target"))
    source.mkdir()
    for name in ("pyproject.toml", "README.md", "MANIFEST.in"):
        shutil.copy2(ROOT / name, source / name)
    shutil.copytree(ROOT / "src", source / "src",
                    ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    run_process(["-m", "pip", "wheel", "--no-deps", "--no-build-isolation",
                 "--wheel-dir", str(wheels), str(source)], tmp_path)
    wheel, = wheels.glob("*.whl")
    run_process(["-m", "pip", "install", "--no-deps", "--no-compile", "--target",
                 str(target), str(wheel)], tmp_path)
    environment = {**os.environ, "PYTHONPATH": str(target), "PYTHONDONTWRITEBYTECODE": "1"}
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    probe = run_process(["-c", '''
import hashlib, json, sys
from pathlib import Path
from plaina import view_state, node_library
from plaina.runtime import open_workspace
from plaina.definitions import load_leaf
target, candidate, workspace, absent = map(Path, sys.argv[1:])
for module in (view_state, node_library):
    assert Path(module.__file__).is_relative_to(target)
    assert Path(module.__file__).read_bytes() == (candidate / 'src/plaina' / Path(module.__file__).name).read_bytes()
with open_workspace(workspace) as runtime:
    artifact = runtime.describe()['artifact_sha256']
    assert artifact is not None
    data = Path(view_state.__file__).read_bytes()
    code = dict(source=runtime.sources.retain(data), sha256=hashlib.sha256(data).hexdigest(), artifact_sha256=artifact, entrypoint='execute_load')
    leaf = load_leaf(code, data)
    result = leaf(None, {'request': {'value': {'kind': 'json', 'value': {'path': str(absent)}}, 'sources': []}})
    assert result['value']['value']['revision'] is None
    assert not absent.parent.exists()
    print(json.dumps({'artifact': artifact, 'source': code['sha256']}))
''', str(target), str(ROOT), str(tmp_path / "workspace"), str(tmp_path / "absent/view.json")],
        tmp_path, environment)
    assert json.loads(probe) == {"artifact": digest,
        "source": hashlib.sha256((ROOT / "src/plaina/view_state.py").read_bytes()).hexdigest()}


def retained(runtime, root, module):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Run with the isolated installed candidate on PYTHONPATH"
    path = Path(module.__file__).resolve()
    data = path.read_bytes()
    assert data == (ROOT / "src/plaina" / path.name).read_bytes()
    ref = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": ref})["refs"]["capture"]
    observation = runtime.read({"kind": "capture", "capture": capture})
    assert observation["value"]["value"].encode("utf-8") == data
    assert observation["sources"] == [{"kind": "capture", "ref": capture,
        "revision": hashlib.sha256(data).hexdigest(), "sha256": hashlib.sha256(data).hexdigest(),
        "encoding": "utf-8"}]
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unchanged"}


def rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return list(database.iterdump())


def records(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return {body["command_id"]: body for (raw,) in database.execute(
            "SELECT body FROM objects WHERE kind='execution' ORDER BY id")
            for body in [json.loads(raw)]}


def inventory(directory):
    return {str(path.relative_to(directory)): path.read_bytes() if path.is_file() else None
            for path in directory.rglob("*")}


def submission(runtime, target, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": target, "port": "run"}, "inputs": inputs or {}, "parent": None,
        "expected_definition": runtime.inspect(target)["body"]["definition"]["revision"]}}


def change(runtime, producer, request):
    command(runtime, "state.compare_set", {"instance": producer,
        "expected_revision": runtime.inspect(producer)["body"]["state_revision"],
        "value": {"request": request}})


def graph(runtime, sink, request):
    root = page(runtime)
    code = retained(runtime, root, view_state)
    body = view_state.view_state_definition(code)
    reader = put(runtime, body)
    producer = definition(runtime, runtime.sources, '''
def execute(context, inputs):
    observation = context.runtime.read({'kind': 'state_current', 'instance': context.instance})
    return {'value': {'value': {'kind': 'json', 'value': observation['value']['value']['request']},
                      'sources': observation['sources']}}
''', [port("value", schema=OBJECT)], state={
        "schema": {"type": "object", "required": ["request"], "additionalProperties": False,
                   "properties": {"request": {"type": "object"}}},
        "initial": {"request": request}})
    library = retained(runtime, root, node_library)
    select = put(runtime, node_library.node_definition(library, "select"))
    encode = put(runtime, node_library.node_definition(library, "encode_json"))
    effect = definition(runtime, runtime.sources, '''
from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)['body']['settings']['sink']
    with Path(path).open('ab') as stream:
        stream.write(inputs['input']['value']['value'].encode('utf-8'))
    return {'value': inputs['input']}
''', [port("run", "in", action=True), port("input", "in", schema=TEXT), port("value")],
        behavior="explicit", effects=["local_commit"])
    refs = edit(runtime, root, [add("request", producer), add("reader", reader),
        add("select", select, {"path": tagged(["state", "tabs", 1])}), add("encode", encode),
        add("effect", effect, {"sink": str(sink)})])["refs"]
    edit(runtime, root, [binding(("request", "value"), ("reader", "request")),
        binding(("reader", "value"), ("select", "input")),
        binding(("select", "value"), ("encode", "input")),
        binding(("encode", "value"), ("effect", "input"))])
    return refs, code, reader, library


def count_loads(monkeypatch, code):
    leaf = load_leaf({**code, "entrypoint": "execute_load"}, Path(view_state.__file__).read_bytes())
    store = leaf.__globals__["ViewStateStore"]
    original = store.load
    calls = []

    def load(instance):
        calls.append(str(instance.path))
        return original(instance)

    monkeypatch.setattr(store, "load", load)
    return calls, store


@pytest.mark.parametrize("removed", [False, True], ids=["changed", "deleted"])
def test_compose_retain_host_save_reopen_and_replay(tmp_path, monkeypatch, removed):
    native = tmp_path / "native"
    native.mkdir()
    path = native / "présentation-東京.json"
    path.write_bytes(NATIVE)
    sink = tmp_path / "effect.txt"
    sink.write_bytes(b"sentinel\n")
    # The uncreated intermediate folder proves lexical normalization, not resolve.
    selected = str(native / "uncreated" / ".." / path.name)
    expected = tagged({"path": str(path), "revision": "a" * 32, "state": STATE})
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        # Count genuine native loads even during publication and placement.
        capture = runtime.sources.retain(Path(view_state.__file__).read_bytes())
        preliminary = {"source": capture, "sha256": hashlib.sha256(Path(view_state.__file__).read_bytes()).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute_load"}
        calls, _ = count_loads(monkeypatch, preliminary)
        refs, code, reader, library = graph(runtime, sink, {"path": selected})
        assert calls == []
        assert records(runtime) == {}
        consumer_calls = []
        for operation in ("select", "encode_json"):
            entrypoint = "execute_" + operation
            consumer = load_leaf({**library, "entrypoint": entrypoint}, Path(node_library.__file__).read_bytes())

            def execute(context, inputs, delegated=consumer, name=operation):
                consumer_calls.append(name)
                return delegated(context, inputs)

            monkeypatch.setitem(consumer.__globals__, entrypoint, execute)
        before, files = rows(runtime), inventory(native)
        request_definition = runtime.inspect(refs["request"])["body"]["definition"]
        sources = [{"kind": "state", "ref": refs["request"], "revision": "s0"},
                   {"kind": "definition", **request_definition}]
        reader_sources = sources + [{"kind": "definition", **reader}]
        select_definition = runtime.inspect(refs["select"])["body"]["definition"]
        encode_definition = runtime.inspect(refs["encode"])["body"]["definition"]
        for _ in range(2):
            result = runtime.evaluate({"node": refs["reader"], "port": "value"})
            assert result == {"value": expected, "sources": reader_sources}
            result["value"]["value"]["state"]["tabs"].clear()
            assert runtime.evaluate({"node": refs["select"], "port": "value"}) == {
                "value": tagged("files-é"), "sources": reader_sources + [
                    {"kind": "definition", **select_definition}]}
            assert runtime.evaluate({"node": refs["encode"], "port": "value"}) == {
                "value": {"kind": "text", "value": '"files-é"'},
                "sources": reader_sources + [{"kind": "definition", **select_definition},
                                             {"kind": "definition", **encode_definition}]}
        assert len(calls) == 6
        assert consumer_calls == ["select", "select", "encode_json"] * 2
        consumer_calls.clear()
        assert rows(runtime) == before
        assert inventory(native) == files
        assert sink.read_bytes() == b"sentinel\n"
        original_command = submission(runtime, refs["reader"], "original")
        receipt = runtime.invoke(original_command)
        assert receipt["disposition"] == "accepted"
        assert len(calls) == 7
        assert consumer_calls == []
        original = saved(runtime, receipt)
        assert original == {"value": expected, "sources": reader_sources}
        evidence = records(runtime)["original"]
        assert evidence["status"] == "succeeded"
        assert evidence["inputs"] == {"request": {"value": tagged({"path": selected}), "sources": sources}}
        assert evidence["outputs"] == {"value": original}
        assert evidence["definition"] == reader
        assert set(records(runtime)) == {"original"}
        for pin in (code, library):
            assert runtime.read({"kind": "capture", "capture": pin["source"]})["value"]["value"].encode() == (
                ROOT / "src/plaina" / ("view_state.py" if pin == code else "node_library.py")).read_bytes()
            with closing(sqlite3.connect(runtime.workspace.database)) as db:
                assert db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                    (pin["sha256"], pin["artifact_sha256"])).fetchone()[0] == runtime.read(
                        {"kind": "capture", "capture": pin["source"]})["value"]["value"].encode()
        # Explicit host save is a separate native write, outside the reader.
        after_capture = rows(runtime)
        changed = deepcopy(STATE)
        changed["tabs"] = ["new-tab"]
        changed["active_tab"] = None
        saved_host = view_state.ViewStateStore(path).save(changed, expected_revision="a" * 32)
        assert rows(runtime) == after_capture
        assert saved_host.revision != "a" * 32
        assert len(calls) == 7  # Installed host class differs from the retained class.
        native_saved = json.loads(path.read_bytes())
        assert native_saved["state"] == changed
        assert native_saved["revision"] == saved_host.revision
        assert rows(runtime) != before  # Only the explicit reader occurrence changed SQL.
        after_save, files = rows(runtime), inventory(native)
        fresh = tagged({"path": str(path), "revision": saved_host.revision, "state": changed})
        assert runtime.evaluate({"node": refs["reader"], "port": "value"})["value"] == fresh
        assert rows(runtime) == after_save
        second = submit(runtime, refs["reader"], "new-observation")
        assert saved(runtime, second)["value"] == fresh
        assert saved(runtime, receipt) == original
        assert records(runtime)["original"] == evidence
        assert consumer_calls == []
        assert inventory(native) == files
        if removed:
            path.unlink()
        else:
            path.write_bytes(b"corrupt private-marker")
        calls.clear()
    with open_workspace(workspace) as runtime:
        before = rows(runtime)
        files = inventory(native)
        assert saved(runtime, receipt) == original
        assert records(runtime)["original"] == evidence
        assert runtime.inspect(reader["ref"])["body"]["implementation"]["code"] == {
            **code, "entrypoint": "execute_load"}
        assert runtime.read({"kind": "capture", "capture": code["source"]})["value"]["value"].encode() == (
            ROOT / "src/plaina/view_state.py").read_bytes()
        assert runtime.invoke(original_command) == receipt
        conflict = deepcopy(original_command)
        conflict["args"]["inputs"] = {"request": tagged({"path": str(path)})}
        assert runtime.invoke(conflict)["error"]["code"] == "command_conflict"
        assert calls == []
        assert consumer_calls == []
        assert rows(runtime) == before
        assert inventory(native) == files
        assert sink.read_bytes() == b"sentinel\n"


def test_request_edits_empty_absent_and_literal_ids_have_no_effects(tmp_path, monkeypatch):
    native = tmp_path / "native"
    native.mkdir()
    path = native / "empty-é.json"
    empty = {"tabs": [], "active_tab": None, "selected_node": None,
             "viewport": {"x": -0.0, "y": 0.0, "zoom": 1.0}, "panels": {"inspector": False}}
    document = {"format": "plaina.view-state", "version": 1, "revision": "b" * 32, "state": empty}
    path.write_text(json.dumps(document), encoding="utf-8")
    sink = tmp_path / "effect.txt"
    sink.write_bytes(b"sentinel\n")
    with open_workspace(tmp_path / "workspace") as runtime:
        refs, code, _, _ = graph(runtime, sink, {"path": str(path)})
        calls, _ = count_loads(monkeypatch, code)
        absent = native / "no-parent" / "view.json"
        for chosen, revision, state in [(path, "b" * 32, empty), (absent, None, DEFAULTS)]:
            change(runtime, refs["request"], {"path": str(chosen)})
            before, files = rows(runtime), inventory(native)
            for _ in range(2):
                result = runtime.evaluate({"node": refs["reader"], "port": "value"})
                assert result["value"] == tagged({"path": str(chosen), "revision": revision, "state": state})
                viewport = result["value"]["value"]["state"]["viewport"]
                assert type(viewport["y"]) is (float if chosen == path else int)
                assert math.copysign(1, viewport["y"]) == 1
                assert type(viewport["x"]) is (float if chosen == path else int)
                assert math.copysign(1, viewport["x"]) == (-1 if chosen == path else 1)
                assert type(viewport["zoom"]) is (float if chosen == path else int)
            assert rows(runtime) == before
            assert inventory(native) == files
            assert records(runtime) == {}
        assert not absent.parent.exists()
        document["state"] = {**empty, "tabs": ["$ref:missing/source", "capture:absent"],
            "active_tab": None, "selected_node": "execution:not-real"}
        path.write_text(json.dumps(document), encoding="utf-8")
        change(runtime, refs["request"], {"path": str(path)})
        before, files = rows(runtime), inventory(native)
        result = runtime.evaluate({"node": refs["reader"], "port": "value"})
        assert result["value"] == tagged({"path": str(path), "revision": "b" * 32, "state": document["state"]})
        assert rows(runtime) == before
        assert inventory(native) == files
        assert len(calls) == 5
        assert records(runtime) == {}
        assert sink.read_bytes() == b"sentinel\n"


@pytest.mark.parametrize("case", ["missing", "text", "array", "extra-tag", "missing-value"])
def test_wrong_input_refused_before_admission_then_corrected(tmp_path, monkeypatch, case):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        code = retained(runtime, root, view_state)
        reader = put(runtime, view_state.view_state_definition(code))
        ref = edit(runtime, root, [add("reader", reader)])["refs"]["reader"]
        calls, _ = count_loads(monkeypatch, code)
        values = {"text": {"kind": "text", "value": "private-marker"}, "array": tagged([]),
            "extra-tag": {**tagged({}), "extra": "private-marker"}, "missing-value": {"kind": "json"}}
        inputs = {} if case == "missing" else {"request": values[case]}
        receipt = runtime.invoke(submission(runtime, ref, "refused", inputs))
        assert receipt["disposition"] == "rejected"
        assert receipt["refs"] == {}
        assert receipt["error"]["code"] in {"missing_port", "invalid_command"}
        assert "private-marker" not in json.dumps(receipt)
        assert calls == []
        assert records(runtime) == {}
        path = tmp_path / "absent" / "view.json"
        success = submit(runtime, ref, "corrected", {"request": tagged({"path": str(path)})})
        assert saved(runtime, success)["value"] == tagged({"path": str(path), "revision": None, "state": DEFAULTS})
        assert calls == [str(path)]


@pytest.mark.parametrize("case,category,loads", [
    ("missing-path", "invalid_selection", 0), ("extra-field", "invalid_selection", 0),
    ("relative", "invalid_selection", 0), ("empty", "invalid_selection", 0),
    ("nul", "invalid_selection", 0), ("wrong-type", "invalid_selection", 0),
    ("long-path", "size_limit", 0), ("request-bytes", "size_limit", 0),
    ("request-depth", "size_limit", 0), ("request-values", "size_limit", 0),
    ("corrupt", "invalid_state", 1), ("unsupported", "invalid_version", 1),
    ("file-bytes", "invalid_state", 1), ("file-depth", "invalid_state", 1),
    ("file-values", "invalid_state", 1), ("output", "size_limit", 1),
    ("nonregular", "conflict" if os.name == "nt" else "invalid_state", 1),
    ("access-denied", "conflict", 1),
])
def test_accepted_failure_is_visible_and_explicitly_recoverable(tmp_path, monkeypatch, case, category, loads):
    path = tmp_path / "private-marker.json"
    path.write_bytes(NATIVE)
    request = {"path": str(path)}
    malformed = {"missing-path": {}, "extra-field": {**request, "private-marker": True},
        "relative": {"path": "private-marker"}, "empty": {"path": ""},
        "nul": {"path": str(path) + "\0"}, "wrong-type": {"path": False},
        "long-path": {"path": str(tmp_path / ("x" * 4096))},
        "request-bytes": {**request, "private-marker": "x" * 65536},
        "request-values": {**request, "private-marker": [None] * 16384}}
    nested = []
    for _ in range(17):
        nested = [nested]
    malformed["request-depth"] = {**request, "private-marker": nested}
    request = malformed.get(case, request)
    if case == "corrupt":
        path.write_bytes(b"private-marker")
    elif case == "unsupported":
        path.write_bytes(NATIVE.replace(b'"version":1', b'"version":99'))
    elif case == "file-bytes":
        path.write_bytes(NATIVE + b" " * 65536)
    elif case == "file-depth":
        path.write_text("[" * 9 + "0" + "]" * 9, encoding="utf-8")
    elif case == "file-values":
        path.write_text("[" + ",".join(["0"] * 4096) + "]", encoding="utf-8")
    elif case == "output":
        # Native file fits its own budget, but the complete adapter result grows
        # by replacing the short format/version with this absolute selected path.
        value = json.loads(NATIVE)
        value["state"]["tabs"] = [f"{i:03d}" + "x" * 249 for i in range(256)]
        value["state"]["active_tab"] = None
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        # Fill a selected node ID to bring the native document near its bound.
        value["state"]["selected_node"] = "n" * (65536 - len(payload) + len("node-text"))
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        assert len(payload) == 65536
        assert len(value["state"]["selected_node"].encode()) <= 256
        path.write_bytes(payload)
    elif case == "nonregular":
        path.unlink()
        if os.name == "posix":
            os.mkfifo(path)
        else:
            path.mkdir()
    sink = tmp_path / "effect.txt"
    sink.write_bytes(b"sentinel\n")
    with open_workspace(tmp_path / "workspace") as runtime:
        refs, code, _, _ = graph(runtime, sink, request)
        calls, retained_store = count_loads(monkeypatch, code)
        original_load = retained_store.load
        if case == "access-denied":
            def denied(instance):
                # Fault only the native open; the real load and file validator
                # remain active. Native directory refusal is exercised separately.
                import builtins
                delegated = builtins.open

                def open_file(selected, *args, **kwargs):
                    if Path(selected) == path:
                        raise PermissionError("private-marker native diagnostic", str(path))
                    return delegated(selected, *args, **kwargs)

                with monkeypatch.context() as fault:
                    fault.setattr(builtins, "open", open_file)
                    return original_load(instance)
            monkeypatch.setattr(retained_store, "load", denied)
        native_before = path.stat()
        payload_before = path.read_bytes() if path.is_file() and case != "nonregular" else None
        failed_receipt = submit(runtime, refs["reader"], "failed")
        failed = records(runtime)["failed"]
        assert failed["status"] == "failed"
        assert failed["outputs"] is None
        assert failed["error"]["code"] == category
        assert "private-marker" not in json.dumps(failed["error"])
        assert failed["inputs"]["request"]["value"] == tagged(request)
        assert len(calls) == loads
        assert saved(runtime, failed_receipt)["error"]["code"] == "execution_unsuccessful"
        assert set(records(runtime)) == {"failed"}
        assert not path.with_name(path.name + ".lock").exists()
        assert list(tmp_path.glob(".view-state-*.tmp")) == []
        assert path.stat().st_ino == native_before.st_ino
        if payload_before is not None:
            assert path.read_bytes() == payload_before
        assert sink.read_bytes() == b"sentinel\n"
        # Correct the scratch file/request deliberately, keeping failure evidence.
        if case == "nonregular":
            if os.name == "posix":
                assert stat.S_ISFIFO(path.stat().st_mode)
                path.unlink()
            else:
                path.rmdir()
        path.write_bytes(NATIVE)
        monkeypatch.setattr(retained_store, "load", original_load)
        change(runtime, refs["request"], {"path": str(path)})
        recovered = submit(runtime, refs["reader"], "recovered")
        assert saved(runtime, recovered)["value"] == tagged({"path": str(path), "revision": "a" * 32, "state": STATE})
        assert records(runtime)["failed"] == failed
        assert set(records(runtime)) == {"failed", "recovered"}
        assert sink.read_bytes() == b"sentinel\n"


@pytest.mark.parametrize("case,category", [
    ("unicode", "invalid_utf8"), ("subclass", "invalid_selection"),
    ("tuple", "invalid_selection"), ("nonfinite", "invalid_selection"),
])
def test_strict_selector_validation_precedes_native_access(tmp_path, monkeypatch, case, category):
    class String(str):
        pass

    values = {"unicode": str(tmp_path) + "\ud800", "subclass": String(str(tmp_path)),
              "tuple": (str(tmp_path),), "nonfinite": float("nan")}
    calls = []
    delegated = view_state.ViewStateStore.load

    def load(store):
        calls.append(True)
        return delegated(store)

    monkeypatch.setattr(view_state.ViewStateStore, "load", load)
    with pytest.raises(ApiError) as error:
        view_state.execute_load(None, {"request": {"value": tagged({"path": values[case]}), "sources": []}})
    assert error.value.error["code"] == category
    assert calls == []


def test_real_native_access_refusal_keeps_failed_evidence(tmp_path, monkeypatch):
    path = tmp_path / "saved.json"
    path.write_bytes(NATIVE)
    sink = tmp_path / "effect.txt"
    sink.write_bytes(b"sentinel\n")
    with open_workspace(tmp_path / "workspace") as runtime:
        refs, code, _, _ = graph(runtime, sink, {"path": str(path)})
        calls, _ = count_loads(monkeypatch, code)
        if os.name == "nt":
            # A real Windows handle with no sharing denies the genuine CRT open.
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            create = kernel.CreateFileW
            create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                               wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
            create.restype = wintypes.HANDLE
            close = kernel.CloseHandle
            close.argtypes = [wintypes.HANDLE]
            close.restype = wintypes.BOOL
            handle = create(str(path), 0x80000000, 0, None, 3, 0x80, None)
            assert handle != ctypes.c_void_p(-1).value, ctypes.get_last_error()
            try:
                receipt = submit(runtime, refs["reader"], "native-refused")
            finally:
                assert close(handle), ctypes.get_last_error()
        else:
            if os.geteuid() == 0:
                pytest.skip("Regular-file permission refusal requires a non-root POSIX user")
            mode = stat.S_IMODE(path.stat().st_mode)
            path.chmod(0)
            try:
                receipt = submit(runtime, refs["reader"], "native-refused")
            finally:
                path.chmod(mode)
        failed = records(runtime)["native-refused"]
        assert failed["status"] == "failed"
        assert failed["outputs"] is None
        assert failed["error"] == {"code": "conflict", "message": "Saved presentation unavailable",
                                   "refs": [], "evidence": []}
        assert failed["inputs"]["request"]["value"] == tagged({"path": str(path)})
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        assert calls == [str(path)]
        assert path.read_bytes() == NATIVE
        assert not path.with_name(path.name + ".lock").exists()
        assert list(tmp_path.glob(".view-state-*.tmp")) == []
        recovered = submit(runtime, refs["reader"], "native-recovered")
        assert saved(runtime, recovered)["value"] == tagged({"path": str(path), "revision": "a" * 32, "state": STATE})
        assert records(runtime)["native-refused"] == failed
        assert set(records(runtime)) == {"native-refused", "native-recovered"}
        assert sink.read_bytes() == b"sentinel\n"


def test_definition_dataclass_and_results_keep_detached_contracts(tmp_path, monkeypatch):
    code = {"source": {"workspace": "w", "object": "source"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "original"}
    original = deepcopy(code)
    first, second = view_state.view_state_definition(code), view_state.view_state_definition(code)
    assert first["ports"] == [port("run", "in", action=True),
        port("request", "in", schema=OBJECT), port("value", schema=node_library.node_definition(code, "select")["ports"][-1]["type"])]
    assert first["state"] == EMPTY_STATE
    assert first["defaults"] == {}
    assert first["execution"] == {"behavior": "read", "effects": ["local_read"]}
    assert first["implementation"]["code"] == {**code, "entrypoint": "execute_load"}
    first["implementation"]["code"]["source"]["object"] = "changed"
    first["ports"][1]["type"]["properties"]["value"]["type"] = "array"
    assert second == view_state.view_state_definition(code)
    assert code == original
    assert is_dataclass(view_state.ViewSnapshot)
    assert [field.name for field in fields(view_state.ViewSnapshot)] == ["revision", "state"]
    path = tmp_path / "absent" / "view.json"
    inputs = {"request": {"value": tagged({"path": str(path)}), "sources": []}}
    before = deepcopy(inputs)
    snapshots = []
    delegated = view_state.ViewStateStore.load

    def load(store):
        snapshot = delegated(store)
        snapshots.append(snapshot)
        return snapshot

    monkeypatch.setattr(view_state.ViewStateStore, "load", load)
    result = view_state.execute_load(None, inputs)
    result["value"]["value"]["state"]["tabs"].append("local-edit")
    assert snapshots[-1].state == DEFAULTS
    assert inputs == before
    assert view_state.execute_load(None, inputs)["value"] == tagged({"path": str(path), "revision": None, "state": DEFAULTS})
    assert not path.parent.exists()
