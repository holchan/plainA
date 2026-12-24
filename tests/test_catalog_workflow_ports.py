"""Search retained declarations, then deliberately replace a wired report node."""

from collections import deque
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import sqlite3

import pytest

from plaina import catalog, external_nodes, text
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_catalog import canonical_page, persist_leaf, records, retained_module
from test_host import request, serving
from test_runtime import (EMPTY_STATE, JSON, TEXT, add, binding, command, edit, page,
                          port, put, saved, submit)


RUN = port("run", "in", action=True)
MANIFEST = port("in.manifest", "in")
REPORT = port("out.report")
REQUIRED = [RUN, MANIFEST, REPORT]


class ReportProvider:
    def __init__(self, revision):
        self.revision = revision
        self.invocations = []
        self.inspections = []
        self.cancellations = []

    def describe(self, operation_id):
        return {"provider_id": "fixture", "operation_id": operation_id, "revision": self.revision,
                "inputs": {"manifest": TEXT}, "outputs": {"report": TEXT},
                "preconditions": {"const": {"approved": True}},
                "execution": {"behavior": "explicit", "effects": ["local_commit"]},
                "capabilities": {"inspect": True, "cancel": True}}

    def invoke(self, request):
        self.invocations.append(deepcopy(request))
        manifest = request["inputs"]["manifest"]["value"]["value"]
        report = {"kind": "text", "value": f"{self.revision}: {manifest}"}
        return {"provider_id": "fixture", "operation_id": "report",
                "invocation_id": request["invocation_id"], "revision": self.revision,
                "handle": None, "status": "succeeded", "error": None,
                "outputs": {"report": {"value": report, "sources": []}}}

    def inspect(self, request):
        self.inspections.append(request)

    def cancel(self, request):
        self.cancellations.append(request)


def publish_candidate(runtime, code, operation, name):
    body = external_nodes.external_definition(code, operation, name)
    definition = put(runtime, body)
    return {"definition": definition, "label": "execute_invoke", "label_source": "python_entrypoint",
            "implementation_kind": "python", "ports": body["ports"], "execution": body["execution"],
            "capabilities": None}


def report_graph(runtime, root, candidate):
    source = put(runtime, text_definition(retained_module(runtime, root, text)))
    return put(runtime, {
        "ports": [RUN, port("value")], "defaults": {}, "state": EMPTY_STATE,
        "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "composition", "children": [
            add("source", source, initial={"text": "inventory"})["child"],
            add("provider", candidate, {"preconditions": {"kind": "json", "value": {
                "approved": True}}})["child"]],
            "bindings": [binding(("source", "value"), ("provider", "in.manifest"))["binding"]],
            "actions": [{"edge": "build", "source": {"child": "$entry", "port": "run"},
                         "target": {"child": "provider", "port": "run"}, "gate": None}],
            "exposed": {"value": [{"source": {"child": "provider", "port": "out.report"},
                                   "read": "result", "gate": None}]}}})


def evaluate_once(workspace, target, expected):
    trace = deque(maxlen=2)
    with serving(workspace) as server:
        class TracedHandler(server.RequestHandlerClass):
            def log_request(self, code, size="-"):
                trace.append((self.command, self.path, code))
                super().log_request(code, size)

        server.RequestHandlerClass = TracedHandler
        status, _, body = request(server, "POST", "/api/evaluate", {"port": target, "frame": None})
        assert status == 200, body
        assert b'"out.report"' in body and b'"total":1' in body
        assert json.loads(body) == expected
    assert list(trace) == [("POST", "/api/evaluate", 200)]


def report_evidence(runtime, provider, parent, definition):
    invocation, = provider.invocations
    execution = {"workspace": parent["workspace"], "object": invocation["invocation_id"]}
    occurrence = runtime.inspect(execution)["body"]
    assert occurrence["definition"] == definition
    assert occurrence["parent"]["execution"] == parent
    assert invocation["expected_revision"] == provider.revision
    assert invocation["inputs"]["manifest"]["value"] == {"kind": "text", "value": "inventory"}
    read = {"kind": "execution_output", "execution": execution, "port": "evidence"}
    observation = runtime.read(read)
    assert occurrence["outputs"]["evidence"] == observation
    evidence = observation["value"]["value"]
    assert evidence["request"] == invocation and evidence["dispatch"] == "observed"
    assert evidence["native"]["status"] == "succeeded"
    assert evidence["native"]["revision"] == provider.revision
    return read, observation


def test_find_one_replacement_for_all_wires(tmp_path):
    workspace = tmp_path / "workspace"
    first, second = ReportProvider("v1"), ReportProvider("v2")
    operations = {provider.revision: ExternalOperation(provider, "report")
                  for provider in (first, second)}
    marker = tmp_path / "initialized"
    with open_workspace(workspace, capabilities=operations) as runtime:
        root = page(runtime)
        query = put(runtime, catalog.catalog_definition(retained_module(runtime, root, catalog)))
        source = ("from pathlib import Path\n"
                  f"Path({str(marker)!r}).touch()\n"
                  "from plaina.external_nodes import execute_invoke\n")
        file = command(runtime, "file.create", {"owner": root, "relative_path": "report.py",
            "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
        capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        assert runtime.read({"kind": "capture", "capture": capture})["value"]["value"] == source
        code = {"source": capture, "sha256": hashlib.sha256(source.encode()).hexdigest(),
                "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute_invoke"}
        original = publish_candidate(runtime, code, operations["v1"], "v1")
        for name, ports in [("no_action", [MANIFEST, REPORT]),
                            ("wrong_result", [RUN, MANIFEST, port("out.report", schema=JSON)]),
                            ("input_only", [MANIFEST])]:
            persist_leaf(runtime, root, tmp_path, name, behavior="explicit", effects=["local_commit"],
                         declared_ports=ports)
        graph = report_graph(runtime, root, original["definition"])
        selection = {"kind": "json", "value": {"required_ports": REQUIRED}}
        nodes = edit(runtime, root, [add("search", query, {"request": selection}),
                                     add("build", graph)])["refs"]
        target = {"node": nodes["search"], "port": "value"}
        database = runtime.workspace.database

    before = records(database)
    assert before["executions"] == []
    expected = {"value": {"kind": "json", "value": canonical_page(database, [original])},
                "sources": [{"kind": "definition", **query}]}
    evaluate_once(workspace, target, expected)
    assert records(database) == before
    assert not marker.exists() and not (tmp_path / "imported").exists()
    assert not (tmp_path / "executed").exists()
    for provider in (first, second):
        assert provider.invocations == provider.inspections == provider.cancellations == []

    with open_workspace(workspace, capabilities=operations) as runtime:
        receipt = submit(runtime, nodes["search"], "keep-shortlist")
        execution = receipt["refs"]["execution"]
        stored = runtime.inspect(execution)["body"]
        assert stored["definition"] == query and stored["status"] == "succeeded"
        assert stored["inputs"] == {"request": {"value": selection, "sources": []}}
        retained = deepcopy(expected)
        with closing(sqlite3.connect(database)) as connection:
            running, = connection.execute(
                "SELECT seq FROM events WHERE object_id=? ORDER BY seq DESC LIMIT 1 OFFSET 1",
                (execution["object"],)).fetchone()
        retained["value"]["value"]["cursor"] = f"{execution['workspace']}:{running}"
        assert stored["outputs"] == {"value": retained}
        assert saved(runtime, receipt) == retained
        assert not marker.exists() and not (tmp_path / "imported").exists()
        assert first.invocations == second.invocations == []

        build = nodes["build"]
        old = submit(runtime, build, "old-report")
        prior = saved(runtime, old)
        assert prior["value"] == {"kind": "text", "value": "v1: inventory"}
        assert marker.exists() and len(first.invocations) == 1
        old_read, old_evidence = report_evidence(runtime, first, old["refs"]["execution"],
                                                 original["definition"])
        replacement = publish_candidate(runtime, retained_module(runtime, root, external_nodes),
                                        operations["v2"], "v2")
        entries = sorted([original, replacement], key=lambda entry: entry["definition"]["ref"]["object"])
        fresh = runtime.evaluate(target)["value"]["value"]
        assert fresh == canonical_page(database, entries)
        assert saved(runtime, receipt) == retained
        chosen, = [entry["definition"] for entry in fresh["entries"] if entry != original]
        assert chosen == replacement["definition"]
        assert chosen["revision"] != original["definition"]["revision"]
        previous = runtime.inspect(build)["body"]
        child = previous["children"]["provider"]
        edit(runtime, build, [{"kind": "adopt", "child": "provider", "definition": chosen}])
        current = runtime.inspect(build)["body"]
        assert current["children"] == previous["children"]
        for field in ("bindings", "actions", "exposed"):
            assert current["graph"][field] == previous["graph"][field]
        assert runtime.inspect(child)["body"]["definition"] == chosen
        assert len(first.invocations) == 1 and second.invocations == []
        new = submit(runtime, build, "new-report")
        assert saved(runtime, new)["value"] == {"kind": "text", "value": "v2: inventory"}
        new_read, new_evidence = report_evidence(runtime, second, new["refs"]["execution"], chosen)

    with open_workspace(workspace) as runtime:
        assert saved(runtime, receipt) == retained
        assert saved(runtime, old) == prior
        assert runtime.read(old_read) == old_evidence
        assert runtime.read(new_read) == new_evidence
        assert runtime.inspect(original["definition"]["ref"])["revision"] == original["definition"]["revision"]
    for provider in (first, second):
        assert len(provider.invocations) == 1
        assert provider.inspections == provider.cancellations == []


def test_intersect_exact_shapes_and_single_port_filters_before_paging(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        query = catalog.DefinitionCatalog(runtime.workspace).query
        tags = port("tags", "in", many=True)
        result = port("out.report", schema={"type": "object", "properties": {"ok": {"const": True}}})
        number = port("out.report", schema={"type": "object", "properties": {"ok": {"const": 1}}})
        matches = []
        for name, output, extra in [("first", result, tags), ("second", result, tags),
                                    ("numeric", number, tags), ("single", result, port("tags", "in"))]:
            definition, _ = persist_leaf(runtime, root, tmp_path, name,
                                          declared_ports=[RUN, MANIFEST, output, extra])
            if name in ("first", "second"):
                matches.append(definition)
        matches.sort(key=lambda definition: definition["ref"]["object"])
        required = [port("out.report", schema={"properties": {"ok": {"const": True}}, "type": "object"}),
                    MANIFEST, RUN]
        assert query(required_ports=required)["total"] == 3
        selection = {"required_ports": required, "port_id": "tags", "cardinality": "many",
                     "direction": "in", "text": "REPORT", "behavior": "pure", "limit": 1}
        for offset in (0, 1, 2):
            result_page = query(offset=offset, **selection)
            assert result_page["total"] == 2 and result_page["offset"] == offset
            assert [entry["definition"] for entry in result_page["entries"]] == matches[offset:offset + 1]
        assert query(**selection, effect="local_commit")["total"] == 0
        assert query(required_ports=[dict(MANIFEST, cardinality="many")])["total"] == 0
        assert query(required_ports=[port(str(index)) for index in range(32)])["total"] == 0


def test_invalid_criteria_fail_before_access_and_leave_saved_graph_unchanged(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        query = put(runtime, catalog.catalog_definition(retained_module(runtime, root, catalog)))
        invalid = [(None, "invalid_selection"), ([], "invalid_selection"),
                   ([port(str(index)) for index in range(33)], "invalid_selection"),
                   ([RUN, {"id": "private"}], "invalid_selection"),
                   ([RUN, dict(REPORT, extra=True)], "invalid_selection"),
                   ([RUN, RUN], "invalid_selection"),
                   ([RUN, dict(RUN, direction="out")], "invalid_selection"),
                   ([RUN, dict(REPORT, type={"unknown": "private"})], "unsupported_schema")]
        edits = []
        for index, (criteria, code) in enumerate(invalid):
            value = {"kind": "json", "value": {"required_ports": criteria}}
            with pytest.raises(ApiError) as direct:
                catalog.DefinitionCatalog(None).query(required_ports=criteria)
            with pytest.raises(ApiError) as node:
                catalog.execute_query(None, {"request": {"value": value, "sources": []}})
            assert direct.value.error["code"] == node.value.error["code"] == code
            edits.append(add(str(index), query, {"request": value}))
        nodes = edit(runtime, root, edits)["refs"]
        before = records(runtime.workspace.database)
        for index, (_, code) in enumerate(invalid):
            failure = runtime.evaluate({"node": nodes[str(index)], "port": "value"})
            assert failure["error"]["code"] == code
            assert "private" not in str(failure)
        assert records(runtime.workspace.database) == before


def test_older_request_contract_requires_explicit_adoption(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        code = retained_module(runtime, root, catalog)
        legacy = catalog.catalog_definition(code)
        del legacy["ports"][1]["type"]["properties"]["value"]["properties"]["required_ports"]
        old = put(runtime, legacy)
        current = put(runtime, catalog.catalog_definition(code))
        node = edit(runtime, root, [add("query", old, {"request": {"kind": "json", "value": {}}})])["refs"]["query"]
        target = {"node": node, "port": "value"}
        assert runtime.evaluate(target)["value"]["value"] == catalog.DefinitionCatalog(runtime.workspace).query()
        settings = {"request": {"kind": "json", "value": {"required_ports": [MANIFEST]}}}
        edit(runtime, root, [{"kind": "settings", "child": "query", "settings": settings}])
        assert runtime.evaluate(target)["error"]["code"] == "invalid_result"
        edit(runtime, root, [{"kind": "adopt", "child": "query", "definition": current}])
        assert runtime.evaluate(target)["value"]["value"]["total"] == 0
        assert runtime.inspect(old["ref"])["body"] == legacy
