"""Name a retained vector from a captured manifest without replaying the provider."""

from hashlib import sha256
from importlib.metadata import distribution
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest

from plaina import json_zip
from plaina.api import ApiError
from plaina.capture_nodes import capture_definition
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.json_entries import entries_definition, object_from_entries
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.saved_outputs import saved_output_definition
from test_base64_nodes import install_candidate
from test_capture_nodes import installed_code, request, rows
from test_external_operations import EMPTY, JSON
from test_host import api, inspect, serving
from test_runtime import add, binding, command, edit, page, put, submit
from test_workflow_manifest_patch import observe, tagged


MANIFEST = b'["total","job","checks"]'
VECTOR = [12, "J7", ["sum"]]
ENTRIES = [{"key": "total", "value": 12}, {"key": "job", "value": "J7"},
           {"key": "checks", "value": ["sum"]}]
REPORT = {"total": 12, "job": "J7", "checks": ["sum"]}


def test_named_pairs_preserve_literal_names_and_detach_nested_values():
    assert json_zip.named_pairs([], []) == []
    names = ["", "a.b", "A.B", " / ", "nested"]
    values = [None, False, -0.0, 7, {"items": [1.25]}]
    entries = json_zip.named_pairs(names, values)
    assert [row["key"] for row in entries] == names
    assert entries[1]["value"] is False and type(entries[3]["value"]) is int
    assert math.copysign(1, entries[2]["value"]) == -1
    values[-1]["items"].append(2)
    assert object_from_entries(entries) == {
        "": None, "a.b": False, "A.B": -0.0, " / ": 7, "nested": {"items": [1.25]}}
    entries[-1]["value"]["items"].clear()
    assert values[-1] == {"items": [1.25, 2]}
    keys = [str(index) for index in range(1024)]
    assert len(object_from_entries(json_zip.named_pairs(keys, keys))) == 1024


@pytest.mark.parametrize("names, values, code", [
    ("a", [1], "invalid_command"), (["a"], (1,), "invalid_command"),
    (["a", "a"], [1, float("inf")], "invalid_command"),
    (["a"], [1, {"later": "\ud800"}], "invalid_utf8"),
    ([str(index) for index in range(1025)], [None] * 1025, "size_limit"),
    (["a"], ["x" * 65510], "size_limit"),
])
def test_complete_inputs_and_tagged_output_are_bounded(names, values, code):
    with pytest.raises(ApiError) as refusal:
        json_zip.named_pairs(names, values)
    assert refusal.value.error["code"] == code


class Provider:
    def __init__(self, name, inputs, outputs):
        self.name = name
        self.inputs = inputs
        self.outputs = outputs
        self.calls = []

    def describe(self, operation_id):
        return {"provider_id": self.name, "operation_id": operation_id, "revision": "tool-1",
                "inputs": self.inputs, "outputs": {key: JSON for key in self.outputs},
                "preconditions": EMPTY, "execution": {"behavior": "explicit", "effects": ["local_commit"]},
                "capabilities": {"inspect": False, "cancel": False}}

    def invoke(self, request):
        self.calls.append(request)
        return {"provider_id": self.name, "operation_id": "report", "revision": "native-1",
                "invocation_id": request["invocation_id"], "status": "succeeded",
                "outputs": {key: {"value": tagged(value), "sources": []} for key, value in self.outputs.items()},
                "error": None, "handle": None}


def wire(runtime, root, operations):
    code = {name: installed_code(runtime, root, "plaina." + name) for name in (
        "external_nodes", "capture_nodes", "node_library", "saved_outputs", "json_zip", "json_entries")}
    bodies = {name: external_definition(code["external_nodes"], operation, name)
              for name, operation in operations.items()}
    bodies.update(manifest=capture_definition(code["capture_nodes"], "text"),
                  decode=node_definition(code["node_library"], "decode_json"),
                  saved=saved_output_definition(code["saved_outputs"], "json"),
                  pairs=json_zip.named_pairs_definition(code["json_zip"]),
                  report=entries_definition(code["json_entries"], "from_entries"))
    definitions = {name: put(runtime, body) for name, body in bodies.items()}
    tool = edit(runtime, root, [add("source", definitions["source"], {"preconditions": tagged({})})])
    original = submit(runtime, tool["refs"]["source"], "fetch")["refs"]["execution"]
    selection = {"execution": original, "port": "out.vector"}
    nodes = edit(runtime, root, [
        add("manifest", definitions["manifest"]), add("decode", definitions["decode"]),
        add("saved", definitions["saved"], {"request": tagged(selection)}),
        add("pairs", definitions["pairs"]), add("report", definitions["report"]),
        add("sink", definitions["sink"], {"preconditions": tagged({})}),
        binding(("manifest", "value"), ("decode", "input")),
        binding(("decode", "value"), ("pairs", "names")),
        binding(("saved", "value"), ("pairs", "values")),
        binding(("pairs", "value"), ("report", "input")),
        binding(("report", "value"), ("sink", "in.report")),
    ])["refs"]
    return nodes, definitions, original, code["json_zip"]


def select_manifest(runtime, root, path, file, document):
    path.write_bytes(document)
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    edit(runtime, root, [{"kind": "settings", "child": "manifest",
                          "settings": {"capture": {"kind": "capture", "value": capture}}}])
    return capture


def expected_observations(capture, definitions):
    digest = sha256(MANIFEST).hexdigest()
    source = {"kind": "capture", "ref": capture, "revision": digest, "sha256": digest, "encoding": "utf-8"}
    owners = {key: {"kind": "definition", **definition} for key, definition in definitions.items()}
    names = {"value": tagged(["total", "job", "checks"]),
             "sources": [source, owners["manifest"], owners["decode"]]}
    vector = {"value": tagged(VECTOR), "sources": [owners["source"]]}
    values = {"value": tagged(VECTOR), "sources": [owners["source"], owners["saved"]]}
    pairs = {"value": tagged(ENTRIES), "sources": names["sources"] + values["sources"] + [owners["pairs"]]}
    report = {"value": tagged(REPORT), "sources": pairs["sources"] + [owners["report"]]}
    return names, vector, values, pairs, report


def exercise(scratch):
    workspace = scratch / "workspace"
    path = scratch / "manifest.json"
    path.write_bytes(b'[]')
    source = Provider("source", {}, {"vector": VECTOR})
    sink = Provider("sink", {"report": JSON}, {})
    operations = {provider.name: ExternalOperation(provider, "report") for provider in (source, sink)}
    receipt = json.loads(distribution("plaina").read_text("direct_url.json"))
    wheel = Path(url2pathname(urlsplit(receipt["url"]).path))
    artifact = sha256(wheel.read_bytes()).hexdigest()
    with open_workspace(workspace, capabilities=operations) as runtime:
        assert runtime.describe()["artifact_sha256"] == artifact
        root = page(runtime)
        nodes, definitions, original, code = wire(runtime, root, operations)
        file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
        for identity, document, error in (
            ("duplicate", b'["total","job","total"]', "invalid_command"),
            ("short", b'["total","job"]', "invalid_selection"),
            ("bad-name", b'["total","job",{}]', "invalid_command"),
        ):
            select_manifest(runtime, root, path, file, document)
            refused = runtime.invoke(request(runtime, nodes["sink"], identity))
            assert refused["disposition"] == "rejected" and refused["refs"] == {}, refused
            assert refused["error"]["code"] == error
            assert len(source.calls) == 1 and not sink.calls
        capture = select_manifest(runtime, root, path, file, MANIFEST)
        names, vector, values, pairs, report = expected_observations(capture, definitions)

    with serving(workspace) as server:
        before = rows(server.runtime)
        assert len(before["executions"]) == 1
        preview = observe(server, "/api/evaluate", {"port": {"node": nodes["report"], "port": "value"},
                                                    "frame": None})
        assert preview == report
        assert rows(server.runtime) == before
        assert len(source.calls) == 1 and not sink.calls

    with open_workspace(workspace, capabilities=operations) as runtime:
        runs = {key: submit(runtime, nodes[key], "retain-" + key)["refs"]["execution"]
                for key in ("pairs", "report")}
        assert len(source.calls) == 1 and not sink.calls
        send = request(runtime, nodes["sink"], "send")
        accepted = runtime.invoke(send)
        assert accepted["disposition"] == "accepted", accepted
        runs["sink"] = accepted["refs"]["execution"]
        invocation = {"provider_id": "sink", "operation_id": "report", "expected_revision": "tool-1",
                      "invocation_id": runs["sink"]["object"], "inputs": {"report": report}, "preconditions": {}}
        assert sink.calls == [invocation]
        select_manifest(runtime, root, path, file, b'["count","job","checks"]')

    with serving(workspace) as server:
        before = rows(server.runtime)
        assert len(before["executions"]) == 4
        assert server.runtime.evaluate({"node": nodes["report"], "port": "value"})["value"] == tagged(
            {"count": 12, "job": "J7", "checks": ["sum"]})
        retained = {key: inspect(server, run)["body"] for key, run in runs.items()}
        for key, body in retained.items():
            assert body["status"] == "succeeded" and body["definition"] == definitions[key]
        assert retained["pairs"]["inputs"] == {"names": names, "values": values}
        assert retained["report"]["inputs"] == {"input": pairs}
        assert retained["sink"]["inputs"]["in.report"] == report
        for execution, port, expected in ((original, "out.vector", vector), (runs["pairs"], "value", pairs),
                                          (runs["report"], "value", report)):
            assert api(server, "POST", "/api/read", {"kind": "execution_output", "execution": execution,
                                                      "port": port}) == expected
        evidence = retained["sink"]["outputs"]["evidence"]["value"]["value"]
        assert evidence["request"] == invocation and evidence["dispatch"] == "observed"
        assert evidence["native"]["status"] == "succeeded"
        closure = inspect(server, retained["pairs"]["closure"])["body"]["nodes"]
        pinned = closure[nodes["pairs"]["object"]]["definition"]["implementation"]["code"]
        assert pinned == {**code, "entrypoint": "execute_named_pairs", "artifact_sha256": artifact}
        for ref, data in ((capture, MANIFEST), (pinned["source"], Path(json_zip.__file__).read_bytes())):
            readback = api(server, "POST", "/api/read", {"kind": "capture", "capture": ref})
            assert readback["value"]["value"].encode("utf-8") == data
        assert rows(server.runtime) == before

    with open_workspace(workspace, capabilities=operations) as runtime:
        assert runtime.invoke(send) == accepted
        assert rows(runtime) == before
        assert len(source.calls) == 1 and sink.calls == [invocation]


def test_name_saved_report_fields(tmp_path):
    candidate = Path(__file__).resolve().parents[1] / "src/plaina/json_zip.py"
    if Path(json_zip.__file__).resolve() == candidate:
        target = install_candidate(tmp_path / "build")
        subprocess.run([sys.executable, "-B", __file__, tmp_path], cwd=tmp_path, check=True,
                       env={**os.environ, "PYTHONPATH": str(target)}, timeout=90,
                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    else:
        exercise(tmp_path)


if __name__ == "__main__":
    exercise(Path(sys.argv[1]))
