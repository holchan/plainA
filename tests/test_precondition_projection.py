"""Project an editable capture into the example operation, then read saved evidence."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

import pytest

from plaina import capture_nodes, external_nodes, json_pick, node_library
from plaina.api import ApiError
from plaina.external_operations import ExternalOperation
from plaina.run_history import RunHistory
from plaina.runtime import open_workspace
from test_external_workflow import workflow
from test_host import request, serving
from test_runtime import add, binding, command, edit, put


def tagged(value):
    return {"kind": "json", "value": value}


def port_type(body, name):
    return next(port["type"] for port in body["ports"] if port["id"] == name)


def test_output_schema_is_detached_and_keeps_local_references():
    schema = {"type": "object", "required": ["value", "kind"], "additionalProperties": False,
              "$defs": {"payload": {"type": "object", "properties": {
                  "approved": {"$ref": "#/$defs/allowed"}}}, "allowed": {"const": True}},
              "properties": {"kind": {"const": "json"}, "value": {"$ref": "#/$defs/payload"}}}
    expected = deepcopy(schema)
    body = json_pick.pick_definition({}, output_type=schema)
    schema["$defs"]["allowed"]["const"] = False
    assert port_type(body, "value") == expected
    generic = port_type(json_pick.pick_definition({}), "value")
    assert port_type(body, "input") == port_type(body, "keys") == generic
    assert generic["properties"]["value"] == {}

    for invalid in (True, {}, workflow.PRECONDITIONS,
                    {**expected, "required": ["value"]},
                    {**expected, "additionalProperties": True},
                    {**expected, "properties": {"kind": {"const": "text"}, "value": {}}},
                    {**expected, "properties": {**expected["properties"], "extra": {}}}):
        with pytest.raises(ApiError) as failure:
            json_pick.pick_definition({}, output_type=invalid)
        assert failure.value.error["code"] == "invalid_declaration"
    for unresolved in (expected["$defs"]["payload"], {**expected, "$defs": {}}):
        with pytest.raises(ApiError) as failure:
            json_pick.pick_definition({}, output_type=unresolved)
        assert failure.value.error["code"] == "unsupported_schema"


class CountingReport(workflow.ImmediateReport):
    def __init__(self, directory):
        super().__init__(directory)
        self.invocations = []
        self.inspections = []
        self.cancellations = []

    def invoke(self, request):
        self.invocations.append(deepcopy(request))
        return super().invoke(request)

    def inspect(self, request):
        self.inspections.append(request)

    def cancel(self, request):
        self.cancellations.append(request)


def code(runtime, module):
    path = Path(module.__file__).resolve()
    source = Path(__file__).resolve().parents[1] / "src" / "plaina" / path.name
    data = path.read_bytes()
    assert path != source and data == source.read_bytes()
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Run against a scratch-installed candidate wheel"
    capture = runtime.sources.retain(data)
    return {"source": capture, "sha256": sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def publish(runtime, operation):
    report = external_nodes.external_definition(code(runtime, external_nodes), operation, "immediate")
    published = put(runtime, report)
    schema = port_type(runtime.inspect(published["ref"])["body"], "preconditions")
    pick = json_pick.pick_definition(code(runtime, json_pick), output_type=schema)
    bodies = {"report": report, "pick": pick,
              "text": capture_nodes.capture_definition(code(runtime, capture_nodes), "text"),
              "decode": node_library.node_definition(code(runtime, node_library), "decode_json")}
    definitions = {"report": published}
    for name, body in bodies.items():
        if name != "report":
            definitions[name] = put(runtime, body)
        encoded = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        assert definitions[name]["revision"] == "definition-" + sha256(encoded).hexdigest()
    return definitions, bodies


def capture_settings(ref):
    return {"capture": {"kind": "capture", "value": ref}}


def capture_source(ref, data):
    digest = sha256(data).hexdigest()
    return {"kind": "capture", "ref": ref, "revision": digest, "sha256": digest, "encoding": "utf-8"}


def test_pick_only_declared_preconditions_from_manifest(tmp_path):
    path, workspace = tmp_path / "manifest.json", tmp_path / "workspace"
    provider = CountingReport(tmp_path / "provider")
    operation = ExternalOperation(provider, "sum")
    manifest = tagged({"message": "Quarterly report", "values": [7, 4]})
    captures, refusals = [], []
    with open_workspace(workspace, capabilities={"immediate": operation}) as runtime:
        root = command(runtime, "composition.create", {"name": "Report"})["refs"]["composition"]
        definitions, bodies = publish(runtime, operation)
        path.write_bytes(b'{"notes":"draft"}')
        file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]

        def capture():
            ref = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
            captures.append((ref, path.read_bytes()))
            return ref

        nodes = edit(runtime, root, [
            add("text", definitions["text"], capture_settings(capture())),
            add("decode", definitions["decode"]),
            add("pick", definitions["pick"], {"keys": tagged(["approved"])}),
            add("report", definitions["report"]),
            binding(("text", "value"), ("decode", "input")),
            binding(("decode", "value"), ("pick", "input")),
            binding(("pick", "value"), ("report", "preconditions")),
        ])["refs"]
        preview = {"node": nodes["pick"], "port": "value"}
        args = {"target": {"node": nodes["report"], "port": "run"}, "parent": None,
                "expected_definition": definitions["report"]["revision"], "inputs": {"in.manifest": manifest}}
        for identity, error, correction in (
                ("missing", "invalid_selection", b'{"approved":false,"notes":"draft"}'),
                ("denied", "invalid_result", b'{"approved":true,"notes":"draft"}')):
            assert runtime.evaluate(preview)["error"]["code"] == error
            receipt = runtime.invoke({"id": identity, "op": "execution.submit", "args": args})
            assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
            assert receipt["error"]["code"] == error
            refusals.append(receipt)
            path.write_bytes(correction)
            assert runtime.evaluate(preview)["error"]["code"] == error
            edit(runtime, root, [{"kind": "settings", "child": "text",
                                  "settings": capture_settings(capture())}])

        sources = [capture_source(*captures[-1])] + [
            {"kind": "definition", **definitions[name]} for name in ("text", "decode", "pick")]
        projected = {"value": tagged({"approved": True}), "sources": sources}
        assert runtime.evaluate(preview) == projected
        assert provider.invocations == provider.inspections == provider.cancellations == []
        accepted = command(runtime, "execution.submit", args, "report-approved")
        execution = accepted["refs"]["execution"]
        snapshot = runtime.inspect(execution)
        assert snapshot["body"]["status"] == "succeeded"
        assert snapshot["body"]["dispatch"] == "observed"

    path.unlink()
    manifest_input = {"value": manifest, "sources": []}
    route = {"provider_id": "fixture.immediate", "operation_id": "sum", "invocation_id": execution["object"]}
    expected_request = {**route, "expected_revision": "tool-1", "preconditions": {"approved": True},
                        "inputs": {"manifest": manifest_input}}
    report = {"value": tagged({"message": "Quarterly report", "total": 11}), "sources": []}
    native = {**route, "revision": "native-1", "handle": None, "status": "succeeded",
              "outputs": {"report": report}, "error": None}
    evidence = {"contract": "plaina.external-operation/1", "request": expected_request,
                "dispatch": "observed", "native": native, "error": None}
    lineage = sources + [{"kind": "definition", **definitions["report"]}]
    expected = {"value": tagged(evidence), "sources": lineage}
    with serving(workspace) as server:
        runtime = server.runtime
        assert runtime.inspect(execution) == snapshot
        assert snapshot["body"]["definition"] == definitions["report"]
        assert snapshot["body"]["inputs"] == {
            "binding": {"value": bodies["report"]["defaults"]["binding"], "sources": []},
            "in.manifest": manifest_input, "preconditions": projected}
        assert snapshot["body"]["outputs"] == {
            "evidence": expected, "out.report": {**report, "sources": lineage}}
        for name, definition in definitions.items():
            stored = runtime.inspect(definition["ref"])
            assert stored["revision"] == definition["revision"] and stored["body"] == bodies[name]
            retained = stored["body"]["implementation"]["code"]
            assert retained["artifact_sha256"] == runtime.describe()["artifact_sha256"]
            source = runtime.read({"kind": "capture", "capture": retained["source"]})
            assert sha256(source["value"]["value"].encode()).hexdigest() == retained["sha256"]
        for ref, data in captures:
            assert runtime.read({"kind": "capture", "capture": ref}) == {
                "value": {"kind": "text", "value": data.decode()}, "sources": [capture_source(ref, data)]}
        for receipt in refusals:
            assert RunHistory(runtime.workspace).receipt(receipt["command_id"]) == {
                "command_id": receipt["command_id"], "cursor": receipt["cursor"], "refs": {},
                "disposition": "rejected", "error_code": receipt["error"]["code"]}

        posts = []

        class Trace(server.RequestHandlerClass):
            def do_POST(self):
                posts.append(self.path)
                super().do_POST()

        server.RequestHandlerClass = Trace
        status, headers, data = request(server, "POST", "/api/read", {
            "kind": "execution_output", "execution": execution, "port": "evidence"})
        assert status == 200 and headers["Content-Type"] == "application/json; charset=utf-8"
        assert json.loads(data) == expected
        assert b'"approved":true' in data and b'fixture.immediate' in data and b'notes' not in data
    assert posts == ["/api/read"]
    assert provider.invocations == [expected_request]
    assert provider.inspections == provider.cancellations == []
    journal = (provider.directory / "calls.jsonl").read_text(encoding="utf-8")
    assert [json.loads(line) for line in journal.splitlines()] == [expected_request]
