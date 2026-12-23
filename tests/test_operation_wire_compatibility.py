"""Loopback graph admission and retained evidence with deterministic providers."""

from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sqlite3

import pytest

from plaina import external_nodes
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_host import api, command, inspect, serving
from test_runtime import EMPTY_STATE, add, binding, port, submit


def tagged(rule):
    return {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
            "properties": {"kind": {"const": "json"}, "value": rule}}


class Provider:
    def __init__(self, identity, literal):
        self.identity = identity
        self.literal = literal
        self.calls = []

    def describe(self, operation_id):
        return {"provider_id": self.identity, "operation_id": operation_id, "revision": "v1",
                "inputs": {"flag": tagged({"const": self.literal})}, "outputs": {},
                "preconditions": {"type": "object"},
                "execution": {"behavior": "explicit", "effects": ["local_commit"]},
                "capabilities": {"inspect": False, "cancel": False}}

    def invoke(self, request):
        self.calls.append(request)
        return {"provider_id": self.identity, "operation_id": "record",
                "invocation_id": request["invocation_id"], "revision": "v1",
                "status": "succeeded", "outputs": {}, "handle": None, "error": None}


def retain(server, root, name, source):
    file = command(server, "file.create", {"owner": root, "relative_path": name,
        "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(server, "source.capture", {"file": file})["refs"]["capture"]
    return {"source": capture, "entrypoint": "execute",
            "sha256": hashlib.sha256(source.encode()).hexdigest(),
            "artifact_sha256": api(server)["artifact_sha256"] or "a" * 64}


def publish(server, body):
    ref = command(server, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": inspect(server, ref)["revision"]}


def leaf(code, ports):
    return {"ports": ports, "defaults": {}, "state": EMPTY_STATE,
            "execution": {"behavior": "pure", "effects": []},
            "implementation": {"kind": "python", "code": code}}


def assert_flag(request, identity, execution):
    assert request["provider_id"] == identity
    assert request["invocation_id"] == execution["object"]
    value = request["inputs"]["flag"]["value"]
    assert value["kind"] == "json" and value["value"] is True


@dataclass
class Workflow:
    workspace: Path
    root: dict
    tool: dict
    revision: str
    definitions: dict
    providers: dict

    def adoption(self, name, command_id):
        return {"id": command_id, "op": "graph.edit", "args": {
            "composition": self.root, "expected_revision": self.revision,
            "edits": [{"kind": "adopt", "child": "tool", "definition": self.definitions[name]}]}}

    def play(self, name):
        operations = {key: ExternalOperation(provider, "record")
                      for key, provider in self.providers.items()}
        provider = self.providers[name]
        assert not provider.calls
        with open_workspace(self.workspace, capabilities=operations) as runtime:
            execution = submit(runtime, self.tool, "run-" + name)["refs"]["execution"]
            assert runtime.inspect(execution)["body"]["status"] == "succeeded"
        request, = provider.calls
        assert_flag(request, "fixture." + name, execution)
        return execution

    def check_binding(self, server, name):
        graph = inspect(server, self.root)["body"]
        assert graph["children"]["tool"] == self.tool
        instance = inspect(server, self.tool)["body"]
        assert instance["definition"] == self.definitions[name]
        effective = instance["settings"]["binding"]["value"]
        assert effective["capability"] == name
        assert effective["description"]["provider_id"] == "fixture." + name
        return graph["graph_revision"]


def wire(server, workspace):
    root = command(server, "composition.create", {"name": "Flags"})["refs"]["composition"]
    code = retain(server, root, "flag.py", 'def execute(context, inputs):\n'
                  '    return {"flag": {"kind": "json", "value": True}}\n')
    source = publish(server, leaf(code, [port("flag", schema=tagged({"const": True}))]))
    adapter = retain(server, root, "external.py", Path(external_nodes.__file__).read_text("utf-8"))
    providers = {name: Provider("fixture." + name, literal) for name, literal in (
        ("original", True), ("numeric", 1), ("replacement", True))}
    definitions = {name: publish(server, external_nodes.external_definition(
        adapter, ExternalOperation(provider, "record"), name)) for name, provider in providers.items()}
    placed = command(server, "graph.edit", {"composition": root,
        "expected_revision": inspect(server, root)["body"]["graph_revision"], "edits": [
            add("source", source), add("tool", definitions["original"],
                                       {"preconditions": {"kind": "json", "value": {}}}),
            binding(("source", "flag"), ("tool", "in.flag"))]})["refs"]
    revision = inspect(server, root)["body"]["graph_revision"]
    return Workflow(workspace, root, placed["tool"], revision, definitions, providers)


@pytest.fixture
def baseline(tmp_path):
    with serving(tmp_path) as server:
        workflow = wire(server, tmp_path)
    original = workflow.play("original")
    return workflow, original


def refuse(workflow, edit):
    with serving(workflow.workspace) as server:
        before = inspect(server, workflow.root)
        tool = inspect(server, workflow.tool)
        refused = api(server, "POST", "/api/command", edit, expected=400)
        assert refused["disposition"] == "rejected"
        assert refused["error"]["code"] == "invalid_declaration"
        assert inspect(server, workflow.root) == before
        assert inspect(server, workflow.tool) == tool
        assert workflow.check_binding(server, "original") == workflow.revision
    path = workflow.workspace / ".plaina" / "workspace.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as database:
        rows = database.execute("SELECT body FROM receipts WHERE id='bad-numeric-adoption'")
        assert [json.loads(body) for body, in rows] == [refused]
        assert database.execute("SELECT count(*) FROM executions").fetchone() == (1,)
    return refused


def test_boolean_wire_rejects_numeric_adoption(baseline):
    workflow, original = baseline
    refuse(workflow, workflow.adoption("numeric", "bad-numeric-adoption"))
    assert not workflow.providers["numeric"].calls
    assert_flag(workflow.providers["original"].calls[0], "fixture.original", original)


def test_corrected_provider_keeps_boolean_inputs(baseline):
    workflow, original = baseline
    edit = workflow.adoption("numeric", "bad-numeric-adoption")
    refused = refuse(workflow, edit)
    assert refuse(workflow, edit) == refused
    with serving(workflow.workspace) as server:
        corrected = workflow.adoption("replacement", "adopt-replacement")
        assert api(server, "POST", "/api/command", corrected)["disposition"] == "accepted"
        assert workflow.check_binding(server, "replacement") != workflow.revision
        assert not workflow.providers["replacement"].calls
    replacement = workflow.play("replacement")
    assert replacement != original
    with serving(workflow.workspace) as server:
        for name, execution in (("original", original), ("replacement", replacement)):
            saved = inspect(server, execution)["body"]
            assert saved["definition"] == workflow.definitions[name]
            assert saved["inputs"]["in.flag"]["value"]["value"] is True
            result = api(server, "POST", "/api/read", {"kind": "execution_output",
                         "execution": execution, "port": "evidence"})["value"]["value"]
            assert result["native"]["status"] == "succeeded"
            assert result["native"]["provider_id"] == "fixture." + name
            assert_flag(result["request"], "fixture." + name, execution)
            assert workflow.providers[name].calls == [result["request"]]
    assert not workflow.providers["numeric"].calls


@pytest.mark.parametrize("direction", ["in", "out"])
def test_exposed_port_rejects_numeric_enum(tmp_path, direction):
    with serving(tmp_path) as server:
        root = command(server, "composition.create", {"name": "Expose"})["refs"]["composition"]
        code = retain(server, root, "echo.py", 'def execute(context, inputs):\n'
                      '    return {"out": inputs["in"]}\n')
        schema = tagged({"enum": [{"flags": [False]}]})
        echo = publish(server, leaf(code, [port("in", "in", schema), port("out", "out", schema)]))
        entry = {"source": {"child": "echo", "port": direction}, "read": "current", "gate": None}
        body = {"ports": [port("flag", direction, tagged({"enum": [{"flags": [0]}]}))],
                "defaults": {}, "state": EMPTY_STATE, "execution": {"behavior": "pure", "effects": []},
                "implementation": {"kind": "composition", "children": [add("echo", echo)["child"]],
                    "bindings": [], "actions": [], "exposed": {"flag": [entry]}}}
        result = command(server, "definition.put", {"body": body}, expected=400)
        assert result["error"]["code"] == "invalid_declaration"
        body["ports"][0]["type"] = schema
        publish(server, body)
        body["ports"][0]["type"] = {}
        command(server, "definition.put", {"body": body}, expected=200 if direction == "out" else 400)


def test_composition_binding_requires_exact_json_schema_unless_target_empty(tmp_path):
    with serving(tmp_path) as server:
        root = command(server, "composition.create", {"name": "Numbers"})["refs"]["composition"]
        code = retain(server, root, "numbers.py", 'def execute(context, inputs):\n'
                      '    return {"out": {"kind": "json", "value": {"a": [1], "b": 2}}}\n')
        schema = tagged({"const": {"a": [1], "b": 2}})
        source = publish(server, leaf(code, [port("out", schema=schema)]))

        def connect(target_schema, expected):
            target = publish(server, leaf(code, [port("in", "in", target_schema),
                                                port("out", schema=schema)]))
            body = {"ports": [], "defaults": {}, "state": EMPTY_STATE,
                    "execution": {"behavior": "pure", "effects": []},
                    "implementation": {"kind": "composition", "children": [
                        add("source", source)["child"], add("target", target)["child"]],
                        "bindings": [binding(("source", "out"), ("target", "in"))["binding"]],
                        "actions": [], "exposed": {}}}
            return command(server, "definition.put", {"body": body}, expected=expected)

        rejected = connect(tagged({"const": {"b": 2, "a": [True]}}), 400)
        assert rejected["error"]["code"] == "invalid_declaration"
        connect(tagged({"const": {"b": 2, "a": [1.0]}}), 200)
        connect(tagged({"type": "object"}), 400)
        connect({}, 200)
