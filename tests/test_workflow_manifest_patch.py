"""Installed Merge Patch on a closed operation wire, across host ownership changes."""

from copy import deepcopy
from hashlib import sha256
from importlib.metadata import distribution
import json
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest

from plaina.api import ApiError
from plaina.capture_nodes import capture_definition
from plaina.definitions import ports, text_definition
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.json_merge_patch import patch_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from test_capture_nodes import installed_code, request, rows
from test_host import api, inspect, serving
from test_runtime import add, binding, command, edit, page, put


DOCUMENT = b'{"message":"inventory","options":{"obsolete":true,"region":"west"},"values":[2,3,7]}'
PATCH = {"options": {"obsolete": None, "region": "east"}}
RESULT = {"message": "inventory", "options": {"region": "east"}, "values": [2, 3, 7]}


def tagged(value):
    return {"kind": "json", "value": value}


def closed(**properties):
    return {"type": "object", "additionalProperties": False,
            "properties": properties, "required": list(properties)}


def manifest_type():
    return {**closed(kind={"const": "json"}, value={"$ref": "#/$defs/manifest"}), "$defs": {
        "manifest": closed(message={"type": "string"}, options={"$ref": "#/$defs/options"},
                           values={"type": "array", "items": {"type": "integer"}}),
        "options": closed(region={"type": "string"})}}


class Provider:
    def __init__(self, name):
        self.name = name
        self.calls = []

    def describe(self, operation_id):
        return {"provider_id": self.name, "operation_id": operation_id, "revision": "tool-1",
                "inputs": {"manifest": manifest_type()}, "outputs": {}, "preconditions": closed(),
                "execution": {"behavior": "explicit", "effects": ["local_commit"]},
                "capabilities": {"inspect": False, "cancel": False}}

    def invoke(self, request):
        self.calls.append(request)
        return {"provider_id": self.name, "operation_id": "report", "revision": "native-1",
                "invocation_id": request["invocation_id"], "status": "succeeded",
                "outputs": {}, "error": None, "handle": None}


def test_patch_output_requires_complete_tagged_schema(tmp_path):
    with open_workspace(tmp_path) as runtime:
        code = installed_code(runtime, page(runtime), "plaina.json_merge_patch")
    schema = manifest_type()
    schema["required"].reverse()
    original = deepcopy(schema)
    body = patch_definition(code, output_type=schema)
    schema["$defs"]["options"]["additionalProperties"] = True
    assert ports(body)["value"]["type"] == original
    generic = ports(patch_definition(code))["value"]["type"]
    assert ports(body)["document"]["type"] == ports(body)["patch"]["type"] == generic
    assert body["execution"] == {"behavior": "pure", "effects": []}
    with pytest.raises(TypeError):
        patch_definition(code, original)
    for invalid in (True, {}, closed(message={}), {**original, "required": ["value"]},
                    {**original, "additionalProperties": True}, closed(kind={"const": "text"}, value={}),
                    {**original, "properties": {**original["properties"], "extra": {}}}):
        with pytest.raises(ApiError) as failure:
            patch_definition(code, output_type=invalid)
        assert failure.value.error["code"] == "invalid_declaration"
    for reference in ("#/$defs/absent", "https://example.invalid/manifest"):
        schema["$defs"]["manifest"]["properties"]["options"] = {"$ref": reference}
        with pytest.raises(ApiError) as failure:
            patch_definition(code, output_type=schema)
        assert failure.value.error["code"] == "unsupported_schema"


def wire(runtime, operations):
    receipt = json.loads(distribution("plaina").read_text("direct_url.json"))
    wheel = Path(url2pathname(urlsplit(receipt["url"]).path))
    assert sha256(wheel.read_bytes()).hexdigest() == runtime.describe()["artifact_sha256"]
    root = page(runtime)
    file = command(runtime, "file.create", {"owner": root, "relative_path": "inventory.json",
        "content": DOCUMENT.decode(), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    code = {name: installed_code(runtime, root, "plaina." + name) for name in (
        "capture_nodes", "text", "node_library", "json_merge_patch", "external_nodes")}
    bodies = {name: external_definition(code["external_nodes"], operation, name)
              for name, operation in operations.items()}
    wire_type = ports(bodies["A"])["in.manifest"]["type"]
    bodies.update(capture=capture_definition(code["capture_nodes"], "text"),
                  text=text_definition(code["text"]),
                  decode=node_definition(code["node_library"], "decode_json"),
                  patch=patch_definition(code["json_merge_patch"], output_type=wire_type))
    definitions = {name: put(runtime, body) for name, body in bodies.items()}
    nodes = edit(runtime, root, [
        add("capture", definitions["capture"], {"capture": {"kind": "capture", "value": capture}}),
        add("text", definitions["text"], initial={"text": json.dumps(PATCH)}),
        add("document", definitions["decode"]), add("changes", definitions["decode"]),
        add("patch", definitions["patch"]), add("tool", definitions["A"], {"preconditions": tagged({})}),
        binding(("capture", "value"), ("document", "input")),
        binding(("text", "value"), ("changes", "input")),
        binding(("document", "value"), ("patch", "document")),
        binding(("changes", "value"), ("patch", "patch")),
        binding(("patch", "value"), ("tool", "in.manifest"))])["refs"]
    return root, nodes, definitions, capture


def manifest(runtime, nodes, definitions, capture):
    digest = sha256(DOCUMENT).hexdigest()
    revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
    return {"value": tagged(RESULT), "sources": [
        {"kind": "capture", "ref": capture, "revision": digest, "sha256": digest, "encoding": "utf-8"},
        {"kind": "definition", **definitions["capture"]}, {"kind": "definition", **definitions["decode"]},
        {"kind": "state", "ref": nodes["text"], "revision": revision},
        {"kind": "definition", **definitions["text"]}, {"kind": "definition", **definitions["patch"]}]}


def change(runtime, node, patch):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": json.dumps(patch)}})


def observe(server, path, body, status=200):
    posts = []
    handler = server.RequestHandlerClass

    class Trace(handler):
        def do_POST(self):
            posts.append(self.path)
            super().do_POST()

    server.RequestHandlerClass = Trace
    try:
        result = api(server, "POST", path, body, expected=status)
    finally:
        server.RequestHandlerClass = handler
    assert posts == [path]
    return result


def test_remove_obsolete_manifest_option(tmp_path):
    provider = Provider("A")
    with serving(tmp_path) as server:
        runtime = server.runtime
        _, nodes, definitions, capture = wire(runtime, {"A": ExternalOperation(provider, "report")})
        preview = {"port": {"node": nodes["patch"], "port": "value"}, "frame": None}
        before = rows(runtime)
        assert not before["executions"]
        result = observe(server, "/api/evaluate", preview)
        assert result == manifest(runtime, nodes, definitions, capture)
        assert all(type(item) is int for item in result["value"]["value"]["values"])
        assert rows(runtime) == before
        for invalid in ({"options": {"region": "east"}}, {**PATCH, "later": True},
                        {**PATCH, "message": None}, {**PATCH, "values": [2, 3, True]}):
            change(runtime, nodes["text"], invalid)
            before = rows(runtime)
            refusal = observe(server, "/api/evaluate", preview, 400)
            assert set(refusal) == {"error"} and refusal["error"]["code"] == "invalid_result"
            assert rows(runtime) == before
    assert not provider.calls


def expected_evidence(name, execution, observation, definition):
    route = {"provider_id": name, "operation_id": "report", "invocation_id": execution["object"]}
    invocation = {**route, "expected_revision": "tool-1", "preconditions": {},
                  "inputs": {"manifest": observation}}
    native = {**route, "revision": "native-1", "status": "succeeded", "outputs": {},
              "handle": None, "error": None}
    evidence = {"contract": "plaina.external-operation/1", "request": invocation, "native": native,
                "dispatch": "observed", "error": None}
    return {"value": tagged(evidence), "sources": [*observation["sources"], {"kind": "definition", **definition}]}


def test_patched_request_after_switch(tmp_path):
    providers = {name: Provider(name) for name in ("A", "B")}
    operations = {name: ExternalOperation(provider, "report") for name, provider in providers.items()}
    with serving(tmp_path) as server:
        root, nodes, definitions, capture = wire(server.runtime, operations)
        change(server.runtime, nodes["text"], {**PATCH, "message": None})
        baseline = rows(server.runtime)
    assert not baseline["executions"] and not any(provider.calls for provider in providers.values())

    saved = {}
    with open_workspace(tmp_path, capabilities=operations) as runtime:
        missing = runtime.invoke(request(runtime, nodes["tool"], "missing-message"))
        assert missing["disposition"] == "rejected" and missing["refs"] == {}
        assert missing["error"]["code"] == "invalid_result"
        change(runtime, nodes["text"], {**PATCH, "later": 1})
        bad = request(runtime, nodes["tool"], "unexpected-member")
        rejected = runtime.invoke(bad)
        assert rejected["disposition"] == "rejected" and rejected["refs"] == {}
        assert rejected["error"]["code"] == "invalid_result"
        refused = rows(runtime)
        for table in ("executions", "source_files", "source_captures", "source_pending"):
            assert refused[table] == baseline[table]
        change(runtime, nodes["text"], PATCH)
        observation = manifest(runtime, nodes, definitions, capture)
        assert runtime.invoke(bad) == rejected
        assert not any(provider.calls for provider in providers.values())
        for name, provider in providers.items():
            if name == "B":
                edit(runtime, root, [{"kind": "adopt", "child": "tool", "definition": definitions[name]}])
            assert not provider.calls
            play = request(runtime, nodes["tool"], "play-" + name)
            receipt = runtime.invoke(play)
            assert receipt["disposition"] == "accepted", receipt
            execution = receipt["refs"]["execution"]
            expected = expected_evidence(name, execution, observation, definitions[name])
            assert provider.calls == [expected["value"]["value"]["request"]]
            received = provider.calls[0]["inputs"]["manifest"]["value"]["value"]
            assert all(type(item) is int for item in received["values"])
            body = runtime.inspect(execution)["body"]
            assert body["status"] == "succeeded" and body["definition"] == definitions[name]
            assert body["inputs"] == {
                "in.manifest": observation, "preconditions": {"value": tagged({}), "sources": []},
                "binding": {"value": tagged({"capability": name, "description": provider.describe("report")}),
                            "sources": []}}
            assert body["outputs"] == {"evidence": expected}
            saved[name] = (play, receipt, body, expected)
        change(runtime, nodes["text"], {"options": {"obsolete": None, "region": "north"}})
        assert runtime.evaluate({"node": nodes["patch"], "port": "value"})["value"] == tagged(
            {**RESULT, "options": {"region": "north"}})
        before = rows(runtime)
        assert len(before["executions"]) == 2
        for play, receipt, _, _ in saved.values():
            assert runtime.invoke(play) == receipt
        assert rows(runtime) == before

    with serving(tmp_path) as server:
        before = rows(server.runtime)
        for name, (_, receipt, body, expected) in saved.items():
            execution = receipt["refs"]["execution"]
            assert observe(server, "/api/read", {
                "kind": "execution_output", "execution": execution, "port": "evidence"}) == expected
            assert inspect(server, execution)["body"] == body
            assert providers[name].calls == [expected["value"]["value"]["request"]]
        rejection = observe(server, "/api/read", {"kind": "command_receipt",
                            "workspace": root["workspace"], "command_id": bad["id"]})
        assert rejection["value"]["value"]["receipt"] == {
            "command_id": bad["id"], "cursor": rejected["cursor"], "disposition": "rejected",
            "refs": {}, "error_code": "invalid_result"}
        assert rows(server.runtime) == before
