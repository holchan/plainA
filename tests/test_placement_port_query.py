"""Preview replacement declarations without playing the selected workflow."""

from collections import deque
import hashlib

from plaina import catalog, placement_ports
from plaina.api import encode
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_catalog import assert_no_discovered_effects, canonical_page, persist_leaf, records, retained_module
from test_catalog_workflow_ports import MANIFEST, REPORT, RUN, ReportProvider, publish_candidate
from test_host import api, serving
from test_runtime import EMPTY_STATE, JSON, add, binding, command, edit, page, port, put, saved, submit


def selector(runtime, composition, child):
    return {"kind": "json", "value": {"composition": composition, "child": child,
            "expected_revision": runtime.inspect(composition)["body"]["graph_revision"]}}


def wire_search(runtime, root, selection):
    reader = placement_ports.placement_ports_definition(retained_module(runtime, root, placement_ports))
    consumer = catalog.catalog_definition(retained_module(runtime, root, catalog))
    assert reader["execution"] == {"behavior": "read", "effects": ["local_read"]}
    request = next(item for item in consumer["ports"] if item["id"] == "request")
    assert {**request, "direction": "out"} in reader["ports"]
    derive, search = put(runtime, reader), put(runtime, consumer)
    nodes = edit(runtime, root, [add("derive", derive, {"selector": selection}), add("search", search),
                                 binding(("derive", "request"), ("search", "request"))])["refs"]
    return nodes["derive"], {"node": nodes["search"], "port": "value"}, derive, search


def report_workflow(runtime, root, path, providers):
    source = ("from pathlib import Path\n"
              f"Path({str(path / 'imported')!r}).touch()\n"
              "from plaina.external_nodes import execute_invoke\n")
    file = command(runtime, "file.create", {"owner": root, "relative_path": "report.py",
        "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    code = {"source": capture, "sha256": hashlib.sha256(source.encode()).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "execute_invoke"}
    candidates = [publish_candidate(runtime, code, ExternalOperation(provider, "report"),
                                    provider.revision) for provider in providers]
    persist_leaf(runtime, root, path, "missing_run", declared_ports=[MANIFEST, REPORT])
    wrong, _ = persist_leaf(runtime, root, path, "wrong_type",
                            declared_ports=[RUN, MANIFEST, port("out.report", schema=JSON)])
    source_node, _ = persist_leaf(runtime, root, path, "inventory", declared_ports=[port("value")])
    sink, _ = persist_leaf(runtime, root, path, "view", declared_ports=[port("input", "in")])
    owner = command(runtime, "composition.create", {"name": "Reports", "entry_action": "build"})[
        "refs"]["composition"]
    route = {"edge": "produce", "source": {"child": "$entry", "port": "build"},
             "target": {"child": "Report", "port": "run"}, "gate": None}
    outgoing = [binding(("Report", "out.report"), (target, "input"), read="result")
                for target in ("display", "archive")]
    nodes = edit(runtime, owner, [add("source", source_node), add("display", sink), add("archive", sink),
        add("Report", candidates[0]["definition"],
            {"preconditions": {"kind": "json", "value": {"approved": True}}}),
        binding(("source", "value"), ("Report", "in.manifest")),
        {"kind": "route", "route": route}, *outgoing])["refs"]
    return owner, nodes["Report"], outgoing, candidates, wrong


def test_current_wires_drive_shortlist(tmp_path):
    workspace = tmp_path / "workspace"
    providers = [ReportProvider("first"), ReportProvider("second")]
    with open_workspace(workspace) as runtime:
        assert runtime.describe()["artifact_sha256"], "Install the candidate wheel into a scratch target"
        root = page(runtime)
        owner, report, outgoing, candidates, wrong = report_workflow(runtime, root, tmp_path, providers)
        selection = selector(runtime, owner, "Report")
        reader, target, derive, search = wire_search(runtime, root, selection)
        owner_pin = runtime.inspect(owner)["body"]["definition"]
        pin = candidates[0]["definition"]
        database = runtime.workspace.database

    before = records(database)
    assert before["executions"] == []
    trace = deque(maxlen=2)
    with serving(workspace) as server:
        class TracedHandler(server.RequestHandlerClass):
            def log_request(self, code, size="-"):
                trace.append((self.command, self.path, code))
                super().log_request(code, size)

        server.RequestHandlerClass = TracedHandler
        preview = api(server, "POST", "/api/evaluate", {"port": target, "frame": None})
    assert list(trace) == [("POST", "/api/evaluate", 200)]
    assert records(database) == before
    assert_no_discovered_effects(tmp_path)
    expected = sorted(candidates, key=lambda entry: entry["definition"]["ref"]["object"])
    sources = [{"kind": "definition", **ref} for ref in (owner_pin, pin, derive)]
    assert preview["value"]["value"]["total"] == 2
    assert [entry["definition"] for entry in preview["value"]["value"]["entries"]] == sorted(
        [candidate["definition"] for candidate in candidates],
        key=lambda reference: reference["ref"]["object"])
    assert preview == {"value": {"kind": "json", "value": canonical_page(database, expected)},
                       "sources": [*sources, {"kind": "definition", **search}]}

    with open_workspace(workspace) as runtime:
        retained = submit(runtime, reader, "retain-connected-ports")
        execution = runtime.inspect(retained["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded" and execution["definition"] == derive
        assert execution["inputs"] == {"selector": {"value": selection, "sources": []}}
        request = {"kind": "json", "value": {"required_ports": [RUN, MANIFEST, REPORT]}}
        identity = {**selection["value"], "instance": report, "definition": pin,
                    "owner_definition": owner_pin}
        outputs = {"request": {"value": request, "sources": sources},
                   "placement": {"value": {"kind": "json", "value": identity}, "sources": sources}}
        assert execution["outputs"] == outputs
        original = encode(outputs)
        edit(runtime, owner, [dict(edge, kind="disconnect") for edge in outgoing])
        assert runtime.evaluate(target)["error"]["code"] == "conflict"
        corrected = selector(runtime, owner, "Report")
        edit(runtime, root, [{"kind": "settings", "child": "derive", "settings": {"selector": corrected}}])
        fresh = runtime.evaluate({"node": reader, "port": "request"})
        assert fresh["value"] == {"kind": "json", "value": {"required_ports": [RUN, MANIFEST]}}
        matches = runtime.evaluate(target)["value"]["value"]
        assert matches["total"] == 3
        assert [entry["definition"] for entry in matches["entries"]] == sorted(
            [pin, candidates[1]["definition"], wrong], key=lambda ref: ref["ref"]["object"])

    with open_workspace(workspace) as runtime:
        assert encode({key: saved(runtime, retained, key) for key in outputs}) == original
        assert runtime.evaluate({"node": reader, "port": "request"}) == fresh
    assert_no_discovered_effects(tmp_path)
    for provider in providers:
        assert provider.invocations == provider.inspections == provider.cancellations == []


def test_exposures_and_gates_use_literal_child_roles(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        required = [port("show?"), port("body"), port("start", "in", action=True),
                    port("in.data", "in"), port("allow")]
        leaf, _ = persist_leaf(runtime, root, tmp_path,
                               declared_ports=[RUN, *required, port("$succeeded"), port("spare", "in")])
        selected = "node.a/b"
        gate = {"source": {"child": selected, "port": "allow"}, "equals": "yes"}
        graph = {"kind": "composition", "children": [add(selected, leaf)["child"], add("other", leaf)["child"]],
            "bindings": [], "actions": [
                {"edge": "first", "source": {"child": "$entry", "port": "run"},
                 "target": {"child": selected, "port": "start"}, "gate": None},
                {"edge": "after", "source": {"child": selected, "port": "$succeeded"},
                 "target": {"child": "other", "port": "run"}, "gate": gate}],
            "exposed": {"in": [{"source": {"child": selected, "port": "in.data"},
                                "read": "current", "gate": None}],
                        "out": [{"source": {"child": selected, "port": "body"}, "read": "current",
                                 "gate": {"source": {"child": selected, "port": "show?"},
                                          "equals": True}}]}}
        definition = put(runtime, {"ports": [RUN, port("in", "in"), port("out")], "defaults": {},
            "state": EMPTY_STATE, "execution": {"behavior": "pure", "effects": []},
            "implementation": graph})
        owner = edit(runtime, root, [add("workflow", definition)])["refs"]["workflow"]
        reader, *_ = wire_search(runtime, root, selector(runtime, owner, selected))
        result = runtime.evaluate({"node": reader, "port": "request"})
        assert result["value"]["value"] == {"required_ports": required}
        assert_no_discovered_effects(tmp_path)


def test_invalid_placement_never_broadens_the_search(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root, owner = page(runtime), page(runtime)
        leaf, _ = persist_leaf(runtime, root, tmp_path)
        node = edit(runtime, owner, [add("idle", leaf)])["refs"]["idle"]
        idle = selector(runtime, owner, "idle")
        _, target, *_ = wire_search(runtime, root, idle)
        invalid = [({}, "invalid_selection"), ({"child": "Idle"}, "invalid_selection"),
                   ({"composition": node}, "invalid_selection"),
                   ({"composition": dict(owner, workspace="foreign")}, "missing_reference"),
                   ({"expected_revision": "stale"}, "conflict")]
        for changes, error in invalid:
            selected = {"kind": "json", "value": {**idle["value"], **changes}}
            edit(runtime, root, [{"kind": "settings", "child": "derive", "settings": {"selector": selected}}])
            before = records(runtime.workspace.database)
            assert runtime.evaluate(target)["error"]["code"] == error
            assert records(runtime.workspace.database) == before
        assert_no_discovered_effects(tmp_path)
