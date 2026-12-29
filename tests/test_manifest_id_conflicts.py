"""Review retained manifest rows before releasing a gated fixture operation."""

from hashlib import sha256
import json
from pathlib import Path

from plaina import capture_nodes, external_nodes, json_index, node_library
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_host import api, inspect, serving
from test_json_index import publish_code, refuses, tagged
from test_native_status_route import ReportProvider, http_paths
from test_runtime import (EMPTY_STATE, JSON, add, binding, command, definition, edit,
                          page, port, put, submit)


ROWS = [{"id": key, "payload": number} for number, key in enumerate("ABABAC")]
CONFLICTS = [{"key": "A", "positions": [0, 2, 4]}, {"key": "B", "positions": [1, 3]}]
CORRECTED = [dict(row, id=key) for row, key in zip(ROWS, "ABDEFC", strict=True)]


def test_first_seen_literal_keys_including_identical_rows():
    keys = ["z", "", "", "Z", "é", "e\u0301", "z", ""]
    rows = [{"a.b": [{"/": key}], "payload": "x" * 6000} for key in keys]
    path = ["a.b", 0, "/"]
    assert json_index.index_conflicts(rows, path) == [
        {"key": "z", "positions": [0, 6]}, {"key": "", "positions": [1, 2, 7]}]
    refuses(lambda: json_index.index_records(rows, path), "invalid_selection")
    assert json_index.index_conflicts([], path) == []
    assert json_index.index_conflicts([{"id": "same"}] * 1024, ["id"]) == [
        {"key": "same", "positions": list(range(1024))}]


def test_conflicts_require_complete_valid_records_and_observations():
    nested = None
    for level in range(16):
        nested = [nested]
    for later, code in [({}, "invalid_selection"), ({"id": 0}, "invalid_selection"),
                        (None, "invalid_command"), ({"id": "C", "unused": "\ud800"}, "invalid_utf8"),
                        ({"id": "C", "unused": nested}, "size_limit"),
                        ({"id": "C", "unused": [0] * 16384}, "size_limit"),
                        ({"id": "C", "unused": "x" * 65536}, "size_limit")]:
        refuses(lambda: json_index.index_conflicts([*ROWS, later], ["id"]), code)
    refuses(lambda: json_index.index_conflicts([ROWS[0]] * 1025, ["id"]), "size_limit")
    refuses(lambda: json_index.index_conflicts([], [0] * 33), "size_limit")
    refuses(lambda: json_index.index_conflicts([], [True]), "invalid_command")
    inputs = {"input": {"value": tagged(ROWS), "sources": []},
              "path": {"value": tagged(["id"]), "sources": [{}]}}
    refuses(lambda: json_index.execute_conflicts(None, inputs), "invalid_command")
    inputs["path"]["sources"] = [{"kind": "state", "ref": {"workspace": "w", "object": "o"},
                                  "revision": "r" * 65536}]
    refuses(lambda: json_index.execute_conflicts(None, inputs), "size_limit")


class ManifestProvider(ReportProvider):
    def describe(self, operation_id):
        return {**super().describe(operation_id), "inputs": {"rows": JSON}}


def retain(runtime, rows):
    data = json.dumps(rows).encode()
    capture = runtime.sources.retain(data)
    digest = sha256(data).hexdigest()
    return {"kind": "capture", "ref": capture, "revision": digest, "sha256": digest, "encoding": "utf-8"}


def publish(runtime, operation, original):
    root = page(runtime)

    def code(module):
        installed = Path(module.__file__).resolve()
        candidate = Path(__file__).resolve().parents[1] / "src" / "plaina" / installed.name
        assert installed != candidate and installed.read_bytes() == candidate.read_bytes()
        return publish_code(runtime, root, module)[0]

    reader = capture_nodes.capture_definition(code(capture_nodes), "text")
    capture_type = next(item["type"] for item in reader["ports"] if item["id"] == "capture")
    selection = definition(runtime, runtime.sources, '''
def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": state["value"]["value"], "sources": state["sources"]}}
''', [port("value", schema=capture_type)], state={"schema": capture_type,
        "initial": {"kind": "capture", "value": original["ref"]}})
    definitions = {
        "selection": selection,
        "text": put(runtime, reader),
        "decode": put(runtime, node_library.node_definition(code(node_library), "decode_json")),
        "check": put(runtime, json_index.conflict_definition(code(json_index))),
        "send": put(runtime, external_nodes.external_definition(code(external_nodes), operation, "reports")),
    }
    settings = {"check": {"path": tagged(["id"])}, "send": {"preconditions": tagged({})}}
    wires = [binding((source, "value"), (target, name))["binding"] for source, target, name in (
        ("selection", "text", "capture"), ("text", "decode", "input"),
        ("decode", "check", "input"), ("decode", "send", "in.rows"))]
    workflow = put(runtime, {
        "ports": [port("run", "in", action=True)], "defaults": {}, "state": EMPTY_STATE,
        "execution": {"behavior": "explicit", "effects": ["local_read", "local_commit"]},
        "implementation": {"kind": "composition", "bindings": wires, "exposed": {},
            "children": [add(name, ref, settings.get(name))["child"] for name, ref in definitions.items()],
            "actions": [{"edge": "submit", "source": {"child": "$entry", "port": "run"},
                         "target": {"child": "send", "port": "run"},
                         "gate": {"source": {"child": "check", "port": "unique"}, "equals": True}}]}})
    frame = edit(runtime, root, [add("manifest", workflow)])["refs"]["manifest"]
    return frame, runtime.inspect(frame)["body"]["children"], definitions


def preview(server, check, name, status=200):
    return api(server, "POST", "/api/evaluate", {
        "port": {"node": check, "port": name}, "frame": None}, expected=status)


def run(runtime, node, identity):
    execution = submit(runtime, node, identity)["refs"]["execution"]
    body = runtime.inspect(execution)["body"]
    assert body["status"] == "succeeded", body["error"]
    return execution


def select(runtime, node, revision, rows):
    source = retain(runtime, rows)
    command(runtime, "state.compare_set", {"instance": node, "expected_revision": revision,
            "value": {"kind": "capture", "value": source["ref"]}})
    return source


def test_review_duplicate_ids_after_correction(tmp_path, http_paths):
    workspace = tmp_path / "reports"
    provider = ManifestProvider(["succeeded"])
    operation = ExternalOperation(provider, "submit")
    with open_workspace(workspace) as runtime:
        original = retain(runtime, ROWS)
        frame, nodes, definitions = publish(runtime, operation, original)
        revision = runtime.inspect(nodes["selection"])["body"]["state_revision"]
        artifact = runtime.describe()["artifact_sha256"]
    sources = [original, {"kind": "state", "ref": nodes["selection"], "revision": revision}]
    sources.extend({"kind": "definition", **definitions[name]} for name in ("selection", "text", "decode", "check"))
    report = {"value": tagged(CONFLICTS), "sources": sources}
    with serving(workspace) as server:
        assert api(server)["artifact_sha256"] == artifact
        assert preview(server, nodes["check"], "conflicts") == report
        assert preview(server, nodes["check"], "unique") == {"value": tagged(False), "sources": sources}
        assert api(server, path="/api/telemetry")["executions"] == []
    with open_workspace(workspace, capabilities={"reports": operation}) as runtime:
        check = run(runtime, nodes["check"], "retain-review")
        blocked = run(runtime, frame, "duplicate-frame")
        assert provider.calls == []
        corrected = select(runtime, nodes["selection"], revision, CORRECTED)
    with serving(workspace) as server:
        assert preview(server, nodes["check"], "conflicts")["value"] == tagged([])
        decision = preview(server, nodes["check"], "unique")
        assert decision["value"]["value"] is True
        assert corrected in decision["sources"] and original not in decision["sources"]
        assert {row["ref"]["object"] for row in api(server, path="/api/telemetry")["executions"]} == {
            check["object"], blocked["object"]}
    assert provider.calls == []
    with open_workspace(workspace, capabilities={"reports": operation}) as runtime:
        sent = run(runtime, frame, "corrected-frame")
    [request] = provider.calls
    assert request["inputs"]["rows"] == {"value": tagged(CORRECTED), "sources": decision["sources"]}
    with serving(workspace) as server:
        retained = {"kind": "execution_output", "execution": check, "port": "conflicts"}
        assert api(server, "POST", "/api/read", retained) == report
        assert api(server, "POST", "/api/read", {**retained, "port": "unique"}) == {
            "value": tagged(False), "sources": sources}
        assert api(server, "POST", "/api/read", {"kind": "capture", "capture": original["ref"]}) == {
            "value": {"kind": "text", "value": json.dumps(ROWS)}, "sources": [original]}
        for source in sources[2:]:
            assert inspect(server, source["ref"])["revision"] == source["revision"]
        records = api(server, path="/api/telemetry")["executions"]
        assert len(records) == 4
        [child] = [row for row in records if row["parent"]]
        assert child["parent"]["execution"] == sent
        assert child["ref"]["object"] == request["invocation_id"]
    assert "/api/command" not in http_paths
    assert provider.calls == [request]


def test_bad_later_row_refuses_preview_and_frame(tmp_path):
    provider = ManifestProvider(["succeeded"])
    operation = ExternalOperation(provider, "submit")
    with open_workspace(tmp_path) as runtime:
        frame, nodes, definitions = publish(runtime, operation, retain(runtime, ROWS))
    for position, (row, code) in enumerate([({}, "invalid_selection"), ({"id": 7}, "invalid_selection"),
                                            (None, "invalid_command")]):
        with open_workspace(tmp_path, capabilities={"reports": operation}) as runtime:
            revision = runtime.inspect(nodes["selection"])["body"]["state_revision"]
            select(runtime, nodes["selection"], revision, [*ROWS, row])
            execution = submit(runtime, frame, f"refuse-{position}")["refs"]["execution"]
            body = runtime.inspect(execution)["body"]
            assert body["status"] == "failed" and body["error"]["code"] == code
        with serving(tmp_path) as server:
            assert preview(server, nodes["check"], "unique", 400)["error"]["code"] == code
        assert provider.calls == []
