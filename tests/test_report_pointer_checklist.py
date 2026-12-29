"""Check a captured pointer manifest against two observations of the same job."""

from collections import deque
import hashlib
import json
from types import SimpleNamespace

import pytest

from plaina import capture_nodes, external_nodes, json_pointer, json_projection, node_library, saved_outputs
from plaina.api import ApiError
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_external_nodes import Provider
from test_host import api, serving
from test_json_pointer import code, error, rows, tagged
from test_report_pointer_path import captured_text, definition_source
from test_runtime import add, binding, command, edit, page, put, saved, submit


POINTERS = ["/native/status", "/native/outputs", "/native/outputs/report"]
PENDING = [
    {"pointer": "/native/status", "present": True, "path": ["native", "status"]},
    {"pointer": "/native/outputs", "present": True, "path": ["native", "outputs"]},
    {"pointer": "/native/outputs/report", "present": False, "path": None},
]
COMPLETE = PENDING[:2] + [
    {"pointer": "/native/outputs/report", "present": True, "path": ["native", "outputs", "report"]}]


def checklist(document, pointers):
    return json_pointer.execute_checklist(None, {
        "document": {"value": tagged(document), "sources": []},
        "pointers": {"value": tagged(pointers), "sources": []}})["value"]["value"]


def test_literal_addresses_repetitions_and_opaque_handles():
    body = json_pointer.checklist_definition({})
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert checklist(None, []) == []
    document = {"a/b": [{"~1": {"0": None}}], "handle": {"job": "file:///report"}}
    address = "/a~1b/0/~01/0"
    record = {"pointer": address, "present": True, "path": ["a/b", 0, "~1", "0"]}
    actual = checklist(document, ["", address, "/a~1b/01", "/handle/job/report", address])
    assert actual == [
        {"pointer": "", "present": True, "path": []}, record,
        {"pointer": "/a~1b/01", "present": False, "path": None},
        {"pointer": "/handle/job/report", "present": False, "path": None}, record]
    assert type(actual[1]["path"][1]) is int
    actual[1]["path"].clear()
    assert actual[-1] == record


def test_complete_manifest_and_output_limits():
    assert checklist(None, [""] * 128) == [{"pointer": "", "present": True, "path": []}] * 128
    assert checklist({}, ["/a" * 32])[0]["present"] is False
    for invalid in ("/single", ["", False], ["", 0], ["", None], ["", "/missing/~2"]):
        with pytest.raises(ApiError) as rejected:
            checklist({}, invalid)
        assert rejected.value.error == error("invalid_command")
    request = {"document": tagged({"extra": ""}), "pointers": tagged([""])}
    room = 65536 - len(json.dumps(request, separators=(",", ":")).encode())
    assert checklist({"extra": "x" * room}, [""])[0]["present"] is True
    key = "a" * 18000
    assert checklist({key: None}, ["/" + key])[0]["path"] == [key]
    for document, pointers in ((None, [""] * 129), ({}, ["", "/a" * 33]),
                               ({"extra": "x" * (room + 1)}, [""]), ({key: None}, ["/" + key] * 2)):
        with pytest.raises(ApiError) as rejected:
            checklist(document, pointers)
        assert rejected.value.error == error("size_limit")


class DeferredReport(Provider):
    def __init__(self):
        super().__init__()
        self.description["outputs"] = {"report": self.description["outputs"]["text"]}

    def invoke(self, request):
        self.calls.append(request)
        return self.observation(request, "accepted")

    def inspect(self, request):
        self.reads.append(request)
        result = self.observation(request, "succeeded")
        result["outputs"] = {"report": {"value": tagged("done", "text"), "sources": []}}
        return result

    def assert_calls(self, inspected):
        original, = self.calls
        assert self.reads == ([{**original, "handle": {"job": "job-1"}}] if inspected else [])
        assert self.cancels == []


def evidence_request(receipt):
    return {"request": tagged({"execution": receipt["refs"]["execution"], "port": "evidence"})}


def capture_manifest(runtime, case, pointers):
    data = json.dumps(pointers).encode()
    case.file.write_bytes(data)
    capture = command(runtime, "source.capture", {"file": case.file_ref})["refs"]["capture"]
    digest = hashlib.sha256(data).hexdigest()
    source = {"kind": "capture", "ref": capture, "revision": digest, "sha256": digest, "encoding": "utf-8"}
    case.file.write_bytes(b'[]')
    return {"capture": tagged(capture, "capture")}, {"value": tagged(pointers), "sources": [
        source, definition_source(case.manifest), definition_source(case.decode)]}


def prepare(tmp_path, pointers):
    provider = DeferredReport()
    operation = ExternalOperation(provider, "transform")
    case = SimpleNamespace(workspace=tmp_path / "workspace", file=tmp_path / "manifest.json",
                           provider=provider, capabilities={"tool": operation})
    with open_workspace(case.workspace, capabilities=case.capabilities) as runtime:
        root = case.root = page(runtime)
        external = code(runtime, root, external_nodes)
        producer = put(runtime, external_nodes.external_definition(external, operation, "tool"))
        case.inspector = put(runtime, external_nodes.external_definition(
            external, operation, "tool", action="inspect"))
        nodes = edit(runtime, root, [
            add("invoke", producer, {"preconditions": tagged({"authorized": True})}),
            add("inspect", case.inspector)])["refs"]
        case.inspect_node = nodes["inspect"]
        job = tagged("generate", "text")
        case.invoke = submit(runtime, nodes["invoke"], "start-job", {"in.text": job})
        case.original = saved(runtime, case.invoke, "evidence")
        evidence = case.original["value"]["value"]
        assert evidence["request"]["invocation_id"] == case.invoke["refs"]["execution"]["object"]
        assert provider.calls == [evidence["request"]]
        assert evidence["native"]["status"] == "accepted" and evidence["native"]["outputs"] is None
        consumed = captured_text(runtime, {"value": job, "sources": []}, evidence["request"]["inputs"]["text"])
        assert case.original["sources"] == consumed["sources"] + [definition_source(producer)]

        case.manifest = put(runtime, capture_nodes.capture_definition(code(runtime, root, capture_nodes), "text"))
        case.decode = put(runtime, node_library.node_definition(code(runtime, root, node_library), "decode_json"))
        case.reader = put(runtime, saved_outputs.saved_output_definition(code(runtime, root, saved_outputs), "json"))
        case.pointer_code = code(runtime, root, json_pointer)
        case.check = put(runtime, json_pointer.checklist_definition(case.pointer_code))
        case.project = put(runtime, json_projection.projection_definition(code(runtime, root, json_projection)))
        case.file.touch()
        case.file_ref = command(runtime, "file.reference", {"owner": root, "path": str(case.file)})["refs"]["file"]
        settings, case.pointers = capture_manifest(runtime, case, pointers)
        case.nodes = edit(runtime, root, [
            add("manifest", case.manifest, settings), add("decode", case.decode),
            add("reader", case.reader, evidence_request(case.invoke)), add("check", case.check),
            add("project", case.project, {"path": tagged(["present"])}),
            binding(("manifest", "value"), ("decode", "input")),
            binding(("decode", "value"), ("check", "pointers")),
            binding(("reader", "value"), ("check", "document")),
            binding(("check", "value"), ("project", "input"))])["refs"]
    provider.assert_calls(False)
    return case


def retain(runtime, case, identity, evidence, records):
    receipt = submit(runtime, case.nodes["check"], identity)
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    document = {"value": evidence["value"], "sources": evidence["sources"] + [definition_source(case.reader)]}
    assert execution["inputs"] == {"document": document, "pointers": case.pointers}
    assert execution["definition"] == case.check
    if records is None:
        assert execution["status"] == "failed" and execution["outputs"] is None
        assert execution["error"]["code"] == "invalid_command"
    else:
        assert execution["status"] == "succeeded"
        expected = {"value": tagged(records), "sources": document["sources"] + case.pointers["sources"] + [
            definition_source(case.check)]}
        assert execution["outputs"] == {"value": expected}
        assert saved(runtime, receipt) == expected
    return receipt, execution


def inspect_job(case):
    case.provider.assert_calls(False)
    with open_workspace(case.workspace, capabilities=case.capabilities) as runtime:
        receipt = submit(runtime, case.inspect_node, "read-back", {"prior": case.original["value"]})
        result = saved(runtime, receipt, "evidence")
        observed = result["value"]["value"]
        assert observed["request"] == case.original["value"]["value"]["request"]
        assert observed["native"]["status"] == "succeeded"
        assert observed["native"]["outputs"]["report"]["value"] == tagged("done", "text")
        assert result["sources"] == [case.original["sources"][0], definition_source(case.inspector)]
    case.provider.assert_calls(True)
    return receipt, result


def loopback_read(case, path, request):
    posts = deque(maxlen=2)
    with serving(case.workspace) as server:
        class Trace(server.RequestHandlerClass):
            def do_POST(self):
                posts.append(self.path)
                super().do_POST()

        server.RequestHandlerClass = Trace
        result = api(server, "POST", path, request)
    assert list(posts) == [path]
    return result


def test_report_pointer_checklist(tmp_path):
    case = prepare(tmp_path, ["/native/status", "/bad~2"])
    with open_workspace(case.workspace) as runtime:
        failed, failure = retain(runtime, case, "invalid-manifest", case.original, None)
        settings, case.pointers = capture_manifest(runtime, case, POINTERS)
        edit(runtime, case.root, [{"kind": "settings", "child": "manifest", "settings": settings}])
        before = rows(runtime)

    port = {"node": case.nodes["project"], "port": "value"}
    preview = loopback_read(case, "/api/evaluate", {"port": port, "frame": None})
    assert preview["value"] == tagged([True, True, False])
    with open_workspace(case.workspace) as runtime:
        assert rows(runtime) == before
        pending, first = retain(runtime, case, "corrected-manifest", case.original, PENDING)
        assert preview["sources"] == first["outputs"]["value"]["sources"] + [definition_source(case.project)]

    inspection, newer = inspect_job(case)
    with open_workspace(case.workspace) as runtime:
        edit(runtime, case.root, [{"kind": "settings", "child": "reader", "settings": evidence_request(inspection)}])
        assert runtime.evaluate(port)["value"] == tagged([True, True, True])
        complete, second = retain(runtime, case, "inspected-job", newer, COMPLETE)

    with open_workspace(case.workspace) as runtime:
        for execution, receipt, evidence in ((first, case.invoke, case.original), (second, inspection, newer)):
            nodes = runtime.inspect(execution["closure"])["body"]["nodes"]
            reader = nodes[case.nodes["reader"]["object"]]["instance"]
            assert reader["definition"] == case.reader
            assert reader["settings"] == evidence_request(receipt)
            check = nodes[case.nodes["check"]["object"]]["definition"]
            assert check["implementation"]["code"] == {**case.pointer_code, "entrypoint": "execute_checklist"}
            assert saved(runtime, receipt, "evidence") == evidence
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert saved(runtime, pending) == first["outputs"]["value"]
        assert saved(runtime, complete) == second["outputs"]["value"]
    case.provider.assert_calls(True)


def test_original_checklist_after_late_success(tmp_path):
    case = prepare(tmp_path, POINTERS)
    with open_workspace(case.workspace) as runtime:
        pending, first = retain(runtime, case, "pending-job", case.original, PENDING)
    inspect_job(case)
    original = loopback_read(case, "/api/read", {
        "kind": "execution_output", "execution": pending["refs"]["execution"], "port": "value"})
    assert original == first["outputs"]["value"]
    assert original["value"]["value"][2] == {"pointer": "/native/outputs/report", "present": False, "path": None}
    case.provider.assert_calls(True)
