from contextlib import contextmanager
from copy import deepcopy
import json

import pytest

from plaina import external_nodes, json_explode, json_projection, node_library, saved_outputs, text
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_external_nodes import Provider
from test_host import api, command, inspect, play, serving
from test_json_pointer import change_text, code, rows, tagged
from test_report_pointer_path import captured_text, definition_source, text_observation
from test_runtime import add, binding, edit, page, put, saved, submit


def test_retained_empty_rows_distinguish_empty_from_literal_null():
    reports = [{"job": "A", "checks": []},
               {"job": "B", "checks": [None, "retain"]}]
    before = deepcopy(reports)
    rows = json_explode.explode_records_retaining_empty(reports, ["checks"])
    assert [(row["record_index"], row["item_index"], row["has_item"]) for row in rows] == [
        (0, None, False), (1, 0, True), (1, 1, True)]
    assert [row["record"]["job"] for row in rows] == ["A", "B", "B"]
    assert [row["item"] for row in rows] == [None, None, "retain"]
    rows[0]["record"]["checks"].append("new")
    rows[1]["record"]["checks"].clear()
    assert rows[2]["record"] == before[1]
    assert reports == before
    assert json_explode.explode_records(reports, ["checks"]) == [
        {"record": reports[1], "record_index": 1, "item_index": 0, "item": None},
        {"record": reports[1], "record_index": 1, "item_index": 1, "item": "retain"}]


def test_retained_empty_selection_preflights_all_records_and_row_limit():
    with pytest.raises(ApiError) as rejected:
        json_explode.explode_records_retaining_empty(
            [{"checks": []}, {"checks": None}], ["checks"])
    assert rejected.value.error["code"] == "invalid_selection"
    assert len(json_explode.explode_records_retaining_empty(
        [{"checks": []}] * 500, ["checks"])) == 500
    for records in ([{"checks": []}] * 1024, [{"checks": []}] * 1023 + [{"checks": [1, 2]}]):
        with pytest.raises(ApiError) as rejected:
            json_explode.explode_records_retaining_empty(records, ["checks"])
        assert rejected.value.error["code"] == "size_limit"


def test_placeholder_complete_tagged_limits():
    record = {"checks": [], "extra": "\u00e9\n"}
    expected = [{"record": record, "record_index": 0, "item_index": None,
                 "item": None, "has_item": False}]
    size = len(json.dumps(tagged(expected), ensure_ascii=False, separators=(",", ":")).encode())
    record["extra"] += "x" * (65536 - size)
    exact = record["extra"]
    nested = 0
    for _ in range(12):
        nested = [nested]
    for fits, exceeds in ((exact, exact + "x"), (nested, [nested]),
                          ([0] * (16384 - 20), [0] * (16384 - 19))):
        record["extra"] = fits
        assert json_explode.explode_records_retaining_empty([record], ["checks"]) == expected
        record["extra"] = exceeds
        with pytest.raises(ApiError) as rejected:
            json_explode.explode_records_retaining_empty([record], ["checks"])
        assert rejected.value.error["code"] == "size_limit"


def test_retained_empty_declaration_is_separate_and_pure():
    code = {"source": {"kind": "capture", "ref": {"kind": "capture", "id": "c"}},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    inner = json_explode.explode_definition(code)
    retained = json_explode.explode_retained_definition(code)
    assert inner["implementation"]["code"]["entrypoint"] == "execute_explode"
    assert retained["implementation"]["code"]["entrypoint"] == "execute_explode_retained"
    assert retained["execution"] == inner["execution"] == {"behavior": "pure", "effects": []}
    assert retained["ports"] == inner["ports"]


class Fixture(Provider):
    def __init__(self, report):
        super().__init__("fixture." + report["job"])
        self.report = deepcopy(report)
        self.description["outputs"] = {"report": node_library.node_definition({}, "select")["ports"][0]["type"]}

    def invoke(self, request):
        self.calls.append(request)
        return {**self.observation(request, "succeeded"),
                "outputs": {"report": {"value": tagged(self.report), "sources": []}}}


def save_reports(runtime, root, operations, reports, text_def):
    external = code(runtime, root, external_nodes)
    originals = []
    for report in reports:
        job = report["job"]
        producer = put(runtime, external_nodes.external_definition(external, operations[job], job))
        refs = edit(runtime, root, [
            add("job" + job, text_def, initial={"text": job}),
            add(job, producer, {"preconditions": tagged({"authorized": True})}),
            binding(("job" + job, "value"), (job, "in.text"))])["refs"]
        receipt = submit(runtime, refs[job], "save-" + job)
        execution = receipt["refs"]["execution"]
        body = runtime.inspect(execution)["body"]
        assert body["status"] == "succeeded" and body["definition"] == producer
        source = text_observation(refs["job" + job], text_def, "s0", job)
        consumed = captured_text(runtime, source, body["inputs"]["in.text"])
        expected = {"value": tagged(report), "sources": consumed["sources"] + [definition_source(producer)]}
        assert saved(runtime, receipt, "out.report") == expected
        originals.append(({"execution": execution, "port": "out.report"}, expected))
        change_text(runtime, refs["job" + job], "edited")
    return originals


def wire_comparison(runtime, root, text_def, originals):
    library = code(runtime, root, node_library)
    explode = code(runtime, root, json_explode)
    reader = put(runtime, saved_outputs.saved_output_definition(code(runtime, root, saved_outputs), "json"))
    collect = put(runtime, node_library.node_definition(library, "collect"))
    decode = put(runtime, node_library.node_definition(library, "decode_json"))
    inner = put(runtime, json_explode.explode_definition(explode))
    retained = put(runtime, json_explode.explode_retained_definition(explode))
    project = put(runtime, json_projection.projection_definition(code(runtime, root, json_projection)))
    refs = edit(runtime, root, [
        add("first", reader, {"request": tagged(originals[0][0])}),
        add("second", reader, {"request": tagged(originals[1][0])}),
        add("collect", collect), add("inner", inner), add("retained", retained),
        add("selection", text_def, initial={"text": '["checks"]'}), add("path", decode),
        add("project", project, {"path": tagged(["record", "job"])}),
        binding(("second", "value"), ("collect", "items"), 20),
        binding(("first", "value"), ("collect", "items"), 10),
        binding(("selection", "value"), ("path", "input")),
        binding(("collect", "value"), ("inner", "input")),
        binding(("collect", "value"), ("retained", "input")),
        binding(("path", "value"), ("inner", "path")),
        binding(("path", "value"), ("retained", "path")),
        binding(("retained", "value"), ("project", "input"))])["refs"]
    first, second = (observation["sources"] for _, observation in originals)
    shared = definition_source(text_def)
    sources = first + [definition_source(reader)] + [source for source in second if source != shared]
    return refs, sources + [definition_source(collect)], decode, retained


@contextmanager
def read_only(server, providers):
    posts = []
    handler = server.RequestHandlerClass

    class Trace(handler):
        def do_POST(self):
            posts.append(self.path)
            super().do_POST()

    before = rows(server.runtime)
    server.RequestHandlerClass = Trace
    try:
        yield
    finally:
        server.RequestHandlerClass = handler
    assert posts and "/api/command" not in posts
    assert rows(server.runtime) == before
    for provider in providers:
        assert (len(provider.calls), len(provider.reads), len(provider.cancels)) == (1, 0, 0)


def evaluate(server, node, status=200):
    return api(server, "POST", "/api/evaluate", {"port": {"node": node, "port": "value"}, "frame": None}, status)


def select(server, node, field):
    prior = inspect(server, node)["body"]["state_revision"]
    command(server, "state.compare_set", {"instance": node, "expected_revision": prior,
                                          "value": {"text": json.dumps([field])}})
    revision = inspect(server, node)["body"]["state_revision"]
    assert revision != prior
    return revision


def test_empty_checks_survive_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    reports = [{"job": "A", "checks": [], "absent": [1], "wrong": [2]},
               {"job": "B", "checks": [None, "retain"], "wrong": None}]
    providers = [Fixture(report) for report in reports]
    operations = {provider.report["job"]: ExternalOperation(provider, "transform") for provider in providers}
    expected = [
        {"record": reports[0], "record_index": 0, "item_index": None, "has_item": False, "item": None},
        {"record": reports[1], "record_index": 1, "item_index": 0, "has_item": True, "item": None},
        {"record": reports[1], "record_index": 1, "item_index": 1, "has_item": True, "item": "retain"}]
    with open_workspace(workspace, capabilities=operations) as runtime:
        root = page(runtime)
        text_def = put(runtime, text_definition(code(runtime, root, text)))
        originals = save_reports(runtime, root, operations, reports, text_def)
        refs, sources, decode, retained = wire_comparison(runtime, root, text_def, originals)
        assert runtime.evaluate({"node": refs["retained"], "port": "value"})["value"] == tagged(expected)

    history = []
    with serving(workspace) as server:
        revision = "s0"
        for identity in ("initial", "corrected"):
            path = [{"kind": "state", "ref": refs["selection"], "revision": revision},
                    definition_source(text_def), definition_source(decode)]
            observation = {"value": tagged(expected), "sources": sources + [
                path[0], definition_source(decode), definition_source(retained)]}
            with read_only(server, providers):
                assert evaluate(server, refs["retained"]) == observation
                assert evaluate(server, refs["project"])["value"] == tagged(["A", "B", "B"])
                assert evaluate(server, refs["inner"])["value"] == tagged([
                    {key: value for key, value in row.items() if key != "has_item"} for row in expected[1:]])
            execution = play(server, refs["retained"], identity)["refs"]["execution"]
            inputs = {"input": {"value": tagged(reports), "sources": sources},
                      "path": {"value": tagged(["checks"]), "sources": path}}
            history.append(({"execution": execution, "port": "value"}, inputs, observation))
            if identity == "initial":
                for field in ("absent", "wrong"):
                    select(server, refs["selection"], field)
                    with read_only(server, providers):
                        failure = evaluate(server, refs["retained"], 400)
                        assert set(failure) == {"error"} and failure["error"]["code"] == "invalid_selection"
                revision = select(server, refs["selection"], "checks")
        assert history[0][0] != history[1][0] and revision != "s0"
        current = select(server, refs["selection"], "absent")

    with serving(workspace) as server, read_only(server, providers):
        assert inspect(server, refs["selection"])["body"]["state_revision"] == current
        assert evaluate(server, refs["retained"], 400)["error"]["code"] == "invalid_selection"
        for request, original in originals:
            assert api(server, "POST", "/api/read", {"kind": "execution_output", **request}) == original
        for request, inputs, observation in history:
            body = inspect(server, request["execution"])["body"]
            assert body["status"] == "succeeded" and body["definition"] == retained
            assert body["inputs"] == inputs and body["outputs"] == {"value": observation}
            assert api(server, "POST", "/api/read", {"kind": "execution_output", **request}) == observation
