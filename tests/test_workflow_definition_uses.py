"""Choose a direct placement, retain the old selection and replace only west."""

from collections import deque
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from plaina import capture_nodes, definition_uses, external_nodes, node_library
from plaina.api import ApiError
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_catalog import retained_module
from test_catalog_workflow_ports import ReportProvider
from test_host import request, serving
from test_runtime import add, binding, command, edit, page, put, saved, submit


def tagged(value):
    return {"kind": "json", "value": value}


def source(definition):
    return {"kind": "definition", **definition}


def capture_source(ref, text):
    digest = sha256(text.encode()).hexdigest()
    return {"kind": "capture", "ref": ref, "revision": digest, "sha256": digest, "encoding": "utf-8"}


def capture(runtime, root, name, text):
    file = command(runtime, "file.create", {"owner": root, "relative_path": name,
        "content": text, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    return command(runtime, "source.capture", {"file": file})["refs"]["capture"]


def post_once(workspace, path, payload, expected):
    trace = deque(maxlen=2)
    with serving(workspace) as server:
        class TracedHandler(server.RequestHandlerClass):
            def log_request(self, code, size="-"):
                trace.append((self.command, self.path, code))
                super().log_request(code, size)

        server.RequestHandlerClass = TracedHandler
        status, _, body = request(server, "POST", path, payload)
        assert status == 200, body
        observed = json.loads(body)
        assert observed == expected
    assert list(trace) == [("POST", path, 200)]
    return observed


@pytest.fixture(scope="module")
def adopted_page(tmp_path_factory):
    workspace = tmp_path_factory.mktemp("placements")
    first, second = ReportProvider("A"), ReportProvider("B")
    operations = {provider.revision: ExternalOperation(provider, "report")
                  for provider in (first, second)}
    manifest = "inventory: 42"
    with open_workspace(workspace) as runtime:
        root, other = page(runtime), page(runtime)
        provider_code = retained_module(runtime, root, external_nodes)
        original, replacement = [put(runtime, external_nodes.external_definition(
            provider_code, operation, name)) for name, operation in operations.items()]
        edit(runtime, other, [add("west", original)])
        nested = runtime.inspect(other)["body"]["definition"]
        read_text = put(runtime, capture_nodes.capture_definition(
            retained_module(runtime, root, capture_nodes), "text"))
        library = retained_module(runtime, root, node_library)
        decode = put(runtime, node_library.node_definition(library, "decode_json"))
        select = put(runtime, node_library.node_definition(library, "select"))
        declaration = definition_uses.definition_uses_definition(
            retained_module(runtime, root, definition_uses))
        assert declaration["execution"] == {"behavior": "read", "effects": ["local_read"]}
        reader = put(runtime, declaration)
        selection = {"composition": root, "definition": original}
        encoded = json.dumps(selection)
        selected = capture(runtime, root, "selection.json", encoded)
        inventory = capture(runtime, root, "manifest.txt", manifest)
        refs = edit(runtime, root, [
            add("west", original, {"preconditions": tagged({"approved": True})}),
            add("other", replacement), add("east", original), add("nested", nested),
            add("manifest", read_text, {"capture": {"kind": "capture", "value": inventory}}),
            add("selection", read_text, {"capture": {"kind": "capture", "value": selected}}),
            add("decode", decode), add("locate", reader),
            add("select", select, {"path": tagged(["matches"])}),
            binding(("manifest", "value"), ("west", "in.manifest")),
            binding(("selection", "value"), ("decode", "input")),
            binding(("decode", "value"), ("locate", "request")),
            binding(("locate", "value"), ("select", "input"))])["refs"]
        assert refs["west"] != refs["east"]
        revision = runtime.inspect(root)["body"]["graph_revision"]
        matches = [{"key": key, "instance": refs[key], "definition": original}
                   for key in ("west", "east")]
        consumed = [capture_source(selected, encoded), source(read_text), source(decode)]
        before = {"value": tagged({"composition": root, "graph_revision": revision,
                                   "matches": matches}), "sources": consumed + [source(reader)]}
        evaluate = {"port": {"node": refs["locate"], "port": "value"}, "frame": None}

    observed = post_once(workspace, "/api/evaluate", evaluate, before)["value"]["value"]
    with open_workspace(workspace, capabilities=operations) as runtime:
        selected_matches = runtime.evaluate({"node": refs["select"], "port": "value"})
        assert selected_matches == {"value": tagged(matches), "sources": before["sources"] + [source(select)]}
        receipt = submit(runtime, refs["locate"], "keep-placements")
        execution = receipt["refs"]["execution"]
        stored = runtime.inspect(execution)["body"]
        assert stored["status"] == "succeeded" and stored["definition"] == reader
        assert stored["inputs"] == {"request": {"value": tagged(selection), "sources": consumed}}
        assert stored["outputs"] == {"value": before} and saved(runtime, receipt) == before
        west = selected_matches["value"]["value"][0]
        change = {"composition": observed["composition"], "expected_revision": observed["graph_revision"],
                  "edits": [{"kind": "adopt", "child": west["key"], "definition": replacement}]}
        command(runtime, "graph.edit", change, "change-west")
        conflict = runtime.invoke({"id": "stale-change", "op": "graph.edit", "args": change})
        assert conflict["error"]["code"] == "conflict"
        current = runtime.inspect(root)["body"]
        assert current["graph_revision"] != revision and current["children"]["west"] == west["instance"]
        after = {"value": tagged({"composition": root, "graph_revision": current["graph_revision"],
                                  "matches": matches[1:]}), "sources": before["sources"]}
        assert runtime.evaluate(evaluate["port"]) == after
        assert first.invocations == second.invocations == []
        build = submit(runtime, west["instance"], "build-west")
        run = build["refs"]["execution"]
        occurrence = runtime.inspect(run)["body"]
        assert occurrence["definition"] == replacement and occurrence["status"] == "succeeded"
        retained = occurrence["inputs"]["in.manifest"]["sources"][-1]["ref"]
        assert runtime.inspect(retained)["body"]["derived_from"] == [inventory]
        provenance = [capture_source(inventory, manifest), source(read_text), capture_source(retained, manifest)]
        expected_input = {"value": {"kind": "text", "value": manifest}, "sources": provenance}
        assert second.invocations == [{"provider_id": "fixture", "operation_id": "report",
            "invocation_id": run["object"], "expected_revision": "B", "preconditions": {"approved": True},
            "inputs": {"manifest": expected_input}}]
        report = {"value": {"kind": "text", "value": "B: inventory: 42"},
                  "sources": provenance + [source(replacement)]}
        assert saved(runtime, build, "out.report") == report

    read = {"kind": "execution_output", "execution": execution, "port": "value"}
    yield workspace, evaluate, after, read, before
    with open_workspace(workspace, capabilities=operations) as runtime:
        assert saved(runtime, build, "out.report") == report
    assert first.invocations == [] and len(second.invocations) == 1
    for provider in (first, second):
        assert provider.inspections == provider.cancellations == []


def test_only_current_page_uses(adopted_page):
    workspace, evaluate, after, _, _ = adopted_page
    post_once(workspace, "/api/evaluate", evaluate, after)


def test_saved_uses_keep_revision(adopted_page):
    workspace, _, _, read, before = adopted_page
    post_once(workspace, "/api/read", read, before)


def test_correct_missing_selection_on_the_same_page(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root, other = page(runtime), page(runtime)
        reader = put(runtime, definition_uses.definition_uses_definition(
            retained_module(runtime, root, definition_uses)))
        edit(runtime, other, [add("wrong-page", reader)])
        missing = {**reader, "ref": {**reader["ref"], "object": "missing"}}
        request_value = {"composition": root, "definition": missing}
        node = edit(runtime, root, [add("here", reader, {"request": tagged(request_value)})])["refs"]["here"]
        port = {"node": node, "port": "value"}
        assert runtime.evaluate(port)["error"]["code"] == "missing_reference"
        request_value["definition"] = reader
        edit(runtime, root, [{"kind": "settings", "child": "here",
                              "settings": {"request": tagged(request_value)}}])
        assert runtime.evaluate(port) == {"sources": [source(reader)], "value": tagged({
            "composition": root, "graph_revision": runtime.inspect(root)["body"]["graph_revision"],
            "matches": [{"key": "here", "instance": node, "definition": reader}]})}


def test_invalid_selections_and_incomplete_snapshot(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        definition = runtime.inspect(root)["body"]["definition"]
        edit(runtime, root, [add("first", definition), add("last", definition)])
        snapshot = runtime.inspect(root)
        context = SimpleNamespace(runtime=runtime)

        def locate(composition, selected):
            value = tagged({"composition": composition, "definition": selected})
            return definition_uses.execute_definition_uses(context, {"request": {"value": value, "sources": []}})

        for composition, selected, error in [
                (root, {**definition, "revision": "stale"}, "missing_reference"),
                (root, {**definition, "ref": root}, "missing_reference"),
                (root, {**definition, "ref": {**root, "workspace": "foreign"}}, "missing_reference"),
                ({**root, "workspace": "foreign"}, definition, "missing_reference"),
                (definition["ref"], definition, "invalid_selection"),
                (root, {"ref": root}, "invalid_selection"),
                ({**root, "extra": 1}, definition, "invalid_selection"),
                (root, {**definition, "extra": True}, "invalid_selection"),
                (root, {**definition, "revision": "x" * 65536}, "size_limit")]:
            with pytest.raises(ApiError) as rejected:
                locate(composition, selected)
            assert rejected.value.error["code"] == error

        inspected = []

        def incomplete(ref):
            inspected.append(ref)
            return snapshot

        monkeypatch.setattr(runtime, "inspect", incomplete)
        result = locate(root, definition)
        assert result["value"]["value"]["composition"] == root and inspected == [root]
        instances = snapshot["body"]["children"]
        instances.pop("last")
        with pytest.raises(ApiError) as rejected:
            locate(root, definition)
        assert rejected.value.error["code"] == "integrity_error" and inspected == [root, root]
        instances["last"] = instances["first"]
        with pytest.raises(ApiError) as duplicate:
            locate(root, definition)
        assert duplicate.value.error["code"] == "integrity_error"
