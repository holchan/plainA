"""Placement comparisons follow exact execution refs through edits and reopen."""

from contextlib import closing
from http.client import HTTPConnection
import hashlib
import json
from pathlib import Path
import threading
import uuid

from plaina.api import encode
from plaina.host import WorkspaceServer
from plaina.placement_comparison import placement_comparison_definition
from plaina.runtime import open_workspace

ROOT = Path(__file__).resolve().parents[1]
ACTION = {"id": "run", "direction": "in", "mode": "action", "cardinality": "one",
          "type": {"type": "null"}}
JSON = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
        "properties": {"kind": {"const": "json"}, "value": {}}}
REF = {"type": "object", "required": ["workspace", "object"], "additionalProperties": False,
       "properties": {"workspace": {"type": "string", "minLength": 1},
                      "object": {"type": "string", "minLength": 1}}}
EMPTY = {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}


REQUESTS = []


def api(server, path, body, expected=200):
    REQUESTS.append(path)
    data = encode(body)
    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=10)) as connection:
        connection.request("POST", path, data, {"Content-Type": "application/json"})
        response = connection.getresponse()
        value = json.loads(response.read())
        assert response.status == expected, value
        return value


def command(runtime, op, args):
    receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": op, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    return receipt["refs"]


def definition_code(runtime, source, entrypoint):
    capture = runtime.sources.retain(source.encode("utf-8"))
    return {"source": capture, "sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64,
            "entrypoint": entrypoint}


def provider_definition(runtime, label, calls):
    source = ("from pathlib import Path\n"
              f"CALLS = Path({str(calls)!r})\n"
              "def run(context, inputs):\n"
              "    with CALLS.open('a', encoding='utf-8') as stream:\n"
              f"        stream.write({label!r} + '\\n')\n"
              f"    return {{'value': {{'kind': 'json', 'value': {label!r}}}}}\n")
    return {"ports": [ACTION, {"id": "value", "direction": "out", "mode": "value",
             "cardinality": "one", "type": JSON}], "defaults": {}, "state": EMPTY,
            "execution": {"behavior": "explicit", "effects": ["local_read"]},
            "implementation": {"kind": "python", "code": definition_code(runtime, source, "run")}}


def publish(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def setup(runtime, calls):
    a = publish(runtime, provider_definition(runtime, "A", calls))
    b = publish(runtime, provider_definition(runtime, "B", calls))
    import plaina.placement_comparison as comparison_module
    comparison_source = Path(comparison_module.__file__).read_text(encoding="utf-8")
    comparison = publish(runtime, placement_comparison_definition(
        definition_code(runtime, comparison_source, "execute_comparison")))
    root = command(runtime, "composition.create", {"name": "workflow"})["composition"]
    body = runtime.inspect(root)["body"]
    refs = command(runtime, "graph.edit", {"composition": root,
        "expected_revision": body["graph_revision"], "edits": [
            {"kind": "add", "child": {"key": "operation", "settings": {}, "definition": a}},
            {"kind": "add", "child": {"key": "comparison", "settings": {}, "definition": comparison}}]})
    nodes = runtime.inspect(root)["body"]["children"]
    return root, nodes["operation"], nodes["comparison"], a, b, comparison


def submit(runtime, node, port, inputs=None, command_id=None):
    instance = runtime.inspect(node)["body"]
    return runtime.invoke({"id": command_id or uuid.uuid4().hex, "op": "execution.submit",
        "args": {"target": {"node": node, "port": port},
                  "expected_definition": instance["definition"]["revision"],
                  "inputs": inputs or {}, "parent": None}})


def compare_input(execution):
    return {"execution": {"kind": "json", "value": execution}}


def saved(runtime, receipt, port):
    return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"],
                         "port": port})


def ref_source_definition(runtime, execution):
    literal = {"kind": "json", "value": execution}
    source = f"def select(context, inputs):\n    return {{'value': {literal!r}}}\n"
    code = definition_code(runtime, source, "select")
    tagged_ref = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
                  "properties": {"kind": {"const": "json"}, "value": REF}}
    return {"ports": [{"id": "value", "direction": "out", "mode": "value",
                       "cardinality": "one", "type": tagged_ref}],
            "defaults": {}, "state": EMPTY,
            "execution": {"behavior": "pure", "effects": []},
            "implementation": {"kind": "python", "code": code}}

def test_changed_definition_after_adoption(tmp_path):
    workspace, calls = tmp_path / "workspace", tmp_path / "provider-calls.log"
    with serving(workspace) as server:
        runtime = server.runtime
        root, operation, comparison, definition_a, definition_b, comparison_definition = setup(runtime, calls)
        first = submit(runtime, operation, "run")
        assert first["disposition"] == "accepted"
        execution_a = first["refs"]["execution"]
        assert runtime.inspect(execution_a)["body"]["status"] == "succeeded"
        initial_revision = runtime.inspect(operation)["revision"]
        rename = runtime.invoke({"id": "rename-original", "op": "object.rename",
            "args": {"target": operation, "name": "renamed",
                     "expected_revision": runtime.inspect(operation)["body"]["metadata_revision"]}})
        assert rename["disposition"] == "accepted"
        assert runtime.inspect(operation)["revision"] != initial_revision

        # A real read-only HTTP request follows one explicitly wired execution Ref.
        selected = publish(runtime, ref_source_definition(runtime, execution_a))
        graph = runtime.inspect(root)["body"]
        command(runtime, "graph.edit", {"composition": root, "expected_revision": graph["graph_revision"],
            "edits": [{"kind": "add", "child": {"key": "selected", "settings": {}, "definition": selected}},
                      {"kind": "connect", "binding": {"source": {"child": "selected", "port": "value"},
                       "target": {"child": "comparison", "port": "execution"}, "order": 0, "read": "current"}}]})
        network = []
        REQUESTS.clear()
        selected_node = runtime.inspect(root)["body"]["children"]["selected"]
        for _ in range(1):
            network.append(api(server, "/api/evaluate", {
                "port": {"node": comparison, "port": "same_definition"}, "frame": None}))
        assert network[0]["value"] == {"kind": "json", "value": True}
        assert REQUESTS == ["/api/evaluate"]

        first_compare = submit(runtime, comparison, "run", compare_input(execution_a), "compare-original")
        assert first_compare["disposition"] == "accepted"
        assert runtime.inspect(first_compare["refs"]["execution"])["body"]["status"] == "succeeded"
        first_value = saved(runtime, first_compare, "value")
        first_same = saved(runtime, first_compare, "same_definition")
        first_result = first_value["value"]["value"]
        assert first_result["execution"] == execution_a
        assert first_result["target"] == {"node": operation, "port": "run"}
        assert first_result["captured_definition"] == definition_a
        assert first_result["current_definition"] == definition_a
        assert first_result["instance_revision"] == runtime.inspect(operation)["revision"]
        assert first_same["value"] == {"kind": "json", "value": True}
        assert first_value["sources"] == [{"kind": "definition", **definition_a},
                                           {"kind": "definition", **comparison_definition}]

        graph = runtime.inspect(root)["body"]
        adopted = runtime.invoke({"id": "adopt-B", "op": "graph.edit", "args": {
            "composition": root, "expected_revision": graph["graph_revision"],
            "edits": [{"kind": "adopt", "child": "operation", "definition": definition_b}]}})
        assert adopted["disposition"] == "accepted", adopted
        assert runtime.inspect(operation)["body"]["definition"] == definition_b
        graph = runtime.inspect(root)["body"]
        command(runtime, "graph.edit", {"composition": root, "expected_revision": graph["graph_revision"],
            "edits": [{"kind": "add", "child": {"key": "same-name", "settings": {}, "definition": definition_a}}]})
        same_name = runtime.inspect(root)["body"]["children"]["same-name"]
        duplicate_name = runtime.invoke({"id": "same-name-duplicate", "op": "object.rename",
            "args": {"target": same_name, "name": "renamed",
                     "expected_revision": runtime.inspect(same_name)["body"]["metadata_revision"]}})
        assert duplicate_name["disposition"] == "accepted"
        second_compare = submit(runtime, comparison, "run", compare_input(execution_a), "compare-replaced")
        assert second_compare["disposition"] == "accepted"
        second_value = saved(runtime, second_compare, "value")
        second_same = saved(runtime, second_compare, "same_definition")
        second_result = second_value["value"]["value"]
        assert second_result["captured_definition"] == definition_a
        assert second_result["current_definition"] == definition_b
        assert second_same["value"] == {"kind": "json", "value": False}
        network.append(api(server, "/api/evaluate", {
            "port": {"node": comparison, "port": "same_definition"}, "frame": None}))
        assert network[1]["value"] == {"kind": "json", "value": False}
        assert REQUESTS == ["/api/evaluate", "/api/evaluate"]
        assert second_result["target"]["node"] == operation
        assert second_value["sources"] == [{"kind": "definition", **definition_a},
                                            {"kind": "definition", **definition_b},
                                            {"kind": "definition", **comparison_definition}]
        assert calls.read_text(encoding="utf-8").splitlines() == ["A"]

    with serving(workspace) as reader:
        first_read = api(reader, "/api/read", {"kind": "execution_output",
            "execution": first_compare["refs"]["execution"], "port": "value"})
        assert first_read["value"]["value"]["captured_definition"] == definition_a
        assert first_read["value"]["value"]["current_definition"] == definition_a
        assert api(reader, "/api/read", {"kind": "execution_output",
            "execution": first_compare["refs"]["execution"], "port": "same_definition"})["value"] == {"kind": "json", "value": True}
        assert api(reader, "/api/read", {"kind": "execution_output",
            "execution": second_compare["refs"]["execution"], "port": "same_definition"})["value"] == {"kind": "json", "value": False}
        assert api(reader, "/api/read", {"kind": "execution_output",
            "execution": second_compare["refs"]["execution"], "port": "value"})["value"]["value"]["current_definition"] == definition_b
        original = api(reader, "/api/read", {"kind": "execution_output", "execution": execution_a, "port": "value"})
        assert original["value"]["value"] == "A"
        assert calls.read_text(encoding="utf-8").splitlines() == ["A"]


def serving(workspace):
    class ServerContext:
        def __enter__(self):
            self.server = WorkspaceServer(workspace, port=0)
            self.thread = threading.Thread(target=self.server.serve_forever)
            self.thread.start()
            return self.server

        def __exit__(self, kind, value, traceback):
            self.server.shutdown()
            self.thread.join(timeout=10)
            assert not self.thread.is_alive()
            self.server.server_close()
    return ServerContext()
