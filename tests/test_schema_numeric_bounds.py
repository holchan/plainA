"""Exact schema decisions and retained state through an installed runtime."""

from contextlib import closing
from copy import deepcopy
import hashlib
import json
import sqlite3
import sys
import uuid

import pytest

from plaina.api import ApiError, decode, encode, validate_schema
from plaina.runtime import open_workspace
from plaina.sources import FileStore


N = 10**1000


def decision(schema, value, accepted):
    schema_before, value_before = deepcopy(schema), deepcopy(value)
    schema_bytes, value_bytes = encode(schema), encode(value)
    if accepted:
        assert validate_schema(schema, value) is None
    else:
        with pytest.raises(ApiError) as caught:
            validate_schema(schema, value)
        assert caught.value.error == {
            "code": "invalid_state", "message": "Value does not satisfy its declared schema",
            "refs": [], "evidence": []}
    assert schema == schema_before and value == value_before
    assert encode(schema) == schema_bytes and encode(value) == value_bytes
    assert encode(decode(schema_bytes)) == schema_bytes
    assert encode(decode(value_bytes)) == value_bytes


@pytest.mark.parametrize("declaration", ["integer", "number"])
def test_exact_large_integer_bounds(declaration):
    wire = b"1" + b"0" * 1000
    assert encode(N) == wire and encode(-N) == b"-" + wire
    assert decode(wire) == N and type(decode(wire)) is int
    assert decode(b"-" + wire) == -N and type(decode(b"-" + wire)) is int
    minimum = {"type": declaration, "minimum": N}
    maximum = {"type": declaration, "maximum": -N}
    interval = {"type": declaration, "minimum": N, "maximum": N + 2}
    for schema, cases in (
        (minimum, [(N, True), (N + 1, True), (N - 1, False)]),
        (maximum, [(-N, True), (-N - 1, True), (-N + 1, False)]),
        (interval, [(N, True), (N + 2, True), (N - 1, False), (N + 3, False)]),
    ):
        decoded = decode(encode(schema))
        for key in ("minimum", "maximum"):
            if key in decoded:
                assert type(decoded[key]) is int
        for value, accepted in cases:
            assert type(value) is int
            decision(schema, value, accepted)


def test_nested_and_local_reference_bounds():
    nested = {"type": "object", "properties": {"values": {"type": "array", "items": {
        "type": "integer", "minimum": N, "maximum": N + 2}}}}
    decision(nested, {"values": [N, N + 2]}, True)
    decision(nested, {"values": [N, N + 3]}, False)
    reference = {"$defs": {"negative": {"type": "number", "maximum": -N}},
                 "type": "array", "items": {"$ref": "#/$defs/negative"}}
    decision(reference, [-N, -N - 1], True)
    decision(reference, [-N + 1], False)


def test_zero_float_bounds_and_number_type_semantics():
    decision({"type": "integer", "minimum": 0, "maximum": 0}, 0, True)
    decision({"type": "integer", "minimum": 0, "maximum": 0}, -1, False)
    decision({"type": "integer", "minimum": 0, "maximum": 0}, 1, False)
    decision({"type": "integer", "minimum": 0}, 1.0, True)
    decision({"type": "integer", "minimum": 0}, 1.5, False)
    decision({"type": "number", "minimum": -1.5, "maximum": 2.5}, -1.5, True)
    decision({"type": "number", "minimum": -1.5, "maximum": 2.5}, 2.5, True)
    decision({"type": "number", "minimum": -1.5, "maximum": 2.5}, 3, False)
    decision({"type": "number", "minimum": -1.5, "maximum": 2.5}, -2.0, False)
    decision({"type": "number"}, True, False)


def test_unsupported_bounds_are_sanitized_and_later_schema_is_checked():
    class Integer(int):
        pass

    class Float(float):
        pass

    for bound in (True, False, Integer(2), Float(2.0), "2", None, [], {},
                  float("nan"), float("inf"), float("-inf")):
        for keyword in ("minimum", "maximum"):
            schema = {"type": "number", keyword: bound}
            with pytest.raises(ApiError) as caught:
                validate_schema(schema, 0)
            assert caught.value.error == {"code": "unsupported_schema",
                "message": "Schema bound must be finite", "refs": [], "evidence": []}
            assert schema[keyword] is bound
    schema = {"type": "object", "properties": {
        "first": {"type": "integer", "minimum": N},
        "later": {"type": "number", "maximum": "private malformed bound"}}}
    before = encode(schema)
    with pytest.raises(ApiError) as caught:
        validate_schema(schema, {"first": N})
    assert caught.value.error == {"code": "unsupported_schema",
        "message": "Schema bound must be finite", "refs": [], "evidence": []}
    assert encode(schema) == before


def invoke(runtime, op, args, *, identity=None):
    request = {"id": identity or uuid.uuid4().hex, "op": op, "args": args}
    before = encode(request)
    receipt = runtime.invoke(request)
    assert encode(request) == before
    assert receipt["error"] is None, receipt
    return receipt


def records(runtime):
    """Read every complete table independently, preserving stored BLOB bytes."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        names = [row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {name: db.execute('SELECT * FROM "' + name + '" ORDER BY rowid').fetchall()
                for name in names}


def files(root):
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*")
            if path.is_file() and ".plaina" not in path.relative_to(root).parts}


def port(key, schema, direction="out", mode="value"):
    return {"id": key, "direction": direction, "type": schema,
            "cardinality": "one", "mode": mode}


def retain(runtime, root, name, source):
    file = invoke(runtime, "file.create", {"owner": root, "relative_path": name,
        "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = invoke(runtime, "source.capture", {"file": file})["refs"]["capture"]
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    code = {"source": capture, "sha256": digest, "entrypoint": "execute",
            "artifact_sha256": runtime.describe()["artifact_sha256"]}
    assert code["artifact_sha256"] is not None, "Run against an isolated installed wheel"
    assert runtime.read({"kind": "capture", "capture": capture}) == {
        "value": {"kind": "text", "value": source}, "sources": [{"kind": "capture",
        "ref": capture, "revision": digest, "sha256": digest, "encoding": "utf-8"}]}
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        assert db.execute("SELECT body FROM source_bodies WHERE digest=?", (digest,)).fetchall() == [
            (source.encode("utf-8"),)]
    return code


def publish(runtime, body):
    before, content = records(runtime), encode(body)
    bytes_before = files(runtime.workspace.path)
    ref = invoke(runtime, "definition.put", {"body": body})["refs"]["definition"]
    assert encode(body) == content
    snapshot = runtime.inspect(ref)
    assert snapshot["body"] == body
    after = records(runtime)
    assert before["cells"] == after["cells"]
    assert before["executions"] == after["executions"]
    assert files(runtime.workspace.path) == bytes_before
    return {"ref": ref, "revision": snapshot["revision"]}


def refused_without_effect(runtime, request, code, root):
    before, bytes_before = records(runtime), files(root)
    request_before = encode(request)
    receipt = runtime.invoke(request)
    assert encode(request) == request_before
    assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
    assert receipt["error"]["code"] == code
    assert receipt["error"]["refs"] == [] and receipt["error"]["evidence"] == []
    after = records(runtime)
    # A registered rejected command adds only its command reservation and receipt.
    for name in before:
        if name not in ("commands", "receipts"):
            assert after[name] == before[name], name
    fingerprint = hashlib.sha256(request_before).hexdigest()
    assert after["commands"] == before["commands"] + [(request["id"], fingerprint)]
    assert after["receipts"] == before["receipts"] + [
        (request["id"], fingerprint, encode(receipt))]
    assert files(root) == bytes_before
    assert runtime.invoke(request) == receipt
    assert records(runtime) == after and files(root) == bytes_before


def test_retained_bounded_state_capture_correction_and_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    imported, evaluated, sink_effect = (workspace / name for name in (
        "leaf-imports", "leaf-evaluations", "sink-effects"))
    source = f'''from pathlib import Path
with Path({str(imported)!r}).open("ab") as stream:
    stream.write(b"import\\n")
def execute(context, inputs):
    with Path({str(evaluated)!r}).open("ab") as stream:
        stream.write(b"evaluate\\n")
    state = context.runtime.read({{"kind": "state_current", "instance": context.instance}})
    return {{"value": {{"value": {{"kind": "json", "value": state["value"]["value"]["count"]}},
                       "sources": state["sources"]}}}}
'''
    sink_source = f'''from pathlib import Path
with Path({str(sink_effect)!r}).open("ab") as stream:
    stream.write(b"import\\n")
def execute(context, inputs):
    with Path({str(sink_effect)!r}).open("ab") as stream:
        stream.write(b"effect\\n")
    return {{}}
'''
    scalar = {"type": "integer", "minimum": N, "maximum": N + 2}
    tagged = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": scalar}}
    state = {"schema": {"type": "object", "required": ["count"], "additionalProperties": False,
                        "properties": {"count": scalar}}, "initial": {"count": N}}
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = invoke(runtime, "composition.create", {"name": "Bounded state"})["refs"]["composition"]
        code = retain(runtime, root, "bounded.py", source)
        sink_code = retain(runtime, root, "sink.py", sink_source)
        body = {"ports": [port("run", {"type": "null"}, "in", "action"), port("value", tagged)],
            "defaults": {}, "state": state, "execution": {"behavior": "pure", "effects": []},
            "implementation": {"kind": "python", "code": code}}
        leaf = publish(runtime, body)
        sink = publish(runtime, {"ports": [port("run", {"type": "null"}, "in", "action"),
            port("input", tagged, "in")], "defaults": {},
            "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
            "execution": {"behavior": "explicit", "effects": ["local_commit"]},
            "implementation": {"kind": "python", "code": sink_code}})
        edits = [{"kind": "add", "child": {"key": key, "definition": definition, "settings": {}}}
                 for key, definition in (("bounded", leaf), ("sink", sink))]
        edits.append({"kind": "connect", "binding": {
            "source": {"child": "bounded", "port": "value"},
            "target": {"child": "sink", "port": "input"}, "order": 0, "read": "current"}})
        refs = invoke(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]
        node = refs["bounded"]
        before = records(runtime)
        disk = files(workspace)
        snapshot = runtime.inspect(node)
        assert snapshot["body"]["state"] == {"count": N}
        assert type(snapshot["body"]["state"]["count"]) is int
        assert runtime.read({"kind": "state_current", "instance": node}) == {
            "value": {"kind": "json", "value": {"count": N}},
            "sources": [{"kind": "state", "ref": node, "revision": "s0"}]}
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            declaration = json.loads(db.execute("SELECT body FROM objects WHERE id=?",
                (leaf["ref"]["object"],)).fetchone()[0])
            assert declaration == body
            bounds = declaration["state"]["schema"]["properties"]["count"]
            assert bounds == {"type": "integer", "minimum": N, "maximum": N + 2}
            assert type(bounds["minimum"]) is int and type(bounds["maximum"]) is int
            assert db.execute("SELECT revision,body FROM cells WHERE object_id=? AND kind='state'",
                (node["object"],)).fetchall() == [("s0", b'{"count":' + b"1" + b"0" * 1000 + b"}")]
            assert db.execute("SELECT count(*) FROM executions").fetchone() == (0,)
            assert db.execute("SELECT source FROM code WHERE sha256=? AND artifact=?",
                (code["sha256"], code["artifact_sha256"])).fetchall() == [(source.encode("utf-8"),)]
        module_name = "_plaina_leaf_" + code["sha256"] + "_" + code["artifact_sha256"]
        sink_module = "_plaina_leaf_" + sink_code["sha256"] + "_" + sink_code["artifact_sha256"]
        assert module_name not in sys.modules and sink_module not in sys.modules
        assert not imported.exists() and not evaluated.exists() and not sink_effect.exists()
        assert records(runtime) == before and files(workspace) == disk

        def expected(value, revision):
            return {"value": {"kind": "json", "value": value}, "sources": [
                {"kind": "state", "ref": node, "revision": revision},
                {"kind": "definition", **leaf}]}

        preview = runtime.evaluate({"node": node, "port": "value"})
        assert preview == expected(N, "s0") and type(preview["value"]["value"]) is int
        assert records(runtime) == before
        assert imported.read_bytes() == b"import\n" and evaluated.read_bytes() == b"evaluate\n"
        assert not sink_effect.exists() and sink_module not in sys.modules
        assert files(workspace) == {**disk, "leaf-imports": b"import\n",
                                    "leaf-evaluations": b"evaluate\n"}

        invoke(runtime, "state.compare_set", {"instance": node, "expected_revision": "s0",
            "value": {"count": N + 2}})
        revision = runtime.inspect(node)["body"]["state_revision"]
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            state_bytes = db.execute("SELECT revision,body FROM cells WHERE object_id=? AND kind='state'",
                (node["object"],)).fetchone()
            assert state_bytes == (revision, b'{"count":' + str(N + 2).encode("ascii") + b"}")
        request = {"id": "capture-upper", "op": "execution.submit", "args": {
            "target": {"node": node, "port": "run"}, "expected_definition": leaf["revision"],
            "inputs": {}, "parent": None}}
        receipt = runtime.invoke(request)
        assert receipt["error"] is None
        output_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
        saved = expected(N + 2, revision)
        before, disk = records(runtime), files(workspace)
        assert runtime.read(output_request) == saved
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded" and execution["definition"] == leaf
        assert execution["outputs"] == {"value": saved}
        closure = runtime.inspect(execution["closure"])["body"]
        assert closure["nodes"][node["object"]]["definition"] == body
        assert closure["nodes"][node["object"]]["definition"]["implementation"]["code"] == code
        assert records(runtime) == before and files(workspace) == disk
        assert evaluated.read_bytes() == b"evaluate\nevaluate\n" and not sink_effect.exists()

        refused_without_effect(runtime, {"id": "outside", "op": "state.compare_set", "args": {
            "instance": node, "expected_revision": revision, "value": {"count": N + 3}}},
            "invalid_state", workspace)
        assert runtime.inspect(node)["body"]["state_revision"] == revision
        assert runtime.inspect(node)["body"]["state"] == {"count": N + 2}
        malformed = deepcopy(body)
        malformed["state"]["schema"]["properties"]["later"] = {"maximum": "invalid"}
        refused_without_effect(runtime, {"id": "bad-schema", "op": "definition.put",
            "args": {"body": malformed}}, "unsupported_schema", workspace)
        corrected = deepcopy(malformed)
        corrected["state"]["schema"]["properties"]["later"] = {"maximum": N}
        corrected_leaf = publish(runtime, corrected)
        assert runtime.inspect(corrected_leaf["ref"])["body"] == corrected
        assert runtime.inspect(leaf["ref"])["body"] == body
        assert runtime.inspect(node)["body"]["state"] == {"count": N + 2}

        invoke(runtime, "state.compare_set", {"instance": node, "expected_revision": revision,
            "value": {"count": N + 1}}, identity="correct-state")
        next_revision = runtime.inspect(node)["body"]["state_revision"]
        second = invoke(runtime, "execution.submit", request["args"], identity="capture-corrected")
        assert runtime.read({**output_request, "execution": second["refs"]["execution"]}) == expected(N + 1, next_revision)
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            occurrences = [json.loads(row[0]) for row in db.execute("SELECT body FROM objects WHERE kind='execution'")]
            assert len(occurrences) == 2
            assert all(item["target"]["node"] == node and item["status"] == "succeeded" for item in occurrences)
        assert evaluated.read_bytes() == b"evaluate\nevaluate\nevaluate\n"
        assert imported.read_bytes() == b"import\n"
        assert not sink_effect.exists() and sink_module not in sys.modules
        before, disk = records(runtime), files(workspace)

    with open_workspace(workspace) as runtime:
        assert records(runtime) == before and files(workspace) == disk
        observation = runtime.read(output_request)
        assert observation == saved and type(observation["value"]["value"]) is int
        assert runtime.inspect(leaf["ref"])["body"] == body
        assert runtime.inspect(node)["body"]["state"] == {"count": N + 1}
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            historical = db.execute("SELECT body FROM revisions WHERE object_id=? AND kind='state' AND revision=?",
                (node["object"], revision)).fetchall()
            assert historical == [(b'{"count":' + str(N + 2).encode("ascii") + b"}",)]
            retained = json.loads(historical[0][0])
            assert retained == {"count": N + 2} and type(retained["count"]) is int
        assert runtime.invoke(request) == receipt
        assert records(runtime) == before and files(workspace) == disk
        assert not sink_effect.exists() and sink_module not in sys.modules
