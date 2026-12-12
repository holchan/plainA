"""Real graph/FileStore/reopen boundaries with deterministic external fixtures."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from plaina.api import ApiError, detached
from plaina.run_history import RunHistory
from plaina.runtime import open_workspace


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/external_workflow.py"
spec = importlib.util.spec_from_file_location("external_workflow", EXAMPLE)
workflow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workflow)
MANIFEST = b'{"message":"alpha beta", "values":[2,3,7]}\n'


def setup(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_bytes(MANIFEST)
    return manifest, tmp_path / "workspace", tmp_path / "provider"


def calls(directory):
    path = directory / "calls.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def create(runtime, manifest, directory):
    return workflow.create_workflow(runtime, manifest, directory,
        artifact_sha256=runtime.describe()["artifact_sha256"] or "a" * 64,
        operations=workflow.provider_bindings(directory))


def execution_for(runtime, parent, target):
    page = RunHistory(runtime.workspace).page(parent=parent, target=target)
    assert len(page["records"]) == 1
    return runtime.inspect(page["records"][0]["ref"])


def outcome(evidence):
    result = detached(evidence["native"])
    result.update(status="succeeded", revision="native-2", outputs={
        "report": workflow.observation({"message": "alpha beta", "total": 12,
                                         "checks": ["parse", "sum", "retain"]})})
    return result


def test_graph_captures_exact_inputs_code_topology_and_retained_output(tmp_path):
    manifest, workspace, directory = setup(tmp_path)
    with open_workspace(workspace, capabilities=workflow.provider_bindings(directory)) as runtime:
        root = create(runtime, manifest, directory)
        original = runtime.inspect(root)
        nodes = original["body"]["children"]
        decoded = runtime.evaluate({"node": nodes["decode"], "port": "value"})
        assert decoded["value"] == {"kind": "json", "value": {
            "message": "alpha beta", "values": [2, 3, 7]}}
        assert calls(directory) == []
        manifest.write_bytes(b'{"message":"changed", "values":[999]}')
        receipt = workflow.play(runtime, root, "immediate-1")
        refs, evidence = workflow.retained(runtime, receipt)
        assert evidence["native"]["outputs"] == {"report": workflow.observation({
            "message": "alpha beta", "total": 12})}
        assert evidence["request"]["inputs"]["manifest"] == decoded
        assert evidence["request"]["expected_revision"] == "tool-1"
        assert evidence["request"]["provider_id"] == "fixture.immediate"
        assert evidence["request"]["operation_id"] == "sum"
        assert evidence["dispatch"] == "observed"
        assert evidence["native"]["status"] == "succeeded"
        assert calls(directory) == [evidence["request"]]
        external = execution_for(runtime, receipt["refs"]["execution"], nodes["external"])
        assert external["body"]["inputs"]["in.manifest"] == decoded
        assert external["ref"]["object"] == evidence["request"]["invocation_id"]
        closure_ref = external["body"]["closure"]
        closure = runtime.inspect(closure_ref)
        captured = closure["body"]["nodes"][root["object"]]
        assert captured["instance"]["definition"] == original["body"]["definition"]
        assert captured["definition"] == runtime.inspect(original["body"]["definition"]["ref"])["body"]
        assert captured["definition"]["implementation"]["bindings"] == [
            {"source": {"child": source, "port": source_port},
             "target": {"child": target, "port": port}, "order": 0, "read": read}
            for source, source_port, target, port, read in (
                ("capture", "value", "decode", "input", "current"),
                ("decode", "value", "external", "in.manifest", "current"),
                ("external", "evidence", "retain", "input", "result"))]
        assert captured["definition"]["implementation"]["actions"] == [
            {"edge": "invoke", "source": {"child": "$entry", "port": "run"},
             "target": {"child": "external", "port": "run"}, "gate": None},
            {"edge": "retain", "source": {"child": "external", "port": "$succeeded"},
             "target": {"child": "retain", "port": "run"}, "gate": None}]
        code = closure["body"]["nodes"][nodes["external"]["object"]]["definition"]["implementation"]["code"]
        external_source = Path(workflow.external_nodes.__file__).read_bytes()
        assert code["sha256"] == hashlib.sha256(external_source).hexdigest()
        assert runtime.read({"kind": "capture", "capture": code["source"]})["value"]["value"].encode() == external_source
        capture_setting = runtime.inspect(nodes["capture"])["body"]["settings"]["capture"]["value"]
        source = runtime.read({"kind": "capture", "capture": capture_setting})
        assert source["value"]["value"].encode() == MANIFEST
        assert any(item in decoded["sources"] for item in source["sources"] if item["kind"] == "capture")
        file_snapshot = runtime.inspect(refs["file"])
        assert file_snapshot["body"]["owned"] is True
        assert file_snapshot["body"]["immutable"] is True
        current = runtime.read({"kind": "file_current", "file": refs["file"]})
        assert json.loads(runtime.read({"kind": "capture",
            "capture": current["value"]["value"]})["value"]["value"]) == evidence
    manifest.unlink()
    with open_workspace(workspace, capabilities=workflow.provider_bindings(directory)) as runtime:
        assert create(runtime, manifest, directory) == root
        assert runtime.inspect(closure_ref)["body"] == closure["body"]
        assert runtime.inspect(closure_ref)["revision"] == closure["revision"]
        assert workflow.retained(runtime, receipt) == (refs, evidence)
        assert runtime.inspect(refs["file"])["body"] == file_snapshot["body"]
        assert calls(directory) == [evidence["request"]]


def test_replace_reopen_and_observe_without_reinvocation(tmp_path):
    manifest, workspace, directory = setup(tmp_path)
    with open_workspace(workspace, capabilities=workflow.provider_bindings(directory)) as runtime:
        root = create(runtime, manifest, directory)
        first = workflow.play(runtime, root, "immediate-1")
        first_refs, first_evidence = workflow.retained(runtime, first)
        first_execution = runtime.inspect(first["refs"]["execution"])
        first_closure = runtime.inspect(first_execution["body"]["closure"])
        workflow.configure(runtime, root, "choose-harness", provider="harness",
                           operations=workflow.provider_bindings(directory))
        assert len(calls(directory)) == 1
        second = workflow.play(runtime, root, "harness-1")
        unresolved_refs, unresolved = workflow.retained(runtime, second)
        assert unresolved["request"]["provider_id"] == "fixture.harness"
        assert unresolved["request"]["operation_id"] == "build-report"
        assert unresolved["request"]["expected_revision"] == "harness-1"
        assert unresolved["request"]["inputs"] == first_evidence["request"]["inputs"]
        assert unresolved["native"]["status"] == "accepted"
        assert unresolved["native"]["outputs"] is None
        assert unresolved["native"]["handle"]["job"]
        assert runtime.inspect(second["refs"]["execution"])["body"]["status"] == "succeeded"
        assert len(calls(directory)) == 2
    # New Runtime and new provider instances read real persisted files/SQLite.
    with open_workspace(workspace, capabilities=workflow.provider_bindings(directory)) as runtime:
        assert create(runtime, manifest, directory) == root
        assert workflow.retained(runtime, second) == (unresolved_refs, unresolved)
        assert len(calls(directory)) == 2
        workflow.configure(runtime, root, "readback-pending", provider="harness", prior=unresolved,
                           operations=workflow.provider_bindings(directory))
        pending = workflow.play(runtime, root, "inspect-pending")
        assert workflow.retained(runtime, pending)[1]["native"]["status"] == "accepted"
        wrong = outcome(unresolved)
        wrong["invocation_id"] = "another-occurrence"
        with pytest.raises(ApiError) as error:
            workflow.supply_outcome(directory, wrong)
        assert error.value.error["code"] == "invalid_result"
        assert workflow.select_provider("harness", directory).inspect(unresolved)["native"]["status"] == "accepted"
        expected = outcome(unresolved)
        workflow.supply_outcome(directory, expected)
        assert len(calls(directory)) == 2
        completed = workflow.play(runtime, root, "inspect-complete")
        completed_refs, completed_evidence = workflow.retained(runtime, completed)
        assert completed_evidence["request"] == unresolved["request"]
        assert completed_evidence["native"] == expected
        assert completed_refs != unresolved_refs
        assert workflow.retained(runtime, second) == (unresolved_refs, unresolved)
        assert workflow.retained(runtime, first) == (first_refs, first_evidence)
        assert runtime.inspect(first_execution["body"]["closure"])["body"] == first_closure["body"]
        assert len(calls(directory)) == 2
    with open_workspace(workspace, capabilities=workflow.provider_bindings(directory)) as runtime:
        assert workflow.retained(runtime, completed) == (completed_refs, completed_evidence)
        assert workflow.retained(runtime, second)[1]["native"]["status"] == "accepted"
        assert calls(directory) == [first_evidence["request"], unresolved["request"]]


def test_incompatible_wire_and_preconditions_fail_before_external_effects(tmp_path):
    manifest, workspace, directory = setup(tmp_path)
    with open_workspace(workspace, capabilities=workflow.provider_bindings(directory)) as runtime:
        root = create(runtime, manifest, directory)
        snapshot = runtime.inspect(root)
        binding = {"source": {"child": "decode", "port": "value"},
                   "target": {"child": "external", "port": "in.manifest"}, "order": 0, "read": "current"}
        incompatible = {**binding, "source": {"child": "capture", "port": "run"}}
        rejected = runtime.invoke({"id": "incompatible", "op": "graph.edit", "args": {
            "composition": root, "expected_revision": snapshot["body"]["graph_revision"],
            "edits": [{"kind": "disconnect", "binding": binding},
                      {"kind": "connect", "binding": incompatible}]}})
        assert rejected["error"]["code"] == "invalid_declaration"
        assert runtime.inspect(root)["body"] == snapshot["body"]
        node = snapshot["body"]["children"]["external"]
        settings = runtime.inspect(node)["body"]["settings"]
        settings["preconditions"] = {"kind": "json", "value": {"approved": False}}
        workflow.command(runtime, "deny", "graph.edit", {"composition": root,
            "expected_revision": snapshot["body"]["graph_revision"],
            "edits": [{"kind": "settings", "child": "external", "settings": settings}]})
        receipt = workflow.play(runtime, root, "refused-before-invoke")
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "failed"
        assert RunHistory(runtime.workspace).page(parent=receipt["refs"]["execution"],
            target=snapshot["body"]["children"]["retain"])["records"] == []
        assert calls(directory) == []


def test_reselect_pending_inspection_after_reopen_preserves_receipts(tmp_path):
    manifest, workspace, directory = setup(tmp_path)
    with open_workspace(workspace, capabilities=workflow.provider_bindings(directory)) as runtime:
        root = create(runtime, manifest, directory)
        workflow.configure(runtime, root, "choose-harness", provider="harness", directory=directory)
        accepted = workflow.play(runtime, root, "accept-job")
        accepted_refs, unresolved = workflow.retained(runtime, accepted)
        workflow.configure(runtime, root, "inspect-first", provider="harness",
                           prior=unresolved, directory=directory)
        pending = workflow.play(runtime, root, "pending-first")
        pending_refs, pending_evidence = workflow.retained(runtime, pending)
        accepted_execution = runtime.inspect(accepted["refs"]["execution"])
        assert pending_evidence["native"]["status"] == "accepted"
        assert calls(directory) == [unresolved["request"]]
    with open_workspace(workspace, capabilities=workflow.provider_bindings(directory)) as runtime:
        workflow.configure(runtime, root, "inspect-again", provider="harness",
                           prior=unresolved, directory=directory)
        assert calls(directory) == [unresolved["request"]]
        expected = outcome(unresolved)
        workflow.supply_outcome(directory, expected)
        completed = workflow.play(runtime, root, "completed-after-reselect")
        assert workflow.retained(runtime, completed)[1]["native"] == expected
        assert workflow.retained(runtime, accepted) == (accepted_refs, unresolved)
        assert workflow.retained(runtime, pending) == (pending_refs, pending_evidence)
        retained_execution = runtime.inspect(accepted["refs"]["execution"])
        assert retained_execution["body"] == accepted_execution["body"]
        assert retained_execution["revision"] == accepted_execution["revision"]
        assert calls(directory) == [unresolved["request"]]


def test_return_to_invocation_after_inspection_restores_manifest_wire(tmp_path):
    manifest, workspace, directory = setup(tmp_path)
    with open_workspace(workspace, capabilities=workflow.provider_bindings(directory)) as runtime:
        root = create(runtime, manifest, directory)
        workflow.configure(runtime, root, "choose-harness", provider="harness", directory=directory)
        accepted = workflow.play(runtime, root, "accept-job")
        accepted_refs, unresolved = workflow.retained(runtime, accepted)
        workflow.configure(runtime, root, "inspect", provider="harness",
                           prior=unresolved, directory=directory)
        pending = workflow.play(runtime, root, "inspect-job")
        pending_refs, pending_evidence = workflow.retained(runtime, pending)
    with open_workspace(workspace, capabilities=workflow.provider_bindings(directory)) as runtime:
        workflow.configure(runtime, root, "choose-immediate", provider="immediate", directory=directory)
        assert calls(directory) == [unresolved["request"]]
        completed = workflow.play(runtime, root, "new-deliberate-invocation")
        _, evidence = workflow.retained(runtime, completed)
        assert evidence["request"]["inputs"] == unresolved["request"]["inputs"]
        assert evidence["request"]["provider_id"] == "fixture.immediate"
        assert evidence["request"]["operation_id"] == "sum"
        assert evidence["request"]["invocation_id"] != unresolved["request"]["invocation_id"]
        assert evidence["native"]["outputs"] == {"report": workflow.observation({
            "message": "alpha beta", "total": 12})}
        assert workflow.retained(runtime, accepted) == (accepted_refs, unresolved)
        assert workflow.retained(runtime, pending) == (pending_refs, pending_evidence)
        assert calls(directory) == [unresolved["request"], evidence["request"]]


def test_missing_manifest_capture_can_retry_on_the_same_workspace(tmp_path):
    manifest = tmp_path / "missing.json"
    workspace = tmp_path / "workspace"
    directory = tmp_path / "provider"
    with open_workspace(workspace, capabilities=workflow.provider_bindings(directory)) as runtime:
        with pytest.raises(ApiError) as error:
            workflow.create_workflow(runtime, manifest, directory,
                artifact_sha256=runtime.describe()["artifact_sha256"] or "a" * 64,
                operations=workflow.provider_bindings(directory))
        assert error.value.error["code"] == "missing_reference"
        assert calls(directory) == []
        manifest.write_bytes(MANIFEST)
        root = workflow.create_workflow(runtime, manifest, directory,
            artifact_sha256=runtime.describe()["artifact_sha256"] or "a" * 64,
            operations=workflow.provider_bindings(directory), setup_id="manifest-retry-1")
        assert runtime.inspect(root)["body"]["children"]["external"]
        assert calls(directory) == []
    with open_workspace(workspace, capabilities=workflow.provider_bindings(directory)) as runtime:
        assert workflow.create_workflow(runtime, manifest, directory,
            artifact_sha256=runtime.describe()["artifact_sha256"] or "a" * 64,
            operations=workflow.provider_bindings(directory), setup_id="unused") == root
        assert calls(directory) == []


def run_process(command, cwd):
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    result = subprocess.run(command, cwd=cwd, env=environment, capture_output=True,
        text=True, encoding="utf-8", timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_installed_example_runs_outside_checkout_and_recovers_in_fresh_processes(tmp_path):
    # Build in scratch and install only into a private venv, never the shared cache.
    build = tmp_path / "build"
    build.mkdir()
    shutil.copytree(ROOT / "src", build / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    for name in ("pyproject.toml", "README.md", "MANIFEST.in"):
        shutil.copy2(ROOT / name, build / name)
    run_process([sys.executable, "-B", "-c",
                 "from setuptools.build_meta import build_wheel; build_wheel('dist')"], build)
    wheel, = (build / "dist").glob("*.whl")
    environment = tmp_path / "installed"
    run_process([sys.executable, "-B", "-m", "venv", str(environment)], tmp_path)
    python = environment / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    run_process([str(python), "-I", "-m", "pip", "install", "--no-index", "--no-deps", str(wheel)], tmp_path)
    outside = tmp_path / "consumer"
    outside.mkdir()
    example = outside / "external_workflow.py"
    shutil.copy2(EXAMPLE, example)
    manifest = outside / "manifest.json"
    manifest.write_bytes(MANIFEST)
    workspace = outside / "workspace"
    directory = workspace / "fixture-provider"

    def cli(*args):
        return run_process([str(python), "-I", "-B", str(example), str(workspace), *args], outside)

    cli()
    assert calls(directory) == []
    initial = cli("--play", "first")
    assert '"total": 12' in initial
    cli("--provider", "harness", "--edit-id", "replace")
    assert len(calls(directory)) == 1
    output = cli("--play", "second")
    unresolved = json.loads(next(line.removeprefix("Evidence: ") for line in output.splitlines()
                                 if line.startswith("Evidence: ")))
    assert unresolved["native"]["status"] == "accepted"
    cli()
    assert len(calls(directory)) == 2
    prior = outside / "accepted.json"
    prior.write_text(json.dumps(unresolved), encoding="utf-8")
    pending = cli("--prior", str(prior), "--edit-id", "readback-pending", "--play", "third")
    assert json.loads(next(line.removeprefix("Evidence: ") for line in pending.splitlines()
                          if line.startswith("Evidence: ")))["native"]["status"] == "accepted"
    cli()
    assert len(calls(directory)) == 2
    observed = outside / "outcome.json"
    observed.write_text(json.dumps(outcome(unresolved)), encoding="utf-8")
    output = cli("--outcome", str(observed), "--prior", str(prior), "--edit-id", "readback-complete", "--play", "fourth")
    completed = json.loads(next(line.removeprefix("Evidence: ") for line in output.splitlines()
                                if line.startswith("Evidence: ")))
    assert completed["native"] == outcome(unresolved)
    first_request = json.loads(next(line.removeprefix("Evidence: ") for line in initial.splitlines()
        if line.startswith("Evidence: ")))["request"]
    assert calls(directory) == [first_request, unresolved["request"]]
    cli("--provider", "immediate", "--edit-id", "return-to-invoke")
    assert len(calls(directory)) == 2
    output = cli("--play", "fifth")
    resumed = json.loads(next(line.removeprefix("Evidence: ") for line in output.splitlines()
                             if line.startswith("Evidence: ")))
    assert resumed["native"]["outputs"] == {"report": workflow.observation({
        "message": "alpha beta", "total": 12})}
    assert calls(directory) == [first_request, unresolved["request"], resumed["request"]]
    installed_path = run_process([str(python), "-I", "-c", "import plaina; print(plaina.__file__)"], outside).strip()
    assert Path(installed_path).is_relative_to(environment)
