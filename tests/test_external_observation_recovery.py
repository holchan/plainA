"""Installed external leaves and loopback recovery with a scripted provider."""

from copy import deepcopy
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
from threading import Thread

from plaina import external_nodes
from plaina.api import ApiError
from plaina.external_operations import CONTRACT, ExternalOperation
from plaina.host import WorkspaceServer
from plaina.runtime import open_workspace


TEXT = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
        "properties": {"kind": {"const": "text"}, "value": {"type": "string"}}}
PRECONDITIONS = {"text": "p" * 15_500}
HANDLE = {"job": "J7", "opaque": "h" * 6100}


def byte_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def value_count(value):
    if isinstance(value, dict):
        return 1 + len(value) + sum(map(value_count, value.values()))
    if isinstance(value, list):
        return 1 + sum(map(value_count, value))
    return 1


def source(revision):
    return {"kind": "definition", "ref": {"workspace": "w", "object": "d"}, "revision": revision}


def text(value, sources):
    return {"value": {"kind": "text", "value": value}, "sources": sources}


def reply(request, status, revision, output):
    return {"provider_id": "p", "operation_id": "read", "invocation_id": request["invocation_id"],
            "revision": revision, "handle": deepcopy(HANDLE), "status": status,
            "outputs": {"text": output}, "error": None}


def projection(request, native, sources):
    result = {"contract": CONTRACT, "request": request, "dispatch": "observed",
              "native": native, "error": None}
    return {"value": {"kind": "json", "value": result}, "sources": sources}


class ScriptedProvider:
    def __init__(self, inputs=None):
        self.inputs = inputs or {}
        self.calls = []

    def describe(self, operation_id):
        return {"provider_id": "p", "operation_id": "read", "revision": "r1",
                "inputs": self.inputs, "outputs": {"text": TEXT}, "preconditions": {"type": "object"},
                "execution": {"behavior": "explicit", "effects": ["local_commit"]},
                "capabilities": {"inspect": True, "cancel": True}}

    def invoke(self, request):
        self.calls.append(("invoke", deepcopy(request)))
        self.original = reply(request, "running", "native-1", text("partial", [source("x" * 24_000)]))
        return deepcopy(self.original)

    def inspect(self, request):
        self.calls.append(("inspect", deepcopy(request)))
        return reply(request, "succeeded", "native-2", text("recovered", []))

    def cancel(self, request):
        self.calls.append(("cancel", deepcopy(request)))


def test_exact_observation_limit_and_one_byte_over():
    provider = ScriptedProvider({"input": TEXT})
    operation = ExternalOperation(provider, "read")
    first, second, third = source("first"), source("second"), source("x" * 21_000)
    request = operation.preview("call-7", {"input": text("input", [first, second, first])},
                                preconditions=PRECONDITIONS)
    output = text("", [second, third])
    native = reply(request, "succeeded", "native-1", output)
    provider.invoke = lambda argument: native
    expected = projection(request, native, [first, second, third])
    output["value"]["value"] = "a" * (65_536 - byte_size(expected))
    assert byte_size(expected) == 65_536
    result = operation.invoke(request)
    assert operation.as_observation(result) == expected

    output["value"]["value"] += "b"
    assert byte_size(expected) == 65_537
    assert byte_size(native) <= 32_768
    refused = operation.invoke(request)
    assert refused["request"] == request
    assert refused["error"]["code"] == "size_limit"
    assert refused["dispatch"] == refused["native"]["status"] == "unknown"
    assert refused["native"]["outputs"] is None
    assert refused["native"]["handle"] == HANDLE
    assert operation.as_observation(refused)["sources"] == [first, second]

    native["invocation_id"] = "call-8"
    invalid = operation.invoke(request)
    assert invalid["error"]["code"] == "invalid_result"
    assert invalid["native"]["handle"] is None


def test_unrepresentable_unknown_is_refused_without_dropping_input_sources():
    import pytest

    provider = ScriptedProvider({"input": TEXT})
    operation = ExternalOperation(provider, "read")
    sources = [{"kind": "file", "ref": {"workspace": "w", "object": "f"}, "revision": str(index),
                "selection": {"start": 0, "end": 1}} for index in range(120)]
    request = operation.preview("call-7", {"input": text("input", sources)},
                                preconditions={"padding": [0] * 1900})
    native = reply(request, "running", "native-1", text("partial", []))
    native["handle"] = [0] * 4050
    provider.invoke = lambda argument: native
    assert byte_size(projection(request, native, sources)) < 65_536
    assert max(value_count(request), value_count(native)) <= 4096
    assert value_count([request, native["handle"], sources]) > 10_000
    with pytest.raises(ApiError) as refusal:
        operation.invoke(request)
    assert refusal.value.error["code"] == "size_limit"


def command(runtime, identity, operation, arguments):
    receipt = runtime.invoke({"id": identity, "op": operation, "args": arguments})
    assert receipt["error"] is None, receipt["error"]
    return receipt["refs"]


def play(runtime, root, operation, action, port, value, artifact):
    data = Path(external_nodes.__file__).read_bytes()
    assert runtime.describe()["artifact_sha256"] == artifact
    code = {"source": runtime.sources.retain(data), "sha256": sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "execute_" + action}
    body = external_nodes.external_definition(code, operation, "tool", action=action)
    ref = command(runtime, "put-" + action, "definition.put", {"body": body})["definition"]
    definition = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}
    child = {"key": action, "definition": definition, "settings": {port: {"kind": "json", "value": value}}}
    placed = command(runtime, "add-" + action, "graph.edit", {
        "composition": root, "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
        "edits": [{"kind": "add", "child": child}]})[action]
    execution = command(runtime, "play-" + action, "execution.submit", {
        "target": {"node": placed, "port": "run"}, "expected_definition": definition["revision"],
        "inputs": {}, "parent": None})["execution"]
    record = runtime.inspect(execution)["body"]
    assert record["status"] == "succeeded", record["error"]
    assert record["definition"] == definition
    closure = runtime.inspect(record["closure"])["body"]["nodes"][placed["object"]]
    assert closure["definition"]["implementation"]["code"] == code
    capture = runtime.read({"kind": "capture", "capture": code["source"]})
    assert capture["value"]["value"].encode("utf-8") == data
    assert set(record["outputs"]) == {"evidence"}
    return execution, record


def read_on_reopen(workspace, selection):
    requests = []
    with WorkspaceServer(workspace, port=0) as server:
        class RecordingHandler(server.RequestHandlerClass):
            def parse_request(self):
                valid = super().parse_request()
                if valid:
                    requests.append((self.command, self.path))
                return valid

        server.RequestHandlerClass = RecordingHandler
        thread = Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        connection = HTTPConnection(*server.server_address, timeout=10)
        try:
            connection.request("POST", "/api/read", json.dumps(selection), {"Content-Type": "application/json"})
            response = connection.getresponse()
            observation = json.load(response)
            assert response.status == 200, observation
        finally:
            connection.close()
            server.shutdown()
            thread.join()
    assert requests == [("POST", "/api/read")]
    print(server.url, response.status, requests, "commands:", requests.count(("POST", "/api/command")))
    return observation


def recover(workspace, artifact):
    assert Path(external_nodes.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
    provider = ScriptedProvider()
    operation = ExternalOperation(provider, "read")
    with open_workspace(workspace, capabilities={"tool": operation}) as runtime:
        root = command(runtime, "create", "composition.create", {"name": "Recovery"})["composition"]
        execution, original = play(runtime, root, operation, "invoke", "preconditions", PRECONDITIONS, artifact)
        request = {"provider_id": "p", "operation_id": "read", "invocation_id": execution["object"],
                   "expected_revision": "r1", "preconditions": PRECONDITIONS, "inputs": {}}
        assert provider.calls == [("invoke", request)]
        native = provider.original
        full = projection(request, native, native["outputs"]["text"]["sources"])
        sizes = list(map(byte_size, (request, native, full["value"]["value"], full)))
        assert sizes[0] <= 16_384 and sizes[1] <= 32_768 and sizes[2] <= 65_536 < sizes[3]
        print("request/native/result/observation:", sizes, "wheel:", artifact)

    selection = {"kind": "execution_output", "execution": execution, "port": "evidence"}
    observation = read_on_reopen(workspace, selection)
    assert observation == original["outputs"]["evidence"]
    assert byte_size(observation) <= 65_536
    evidence = observation["value"]["value"]
    assert evidence["request"] == request
    assert evidence["dispatch"] == "unknown" and evidence["error"]["code"] == "size_limit"
    assert evidence["native"] == {"provider_id": "p", "operation_id": "read", "invocation_id": execution["object"],
                                  "revision": None, "handle": HANDLE, "status": "unknown", "outputs": None, "error": None}
    operation = ExternalOperation(provider, "read")
    with open_workspace(workspace, capabilities={"tool": operation}) as runtime:
        assert runtime.inspect(execution)["body"] == original
        assert provider.calls == [("invoke", request)]
        _, inspected = play(runtime, root, operation, "inspect", "prior", evidence, artifact)
        recovered = inspected["outputs"]["evidence"]["value"]["value"]
        assert recovered["dispatch"] == "observed" and recovered["error"] is None
        assert recovered["request"] == request
        readback = recovered["native"]
        assert readback["invocation_id"] == execution["object"] and readback["handle"] == HANDLE
        assert readback["status"] == "succeeded" and readback["revision"] == "native-2"
        assert readback["outputs"]["text"]["value"] == {"kind": "text", "value": "recovered"}
        assert runtime.inspect(execution)["body"] == original
        assert runtime.read(selection) == observation
    assert provider.calls == [("invoke", request), ("inspect", {**request, "handle": HANDLE})]
    print(execution["object"], evidence["error"]["code"], evidence["native"]["handle"]["job"],
          recovered["native"]["revision"], [method for method, argument in provider.calls])


if __name__ == "__main__":
    recover(Path("workspace"), sys.argv[1])
else:
    from test_package import installed_package, run

    def test_oversized_projection_keeps_route_on_reopen(installed_package):
        python, scratch, extracted, _ = installed_package
        wheel, = (scratch / "wheels").glob("*.whl")
        script = extracted / "tests" / Path(__file__).name
        print(run(str(python), "-I", "-B", str(script), sha256(wheel.read_bytes()).hexdigest(), cwd=scratch))
