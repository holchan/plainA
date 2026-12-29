"""Apply a retained edit to one capture before an explicit Text operation."""

from hashlib import sha256
from http.client import HTTPConnection
import json

import pytest

from plaina.api import ApiError
from plaina.capture_nodes import capture_definition
from plaina.definitions import text_definition
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from plaina.saved_outputs import saved_output_definition
from plaina.text_change_span import change_span_definition
from plaina.text_splice import apply_change_span, execute_guarded_splice, guarded_splice_definition
from test_capture_nodes import counts, observation, request
from test_external_nodes import Provider, json_value, text
from test_host import api, serving
from test_runtime import add, binding, command, edit, page, put, saved, submit
from test_text_splice import definition_source, set_state, source_code, state_source


SPAN = {"start": 6, "delete_count": 1, "removed": "1", "inserted": "2"}


def test_only_the_selected_code_points_must_match():
    assert apply_change_span("Keep v1 later", SPAN) == "Keep v2 later"
    assert apply_change_span("\U0001f9ed\r\ne\u0301\0", {
        "start": 1, "delete_count": 2, "removed": "\r\n", "inserted": "\n"}) == "\U0001f9ed\ne\u0301\0"
    assert apply_change_span("\U0001f9ed", {
        "start": 1, "delete_count": 0, "removed": "", "inserted": "\r\n"}) == "\U0001f9ed\r\n"
    assert apply_change_span("abc", {
        "start": 1, "delete_count": 2, "removed": "bc", "inserted": ""}) == "a"
    for value, span in [
        ("Send v9 now 1", SPAN), ("Send v", SPAN),
        ("abc", {"start": 4, "delete_count": 0, "removed": "", "inserted": "!"}),
        ("abc", {**SPAN, "start": 2**256 - 1}),
        ("\u00e9!", {"start": 0, "delete_count": 2, "removed": "e\u0301", "inserted": "E"}),
    ]:
        with pytest.raises(ApiError) as failure:
            apply_change_span(value, span)
        assert failure.value.error["code"] == "conflict"


def test_validate_the_complete_record_before_checking_a_stale_range():
    class Position(int):
        pass

    for span in [None, {}, {**SPAN, "extra": True}, {**SPAN, "removed": ""},
                 {**SPAN, "removed": 1}, {**SPAN, "inserted": []}, {**SPAN, "inserted": float("nan")},
                 {**SPAN, "start": Position(6)}, {**SPAN, "start": True}, {**SPAN, "start": -1},
                 {**SPAN, "delete_count": True}, {**SPAN, "delete_count": 1.0},
                 {**SPAN, "delete_count": -1}, {key: SPAN[key] for key in SPAN if key != "inserted"}]:
        with pytest.raises(ApiError) as failure:
            apply_change_span("private", span)
        assert failure.value.error["code"] == "invalid_command"
        assert "private" not in str(failure.value.error)
    for field, value, code in [("inserted", "bad\ud800", "invalid_utf8"),
                               ("removed", "\udfff", "invalid_utf8"),
                               ("start", 2**256, "size_limit"), ("delete_count", 65537, "size_limit")]:
        with pytest.raises(ApiError) as failure:
            apply_change_span("stale", {**SPAN, field: value})
        assert failure.value.error["code"] == code


def test_complete_tagged_budget_counts_removed_text_and_escape_bytes():
    def size(value):
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())

    value = "Send v1\r\n" + "\U0001f9ed" * 8000
    span = {**SPAN, "inserted": "\0\""}
    span["inserted"] += "a" * (65536 - size({"input": text(value), "span": json_value(span)}))
    inputs = {"input": observation(text(value)), "span": observation(json_value(span))}
    result = execute_guarded_splice(None, inputs)
    assert result == {"value": text("Send v" + span["inserted"] + "\r\n" + "\U0001f9ed" * 8000)}
    assert size(result["value"]) < 65536
    span["inserted"] += "a"
    with pytest.raises(ApiError) as failure:
        execute_guarded_splice(None, inputs)
    assert failure.value.error["code"] == "size_limit"
    with pytest.raises(ApiError) as failure:
        apply_change_span("x" * 32768, {
            "start": 0, "delete_count": 32768, "removed": "x" * 32768, "inserted": ""})
    assert failure.value.error["code"] == "size_limit"


def capture_source(ref, value):
    digest = sha256(value.encode()).hexdigest()
    return {"kind": "capture", "ref": ref, "encoding": "utf-8", "sha256": digest, "revision": digest}


def check_consumed(runtime, consumed, value, sources):
    ref = consumed["sources"][-1]["ref"]
    capture = capture_source(ref, value)
    assert consumed == {"value": text(value), "sources": sources + [capture]}
    assert runtime.read({"kind": "capture", "capture": ref}) == {"value": text(value), "sources": [capture]}
    return capture


def body(runtime, receipt):
    return runtime.inspect(receipt["refs"]["execution"])["body"]


def test_guarded_request_span(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    path = tmp_path / "request.txt"
    provider = Provider()
    operation = ExternalOperation(provider, "transform")
    capabilities = {"tool": operation}
    with open_workspace(workspace, capabilities=capabilities) as runtime:
        root = page(runtime)

        def code(module):
            return source_code(runtime, root, "plaina." + module)

        path.write_bytes(b"Send v9 now")
        file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
        stale = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        producer = put(runtime, text_definition(code("text")))
        change = put(runtime, change_span_definition(code("text_change_span")))
        reader = put(runtime, saved_output_definition(code("saved_outputs"), "json"))
        capture = put(runtime, capture_definition(code("capture_nodes"), "text"))
        pin = code("text_splice")
        declaration = guarded_splice_definition(pin)
        assert declaration["execution"] == {"behavior": "pure", "effects": []}
        guard = put(runtime, declaration)
        invoke = put(runtime, external_definition(code("external_nodes"), operation, "tool"))
        revisions = edit(runtime, root, [
            add("before", producer, initial={"text": "Send v1 now"}),
            add("after", producer, initial={"text": "Send v2 now"}), add("change", change),
            binding(("before", "value"), ("change", "before")),
            binding(("after", "value"), ("change", "after"))])["refs"]
        prior = submit(runtime, revisions["change"], "review")
        reviewed = body(runtime, prior)
        assert reviewed["definition"] == change
        captures = {}
        for key, value in (("before", "Send v1 now"), ("after", "Send v2 now")):
            captures[key] = check_consumed(runtime, reviewed["inputs"][key], value,
                [state_source(revisions[key]), definition_source(producer)])
        original = {"value": json_value(SPAN), "sources": [
            state_source(revisions["after"]), definition_source(producer), captures["after"],
            state_source(revisions["before"]), captures["before"], definition_source(change)]}
        assert saved(runtime, prior) == original
        set_state(runtime, revisions["after"], {"text": "unreviewed draft"})
        selection = {"execution": prior["refs"]["execution"], "port": "value"}
        nodes = edit(runtime, root, [
            add("saved", reader, {"request": json_value(selection)}),
            add("request", capture, {"capture": {"kind": "capture", "value": stale}}),
            add("guard", guard), add("send", invoke, {"preconditions": json_value({"authorized": True})}),
            binding(("saved", "value"), ("guard", "span")),
            binding(("request", "value"), ("guard", "input")),
            binding(("guard", "value"), ("send", "in.text"))])["refs"]
        selected = {"value": json_value(SPAN), "sources": original["sources"] + [definition_source(reader)]}
        assert counts(runtime)[1] == 1
        refused = runtime.invoke(request(runtime, nodes["send"], "send-stale"))
        assert refused["disposition"] == "rejected" and refused["error"]["code"] == "conflict"
        failed = submit(runtime, nodes["guard"], "keep-conflict")
        failure = body(runtime, failed)
        assert failure["definition"] == guard and failure["status"] == "failed"
        assert failure["error"]["code"] == "conflict" and failure["outputs"] is None
        assert failure["inputs"]["span"] == selected
        check_consumed(runtime, failure["inputs"]["input"], "Send v9 now",
                       [capture_source(stale, "Send v9 now"), definition_source(capture)])
        assert counts(runtime)[1] == 2 and provider.calls == []

    with serving(workspace) as server:
        runtime = server.runtime
        evaluation = {"port": {"node": nodes["guard"], "port": "value"}, "frame": None}
        assert api(server, "POST", "/api/evaluate", evaluation, 409)["error"]["code"] == "conflict"
        path.write_bytes(b"Send v1 now")
        current = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        edit(runtime, root, [{"kind": "settings", "child": "request",
                              "settings": {"capture": {"kind": "capture", "value": current}}}])
        source = [capture_source(current, "Send v1 now"), definition_source(capture)]
        baseline = counts(runtime)
        traffic = []
        send = HTTPConnection.request

        def record(connection, method, url, *args, **kwargs):
            traffic.append((method, url))
            return send(connection, method, url, *args, **kwargs)

        with monkeypatch.context() as trace:
            trace.setattr(HTTPConnection, "request", record)
            preview = api(server, "POST", "/api/evaluate", evaluation)
        assert traffic == [("POST", "/api/evaluate")]
        assert preview == {"value": text("Send v2 now"),
                           "sources": source + selected["sources"] + [definition_source(guard)]}
        assert counts(runtime) == baseline and provider.calls == []
        proposal = api(server, "POST", "/api/command", request(runtime, nodes["guard"], "keep-proposal"))
        retained = body(runtime, proposal)
        assert retained["definition"] == guard and retained["inputs"]["span"] == selected
        checked = check_consumed(runtime, retained["inputs"]["input"], "Send v1 now", source)
        assert saved(runtime, proposal) == {"value": text("Send v2 now"),
            "sources": source + [checked] + selected["sources"] + [definition_source(guard)]}
        closure = runtime.inspect(retained["closure"])["body"]
        implementation = closure["nodes"][nodes["guard"]["object"]]["definition"]["implementation"]
        assert implementation["code"] == {**pin, "entrypoint": "execute_guarded_splice"}

    with open_workspace(workspace, capabilities=capabilities) as runtime:
        dispatch = request(runtime, nodes["send"], "send-once")
        accepted = runtime.invoke(dispatch)
        assert accepted["disposition"] == "accepted" and len(provider.calls) == 1

    with open_workspace(workspace, capabilities=capabilities) as runtime:
        sent = body(runtime, accepted)
        assert sent["definition"] == invoke and sent["status"] == "succeeded"
        consumed = sent["inputs"]["in.text"]
        check_consumed(runtime, consumed, "Send v2 now", preview["sources"])
        expected = {"provider_id": "fixture.tool", "operation_id": "transform", "expected_revision": "v1",
                    "invocation_id": accepted["refs"]["execution"]["object"],
                    "inputs": {"text": consumed}, "preconditions": {"authorized": True}}
        assert saved(runtime, accepted, "evidence")["value"]["value"]["request"] == expected
        assert saved(runtime, accepted, "out.text")["value"] == text("SEND V2 NOW")
        assert body(runtime, failed) == failure and body(runtime, proposal) == retained
        assert saved(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert body(runtime, prior) == reviewed and saved(runtime, prior) == original
        baseline = counts(runtime)
        assert baseline[1] == 4 and runtime.invoke(dispatch) == accepted
        assert provider.calls == [expected] and counts(runtime) == baseline
        for ref, value in ((stale, "Send v9 now"), (current, "Send v1 now")):
            assert runtime.read({"kind": "capture", "capture": ref}) == {
                "value": text(value), "sources": [capture_source(ref, value)]}
        assert path.read_bytes() == b"Send v1 now"


@pytest.mark.parametrize("field,error", [("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_guarded_publication_rejects_wrong_pin(tmp_path, field, error):
    with open_workspace(tmp_path) as runtime:
        code = source_code(runtime, page(runtime), "plaina.text_splice")
        code[field] = "0" * 64
        receipt = runtime.invoke({"op": "definition.put", "id": "wrong-pin",
                                  "args": {"body": guarded_splice_definition(code)}})
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
