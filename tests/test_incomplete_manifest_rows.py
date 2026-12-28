"""Preview a captured batch over loopback and explicitly route only complete rows."""

from hashlib import sha256
import json

import pytest

from plaina.api import ApiError
from plaina.capture_nodes import capture_definition
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.json_record_pick import (
    incomplete_records, pick_records, record_check_definition, record_pick_definition,
)
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from test_capture_nodes import (
    children_executions, counts, execution, installed_code, json_value, request,
)
from test_host import api, inspect, serving
from test_runtime import JSON, add, binding, command, edit, put, submit
from test_saved_output_schema_wire import recorded_host


ORIGINAL = b'[{"id":"r1","path":null},{"id":"r2"},{"path":"b"},{}]'
ISSUES = [{"index": 1, "missing": ["path"]}, {"index": 2, "missing": ["id"]},
          {"index": 3, "missing": ["id", "path"]}]
MALFORMED = b'[{"id":"r1"},false]'
CORRECTED = (b'[{"id":"r1","path":null,"private":5},{"id":"r2","path":false},'
             b'{"id":"r3","path":"b"},{"id":"r4","path":""}]')
PROJECTED = [{"id": "r1", "path": None}, {"id": "r2", "path": False},
             {"id": "r3", "path": "b"}, {"id": "r4", "path": ""}]


def test_literal_missing_names_and_strict_pick():
    records = [{"a": {"b": 1}, "": False}, {"a.b": None, "": 0, "a/b": ""}, {}]
    keys = ["a/b", "a.b", ""]
    assert incomplete_records(records, keys) == [
        {"index": 0, "missing": ["a/b", "a.b"]}, {"index": 2, "missing": keys}]
    assert incomplete_records([], keys) == incomplete_records(records, []) == []
    with pytest.raises(ApiError) as failure:
        pick_records(records, keys)
    assert failure.value.error["code"] == "invalid_selection"


@pytest.mark.parametrize("records,keys,code", [
    ([], ["id", "id"], "invalid_selection"), ([{}], [1], "invalid_command"),
    ([{}, {"unused": float("nan")}], ["id"], "invalid_command"),
    ([{}, {"unused": "\ud800"}], ["id"], "invalid_utf8"),
    ([{}] * 1025, [], "size_limit"), ([], [str(index) for index in range(1025)], "size_limit"),
    ([{"unused": "x" * 65536}], [], "size_limit"),
])
def test_refuse_invalid_operands(records, keys, code):
    with pytest.raises(ApiError) as failure:
        incomplete_records(records, keys)
    assert failure.value.error["code"] == code


def test_bound_expanded_tagged_report():
    key = "x" * 21810
    expected = [{"index": index, "missing": [key]} for index in range(3)]
    assert len(json.dumps(json_value(expected), separators=(",", ":")).encode()) == 65536
    assert incomplete_records([{}] * 3, [key]) == expected
    for rows, keys in ((3, [key + "x"]), (1024, [str(index) for index in range(1024)])):
        with pytest.raises(ApiError) as failure:
            incomplete_records([{}] * rows, keys)
        assert failure.value.error["code"] == "size_limit"


class BatchProvider:
    def __init__(self):
        self.calls = []

    def describe(self, operation_id):
        return {"provider_id": "fixture", "operation_id": operation_id, "revision": "v1",
                "inputs": {"batch": JSON}, "outputs": {}, "preconditions": {"const": {"approved": True}},
                "execution": {"behavior": "explicit", "effects": ["local_commit"]},
                "capabilities": {"inspect": False, "cancel": False}}

    def invoke(self, payload):
        self.calls.append(payload)
        return {"provider_id": "fixture", "operation_id": "send", "revision": "result-1",
                "invocation_id": payload["invocation_id"], "status": "succeeded",
                "outputs": {}, "error": None, "handle": None}


def capture_settings(ref):
    return {"capture": {"kind": "capture", "value": ref}}


def wire(runtime, path, operation):
    root = command(runtime, "composition.create", {
        "name": "Submit batch", "entry_action": "run"})["refs"]["composition"]
    path.write_bytes(ORIGINAL)
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    code = installed_code(runtime, root, "plaina.json_record_pick")
    reader = capture_definition(installed_code(runtime, root, "plaina.capture_nodes"), "text")
    decode = node_definition(installed_code(runtime, root, "plaina.node_library"), "decode_json")
    provider = external_definition(installed_code(runtime, root, "plaina.external_nodes"), operation, "tool")
    check = record_check_definition(code)
    pick = record_pick_definition(code)
    assert check["ports"][:-1] == pick["ports"]
    assert check["ports"][-1]["type"]["properties"]["value"] == {"type": "boolean"}
    assert check["execution"] == {"behavior": "pure", "effects": []}
    definitions = {key: put(runtime, body) for key, body in (
        ("read", reader), ("decode", decode), ("check", check), ("pick", pick), ("send", provider))}
    nodes = edit(runtime, root, [
        add("read", definitions["read"], capture_settings(capture)), add("decode", definitions["decode"]),
        add("keys", definitions["decode"], {"input": {"kind": "text", "value": '["id","path"]'}}),
        add("check", definitions["check"]), add("pick", definitions["pick"]),
        add("send", definitions["send"], {"preconditions": json_value({"approved": True})}),
        binding(("read", "value"), ("decode", "input")),
        binding(("decode", "value"), ("check", "input")), binding(("keys", "value"), ("check", "keys")),
        binding(("decode", "value"), ("pick", "input")), binding(("keys", "value"), ("pick", "keys")),
        binding(("pick", "value"), ("send", "in.batch")),
        {"kind": "route", "route": {"edge": "send", "source": {"child": "$entry", "port": "run"},
            "gate": {"source": {"child": "check", "port": "ready"}, "equals": True},
            "target": {"child": "send", "port": "run"}}},
    ])["refs"]
    return root, nodes, definitions, code, file, capture


def replace_capture(runtime, root, file, path, data):
    path.write_bytes(data)
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    edit(runtime, root, [{"kind": "settings", "child": "read", "settings": capture_settings(capture)}])
    return capture


def operands(definitions, ref, data):
    digest = sha256(data).hexdigest()
    decoder = {"kind": "definition", **definitions["decode"]}
    sources = [{"kind": "capture", "ref": ref, "revision": digest, "sha256": digest, "encoding": "utf-8"},
               {"kind": "definition", **definitions["read"]}, decoder]
    return {"input": {"value": json_value(json.loads(data)), "sources": sources},
            "keys": {"value": json_value(["id", "path"]), "sources": [decoder]}}


def test_incomplete_manifest_rows(tmp_path, monkeypatch):
    workspace, path = tmp_path / "workspace", tmp_path / "manifest.json"
    provider = BatchProvider()
    operation = ExternalOperation(provider, "send")
    with recorded_host(workspace, monkeypatch) as (server, posts):
        runtime = server.runtime
        root, nodes, definitions, code, file, original = wire(runtime, path, operation)
        old_inputs = operands(definitions, original, ORIGINAL)
        check_source = {"kind": "definition", **definitions["check"]}
        old_sources = old_inputs["input"]["sources"] + [check_source]
        before = counts(runtime)
        path.write_bytes(MALFORMED)
        preview = api(server, "POST", "/api/evaluate", {
            "port": {"node": nodes["check"], "port": "value"}, "frame": None})
        assert preview == {"value": json_value(ISSUES), "sources": old_sources}
        assert posts == ["/api/evaluate"]
        assert counts(runtime) == before and before[1] == 0
        assert not provider.calls

    with open_workspace(workspace, capabilities={"tool": operation}) as runtime:
        report = submit(runtime, nodes["check"], "retain-report")
        old = execution(runtime, report)
        assert old["inputs"] == old_inputs and old["definition"] == definitions["check"]
        assert old["outputs"] == {"value": preview, "ready": {"value": json_value(False), "sources": old_sources}}
        assert old["outputs"]["ready"]["value"]["value"] is False
        assert runtime.evaluate({"node": nodes["pick"], "port": "value"})["error"]["code"] == "invalid_selection"
        skipped = submit(runtime, root, "skip-incomplete")
        assert execution(runtime, skipped)["status"] == "succeeded"
        assert children_executions(runtime, skipped) == {}

        bad = replace_capture(runtime, root, file, path, MALFORMED)
        rejected = submit(runtime, nodes["check"], "malformed")
        failed = execution(runtime, rejected)
        assert failed["status"] == "failed" and failed["error"]["code"] == "invalid_command"
        assert failed["inputs"] == operands(definitions, bad, MALFORMED) and failed["outputs"] is None
        corrected = replace_capture(runtime, root, file, path, CORRECTED)
        assert original != corrected
        new_inputs = operands(definitions, corrected, CORRECTED)
        sources = new_inputs["input"]["sources"]
        for port, expected in (("value", []), ("ready", True)):
            actual = runtime.evaluate({"node": nodes["check"], "port": port})
            assert actual == {"value": json_value(expected), "sources": sources + [check_source]}
            assert type(actual["value"]["value"]) is type(expected)
        pick = submit(runtime, nodes["pick"], "retain-selector")
        selected = execution(runtime, pick)
        assert selected["inputs"] == new_inputs and selected["definition"] == definitions["pick"]
        pick_sources = sources + [{"kind": "definition", **definitions["pick"]}]
        assert selected["outputs"] == {"value": {"value": json_value(PROJECTED), "sources": pick_sources}}
        assert not provider.calls

        send = request(runtime, root, "send-corrected")
        receipt = runtime.invoke(send)
        assert execution(runtime, receipt)["status"] == "succeeded"
        child = children_executions(runtime, receipt)["send"]
        sent = runtime.inspect(child)["body"]
        assert sent["definition"] == definitions["send"] and sent["status"] == "succeeded"
        batch = {"value": json_value(PROJECTED), "sources": pick_sources + [check_source]}
        assert sent["inputs"]["in.batch"] == batch
        assert provider.calls == [{"provider_id": "fixture", "operation_id": "send", "expected_revision": "v1",
                                   "invocation_id": child["object"], "inputs": {"batch": batch},
                                   "preconditions": {"approved": True}}]
        assert provider.calls[0]["inputs"]["batch"]["value"]["value"][1]["path"] is False
        assert runtime.invoke(send) == receipt and len(provider.calls) == 1
        totals = counts(runtime)

    path.unlink()
    with serving(workspace) as server:
        for result, body in ((report, old), (rejected, failed), (pick, selected)):
            assert inspect(server, result["refs"]["execution"])["body"] == body
        assert inspect(server, child)["body"] == sent
        for body, key, entrypoint in ((old, "check", "execute_check_records"),
                                      (selected, "pick", "execute_pick_records")):
            closure = inspect(server, body["closure"])["body"]["nodes"]
            pinned = closure[nodes[key]["object"]]["definition"]["implementation"]["code"]
            assert pinned == {**code, "entrypoint": entrypoint}
        for inputs, data in ((old_inputs, ORIGINAL), (new_inputs, CORRECTED)):
            source = inputs["input"]["sources"][0]
            assert api(server, "POST", "/api/read", {"kind": "capture", "capture": source["ref"]}) == {
                "value": {"kind": "text", "value": data.decode()}, "sources": [source]}
        assert api(server, "POST", "/api/read", {"kind": "execution_output",
            "execution": report["refs"]["execution"], "port": "value"}) == preview
        assert server.runtime.invoke(send) == receipt
        assert counts(server.runtime) == totals and len(provider.calls) == 1
