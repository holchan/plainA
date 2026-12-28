"""Follow a provider's line number through retained capture readers over HTTP."""

from functools import partial
from hashlib import sha256
from types import SimpleNamespace

import pytest

from plaina import host
from plaina.api import ApiError, MAX_BYTES
from plaina.capture_nodes import capture_definition, excerpt_definition, execute_line_range, line_range_definition
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_capture_excerpt import ManifestDigest, preview, record_requests
from test_capture_nodes import Trace, counts, installed_code, json_value, observation, request, source
from test_host import api, inspect, serving
from test_runtime import add, binding, command, edit, page, put


def line_settings(capture, number):
    return {"capture": {"kind": "capture", "value": capture}, "line": json_value(number)}


def readers(runtime, root, capture, number):
    code = installed_code(runtime, root, "plaina.capture_nodes")
    line = put(runtime, line_range_definition(code))
    excerpt = put(runtime, excerpt_definition(code))
    whole = put(runtime, capture_definition(code, "text"))
    settings = {"capture": {"kind": "capture", "value": capture}}
    nodes = edit(runtime, root, [
        add("line", line, line_settings(capture, number)), add("excerpt", excerpt, settings),
        add("whole", whole, settings), binding(("line", "value"), ("excerpt", "range")),
    ])["refs"]
    return nodes, line, excerpt


def saved_text(server, execution):
    return api(server, "POST", "/api/read", {"kind": "execution_output", "execution": execution, "port": "value"})


def test_follow_diagnostic_after_reopen(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    path = tmp_path / "manifest.txt"
    original = ("skip:" + "x" * 70000 + "\r\nA🚀B\rend" + " outside\nother").encode()
    path.write_bytes(original)
    saved = {"start": 5, "end": 70014}
    absolute = {"start": 70007, "end": 70010}
    digest = sha256(original).hexdigest()
    provider = ManifestDigest()
    operation = ExternalOperation(provider, "digest")
    monkeypatch.setattr(host, "open_workspace", partial(open_workspace, capabilities={"report": operation}))
    with serving(workspace) as server:
        runtime = server.runtime
        root = page(runtime)
        file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
        capture = command(runtime, "source.capture", {"file": file, "selection": saved})["refs"]["capture"]
        nodes, line, excerpt = readers(runtime, root, capture, 2)
        code = installed_code(runtime, root, "plaina.external_nodes")
        report = put(runtime, external_definition(code, operation, "report"))
        edit(runtime, root, [add("report", report, {"preconditions": json_value({})}),
                             binding(("excerpt", "value"), ("report", "in.manifest"))])
        location = {"value": json_value({"start": 70002, "end": 70005}), "sources": [
            source("capture", capture, digest, saved), {"kind": "definition", **line}]}
        expected = {"value": {"kind": "text", "value": "A🚀B"}, "sources": [
            source("capture", capture, digest, absolute), *location["sources"], {"kind": "definition", **excerpt}]}
        assert preview(server, nodes["whole"], 413)["error"]["code"] == "size_limit"
        baseline = counts(runtime)
        trace = Trace(runtime, monkeypatch)
        traffic = record_requests(server)
        assert preview(server, nodes["line"]) == location
        assert preview(server, nodes["excerpt"]) == expected
        assert traffic == [("POST", "/api/evaluate")] * 2
        assert counts(runtime) == baseline and not trace.paths and not provider.calls

        submit = request(runtime, nodes["excerpt"], "retain-diagnostic")
        receipt = api(server, "POST", "/api/command", submit)
        execution = receipt["refs"]["execution"]
        body = inspect(server, execution)["body"]
        assert body["status"] == "succeeded" and body["definition"] == excerpt
        assert body["inputs"]["range"] == location
        assert saved_text(server, execution) == expected
        retained = counts(runtime)
        assert retained == (baseline[0], baseline[1] + 1)
        assert not trace.paths and not provider.calls

    path.write_bytes(b"new\r\nwrong line\n")
    with serving(workspace) as server:
        runtime = server.runtime
        trace = Trace(runtime, monkeypatch)
        traffic = record_requests(server)
        assert preview(server, nodes["line"]) == location
        assert preview(server, nodes["excerpt"]) == expected
        assert inspect(server, execution)["body"] == body
        assert saved_text(server, execution) == expected
        selected_read = {"kind": "capture", "capture": capture}
        assert trace.source_reads == [selected_read, selected_read, {**selected_read, "selection": absolute}]
        assert traffic == [("POST", "/api/evaluate")] * 2 + [("POST", "/api/inspect"), ("POST", "/api/read")]
        assert counts(runtime) == retained and not trace.paths and not provider.calls

        def change(number):
            edit(runtime, root, [{"kind": "settings", "child": "line", "settings": line_settings(capture, number)}])

        change(4)
        assert preview(server, nodes["excerpt"], 400)["error"]["code"] == "invalid_selection"
        change(3)
        assert preview(server, nodes["line"])["value"] == json_value({"start": 70006, "end": 70009})
        assert api(server, "POST", "/api/command", submit) == receipt
        assert counts(runtime) == retained
        fresh = api(server, "POST", "/api/command", {**submit, "id": "corrected-line"})["refs"]["execution"]
        assert fresh != execution
        assert saved_text(server, fresh)["value"] == {"kind": "text", "value": "end"}
        assert saved_text(server, execution) == expected and inspect(server, execution)["body"] == body
        assert counts(runtime) == (retained[0], retained[1] + 1) and not trace.paths and not provider.calls


def test_absent_line_is_not_a_trailing_record(tmp_path, monkeypatch):
    with serving(tmp_path / "workspace") as server:
        runtime = server.runtime
        root = page(runtime)
        capture = runtime.sources.retain(b"before\r\na\r\n\rnext\nafter", selection={"start": 8, "end": 17})
        nodes, _, _ = readers(runtime, root, capture, 2)
        baseline = counts(runtime)
        traffic = record_requests(server)
        trace = Trace(runtime, monkeypatch)
        assert preview(server, nodes["line"])["value"] == json_value({"start": 3, "end": 3})
        assert preview(server, nodes["excerpt"])["value"] == {"kind": "text", "value": ""}
        edit(runtime, root, [{"kind": "settings", "child": "line", "settings": line_settings(capture, 4)}])
        for node in (nodes["line"], nodes["excerpt"]):
            assert preview(server, node, 400)["error"]["code"] == "invalid_selection"
        assert traffic == [("POST", "/api/evaluate")] * 4
        assert counts(runtime) == baseline and not trace.paths


def test_line_limits_and_strict_number(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        capture = runtime.sources.retain(("\n" * 1024 + "🚀\u2028z\r\nlast").encode())
        empty = runtime.sources.retain(b"not empty", selection={"start": 2, "end": 2})
        oversized = runtime.sources.retain(b"a\n" + b"x" * (MAX_BYTES - 2))
        trace = Trace(runtime, monkeypatch)

        def locate(ref, number):
            inputs = {key: observation(value) for key, value in line_settings(ref, number).items()}
            return execute_line_range(SimpleNamespace(runtime=runtime), inputs)["value"]["value"]

        for number in (None, True, 0, -1, 2.0, "2", {"line": 2}):
            with pytest.raises(ApiError) as error:
                locate(capture, number)
            assert error.value.error["code"] == "invalid_selection"
        assert not trace.source_reads
        assert locate(capture, 1025) == json_value({"start": 1024, "end": 1027})
        assert locate(capture, 1026) == json_value({"start": 1029, "end": 1033})
        for ref, code in ((empty, "invalid_selection"), (oversized, "size_limit")):
            with pytest.raises(ApiError) as error:
                locate(ref, 1)
            assert error.value.error["code"] == code
