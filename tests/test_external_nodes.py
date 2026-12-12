"""Public Runtime/FileStore boundaries with deterministic protocol providers.

These fixtures do not establish real provider or model conformance.
"""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
from pathlib import Path
from threading import Event

import pytest

from plaina import external_nodes
from plaina.api import ApiError, detached
from plaina.external_nodes import external_definition
from plaina.external_operations import ExternalOperation
from plaina.runtime import open_workspace
from test_runtime import (TEXT, add, binding, command, definition, edit, page,
                          port, put, saved, submit)


def text(value):
    return {"kind": "text", "value": value}


def json_value(value):
    return {"kind": "json", "value": value}


class Provider:
    def __init__(self, identity="fixture.tool", *, active=False, revision="v1"):
        self.calls = []
        self.reads = []
        self.cancels = []
        self.active = active
        self.phase = "running"
        self.authorized = True
        self.description = {
            "provider_id": identity, "operation_id": "transform", "revision": revision,
            "inputs": {"text": TEXT}, "outputs": {"text": TEXT},
            "preconditions": {"type": "object", "required": ["authorized"],
                              "additionalProperties": False,
                              "properties": {"authorized": {"type": "boolean"}}},
            "execution": {"behavior": "explicit", "effects": ["local_commit"]},
            "capabilities": {"inspect": True, "cancel": True}}

    def describe(self, operation_id):
        assert operation_id == "transform"
        return self.description

    def observation(self, request, status):
        return {**{key: request[key] for key in (
            "provider_id", "operation_id", "invocation_id")},
            "revision": "native-7", "handle": {"job": "job-1"}, "status": status,
            "outputs": {"text": {"value": text("ALPHA BETA"), "sources": []}}
            if status == "succeeded" else None,
            "error": ApiError("conflict", "Native precondition declined").error
            if status == "failed" else None}

    def invoke(self, request):
        self.calls.append(detached(request))
        if not self.authorized or not request["preconditions"]["authorized"]:
            return self.observation(request, "failed")
        response = self.observation(request, "running" if self.active else "succeeded")
        if response["outputs"] is not None:
            response["outputs"]["text"]["value"] = text(request["inputs"]["text"]["value"]["value"].upper())
        return response

    def inspect(self, request):
        self.reads.append(detached(request))
        return self.observation(request, self.phase)

    def cancel(self, request):
        self.cancels.append(detached(request))
        # Request acknowledged while native work remains active.
        return self.observation(request, self.phase)


def code_record(runtime):
    data = Path(external_nodes.__file__).read_bytes()
    return {"source": runtime.sources.retain(data),
            "sha256": hashlib.sha256(data).hexdigest(), "entrypoint": "unused",
            "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64}


def node(runtime, root, operation, key="tool", *, action="invoke", capability="tool"):
    body = external_definition(code_record(runtime), operation, capability, action=action)
    ref = put(runtime, body)
    settings = ({"preconditions": json_value({"authorized": True})}
                if action == "invoke" else {})
    placed = edit(runtime, root, [add(key, ref, settings)])["refs"][key]
    return placed, ref


def evidence(runtime, receipt):
    return saved(runtime, receipt, "evidence")["value"]["value"]


def run(runtime, placed, command_id="run", **inputs):
    return submit(runtime, placed, command_id, inputs)


def test_compatible_tools_use_ordinary_wires_actions_and_captured_evidence(tmp_path):
    class WholeHarness(Provider):
        """A replaceable opaque implementation owns its internal steps."""
        def invoke(self, request):
            self.calls.append(detached(request))
            words = request["inputs"]["text"]["value"]["value"].split()
            report = " ".join(word.upper() for word in words)
            result = self.observation(request, "succeeded")
            result["outputs"]["text"]["value"] = text(report)
            return result

    first, second = Provider(), WholeHarness("fixture.whole-harness")
    operations = {"first": ExternalOperation(first, "transform"),
                  "second": ExternalOperation(second, "transform")}
    with open_workspace(tmp_path, capabilities=operations) as runtime:
        root = page(runtime)
        source = definition(runtime, runtime.sources,
            'def execute(context, inputs):\n'
            '    return {"value": {"kind": "text", "value": "alpha beta"}}\n',
            [port("value")])
        edit(runtime, root, [add("source", source)])
        nodes = {}
        definitions = {}
        for key, operation in operations.items():
            nodes[key], definitions[key] = node(runtime, root, operation, key, capability=key)
            edit(runtime, root, [binding(("source", "value"), (key, "in.text"))])
            preview = runtime.evaluate({"node": nodes[key], "port": "evidence"})
            assert preview["error"]["code"] == "activation_required"
            assert first.calls == second.calls == []
        # One ordinary composition action invokes its child through Runtime's
        # existing captured topology/child-slot path, with no adapter scheduler.
        composition = put(runtime, {
            "ports": [port("run", "in", action=True)], "defaults": {},
            "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
            "execution": {"behavior": "explicit", "effects": ["local_commit"]},
            "implementation": {"kind": "composition", "children": [
                add("source", source)["child"], add("first", definitions["first"], {
                    "preconditions": json_value({"authorized": True})})["child"]],
                "bindings": [binding(("source", "value"), ("first", "in.text"))["binding"]],
                "actions": [{"edge": "entry-first", "source": {"child": "$entry", "port": "run"},
                             "target": {"child": "first", "port": "run"}, "gate": None}],
                "exposed": {}}})
        composed = edit(runtime, root, [add("composed", composition)])["refs"]["composed"]
        parent = run(runtime, composed, "composition-run")
        assert runtime.inspect(parent["refs"]["execution"])["body"]["status"] == "succeeded"
        assert len(first.calls) == 1 and second.calls == []
        receipt = run(runtime, nodes["second"], "second-run")
        result = evidence(runtime, receipt)
        assert result["request"]["provider_id"] == "fixture.whole-harness"
        assert result["request"]["inputs"]["text"]["value"] == text("alpha beta")
        assert result["request"]["inputs"]["text"]["sources"]
        assert result["native"]["status"] == "succeeded"
        assert saved(runtime, receipt, "out.text")["value"] == text("ALPHA BETA")
        assert run(runtime, nodes["second"], "second-run") == receipt
        assert len(second.calls) == 1
        # Caller mutations cannot change the host's fixed name bindings.
        operations["second"] = operations["first"]
        run(runtime, nodes["second"], "second-again")
        assert len(second.calls) == 2 and len(first.calls) == 1
        assert runtime.inspect(definitions["second"]["ref"])["body"]["defaults"]["binding"][
            "value"]["description"]["provider_id"] == "fixture.whole-harness"


def test_binding_revision_and_configuration_changes_only_affect_new_runs(tmp_path):
    entered, release = Event(), Event()

    class BlockingProvider(Provider):
        def invoke(self, request):
            entered.set()
            assert release.wait(10), "Test did not release provider"
            return super().invoke(request)

    old = BlockingProvider()
    new = Provider(revision="v2")
    old_operation, new_operation = ExternalOperation(old, "transform"), ExternalOperation(new, "transform")
    with open_workspace(tmp_path, capabilities={"v1": old_operation, "v2": new_operation}) as runtime:
        root = page(runtime)
        placed, old_definition = node(runtime, root, old_operation, capability="v1")
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(run, runtime, placed, "old-run", **{"in.text": text("alpha beta")})
            try:
                assert entered.wait(10), "Provider was never invoked"
                replacement = put(runtime, external_definition(
                    code_record(runtime), new_operation, "v2"))
                edit(runtime, root, [{"kind": "adopt", "child": "tool", "definition": replacement},
                    {"kind": "settings", "child": "tool", "settings": {
                        "preconditions": json_value({"authorized": False})}}])
            finally:
                release.set()
            prior = pending.result(timeout=10)
        original = evidence(runtime, prior)
        assert original["request"]["expected_revision"] == "v1"
        assert original["request"]["preconditions"] == {"authorized": True}
        execution = runtime.inspect(prior["refs"]["execution"])["body"]
        assert execution["definition"] == old_definition
        later = run(runtime, placed, "new-run", **{"in.text": text("changed draft")})
        assert evidence(runtime, later)["request"]["expected_revision"] == "v2"
        assert evidence(runtime, later)["native"]["status"] == "failed"
        assert evidence(runtime, prior) == original
        assert len(old.calls) == len(new.calls) == 1
        assert new.calls[0]["inputs"]["text"]["value"] == text("changed draft")


def test_missing_or_incompatible_capability_never_invokes(tmp_path):
    expected = ExternalOperation(Provider(), "transform")
    mismatch = Provider("fixture.different")
    for key, capabilities in (("missing", {}), ("wrong-kind", {"tool": object()}),
                              ("mismatch", {"tool": ExternalOperation(mismatch, "transform")})):
        with open_workspace(tmp_path / key, capabilities=capabilities) as runtime:
            root = page(runtime)
            placed, _ = node(runtime, root, expected)
            receipt = run(runtime, placed, **{"in.text": text("alpha beta")})
            assert receipt["error"] is None  # Durable acceptance precedes execution.
            execution = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert execution["status"] != "succeeded"
            assert mismatch.calls == []
            assert saved(runtime, receipt, "evidence")["error"]["code"] == "execution_unsuccessful"


def test_declined_native_precondition_is_saved_without_successful_data(tmp_path):
    provider = Provider()
    provider.authorized = False
    operation = ExternalOperation(provider, "transform")
    with open_workspace(tmp_path, capabilities={"tool": operation}) as runtime:
        placed, _ = node(runtime, page(runtime), operation)
        receipt = run(runtime, placed, **{"in.text": text("alpha beta")})
        result = evidence(runtime, receipt)
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert result["dispatch"] == "observed"
        assert result["native"]["status"] == "failed"
        assert result["native"]["error"]["code"] == "conflict"
        assert saved(runtime, receipt, "out.text")["error"]["code"] == "missing_port"
        assert len(provider.calls) == 1


def test_reopen_retains_unresolved_handle_and_explicit_lifecycle_never_replays(tmp_path):
    provider = Provider(active=True)
    operation = ExternalOperation(provider, "transform")
    with open_workspace(tmp_path, capabilities={"tool": operation}) as runtime:
        root = page(runtime)
        placed, _ = node(runtime, root, operation)
        inspect_node, _ = node(runtime, root, operation, "inspect", action="inspect")
        cancel_node, _ = node(runtime, root, operation, "cancel", action="cancel")
        receipt = run(runtime, placed, **{"in.text": text("alpha beta")})
        original = evidence(runtime, receipt)
        assert original["native"]["status"] == "running"
        assert original["native"]["handle"] == {"job": "job-1"}
    with open_workspace(tmp_path) as runtime:
        assert evidence(runtime, receipt) == original
        assert len(provider.calls) == 1 and provider.reads == provider.cancels == []
        assert runtime.evaluate({"node": inspect_node, "port": "evidence"})["error"][
            "code"] == "activation_required"
    # The host deliberately reattaches the original pinned provider contract.
    with open_workspace(tmp_path, capabilities={"tool": operation}) as runtime:
        assert len(provider.calls) == 1 and provider.reads == provider.cancels == []
        cancelled = run(runtime, cancel_node, "cancel-request", prior=json_value(original))
        cancel_evidence = evidence(runtime, cancelled)
        assert cancel_evidence["native"]["status"] == "running"
        assert len(provider.cancels) == 1
        assert run(runtime, cancel_node, "cancel-request", prior=json_value(original)) == cancelled
        assert len(provider.cancels) == 1
        inspected = run(runtime, inspect_node, "inspect-active", prior=json_value(cancel_evidence))
        assert evidence(runtime, inspected)["native"]["status"] == "running"
        provider.phase = "cancelled"  # Independent provider-owned progression.
        settled = run(runtime, inspect_node, "inspect-settled", prior=json_value(cancel_evidence))
        assert evidence(runtime, settled)["native"]["status"] == "cancelled"
        assert evidence(runtime, receipt) == original
        assert len(provider.calls) == 1 and len(provider.reads) == 2
        assert provider.reads[-1]["invocation_id"] == original["request"]["invocation_id"]
        assert provider.reads[-1]["handle"] == {"job": "job-1"}


def test_lost_response_retains_unknown_and_never_retries_on_reopen(tmp_path):
    class LostResponse(Provider):
        def invoke(self, request):
            self.calls.append(detached(request))
            raise RuntimeError("fake-secret-must-not-be-retained")

    provider = LostResponse()
    operation = ExternalOperation(provider, "transform")
    with open_workspace(tmp_path, capabilities={"tool": operation}) as runtime:
        root = page(runtime)
        placed, _ = node(runtime, root, operation)
        cancel_node, _ = node(runtime, root, operation, "cancel", action="cancel")
        receipt = run(runtime, placed, **{"in.text": text("alpha beta")})
        result = evidence(runtime, receipt)
        assert result["dispatch"] == result["native"]["status"] == "unknown"
        assert result["error"]["code"] == "dispatch_unknown"
        assert "fake-secret" not in str(runtime.inspect(receipt["refs"]["execution"]))
        cancelled = run(runtime, cancel_node, "cancel-without-handle", prior=json_value(result))
        assert saved(runtime, cancelled, "evidence")["error"]["code"] == "execution_unsuccessful"
        cancellation_execution = runtime.inspect(cancelled["refs"]["execution"])["body"]
        assert cancellation_execution["status"] == "interrupted"
        assert cancellation_execution["dispatch"] == "unknown"
        assert cancellation_execution["error"]["code"] == "dispatch_unknown"
        assert provider.cancels == [] and len(provider.calls) == 1
    with open_workspace(tmp_path, capabilities={"tool": operation}) as runtime:
        assert evidence(runtime, receipt) == result
        assert run(runtime, placed, **{"in.text": text("alpha beta")}) == receipt
        assert len(provider.calls) == 1


def test_definition_and_inputs_are_detached_and_typed(tmp_path):
    provider = Provider()
    operation = ExternalOperation(provider, "transform")
    with open_workspace(tmp_path, capabilities={"tool": operation}) as runtime:
        code = code_record(runtime)
        original = deepcopy(code)
        body = external_definition(code, operation, "tool")
        assert code == original
        assert body["execution"]["behavior"] == "explicit"
        assert body["implementation"]["kind"] == "python"
        assert body["defaults"]["binding"]["value"]["description"] == provider.description
        placed, _ = node(runtime, page(runtime), operation)
        bad = runtime.invoke({"id": "invalid-input", "op": "execution.submit", "args": {
            "target": {"node": placed, "port": "run"}, "parent": None,
            "expected_definition": runtime.inspect(placed)["body"]["definition"]["revision"],
            "inputs": {"in.text": json_value(42)}}})
        assert bad["disposition"] == "rejected"
        assert provider.calls == []
        provider.description["capabilities"]["cancel"] = False
        unsupported = ExternalOperation(provider, "transform")
        with pytest.raises(ApiError) as failure:
            external_definition(code, unsupported, "tool", action="cancel")
        assert failure.value.error["code"] == "unsupported_operation"


def test_precondition_local_schema_refs_publish_execute_and_reject_invalid_values(tmp_path):
    provider = Provider()
    provider.description["preconditions"] = {
        "$defs": {"permission": {"type": "boolean"}},
        "type": "object",
        "required": ["authorized"],
        "additionalProperties": False,
        "properties": {"authorized": {"$ref": "#/$defs/permission"}},
    }
    operation = ExternalOperation(provider, "transform")

    with open_workspace(tmp_path, capabilities={"tool": operation}) as runtime:
        root = page(runtime)
        placed, _ = node(runtime, root, operation)
        receipt = run(runtime, placed, **{"in.text": text("alpha beta")})

        assert evidence(runtime, receipt)["native"]["status"] == "succeeded"
        assert provider.calls[0]["preconditions"] == {"authorized": True}

        configured = runtime.invoke({"id": "invalid-precondition", "op": "graph.edit", "args": {
            "composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
            "edits": [{"kind": "settings", "child": "tool", "settings": {
                "preconditions": json_value({"authorized": "not-a-boolean"})}}],
        }})
        assert configured["disposition"] == "accepted"

        invalid = runtime.invoke({"id": "invalid-precondition-run", "op": "execution.submit", "args": {
            "target": {"node": placed, "port": "run"},
            "expected_definition": runtime.inspect(placed)["body"]["definition"]["revision"],
            "parent": None,
            "inputs": {"in.text": text("must not reach provider")},
        }})
        assert invalid["disposition"] == "rejected"
        assert invalid["error"]["code"] == "invalid_result"
        assert len(provider.calls) == 1


def test_capability_access_requires_explicit_behavior_even_in_a_running_frame(tmp_path):
    provider = Provider()
    with open_workspace(tmp_path, capabilities={"tool": provider}) as runtime:
        root = page(runtime)
        source = ('def execute(context, inputs):\n'
                  '    context.capability("tool").invoke({})\n'
                  '    return {"value": {"kind": "text", "value": "unexpected"}}\n')
        pure = definition(runtime, runtime.sources, source, [port("value")])
        read = definition(runtime, runtime.sources, source,
                          [port("run", "in", action=True), port("value")], "read", ["local_read"])
        refs = edit(runtime, root, [add("pure", pure), add("read", read)])["refs"]
        assert runtime.evaluate({"node": refs["pure"], "port": "value"})["error"][
            "code"] == "activation_required"
        receipt = run(runtime, refs["read"])
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "failed"
        assert execution["error"]["code"] == "activation_required"
        assert provider.calls == []
