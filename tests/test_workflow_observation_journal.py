"""Publish retained observations through an installed, provider-free HTTP host."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from plaina import capture_nodes, definitions, json_lines, node_library, saved_outputs
from plaina.api import ApiError, detached
from plaina.definitions import ports, text_definition
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.run_history import RunHistory
from plaina.runtime import open_workspace
from test_capture_nodes import installed_code
from test_external_nodes import Provider, json_value, text
from test_host import api, command, inspect
from test_retain_report_file import graph_edit, output, preview
from test_runtime import JSON, TEXT, add, binding, saved, submit
from test_saved_output_schema_wire import recorded_host
from test_saved_outputs import WorkspaceGraph


NAME = "reports/job-1.jsonl"
PROMPT = "alpha β\nbeta"
HANDLE = {"job": "job-1"}


class JobProvider(Provider):
    def invoke(self, request):
        self.calls.append(detached(request))
        return self.observation(request, "accepted")

    def inspect(self, request):
        self.reads.append(detached(request))
        return {**self.observation(request, "succeeded"), "revision": "native-8"}


def capture_source(ref, content):
    digest = sha256(content.encode()).hexdigest()
    return {"kind": "capture", "ref": ref, "revision": digest, "sha256": digest, "encoding": "utf-8"}


def selection(execution, port="evidence"):
    return {"request": json_value({"execution": execution, "port": port})}


def expected_records(execution, consumed):
    identity = {"provider_id": "fixture.tool", "operation_id": "transform",
                "invocation_id": execution["object"]}
    request = {**identity, "expected_revision": "v1", "preconditions": {"authorized": True},
               "inputs": {"text": consumed}}
    result = {"contract": "plaina.external-operation/1", "request": request,
              "dispatch": "observed", "error": None}
    native = {**identity, "handle": HANDLE, "error": None}
    return [
        {**result, "native": {**native, "status": "accepted", "revision": "native-7", "outputs": None}},
        {**result, "native": {**native, "status": "succeeded", "revision": "native-8",
                             "outputs": {"text": {"value": text("ALPHA BETA"), "sources": []}}}},
    ]


def prepare(workspace):
    provider = JobProvider()
    operation = ExternalOperation(provider, "transform")
    with open_workspace(workspace, capabilities={"tool": operation}) as runtime:
        graph = WorkspaceGraph(runtime)

        def code(module):
            return installed_code(runtime, graph.root, "plaina." + module)

        source_def = graph.put(text_definition(code("text")))
        source = graph.place(source_def, key="source", state={"text": PROMPT})
        external = code("external_nodes")
        invoke_def = graph.put(external_definition(external, operation, "tool"))
        invoke = graph.place(invoke_def, key="invoke",
                             settings={"preconditions": json_value({"authorized": True})})
        graph.wire("source", "invoke", "in.text")
        first = submit(runtime, invoke, "invoke-once")
        original = first["refs"]["execution"]
        invocation = runtime.inspect(original)["body"]
        assert invocation["status"] == "succeeded" and invocation["definition"] == invoke_def
        captured = invocation["inputs"]["in.text"]["sources"][-1]["ref"]
        sources = [{"kind": "state", "ref": source, "revision": "s0"},
                   {"kind": "definition", **source_def}, capture_source(captured, PROMPT)]
        consumed = {"value": text(PROMPT), "sources": sources}
        assert invocation["inputs"]["in.text"] == consumed
        records = expected_records(original, consumed)
        sources = sources + [{"kind": "definition", **invoke_def}]
        assert saved(runtime, first, "evidence") == {"value": json_value(records[0]), "sources": sources}
        graph.state(source, {"text": "changed after dispatch"})

        schema = ports(runtime.inspect(invoke_def["ref"])["body"])["evidence"]["type"]
        readers = code("saved_outputs")
        reader = graph.put(saved_outputs.saved_output_definition(readers, "json", value_schema=schema))
        graph.place(reader, key="accepted", settings=selection(original))
        inspect_def = graph.put(external_definition(external, operation, "tool", action="inspect"))
        inspector = graph.place(inspect_def, key="inspect")
        graph.wire("accepted", "inspect", "prior")
        second = submit(runtime, inspector, "inspect-once")
        later = second["refs"]["execution"]
        inspection = runtime.inspect(later)["body"]
        assert later != original and inspection["status"] == "succeeded"
        assert inspection["definition"] == inspect_def
        sources = sources + [{"kind": "definition", **reader}]
        assert inspection["inputs"]["prior"] == {"value": json_value(records[0]), "sources": sources}
        sources = sources + [{"kind": "definition", **inspect_def}]
        assert saved(runtime, second, "evidence") == {"value": json_value(records[1]), "sources": sources}
        lines = graph.put(json_lines.ordered_json_lines_definition(code("json_lines"), value_schema=schema))
        writer = graph.put(capture_nodes.retain_text_definition(code("capture_nodes")))
        wire = "".join(json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n"
                       for record in records)
        return SimpleNamespace(root=graph.root, reader=reader, lines=lines, writer=writer,
            original=original, later=later, invocation=invocation, inspection=inspection,
            provider=provider, records=records, wire=wire, path=workspace / ".plaina" / "files" / NAME,
            sources=sources + [{"kind": "definition", **lines}])


def connect(server, case):
    refs = graph_edit(server, case.root, [
        add("succeeded", case.reader, selection(case.later)), add("history", case.lines),
        add("publish", case.writer, {"relative_path": text(NAME)}),
        binding(("succeeded", "value"), ("history", "records"), 30),
        binding(("accepted", "value"), ("history", "records"), 20),
        binding(("history", "value"), ("publish", "content"))])
    case.target = {"node": refs["publish"], "port": "run"}
    return refs["history"]


def publish(server, case, identity, expected=200):
    return command(server, "execution.submit", {"target": case.target, "inputs": {}, "parent": None,
        "expected_definition": case.writer["revision"]}, identity, expected)


def assert_no_report(server, case):
    assert not case.path.exists() and server.runtime.sources.query(owned=True)["total"] == 0
    assert not RunHistory(server.runtime.workspace).page(target=case.target["node"])["records"]


@pytest.fixture
def case(tmp_path):
    """Don't leave a newly compiled leaf bound to this suite's codec imports."""
    digest = sha256(Path(json_lines.__file__).read_bytes()).hexdigest()
    with open_workspace(tmp_path) as runtime:
        key = (digest, runtime.describe()["artifact_sha256"])
    cached = key in definitions._MODULES
    try:
        yield prepare(tmp_path)
    finally:
        if not cached:
            module = definitions._MODULES.pop(key, None)
            if module is not None and sys.modules.get(module.__name__) is module:
                del sys.modules[module.__name__]


def test_publish_ordered_job_history_and_reopen(tmp_path, monkeypatch, case):
    with recorded_host(tmp_path, monkeypatch) as (server, paths):
        history = connect(server, case)
        paths.clear()
        assert preview(server, history) == {"value": text(case.wire), "sources": case.sources}
        assert paths == ["/api/evaluate"]
        assert_no_report(server, case)

    with recorded_host(tmp_path, monkeypatch) as (server, paths):
        assert_no_report(server, case)
        receipt = publish(server, case, "publish-history")
        assert paths == ["/api/command"]
        execution = receipt["refs"]["execution"]
        body = inspect(server, execution)["body"]
        assert body["status"] == "succeeded" and body["definition"] == case.writer
        for key, value, sources in [("content", case.wire, case.sources), ("relative_path", NAME, [])]:
            observation = body["inputs"][key]
            capture = observation["sources"][-1]["ref"]
            assert observation == {"value": text(value), "sources": sources + [capture_source(capture, value)]}
        file = output(server, execution, "file")["value"]
        report = output(server, execution, "capture")["value"]
        assert case.path.read_bytes() == case.wire.encode()

    with recorded_host(tmp_path, monkeypatch) as (server, paths):
        retained = api(server, "POST", "/api/read", {"kind": "capture", "capture": report})
        assert paths == ["/api/read"]
        assert retained == {"value": text(case.wire), "sources": [capture_source(report, case.wire)]}
        lines = retained["value"]["value"].split("\n")
        assert lines[-1] == "" and len(lines[:-1]) == 2
        assert [json.loads(line) for line in lines[:-1]] == case.records
        assert inspect(server, file)["body"] == {"kind": "file", "owner": case.target["node"],
            "owned": True, "immutable": True, "path": NAME, "encoding": "utf-8",
            "sha256": sha256(case.wire.encode()).hexdigest()}
        assert inspect(server, case.original)["body"] == case.invocation
        assert inspect(server, case.later)["body"] == case.inspection
        paths.clear()
        assert publish(server, case, "publish-history") == receipt
        assert paths == ["/api/command"]
        assert inspect(server, execution)["body"] == body
        runs = RunHistory(server.runtime.workspace).page()["records"]
        assert [run["ref"] for run in runs] == [execution, case.later, case.original]
        assert server.runtime.sources.query(owned=True)["total"] == 1
        captures = server.runtime.sources.query_captures(file=file)
        assert captures["total"] == 1 and captures["entries"][0]["ref"] == report
        assert case.path.read_bytes() == case.wire.encode()
    request = case.records[0]["request"]
    assert case.provider.calls == [request] and case.provider.reads == [{**request, "handle": HANDLE}]
    assert not case.provider.cancels


def test_refused_later_record_needs_correction_and_fresh_publication(tmp_path, monkeypatch, case):
    with open_workspace(tmp_path) as runtime:
        code = installed_code(runtime, case.root, "plaina.node_library")
        decode = node_library.node_definition(code, "decode_json")
        reader_code = installed_code(runtime, case.root, "plaina.saved_outputs")
        generic = saved_outputs.saved_output_definition(reader_code, "json")
        graph = WorkspaceGraph(runtime)
        decoder = graph.place(graph.put(decode))
        generic_ref = graph.put(generic)
        wrong = graph.run(decoder, inputs={"input": text("7")})
        large = graph.run(decoder, inputs={"input": text(json.dumps({"body": "x" * 65536}))})

    with recorded_host(tmp_path, monkeypatch) as (server, paths):
        history = connect(server, case)
        rejected = command(server, "graph.edit", {"composition": case.root,
            "expected_revision": inspect(server, case.root)["body"]["graph_revision"],
            "edits": [add("generic", generic_ref, selection(case.later)),
                      binding(("generic", "value"), ("history", "records"), 40)]}, expected=400)
        assert rejected["error"]["code"] == "invalid_declaration"
        assert_no_report(server, case)

        def select(settings):
            graph_edit(server, case.root, [{"kind": "settings", "child": "succeeded", "settings": settings}])

        for settings, error, status in [
                (selection(wrong, "value"), "invalid_result", 400),
                (selection(large, "value"), "size_limit", 413),
                (selection(case.original, "out.text"), "missing_port", 400)]:
            select(settings)
            refused = publish(server, case, error, status)
            assert refused["disposition"] == "rejected" and refused["refs"] == {}
            assert refused["error"]["code"] == error
            assert_no_report(server, case)
        select(selection(case.later))
        assert preview(server, history)["value"] == text(case.wire)
        assert publish(server, case, "missing_port", 400) == refused
        assert_no_report(server, case)
        paths.clear()
        receipt = publish(server, case, "corrected")
        assert paths == ["/api/command"]
        assert inspect(server, receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert case.path.read_bytes() == case.wire.encode()
        assert server.runtime.sources.query(owned=True)["total"] == 1


def test_exact_schema_and_ordered_member_validation():
    schema = deepcopy(JSON)
    schema["$defs"] = {"entry": {"type": "object"}}
    schema["properties"]["value"] = {"$ref": "#/$defs/entry"}
    original = deepcopy(schema)
    code = {"entrypoint": "unchanged"}
    definition = json_lines.ordered_json_lines_definition(code, value_schema=schema)
    schema["$defs"].clear()
    assert code == {"entrypoint": "unchanged"}
    assert ports(definition)["records"] == {"id": "records", "type": original,
        "direction": "in", "mode": "value", "cardinality": "many"}
    assert ports(definition)["value"]["type"] == TEXT
    assert definition["execution"] == {"behavior": "pure", "effects": []}
    for invalid in (TEXT, {**JSON, "additionalProperties": True}, {**JSON, "required": ["value"]},
                    {**JSON, "properties": {"kind": True, "value": {}}}, schema):
        with pytest.raises(ApiError) as failure:
            json_lines.ordered_json_lines_definition({}, value_schema=invalid)
        assert failure.value.error["code"] == ("unsupported_schema" if invalid is schema else "invalid_declaration")

    def encode(members):
        observation = {"value": json_value(members), "sources": []}
        return json_lines.execute_ordered(None, {"records": observation})["value"]

    record = json_value({"status": "accepted"})
    assert encode([]) == text("")
    assert encode([record, json_value(None), record]) == text('{"status":"accepted"}\nnull\n{"status":"accepted"}\n')
    for bad in (text("not JSON"), {"kind": "json"}, {**record, "extra": True}, 7):
        with pytest.raises(ApiError) as failure:
            encode([record, bad])
        assert failure.value.error["code"] == "invalid_command"
    for invalid in ({"value": json_value([record]), "sources": [{}]}, {"value": json_value([])},
                    {"value": text("[]"), "sources": []}, {"value": json_value({}), "sources": []}):
        with pytest.raises(ApiError) as failure:
            json_lines.execute_ordered(None, {"records": invalid})
        assert failure.value.error["code"] == "invalid_command"
    deep = None
    for _ in range(16):
        deep = [deep]
    for members in ([record] * 1025, [record, json_value(deep)], [json_value("β" * 16384)] * 2):
        with pytest.raises(ApiError) as failure:
            encode(members)
        assert failure.value.error["code"] == "size_limit"
