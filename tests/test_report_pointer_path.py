"""Resolve a manifest pointer against a retained external report, without replay."""

from collections import deque
from contextlib import closing
import hashlib
import json
import sqlite3

import pytest

from plaina import external_nodes, json_pointer, node_library, saved_outputs, text
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_external_nodes import Provider
from test_host import api, serving
from test_json_pointer import change_text, code, rows, tagged
from test_runtime import add, binding, edit, page, put, saved, submit


REPORT = {"checks": ["parse", "sum", "retain"], "01": "literal"}


def resolve(document, pointer):
    return json_pointer.execute_path(None, {
        "document": {"value": tagged(document), "sources": []},
        "pointer": {"value": tagged(pointer, "text"), "sources": []}})


def test_resolve_only_array_positions_as_integers():
    resolver = json_pointer.path_definition({})
    assert resolver["execution"] == {"behavior": "pure", "effects": []}
    ports = {port["id"]: port["type"] for port in resolver["ports"]}
    select = {port["id"]: port["type"] for port in node_library.node_definition({}, "select")["ports"]}
    assert ports["value"] == select["path"] and ports["document"] == select["input"]
    assert resolve(None, "") == {"value": tagged([])}
    document = {"a/b": [{"~1": {"0": {"": None}}}]}
    result = resolve(document, "/a~1b/0/~01/0/")
    assert result == {"value": tagged(["a/b", 0, "~1", "0", ""])}
    assert type(result["value"]["value"][1]) is int
    assert resolve({"%2F": {"-": False}}, "/%2F/-") == {"value": tagged(["%2F", "-"])}
    assert resolve(list(range(11)), "/10") == {"value": tagged([10])}
    assert json_pointer.decode_pointer("/checks/1") == ["checks", "1"]
    with pytest.raises(ApiError, match="Unsupported JSON Pointer conversion"):
        json_pointer.pointer_definition({}, "path")


def test_no_missing_members_coercion_append_or_uri_resolution():
    for address in ("/absent", "/01/0", "/checks/", "/checks/01", "/checks/-", "/checks/3",
                    "/checks/+1", "/checks/\u0661", "/checks/" + "9" * 5000):
        with pytest.raises(ApiError) as rejected:
            resolve(REPORT, address)
        assert rejected.value.error["code"] == "invalid_selection"
    for address in ("#/checks/1", "/checks/1~", "/checks/1~2"):
        with pytest.raises(ApiError) as rejected:
            resolve(REPORT, address)
        assert rejected.value.error["code"] == "invalid_command"


def test_combined_tagged_budget_includes_unvisited_values():
    request = {"document": tagged({"ok": None, "extra": ""}), "pointer": tagged("/ok", "text")}
    remaining = 65536 - len(json.dumps(request, separators=(",", ":")).encode())
    assert resolve({"ok": None, "extra": "a" * remaining}, "/ok") == {"value": tagged(["ok"])}
    nested = None
    for _ in range(16):
        nested = [nested]
    for extra in ("a" * (remaining + 1), nested, [0] * 16384):
        with pytest.raises(ApiError) as rejected:
            resolve({"ok": None, "extra": extra}, "/ok")
        assert rejected.value.error["code"] == "size_limit"
    with pytest.raises(ApiError, match="invalid_utf8"):
        resolve({"unused": "\udfff"}, "")


class ReportProvider(Provider):
    def __init__(self):
        super().__init__("fixture.harness")
        self.description["outputs"] = {"report": node_library.node_definition({}, "select")["ports"][0]["type"]}

    def invoke(self, request):
        self.calls.append(request)
        result = self.observation(request, "succeeded")
        result["outputs"] = {"report": {"value": tagged(REPORT), "sources": []}}
        return result

    def counts(self):
        return len(self.calls), len(self.reads), len(self.cancels)


def definition_source(definition):
    return {"kind": "definition", **definition}


def text_observation(node, definition, revision, value):
    return {"value": tagged(value, "text"), "sources": [
        {"kind": "state", "ref": node, "revision": revision}, definition_source(definition)]}


def captured_text(runtime, observation, actual):
    payload = observation["value"]["value"]
    digest = hashlib.sha256(payload.encode()).hexdigest()
    capture = actual["sources"][-1]["ref"]
    source = {"kind": "capture", "ref": capture, "revision": digest, "sha256": digest, "encoding": "utf-8"}
    assert runtime.read({"kind": "capture", "capture": capture}) == {
        "value": observation["value"], "sources": [source]}
    expected = {"value": observation["value"], "sources": observation["sources"] + [source]}
    assert actual == expected
    return expected


def report_graph(runtime, operation):
    root = page(runtime)
    text_def = put(runtime, text_definition(code(runtime, root, text)))
    producer = put(runtime, external_nodes.external_definition(
        code(runtime, root, external_nodes), operation, "harness"))
    nodes = edit(runtime, root, [
        add("job", text_def, initial={"text": "inspect"}),
        add("producer", producer, {"preconditions": tagged({"authorized": True})}),
        binding(("job", "value"), ("producer", "in.text"))])["refs"]
    receipt = submit(runtime, nodes["producer"], "generate-report")
    execution = receipt["refs"]["execution"]
    original = runtime.inspect(execution)["body"]
    assert original["status"] == "succeeded" and original["definition"] == producer
    job = captured_text(runtime, text_observation(nodes["job"], text_def, "s0", "inspect"),
                        original["inputs"]["in.text"])
    report = {"value": tagged(REPORT), "sources": job["sources"] + [definition_source(producer)]}
    assert original["outputs"]["out.report"] == saved(runtime, receipt, "out.report") == report
    change_text(runtime, nodes["job"], "different job")
    reader = put(runtime, saved_outputs.saved_output_definition(code(runtime, root, saved_outputs), "json"))
    resolver = put(runtime, json_pointer.path_definition(code(runtime, root, json_pointer)))
    select = put(runtime, node_library.node_definition(code(runtime, root, node_library), "select"))
    refs = edit(runtime, root, [
        add("reader", reader, {"request": tagged({"execution": execution, "port": "out.report"})}),
        add("manifest", text_def, initial={"text": "/checks/01"}),
        add("resolve", resolver), add("select", select),
        binding(("reader", "value"), ("resolve", "document")),
        binding(("manifest", "value"), ("resolve", "pointer")),
        binding(("reader", "value"), ("select", "input")),
        binding(("resolve", "value"), ("select", "path"))])["refs"]
    document = {"value": tagged(REPORT), "sources": report["sources"] + [definition_source(reader)]}
    return refs, text_def, resolver, select, document, execution, original


def test_select_check_by_manifest_pointer_after_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    provider = ReportProvider()
    operation = ExternalOperation(provider, "transform")
    capabilities = {"harness": operation}
    with open_workspace(workspace, capabilities=capabilities) as runtime:
        refs, text_def, resolver, select, document, producer_ref, original = report_graph(runtime, operation)
        assert provider.counts() == (1, 0, 0)
        rejected = submit(runtime, refs["resolve"], "bad-address")
        assert rejected["disposition"] == "accepted"
        failed_ref = rejected["refs"]["execution"]
        failed = runtime.inspect(failed_ref)
        body = failed["body"]
        assert body["status"] == "failed" and body["outputs"] is None
        assert body["definition"] == resolver and body["error"]["code"] == "invalid_selection"
        assert body["inputs"]["document"] == document
        captured_text(runtime, text_observation(refs["manifest"], text_def, "s0", "/checks/01"),
                      body["inputs"]["pointer"])
        assert saved(runtime, rejected)["error"]["code"] == "execution_unsuccessful"

    with open_workspace(workspace, capabilities=capabilities) as runtime:
        assert runtime.inspect(failed_ref) == failed
        change_text(runtime, refs["manifest"], "/checks/1")
        revision = runtime.inspect(refs["manifest"])["body"]["state_revision"]
        assert revision != "s0"
        pointer = text_observation(refs["manifest"], text_def, revision, "/checks/1")
        state_source, shared_text_definition = pointer["sources"]
        assert shared_text_definition in document["sources"]
        path_sources = document["sources"] + [state_source, definition_source(resolver)]
        path = {"value": tagged(["checks", 1]), "sources": path_sources}
        selected = {"value": tagged("sum"), "sources": path_sources + [definition_source(select)]}
        before = rows(runtime)

    posts = deque(maxlen=2)
    with serving(workspace) as server:
        class Trace(server.RequestHandlerClass):
            def do_POST(self):
                posts.append(self.path)
                super().do_POST()

        server.RequestHandlerClass = Trace
        preview = api(server, "POST", "/api/evaluate", {
            "port": {"node": refs["select"], "port": "value"}, "frame": None})
        assert preview == selected
    assert list(posts) == ["/api/evaluate"]
    assert provider.counts() == (1, 0, 0)

    with open_workspace(workspace, capabilities=capabilities) as runtime:
        assert rows(runtime) == before
        corrected = submit(runtime, refs["resolve"], "corrected-address")
        path_ref = corrected["refs"]["execution"]
        resolved = runtime.inspect(path_ref)["body"]
        assert resolved["status"] == "succeeded" and resolved["definition"] == resolver
        consumed = captured_text(runtime, pointer, resolved["inputs"]["pointer"])
        assert resolved["inputs"] == {"document": document, "pointer": consumed}
        pointer_capture = consumed["sources"][-1]
        retained_path = {"value": tagged(["checks", 1]), "sources": document["sources"] + [
            state_source, pointer_capture, definition_source(resolver)]}
        assert resolved["outputs"] == {"value": retained_path}
        chosen = submit(runtime, refs["select"], "retain-sum")
        chosen_ref = chosen["refs"]["execution"]
        selection = runtime.inspect(chosen_ref)["body"]
        assert selection["status"] == "succeeded" and selection["definition"] == select
        assert selection["inputs"] == {"input": document, "path": path}
        assert selection["outputs"] == {"value": selected}
        change_text(runtime, refs["manifest"], "/01")
        literal = submit(runtime, refs["select"], "literal-key")
        assert saved(runtime, literal)["value"] == tagged("literal")

    with open_workspace(workspace, capabilities=capabilities) as runtime:
        producer = runtime.inspect(producer_ref)
        assert producer["body"] == original
        assert producer["cursor"] != failed["cursor"]
        assert runtime.inspect(failed_ref) == {**failed, "cursor": producer["cursor"]}
        assert runtime.inspect(path_ref)["body"] == resolved
        assert runtime.inspect(chosen_ref)["body"] == selection
        assert saved(runtime, corrected) == retained_path
        assert saved(runtime, chosen) == selected
        assert saved(runtime, rejected)["error"]["code"] == "execution_unsuccessful"
        with closing(sqlite3.connect(runtime.workspace.database)) as database:
            records = {key: json.loads(data) for key, data in database.execute(
                "SELECT id, body FROM objects WHERE kind='execution'")}
            assert records[path_ref["object"]] == resolved
            assert records[chosen_ref["object"]] == selection
            assert records[failed_ref["object"]] == failed["body"]
            assert {key: record["command_id"] for key, record in records.items()} == {
                producer_ref["object"]: "generate-report", failed_ref["object"]: "bad-address",
                path_ref["object"]: "corrected-address", chosen_ref["object"]: "retain-sum",
                literal["refs"]["execution"]["object"]: "literal-key"}
    assert provider.counts() == (1, 0, 0)
