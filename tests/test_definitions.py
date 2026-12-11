from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import inspect
import json
import os
import sqlite3
import subprocess
import sys
import threading
from types import ModuleType

import pytest

from plaina.api import (ApiError, Command, decode, detached, encode, require_capabilities,
                        validate_record, validate_schema)
from plaina import definitions
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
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


def retained_python(runtime, root, source, *, name="leaf.py", state=None):
    """Publish authored UTF-8 bytes through real FileStore commands."""
    assert isinstance(runtime.sources, FileStore)
    file = command(runtime, "file.create", {"owner": root, "relative_path": name,
        "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    code = {"source": capture, "sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
        "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64, "entrypoint": "execute"}
    leaf = put(runtime, {"ports": [port("run", "in", action=True), port("value", schema=JSON)],
        "defaults": {}, "state": state or EMPTY_STATE,
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {"kind": "python", "code": code}})
    return leaf, code


def execution_rows(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return [json.loads(row[0]) for row in db.execute("SELECT body FROM objects WHERE kind='execution'")]


def test_retained_dataclass_module_identity_lifetime_and_saved_output(tmp_path):
    workspace, attempts = tmp_path / "workspace", tmp_path / "initializations.txt"
    source = '''from __future__ import annotations
from dataclasses import asdict, dataclass, fields
from pathlib import Path
import sys
from typing import ClassVar

with Path(ATTEMPTS).open("a", encoding="utf-8") as stream:
    stream.write("initialized\\n")

@dataclass
class Parcel:
    name: str
    count: int
    unit: ClassVar[str] = "pieces"

def execute(context, inputs):
    module = sys.modules[__name__]
    assert module.__dict__ is globals() and module.Parcel is Parcel
    return {"value": {"kind": "json", "value": {
        "item": asdict(Parcel("bolts", 3)), "fields": [field.name for field in fields(Parcel)],
        "unit": Parcel.unit, "owns_class": module.Parcel is Parcel}}}
'''.replace("ATTEMPTS", repr(str(attempts)))
    expected = {"kind": "json", "value": {"item": {"name": "bolts", "count": 3},
        "fields": ["name", "count"], "unit": "pieces", "owns_class": True}}
    state = {"schema": {"type": "object", "required": ["items"], "additionalProperties": False,
        "properties": {"items": {"type": "array", "items": {"type": "string"}}}}, "initial": {"items": []}}
    with open_workspace(workspace) as runtime:
        root = page(runtime)
        leaf, code = retained_python(runtime, root, source, state=state)
        key = (code["sha256"], code["artifact_sha256"])
        name = "_plaina_leaf_" + "_".join(key)
        refs = edit(runtime, root, [add("a", leaf), add("b", leaf)])["refs"]
        assert not attempts.exists() and name not in sys.modules and key not in definitions._MODULES
        assert execution_rows(runtime) == []
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            assert db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?", key).fetchall() == [
                (source.encode("utf-8"),)]
        assert runtime.evaluate({"node": refs["a"], "port": "value"}) == {
            "value": expected, "sources": [{"kind": "definition", **leaf}]}
        module = sys.modules[name]
        decorated = module.Parcel
        assert decorated.__module__ == name and inspect.getmodule(decorated) is module
        assert list(inspect.signature(decorated).parameters) == ["name", "count"]
        assert definitions._MODULES[key] is module
        for node in (refs["a"], refs["b"], refs["a"]):
            assert runtime.evaluate({"node": node, "port": "value"})["value"] == expected
            assert sys.modules[name] is module and module.Parcel is decorated
        command(runtime, "state.compare_set", {"instance": refs["a"], "expected_revision": "s0",
            "value": {"items": ["owned by a"]}})
        assert runtime.read({"kind": "state_current", "instance": refs["b"]})["value"]["value"] == {"items": []}
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            cells = {row[0]: json.loads(row[1]) for row in db.execute(
                "SELECT object_id,body FROM cells WHERE kind='state'")}
            assert cells[refs["a"]["object"]] == {"items": ["owned by a"]}
            assert cells[refs["b"]["object"]] == {"items": []}
        assert execution_rows(runtime) == [] and attempts.read_text() == "initialized\n"
        receipt = submit(runtime, refs["a"], "retain-dataclass-output")
        original = saved(runtime, receipt)
        assert original == {"value": expected, "sources": [{"kind": "definition", **leaf}]}
        rows = execution_rows(runtime)
        assert len(rows) == 1 and rows[0]["status"] == "succeeded"
        assert rows[0]["outputs"] == {"value": original}
        output_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
        assert attempts.read_text() == "initialized\n"

    script = '''
import inspect, json, sys
from plaina.runtime import open_workspace
workspace, request, node, name, original = json.loads(sys.argv[1])
assert name not in sys.modules
with open_workspace(workspace) as runtime:
    saved = runtime.read(request)
    assert saved == original
    assert name not in sys.modules, "Reading saved output must not initialize the leaf"
    current = runtime.evaluate({"node": node, "port": "value"})
    assert current == original
    module = sys.modules[name]
    assert module.Parcel.__module__ == name and inspect.getmodule(module.Parcel) is module
    print(json.dumps({"saved": saved, "current": current}))
'''
    process = subprocess.run([sys.executable, "-B", "-c", script, json.dumps([
        str(workspace), output_request, refs["a"], name, original])],
        capture_output=True, text=True, timeout=20,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert process.returncode == 0, process.stderr
    assert json.loads(process.stdout) == {"saved": original, "current": original}
    assert attempts.read_text() == "initialized\ninitialized\n"
    assert sys.modules[name] is module and module.Parcel is decorated


@pytest.mark.parametrize("registration", ["absent", "prior", "replacement"])
def test_failed_initialization_cleans_owned_registration_and_can_recover(tmp_path, monkeypatch, registration):
    attempts, ready = tmp_path / "attempts.txt", tmp_path / "ready"
    source = '''from pathlib import Path
import sys
from types import ModuleType

assert sys.modules[__name__].__dict__ is globals()
with Path(ATTEMPTS).open("a", encoding="utf-8") as stream:
    stream.write("owned\\n")
if not Path(READY).exists():
    if REPLACE:
        sys.modules[__name__] = ModuleType(__name__ + "_replacement")
    raise RuntimeError("private initialization detail")

def execute(context, inputs):
    return {"value": {"kind": "json", "value": "recovered"}}
'''.replace("ATTEMPTS", repr(str(attempts))).replace("READY", repr(str(ready))).replace(
        "REPLACE", repr(registration == "replacement"))
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        good, good_code = retained_python(runtime, root,
            f'# {tmp_path}\ndef execute(context, inputs): return {{"value":{{"kind":"json","value":"good"}}}}',
            name="good.py")
        leaf, code = retained_python(runtime, root, source)
        refs = edit(runtime, root, [add("good", good), add("leaf", leaf)])["refs"]
        assert runtime.evaluate({"node": refs["good"], "port": "value"})["value"]["value"] == "good"
        good_key = (good_code["sha256"], good_code["artifact_sha256"])
        good_module = definitions._MODULES[good_key]
        key = (code["sha256"], code["artifact_sha256"])
        name = "_plaina_leaf_" + "_".join(key)
        prior = ModuleType(name)
        if registration == "prior":
            monkeypatch.setitem(sys.modules, name, prior)
        assert not attempts.exists()

        def check_cleanup(count):
            assert attempts.read_text() == "owned\n" * count
            assert key not in definitions._MODULES
            if registration == "absent":
                assert name not in sys.modules
            elif registration == "prior":
                assert sys.modules[name] is prior
            else:
                assert sys.modules[name].__name__ == name + "_replacement"
            assert definitions._MODULES[good_key] is good_module
            assert sys.modules[good_module.__name__] is good_module

        failure = runtime.evaluate({"node": refs["leaf"], "port": "value"})
        assert failure["error"]["code"] == "invalid_result" and "value" not in failure
        assert failure["error"]["message"] == "Trusted Python evaluation did not return a result"
        check_cleanup(1)
        assert execution_rows(runtime) == []
        receipt = submit(runtime, refs["leaf"], "failed-initialization")
        rows = execution_rows(runtime)
        assert len(rows) == 1 and rows[0]["status"] == "failed" and rows[0]["outputs"] is None
        assert rows[0]["error"]["code"] == "interrupted"
        assert rows[0]["error"]["message"] == "Trusted Python leaf did not return a result"
        assert "private initialization detail" not in json.dumps([failure, receipt, rows])
        assert saved(runtime, receipt)["error"]["code"] == "execution_unsuccessful"
        check_cleanup(2)
        ready.write_text("Explicitly allow the next initialization", encoding="utf-8")
        assert runtime.evaluate({"node": refs["leaf"], "port": "value"})["value"] == {
            "kind": "json", "value": "recovered"}
        successful = definitions._MODULES[key]
        assert sys.modules[name] is successful and successful is not prior
        assert successful.execute.__globals__ is successful.__dict__
        assert attempts.read_text() == "owned\n" * 3
        assert runtime.evaluate({"node": refs["leaf"], "port": "value"})["value"]["value"] == "recovered"
        assert attempts.read_text() == "owned\n" * 3
        assert execution_rows(runtime) == rows  # Recovery does not rewrite failed evidence.


@pytest.mark.parametrize("exception", ["SyntaxError", "UnicodeError", "SystemExit"])
def test_initialization_cleanup_preserves_existing_exception_paths(tmp_path, exception):
    source = (f'# {tmp_path}\nimport sys\n'
        'assert sys.modules[__name__].__dict__ is globals()\n'
        f'raise {exception}("private initialization detail")\n')
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf, code = retained_python(runtime, root, source)
        node = edit(runtime, root, [add("leaf", leaf)])["refs"]["leaf"]
        key = (code["sha256"], code["artifact_sha256"])
        name = "_plaina_leaf_" + "_".join(key)
        if exception == "SystemExit":
            # Trusted code may exit the host; cleanup must still run before propagation.
            with pytest.raises(SystemExit, match="private initialization detail"):
                runtime.evaluate({"node": node, "port": "value"})
        else:
            result = runtime.evaluate({"node": node, "port": "value"})
            assert result["error"]["code"] == "invalid_declaration"
            assert result["error"]["message"] == "Retained Python source cannot be loaded"
        assert name not in sys.modules and key not in definitions._MODULES
        assert execution_rows(runtime) == []


def test_concurrent_first_load_publishes_only_one_initialized_module(tmp_path, monkeypatch):
    entered, release, second_acquire = threading.Event(), threading.Event(), threading.Event()
    boundary = ModuleType("retained_initialization_boundary")
    boundary.entered, boundary.release = entered, release
    monkeypatch.setitem(sys.modules, boundary.__name__, boundary)
    lock = definitions._MODULE_LOCK

    class ObservedLock:
        """Observe contention while retaining the real loader lock."""
        def __enter__(self):
            if entered.is_set():
                second_acquire.set()
            lock.acquire()

        def __exit__(self, *exc):
            lock.release()

    monkeypatch.setattr(definitions, "_MODULE_LOCK", ObservedLock())
    attempts = tmp_path / "initializations.txt"
    source = '''from pathlib import Path
import sys
from retained_initialization_boundary import entered, release

assert sys.modules[__name__].__dict__ is globals()
with Path(ATTEMPTS).open("a", encoding="utf-8") as stream:
    stream.write("initialized\\n")
entered.set()
assert release.wait(10), "Test did not release initialization"
initialized = True

def execute(context, inputs):
    return {"value": {"kind": "json", "value": initialized}}
'''.replace("ATTEMPTS", repr(str(attempts)))
    with open_workspace(tmp_path / "workspace") as runtime:
        root = page(runtime)
        leaf, code = retained_python(runtime, root, source)
        refs = edit(runtime, root, [add("a", leaf), add("b", leaf)])["refs"]
        key = (code["sha256"], code["artifact_sha256"])
        name = "_plaina_leaf_" + "_".join(key)
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(runtime.evaluate, {"node": refs["a"], "port": "value"})
            try:
                assert entered.wait(10)
                initializing = sys.modules[name]
                assert key not in definitions._MODULES and not hasattr(initializing, "initialized")
                second = executor.submit(runtime.evaluate, {"node": refs["b"], "port": "value"})
                assert second_acquire.wait(10)
                assert not first.done() and not second.done()
            finally:
                release.set()
            for future in (first, second):
                assert future.result(timeout=10)["value"] == {"kind": "json", "value": True}
        assert definitions._MODULES[key] is initializing and sys.modules[name] is initializing
        assert attempts.read_text() == "initialized\n" and execution_rows(runtime) == []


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
