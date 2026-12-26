"""Preview captured inputs over loopback; only the attached invoke leaf sends."""

from copy import deepcopy
from hashlib import sha256
from http.client import HTTPConnection
import json

import pytest

from plaina.api import ApiError
from plaina.capture_nodes import capture_definition
from plaina.definitions import text_definition
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation, request_preview_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from test_capture_nodes import installed_code, json_value, observation, request
from test_host import api, inspect, serving
from test_runtime import JSON, TEXT, add, binding, command, edit, page, port, put


class ReportTool:
    def __init__(self, identity, revision):
        self.identity = identity
        self.revision = revision
        self.allowed = True
        self.calls = []

    def describe(self, operation_id):
        self.calls.append(("describe", operation_id))
        return {
            "provider_id": self.identity, "operation_id": operation_id, "revision": self.revision,
            "inputs": {"manifest": JSON}, "outputs": {"report": TEXT},
            "preconditions": {
                "type": "object", "required": ["approved"], "additionalProperties": False,
                "$defs": {"approval": {"const": True}},
                "properties": {"approved": {"$ref": "#/$defs/approval"}}},
            "execution": {"behavior": "explicit", "effects": ["local_commit"]},
            "capabilities": {"inspect": False, "cancel": False}}

    def invoke(self, request):
        self.calls.append(("invoke", deepcopy(request)))
        native = {"provider_id": self.identity, "operation_id": "report",
                  "invocation_id": request["invocation_id"], "revision": "permissions-2",
                  "handle": None, "outputs": None, "error": None}
        if not self.allowed:
            return {**native, "status": "failed", "error": {
                "code": "conflict", "message": "Permission revoked", "refs": [], "evidence": []}}
        message = request["inputs"]["manifest"]["value"]["value"]["message"]
        return {**native, "status": "succeeded", "outputs": {
            "report": observation({"kind": "text", "value": message})}}


def publish(runtime, code, invoke_code, operation, capability):
    preview = request_preview_definition(code, operation, capability)
    invoke = external_definition(invoke_code, operation, capability)
    assert preview["execution"] == {"behavior": "pure", "effects": []}
    assert preview["defaults"] == invoke["defaults"]
    assert preview["ports"] == [item for item in invoke["ports"] if item["direction"] == "in"] + [
        port("draft_id", "in", TEXT), port("value", schema=JSON)]
    return {"preview": put(runtime, preview), "invoke": put(runtime, invoke)}


def evaluate(server, node, status=200):
    return api(server, "POST", "/api/evaluate", {
        "port": {"node": node, "port": "value"}, "frame": None}, expected=status)


def assert_preview(actual, draft, label_sources, definition):
    manifest_sources = draft["inputs"]["manifest"]["sources"]
    assert set(actual) == {"value", "sources"}
    assert actual["value"] == json_value(draft)
    assert actual["sources"] in (
        manifest_sources + label_sources + [definition],
        label_sources + manifest_sources + [definition],
    )


def test_preview_replaced_operation_without_dispatch(tmp_path, monkeypatch):
    first = ReportTool("fixture.a", "a1")
    second = ReportTool("fixture.b", "b2")
    operation_a = ExternalOperation(first, "report")
    operation_b = ExternalOperation(second, "report")
    traffic = []
    send = HTTPConnection.request

    def record(connection, method, url, body=None, *args, **kwargs):
        traffic.append((method, url, json.loads(body) if body else None))
        return send(connection, method, url, body, *args, **kwargs)

    monkeypatch.setattr(HTTPConnection, "request", record)
    workspace = tmp_path / "workspace"
    path = tmp_path / "manifest.json"
    original = b'{"message":"alpha"}'
    path.write_bytes(original)
    with serving(workspace) as server:
        runtime = server.runtime
        root = page(runtime)
        file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
        capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        path.write_bytes(b'{"message":"changed"}')
        code = installed_code(runtime, root, "plaina.external_operations")
        invoke_code = installed_code(runtime, root, "plaina.external_nodes")
        definitions_a = publish(runtime, code, invoke_code, operation_a, "first")
        definitions_b = publish(runtime, code, invoke_code, operation_b, "second")
        reader = put(runtime, capture_definition(installed_code(runtime, root, "plaina.capture_nodes"), "text"))
        decoder = put(runtime, node_definition(installed_code(runtime, root, "plaina.node_library"), "decode_json"))
        label = put(runtime, text_definition(installed_code(runtime, root, "plaina.text")))
        settings = {"preconditions": json_value({"approved": True})}
        nodes = edit(runtime, root, [
            add("reader", reader, {"capture": {"kind": "capture", "value": capture}}),
            add("decode", decoder), add("label", label, initial={"text": "draft-7"}),
            add("preview", definitions_a["preview"], settings), add("invoke", definitions_a["invoke"], settings),
            binding(("reader", "value"), ("decode", "input")),
            binding(("decode", "value"), ("preview", "in.manifest")),
            binding(("decode", "value"), ("invoke", "in.manifest")),
            binding(("label", "value"), ("preview", "draft_id")),
        ])["refs"]
        digest = sha256(original).hexdigest()
        sources = [{"kind": "capture", "ref": capture, "sha256": digest, "revision": digest,
                    "encoding": "utf-8"}, {"kind": "definition", **reader}, {"kind": "definition", **decoder}]
        manifest = {"value": json_value({"message": "alpha"}), "sources": sources}
        label_sources = [{"kind": "state", "ref": nodes["label"], "revision": "s0"},
                         {"kind": "definition", **label}]
        draft_a = {"provider_id": "fixture.a", "operation_id": "report", "expected_revision": "a1",
                   "invocation_id": "draft-7", "preconditions": {"approved": True}, "inputs": {"manifest": manifest}}
        draft_b = {**draft_a, "provider_id": "fixture.b", "expected_revision": "b2"}
        preview_a = {"kind": "definition", **definitions_a["preview"]}
        preview_b = {"kind": "definition", **definitions_b["preview"]}
        evaluation = ("POST", "/api/evaluate", {"port": {"node": nodes["preview"], "port": "value"}, "frame": None})
        traffic.clear()
        assert_preview(evaluate(server, nodes["preview"]), draft_a, label_sources, preview_a)
        assert traffic == [evaluation]
        assert api(server, path="/api/telemetry")["executions"] == []
        retain = request(runtime, nodes["preview"], "keep-a")
        receipt = api(server, "POST", "/api/command", retain)
        retained = receipt["refs"]["execution"]
        assert retained["object"] != "draft-7"
        saved = inspect(server, retained)
        assert saved["body"]["definition"] == definitions_a["preview"]
        assert saved["body"]["inputs"]["in.manifest"] == manifest
        assert saved["body"]["inputs"]["preconditions"] == observation(settings["preconditions"])
        label_capture = saved["body"]["inputs"]["draft_id"]["sources"][-1]["ref"]
        label_digest = sha256(b"draft-7").hexdigest()
        captured = {"kind": "capture", "ref": label_capture, "revision": label_digest,
                    "sha256": label_digest, "encoding": "utf-8"}
        assert saved["body"]["inputs"]["draft_id"] == {
            "value": {"kind": "text", "value": "draft-7"}, "sources": label_sources + [captured]}
        assert set(saved["body"]["outputs"]) == {"value"}
        retained_a = saved["body"]["outputs"]["value"]
        assert_preview(retained_a, draft_a, label_sources + [captured], preview_a)
        edit(runtime, root, [{"kind": "adopt", "child": key, "definition": definition}
                             for key, definition in definitions_b.items()])
        traffic.clear()
        assert_preview(evaluate(server, nodes["preview"]), draft_b, label_sources, preview_b)
        assert traffic == [evaluation]

    path.unlink()
    with serving(workspace) as server:
        traffic.clear()
        assert_preview(evaluate(server, nodes["preview"]), draft_b, label_sources, preview_b)
        assert traffic == [evaluation]
        assert api(server, "POST", "/api/read", {"kind": "capture", "capture": label_capture}) == {
            "value": {"kind": "text", "value": "draft-7"}, "sources": [captured]}
        assert api(server, "POST", "/api/read", {"kind": "capture", "capture": capture}) == {
            "value": {"kind": "text", "value": original.decode()}, "sources": [sources[0]]}
        assert api(server, "POST", "/api/command", retain) == receipt
        assert inspect(server, retained) == {**saved, "cursor": inspect(server, root)["cursor"]}
        assert len(api(server, path="/api/telemetry")["executions"]) == 1
        for key, definition in definitions_b.items():
            assert inspect(server, nodes[key])["body"]["definition"] == definition
        invoke = request(server.runtime, nodes["invoke"], "send-b")
    assert first.calls == second.calls == [("describe", "report")]

    second.allowed = False
    with open_workspace(workspace, capabilities={"second": operation_b}) as runtime:
        accepted = runtime.invoke(invoke)
        assert accepted["disposition"] == "accepted"
        execution = accepted["refs"]["execution"]
        assert execution["object"] not in ("draft-7", retained["object"])
        sent = {**draft_b, "invocation_id": execution["object"]}
        snapshot = runtime.inspect(execution)
        body = snapshot["body"]
        assert body["definition"] == definitions_b["invoke"]
        assert body["inputs"]["in.manifest"] == manifest
        assert body["inputs"]["preconditions"] == observation(settings["preconditions"])
        assert body["status"] == "succeeded" and set(body["outputs"]) == {"evidence"}
        evidence = body["outputs"]["evidence"]["value"]["value"]
        assert evidence["request"] == sent and evidence["dispatch"] == "observed"
        assert evidence["native"]["status"] == "failed"
        assert evidence["native"]["error"]["message"] == "Permission revoked"
        assert runtime.invoke(invoke) == accepted

    with serving(workspace) as server:
        assert api(server, "POST", "/api/command", invoke) == accepted
        assert inspect(server, execution) == snapshot
        assert inspect(server, retained) == {**saved, "cursor": snapshot["cursor"]}
        assert api(server, "POST", "/api/read", {
            "kind": "execution_output", "execution": retained, "port": "value"}) == retained_a
        assert len(api(server, path="/api/telemetry")["executions"]) == 2
    assert first.calls == [("describe", "report")]
    assert second.calls == [("describe", "report"), ("invoke", sent)]


def test_wired_null_preconditions_match_separate_dispatch(tmp_path):
    class OptionalApproval(ReportTool):
        def describe(self, operation_id):
            declaration = super().describe(operation_id)
            declaration["preconditions"] = {"type": ["null", "object"]}
            return declaration

    provider = OptionalApproval("fixture.b", "b2")
    operation = ExternalOperation(provider, "report")
    workspace = tmp_path / "workspace"
    manifest = json_value({"message": "alpha"})
    with serving(workspace) as server:
        runtime = server.runtime
        root = page(runtime)
        definitions = publish(runtime, installed_code(runtime, root, "plaina.external_operations"),
                              installed_code(runtime, root, "plaina.external_nodes"), operation, "second")
        ports = runtime.inspect(definitions["preview"]["ref"])["body"]["ports"]
        decoder = node_definition(installed_code(runtime, root, "plaina.node_library"), "decode_json")
        output = next(item for item in decoder["ports"] if item["id"] == "value")
        output["type"] = next(item["type"] for item in ports if item["id"] == "preconditions")
        decode = put(runtime, decoder)
        nodes = edit(runtime, root, [
            add("decode", decode, {"input": {"kind": "text", "value": "null"}}),
            add("preview", definitions["preview"], {
                "draft_id": {"kind": "text", "value": "draft-7"}, "in.manifest": manifest}),
            add("invoke", definitions["invoke"], {"in.manifest": manifest}),
            binding(("decode", "value"), ("preview", "preconditions")),
            binding(("decode", "value"), ("invoke", "preconditions")),
        ])["refs"]
        observed = evaluate(server, nodes["decode"])
        assert observed == {"value": json_value(None), "sources": [{"kind": "definition", **decode}]}
        draft = evaluate(server, nodes["preview"])["value"]["value"]
        assert draft["invocation_id"] == "draft-7" and draft["preconditions"] == {}
        assert draft == operation.preview("draft-7", {"manifest": observation(manifest)}, preconditions=None)
        with pytest.raises(ApiError) as invalid:
            operation.invoke({**draft, "invocation_id": "invalid-raw", "preconditions": None})
        assert invalid.value.error["code"] == "invalid_selection"
        assert provider.calls == [("describe", "report")]
        invoke = request(runtime, nodes["invoke"], "send-null")

    with open_workspace(workspace, capabilities={"second": operation}) as runtime:
        execution = runtime.invoke(invoke)["refs"]["execution"]
        saved = runtime.inspect(execution)["body"]
        assert saved["inputs"]["preconditions"] == observed
        assert execution["object"] != draft["invocation_id"]
        sent = {**draft, "invocation_id": execution["object"]}
        assert provider.calls == [("describe", "report"), ("invoke", sent)]
        assert saved["outputs"]["evidence"]["value"]["value"]["native"]["status"] == "succeeded"


def test_preview_rejects_invalid_preconditions_and_combined_overflow(tmp_path):
    class AnnotatedReport(ReportTool):
        def describe(self, operation_id):
            declaration = super().describe(operation_id)
            declaration["inputs"]["note"] = {
                "$defs": {"note": TEXT}, "$ref": "#/$defs/note"}
            return declaration

    provider = AnnotatedReport("fixture.b", "b2")
    operation = ExternalOperation(provider, "report")
    with serving(tmp_path / "workspace") as server:
        runtime = server.runtime
        root = page(runtime)
        definitions = publish(runtime, installed_code(runtime, root, "plaina.external_operations"),
                              installed_code(runtime, root, "plaina.external_nodes"), operation, "second")
        settings = {"draft_id": {"kind": "text", "value": "draft-7"},
                    "preconditions": json_value({"approved": False}),
                    "in.manifest": json_value({"message": "a" * 8200}),
                    "in.note": {"kind": "text", "value": "small"}}
        node = edit(runtime, root, [add("preview", definitions["preview"], settings)])["refs"]["preview"]
        invalid = evaluate(server, node, 400)
        assert set(invalid) == {"error"} and invalid["error"]["code"] == "invalid_result"
        settings["preconditions"] = json_value({"approved": True})
        edit(runtime, root, [{"kind": "settings", "child": "preview", "settings": settings}])
        assert evaluate(server, node)["value"]["value"]["inputs"] == {
            "manifest": observation(settings["in.manifest"]), "note": observation(settings["in.note"])}
        settings["in.note"]["value"] = "b" * 8200
        edit(runtime, root, [{"kind": "settings", "child": "preview", "settings": settings}])
        overflow = evaluate(server, node, 413)
        assert set(overflow) == {"error"} and overflow["error"]["code"] == "size_limit"
        assert api(server, path="/api/telemetry")["executions"] == []
    assert provider.calls == [("describe", "report")]
