import hashlib
import json

import pytest

from plaina.api import (ApiError, Command, decode, detached, encode, require_capabilities,
                        validate_record, validate_schema)
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from test_runtime import (EMPTY_STATE, JSON, TEXT, MemorySources, add, binding, command,
                          definition, edit, page, port, put, saved, submit)


@pytest.mark.parametrize("data", [b'{"x":NaN}', b'{"x":Infinity}', b'{"x":1,"x":2}',
    b'"\xff"', b'"\\ud800"', b'{'])
def test_strict_codec_rejects_nonfinite_duplicate_and_invalid_utf8(data):
    with pytest.raises(ApiError):
        decode(data)


def test_records_are_detached_and_unknown_fields_refused():
    command_record = Command("one", "composition.create", {"name": "Research"})
    encoded = encode(command_record)
    assert decode(encoded, "Command") == {"id": "one", "op": "composition.create", "args": {"name": "Research"}}
    copy = command_record.to_dict()
    copy["args"]["name"] = "Other"
    assert command_record.args["name"] == "Research"
    with pytest.raises(ApiError):
        decode(b'{"id":"one","op":"composition.create","args":{"name":"x","extra":1}}', "Command")


@pytest.mark.parametrize("change", ["missing_execution", "unknown_effect", "read_inference",
    "pure_commit", "invalid_initial", "unknown_schema", "bad_port", "many_output"])
def test_declaration_rejected_before_source_or_user_code(tmp_path, change):
    sources = MemorySources()
    with open_workspace(tmp_path, sources=sources) as runtime:
        source = b'raise RuntimeError("must not execute")'
        body = {"ports": [port("value")], "defaults": {}, "state": detached(EMPTY_STATE),
                "execution": {"behavior": "pure", "effects": []},
                "implementation": {"kind": "python", "code": {
                    "source": sources.retain(source), "sha256": hashlib.sha256(source).hexdigest(),
                    "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64, "entrypoint": "execute"}}}
        if change == "missing_execution": del body["execution"]
        if change == "unknown_effect": body["execution"]["effects"] = ["network_write"]
        if change == "read_inference": body["execution"] = {"behavior": "read", "effects": ["inference"]}
        if change == "pure_commit": body["execution"]["effects"] = ["local_commit"]
        if change == "invalid_initial": body["state"]["initial"] = {"unexpected": 1}
        if change == "unknown_schema": body["state"]["schema"]["unevaluatedProperties"] = False
        if change == "bad_port": body["ports"][0]["mode"] = "stream"
        if change == "many_output": body["ports"][0]["cardinality"] = "many"
        before = sources.reads
        result = runtime.invoke({"id": "bad", "op": "definition.put", "args": {"body": body}})
        assert result["disposition"] == "rejected"
        if change == "many_output":
            assert result["error"]["code"] == "unsupported_operation"
        else:
            assert result["error"]["code"] in ("invalid_declaration", "unsupported_schema")
        assert sources.reads == before


def test_schema_nested_local_refs_conditionals_and_strict_keyword_boundaries():
    schema = {"type": "object", "required": ["items"], "additionalProperties": False,
        "$defs": {"item": {"oneOf": [{"type": "string", "pattern": "^[a-z]+$"}, {"const": None}]}},
        "properties": {"items": {"type": "array", "minItems": 1, "maxItems": 2,
                                 "items": {"$ref": "#/$defs/item"}}}}
    validate_schema(schema, {"items": ["alpha", None]})
    for value in ({"items": []}, {"items": ["A"]}, {"items": [True]}, {"items": ["a"], "extra": 1}):
        with pytest.raises(ApiError): validate_schema(schema, value)
    with pytest.raises(ApiError): validate_schema({"type": "object", "format": "unknown"}, {})
    with pytest.raises(ApiError): validate_schema({"$ref": "https://example.invalid/schema"}, {})
    with pytest.raises(ApiError): validate_schema({"const": 1}, True)


def test_pure_composition_cannot_understate_explicit_child(tmp_path):
    sources = MemorySources()
    with open_workspace(tmp_path, sources=sources) as runtime:
        child = definition(runtime, sources, 'def execute(context, inputs): return {}',
            [port("run", "in", action=True)], "explicit", ["inference"])
        body = {"ports": [], "defaults": {}, "state": EMPTY_STATE,
            "execution": {"behavior": "pure", "effects": []}, "implementation": {
            "kind": "composition", "children": [{"key": "child", "definition": child, "settings": {}}],
            "bindings": [], "actions": [], "exposed": {}}}
        result = runtime.invoke({"id": "wrapper", "op": "definition.put", "args": {"body": body}})
        assert result["error"]["code"] == "invalid_declaration"


def test_source_digest_checked_before_adoption(tmp_path):
    sources = MemorySources()
    with open_workspace(tmp_path, sources=sources) as runtime:
        capture = sources.retain(b'def execute(context, inputs): return {}')
        body = text_definition({"source": capture, "sha256": "0" * 64,
            "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64, "entrypoint": "execute"})
        result = runtime.invoke({"id": "wrong-source", "op": "definition.put", "args": {"body": body}})
        assert result["error"]["code"] == "integrity_error"


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("capture", ["missing", "different", "foreign", "substituted_observation"])
def test_each_declared_source_is_verified_even_with_cached_code(tmp_path, warm, capture):
    from copy import deepcopy

    class Captures(MemorySources):
        def read(self, request):
            ref = request["capture"]
            if ref["workspace"] != self.workspace:
                raise ApiError("missing_reference", "Foreign capture", [ref])
            if ref["object"] not in self.data:
                raise ApiError("capture_missing", "Missing capture", [ref])
            return super().read(request)

    sources = Captures()
    with open_workspace(tmp_path, sources=sources) as runtime:
        source = b'def execute(context, inputs): return {"value":{"kind":"text","value":"alpha"}}'
        code = {"source": sources.retain(source), "sha256": hashlib.sha256(source).hexdigest(),
                "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64,
                "entrypoint": "execute"}
        body = {"ports": [port("value")], "defaults": {}, "state": EMPTY_STATE,
                "execution": {"behavior": "pure", "effects": []},
                "implementation": {"kind": "python", "code": code}}
        if warm:
            accepted = put(runtime, body)
            node = edit(runtime, page(runtime), [add("original", accepted)])["refs"]["original"]
            assert runtime.evaluate({"node": node, "port": "value"})["value"]["value"] == "alpha"
        changed = deepcopy(body)
        if capture == "different":
            ref = sources.retain(source.replace(b"alpha", b"beta"))
        else:
            ref = {"workspace": "foreign" if capture == "foreign" else sources.workspace,
                   "object": "unavailable"}
        changed["implementation"]["code"]["source"] = ref
        if capture == "substituted_observation":
            # A source port returning alpha bytes for another capture still breaks provenance.
            original_read = sources.read
            sources.read = lambda request: original_read({"capture": code["source"]})
        result = runtime.invoke({"id": "invalid-capture", "op": "definition.put", "args": {"body": changed}})
        assert result["disposition"] == "rejected"
        assert result["error"]["code"] == {"missing": "capture_missing", "foreign": "missing_reference",
            "different": "integrity_error", "substituted_observation": "integrity_error"}[capture]
        if warm:
            assert runtime.evaluate({"node": node, "port": "value"})["value"]["value"] == "alpha"


@pytest.mark.parametrize("writers", ["two_exposures", "duplicate_exposure", "binding_and_exposure"])
def test_conflicting_exposed_input_writers_are_rejected(tmp_path, writers):
    sources = MemorySources()
    with open_workspace(tmp_path, sources=sources) as runtime:
        leaf = definition(runtime, sources, 'def execute(context, inputs): return {"value":inputs["input"]}',
                          [port("input", "in"), port("value")])
        producer = definition(runtime, sources,
            'def execute(context, inputs): return {"value":{"kind":"text","value":"bound"}}', [port("value")])
        entry = {"source": {"child": "leaf", "port": "input"}, "read": "current", "gate": None}
        exposed = {"first": [entry], "value": [{"source": {"child": "leaf", "port": "value"},
                                               "read": "current", "gate": None}]}
        if writers == "two_exposures":
            exposed["second"] = [entry]
        if writers == "duplicate_exposure":
            exposed["first"].append(entry)
        bindings = [binding(("producer", "value"), ("leaf", "input"))["binding"]] if writers == "binding_and_exposure" else []
        body = {"ports": [port("first", "in"), port("second", "in"), port("value")],
                "defaults": {"first": {"kind": "text", "value": "FIRST"},
                             "second": {"kind": "text", "value": "SECOND"}},
                "state": EMPTY_STATE, "execution": {"behavior": "pure", "effects": []},
                "implementation": {"kind": "composition", "children": [add("leaf", leaf)["child"],
                    add("producer", producer)["child"]], "bindings": bindings, "actions": [], "exposed": exposed}}
        result = runtime.invoke({"id": "ambiguous", "op": "definition.put", "args": {"body": body}})
        assert result["disposition"] == "rejected"
        assert result["error"]["code"] == "invalid_declaration"


def test_same_module_globals_are_shared_but_declared_cells_are_independent(tmp_path):
    import subprocess
    import sys
    sources = MemorySources()
    with open_workspace(tmp_path, sources=sources) as runtime:
        leaf = definition(runtime, sources, '''
counter = 0
def execute(context, inputs):
    global counter
    counter += 1
    return {"value":{"kind":"json", "value":counter}}
''', [port("run", "in", action=True), port("value", schema=JSON)], "explicit", ["local_commit"],
        state={"schema": {"type": "object", "required": ["items"], "properties": {
            "items": {"type": "array", "items": {"type": "string"}}}, "additionalProperties": False},
            "initial": {"items": []}})
        root = page(runtime)
        refs = edit(runtime, root, [add("a", leaf), add("b", leaf)])["refs"]
        assert saved(runtime, submit(runtime, refs["a"], "a1"))["value"]["value"] == 1
        assert saved(runtime, submit(runtime, refs["b"], "b1"))["value"]["value"] == 2
        command(runtime, "state.compare_set", {"instance": refs["a"], "expected_revision": "s0",
            "value": {"items": ["owned by a"]}})
        assert runtime.read({"kind": "state_current", "instance": refs["b"]})["value"]["value"] == {"items": []}
    request = {"id": "fresh-host", "op": "execution.submit", "args": {
        "target": {"node": refs["a"], "port": "run"}, "expected_definition": leaf["revision"],
        "inputs": {}, "parent": None}}
    script = '''
import json, sys
from plaina.runtime import open_workspace
with open_workspace(sys.argv[1]) as runtime:
    receipt=runtime.invoke(json.loads(sys.argv[2]))
    print(json.dumps(runtime.read({"kind":"execution_output","execution":receipt["refs"]["execution"],"port":"value"})))
    print(json.dumps(runtime.read({"kind":"state_current","instance":json.loads(sys.argv[3])})))
'''
    process = subprocess.run([sys.executable, "-c", script, str(tmp_path), json.dumps(request), json.dumps(refs["a"])],
                             capture_output=True, text=True, timeout=20)
    assert process.returncode == 0, process.stderr
    values = [json.loads(line)["value"]["value"] for line in process.stdout.splitlines()]
    assert values == [1, {"items": ["owned by a"]}]


def test_capability_negotiation_and_unsupported_requests(tmp_path):
    with open_workspace(tmp_path) as runtime:
        with pytest.raises(ApiError): require_capabilities(runtime, "0" * 64)
        with pytest.raises(ApiError): require_capabilities(runtime, runtime.describe()["interface_sha256"], ["work.wake"])
        for operation in ("stream.open", "execution.steer", "work.wake", "effect.commit"):
            receipt = runtime.invoke({"id": operation, "op": operation, "args": {}})
            assert receipt["error"]["code"] == "unsupported_operation"


def test_incompatible_adoption_and_cycle_leave_the_prior_graph_intact(tmp_path):
    from test_runtime import core
    sources = MemorySources()
    with open_workspace(tmp_path / "w", sources=sources) as runtime:
        root, refs = core(runtime, sources, tmp_path / "sink.txt")
        before = runtime.inspect(root)
        old = runtime.inspect(refs["a"])["body"]["definition"]
        changed = runtime.inspect(old["ref"])["body"]
        changed["state"] = {"schema": {"type": "object", "required": ["number"],
            "additionalProperties": False, "properties": {"number": {"type": "integer"}}}, "initial": {"number": 0}}
        replacement = put(runtime, changed)
        receipt = runtime.invoke({"id": "incompatible", "op": "graph.edit", "args": {
            "composition": root, "expected_revision": before["body"]["graph_revision"],
            "edits": [{"kind": "adopt", "child": "a", "definition": replacement}]}})
        assert receipt["error"]["code"] == "invalid_state"
        assert runtime.inspect(root)["body"] == before["body"]
        assert runtime.inspect(refs["a"])["body"]["definition"] == old
        receipt = runtime.invoke({"id": "cycle", "op": "graph.edit", "args": {
            "composition": root, "expected_revision": before["body"]["graph_revision"],
            "edits": [binding(("join", "value"), ("join", "parts"), 2)]}})
        assert receipt["error"]["code"] == "invalid_declaration"
        assert runtime.inspect(root)["body"] == before["body"]


def test_pure_leaf_cannot_submit_through_the_public_runtime(tmp_path):
    sources = MemorySources()
    with open_workspace(tmp_path / "w", sources=sources) as runtime:
        pure = definition(runtime, sources, '''
def execute(context, inputs):
    result=context.runtime.invoke({"id":"implicit","op":"composition.create","args":{"name":"side effect"}})
    return {"value":{"kind":"text","value":result["error"]["code"]}}
''', [port("value")])
        ref = edit(runtime, page(runtime), [add("pure", pure)])["refs"]["pure"]
        assert runtime.evaluate({"node": ref, "port": "value"})["value"]["value"] == "activation_required"


def test_changed_host_artifact_is_refused_before_loading_old_code(tmp_path, monkeypatch):
    import importlib
    module = importlib.import_module("plaina.runtime")
    sources = MemorySources()
    marker = tmp_path / "loaded.txt"
    with open_workspace(tmp_path / "w", sources=sources) as runtime:
        leaf = definition(runtime, sources, 'from pathlib import Path\nPath(' + repr(str(marker)) + ').write_text("loaded")\n'
            + 'def execute(context, inputs): return {"value":{"kind":"text","value":"old"}}', [port("value")])
        node = edit(runtime, page(runtime), [add("leaf", leaf)])["refs"]["leaf"]
        monkeypatch.setattr(module, "_installed_artifact", lambda: "f" * 64)
        result = runtime.evaluate({"node": node, "port": "value"})
        assert result["error"]["code"] == "invalid_version"
        assert not marker.exists()
