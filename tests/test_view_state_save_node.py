"""Explicit publication through retained leaves, native files and real recovery."""

from copy import deepcopy
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from plaina import json_update, node_library, view_state
from plaina.api import DispatchRefused
from plaina.definitions import load_leaf
from plaina.runtime import open_workspace
from test_runtime import (EMPTY_STATE, add, binding, edit, page, put, saved, submit)
from test_view_state_node import (OBJECT, ROOT, inventory, records, retained, rows,
                                  run_process, submission, tagged)


STATE = {"tabs": ["notes-東京", "files-é"], "active_tab": "files-é",
         "selected_node": "literal/node/東京", "viewport": {"x": 0, "y": -0.0, "zoom": 1},
         "panels": {"inspector": False}}


def child_environment(pythonpath):
    # Offline probes need Python/Windows basics, never provider credentials.
    allowed = {"systemroot", "windir", "path", "temp", "tmp", "comspec",
               "pathext", "localappdata", "appdata", "userprofile"}
    return {**{key: value for key, value in os.environ.items() if key.lower() in allowed},
            "PYTHONPATH": pythonpath, "PYTHONDONTWRITEBYTECODE": "1"}


def native(path, revision="a" * 32, state=None):
    path.write_text(json.dumps({"format": "plaina.view-state", "version": 1,
        "revision": revision, "state": STATE if state is None else state},
        ensure_ascii=False), encoding="utf-8")


def proposal(path, revision=None, state=None):
    return {"path": str(path), "expected_revision": revision,
            "state": deepcopy(STATE if state is None else state)}


def inputs(request):
    return {"request": {"value": tagged(request), "sources": []}}


def writer(runtime, path, request=None):
    root = page(runtime)
    code = retained(runtime, root, view_state)
    definition = put(runtime, view_state.save_definition(code))
    refs = edit(runtime, root, [add("save", definition,
        {"request": tagged(proposal(path) if request is None else request)})])["refs"]
    return refs["save"], code


def saving(monkeypatch, code):
    leaf = load_leaf({**code, "entrypoint": "execute_save"}, Path(view_state.__file__).read_bytes())
    store = leaf.__globals__["ViewStateStore"]
    original, calls = store.save, []

    def save(instance, state, *, expected_revision):
        calls.append((str(instance.path), deepcopy(state), expected_revision))
        return original(instance, state, expected_revision=expected_revision)

    monkeypatch.setattr(store, "save", save)
    return calls, leaf, store


def assert_refusal(runtime, receipt, request, code):
    record = next(item for item in records(runtime).values()
                  if item["command_id"] == receipt["command_id"])
    assert record["status"] == "failed"
    assert record["dispatch"] == "not_dispatched"
    assert record["outputs"] is None
    assert record["inputs"]["request"]["value"] == tagged(request)
    assert record["error"] == {"code": code, "message": "Presentation publication refused",
                               "refs": [], "evidence": []}
    assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
    return record


def composed(runtime, path):
    """Reader -> Select/Update -> Object -> Merge -> explicit Save."""
    root = page(runtime)
    code = retained(runtime, root, view_state)
    library = retained(runtime, root, node_library)
    update = retained(runtime, root, json_update)
    definitions = {"reader": put(runtime, view_state.view_state_definition(code)),
                   "save": put(runtime, view_state.save_definition(code)),
                   "update": put(runtime, json_update.update_definition(update))}
    definitions["select"] = put(runtime, node_library.node_definition(library, "select"))
    definitions["object"] = put(runtime, node_library.node_definition(library, "object"))
    merged = node_library.node_definition(library, "merge")
    # Merge really constructs an object. Author its output with that narrower
    # schema to satisfy Runtime's conservative identical-schema wiring contract.
    merged["ports"][-1]["type"] = deepcopy(OBJECT)
    definitions["merge"] = put(runtime, merged)
    changes = [add("reader", definitions["reader"], {"request": tagged({"path": str(path)})}),
               add("save", definitions["save"]),
               add("update", definitions["update"], {
                   "path": tagged(["viewport", "x"]), "replacement": tagged(125.5)}),
               add("merge", definitions["merge"])]
    for field, name in (("path", "path"), ("revision", "expected_revision"), ("state", "state")):
        changes.extend([add("select_" + field, definitions["select"], {"path": tagged([field])}),
                        add("object_" + field, definitions["object"], {
                            "key": {"kind": "text", "value": name}})])
    refs = edit(runtime, root, changes)["refs"]
    wires = []
    for order, field in enumerate(("path", "revision", "state")):
        wires.append(binding(("reader", "value"), ("select_" + field, "input")))
        if field == "state":
            wires.extend([binding(("select_state", "value"), ("update", "input")),
                          binding(("update", "value"), ("object_state", "input"))])
        else:
            wires.append(binding(("select_" + field, "value"), ("object_" + field, "input")))
        wires.append(binding(("object_" + field, "value"), ("merge", "items"), order=order))
    wires.append(binding(("merge", "value"), ("save", "request")))
    edit(runtime, root, wires)
    return refs, code, (library, update)


def composed_workflow(tmp_path, monkeypatch):
    native_dir = tmp_path / "native"
    native_dir.mkdir()
    path = native_dir / "presentation-東京.json"
    native(path)
    workspace = tmp_path / "workspace"
    expected = deepcopy(STATE)
    expected["viewport"]["x"] = 125.5
    with open_workspace(workspace) as runtime:
        data = Path(view_state.__file__).read_bytes()
        preliminary = {"source": runtime.sources.retain(data), "sha256": hashlib.sha256(data).hexdigest(),
                       "artifact_sha256": runtime.describe()["artifact_sha256"]}
        calls, _, _ = saving(monkeypatch, preliminary)
        refs, code, transforms = composed(runtime, path)
        assert calls == []  # Declaration, publication, placement and wiring.
        before, files = rows(runtime), inventory(native_dir)
        assert runtime.evaluate({"node": refs["save"], "port": "value"})["error"]["code"] == "activation_required"
        assert calls == []
        assert rows(runtime) == before
        assert inventory(native_dir) == files
        request = proposal(path, "a" * 32, expected)
        command = submission(runtime, refs["save"], "composed-save")
        receipt = runtime.invoke(command)
        assert receipt["error"] is None
        assert calls == [(str(path), expected, "a" * 32)]
        output = saved(runtime, receipt)
        payload = output["value"]["value"]
        assert set(payload) == {"path", "revision", "state"}
        assert payload["path"] == str(path)
        assert payload["state"] == expected
        assert payload["revision"] != "a" * 32
        readback = json.loads(path.read_bytes())
        assert readback == {"format": "plaina.view-state", "version": 1,
                            "revision": payload["revision"], "state": expected}
        assert readback["state"]["tabs"] == ["notes-東京", "files-é"]
        assert readback["state"]["panels"]["inspector"] is False
        assert type(readback["state"]["viewport"]["y"]) is float
        assert math.copysign(1, readback["state"]["viewport"]["y"]) == -1
        evidence = records(runtime)["composed-save"]
        assert evidence["inputs"]["request"]["value"] == tagged(request)
        assert evidence["outputs"]["value"] == output
        assert evidence["status"] == "succeeded" and evidence["dispatch"] == "observed"
        closure = runtime.inspect(evidence["closure"])["body"]
        for ref in refs.values():
            captured = closure["nodes"][ref["object"]]
            current = runtime.inspect(ref)["body"]
            assert captured["instance"] == {key: current[key] for key in captured["instance"]}
            assert captured["definition"] == runtime.inspect(current["definition"]["ref"])["body"]
        for pin in (code, *transforms):
            capture = runtime.read({"kind": "capture", "capture": pin["source"]})
            assert hashlib.sha256(capture["value"]["value"].encode()).hexdigest() == pin["sha256"]
        assert runtime.invoke(command) == receipt
        assert len(calls) == 1
        # An external edit cannot rewrite retained evidence or permit stale save.
        native(path, "b" * 32)
        original_bytes = path.read_bytes()
        stale = submit(runtime, refs["save"], "stale", {"request": tagged(request)})
        assert_refusal(runtime, stale, request, "conflict")
        assert path.read_bytes() == original_bytes
    with open_workspace(workspace) as runtime:
        count = len(calls)
        assert saved(runtime, receipt) == output
        assert records(runtime)["composed-save"] == evidence
        assert runtime.inspect(evidence["closure"])["body"] == closure
        assert runtime.invoke(command) == receipt
        assert len(calls) == count
        # Explicit reload/reconciliation followed by a new composed occurrence.
        observed = runtime.evaluate({"node": refs["reader"], "port": "value"})
        assert observed["value"]["value"]["revision"] == "b" * 32
        corrected = submit(runtime, refs["save"], "reconciled")
        assert saved(runtime, corrected)["value"]["value"]["state"] == expected
        assert len(calls) == count + 1
        assert saved(runtime, receipt) == output


def test_composed_native_save_retains_request_topology_output_and_replays(tmp_path, monkeypatch):
    composed_workflow(tmp_path, monkeypatch)


def test_definition_edit_evaluation_and_reopen_never_save(tmp_path, monkeypatch):
    path = tmp_path / "absent" / "view.json"
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        node, code = writer(runtime, path)
        original = deepcopy(code)
        body = view_state.save_definition(code)
        assert body["state"] == EMPTY_STATE and body["defaults"] == {}
        assert body["execution"] == {"behavior": "explicit", "effects": ["local_read", "local_commit"]}
        assert body["ports"] == view_state.view_state_definition(code)["ports"]
        assert body["implementation"]["code"]["entrypoint"] == "execute_save"
        body["ports"][1]["type"].clear()
        body["implementation"]["code"]["source"].clear()
        assert code == original
        assert view_state.save_definition(code)["ports"][1]["type"] == OBJECT
        calls, _, _ = saving(monkeypatch, code)
        owner = runtime.inspect(node)["body"]["owner"]
        edited = proposal(path)
        edited["state"]["selected_node"] = "unsent-edit-東京"
        for request in (edited, proposal(path)):
            edit(runtime, owner, [{"kind": "settings", "child": "save",
                "settings": {"request": tagged(request)}}])
            assert calls == [] and not path.parent.exists()
        for _ in range(2):
            before = rows(runtime)
            assert runtime.evaluate({"node": node, "port": "value"})["error"]["code"] == "activation_required"
            assert rows(runtime) == before
        # No binding/default: malformed tags are rejected before execution.
        rejected = runtime.invoke(submission(runtime, node, "bad-tag", {"request": {"kind": "text", "value": "draft"}}))
        assert rejected["disposition"] == "rejected"
        assert records(runtime) == {}
        assert calls == [] and not path.parent.exists()
    with open_workspace(workspace) as runtime:
        assert calls == [] and not path.parent.exists()
        created = submit(runtime, node, "create")
        payload = saved(runtime, created)["value"]["value"]
        assert json.loads(path.read_bytes()) == {"format": "plaina.view-state", "version": 1,
            "revision": payload["revision"], "state": STATE}
        assert calls == [(str(path), STATE, None)]
        before = path.read_bytes()
        conflict = submit(runtime, node, "create-again")
        assert_refusal(runtime, conflict, proposal(path), "conflict")
        assert path.read_bytes() == before


def test_runtime_validation_retains_unsent_proposal_and_allows_corrected_command(tmp_path, monkeypatch):
    path = tmp_path / "view.json"
    native(path)
    before = path.read_bytes()
    invalid = proposal(path, "a" * 32)
    invalid["state"]["panels"]["private-marker"] = "not a boolean"
    with open_workspace(tmp_path / "workspace") as runtime:
        node, code = writer(runtime, path, invalid)
        calls, _, _ = saving(monkeypatch, code)
        receipt = submit(runtime, node, "invalid-proposal")
        failure = records(runtime)["invalid-proposal"]
        assert failure["status"] == "failed" and failure["dispatch"] == "not_dispatched"
        assert failure["outputs"] is None
        assert failure["error"] == {"code": "invalid_state", "message": "Presentation proposal rejected",
                                    "refs": [], "evidence": []}
        assert failure["inputs"]["request"]["value"] == tagged(invalid)
        assert runtime.inspect(node)["body"]["settings"]["request"] == tagged(invalid)
        assert calls == [] and path.read_bytes() == before
        assert not path.with_name(path.name + ".lock").exists()
        assert not list(tmp_path.glob(".view-state-*.tmp"))
        corrected = submit(runtime, node, "corrected-proposal", {"request": tagged(proposal(path, "a" * 32))})
        assert saved(runtime, corrected)["value"]["value"]["state"] == STATE
        assert len(calls) == 1
        assert records(runtime)["invalid-proposal"] == failure
        assert runtime.invoke(submission(runtime, node, "invalid-proposal")) == receipt


def test_complete_invalid_requests_refuse_before_any_native_access(tmp_path):
    path = tmp_path / "absent" / "view.json"
    later = proposal(path)
    later["state"]["panels"]["later"] = 0
    unicode = proposal(path)
    unicode["state"]["selected_node"] = "private-\ud800"
    deep = []
    for _ in range(17):
        deep = [deep]
    cases = [(later, "invalid_state"), (unicode, "invalid_utf8"),
             ({**proposal(path), "expected_revision": "A" * 32}, "invalid_selection"),
             ({**proposal(path), "expected_revision": False}, "invalid_selection"),
             ({key: value for key, value in proposal(path).items() if key != "expected_revision"}, "invalid_selection"),
             ({**proposal(path), "path": "relative/private"}, "invalid_selection"),
             ({**proposal(path), "path": str(path) + "\ud800"}, "invalid_utf8"),
             ({**proposal(path), "path": str(path) + "x" * 4096}, "size_limit"),
             ({**proposal(path), "path": str(path) + "\0"}, "invalid_selection"),
             ({**proposal(path), "state": {"later": "x" * 65536}}, "size_limit"),
             ({**proposal(path), "state": {"later": deep}}, "size_limit"),
             ({**proposal(path), "state": {"later": [0] * 16384}}, "size_limit"),
             ({**proposal(path), "extra": None}, "invalid_selection")]
    for request, code in cases:
        original = deepcopy(request)
        with pytest.raises(DispatchRefused) as caught:
            view_state.execute_save(None, inputs(request))
        assert caught.value.error == {"code": code, "message": "Presentation proposal rejected",
                                       "refs": [], "evidence": []}
        assert request == original
        assert not path.parent.exists()


def test_combined_request_budget_prevents_native_publication(tmp_path):
    # Individually valid IDs and schema can exceed the native envelope budget.
    large = deepcopy(STATE)
    large["tabs"] = [str(i).zfill(3) + "x" * 253 for i in range(256)]
    large["active_tab"] = None
    path = tmp_path / "absent" / "view.json"
    with pytest.raises(DispatchRefused) as caught:
        view_state.execute_save(None, inputs(proposal(path, state=large)))
    assert caught.value.error["code"] == "size_limit"  # Combined request exceeds 64 KiB.
    large["tabs"] = large["tabs"][:248]
    # Native envelope remains subject to its existing store budget as well.
    large["selected_node"] = "n" * 256
    large["panels"] = {str(i).zfill(2) + "p" * 254: False for i in range(5)}
    envelope = {"format": "plaina.view-state", "version": 1, "revision": "0" * 32, "state": large}
    assert len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()) > 65536
    with pytest.raises(DispatchRefused):
        view_state.execute_save(None, inputs(proposal(path, state=large)))
    assert not path.parent.exists()


def test_competing_writer_busy_corrupt_and_incompatible_refusals(tmp_path, monkeypatch):
    path = tmp_path / "view.json"
    native(path)
    request = proposal(path, "a" * 32)
    with open_workspace(tmp_path / "workspace") as runtime:
        node, code = writer(runtime, path, request)
        calls, leaf, store = saving(monkeypatch, code)
        # A real successful writer races after input capture, before delegated save.
        delegated = store.save

        def compete(instance, state, *, expected_revision):
            view_state.ViewStateStore(path).save(STATE, expected_revision="a" * 32)
            return delegated(instance, state, expected_revision=expected_revision)

        monkeypatch.setattr(store, "save", compete)
        receipt = submit(runtime, node, "competing")
        assert_refusal(runtime, receipt, request, "conflict")
        after_competitor = path.read_bytes()
        assert json.loads(after_competitor)["revision"] != "a" * 32
        monkeypatch.setattr(store, "save", delegated)
        # Hold the real OS lock through a different open description.
        with view_state._writer_lock(path.with_name(path.name + ".lock")):
            receipt = submit(runtime, node, "busy")
            assert_refusal(runtime, receipt, request, "conflict")
        assert path.read_bytes() == after_competitor
        for identity, data, code in [("corrupt", b"private malformed", "invalid_state"),
            ("incompatible", b'{"format":"private","version":99}', "invalid_version")]:
            path.write_bytes(data)
            receipt = submit(runtime, node, identity)
            assert_refusal(runtime, receipt, request, code)
            assert path.read_bytes() == data
            assert not list(tmp_path.glob(".view-state-*.tmp"))
        assert len(calls) == 4
        assert runtime.inspect(node)["body"]["settings"]["request"] == tagged(request)


@pytest.mark.parametrize("after_replace", [False, True], ids=["ordinary-before-replace", "exit-after-replace"])
def test_real_process_publication_window_and_explicit_reconciliation(tmp_path, after_replace):
    path = tmp_path / "view.json"
    native(path)
    before = path.read_bytes()
    workspace = tmp_path / "workspace"
    proposed = deepcopy(STATE)
    proposed["viewport"]["x"] = 125.5
    with open_workspace(workspace) as runtime:
        node, code = writer(runtime, path, proposal(path, "a" * 32, proposed))
        command = submission(runtime, node, "window")
    environment = child_environment(str(Path(view_state.__file__).resolve().parents[1]))
    process = subprocess.run([sys.executable, "-B", "-c", '''
import json, os, sys
from pathlib import Path
from plaina import view_state
from plaina.definitions import load_leaf
from plaina.runtime import open_workspace
workspace, raw_code, raw_command, after = sys.argv[1:]
code = json.loads(raw_code)
leaf = load_leaf({**code, 'entrypoint': 'execute_save'}, Path(view_state.__file__).read_bytes())
original = os.replace
def replace(source, target):
    if after == 'True':
        original(source, target)
        os._exit(73)
    raise OSError('private native failure')
os.replace = replace
with open_workspace(workspace) as runtime:
    receipt = runtime.invoke(json.loads(raw_command))
    assert receipt['error'] is None
''', str(workspace), json.dumps(code), json.dumps(command), str(after_replace)],
        env=environment, capture_output=True, text=True, encoding="utf-8", timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert process.returncode == (73 if after_replace else 0), process.stdout + process.stderr
    published = json.loads(path.read_bytes())
    assert published["format"] == "plaina.view-state" and published["version"] == 1
    if after_replace:
        assert published["state"] == proposed and published["revision"] != "a" * 32
    else:
        assert path.read_bytes() == before
    assert not list(tmp_path.glob(".view-state-*.tmp"))
    with open_workspace(workspace) as runtime:
        interrupted = records(runtime)["window"]
        assert interrupted["status"] == "interrupted"
        assert interrupted["dispatch"] == "unknown"
        assert interrupted["error"]["code"] == "dispatch_unknown"
        assert interrupted["outputs"] is None
        preserved = path.read_bytes()
        receipt = runtime.invoke(command)
        assert receipt["error"] is None
        assert path.read_bytes() == preserved
        assert records(runtime)["window"] == interrupted
        reader = put(runtime, view_state.view_state_definition(code))
        root = page(runtime)
        ref = edit(runtime, root, [add("reload", reader, {"request": tagged({"path": str(path)})})])["refs"]["reload"]
        observed = runtime.evaluate({"node": ref, "port": "value"})["value"]["value"]
        assert observed == {"path": str(path), "revision": published["revision"], "state": published["state"]}
        corrected = submit(runtime, node, "reconciled-window", {"request": tagged(
            proposal(path, observed["revision"], proposed))})
        assert saved(runtime, corrected)["value"]["value"]["state"] == proposed
        assert records(runtime)["window"] == interrupted


def test_isolated_installed_wheel_retained_save_and_composed_workflow(tmp_path):
    source, wheels, target = (tmp_path / name for name in ("source", "wheels", "target"))
    source.mkdir()
    for name in ("pyproject.toml", "README.md", "MANIFEST.in"):
        shutil.copy2(ROOT / name, source / name)
    shutil.copytree(ROOT / "src", source / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    run_process(["-m", "pip", "wheel", "--no-index", "--no-deps", "--no-build-isolation",
                 "--wheel-dir", str(wheels), str(source)], tmp_path)
    wheel, = wheels.glob("*.whl")
    run_process(["-m", "pip", "install", "--no-index", "--no-deps", "--no-compile",
                 "--target", str(target), str(wheel)], tmp_path)
    environment = child_environment(os.pathsep.join((str(target), str(ROOT / "tests"))))
    output = run_process(["-c", '''
import hashlib, json, sys
from pathlib import Path
import pytest
from plaina import view_state, node_library, json_update
from plaina.runtime import open_workspace
from plaina.definitions import load_leaf
from test_view_state_save_node import composed_workflow, proposal, inputs
target, root = map(Path, sys.argv[1:])
for module in (view_state, node_library, json_update):
    assert Path(module.__file__).is_relative_to(target)
    assert Path(module.__file__).read_bytes() == (root / 'src/plaina' / Path(module.__file__).name).read_bytes()
with open_workspace('probe') as runtime:
    artifact = runtime.describe()['artifact_sha256']
    data = Path(view_state.__file__).read_bytes()
    code = dict(source=runtime.sources.retain(data), sha256=hashlib.sha256(data).hexdigest(),
                artifact_sha256=artifact, entrypoint='execute_save')
    leaf = load_leaf(code, data)
    path = Path('direct.json').resolve()
    result = leaf(None, inputs(proposal(path)))['value']['value']
    native = json.loads(path.read_bytes())
    assert native == dict(format='plaina.view-state', version=1, revision=result['revision'], state=result['state'])
scenario = Path('composed').resolve()
scenario.mkdir()
with pytest.MonkeyPatch.context() as patches:
    composed_workflow(scenario, patches)
print(json.dumps({'artifact': artifact, 'source': code['sha256']}))
''', str(target), str(ROOT)], tmp_path, environment)
    assert json.loads(output) == {"artifact": hashlib.sha256(wheel.read_bytes()).hexdigest(),
        "source": hashlib.sha256((ROOT / "src/plaina/view_state.py").read_bytes()).hexdigest()}
