"""Recover exact admitted observations through installed leaves and loopback HTTP."""

from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from plaina import capture_nodes, node_library, saved_inputs
from plaina.api import ApiError
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_external_nodes import Provider, json_value, node, text
from test_host import api, inspect, play, serving
from test_run_history import durable_rows
from test_runtime import JSON, add, binding, edit, port
from test_saved_outputs import WorkspaceGraph


class ManifestProvider(Provider):
    def __init__(self):
        super().__init__()
        self.description["inputs"] = {"manifest": JSON}

    def invoke(self, request):
        self.calls.append(request)
        return self.observation(request, "accepted")


@contextmanager
def recovery_host(path, posts):
    with serving(path) as server:
        class Recorder(server.RequestHandlerClass):
            def do_POST(self):
                posts.append(self.path)
                super().do_POST()

        server.RequestHandlerClass = Recorder
        yield server


def request(execution, name):
    return {"request": json_value({"execution": execution, "port": name})}


def reader(graph, kind):
    return graph.put(saved_inputs.saved_input_definition(graph.code(saved_inputs), kind))


def preview(server, ref, expected=200):
    return api(server, "POST", "/api/evaluate", {
        "port": {"node": ref, "port": "value"}, "frame": None}, expected=expected)


@pytest.mark.parametrize("kind", ["text", "json", "ref", "capture"])
def test_reader_declares_an_ordinary_typed_local_read(kind):
    code = {"source": {"workspace": "workspace", "object": "code"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "execute"}
    definition = saved_inputs.saved_input_definition(code, kind)
    ports = {item["id"]: item for item in definition["ports"]}
    assert set(ports) == {"request", "run", "value"}
    assert ports["request"]["type"] == node_library.node_definition({}, "select")["ports"][0]["type"]
    assert ports["value"]["type"]["properties"]["kind"] == {"const": kind}
    assert ports["value"]["direction"] == "out" and ports["value"]["cardinality"] == "one"
    assert ports["run"]["type"] == {"type": "null"} and ports["run"]["mode"] == "action"
    assert definition["state"] == {"schema": {"type": "object", "additionalProperties": False},
                                   "initial": {}}
    assert definition["execution"] == {"behavior": "read", "effects": ["local_read"]}
    assert definition["implementation"]["code"] == {**code, "entrypoint": "execute_" + kind}
    assert code["entrypoint"] == "execute"
    with pytest.raises(ApiError) as unsupported:
        saved_inputs.saved_input_definition(code, "many")
    assert unsupported.value.error["code"] == "invalid_declaration"


def test_reuse_manifest_input_after_reopen(tmp_path):
    installed = Path(saved_inputs.__file__).resolve()
    candidate = Path(__file__).resolve().parents[1] / "src/plaina/saved_inputs.py"
    assert installed != candidate and installed.read_bytes() == candidate.read_bytes()
    path = tmp_path / "workspace"
    manifest = tmp_path / "manifest.json"
    original = b'{"message":"alpha","count":7}'
    manifest.write_bytes(original)
    digest = sha256(original).hexdigest()
    provider = ManifestProvider()
    operation = ExternalOperation(provider, "transform")
    command_id = "manifest-job-1"
    with open_workspace(path, capabilities={"tool": operation}) as runtime:
        workspace = runtime.workspace.id
        graph = WorkspaceGraph(runtime)
        file = graph.command("file.reference", {
            "owner": graph.root, "path": str(manifest)})["refs"]["file"]
        capture = graph.command("source.capture", {"file": file})["refs"]["capture"]
        source = graph.put(capture_nodes.capture_definition(graph.code(capture_nodes), "text"))
        decode = graph.put(node_library.node_definition(graph.code(node_library), "decode_json"))
        placed, operation_def = node(runtime, graph.root, operation)
        nodes = graph.edit([
            add("source", source, {"capture": {"kind": "capture", "value": capture}}),
            add("decode", decode), binding(("source", "value"), ("decode", "input")),
            binding(("decode", "value"), ("tool", "in.manifest")),
        ])
        graph.run(placed, identity=command_id)
        assert len(provider.calls) == 1
        admitted = provider.calls[0]["inputs"]["manifest"]
        assert admitted == {"value": json_value({"message": "alpha", "count": 7}), "sources": [
            {"kind": "capture", "ref": capture, "sha256": digest, "revision": digest,
             "encoding": "utf-8"}, {"kind": "definition", **source}, {"kind": "definition", **decode}]}

        manifest.write_bytes(b'{"message":"beta","count":8}')
        newer = graph.command("source.capture", {"file": file})["refs"]["capture"]
        graph.edit([{"kind": "settings", "child": "source",
                     "settings": {"capture": {"kind": "capture", "value": newer}}}])
        assert runtime.evaluate({"node": nodes["decode"], "port": "value"})["value"] == json_value(
            {"message": "beta", "count": 8})

    posts = []
    with recovery_host(path, posts) as server:
        lookup = {"kind": "command_receipt", "workspace": workspace, "command_id": command_id}
        absent = api(server, "POST", "/api/read", {**lookup, "command_id": "never-issued"})
        assert absent["value"]["value"]["receipt"] is None
        receipt = api(server, "POST", "/api/read", lookup)["value"]["value"]["receipt"]
        assert receipt["disposition"] == "accepted" and receipt["command_id"] == command_id
        execution = receipt["refs"]["execution"]
        assert execution["object"] == provider.calls[0]["invocation_id"]
        saved = inspect(server, execution)["body"]
        assert saved["definition"] == operation_def and saved["inputs"]["in.manifest"] == admitted
        assert saved["outputs"]["evidence"]["value"]["value"]["native"]["status"] == "accepted"

        reuse = WorkspaceGraph(server.runtime)
        read_def = reader(reuse, "json")
        select = reuse.put(node_library.node_definition(reuse.code(node_library), "select"))
        branch = reuse.edit([
            add("reader", read_def, request(execution, "in.manifest")),
            add("select", select, {"path": json_value(["message"])}),
            binding(("reader", "value"), ("select", "input")),
        ])
        before = durable_rows(server.runtime.workspace.database)
        recovered = preview(server, branch["reader"])
        assert recovered == {"value": json_value({"message": "alpha", "count": 7}),
                             "sources": admitted["sources"] + [{"kind": "definition", **read_def}]}
        assert durable_rows(server.runtime.workspace.database) == before
        assert "/api/command" not in posts
        selected = play(server, branch["select"], "retain-message-1")["refs"]["execution"]

    with recovery_host(path, posts) as server:
        result = api(server, "POST", "/api/read", {
            "kind": "execution_output", "execution": selected, "port": "value"})
        assert result == {"value": json_value("alpha"),
                          "sources": recovered["sources"] + [{"kind": "definition", **select}]}
        assert inspect(server, selected)["body"]["inputs"]["input"] == recovered
        assert inspect(server, execution)["body"] == saved
    assert posts.count("/api/command") == 1
    assert len(provider.calls) == 1 and provider.reads == provider.cancels == []


def test_interrupted_input_is_readable(tmp_path):
    path = tmp_path / "workspace"
    delivered = tmp_path / "dispatch.log"
    fixture = f'''from pathlib import Path
def execute(context, inputs):
    with Path({str(delivered)!r}).open("a", encoding="utf-8") as record:
        record.write(inputs["draft"]["value"]["value"] + "\\n")
    raise TimeoutError("reply lost")
'''
    with open_workspace(path) as runtime:
        graph = WorkspaceGraph(runtime)
        producer = graph.leaf(fixture.encode(), [port("draft", "in"), port("run", "in", action=True),
                                                 port("value")], effects=["local_commit"])
        target = graph.place(producer, settings={"draft": text("draft A")})
        execution = graph.run(target, identity="lost-reply")
        read_def = reader(graph, "text")
        placed = graph.place(read_def, settings=request(execution, "value"), key="reader")
        root = graph.root
        database = runtime.workspace.database
    assert delivered.read_text(encoding="utf-8") == "draft A\n"
    posts = []
    with recovery_host(path, posts) as server:
        saved = inspect(server, execution)["body"]
        assert saved["status"] == "interrupted" and saved["dispatch"] == "unknown"
        assert saved["outputs"] is None and saved["error"]["code"] == "dispatch_unknown"
        refusal = api(server, "POST", "/api/read", {
            "kind": "execution_output", "execution": execution, "port": "value"}, expected=400)
        assert refusal["error"]["code"] == "execution_unsuccessful"
        assert preview(server, placed, 400)["error"]["code"] == "missing_port"
        edit(server.runtime, root, [{"kind": "settings", "child": "reader",
                                     "settings": request(execution, "draft")}])
        before = durable_rows(database)
        expected = {"value": text("draft A"), "sources": saved["inputs"]["draft"]["sources"] + [
            {"kind": "definition", **read_def}]}
        assert preview(server, placed) == expected
    with recovery_host(path, posts) as server:
        assert preview(server, placed) == expected
        assert inspect(server, execution)["body"] == saved
    assert durable_rows(database) == before
    assert posts.count("/api/evaluate") == 3 and "/api/command" not in posts
    assert delivered.read_text(encoding="utf-8") == "draft A\n"


def test_failed_consumer_preserves_typed_identities_and_many_envelope(tmp_path):
    with open_workspace(tmp_path) as runtime:
        graph = WorkspaceGraph(runtime)
        consumer = graph.leaf(b'''from plaina.api import ApiError
def execute(context, inputs):
    raise ApiError("invalid_result", "No report")
''', [port("run", "in", action=True), port("link", "in", {}), port("copy", "in", {}),
      port("items", "in", many=True)])
        producer = graph.leaf(b'''def execute(context, inputs):
    return {"value": inputs["part"]}
''', [port("part", "in"), port("value")], behavior="pure")
        target = graph.edit([
            add("first", producer, {"part": text("one")}), add("last", producer, {"part": text("two")}),
            add("consumer", consumer), binding(("last", "value"), ("consumer", "items"), 1),
            binding(("first", "value"), ("consumer", "items"), 0),
        ])["consumer"]
        link = {"kind": "ref", "value": {"workspace": "elsewhere", "object": "unavailable"}}
        capture = {"kind": "capture", "value": graph.capture(b"retained text")}
        execution = graph.run(target, inputs={"link": link, "copy": capture})
        assert runtime.inspect(execution)["body"]["status"] == "failed"
        for name, expected in (("link", link), ("copy", capture),
                               ("items", json_value([text("one"), text("two")]))):
            definition = reader(graph, expected["kind"])
            placed = graph.place(definition, settings=request(execution, name))
            result = runtime.evaluate({"node": placed, "port": "value"})
            inherited = [{"kind": "definition", **producer}] if name == "items" else []
            assert result == {"value": expected, "sources": inherited + [{"kind": "definition", **definition}]}


def test_wrong_reference_and_kind_do_not_return_partial_data(tmp_path):
    with open_workspace(tmp_path) as runtime:
        graph = WorkspaceGraph(runtime)
        select = graph.put(node_library.node_definition(graph.code(node_library), "select"))
        target = graph.place(select, settings={"input": json_value(["secret"]), "path": json_value([0])})
        execution = graph.run(target)
        definition = reader(graph, "text")
        for ref, expected in (({**execution, "workspace": "foreign"}, "missing_reference"),
                              ({**execution, "object": "missing"}, "missing_reference"),
                              (target, "invalid_selection"), (execution, "invalid_result")):
            placed = graph.place(definition, settings=request(ref, "input"))
            result = runtime.evaluate({"node": placed, "port": "value"})
            assert set(result) == {"error"} and result["error"]["code"] == expected
            assert "secret" not in result["error"]["message"]


def test_bound_and_validate_complete_selector_before_inspection():
    ref = {"workspace": "workspace", "object": "earlier"}
    valid = {"execution": ref, "port": "in.manifest"}
    for selection, code in (({**valid, "port": ""}, "invalid_selection"),
                            ({**valid, "execution": {**ref, "extra": 1}}, "invalid_selection"),
                            ({**valid, "status": "latest"}, "invalid_selection"),
                            ({**valid, "port": "\ud800"}, "invalid_utf8"),
                            ({**valid, "port": "x" * 65530}, "size_limit"),
                            ({**valid, "other": [0] * 16384}, "size_limit")):
        with pytest.raises(ApiError) as caught:
            saved_inputs.execute_json(SimpleNamespace(runtime=None), {
                "request": {"value": json_value(selection), "sources": []}})
        assert caught.value.error["code"] == code


def test_inspection_must_match_and_preserve_the_complete_observation(tmp_path):
    with open_workspace(tmp_path) as runtime:
        graph = WorkspaceGraph(runtime)
        select = graph.put(node_library.node_definition(graph.code(node_library), "select"))
        target = graph.place(select, settings={"input": json_value(["item"]), "path": json_value([0])})
        execution = graph.run(target)
        snapshot = runtime.inspect(execution)

    inspected = []

    def inspect_once(ref):
        inspected.append(ref)
        return snapshot

    context = SimpleNamespace(runtime=SimpleNamespace(inspect=inspect_once))
    inputs = {"request": {"value": request(execution, "input")["request"], "sources": []}}
    result = saved_inputs.execute_json(context, inputs)
    assert inspected == [execution]
    result["value"]["value"]["value"].clear()
    observation = snapshot["body"]["inputs"]["input"]
    assert observation["value"] == json_value(["item"])
    snapshot["ref"] = target
    with pytest.raises(ApiError) as mismatch:
        saved_inputs.execute_json(context, inputs)
    assert mismatch.value.error["code"] == "integrity_error"
    snapshot["ref"] = execution
    observation["sources"] = [{"kind": "capture"}]
    with pytest.raises(ApiError) as damage:
        saved_inputs.execute_json(context, inputs)
    assert damage.value.error["code"] == "integrity_error"
    observation["sources"] = []
    observation["value"] = json_value([0] * 100000)
    with pytest.raises(ApiError) as overflow:
        saved_inputs.execute_json(context, inputs)
    assert overflow.value.error["code"] == "size_limit"
