"""Compare effective settings without repeating an unresolved external operation."""

from pathlib import Path

import pytest

from plaina import placement_comparison
from plaina.runtime import open_workspace
from test_external_workflow import calls, create, execution_for, setup, workflow
from test_runtime import add, edit
from test_workflow_placement_comparison import (
    REQUESTS, api, command, compare_input, definition_code, provider_definition,
    publish, serving, submit,
)


def comparison_definition(runtime):
    source = Path(placement_comparison.__file__).read_bytes().decode("utf-8")
    code = definition_code(runtime, source, "execute_comparison")
    body = placement_comparison.placement_comparison_definition(code, include_settings=True)
    ports = {port["id"]: port for port in body["ports"]}
    assert ports["same_settings"]["type"]["properties"]["value"] == {"type": "boolean"}
    return publish(runtime, body)


def settings(child, overrides):
    return {"kind": "settings", "child": child, "settings": overrides}


def approval(approved):
    return {"preconditions": {"kind": "json", "value": {"approved": approved}}}


def evaluate(server, node, port, expected=200):
    return api(server, "/api/evaluate", {"port": {"node": node, "port": port},
                                         "frame": None}, expected)


def pending_job(workspace, manifest, directory):
    with open_workspace(workspace, capabilities=workflow.provider_bindings(directory)) as runtime:
        root = create(runtime, manifest, directory)
        workflow.configure(runtime, root, "select-harness", provider="harness", directory=directory)
        operation = runtime.inspect(root)["body"]["children"]["external"]
        receipt = workflow.play(runtime, root, "accept-job")
        _, evidence = workflow.retained(runtime, receipt)
        assert evidence["native"]["status"] == "accepted"
        assert evidence["request"]["preconditions"] == {"approved": True}
        assert calls(directory) == [evidence["request"]]
        execution = execution_for(runtime, receipt["refs"]["execution"], operation)
        return root, operation, execution["ref"], evidence["request"]


def test_settings_only_edit_and_restore(tmp_path):
    manifest, workspace, directory = setup(tmp_path)
    root, operation, execution, request = pending_job(workspace, manifest, directory)
    with serving(workspace) as server:
        runtime = server.runtime
        original = runtime.inspect(operation)["body"]
        provider = original["definition"]
        comparison = comparison_definition(runtime)
        nodes = edit(runtime, root, [add("comparison", comparison, compare_input(execution)),
                                     add("sibling", provider, approval(True))])["refs"]
        reader = nodes["comparison"]
        edit(runtime, root, [settings("external", approval(False))])
        command(runtime, "object.rename", {"target": operation, "name": "sibling",
                "expected_revision": original["metadata_revision"]})
        observed = runtime.inspect(operation)
        assert observed["body"]["name"] == runtime.inspect(nodes["sibling"])["body"]["name"]
        assert runtime.inspect(nodes["sibling"])["body"]["settings"] == original["settings"]
        report = {"execution": execution, "target": {"node": operation, "port": "run"},
                  "captured_definition": provider, "current_definition": provider,
                  "instance_revision": observed["revision"], "added": [], "removed": [],
                  "changed": ["preconditions"]}
        sources = [{"kind": "definition", **provider}, {"kind": "definition", **comparison}]
        expected = {port: {"value": {"kind": "json", "value": value}, "sources": sources}
                    for port, value in {"value": report, "same_definition": True,
                                        "same_settings": False}.items()}
        REQUESTS.clear()
        for port, observation in expected.items():
            assert evaluate(server, reader, port) == observation
        assert REQUESTS == ["/api/evaluate"] * 3
        assert runtime.inspect(operation)["cursor"] == observed["cursor"]

        retained = api(server, "/api/command", {"id": "retain-settings", "op": "execution.submit",
            "args": {"target": {"node": reader, "port": "run"}, "parent": None,
                     "expected_definition": comparison["revision"], "inputs": {}}})
        assert retained["disposition"] == "accepted", retained
        edit(runtime, root, [settings("external", approval(True))])
        restored = runtime.inspect(operation)
        assert restored["revision"] != observed["revision"]
        assert restored["body"]["settings"] == original["settings"]

    with serving(workspace) as server:
        REQUESTS.clear()
        before = server.runtime.inspect(operation)
        assert evaluate(server, reader, "same_settings") == {
            "value": {"kind": "json", "value": True}, "sources": sources}
        assert evaluate(server, reader, "value")["value"]["value"] == {
            **report, "changed": [], "instance_revision": restored["revision"]}
        for port, observation in expected.items():
            assert api(server, "/api/read", {"kind": "execution_output",
                       "execution": retained["refs"]["execution"], "port": port}) == observation
        assert REQUESTS == ["/api/evaluate"] * 2 + ["/api/read"] * 3
        assert server.runtime.inspect(operation)["cursor"] == before["cursor"]
    assert calls(directory) == [request]


def test_nested_types_order_defaults_and_missing_keys(tmp_path):
    with serving(tmp_path / "workspace") as server:
        runtime = server.runtime
        root = command(runtime, "composition.create", {"name": "review"})["composition"]
        body = provider_definition(runtime, "deferred", tmp_path / "calls")
        body["defaults"] = {"options": [{"flag": False, "limit": 2}], "format": "text"}
        provider = publish(runtime, body)
        operation = edit(runtime, root, [add("operation", provider, {
            "z": None, "old": False, "sequence": [1, 2]})])["refs"]["operation"]
        execution = submit(runtime, operation, "run")["refs"]["execution"]
        reader = edit(runtime, root, [add("reader", comparison_definition(runtime),
                                            compare_input(execution))])["refs"]["reader"]
        edit(runtime, root, [settings("operation", {
            "options": [{"limit": 2, "flag": False}], "format": "text",
            "sequence": [1, 2], "old": False, "z": None})])
        assert evaluate(server, reader, "same_settings")["value"]["value"] is True
        replacement = provider_definition(runtime, "replacement", tmp_path / "calls")
        replacement["defaults"] = body["defaults"]
        adopted = publish(runtime, replacement)
        edit(runtime, root, [{"kind": "adopt", "child": "operation", "definition": adopted}])
        assert evaluate(server, reader, "same_definition")["value"]["value"] is False
        assert evaluate(server, reader, "same_settings")["value"]["value"] is True
        edit(runtime, root, [settings("operation", {
            "options": [{"limit": 2, "flag": 0}], "sequence": [2, 1], "new": None, "a": 0})])
        report = evaluate(server, reader, "value")["value"]["value"]
        assert report["added"] == ["a", "new"]
        assert report["removed"] == ["old", "z"]
        assert report["changed"] == ["options", "sequence"]
        assert report["captured_definition"] == provider
        assert report["current_definition"] == adopted
        assert evaluate(server, reader, "same_settings")["value"]["value"] is False


def test_foreign_reference_and_broken_closure_refuse_readback(tmp_path):
    manifest, workspace, directory = setup(tmp_path)
    root, operation, execution, request = pending_job(workspace, manifest, directory)
    with serving(workspace) as server:
        runtime = server.runtime
        foreign = {**execution, "workspace": "foreign"}
        reader = edit(runtime, root, [add("reader", comparison_definition(runtime),
                                            compare_input(foreign))])["refs"]["reader"]
        assert evaluate(server, reader, "value", 404)["error"]["code"] == "missing_reference"
        edit(runtime, root, [settings("reader", compare_input(execution))])
        assert evaluate(server, reader, "same_settings")["value"]["value"] is True
        closure_ref = runtime.inspect(execution)["body"]["closure"]
        closure = runtime.inspect(closure_ref)["body"]
        del closure["nodes"][operation["object"]]["instance"]["settings"]
        with runtime.workspace.write() as connection:
            runtime.workspace.put(connection, closure_ref["object"], "closure", closure)
        refused = evaluate(server, reader, "value", 400)
        assert refused["error"]["code"] == "integrity_error"
        assert "value" not in refused
    assert calls(directory) == [request]


@pytest.mark.parametrize("damage", ["missing", "substituted"])
def test_damaged_target_definition_refuses_all_outputs_after_reopen(tmp_path, damage):
    manifest, workspace, directory = setup(tmp_path)
    root, operation, execution, request = pending_job(workspace, manifest, directory)
    with open_workspace(workspace) as runtime:
        reader = edit(runtime, root, [add("reader", comparison_definition(runtime),
                                         compare_input(execution))])["refs"]["reader"]
        closure_ref = runtime.inspect(execution)["body"]["closure"]
        closure = runtime.inspect(closure_ref)["body"]
        target = closure["nodes"][operation["object"]]
        if damage == "missing":
            del target["definition"]
        else:
            decode = runtime.inspect(root)["body"]["children"]["decode"]
            other = closure["nodes"][decode["object"]]["definition"]
            assert other != target["definition"]
            target["definition"] = other
        with runtime.workspace.write() as connection:
            runtime.workspace.put(connection, closure_ref["object"], "closure", closure)

    with serving(workspace) as server:
        REQUESTS.clear()
        for port in ("same_settings", "same_definition", "value"):
            refused = evaluate(server, reader, port, 400)
            assert refused["error"]["code"] == "integrity_error"
            assert "value" not in refused
        assert REQUESTS == ["/api/evaluate"] * 3
    assert calls(directory) == [request]
