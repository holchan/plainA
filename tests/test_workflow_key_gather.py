"""Order two real captures over loopback and retain one explicit fixture report."""

from hashlib import sha256
from importlib.metadata import distribution
import json
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest

from plaina.api import ApiError
from plaina.capture_nodes import capture_definition
from plaina.external_nodes import external_definition
from plaina.json_gather import execute_key_gather, gather_keys, key_gather_definition
from plaina.json_index import index_definition
from plaina.json_projection import projection_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from test_capture_nodes import installed_code, json_value, observation, request, rows
from test_external_workflow import calls, workflow
from test_host import api, inspect, serving
from test_runtime import EMPTY_STATE, JSON, add, binding, command, edit, page, port, put


RECORDS = b'[{"id":"z","n":2},{"id":"a","n":3}]'
REORDERED = b'[{"id":"a","n":3},{"id":"z","n":2}]'
KEYS = b'["a","z","a"]'
MISSING = b'["a","z","absent"]'
MANIFEST = {"message": "ordered", "values": [3, 2, 3]}


def test_literal_keys_and_independent_copies():
    index = {"": None, "a.b/0": {"nested": [1]}, "0": False, "é": 3, "e\u0301": 4}
    batch = gather_keys(index, ["a.b/0", "", "0", "é", "e\u0301", "a.b/0"])
    assert batch == [{"nested": [1]}, None, False, 3, 4, {"nested": [1]}]
    batch[0]["nested"].append(2)
    assert index["a.b/0"] == batch[-1] == {"nested": [1]}
    assert gather_keys({}, []) == []
    for keys in (["A"], ["a.b/0"], ["0"]):
        with pytest.raises(ApiError) as failure:
            gather_keys({"a": {"b": [1]}}, keys)
        assert failure.value.error["code"] == "invalid_selection"


def test_whole_request_and_expanded_result_limits():
    index = {str(number): number for number in range(1024)}
    assert gather_keys(index, ["0"] * 1024) == [0] * 1024
    deep = 0
    for _ in range(14):
        deep = [deep]
    assert gather_keys({"a": deep}, ["a"]) == [deep]
    hidden = "x" * (65536 - len(b'{"index":{"a":""},"keys":[]}'))
    assert gather_keys({"a": hidden}, []) == []
    for data, keys in (({**index, "extra": 1}, []), (index, ["0"] * 1025),
                       ({"a": [deep]}, []), ({"a": hidden + "x"}, []),
                       ({"a": "x" * 32760}, ["a", "a"]), ({"a": [0] * 15}, ["a"] * 1024)):
        with pytest.raises(ApiError) as failure:
            gather_keys(data, keys)
        assert failure.value.error["code"] == "size_limit"
    for data, keys in (([], []), ({}, ""), ({"0": None}, [0]), ({}, [False]),
                       ({1: 0}, []), ({"a": 1, "unused": float("nan")}, ["a"])):
        with pytest.raises(ApiError) as failure:
            gather_keys(data, keys)
        assert failure.value.error["code"] == "invalid_command"
    with pytest.raises(ApiError) as failure:
        gather_keys({"ignored": "\ud800"}, ["missing"])
    assert failure.value.error["code"] == "invalid_utf8"
    with pytest.raises(ApiError) as failure:
        execute_key_gather(None, {"index": observation(json_value({})),
                                  "keys": {"value": json_value([]), "sources": [{}]}})
    assert failure.value.error["code"] == "invalid_command"


def capture(runtime, root, path, data):
    path.write_bytes(data)
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    ref = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    digest = sha256(data).hexdigest()
    return {"kind": "capture", "ref": ref, "revision": digest, "sha256": digest, "encoding": "utf-8"}


def settings(source):
    return {"capture": {"kind": "capture", "value": source["ref"]}}


def wire(runtime, directory, operation, keys):
    receipt = json.loads(distribution("plaina").read_text("direct_url.json"))
    wheel = Path(url2pathname(urlsplit(receipt["url"]).path))
    assert sha256(wheel.read_bytes()).hexdigest() == runtime.describe()["artifact_sha256"]
    root = page(runtime)
    code = {name: installed_code(runtime, root, "plaina." + name) for name in (
        "capture_nodes", "node_library", "json_index", "json_gather", "json_projection", "external_nodes")}
    gather = key_gather_definition(code["json_gather"])
    assert gather["ports"] == [port("index", "in", JSON), port("keys", "in", JSON),
                               port("run", "in", action=True), port("value", schema=JSON)]
    assert gather["state"] == EMPTY_STATE and gather["defaults"] == {}
    assert gather["execution"] == {"behavior": "pure", "effects": []}
    bodies = {name: node_definition(code["node_library"], name) for name in ("decode_json", "object", "merge")}
    bodies.update(reader=capture_definition(code["capture_nodes"], "text"),
                  index=index_definition(code["json_index"]), gather=gather,
                  project=projection_definition(code["json_projection"]),
                  report=external_definition(code["external_nodes"], operation, "immediate"))
    definitions = {name: put(runtime, body) for name, body in bodies.items()}
    sources = {name: capture(runtime, root, directory / (name + ".json"), data)
               for name, data in (("records", RECORDS), ("keys", keys))}
    edits = []
    for name, source in sources.items():
        edits.extend([add(name, definitions["reader"], settings(source)),
                      add(name + "_json", definitions["decode_json"]),
                      binding((name, "value"), (name + "_json", "input"))])
    nodes = edit(runtime, root, edits + [
        add("index", definitions["index"], {"path": json_value(["id"])}),
        add("gather", definitions["gather"]),
        add("project", definitions["project"], {"path": json_value(["n"])}),
        add("values", definitions["object"], {"key": {"kind": "text", "value": "values"}}),
        add("message", definitions["object"], {"key": {"kind": "text", "value": "message"},
                                              "input": json_value("ordered")}),
        add("merge", definitions["merge"]),
        add("report", definitions["report"], {"preconditions": json_value({"approved": True})}),
        binding(("records_json", "value"), ("index", "input")),
        binding(("index", "value"), ("gather", "index")),
        binding(("keys_json", "value"), ("gather", "keys")),
        binding(("gather", "value"), ("project", "input")),
        binding(("project", "value"), ("values", "input")),
        binding(("values", "value"), ("merge", "items")),
        binding(("message", "value"), ("merge", "items"), 1),
        binding(("merge", "value"), ("report", "in.manifest")),
    ])["refs"]
    revisions = {name: {"kind": "definition", **definition} for name, definition in definitions.items()}
    return root, nodes, revisions, sources


def manifest(revisions, sources):
    return {"value": json_value(MANIFEST), "sources": [
        sources["records"], revisions["reader"], revisions["decode_json"], revisions["index"],
        sources["keys"], revisions["gather"], revisions["project"], revisions["object"], revisions["merge"]]}


def observe(server, path, body, status=200):
    posts = []

    class Recorder(server.RequestHandlerClass):
        def do_POST(self):
            posts.append(self.path)
            super().do_POST()

    with patch.object(server, "RequestHandlerClass", Recorder):
        result = api(server, "POST", path, body, expected=status)
    assert posts == [path]
    return result


def preview(server, nodes, status=200):
    before = rows(server.runtime)
    assert not before["executions"]
    result = observe(server, "/api/evaluate", {
        "port": {"node": nodes["merge"], "port": "value"}, "frame": None}, status)
    assert rows(server.runtime) == before
    return result


def run_report(runtime, nodes, revisions, expected, provider):
    play = request(runtime, nodes["report"], "send-report")
    receipt = runtime.invoke(play)
    assert receipt["disposition"] == "accepted", receipt
    execution = receipt["refs"]["execution"]
    route = {"provider_id": "fixture.immediate", "operation_id": "sum", "invocation_id": execution["object"]}
    sent = {**route, "expected_revision": "tool-1", "preconditions": {"approved": True},
            "inputs": {"manifest": expected}}
    assert calls(provider) == [sent]
    report = observation(json_value({"message": "ordered", "total": 8}))
    native = {**route, "revision": "native-1", "status": "succeeded", "outputs": {"report": report},
              "error": None, "handle": None}
    evidence = {"contract": "plaina.external-operation/1", "request": sent, "native": native,
                "dispatch": "observed", "error": None}
    sources = [*expected["sources"], revisions["report"]]
    saved = {"value": json_value(evidence), "sources": sources}
    body = runtime.inspect(execution)["body"]
    assert body["status"] == "succeeded" and body["inputs"]["in.manifest"] == expected
    assert body["outputs"] == {"evidence": saved, "out.report": {**report, "sources": sources}}
    return play, receipt, saved


def assert_replay(runtime, play, receipt):
    with patch.object(runtime, "_leaf", wraps=runtime._leaf) as load:
        assert runtime.invoke(play) == receipt
        load.assert_not_called()


def read_report(server, provider, play, receipt, saved):
    execution = receipt["refs"]["execution"]
    before = rows(server.runtime)
    assert observe(server, "/api/read", {
        "kind": "execution_output", "execution": execution, "port": "evidence"}) == saved
    assert_replay(server.runtime, play, receipt)
    assert rows(server.runtime) == before
    assert calls(provider) == [saved["value"]["value"]["request"]]


def test_manifest_key_order_after_reopen(tmp_path):
    workspace, provider = tmp_path / "workspace", tmp_path / "provider"
    operations = workflow.provider_bindings(provider)
    with serving(workspace) as server:
        runtime = server.runtime
        root, nodes, revisions, sources = wire(runtime, tmp_path, operations["immediate"], KEYS)
        assert preview(server, nodes) == manifest(revisions, sources)
        sources["records"] = capture(runtime, root, tmp_path / "records.json", REORDERED)
        edit(runtime, root, [{"kind": "settings", "child": "records", "settings": settings(sources["records"])}])
        expected = manifest(revisions, sources)
        assert preview(server, nodes) == expected
        assert calls(provider) == []
    with open_workspace(workspace, capabilities=operations) as runtime:
        result = run_report(runtime, nodes, revisions, expected, provider)
        changed = capture(runtime, root, tmp_path / "keys.json", b'["z"]')
        edit(runtime, root, [{"kind": "settings", "child": "keys", "settings": settings(changed)}])
        assert runtime.evaluate({"node": nodes["merge"], "port": "value"})["value"] == json_value(
            {"message": "ordered", "values": [2]})
    with serving(workspace) as server:
        read_report(server, provider, *result)


def test_missing_key_stops_report(tmp_path):
    workspace, provider = tmp_path / "workspace", tmp_path / "provider"
    operations = workflow.provider_bindings(provider)
    with serving(workspace) as server:
        root, nodes, revisions, sources = wire(server.runtime, tmp_path, operations["immediate"], MISSING)
        refusal = preview(server, nodes, 400)
        assert set(refusal) == {"error"} and refusal["error"]["code"] == "invalid_selection"
    with open_workspace(workspace, capabilities=operations) as runtime:
        blocked = runtime.invoke(request(runtime, nodes["report"], "missing-last"))
        assert blocked["disposition"] == "rejected" and blocked["refs"] == {}
        assert blocked["error"] == refusal["error"] and not rows(runtime)["executions"]
        failed = runtime.invoke(request(runtime, nodes["gather"], "bad-gather"))
        assert failed["disposition"] == "accepted"
        execution = failed["refs"]["execution"]
        body = runtime.inspect(execution)["body"]
        assert body["status"] == "failed" and body["outputs"] is None and body["error"] == refusal["error"]
        readers = [revisions["reader"], revisions["decode_json"]]
        index = {"value": json_value({"z": {"id": "z", "n": 2}, "a": {"id": "a", "n": 3}}),
                 "sources": [sources["records"], *readers, revisions["index"]]}
        assert body["inputs"] == {"index": index, "keys": {
            "value": json_value(["a", "z", "absent"]), "sources": [sources["keys"], *readers]}}
        sources["keys"] = capture(runtime, root, tmp_path / "keys.json", KEYS)
        edit(runtime, root, [{"kind": "settings", "child": "keys", "settings": settings(sources["keys"])}])
        corrected = request(runtime, nodes["gather"], "corrected-gather")
        receipt = runtime.invoke(corrected)
        assert receipt["disposition"] == "accepted"
        assert calls(provider) == []
        result = run_report(runtime, nodes, revisions, manifest(revisions, sources), provider)
    with serving(workspace) as server:
        read_report(server, provider, *result)
        assert inspect(server, execution)["body"] == body
        success = inspect(server, receipt["refs"]["execution"])["body"]
        assert success["status"] == "succeeded"
        assert success["inputs"] == {"index": index, "keys": {
            "value": json_value(["a", "z", "a"]), "sources": [sources["keys"], *readers]}}
        assert success["outputs"] == {"value": {
            "value": json_value([{"id": "a", "n": 3}, {"id": "z", "n": 2}, {"id": "a", "n": 3}]),
            "sources": [*index["sources"], sources["keys"], revisions["gather"]]}}
        assert_replay(server.runtime, corrected, receipt)
        assert calls(provider) == [result[2]["value"]["value"]["request"]]
