"""Reconcile captured requests with saved replies without replaying the provider."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys

import pytest

from plaina import capture_nodes, external_nodes, json_record_join, node_library, saved_outputs, text
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.external_operations import ExternalOperation
from plaina.json_record_join import full_join_records, join_definition
from plaina.runtime import open_workspace
from test_host import api, command, inspect, play, serving
from test_json_pointer import change_text, code, rows, tagged
from test_json_record_join import run_process
from test_report_empty_checks import Fixture, evaluate
from test_report_pointer_path import captured_text, definition_source, text_observation
from test_runtime import add, binding, edit, page, put, saved, submit


def test_literal_keys_repeated_pairs_and_ordered_unexpected_rows():
    left = [{"a.b": None}, {"a.b": False}, {"a.b": None}]
    right = [{"/": 0}, {"/": None, "data": [1]}, {"/": "extra"},
             {"/": None, "data": [2]}, {"/": 0}]
    pairs = full_join_records(left, right, "a.b", "/")
    assert pairs == [
        {"left": left[0], "right": right[1]}, {"left": left[0], "right": right[3]},
        {"left": left[1], "right": None},
        {"left": left[2], "right": right[1]}, {"left": left[2], "right": right[3]},
        {"left": None, "right": right[0]}, {"left": None, "right": right[2]},
        {"left": None, "right": right[4]}]
    assert pairs[2]["left"]["a.b"] is False and type(pairs[5]["right"]["/"]) is int
    pairs[0]["right"]["data"].clear()
    assert pairs[3]["right"]["data"] == right[1]["data"] == [1]
    assert full_join_records(left, [], "a.b", "/") == [{"left": row, "right": None} for row in left]
    assert full_join_records([], right, "a.b", "/") == [{"left": None, "right": row} for row in right]


def test_late_extra_reply_counts_against_pair_and_complete_byte_limits():
    checks = [{"id": 1}] * 32
    assert len(full_join_records(checks, checks, "id", "id")) == 1024
    with pytest.raises(ApiError) as excess:
        full_join_records(checks, checks + [{"id": 2}], "id", "id")
    assert excess.value.error["code"] == "size_limit"

    extra = {"id": 2, "data": "é\n"}
    expected = [{"left": checks[0], "right": checks[0]}, {"left": None, "right": extra}]
    size = len(json.dumps(tagged(expected), ensure_ascii=False, separators=(",", ":")).encode())
    extra["data"] += "x" * (65536 - size)
    assert full_join_records(checks[:1], [checks[0], extra], "id", "id") == expected
    extra["data"] += "x"
    with pytest.raises(ApiError) as excess:
        full_join_records(checks[:1], [checks[0], extra], "id", "id")
    assert excess.value.error["code"] == "size_limit"

    request = {"left": [], "right": [], "left_key": "", "right_key": "id"}
    request["left_key"] = "x" * (65536 - len(json.dumps(request, separators=(",", ":")).encode()))
    assert full_join_records(**request) == []
    request["left_key"] += "x"
    with pytest.raises(ApiError) as excess:
        full_join_records(**request)
    assert excess.value.error["code"] == "size_limit"


MANIFEST = '{ "checks": [{"id":"m1"}, {"id":"m2"}] }\r\n'
REPORT = {"job": "check", "original": [{"id": "m2"}, {"id": "m3"}],
          "broken": [{"id": "m2"}, {"note": "no key"}], "corrected": [{"id": "m1", "ok": True}]}
ORIGINAL = [{"left": {"id": "m1"}, "right": None},
            {"left": {"id": "m2"}, "right": {"id": "m2"}},
            {"left": None, "right": {"id": "m3"}}]
CORRECTED = [{"left": {"id": "m1"}, "right": {"id": "m1", "ok": True}},
             {"left": {"id": "m2"}, "right": None}]


@dataclass
class Workflow:
    root: dict
    refs: dict
    definitions: dict
    join_code: dict
    execution: dict
    original: dict
    report: dict
    capture: dict


def prepare(workspace, provider):
    operation = ExternalOperation(provider, "transform")
    with open_workspace(workspace, capabilities={"check": operation}) as runtime:
        root = page(runtime)
        text_def = put(runtime, text_definition(code(runtime, root, text)))
        producer = put(runtime, external_nodes.external_definition(
            code(runtime, root, external_nodes), operation, "check"))
        nodes = edit(runtime, root, [
            add("draft", text_def, initial={"text": MANIFEST}),
            add("check", producer, {"preconditions": tagged({"authorized": True})}),
            binding(("draft", "value"), ("check", "in.text"))])["refs"]
        receipt = submit(runtime, nodes["check"], "request-checks")
        execution = receipt["refs"]["execution"]
        original = runtime.inspect(execution)["body"]
        assert original["status"] == "succeeded" and original["definition"] == producer
        consumed = captured_text(runtime, text_observation(nodes["draft"], text_def, "s0", MANIFEST),
                                 original["inputs"]["in.text"])
        capture = consumed["sources"][-1]
        report = {"value": tagged(REPORT), "sources": consumed["sources"] + [definition_source(producer)]}
        assert saved(runtime, receipt, "out.report") == report
        change_text(runtime, nodes["draft"], '{"checks":[]}')

        library = code(runtime, root, node_library)
        join_code = code(runtime, root, json_record_join)
        definitions = {name: put(runtime, node_library.node_definition(library, name))
                       for name in ("decode_json", "select", "encode_json")}
        for field, error in (("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")):
            invalid = join_definition({**join_code, field: "0" * 64}, "full")
            rejected = runtime.invoke({"id": "wrong-" + field, "op": "definition.put", "args": {"body": invalid}})
            assert rejected["disposition"] == "rejected" and rejected["error"]["code"] == error
        definitions.update({
            "capture": put(runtime, capture_nodes.capture_definition(code(runtime, root, capture_nodes), "text")),
            "saved": put(runtime, saved_outputs.saved_output_definition(code(runtime, root, saved_outputs), "json")),
            "join": put(runtime, join_definition(join_code, "full"))})
        selection = tagged({"execution": execution, "port": "out.report"})
        refs = edit(runtime, root, [
            add("manifest", definitions["capture"], {"capture": tagged(capture["ref"], "capture")}),
            add("decode", definitions["decode_json"]),
            add("checks", definitions["select"], {"path": tagged(["checks"])}),
            add("saved", definitions["saved"], {"request": selection}),
            add("replies", definitions["select"], {"path": tagged(["original"])}),
            add("join", definitions["join"], {"left_key": tagged("id", "text"), "right_key": tagged("id", "text")}),
            add("encode", definitions["encode_json"]),
            binding(("manifest", "value"), ("decode", "input")),
            binding(("decode", "value"), ("checks", "input")),
            binding(("saved", "value"), ("replies", "input")),
            binding(("checks", "value"), ("join", "left")),
            binding(("replies", "value"), ("join", "right")),
            binding(("join", "value"), ("encode", "input"))])["refs"]
        return Workflow(root, refs, definitions, join_code, execution, original, report, capture)


def preview_once(server, node):
    posts = []
    handler = server.RequestHandlerClass

    class Trace(handler):
        def do_POST(self):
            posts.append(self.path)
            super().do_POST()

    before = rows(server.runtime)
    server.RequestHandlerClass = Trace
    try:
        preview = evaluate(server, node)
    finally:
        server.RequestHandlerClass = handler
    assert posts == ["/api/evaluate"]
    assert rows(server.runtime) == before
    assert preview["value"] == tagged(ORIGINAL)


def retain(server, workflow, field, expected):
    refs, definitions = workflow.refs, workflow.definitions
    target = refs["join"]
    execution = play(server, target, "compare-" + field)["refs"]["execution"]
    body = inspect(server, execution)["body"]
    assert body["definition"] == definitions["join"]
    closure = inspect(server, body["closure"])["body"]
    pin = closure["nodes"][target["object"]]["definition"]["implementation"]["code"]
    assert pin == {**workflow.join_code, "entrypoint": "execute_full_join"}
    decode = definition_source(definitions["decode_json"])
    selector = definition_source(definitions["select"])
    left = [workflow.capture, definition_source(definitions["capture"]), decode, selector]
    right = workflow.report["sources"] + [definition_source(definitions["saved"]), selector]
    key = {"value": tagged("id", "text"), "sources": []}
    captured_keys = {name: captured_text(server.runtime, key, body["inputs"][name])
                     for name in ("left_key", "right_key")}
    assert body["inputs"] == {**captured_keys,
        "left": {"value": tagged(json.loads(MANIFEST)["checks"]), "sources": left},
        "right": {"value": tagged(REPORT[field]), "sources": right}}
    if expected is None:
        assert body["status"] == "failed" and body["outputs"] is None
        assert body["error"]["code"] == "invalid_selection"
        return [(execution, body)]
    assert body["status"] == "succeeded" and body["outputs"]["value"]["value"] == tagged(expected)
    encoded = play(server, refs["encode"], "retain-" + field)["refs"]["execution"]
    retained = inspect(server, encoded)["body"]
    assert retained["status"] == "succeeded" and retained["definition"] == definitions["encode_json"]
    sources = left + [source for source in right if source not in left] + [definition_source(definitions["join"])]
    assert retained["inputs"] == {"input": {"value": tagged(expected), "sources": sources}}
    assert retained["outputs"] == {"value": {
        "value": tagged(json.dumps(expected, separators=(",", ":")), "text"),
        "sources": sources + [definition_source(definitions["encode_json"])]}}
    return [(execution, body), (encoded, retained)]


def exercise(workspace):
    provider = Fixture(REPORT)
    workflow = prepare(workspace, provider)
    refs, capture = workflow.refs, workflow.capture
    assert len(provider.calls) == 1
    assert provider.calls[0]["inputs"]["text"]["value"] == tagged(MANIFEST, "text")
    with serving(workspace) as server:
        preview_once(server, refs["join"])
        history = []
        for field, expected in (("original", ORIGINAL), ("broken", None), ("corrected", CORRECTED)):
            if field != "original":
                revision = inspect(server, workflow.root)["body"]["graph_revision"]
                receipt = command(server, "graph.edit", {"composition": workflow.root,
                    "expected_revision": revision, "edits": [{"kind": "settings", "child": "replies",
                        "settings": {"path": tagged([field])}}]}, "select-" + field)
                assert receipt["error"] is None
            if expected is None:
                before = rows(server.runtime)
                refusal = evaluate(server, refs["join"], 400)
                assert set(refusal) == {"error"} and refusal["error"]["code"] == "invalid_selection"
                assert rows(server.runtime) == before
            history.extend(retain(server, workflow, field, expected))

    with serving(workspace) as server:
        assert inspect(server, workflow.execution)["body"] == workflow.original
        assert api(server, "POST", "/api/read", {"kind": "capture", "capture": capture["ref"]}) == {
            "value": tagged(MANIFEST, "text"), "sources": [capture]}
        assert api(server, "POST", "/api/read", {"kind": "execution_output", "execution": workflow.execution,
                                                "port": "out.report"}) == workflow.report
        for ref, body in history:
            assert inspect(server, ref)["body"] == body
            if body["status"] == "succeeded":
                assert api(server, "POST", "/api/read", {"kind": "execution_output", "execution": ref,
                                                       "port": "value"}) == body["outputs"]["value"]
        assert evaluate(server, refs["join"])["value"] == tagged(CORRECTED)
    assert len(provider.calls) == 1 and provider.reads == provider.cancels == []


def test_reconcile_manifest_report_rows(tmp_path):
    source = Path(__file__).resolve().parents[1] / "src/plaina/json_record_join.py"
    if Path(json_record_join.__file__).resolve() == source:
        from test_utf8_nodes import install_candidate

        install_candidate(tmp_path / "package")
        run_process([sys.executable, "-B", __file__, tmp_path / "workspace"], tmp_path,
                    {**os.environ, "PYTHONPATH": str(tmp_path / "package/target")})
    else:
        exercise(tmp_path / "workspace")


if __name__ == "__main__":
    exercise(Path(sys.argv[1]))
