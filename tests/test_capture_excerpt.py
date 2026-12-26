"""Select retained Unicode text through an installed graph and a real loopback host."""

from copy import deepcopy
from functools import partial
from hashlib import sha256
from types import SimpleNamespace

import pytest

from plaina import host
from plaina.api import ApiError
from plaina.capture_nodes import capture_definition, excerpt_definition, execute_excerpt
from plaina.definitions import text_definition
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_capture_nodes import Trace, counts, installed_code, json_value, observation, request, source
from test_host import api, inspect, serving
from test_runtime import TEXT, add, binding, command, edit, page, put


FRAGMENT = "A\U0001f680B"
MANIFEST = ("x" * 70000 + FRAGMENT + "yyyyy").encode()
ABSOLUTE = {"start": 70000, "end": 70003}
SAVED = {"start": 69999, "end": 70004}


def settings(capture, interval):
    return {"capture": {"kind": "capture", "value": capture}, "range": json_value(interval)}


def preview(server, node, status=200):
    return api(server, "POST", "/api/evaluate", {"port": {"node": node, "port": "value"},
                                                  "frame": None}, expected=status)


def record_requests(server):
    requests = []

    class Recorder(server.RequestHandlerClass):
        def parse_request(self):
            valid = super().parse_request()
            if valid:
                requests.append((self.command, self.path))
            return valid

    server.RequestHandlerClass = Recorder
    return requests


class ManifestDigest:
    def __init__(self):
        self.calls = []

    def describe(self, operation_id):
        return {"provider_id": "fixture.digest", "operation_id": operation_id, "revision": "v3",
                "inputs": {"manifest": TEXT}, "outputs": {"digest": TEXT},
                "preconditions": {"type": "object"},
                "execution": {"behavior": "explicit", "effects": ["local_commit"]},
                "capabilities": {"inspect": False, "cancel": False}}

    def invoke(self, request):
        self.calls.append(deepcopy(request))
        manifest = request["inputs"]["manifest"]["value"]["value"]
        digest = sha256(manifest.encode()).hexdigest()
        return {**{key: request[key] for key in ("provider_id", "operation_id", "invocation_id")},
                "revision": "report-1", "handle": None, "status": "succeeded", "error": None,
                "outputs": {"digest": observation({"kind": "text", "value": digest})}}


def test_read_large_manifest_excerpt_after_reopen(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    path = tmp_path / "manifest.txt"
    path.write_bytes(MANIFEST)
    provider = ManifestDigest()
    operation = ExternalOperation(provider, "digest")
    monkeypatch.setattr(host, "open_workspace", partial(open_workspace, capabilities={"report": operation}))
    with serving(workspace) as server:
        runtime = server.runtime
        root = page(runtime)
        file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
        whole = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
        selected = command(runtime, "source.capture", {"file": file, "selection": SAVED})["refs"]["capture"]
        capture_code = installed_code(runtime, root, "plaina.capture_nodes")
        text_code = installed_code(runtime, root, "plaina.text")
        report_code = installed_code(runtime, root, "plaina.external_nodes")
        excerpt = put(runtime, excerpt_definition(capture_code))
        suffix = put(runtime, text_definition(text_code))
        join = put(runtime, text_definition(text_code, "join"))
        report = put(runtime, external_definition(report_code, operation, "report"))
        reader = put(runtime, capture_definition(capture_code, "text"))
        nodes = edit(runtime, root, [
            add("whole", reader, {"capture": {"kind": "capture", "value": whole}}),
            add("fragment", excerpt, settings(whole, ABSOLUTE)),
            add("suffix", suffix, initial={"text": "!"}), add("join", join),
            add("report", report, {"preconditions": json_value({})}),
            binding(("fragment", "value"), ("join", "parts")),
            binding(("suffix", "value"), ("join", "parts"), order=1),
            binding(("join", "value"), ("report", "in.manifest")),
        ])["refs"]
        suffix_revision = runtime.inspect(nodes["suffix"])["body"]["state_revision"]
        baseline = counts(runtime)
    path.unlink()

    digest = sha256(MANIFEST).hexdigest()
    joined = {"kind": "text", "value": FRAGMENT + "!"}
    joined_digest = sha256(b"A\xf0\x9f\x9a\x80B!").hexdigest()
    with serving(workspace) as server:
        runtime = server.runtime
        assert preview(server, nodes["whole"], 413)["error"]["code"] == "size_limit"
        trace = Trace(runtime, monkeypatch)
        traffic = record_requests(server)
        expected = {"value": joined, "sources": [source("capture", whole, digest, ABSOLUTE),
                    {"kind": "definition", **excerpt},
                    {"kind": "state", "ref": nodes["suffix"], "revision": suffix_revision},
                    {"kind": "definition", **suffix}, {"kind": "definition", **join}]}
        assert preview(server, nodes["join"]) == expected
        assert traffic == [("POST", "/api/evaluate")]
        assert trace.source_reads == [{"kind": "capture", "capture": whole, "selection": ABSOLUTE}]
        assert trace.paths == [] and provider.calls == [] and counts(runtime) == baseline

        def change(interval):
            edit(runtime, root, [{"kind": "settings", "child": "fragment",
                                  "settings": settings(selected, interval)}])

        trace.clear()
        change({"start": 1, "end": 6})
        assert preview(server, nodes["join"], 400)["error"]["code"] == "invalid_selection"
        assert trace.source_reads == []
        change({"start": 1, "end": 4})
        expected["sources"][0] = source("capture", selected, digest, ABSOLUTE)
        assert preview(server, nodes["join"]) == expected
        assert trace.source_reads == [{"kind": "capture", "capture": selected, "selection": ABSOLUTE}]
        assert provider.calls == [] and counts(runtime) == baseline

        submit = request(runtime, nodes["report"], "digest-once")
        receipt = api(server, "POST", "/api/command", submit)
        execution = receipt["refs"]["execution"]
        body = inspect(server, execution)["body"]
        assert body["definition"] == report and body["status"] == "succeeded"
        consumed = body["inputs"]["in.manifest"]
        retained = consumed["sources"][-1]["ref"]
        assert retained not in (selected, whole)
        assert consumed == {"value": joined, "sources": expected["sources"] + [
            source("capture", retained, joined_digest, None)]}
        assert provider.calls == [{"provider_id": "fixture.digest", "operation_id": "digest",
                                   "invocation_id": execution["object"], "expected_revision": "v3",
                                   "inputs": {"manifest": consumed}, "preconditions": {}}]
        evidence = body["outputs"]["evidence"]
        result = evidence["value"]["value"]
        assert result["request"] == provider.calls[0] and result["native"]["revision"] == "report-1"
        assert result["native"]["outputs"] == {"digest": observation({"kind": "text", "value": joined_digest})}
        assert evidence["sources"] == consumed["sources"] + [{"kind": "definition", **report}]
        assert traffic.count(("POST", "/api/command")) == 1 and trace.paths == []
        change({"start": 5, "end": 5})
        after = counts(runtime)
        assert after == (baseline[0] + 1, 1)

    with serving(workspace) as server:
        traffic = record_requests(server)
        assert preview(server, nodes["fragment"]) == {"value": {"kind": "text", "value": ""}, "sources": [
            source("capture", selected, digest, {"start": 70004, "end": 70004}), {"kind": "definition", **excerpt}]}
        assert inspect(server, execution)["body"] == body
        assert inspect(server, retained)["body"]["derived_from"] == [selected]
        assert api(server, "POST", "/api/read", {"kind": "capture", "capture": retained}) == {
            "value": joined, "sources": [source("capture", retained, joined_digest, None)]}
        assert api(server, "POST", "/api/read", {"kind": "execution_output", "execution": execution,
                                                  "port": "evidence"}) == evidence
        assert traffic == [("POST", path) for path in ("/api/evaluate", "/api/inspect", "/api/inspect",
                                                     "/api/read", "/api/read")]
        assert counts(server.runtime) == after and len(provider.calls) == 1
        traffic.clear()
        assert api(server, "POST", "/api/command", submit) == receipt
        assert traffic == [("POST", "/api/command")]
        assert counts(server.runtime) == after and len(provider.calls) == 1


def test_excerpt_rejects_bad_inputs_and_oversized_observations(tmp_path, monkeypatch):
    with open_workspace(tmp_path) as runtime:
        capture = runtime.sources.retain(MANIFEST)
        trace = Trace(runtime, monkeypatch)

        def reject(ref, interval, code="invalid_selection", sources=None):
            inputs = {key: observation(value) for key, value in settings(ref, interval).items()}
            inputs["range"]["sources"] = sources or []
            with pytest.raises(ApiError) as failure:
                execute_excerpt(SimpleNamespace(runtime=runtime), inputs)
            assert failure.value.error == {"code": code, "message": "Capture adapter rejected: " + code,
                                          "refs": [], "evidence": []}

        for malformed in (None, {"start": 0}, {**ABSOLUTE, "extra": 0}, {"start": False, "end": 1},
                          {"start": 0, "end": 1.0}, {"start": -1, "end": 0}, {"start": 2, "end": 1}):
            reject(capture, malformed)
        reject({**capture, "workspace": "foreign"}, ABSOLUTE, "missing_reference")
        reject({**capture, "object": "capture-missing"}, ABSOLUTE, "capture_missing")
        reject(capture, ABSOLUTE, "size_limit", [{"kind": "state", "ref": capture, "revision": "z" * 65536}])
        assert trace.source_reads == []
        reject(capture, {"start": 70008, "end": 70009})
        reject(capture, {"start": 0, "end": 65535}, "size_limit")
        assert trace.paths == [] and counts(runtime) == (1, 0)
