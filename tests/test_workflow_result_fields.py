"""Typed result selection through an installed Runtime, SQLite and loopback HTTP."""

from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

import pytest

from plaina import capture_nodes, external_nodes, json_pick, node_library, saved_outputs
from plaina.api import ApiError
from plaina.definitions import ports
from plaina.external_operations import ExternalOperation
from plaina.run_history import RunHistory
from plaina.runtime import open_workspace
from test_host import api, command, serving
from test_root_entry_action import installed_code
from test_run_history import durable_rows
from test_runtime import (EMPTY_STATE, JSON, add, binding, definition, edit, port,
                          put, saved, submit)


def tagged(value):
    return {"kind": "json", "value": value}


def evidence_type():
    return {**deepcopy(JSON), "$defs": {"payload": {"type": "object"}},
            "properties": {"kind": {"const": "json"}, "value": {"$ref": "#/$defs/payload"}}}


def test_port_types_are_independent_detached_and_keep_local_references():
    schema = evidence_type()
    expected = deepcopy(schema)
    generic = json_pick.pick_definition({})
    declared = json_pick.pick_definition({}, input_type=schema)
    expected_body = deepcopy(generic)
    expected_body["ports"][0]["type"] = expected
    assert declared == expected_body
    both = json_pick.pick_definition({}, input_type=schema, output_type=schema)
    schema["$defs"]["payload"]["type"] = "string"
    assert ports(declared)["input"]["type"] == expected
    assert ports(both)["input"]["type"] == ports(both)["value"]["type"] == expected
    assert ports(both)["keys"]["type"] == JSON
    assert json_pick.pick_definition({}) == generic


@pytest.mark.parametrize("argument", ["input_type", "output_type"])
def test_invalid_port_schema_reports_a_neutral_or_correct_direction(argument):
    wrong_tag = {**deepcopy(JSON), "properties": {"kind": {"const": "text"}, "value": {}}}
    extra = deepcopy(JSON)
    extra["properties"]["extra"] = {}
    for schema in (True, {}, wrong_tag, extra, {**JSON, "required": ["value"]},
                   {**JSON, "additionalProperties": True}):
        with pytest.raises(ApiError) as failure:
            json_pick.pick_definition({}, **{argument: schema})
        assert failure.value.error["code"] == "invalid_declaration"
        message = failure.value.error["message"]
        assert "Pick port requires" in message or argument.removesuffix("_type") in message
    unresolved = evidence_type()
    unresolved["$defs"] = {}
    with pytest.raises(ApiError) as failure:
        json_pick.pick_definition({}, **{argument: unresolved})
    assert failure.value.error["code"] == "unsupported_schema"


class ReportProvider:
    def __init__(self):
        self.calls, self.inspections, self.cancellations = [], [], []

    def describe(self, operation_id):
        assert operation_id == "report"
        return {"provider_id": "fixture.report", "operation_id": "report", "revision": "v1",
                "inputs": {"manifest": JSON}, "outputs": {}, "preconditions": {"type": "object"},
                "execution": {"behavior": "explicit", "effects": ["local_commit"]},
                "capabilities": {"inspect": True, "cancel": True}}

    def invoke(self, request):
        self.calls.append(deepcopy(request))
        return {"provider_id": "fixture.report", "operation_id": "report", "revision": "native-1",
                "invocation_id": request["invocation_id"], "status": "accepted",
                "handle": {"job": "J7"}, "outputs": None, "error": None}

    def inspect(self, request):
        self.inspections.append(deepcopy(request))
        raise AssertionError("Selection must not inspect the provider")

    def cancel(self, request):
        self.cancellations.append(deepcopy(request))
        raise AssertionError("Selection must not cancel the provider")


@contextmanager
def recorded_host(workspace):
    with serving(workspace) as server:
        paths = []

        class Trace(server.RequestHandlerClass):
            def do_POST(self):
                paths.append(self.path)
                super().do_POST()

        server.RequestHandlerClass = Trace
        yield server, paths


def prepare(workspace, operation):
    with recorded_host(workspace) as (server, paths):
        runtime = server.runtime
        artifact = api(server)["artifact_sha256"]
        assert artifact and len(artifact) == 64
        root = command(server, "composition.create", {"name": "Selected report"})["refs"]["composition"]
        modules = {"provider": external_nodes, "pick": json_pick,
                   "encode": node_library, "saved": saved_outputs, "source": capture_nodes}
        codes = {name: installed_code(runtime, root, module) for name, module in modules.items()}
        bodies = {"provider": external_nodes.external_definition(codes["provider"], operation, "report")}
        definitions = {"provider": put(runtime, bodies["provider"])}
        published = runtime.inspect(definitions["provider"]["ref"])["body"]
        result_type = ports(published)["evidence"]["type"]
        bodies.update(pick=json_pick.pick_definition(codes["pick"], input_type=result_type),
                      encode=node_library.node_definition(codes["encode"], "encode_json"),
                      source=capture_nodes.capture_definition(codes["source"], "text"),
                      decode=node_library.node_definition(codes["encode"], "decode_json"))
        definitions.update({name: put(runtime, bodies[name]) for name in ("pick", "encode", "source", "decode")})
        path = workspace.parent / "request.json"
        path.write_bytes(b'{"private-note":"original only"}')
        file = command(server, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
        capture = command(server, "source.capture", {"file": file})["refs"]["capture"]
        settings = {"provider": {"preconditions": tagged({})},
                    "source": {"capture": {"kind": "capture", "value": capture}},
                    "pick": {"keys": tagged(["dispatch", "native"])}}
        body = {"ports": [port("run", "in", action=True), port("selected", schema=JSON),
                           port("report")], "defaults": {}, "state": EMPTY_STATE,
                "execution": {"behavior": "explicit", "effects": ["local_read", "local_commit"]},
                "implementation": {"kind": "composition", "children": [
                    add(name, definitions[name], settings.get(name))["child"] for name in definitions],
                    "bindings": [binding(("provider", "evidence"), ("pick", "input"), read="result")["binding"],
                                 binding(("pick", "value"), ("encode", "input"))["binding"],
                                 binding(("source", "value"), ("decode", "input"))["binding"],
                                 binding(("decode", "value"), ("provider", "in.manifest"))["binding"]],
                    "actions": [{"edge": edge, "source": {"child": source, "port": output},
                                 "target": {"child": target, "port": "run"}, "gate": None}
                                for edge, source, output, target in (
                                    ("produce", "$entry", "run", "provider"),
                                    ("encode", "provider", "$succeeded", "encode"))],
                    "exposed": {name: [{"source": {"child": child, "port": "value"},
                                         "read": read, "gate": None}]
                                for name, child, read in (("selected", "pick", "current"),
                                                          ("report", "encode", "result"))}}}
        generic = put(runtime, json_pick.pick_definition(codes["pick"]))
        incompatible = deepcopy(body)
        incompatible["implementation"]["children"][1]["definition"] = generic
        refused = command(server, "definition.put", {"body": incompatible}, expected=400)
        assert refused["error"]["code"] == "invalid_declaration"
        definitions["workflow"] = put(runtime, body)
        bodies["workflow"] = body
        for name, declared in definitions.items():
            encoded = json.dumps(bodies[name], sort_keys=True, separators=(",", ":")).encode()
            assert declared["revision"] == "definition-" + sha256(encoded).hexdigest()
        node = edit(runtime, root, [add("workflow", definitions["workflow"])])["refs"]["workflow"]
        children = runtime.inspect(node)["body"]["children"]
        for name, code in codes.items():
            assert code["artifact_sha256"] == artifact
            data = Path(modules[name].__file__).read_bytes()
            retained = runtime.read({"kind": "capture", "capture": code["source"]})
            assert retained["value"]["value"].encode() == data
            assert sha256(data).hexdigest() == code["sha256"]
        path.unlink()
    return root, node, children, definitions, bodies, codes, result_type, capture


def test_result_needs_frame(tmp_path):
    workspace = tmp_path / "workspace"
    provider = ReportProvider()
    _, node, children, _, _, _, _, _ = prepare(workspace, ExternalOperation(provider, "report"))
    with recorded_host(workspace) as (server, paths):
        before = durable_rows(server.runtime.workspace.database)
        for target, output in ((children["pick"], "value"), (node, "selected")):
            paths.clear()
            refused = api(server, "POST", "/api/evaluate", {
                "port": {"node": target, "port": output}, "frame": None}, expected=400)
            assert refused["error"]["code"] == "activation_required"
            assert paths == ["/api/evaluate"]
        assert durable_rows(server.runtime.workspace.database) == before
    assert provider.calls == provider.inspections == provider.cancellations == []


def test_selected_result_survives_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    provider = ReportProvider()
    operation = ExternalOperation(provider, "report")
    root, node, children, definitions, bodies, codes, result_type, capture = prepare(workspace, operation)
    assert provider.calls == provider.inspections == provider.cancellations == []
    with open_workspace(workspace, capabilities={"report": operation}) as runtime:
        receipt = submit(runtime, node, "selected-report")
        execution = receipt["refs"]["execution"]
        snapshot = runtime.inspect(execution)
        assert snapshot["body"]["status"] == "succeeded"
        records = RunHistory(runtime.workspace).page(parent=execution)["records"]
        produced = next(record["ref"] for record in records if record["target"]["node"] == children["provider"])
        encoded = next(record["ref"] for record in records if record["target"]["node"] == children["encode"])
        assert len(records) == 2
        digest = sha256(b'{"private-note":"original only"}').hexdigest()
        upstream = [{"kind": "capture", "ref": capture, "revision": digest,
                     "sha256": digest, "encoding": "utf-8"}] + [
            {"kind": "definition", **definitions[name]} for name in ("source", "decode")]
        original_request = {"provider_id": "fixture.report", "operation_id": "report",
            "invocation_id": produced["object"], "expected_revision": "v1", "preconditions": {},
            "inputs": {"manifest": {"value": tagged({"private-note": "original only"}), "sources": upstream}}}
        native = {"provider_id": "fixture.report", "operation_id": "report", "revision": "native-1",
            "invocation_id": produced["object"], "status": "accepted", "handle": {"job": "J7"},
            "outputs": None, "error": None}
        selected = {"dispatch": "observed", "native": native}
        original_value = {"contract": "plaina.external-operation/1", "request": original_request,
                          **selected, "error": None}
        sources = [{"kind": "definition", **definitions[name]} for name in ("provider", "pick", "encode", "workflow")]
        original = {"value": tagged(original_value), "sources": upstream + sources[:1]}
        picked = {"value": tagged(selected), "sources": upstream + sources[:2]}
        encoded_value = {"kind": "text", "value": json.dumps(selected, ensure_ascii=False, separators=(",", ":"), sort_keys=True)}
        producer = runtime.inspect(produced)["body"]
        assert producer["inputs"] == {
            "binding": {"value": bodies["provider"]["defaults"]["binding"], "sources": []},
            "preconditions": {"value": tagged({}), "sources": []},
            "in.manifest": original_request["inputs"]["manifest"]}
        assert producer["definition"] == definitions["provider"]
        assert producer["outputs"] == {"evidence": original}
        encoder = runtime.inspect(encoded)["body"]
        assert encoder["definition"] == definitions["encode"]
        assert encoder["inputs"] == {"input": picked}
        assert encoder["outputs"] == {"value": {"value": encoded_value, "sources": upstream + sources[:3]}}
        expected = {"value": tagged(selected), "sources": [*upstream, *sources[:2], sources[3]]}
        assert snapshot["body"]["definition"] == definitions["workflow"]
        assert snapshot["body"]["inputs"] == {}
        assert snapshot["body"]["outputs"] == {"selected": expected,
            "report": {"value": encoded_value, "sources": upstream + sources}}
        recoveries = recover_saved(runtime, root, produced, original, selected, codes, result_type, tmp_path)
        final_cursor = runtime.inspect(root)["cursor"]
    with recorded_host(workspace) as (server, paths):
        before = durable_rows(server.runtime.workspace.database)
        paths.clear()
        actual = api(server, "POST", "/api/read", {"kind": "execution_output", "execution": execution, "port": "selected"})
        assert paths == ["/api/read"]
        assert actual == expected and set(actual["value"]["value"]) == {"dispatch", "native"}
        assert "request" not in actual["value"]["value"]
        assert actual["value"]["value"]["native"]["handle"] == {"job": "J7"}
        paths.clear()
        assert api(server, "POST", "/api/read", {"kind": "execution_output", "execution": produced, "port": "evidence"}) == original
        assert paths == ["/api/read"]
        assert server.runtime.inspect(execution) == {**snapshot, "cursor": final_cursor}
        for ref, body in recoveries:
            assert server.runtime.inspect(ref)["body"] == body
        assert durable_rows(server.runtime.workspace.database) == before
    assert provider.calls == [original_request]
    assert provider.inspections == provider.cancellations == []


def recover_saved(runtime, root, produced, original, selected, codes, result_type, tmp_path):
    reader = put(runtime, saved_outputs.saved_output_definition(codes["saved"], "json", value_schema=result_type))
    pick = put(runtime, json_pick.pick_definition(codes["pick"], input_type=result_type))
    nodes = edit(runtime, root, [
        add("saved", reader, {"request": tagged({"execution": produced, "port": "evidence"})}),
        add("recover", pick), binding(("saved", "value"), ("recover", "input"))])["refs"]
    source = {"value": original["value"], "sources": original["sources"] + [{"kind": "definition", **reader}]}
    failures = []
    for identity, keys in (("absent", ["missing"]), ("duplicate", ["native", "native"])):
        receipt = submit(runtime, nodes["recover"], identity, {"keys": tagged(keys)})
        body = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert body["status"] == "failed" and body["outputs"] is None
        assert body["error"]["code"] == "invalid_selection"
        assert body["definition"] == pick
        assert body["inputs"] == {"input": source, "keys": {"value": tagged(keys), "sources": []}}
        failures.append((receipt["refs"]["execution"], body))
    fixed = submit(runtime, nodes["recover"], "corrected", {"keys": tagged(["dispatch", "native"])})
    corrected = runtime.inspect(fixed["refs"]["execution"])["body"]
    assert corrected["status"] == "succeeded" and corrected["definition"] == pick
    assert corrected["inputs"] == {"input": source,
        "keys": {"value": tagged(["dispatch", "native"]), "sources": []}}
    assert saved(runtime, fixed) == {"value": tagged(selected),
        "sources": source["sources"] + [{"kind": "definition", **pick}]}
    pinned = {**deepcopy(JSON), "properties": {"kind": {"const": "json"}, "value": {
        "type": "object", "required": ["dispatch"], "additionalProperties": False,
        "properties": {"dispatch": {"const": "unobserved"}}}}}
    bad = put(runtime, json_pick.pick_definition(codes["pick"], input_type=result_type, output_type=pinned))
    sink = tmp_path / "writer.json"
    sink.write_text("untouched", encoding="utf-8")
    writer = definition(runtime, runtime.sources, '''
import json
from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    Path(path).write_text(json.dumps(inputs["input"]["value"]["value"]), encoding="utf-8")
    return {}
''', [port("input", "in", schema=pinned), port("run", "in", action=True)],
        behavior="explicit", effects=["local_commit"])
    more = edit(runtime, root, [add("bad", bad, {"keys": tagged(["dispatch"])}),
        add("writer", writer, {"path": str(sink)}),
        binding(("saved", "value"), ("bad", "input")),
        binding(("bad", "value"), ("writer", "input"))])["refs"]
    refused = runtime.invoke({"id": "bad-output", "op": "execution.submit", "args": {
        "target": {"node": more["writer"], "port": "run"}, "expected_definition": writer["revision"],
        "inputs": {}, "parent": None}})
    assert refused["disposition"] == "rejected" and refused["refs"] == {}
    assert refused["error"]["code"] == "invalid_result"
    assert sink.read_text(encoding="utf-8") == "untouched"
    control = submit(runtime, more["writer"], "writer-control", {"input": tagged({"dispatch": "unobserved"})})
    assert runtime.inspect(control["refs"]["execution"])["body"]["status"] == "succeeded"
    assert json.loads(sink.read_text(encoding="utf-8")) == {"dispatch": "unobserved"}
    for ref, body in failures:
        assert runtime.inspect(ref)["body"] == body
    assert runtime.read({"kind": "execution_output", "execution": produced, "port": "evidence"}) == original
    return failures + [(fixed["refs"]["execution"], corrected)]
