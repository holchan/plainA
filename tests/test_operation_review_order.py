"""Review retained scripted observations through the installed loopback host."""

from hashlib import sha256
import json

import pytest

from plaina import capture_nodes, json_projection, json_sort_keys, node_library, text
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.durable_queue import DurableQueue
from plaina.external_operations import ExternalOperation
from plaina.json_sort_keys import sort_by_priority
from plaina.runtime import open_workspace
from plaina.scheduler import DurableQueueAdapter, Scheduler
from test_external_nodes import Provider
from test_host import api, command, inspect, play, serving
from test_json_pointer import code, tagged
from test_report_empty_checks import evaluate, read_only
from test_report_pointer_path import definition_source
from test_runtime import add, binding, edit, page, put


PRIORITIES = ["unknown", "accepted", "running"]
STATUSES = {"A": "succeeded", "B": "running", "C": "unknown",
            "D": "accepted", "E": "unknown", "F": "failed"}


def test_exact_labels_literal_paths_and_detached_identity():
    rows = [{"a.b": [label]} for label in ("Z", "é", "z", "e\u0301", "", "é")]
    result = sort_by_priority(rows, ["a.b", 0], ["", "é", "z"])
    assert result == [rows[4], rows[1], rows[5], rows[2], rows[0], rows[3]]
    identity = sort_by_priority(rows, ["a.b", 0], [])
    assert identity == rows
    identity[0]["a.b"].clear()
    assert rows[0] == {"a.b": ["Z"]}
    assert sort_by_priority(["b", "a"], [], ["absent"]) == ["b", "a"]


@pytest.mark.parametrize("values,path,priorities,code_name", [
    ([], [], ["x", "x"], "invalid_command"),
    ([], [], ["x", 1], "invalid_command"),
    ([], [], "x", "invalid_command"),
    ([], [False], [], "invalid_command"),
    ([], [-1], [], "invalid_command"),
    ([], "native.status", [], "invalid_command"),
    ([], [1 << 256], [], "size_limit"),
    ([], [0] * 33, [], "size_limit"),
    ([], [], [str(index) for index in range(129)], "size_limit"),
    (["x"] * 1025, [], [], "size_limit"),
    ([{"key": "x"}, {}], ["key"], [], "invalid_selection"),
    ([{"key": "x"}, {"key": None}], ["key"], ["x"], "invalid_selection"),
    ([1, 2], [], [], "invalid_selection"),
    ([{"key": "x", "extra": "\ud800"}], ["key"], [], "invalid_utf8"),
    ([{"key": "x", "extra": [0] * 16384}], ["key"], [], "size_limit"),
])
def test_refuse_whole_review(values, path, priorities, code_name):
    with pytest.raises(ApiError) as caught:
        sort_by_priority(values, path, priorities)
    assert caught.value.error["code"] == code_name


def test_priority_and_combined_request_limits():
    labels = [str(index) for index in range(128)]
    assert sort_by_priority([], [0] * 32, labels) == []
    assert sort_by_priority(["x"] * 1024, [], labels) == ["x"] * 1024
    request = {"values": [{"key": "x", "extra": ""}], "path": ["key"], "priorities": labels}
    size = len(json.dumps(request, separators=(",", ":")).encode())
    request["values"][0]["extra"] = "x" * (65536 - size)
    assert sort_by_priority(**request) == request["values"]
    request["values"][0]["extra"] += "x"
    with pytest.raises(ApiError) as caught:
        sort_by_priority(**request)
    assert caught.value.error["code"] == "size_limit"


class ScriptedReport(Provider):
    def invoke(self, request):
        self.calls.append(request)
        job = request["invocation_id"]
        status = STATUSES[job]
        if status == "unknown":
            return None
        return {**self.observation(request, status), "handle": {"job": job}}


def capture_reports(runtime, providers):
    reports = {}
    for job, provider in providers.items():
        operation = ExternalOperation(provider, "transform")
        data = ("request-" + job).encode()
        ref = runtime.sources.retain(data)
        original = runtime.read({"kind": "capture", "capture": ref})
        request = operation.preview(job, {"text": original}, preconditions={"authorized": True})
        report = operation.invoke(request)
        assert report["request"] == request == provider.calls[0]
        assert report["request"]["inputs"]["text"]["sources"][0]["revision"] == sha256(data).hexdigest()
        assert report["native"]["invocation_id"] == job
        assert report["native"]["status"] == STATUSES[job]
        assert report["dispatch"] == ("unknown" if job in ("C", "E") else "observed")
        assert report["native"]["handle"] == (None if job in ("C", "E") else {"job": job})
        reports[job] = report
    data = json.dumps(list(reports.values())).encode()
    capture = runtime.sources.retain(data)
    digest = sha256(data).hexdigest()
    source = {"kind": "capture", "ref": capture, "revision": digest, "sha256": digest, "encoding": "utf-8"}
    return reports, source


def review_graph(runtime, capture):
    root = page(runtime)
    reader = put(runtime, capture_nodes.capture_definition(code(runtime, root, capture_nodes), "text"))
    decode = put(runtime, node_library.node_definition(code(runtime, root, node_library), "decode_json"))
    editor = put(runtime, text_definition(code(runtime, root, text)))
    body = json_sort_keys.priority_sort_definition(code(runtime, root, json_sort_keys))
    assert body["execution"] == {"behavior": "pure", "effects": []}
    sort = put(runtime, body)
    project = put(runtime, json_projection.projection_definition(code(runtime, root, json_projection)))
    refs = edit(runtime, root, [
        add("reports", reader, {"capture": tagged(capture["ref"], "capture")}),
        add("rows", decode), add("editor", editor, initial={"text": '["unknown","unknown"]'}),
        add("order", decode), add("sort", sort, {"path": tagged(["native", "status"])}),
        add("project", project, {"path": tagged(["request", "invocation_id"])}),
        binding(("reports", "value"), ("rows", "input")),
        binding(("rows", "value"), ("sort", "input")),
        binding(("editor", "value"), ("order", "input")),
        binding(("order", "value"), ("sort", "priorities")),
        binding(("sort", "value"), ("project", "input"))])["refs"]
    sources = [capture, definition_source(reader), definition_source(decode)]
    return refs, sources, editor, sort, project


def set_order(server, editor, priorities):
    prior = inspect(server, editor)["body"]["state_revision"]
    command(server, "state.compare_set", {"instance": editor, "expected_revision": prior,
                                          "value": {"text": json.dumps(priorities)}})
    revision = inspect(server, editor)["body"]["state_revision"]
    assert revision != prior
    return {"kind": "state", "ref": editor, "revision": revision}


def test_review_order_keeps_all_jobs(tmp_path):
    workspace = tmp_path / "workspace"
    providers = {job: ScriptedReport() for job in STATUSES}
    with open_workspace(workspace) as runtime:
        reports, capture = capture_reports(runtime, providers)
        refs, sources, editor, sort, project = review_graph(runtime, capture)

    with DurableQueue(tmp_path / "queue.db") as queue:
        scheduler = Scheduler(DurableQueueAdapter(queue), pytest.fail)
        for job in STATUSES:
            scheduler.admit(job, {"invocation_id": job})
        before = queue.snapshot(), scheduler.history()
        with serving(workspace) as server:
            with read_only(server, providers.values()):
                refused = evaluate(server, refs["sort"], 400)
                assert set(refused) == {"error"} and refused["error"]["code"] == "invalid_command"
            state = set_order(server, refs["editor"], PRIORITIES)
            expected = {"value": tagged([reports[job] for job in "CEDBAF"]),
                        "sources": sources + [state, definition_source(editor), definition_source(sort)]}
            with read_only(server, providers.values()):
                assert evaluate(server, refs["sort"]) == expected
                assert evaluate(server, refs["project"]) == {
                    "value": tagged(["C", "E", "D", "B", "A", "F"]),
                    "sources": expected["sources"] + [definition_source(project)]}
                assert api(server, path="/api/telemetry")["executions"] == []
            execution = play(server, refs["sort"], "retain-review")["refs"]["execution"]
            later = set_order(server, refs["editor"], ["failed"])
        with serving(workspace) as server, read_only(server, providers.values()):
            assert evaluate(server, refs["project"])["value"] == tagged(["F", "A", "B", "C", "D", "E"])
            assert later in evaluate(server, refs["sort"])["sources"]
            assert api(server, "POST", "/api/read", {
                "kind": "execution_output", "execution": execution, "port": "value"}) == expected
            retained = inspect(server, execution)["body"]
            assert retained["inputs"]["priorities"]["value"] == tagged(PRIORITIES)
            assert retained["outputs"] == {"value": expected}
            assert [row["ref"] for row in api(server, path="/api/telemetry")["executions"]] == [execution]
        assert not scheduler.started and (queue.snapshot(), scheduler.history()) == before
