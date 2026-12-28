"""Find published Python definitions from a report's captured preparation."""

from contextlib import closing, contextmanager
import hashlib
import sqlite3

import pytest

from plaina import catalog, external_nodes, occurrence_source
from plaina.api import ApiError
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_catalog import canonical_page, records, retained_module
from test_catalog_workflow_ports import ReportProvider
from test_host import api, serving
from test_runtime import EMPTY_STATE, add, binding, command, edit, page, port, put, saved, submit


def tagged(value):
    return {"kind": "json", "value": value}


def preparation(code):
    return {"ports": [port("manifest")], "defaults": {}, "state": EMPTY_STATE,
            "execution": {"behavior": "pure", "effects": []},
            "implementation": {"kind": "python", "code": code}}


def capture(runtime, root, name, source):
    prefix = f"📄 {name}\n"
    whole = prefix + source + "end of selection\n"
    file = command(runtime, "file.create", {"owner": root, "relative_path": name,
        "content": whole, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    selection = {"start": len(prefix), "end": len(prefix + source)}
    ref = command(runtime, "source.capture", {"file": file, "selection": selection})["refs"]["capture"]
    code = {"source": ref, "entrypoint": "prepare_report",
            "sha256": hashlib.sha256(source.encode()).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"]}
    digest = hashlib.sha256(whole.encode()).hexdigest()
    return code, {"kind": "capture", "ref": ref, "revision": digest, "sha256": digest,
                  "encoding": "utf-8", "selection": selection}


def entry(definition):
    return {"definition": definition, "label": "prepare_report", "label_source": "python_entrypoint",
            "implementation_kind": "python", "ports": [port("manifest")], "capabilities": None,
            "execution": {"behavior": "pure", "effects": []}}


@contextmanager
def searches(workspace):
    requests = []
    with serving(workspace) as server:
        class Trace(server.RequestHandlerClass):
            def log_request(self, code, size="-"):
                requests.append((self.command, self.path, code))
                super().log_request(code, size)

        server.RequestHandlerClass = Trace
        yield server
    assert requests and all(method == "POST" and status == 200 and path in (
        "/api/evaluate", "/api/read", "/api/inspect") for method, path, status in requests), requests


def evaluate(server, node, key="value"):
    return api(server, "POST", "/api/evaluate", {"port": {"node": node, "port": key}, "frame": None})


def test_rediscover_historical_preparation_code(tmp_path):
    workspace = tmp_path / "workspace"
    marker = tmp_path / "imports"
    source = ("from pathlib import Path\n"
              f"with Path({str(marker)!r}).open('a') as log:\n    log.write('imported\\n')\n"
              "def prepare_report(context, inputs):\n"
              "    return {'manifest': {'kind': 'text', 'value': 'inventory'}}\n"
              "prepare_other = prepare_report\n")
    provider = ReportProvider("v1")
    operation = ExternalOperation(provider, "report")
    with open_workspace(workspace, capabilities={"report": operation}) as runtime:
        root = page(runtime)
        database = runtime.workspace.database
        adapter = put(runtime, external_nodes.external_definition(
            retained_module(runtime, root, external_nodes), operation, "report"))
        original, provenance = capture(runtime, root, "original.txt", source)
        copy, _ = capture(runtime, root, "copy.txt", source)
        changed, _ = capture(runtime, root, "changed.txt", source.replace("inventory", "orders"))
        assert copy["source"] != original["source"] and copy["sha256"] == original["sha256"]
        first = put(runtime, preparation(original))
        second = put(runtime, preparation(copy))
        replacement = put(runtime, preparation(changed))
        put(runtime, preparation(dict(original, entrypoint="prepare_other")))
        nodes = edit(runtime, root, [add("prepare", first),
            add("report", adapter, {"preconditions": tagged({"approved": True})}),
            binding(("prepare", "manifest"), ("report", "in.manifest"))])["refs"]
        assert not marker.exists()
        report = submit(runtime, nodes["report"], "original-report")
        assert saved(runtime, report, "out.report")["value"] == {"kind": "text", "value": "v1: inventory"}
        assert len(provider.invocations) == 1 and marker.read_text() == "imported\n"
        edit(runtime, root, [{"kind": "adopt", "child": "prepare", "definition": replacement}])
        reader = put(runtime, occurrence_source.occurrence_source_definition(
            retained_module(runtime, root, occurrence_source)))
        selection = {"execution": report["refs"]["execution"], "node": nodes["prepare"]}
        history = edit(runtime, root, [add("history", reader, {"request": tagged(selection)})])["refs"]["history"]
        query = put(runtime, catalog.catalog_definition(retained_module(runtime, root, catalog), allow_code=True))

    with searches(workspace) as server:
        current = api(server, "POST", "/api/inspect", nodes["prepare"])
        assert current["body"]["definition"] == replacement
        identity = evaluate(server, history, "identity")["value"]["value"]
        assert identity["definition"] == first and identity["code"] == original
        observed = evaluate(server, history, "text")
        assert observed["value"] == {"kind": "text", "value": source}
        assert observed["sources"][0] == provenance
        assert provenance["sha256"] != identity["code"]["sha256"] == hashlib.sha256(source.encode()).hexdigest()
        assert identity["code"]["artifact_sha256"] == server.runtime.describe()["artifact_sha256"]

    filters = {"code": identity["code"], "required_ports": [port("manifest")], "limit": 1}
    with open_workspace(workspace) as runtime:
        pages = edit(runtime, root, [add(str(offset), query, {
            "request": tagged(dict(filters, offset=offset))}) for offset in (0, 1)])["refs"]
        lookup = catalog.DefinitionCatalog(runtime.workspace).query
        assert lookup(**filters, direction="in")["total"] == 0
        assert lookup(code=original, required_ports=[port("other")])["total"] == 0
        assert lookup(code=dict(original, source=runtime.workspace.ref("not-opened")))["total"] == 2
        for unmatched in (dict(original, sha256=provenance["sha256"]),
                          dict(original, entrypoint="Prepare_Report"),
                          dict(original, artifact_sha256="0" * 64)):
            assert lookup(code=unmatched) == canonical_page(database, [])

    matches = sorted([first, second], key=lambda item: item["ref"]["object"])
    sources = [{"kind": "definition", **query}]
    before = records(database)
    with searches(workspace) as server:
        for offset, definition in enumerate(matches):
            expected = canonical_page(database, [entry(definition)], total=2, offset=offset)
            assert evaluate(server, pages[str(offset)]) == {"value": tagged(expected), "sources": sources}
    assert records(database) == before

    with open_workspace(workspace, capabilities={"report": operation}) as runtime:
        retained = submit(runtime, pages["0"], "keep-page")["refs"]["execution"]
        with closing(sqlite3.connect(database)) as connection:
            running, = connection.execute(
                "SELECT seq FROM events WHERE object_id=? ORDER BY seq DESC LIMIT 1 OFFSET 1",
                (retained["object"],)).fetchone()
        page_at_run = {"entries": [entry(matches[0])], "total": 2, "offset": 0,
                       "cursor": f"{retained['workspace']}:{running}"}
        third = put(runtime, preparation(original))
        assert third["revision"] == first["revision"] and third["ref"] != first["ref"]
        matches.append(third)
        matches.sort(key=lambda item: item["ref"]["object"])
        assert catalog.DefinitionCatalog(runtime.workspace).query(code=original) == canonical_page(
            database, [entry(item) for item in matches])

    before = records(database)
    with searches(workspace) as server:
        fresh = canonical_page(database, [entry(matches[0])], total=3)
        assert evaluate(server, pages["0"]) == {"value": tagged(fresh), "sources": sources}
        stored = api(server, "POST", "/api/inspect", retained)["body"]
        assert stored["definition"] == query and stored["status"] == "succeeded"
        assert stored["inputs"] == {"request": {"value": tagged(dict(filters, offset=0)), "sources": []}}
        readback = api(server, "POST", "/api/read", {
            "kind": "execution_output", "execution": retained, "port": "value"})
        assert readback == stored["outputs"]["value"] == {"value": tagged(page_at_run), "sources": sources}
    assert records(database) == before
    assert marker.read_text() == "imported\n" and len(provider.invocations) == 1
    assert provider.inspections == provider.cancellations == []


def test_code_validation_precedes_scan_and_requires_opt_in(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        module = retained_module(runtime, root, catalog)
        default = catalog.catalog_definition(module)
        enabled = catalog.catalog_definition(module, allow_code=True)
        code = enabled["implementation"]["code"]
        default_ref = put(runtime, default)
        enabled_ref = put(runtime, enabled)
        node = edit(runtime, root, [add("query", default_ref, {"request": tagged({"code": code})})])["refs"]["query"]
        target = {"node": node, "port": "value"}
        assert runtime.evaluate(target)["error"]["code"] == "invalid_result"
        edit(runtime, root, [{"kind": "adopt", "child": "query", "definition": enabled_ref}])
        assert runtime.evaluate(target)["value"]["value"]["total"] == 2
        assert runtime.inspect(default_ref["ref"])["body"] == default
        query = catalog.DefinitionCatalog(runtime.workspace).query

    for invalid in (None, {}, dict(code, extra=True), dict(code, source=dict(code["source"], object="")),
                    dict(code, sha256="A" * 64), dict(code, artifact_sha256="x" * 64),
                    dict(code, sha256=code["sha256"] + "\n"), dict(code, artifact_sha256="0" * 63)):
        with pytest.raises(ApiError) as direct:
            query(code=invalid)
        with pytest.raises(ApiError) as node_error:
            catalog.execute_query(None, {"request": {"value": tagged({"code": invalid}), "sources": []}})
        assert direct.value.error["code"] == node_error.value.error["code"] == "invalid_selection"
    with pytest.raises(ApiError) as foreign:
        query(code=dict(code, source=dict(code["source"], workspace="elsewhere")))
    assert foreign.value.error["code"] == "missing_reference"
    with pytest.raises(ApiError) as closed:
        query(code=code)
    assert closed.value.error["code"] == "interrupted"
