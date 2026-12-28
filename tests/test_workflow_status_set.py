"""Filter retained native observations through an installed loopback host."""

from contextlib import contextmanager
from copy import deepcopy
import json

import pytest

from plaina import external_nodes, json_filter, json_projection, node_library, saved_outputs, text
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_external_nodes import Provider
from test_host import api, command, inspect, play, serving
from test_json_lookup import installed_candidate
from test_json_pointer import code, occurrences, rows, tagged
from test_report_field_presence import read, settings
from test_report_pointer_path import definition_source
from test_retain_report_file import graph_edit, preview
from test_runtime import add, binding, edit, put, saved, submit


PATH = ["native", "status"]
CHOICES = ["accepted", "running", "running", "unknown"]
JOBS = [("J1", "running"), ("J2", "succeeded"), ("J3", "accepted"), ("J4", "running")]


def test_exact_alternatives_preserve_records_not_choice_order():
    record = {"a.b": [None], "extra": []}
    values = [record, {"a.b": [False]}, record, {"a.b": [0]}]
    result = json_filter.filter_any_values(values, ["a.b", 0], [0, None, None])
    assert result == [record, record, {"a.b": [0]}]
    assert type(result[2]["a.b"][0]) is int
    result[0]["extra"].append(1)
    assert result[1]["extra"] == record["extra"] == []
    scalars = [True, 1, 1.0, -0.0, 0.0, 0, False, "1", [], {}]
    assert json.dumps(json_filter.filter_any_values(scalars, [], [False, -0.0, 1, "1"])) == (
        '[1, -0.0, false, "1"]')
    assert json_filter.filter_any_values([None] * 1024, [], [None] * 1024) == [None] * 1024
    with pytest.raises(ApiError) as missing:
        json_filter.filter_any_values([record, {}], ["a.b", 0], [None])
    assert missing.value.error["code"] == "invalid_selection"


def test_combined_limits_include_ignored_values_and_choices():
    select = json_filter.filter_any_values
    request = {"values": [""], "path": [], "choices": ["é"]}
    size = len(json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode())
    padding = "x" * (65536 - size)
    assert select([padding], [], ["é"]) == []
    nested = 0
    for _ in range(14):
        nested = [nested]
    assert select([nested], [], []) == []
    assert select([[0] * (16384 - 8)], [], []) == []
    for values, choices, error in [
        ([], "running", "invalid_command"), ([], [None, []], "invalid_command"),
        ([], [float("inf")], "invalid_command"), ([{"ignored": "\ud800"}], [], "invalid_utf8"),
        ([0] * 1025, [], "size_limit"), ([], [0] * 1025, "size_limit"),
        ([padding], ["é", 1], "size_limit"), ([[nested]], [], "size_limit"),
        ([[0] * (16384 - 8)], [0], "size_limit"),
    ]:
        with pytest.raises(ApiError) as refused:
            select(values, [], choices)
        assert refused.value.error["code"] == error


class Jobs(Provider):
    def __init__(self):
        super().__init__()
        self.description.update(inputs={}, outputs={})

    def invoke(self, request):
        self.calls.append(request)
        if len(self.calls) > len(JOBS):
            return None
        handle, status = JOBS[len(self.calls) - 1]
        return {**self.observation(request, status), "handle": handle,
                "outputs": {} if status == "succeeded" else None}


def observation(value, *sources):
    return {"value": tagged(value), "sources": list(sources)}


@contextmanager
def single_request(server, path):
    handler = server.RequestHandlerClass
    requests = []

    class Trace(handler):
        def do_POST(self):
            requests.append(self.path)
            super().do_POST()

    before = rows(server.runtime)
    server.RequestHandlerClass = Trace
    try:
        yield
    finally:
        server.RequestHandlerClass = handler
    assert requests == [path]
    assert rows(server.runtime) == before


@pytest.fixture
def workspace(tmp_path, installed_candidate):
    directory = tmp_path / "reports"
    with serving(directory) as server:
        assert api(server)["artifact_sha256"] == installed_candidate
        root = command(server, "composition.create", {"name": "Reports"})["refs"]["composition"]
    return directory, root


def run_jobs(runtime, root, operation, provider):
    producer = put(runtime, external_nodes.external_definition(
        code(runtime, root, external_nodes), operation, "jobs"))
    node = edit(runtime, root, [add("jobs", producer, {
        "preconditions": tagged({"authorized": True})})])["refs"]["jobs"]
    originals = []
    for handle, status in [*JOBS, (None, "unknown")]:
        receipt = submit(runtime, node, handle or "unacknowledged")
        execution = receipt["refs"]["execution"]
        assert runtime.inspect(execution)["body"]["status"] == "succeeded"
        result = saved(runtime, receipt, "evidence")
        payload = result["value"]["value"]
        assert payload["request"] == provider.calls[-1]
        assert payload["request"]["invocation_id"] == execution["object"]
        assert payload["native"]["handle"] == handle
        assert payload["native"]["status"] == status
        assert payload["dispatch"] == ("unknown" if handle is None else "observed")
        assert result == observation(payload, definition_source(producer))
        originals.append((execution, result))
    return originals


def wire_report(runtime, root, originals):
    library = code(runtime, root, node_library)
    definitions = {
        "reader": saved_outputs.saved_output_definition(code(runtime, root, saved_outputs), "json"),
        "collect": node_library.node_definition(library, "collect"),
        "decode": node_library.node_definition(library, "decode_json"),
        "text": text_definition(code(runtime, root, text)),
        "filter": json_filter.filter_any_definition(code(runtime, root, json_filter)),
        "project": json_projection.projection_definition(code(runtime, root, json_projection)),
    }
    refs = {name: put(runtime, body) for name, body in definitions.items()}
    edits = [add("collect", refs["collect"]), add("filter", refs["filter"]),
             add("text", refs["text"], initial={"text": json.dumps(CHOICES)}),
             add("choices", refs["decode"]), add("path", refs["decode"], {
                 "input": tagged(json.dumps(PATH), "text")}),
             add("project", refs["project"], {"path": tagged(["native", "handle"])}),
             binding(("text", "value"), ("choices", "input")),
             binding(("choices", "value"), ("filter", "choices")),
             binding(("path", "value"), ("filter", "path")),
             binding(("collect", "value"), ("filter", "input")),
             binding(("filter", "value"), ("project", "input"))]
    for index in reversed(range(4)):
        name = f"saved{index}"
        request = {"execution": originals[index][0], "port": "evidence"}
        edits.extend([add(name, refs["reader"], {"request": tagged(request)}),
                      binding((name, "value"), ("collect", "items"), index)])
    return edit(runtime, root, edits)["refs"], {name: definition_source(ref) for name, ref in refs.items()}


def test_interleaved_saved_states(workspace, monkeypatch):
    directory, root = workspace
    provider = Jobs()
    operation = ExternalOperation(provider, "transform")
    with open_workspace(directory, capabilities={"jobs": operation}) as runtime:
        originals = run_jobs(runtime, root, operation, provider)
        nodes, sources = wire_report(runtime, root, originals)
    assert len(provider.calls) == 5
    reports = [result["value"]["value"] for _, result in originals[:4]]
    selected = [reports[0], reports[2], reports[3]]
    collected = originals[0][1]["sources"] + [sources["reader"], sources["collect"]]
    state = {"kind": "state", "ref": nodes["text"], "revision": "s0"}
    choices = [state, sources["text"], sources["decode"]]
    inputs = {"input": observation(reports, *collected), "path": observation(PATH, sources["decode"]),
              "choices": observation(CHOICES, *choices)}
    expected = observation(selected, *choices, *collected, sources["filter"])
    with serving(directory) as server:
        assert preview(server, nodes["filter"]) == observation(
            selected, *collected, sources["decode"], state, sources["text"], sources["filter"])
        assert preview(server, nodes["project"])["value"] == tagged(["J1", "J3", "J4"])
        assert occurrences(server.runtime) == 5
        receipt = play(server, nodes["filter"], "keep")
        execution = receipt["refs"]["execution"]
        assert command(server, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": "s0", "value": {"text": '["succeeded"]'}})["error"] is None
        assert preview(server, nodes["filter"])["value"] == tagged([reports[1]])
        assert preview(server, nodes["project"])["value"] == tagged(["J2"])
        assert occurrences(server.runtime) == 6

    with serving(directory) as server:
        with single_request(server, "/api/read"):
            assert read(server, execution) == expected
        retained = inspect(server, execution)["body"]
        assert retained["inputs"] == inputs and retained["outputs"] == {"value": expected}
        assert preview(server, nodes["project"])["value"] == tagged(["J2"])
        for original, result in originals:
            assert read(server, original, "evidence") == result
        loaded = []
        load = server.runtime._leaf

        def track(record):
            loaded.append(record["entrypoint"])
            return load(record)

        monkeypatch.setattr(server.runtime, "_leaf", track)
        assert play(server, nodes["filter"], "keep") == receipt
        assert not loaded and occurrences(server.runtime) == 6
        unknown, result = originals[-1]
        graph_edit(server, root, [settings("saved3", request=tagged({
            "execution": unknown, "port": "evidence"}))])
        revision = inspect(server, nodes["text"])["body"]["state_revision"]
        assert revision != "s0"
        assert command(server, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": revision, "value": {"text": '["unknown"]'}})["error"] is None
        assert preview(server, nodes["filter"])["value"] == tagged([result["value"]["value"]])
        assert preview(server, nodes["project"])["value"] == tagged([None])
        assert "execute_filter_any" in loaded
        assert read(server, execution) == expected
    assert len(provider.calls) == 5 and provider.reads == provider.cancels == []


def test_empty_choices_validate_late_status(workspace):
    directory, root = workspace
    malformed = [{"native": {"status": "running"}}, {"native": {}}]
    with open_workspace(directory) as runtime:
        definition = put(runtime, json_filter.filter_any_definition(code(runtime, root, json_filter)))
        values = {"input": tagged(malformed), "path": tagged(PATH), "choices": tagged([])}
        node = edit(runtime, root, [add("filter", definition, values)])["refs"]["filter"]
    with serving(directory) as server:
        with single_request(server, "/api/evaluate"):
            assert preview(server, node, expected=400)["error"]["code"] == "invalid_selection"
        assert occurrences(server.runtime) == 0
        failed = play(server, node, "missing")["refs"]["execution"]
        failure = inspect(server, failed)["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"]["code"] == "invalid_selection"
        assert failure["inputs"] == {key: {"value": value, "sources": []} for key, value in values.items()}
        corrected = deepcopy(malformed)
        corrected[-1]["native"]["status"] = None
        graph_edit(server, root, [settings("filter", input=tagged(corrected),
                                          path=tagged(PATH), choices=tagged([]))])
        assert preview(server, node) == observation([], definition_source(definition))
        recovered = play(server, node, "corrected")["refs"]["execution"]
    with serving(directory) as server:
        assert inspect(server, failed)["body"] == failure
        assert read(server, recovered) == observation([], definition_source(definition))
        assert occurrences(server.runtime) == 2
