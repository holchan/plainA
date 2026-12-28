"""Preview a captured manifest, then deliberately retain the check and send once."""

from hashlib import sha256
from importlib.metadata import distribution
import json
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest

from plaina.capture_nodes import capture_definition
from plaina.definitions import ports, text_definition
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.text import missing_template_fields, template, template_readiness_definition
from plaina.value_adapters import adapter_definition
from test_capture_nodes import installed_code, rows
from test_external_nodes import Provider, json_value, text
from test_host import api, inspect, play, serving
from test_runtime import JSON, add, binding, command, edit, page, put, submit
from test_text_capture import state
from test_workflow_manifest_patch import observe


PATTERN = "Build $title for ${owner}: $ticket / $owner $$"
DRAFT = b'{"title":"Q3"}'
CORRECTED = b'{"title":"Q3","owner":"Ada","ticket":"R7"}'


def test_names_are_ordered_literal_and_nonrecursive():
    values = {"Title": "", "owner": "$ghost ${extra}"}
    pattern = "$Title $title $${literal} $$name $$$id ${title} $owner $_2 $ID ${id}"
    assert missing_template_fields(pattern, values) == ["title", "id", "_2", "ID"]
    assert missing_template_fields("$$ $${literal} $Title $owner", values) == []
    assert template("$$ $${literal} $Title $owner", values) == "$ ${literal}  $ghost ${extra}"
    with pytest.raises(ValueError, match="missing template value"):
        template(pattern, values)


@pytest.mark.parametrize("pattern, values, error", [
    ("$first ${private", {}, ValueError), ("$first $9", {}, ValueError),
    ("$first $", {}, ValueError), ("$first", {"unused-é": "private"}, ValueError),
    ("$first", {"ok": "", "unused": 7}, TypeError), ("$first", {1: "private"}, TypeError),
])
def test_invalid_drafts_never_return_partial_names(pattern, values, error):
    for operation in (missing_template_fields, template):
        with pytest.raises(error) as failure:
            operation(pattern, values)
        assert "private" not in str(failure.value) and len(str(failure.value)) < 100


def capture_settings(capture):
    return {"capture": {"kind": "capture", "value": capture}}


def wire(runtime, root, capture, operation):
    code = {name: installed_code(runtime, root, "plaina." + name) for name in (
        "capture_nodes", "node_library", "value_adapters", "text", "external_nodes")}
    bodies = {
        "manifest": capture_definition(code["capture_nodes"], "text"),
        "decode": node_definition(code["node_library"], "decode_json"),
        "map": adapter_definition(code["value_adapters"], "json_to_string_map"),
        "pattern": text_definition(code["text"]),
        "check": template_readiness_definition(code["text"]),
        "template": text_definition(code["text"], "template"),
        "report": external_definition(code["external_nodes"], operation, "report"),
    }
    check = ports(bodies["check"])
    assert set(check) == {"pattern", "values", "run", "missing", "ready"}
    for name in ("pattern", "values", "run"):
        assert check[name] == ports(bodies["template"])[name]
    assert check["missing"]["type"] == JSON
    boolean = adapter_definition(code["value_adapters"], "boolean_to_json")
    assert check["ready"]["type"] == ports(boolean)["input"]["type"]
    assert bodies["check"]["execution"] == {"behavior": "pure", "effects": []}
    definitions = {name: put(runtime, body) for name, body in bodies.items()}
    return edit(runtime, root, [
        add("manifest", definitions["manifest"], capture_settings(capture)),
        add("decode", definitions["decode"]), add("map", definitions["map"]),
        add("pattern", definitions["pattern"], initial={"text": PATTERN}),
        add("check", definitions["check"]), add("template", definitions["template"]),
        add("report", definitions["report"], {"preconditions": json_value({"authorized": True})}),
        binding(("manifest", "value"), ("decode", "input")),
        binding(("decode", "value"), ("map", "input")),
        binding(("map", "value"), ("check", "values")),
        binding(("map", "value"), ("template", "values")),
        binding(("pattern", "value"), ("check", "pattern")),
        binding(("pattern", "value"), ("template", "pattern")),
        binding(("template", "value"), ("report", "in.text")),
    ])["refs"]


def preview(server, node, port, status=200):
    return observe(server, "/api/evaluate", {"port": {"node": node, "port": port}, "frame": None}, status)


def assert_invalid_preview(server, node):
    before = rows(server.runtime)
    for port in ("missing", "ready"):
        refusal = preview(server, node, port, 400)
        assert set(refusal) == {"error"} and refusal["error"]["code"] == "invalid_result"
        assert len(refusal["error"]["message"]) < 100
        assert "bad-key" not in str(refusal) and "private" not in str(refusal)
    assert rows(server.runtime) == before


def test_invalid_unused_map_key_refuses_both_outputs(tmp_path):
    with serving(tmp_path) as server:
        runtime = server.runtime
        root = page(runtime)
        code = installed_code(runtime, root, "plaina.text")
        definition = put(runtime, template_readiness_definition(code))
        node = edit(runtime, root, [add("check", definition, {
            "pattern": text("$first $second"), "values": json_value({"bad-key": "private"})
        })])["refs"]["check"]
        assert_invalid_preview(server, node)
        assert not rows(runtime)["executions"]


def test_missing_fields_before_explicit_report(tmp_path):
    workspace = tmp_path / "workspace"
    path = tmp_path / "manifest.json"
    path.write_bytes(DRAFT)
    provider = Provider()
    operation = ExternalOperation(provider, "transform")
    with serving(workspace) as server:
        runtime = server.runtime
        receipt = json.loads(distribution("plaina").read_text("direct_url.json"))
        wheel = Path(url2pathname(urlsplit(receipt["url"]).path))
        assert api(server)["artifact_sha256"] == sha256(wheel.read_bytes()).hexdigest()
        root = page(runtime)
        file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
        original = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        nodes = wire(runtime, root, original, operation)
        revision = inspect(server, nodes["pattern"])["body"]["state_revision"]
        before = rows(runtime)
        assert not before["executions"]
        missing = preview(server, nodes["check"], "missing")
        assert missing["value"] == json_value(["owner", "ticket"])
        assert not provider.calls and rows(runtime) == before
        assert preview(server, nodes["check"], "ready")["value"]["value"] is False
        assert rows(runtime) == before

        retained = play(server, nodes["check"], "retain-check")["refs"]["execution"]
        assert inspect(server, retained)["body"]["status"] == "succeeded"
        state(runtime, nodes["pattern"], "$owner ${private")
        assert_invalid_preview(server, nodes["check"])
        state(runtime, nodes["pattern"], PATTERN)
        revised = inspect(server, nodes["pattern"])["body"]["state_revision"]
        assert revised != revision
        path.write_bytes(CORRECTED)
        assert preview(server, nodes["check"], "missing")["value"] == json_value(["owner", "ticket"])
        corrected = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        assert corrected != original
        edit(runtime, root, [{"kind": "settings", "child": "manifest", "settings": capture_settings(corrected)}])
        before = rows(runtime)
        assert len(before["executions"]) == 1
        assert preview(server, nodes["check"], "missing")["value"] == json_value([])
        assert preview(server, nodes["check"], "ready")["value"]["value"] is True
        assert rows(runtime) == before and not provider.calls

    with open_workspace(workspace, capabilities={"report": operation}) as runtime:
        assert not provider.calls
        sent = submit(runtime, nodes["report"], "send-corrected")["refs"]["execution"]
        assert runtime.inspect(sent)["body"]["status"] == "succeeded"
        invocation, = provider.calls
        assert invocation["invocation_id"] == sent["object"]
        assert invocation["inputs"]["text"]["value"] == text("Build Q3 for Ada: R7 / Ada $")

    with serving(workspace) as server:
        before = rows(server.runtime)
        assert len(before["executions"]) == 2
        report = api(server, "POST", "/api/read", {
            "kind": "execution_output", "execution": retained, "port": "missing"})
        assert report["value"] == json_value(["owner", "ticket"])
        inputs = inspect(server, retained)["body"]["inputs"]
        assert inputs["pattern"]["value"] == text(PATTERN)
        assert inputs["values"]["value"] == json_value({"title": "Q3"})
        evidence = api(server, "POST", "/api/read", {
            "kind": "execution_output", "execution": sent, "port": "evidence"})
        assert evidence["value"]["value"]["request"] == invocation
        request = invocation["inputs"]["text"]
        assert inspect(server, sent)["body"]["inputs"]["in.text"] == request
        for observation, capture, data, version in (
                (report, original, DRAFT, revision), (request, corrected, CORRECTED, revised)):
            sources = observation["sources"]
            digest = sha256(data).hexdigest()
            assert {"kind": "capture", "ref": capture, "revision": digest,
                    "sha256": digest, "encoding": "utf-8"} in sources
            assert {"kind": "state", "ref": nodes["pattern"], "revision": version} in sources
            assert api(server, "POST", "/api/read", {
                "kind": "capture", "capture": capture})["value"] == text(data.decode())
        assert rows(server.runtime) == before and provider.calls == [invocation]
