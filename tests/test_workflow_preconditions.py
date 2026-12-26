"""Current captured overrides, explicit provider runs and reopened evidence."""

from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace

import pytest

from plaina.api import ApiError
from plaina.capture_nodes import capture_definition
from plaina.definitions import ports
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.json_overlay import overlay_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from test_capture_nodes import installed_code, json_value
from test_host import api, command as host_command, inspect
from test_runtime import add, binding, command, edit, page, put, submit
from test_saved_output_schema_wire import recorded_host


PRECONDITIONS = {
    "type": "object", "required": ["approved"], "additionalProperties": False,
    "$defs": {"approval": {"const": True}},
    "properties": {"approved": {"$ref": "#/$defs/approval"}, "ticket": {"type": "string"}},
}
APPROVED = b'{"approved":true}'


class Provider:
    preconditions = PRECONDITIONS

    def __init__(self, name, revision):
        self.identity = "fixture." + name
        self.revision = revision
        self.authorized = True
        self.calls = []

    def describe(self, operation_id):
        return {"provider_id": self.identity, "operation_id": operation_id,
                "revision": self.revision, "inputs": {}, "outputs": {},
                "preconditions": self.preconditions,
                "execution": {"behavior": "explicit", "effects": ["local_commit"]},
                "capabilities": {"inspect": False, "cancel": False}}

    def invoke(self, request):
        self.calls.append(deepcopy(request))
        return {"provider_id": self.identity, "operation_id": "apply",
                "invocation_id": request["invocation_id"], "revision": self.revision,
                "handle": None, "status": "succeeded" if self.authorized else "failed",
                "outputs": {} if self.authorized else None,
                "error": None if self.authorized else {
                    "code": "conflict", "message": "Native authorization changed",
                    "refs": [], "evidence": []}}


def test_only_output_pins_the_complete_detached_schema():
    pin = {"type": "object", "required": ["value", "kind"], "additionalProperties": False,
           "$defs": {"approval": {"const": True}},
           "properties": {"kind": {"const": "json"}, "value": {"type": "object",
               "properties": {"approved": {"$ref": "#/$defs/approval"}}}}}
    expected = overlay_definition({})
    ports(expected)["value"]["type"] = deepcopy(pin)
    actual = overlay_definition({}, value_schema=pin)
    pin["$defs"]["approval"]["const"] = False
    assert actual == expected

    for malformed in (True, PRECONDITIONS, {**pin, "required": ["kind"]},
                      {**pin, "additionalProperties": True},
                      {**pin, "properties": {**pin["properties"], "extra": {}}},
                      {**pin, "properties": {"kind": {"const": "text"}, "value": {}}}):
        with pytest.raises(ApiError) as failure:
            overlay_definition({}, value_schema=malformed)
        assert failure.value.error["code"] == "invalid_declaration"
    for definitions in ({}, {"approval": {"unsupported": True}}):
        with pytest.raises(ApiError) as failure:
            overlay_definition({}, value_schema={**pin, "$defs": definitions})
        assert failure.value.error["code"] == "unsupported_schema"


def test_provider_references_must_target_checked_schemas(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        adapter = installed_code(runtime, page(runtime), "plaina.external_nodes")
    provider = Provider("first", "v1")

    def pin_for(preconditions):
        provider.preconditions = preconditions
        operation = ExternalOperation(provider, "apply")
        return ports(external_definition(adapter, operation, "first"))["preconditions"]["type"]

    rule = {"type": "object", "required": ["approved"],
            "properties": {"approved": {"const": True}}, "unevaluatedProperties": False}
    definitions = {"policy": {"const": rule}, "approval/~": {"const": True}}
    for preconditions in (
            {"$defs": definitions, "$ref": "#/$defs/policy/const"},
            {"$defs": definitions, "properties": {"approved": {"$ref": "#/$defs"}}}):
        pin = pin_for(preconditions)
        with pytest.raises(ApiError) as failure:
            overlay_definition({}, value_schema=pin)
        assert failure.value.error["code"] == "unsupported_schema"

    pin = pin_for({"$defs": definitions, "properties": {"approved": {"$ref": "#/$defs/approval~1~0"}}})
    assert ports(overlay_definition({}, value_schema=pin))["value"]["type"] == pin


def capture(runtime, file):
    return command(runtime, "source.capture", {"file": file})["refs"]["capture"]


def settings(ref):
    return {"capture": {"kind": "capture", "value": ref}}


def wire(server, manifest):
    runtime = server.runtime
    root = page(runtime)
    providers = {"first": Provider("first", "v1"), "second": Provider("second", "v2")}
    operations = {name: ExternalOperation(provider, "apply") for name, provider in providers.items()}
    adapter = installed_code(runtime, root, "plaina.external_nodes")
    definitions = {name: put(runtime, external_definition(adapter, operation, name))
                   for name, operation in operations.items()}
    consumer = inspect(server, definitions["first"]["ref"])["body"]
    pin = ports(consumer)["preconditions"]["type"]
    definitions["overlay"] = put(runtime, overlay_definition(
        installed_code(runtime, root, "plaina.json_overlay"), value_schema=pin))
    definitions["text"] = put(runtime, capture_definition(
        installed_code(runtime, root, "plaina.capture_nodes"), "text"))
    definitions["decode"] = put(runtime, node_definition(
        installed_code(runtime, root, "plaina.node_library"), "decode_json"))
    manifest.write_bytes(APPROVED)
    file = command(runtime, "file.reference", {"owner": root, "path": str(manifest)})["refs"]["file"]
    original = capture(runtime, file)
    edits = [add("text", definitions["text"], settings(original)),
             add("decode", definitions["decode"]),
             add("overlay", definitions["overlay"], {"base": json_value({"approved": False})}),
             add("provider", definitions["first"]),
             binding(("text", "value"), ("decode", "input")),
             binding(("decode", "value"), ("overlay", "overrides")),
             binding(("overlay", "value"), ("provider", "preconditions"))]
    nodes = host_command(server, "graph.edit", {"composition": root, "edits": edits,
        "expected_revision": inspect(server, root)["body"]["graph_revision"]})["refs"]
    return SimpleNamespace(root=root, nodes=nodes, definitions=definitions, pin=pin,
                           manifest=manifest, file=file, original=original,
                           providers=providers, operations=operations)


def replace_manifest(runtime, graph, data):
    graph.manifest.write_bytes(data)
    ref = capture(runtime, graph.file)
    edit(runtime, graph.root, [{"kind": "settings", "child": "text", "settings": settings(ref)}])
    return ref


def preview(server, graph, status=200):
    return api(server, "POST", "/api/evaluate", {
        "port": {"node": graph.nodes["overlay"], "port": "value"}, "frame": None}, status)


def test_precondition_preview_and_correction(tmp_path, monkeypatch):
    with recorded_host(tmp_path / "workspace", monkeypatch) as (server, paths):
        graph = wire(server, tmp_path / "manifest.json")
        paths.clear()
        initial = preview(server, graph)
        assert initial["value"] == json_value({"approved": True})
        assert initial["value"]["value"]["approved"] is True
        for data in (b'{"approved":false}', b'{"approved":1}'):
            replace_manifest(server.runtime, graph, data)
            assert preview(server, graph, 400)["error"]["code"] == "invalid_result"
        graph.manifest.write_bytes(APPROVED)
        assert preview(server, graph, 400)["error"]["code"] == "invalid_result"
        replace_manifest(server.runtime, graph, APPROVED)
        assert preview(server, graph)["value"] == initial["value"]
        assert paths == ["/api/evaluate"] * 5
        assert api(server, path="/api/telemetry")["executions"] == []
        assert not any(provider.calls for provider in graph.providers.values())


def test_pin_survives_provider_change(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    with recorded_host(workspace, monkeypatch) as (server, paths):
        graph = wire(server, tmp_path / "manifest.json")
        paths.clear()
        assert preview(server, graph)["value"]["value"]["approved"] is True
        assert paths == ["/api/evaluate"]

    changed = b'{"approved":true,"ticket":"next"}'
    with open_workspace(workspace, capabilities=graph.operations) as runtime:
        target = graph.nodes["provider"]
        first = submit(runtime, target, "run-first")["refs"]["execution"]
        original = runtime.read({"kind": "execution_output", "execution": first, "port": "evidence"})
        edit(runtime, graph.root, [{"kind": "adopt", "child": "provider",
                                    "definition": graph.definitions["second"]}])
        current = replace_manifest(runtime, graph, changed)
        assert runtime.evaluate({"node": graph.nodes["overlay"], "port": "value"})[
            "value"] == json_value({"approved": True, "ticket": "next"})
        graph.providers["second"].authorized = False
        second = submit(runtime, target, "run-second")["refs"]["execution"]

    graph.manifest.unlink()
    with recorded_host(workspace, monkeypatch) as (server, paths):
        overlay = inspect(server, graph.definitions["overlay"]["ref"])["body"]
        assert ports(overlay)["value"]["type"] == graph.pin
        for name, revision, execution, ref, data, expected in (
                ("first", "v1", first, graph.original, APPROVED, {"approved": True}),
                ("second", "v2", second, current, changed, {"approved": True, "ticket": "next"})):
            request = {"provider_id": "fixture." + name, "operation_id": "apply",
                       "expected_revision": revision, "invocation_id": execution["object"],
                       "inputs": {}, "preconditions": expected}
            assert graph.providers[name].calls == [request]
            assert graph.providers[name].calls[0]["preconditions"]["approved"] is True
            body = inspect(server, execution)["body"]
            assert body["definition"] == graph.definitions[name]
            assert body["status"] == "succeeded"
            digest = sha256(data).hexdigest()
            sources = [{"kind": "capture", "ref": ref, "revision": digest,
                        "sha256": digest, "encoding": "utf-8"}] + [
                {"kind": "definition", **graph.definitions[key]} for key in ("text", "decode", "overlay")]
            admitted = body["inputs"]["preconditions"]
            assert admitted == {"value": json_value(expected), "sources": sources}
            assert admitted["value"]["value"]["approved"] is True
            saved = api(server, "POST", "/api/read", {"kind": "execution_output",
                        "execution": execution, "port": "evidence"})
            evidence = saved["value"]["value"]
            assert evidence["request"] == request and evidence["dispatch"] == "observed"
            if name == "first":
                assert saved == original
                assert evidence["native"]["status"] == "succeeded"
            else:
                assert evidence["native"]["status"] == "failed"
                assert evidence["native"]["error"]["code"] == "conflict"
        assert "/api/command" not in paths
