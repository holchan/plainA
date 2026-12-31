"""Choose between retained jobs through installed leaves, loopback HTTP and SQLite."""

from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from plaina import external_nodes, json_choice, node_library, saved_outputs, text
from plaina.api import ApiError, validate_schema
from plaina.definitions import ports, text_definition
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.run_history import RunHistory
from plaina.runtime import open_workspace
from test_external_nodes import Provider, json_value
from test_host import api, command, inspect
from test_runtime import binding
from test_saved_output_schema_wire import installed_code, recorded_host
from test_saved_outputs import WorkspaceGraph, port, read, selection


CHECK_RECORD = b'''from plaina.api import ApiError
from plaina.external_operations import ExternalOperation

def execute(context, inputs):
    description = inputs["description"]["value"]["value"]
    class RecordedDescription:
        def describe(self, operation_id):
            return description
        def invoke(self, request):
            raise ApiError("unsupported_operation", "Record validation cannot dispatch")
        inspect = cancel = invoke
    operation = ExternalOperation(RecordedDescription(), description["operation_id"])
    record = inputs["prior"]["value"]["value"]
    operation.as_observation(record)
    if record["native"]["handle"] is None:
        raise ApiError("missing_reference", "Retained job needs a native handle")
    return {"value": inputs["prior"]}
'''


def test_choice_pins_independent_complete_types_only_on_data_ports():
    legacy = json_choice.choice_definition({})
    schema = deepcopy(ports(legacy)["value"]["type"])
    schema["$defs"] = {"item": {"type": "integer"}}
    schema["properties"]["value"] = {"$ref": "#/$defs/item"}
    expected = deepcopy(legacy)
    for name in ("when_true", "when_false", "value"):
        ports(expected)[name]["type"] = deepcopy(schema)
    body = json_choice.choice_definition({}, value_schema=schema)
    schema["$defs"].clear()
    assert body == expected
    ports(body)["when_true"]["type"]["$defs"].clear()
    for name in ("when_false", "value"):
        assert ports(body)[name] == ports(expected)[name]


def test_refuse_incomplete_wrong_tag_and_unsupported_schemas():
    envelope = ports(json_choice.choice_definition({}))["value"]["type"]
    for schema in (True, {}, {**envelope, "required": ["value"]},
                   {**envelope, "additionalProperties": True},
                   {**envelope, "properties": {"kind": {"const": "text"}, "value": {}}},
                   {**envelope, "properties": {**envelope["properties"], "extra": {}}},
                   {**envelope, "properties": {"kind": True, "value": {}}}):
        with pytest.raises(ApiError) as failure:
            json_choice.choice_definition({}, value_schema=schema)
        assert failure.value.error["code"] == "invalid_declaration"
    for schema in (None, {**envelope, "$ref": "#/$defs/missing"}, {**envelope, "unknown": True}):
        with pytest.raises(ApiError) as failure:
            json_choice.choice_definition({}, value_schema=schema)
        assert failure.value.error["code"] == "unsupported_schema"


def test_choice_references_must_name_checked_schema_locations():
    schema = ports(json_choice.choice_definition({}))["value"]["type"]
    schema["$defs"] = {"job/~": {"type": "object", "required": ["id"]},
                       "literal": {"const": {"minProperties": 1}}, "flag": {"const": True}}
    for target in ("#/$defs", "#/$defs/literal/const", "#/$defs/flag/const"):
        schema["properties"]["value"] = {"anyOf": [{"$ref": target}]}
        with pytest.raises(ApiError) as failure:
            json_choice.choice_definition({}, value_schema=schema)
        assert failure.value.error["code"] == "unsupported_schema"
    schema["properties"]["value"] = {"$ref": "#/$defs/job~1~0"}
    body = json_choice.choice_definition({}, value_schema=schema)
    for name in ("when_true", "when_false", "value"):
        declared = ports(body)[name]["type"]
        assert declared == schema
        validate_schema(declared, json_value({"id": 1}))
        with pytest.raises(ApiError):
            validate_schema(declared, json_value({}), "invalid_result")


class Jobs(Provider):
    def observation(self, request, status):
        result = super().observation(request, status)
        result["handle"] = request.get("handle", {"job": f"job-{len(self.calls)}"})
        return result


def state_source(instance, revision="s0"):
    return {"kind": "state", "ref": instance, "revision": revision}


def definition_source(definition):
    return {"kind": "definition", **definition}


def prepare(workspace, *, foreign=False):
    jobs = Jobs(active=True)
    original = ExternalOperation(jobs, "transform")
    provider = Jobs("other.tool") if foreign else jobs
    operation = ExternalOperation(provider, "transform") if foreign else original
    with open_workspace(workspace, capabilities={"tool": original}) as runtime:
        graph = WorkspaceGraph(runtime)
        source_def = graph.put(text_definition(installed_code(graph, text)))
        source = graph.place(source_def, key="source", state={"text": "first"})
        external = installed_code(graph, external_nodes)
        invoke_def = graph.put(external_definition(external, original, "tool"))
        invoke = graph.place(invoke_def, key="invoke",
                             settings={"preconditions": json_value({"authorized": True})})
        graph.wire("source", "invoke", "in.text")
        first = graph.run(invoke)
        graph.state(source, {"text": "alpha beta"})
        revision = runtime.inspect(source)["body"]["state_revision"]
        second = graph.run(invoke)
        graph.state(source, {"text": "later draft"})
        records = []
        for number, execution, content, stamp in ((1, first, "first", "s0"),
                                                   (2, second, "alpha beta", revision)):
            saved = read(runtime, execution, "evidence")
            record = saved["value"]["value"]
            assert record["native"]["status"] == "running"
            assert record["native"]["handle"] == {"job": f"job-{number}"}
            assert record["native"]["revision"] == "native-7"
            request = record["request"]
            assert request == jobs.calls[number - 1]
            assert request["invocation_id"] == execution["object"] and request["expected_revision"] == "v1"
            captured = request["inputs"]["text"]
            assert captured["value"] == {"kind": "text", "value": content}
            assert captured["sources"][:2] == [state_source(source, stamp), definition_source(source_def)]
            capture = captured["sources"][2]
            assert capture["kind"] == "capture"
            assert runtime.read({"kind": "capture", "capture": capture["ref"]})["value"] == captured["value"]
            assert saved["sources"] == captured["sources"] + [definition_source(invoke_def)]
            records.append(saved)

        inspect_def = graph.put(external_definition(external, operation, "tool", action="inspect"))
        inspector = graph.place(inspect_def, key="inspect")
        prior = ports(runtime.inspect(inspect_def["ref"])["body"])["prior"]["type"]
        reader_def = graph.put(saved_outputs.saved_output_definition(
            installed_code(graph, saved_outputs), "json", value_schema=prior))
        check_body = {"ports": [port("prior", "in", prior), port("value", schema=prior),
                                  port("description", "in", prior)],
            "defaults": {"description": json_value(original.describe())},
            "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
            "execution": {"behavior": "pure", "effects": []},
            "implementation": {"kind": "python", "code": graph.code(CHECK_RECORD)}}
        check_def = graph.put(check_body)
        choice_def = graph.put(json_choice.choice_definition(
            installed_code(graph, json_choice), value_schema=prior))
        choice = graph.place(choice_def, key="choice")
        declared = ports(runtime.inspect(choice_def["ref"])["body"])
        for name in ("when_true", "when_false", "value"):
            assert declared[name]["type"] == prior
        control_def = graph.leaf(b'''def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": state["value"]["value"]["first"]},
                      "sources": state["sources"]}}
''', [port("value", schema=declared["condition"]["type"])], behavior="read", effects=["local_read"],
            state={"schema": {"type": "object", "required": ["first"],
                              "properties": {"first": {"type": "boolean"}}}, "initial": {"first": False}})
        control = graph.place(control_def, key="decision")
        wires = [binding(("decision", "value"), ("choice", "condition")),
                 binding(("choice", "value"), ("inspect", "prior"))]
        selectors = []
        sources = [state_source(control), definition_source(control_def)]
        for key, execution, branch, saved in (("A", first, "when_true", records[0]),
                                               ("B", second, "when_false", records[1])):
            selector = graph.selector(selection(execution, "evidence"), key="select" + key)
            selectors.append(selector)
            graph.place(reader_def, key=key)
            graph.place(check_def, key="check" + key)
            wires.extend([binding(("select" + key, "value"), (key, "request")),
                          binding((key, "value"), ("check" + key, "prior")),
                          binding(("check" + key, "value"), ("choice", branch))])
            sources.extend(item for item in saved["sources"] if item not in sources)
            selector_def = runtime.inspect(selector)["body"]["definition"]
            sources.extend([state_source(selector), definition_source(selector_def)])
            if key == "A":
                sources.append(definition_source(reader_def))
                sources.append(definition_source(check_def))
        graph.edit(wires)
        sources.append(definition_source(choice_def))
        return SimpleNamespace(jobs=jobs, provider=provider, operation=operation, control=control,
            choice=choice, inspect_def=inspect_def, first=first, second=second,
            records=records, selector=selectors[0], sources=sources,
            command=graph.request(inspector, "inspect-once"))


def evaluate(server, case, expected=200):
    return api(server, "POST", "/api/evaluate", {
        "port": {"node": case.choice, "port": "value"}, "frame": None}, expected)


def test_inspect_only_chosen_retained_job(tmp_path, monkeypatch):
    case = prepare(tmp_path)
    with recorded_host(tmp_path, monkeypatch) as (server, paths):
        preview = evaluate(server, case)
        assert preview == {"value": case.records[1]["value"], "sources": case.sources}
        assert paths == ["/api/evaluate"]
    assert len(case.jobs.calls) == 2 and case.jobs.reads == case.jobs.cancels == []

    case.jobs.phase = "succeeded"
    with open_workspace(tmp_path, capabilities={"tool": case.operation}) as runtime:
        receipt = runtime.invoke(case.command)
        assert receipt["disposition"] == "accepted"
        execution = receipt["refs"]["execution"]
        snapshot = runtime.inspect(execution)
        body = snapshot["body"]
        assert body["definition"] == case.inspect_def and body["status"] == "succeeded"
        assert body["inputs"]["prior"] == preview
        result = read(runtime, execution, "evidence")
        selected = case.records[1]["value"]["value"]
        inspected = result["value"]["value"]
        assert inspected["request"] == selected["request"]
        assert inspected["native"]["handle"] == {"job": "job-2"}
        assert inspected["native"]["status"] == "succeeded"
        assert result["sources"][-1] == definition_source(case.inspect_def)
        history = RunHistory(runtime.workspace).page()["records"]
        assert [row["ref"] for row in history] == [execution, case.second, case.first]
        assert case.jobs.reads == [{**selected["request"], "handle": {"job": "job-2"}}]
        flip = runtime.invoke({"id": "flip", "op": "state.compare_set", "args": {
            "instance": case.control, "expected_revision": "s0", "value": {"first": True}}})
        assert flip["error"] is None and flip["cursor"] != snapshot["cursor"]

    with open_workspace(tmp_path, capabilities={"tool": case.operation}) as runtime:
        assert runtime.invoke(case.command) == receipt
        assert RunHistory(runtime.workspace).page()["records"] == history

    with recorded_host(tmp_path, monkeypatch) as (server, paths):
        assert evaluate(server, case)["value"] == case.records[0]["value"]
        assert inspect(server, execution) == {**snapshot, "cursor": flip["cursor"]}
        for ref, expected in ((execution, result), (case.first, case.records[0]), (case.second, case.records[1])):
            assert api(server, "POST", "/api/read", {"kind": "execution_output",
                       **selection(ref, "evidence")}) == expected
        assert paths == ["/api/evaluate", "/api/inspect", "/api/read", "/api/read", "/api/read"]
    assert case.jobs.calls == [saved["value"]["value"]["request"] for saved in case.records]
    assert case.jobs.reads == [{**selected["request"], "handle": {"job": "job-2"}}]
    assert case.jobs.cancels == []


def test_unselected_reader_must_resolve_before_inspection(tmp_path, monkeypatch):
    case = prepare(tmp_path)
    with open_workspace(tmp_path) as runtime:
        graph = WorkspaceGraph(runtime)
        length = graph.place(graph.put(node_library.node_definition(graph.code(node_library), "length")))
        scalar = graph.run(length, inputs={"input": json_value("1234567")})
        assert read(runtime, scalar)["value"] == json_value(7)
        decode = graph.place(graph.put(node_library.node_definition(graph.code(node_library), "decode_json")))
        missing_handle = deepcopy(case.records[0]["value"]["value"])
        del missing_handle["native"]["handle"]
        null_handle = deepcopy(case.records[0]["value"]["value"])
        null_handle["native"]["handle"] = None
        malformed = []
        for record in ({"native": {"status": "running"}}, missing_handle, null_handle):
            execution = graph.run(decode, inputs={"input": {"kind": "text", "value": json.dumps(record)}})
            assert read(runtime, execution)["value"] == json_value(record)
            malformed.append(selection(execution))
        history = RunHistory(runtime.workspace).page()["records"]
    for invalid, code in ((selection(case.first, "missing"), "missing_port"),
                          (selection(scalar), "invalid_result"),
                          (malformed[0], "invalid_selection"), (malformed[1], "invalid_selection"),
                          (malformed[2], "missing_reference")):
        with recorded_host(tmp_path, monkeypatch) as (server, paths):
            set_state(server, case.selector, invalid)
            assert evaluate(server, case, 404 if code == "missing_reference" else 400)["error"]["code"] == code
            assert paths == ["/api/inspect", "/api/command", "/api/evaluate"]
        with open_workspace(tmp_path, capabilities={"tool": case.operation}) as runtime:
            refusal = runtime.invoke({**case.command, "id": "refuse-" + invalid["execution"]["object"]})
            assert refusal["disposition"] == "rejected" and refusal["refs"] == {}
            assert refusal["error"]["code"] == code
            assert RunHistory(runtime.workspace).page()["records"] == history
            assert case.jobs.reads == case.jobs.cancels == []
    with recorded_host(tmp_path, monkeypatch) as (server, paths):
        set_state(server, case.selector, selection(case.first, "evidence"))
        set_state(server, case.control, {"first": True})
        assert evaluate(server, case)["value"] == case.records[0]["value"]
        assert paths == ["/api/inspect", "/api/command"] * 2 + ["/api/evaluate"]
    assert len(case.jobs.calls) == 2 and case.jobs.reads == case.jobs.cancels == []


def set_state(server, instance, value):
    revision = inspect(server, instance)["body"]["state_revision"]
    command(server, "state.compare_set", {"instance": instance,
            "expected_revision": revision, "value": value})


def test_foreign_prior_is_not_rebound_to_inspector(tmp_path):
    case = prepare(tmp_path, foreign=True)
    with open_workspace(tmp_path, capabilities={"tool": case.operation}) as runtime:
        receipt = runtime.invoke(case.command)
        body = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert body["inputs"]["prior"]["value"] == case.records[1]["value"]
        assert body["status"] == "interrupted" and body["error"]["code"] == "dispatch_unknown"
        assert body["outputs"] is None
    assert case.provider.calls == case.provider.reads == case.provider.cancels == []
    assert len(case.jobs.calls) == 2 and case.jobs.reads == case.jobs.cancels == []
