"""Review a shortlisted declaration without playing the selected workflow."""

import hashlib

from plaina import placement_ports
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_catalog import assert_no_discovered_effects, persist_leaf, records, retained_module
from test_catalog_workflow_ports import (RUN, ReportProvider, publish_candidate, report_evidence,
                                         report_graph)
from test_host import api, serving
from test_placement_port_query import report_workflow, selector, wire_search
from test_runtime import EMPTY_STATE, TEXT, add, command, edit, page, port, put, saved, submit


class RegionalReport(ReportProvider):
    def describe(self, operation_id):
        description = super().describe(operation_id)
        description["inputs"]["region"] = TEXT
        return description


def review_settings(selection, candidate):
    return {"selector": selection, "candidate": {"kind": "json", "value": candidate}}


def place_review(runtime, root, selection, candidate):
    code = retained_module(runtime, root, placement_ports)
    body = placement_ports.replacement_input_gaps_definition(code)
    assert body["execution"] == {"behavior": "read", "effects": ["local_read"]}
    reader = put(runtime, body)
    node = add("review", reader, review_settings(selection, candidate))
    return edit(runtime, root, [node])["refs"]["review"], reader


def trace_requests(server):
    requests = []

    class TracedHandler(server.RequestHandlerClass):
        def log_request(self, code, size="-"):
            requests.append((self.command, self.path, code))
            super().log_request(code, size)

    server.RequestHandlerClass = TracedHandler
    return requests


def assert_quiet(path, providers):
    assert_no_discovered_effects(path)
    for provider in providers:
        assert provider.invocations == provider.inspections == provider.cancellations == []


def test_review_candidate_before_adoption(tmp_path):
    workspace = tmp_path / "workspace"
    original, regional = ReportProvider("original"), RegionalReport("regional")
    providers = (original, regional)
    operations = {provider.revision: ExternalOperation(provider, "report") for provider in providers}
    marker = tmp_path / "imported"
    with open_workspace(workspace, capabilities=operations) as runtime:
        root = page(runtime)
        source = ("from pathlib import Path\n"
                  f"Path({str(marker)!r}).touch()\n"
                  "from plaina.external_nodes import execute_invoke\n")
        file = command(runtime, "file.create", {"owner": root, "relative_path": "report.py",
            "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
        capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        code = {"source": capture, "sha256": hashlib.sha256(source.encode()).hexdigest(),
                "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute_invoke"}
        placed, replacement = [publish_candidate(runtime, code, operation, name)["definition"]
                               for name, operation in operations.items()]
        workflow = report_graph(runtime, root, placed)
        owner = edit(runtime, root, [add("build", workflow)])["refs"]["build"]
        child = runtime.inspect(owner)["body"]["children"]["provider"]
        selection = selector(runtime, owner, "provider")
        _, search, *_ = wire_search(runtime, root, selection)
        shortlist = runtime.evaluate(search)["value"]["value"]["entries"]
        candidate, = [entry["definition"] for entry in shortlist if entry["definition"] != placed]
        assert candidate == replacement
        reviewer, reader = place_review(runtime, root, selection, candidate)
        target = {"node": reviewer, "port": "value"}
        inventory = [{"port": "binding", "source": "candidate_default"},
                     {"port": "preconditions", "source": "authored_override"},
                     {"port": "in.manifest", "source": "binding"}]

        def expected(selected, owner_pin, region_source, missing):
            report = {**selected["value"], "instance": child, "definition": placed,
                      "owner_definition": owner_pin, "candidate": candidate, "missing": missing,
                      "inputs": [*inventory, {"port": "in.region", "source": region_source}]}
            return {"value": {"kind": "json", "value": report}, "sources": [
                {"kind": "definition", **pin} for pin in (owner_pin, placed, candidate, reader)]}

        previous = expected(selection, workflow, "missing", ["in.region"])
        database = runtime.workspace.database
        before = records(database)
        assert runtime.evaluate(target) == previous
        assert records(database) == before
        retained = submit(runtime, reviewer, "retain-review")
        assert saved(runtime, retained) == previous
        region = {"kind": "text", "value": "west"}
        edit(runtime, owner, [{"kind": "settings", "child": "provider", "settings": {
            "preconditions": {"kind": "json", "value": {"approved": True}}, "in.region": region}}])
        refreshed = selector(runtime, owner, "provider")
        edit(runtime, root, [{"kind": "settings", "child": "review",
                              "settings": review_settings(refreshed, candidate)}])
        current = expected(refreshed, runtime.inspect(owner)["body"]["definition"], "authored_override", [])

    assert_quiet(tmp_path, providers)
    before = records(database)
    with serving(workspace) as server:
        requests = trace_requests(server)
        old = api(server, "POST", "/api/read", {"kind": "execution_output",
                  "execution": retained["refs"]["execution"], "port": "value"})
        fresh = api(server, "POST", "/api/evaluate", {"port": target, "frame": None})
        assert old == previous and old["value"]["value"]["missing"] == ["in.region"]
        assert fresh == current and fresh["value"]["value"]["missing"] == []
    assert requests == [("POST", "/api/read", 200), ("POST", "/api/evaluate", 200)]
    assert records(database) == before
    assert_quiet(tmp_path, providers)

    with open_workspace(workspace, capabilities=operations) as runtime:
        edit(runtime, owner, [{"kind": "adopt", "child": "provider", "definition": candidate}])
        assert_quiet(tmp_path, providers)
        run = submit(runtime, owner, "build-regional-report")
        assert saved(runtime, run)["value"] == {"kind": "text", "value": "regional: inventory"}
        report_evidence(runtime, regional, run["refs"]["execution"], candidate)
        invocation, = regional.invocations
        assert set(invocation["inputs"]) == {"manifest", "region"}
        region_input = invocation["inputs"]["region"]
        assert region_input["value"] == region
        source, = region_input["sources"]
        assert source["kind"] == "capture"
        assert runtime.read({"kind": "capture", "capture": source["ref"]}) == region_input
        execution = {"workspace": owner["workspace"], "object": invocation["invocation_id"]}
        binding = runtime.inspect(execution)["body"]["inputs"]["binding"]
        assert binding["value"]["value"] == {"capability": "regional",
                                             "description": operations["regional"].describe()}
        assert saved(runtime, retained) == previous
    assert marker.exists() and original.invocations == []
    for provider in providers:
        assert provider.inspections == provider.cancellations == []


def test_stale_selector_never_reviews_new_wiring(tmp_path):
    workspace = tmp_path / "workspace"
    providers = [ReportProvider("old"), RegionalReport("new")]
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        owner, _, outgoing, candidates, wrong = report_workflow(runtime, root, tmp_path, providers)
        selection = selector(runtime, owner, "Report")
        reviewer, _ = place_review(runtime, root, selection, wrong)
        target = {"node": reviewer, "port": "value"}
        assert runtime.evaluate(target)["error"]["code"] == "invalid_selection"
        candidate = candidates[1]["definition"]
        edit(runtime, root, [{"kind": "settings", "child": "review",
                              "settings": review_settings(selection, candidate)}])
        assert runtime.evaluate(target)["value"]["value"]["missing"] == ["in.region"]
        edit(runtime, owner, [dict(edge, kind="disconnect") for edge in outgoing])
        database = runtime.workspace.database

    before = records(database)
    with serving(workspace) as server:
        requests = trace_requests(server)
        result = api(server, "POST", "/api/evaluate", {"port": target, "frame": None}, expected=409)
        assert result["error"]["code"] == "conflict"
    assert requests == [("POST", "/api/evaluate", 409)]
    assert records(database) == before
    assert_quiet(tmp_path, providers)


def test_owner_exposure_is_structural_and_outgoing_defaults_do_not_transfer(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        exposed = port("destination", "in")
        _, body = persist_leaf(runtime, root, tmp_path, declared_ports=[RUN, exposed, port("zone", "in")])
        body["defaults"] = {"zone": {"kind": "text", "value": "outgoing-only"}}
        placed = put(runtime, body)
        workflow = put(runtime, {"ports": [RUN, port("where", "in")], "defaults": {}, "state": EMPTY_STATE,
            "execution": {"behavior": "pure", "effects": []}, "implementation": {"kind": "composition",
                "children": [add("leaf", placed)["child"]], "bindings": [], "actions": [],
                "exposed": {"where": [{"source": {"child": "leaf", "port": "destination"},
                                        "read": "current", "gate": None}]}}})
        owner = edit(runtime, root, [add("workflow", workflow)])["refs"]["workflow"]
        candidate, _ = persist_leaf(runtime, root, tmp_path, "candidate", declared_ports=[
            RUN, port("zone", "in"), exposed, port("optional", "in", many=True), port("area", "in")])
        selection = selector(runtime, owner, "leaf")
        reviewer, _ = place_review(runtime, root, selection, candidate)
        target = {"node": reviewer, "port": "value"}
        report = runtime.evaluate(target)["value"]["value"]
        assert report["inputs"] == [{"port": "zone", "source": "missing"},
                                    {"port": "destination", "source": "owner_exposure"},
                                    {"port": "area", "source": "missing"}]
        assert report["missing"] == ["zone", "area"]
        stale = dict(candidate, revision="different")
        edit(runtime, root, [{"kind": "settings", "child": "review",
                              "settings": review_settings(selection, stale)}])
        assert runtime.evaluate(target)["error"]["code"] == "integrity_error"
    assert_no_discovered_effects(tmp_path)
