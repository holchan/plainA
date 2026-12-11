"""Positional reversal and retained installed-wheel Runtime evidence."""

from copy import deepcopy
from contextlib import closing
import hashlib
import importlib
import importlib.metadata
import json
import math
from pathlib import Path
import sqlite3
import uuid
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest

from plaina import json_reverse, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
MESSAGE = "JSON reverse request rejected"


def _tag(value):
    return {"kind": "json", "value": value}


def _command(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex,
                              "op": operation, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    assert receipt["error"] is None, receipt
    return receipt


def _publish(runtime, owner, module=None, *, name=None, content=None):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, (
        "Retained workflow requires a real installed wheel artifact identity; "
        "install the candidate wheel into an isolated target and set PYTHONPATH"
    )
    if module is not None:
        module_path = Path(module.__file__).resolve()
        assert not module_path.is_relative_to(ROOT / "src"), "Use the installed candidate"
        data = module_path.read_bytes()
        assert data == (ROOT / "src" / "plaina" / module_path.name).read_bytes()
        name = module_path.name
    else:
        data = content
    file = _command(runtime, "file.create", {
        "owner": owner, "relative_path": name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True,
    })["refs"]["file"]
    capture = _command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    retained = runtime.read({"kind": "capture", "capture": capture})
    assert retained["value"] == {"kind": "text", "value": data.decode("utf-8")}
    assert retained["sources"][0]["revision"] == runtime.inspect(capture)["revision"]
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact,
            "entrypoint": "unused"}


def _put(runtime, body):
    ref = _command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def _add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def _connect(source, target, port="input"):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current",
    }}


def _edit(runtime, root, edits):
    return _command(runtime, "graph.edit", {
        "composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
        "edits": edits,
    })["refs"]


def _execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as connection:
        return connection.execute("SELECT count(*) FROM executions").fetchone()[0]


def _submit_args(node, definition, inputs=None):
    return {"target": {"node": node, "port": "run"},
            "expected_definition": definition["revision"],
            "inputs": inputs or {}, "parent": None}


def _output(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"],
            "port": "value"}


def _set_text(runtime, node, document):
    return _command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": document}})


def _workflow(runtime, document, sink_path=None):
    root = _command(runtime, "composition.create", {"name": "JSON reverse"})["refs"]["composition"]
    reverse_code = _publish(runtime, root, json_reverse)
    library_code = _publish(runtime, root, node_library)
    text_code = _publish(runtime, root, importlib.import_module("plaina.text"))
    definitions = {
        "text": _put(runtime, text_definition(text_code)),
        "decode": _put(runtime, node_library.node_definition(library_code, "decode_json")),
        "reverse": _put(runtime, json_reverse.reverse_definition(reverse_code)),
        "encode": _put(runtime, node_library.node_definition(library_code, "encode_json")),
    }
    edits = [_add("text", definitions["text"], state={"text": document}),
             *[_add(key, definitions[key]) for key in ("decode", "reverse", "encode")],
             _connect("text", "decode"), _connect("decode", "reverse"),
             _connect("reverse", "encode")]
    if sink_path is not None:
        sink_code = _publish(runtime, root, name="sink.py", content=b'''
from pathlib import Path

def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
''')
        sink = node_library.node_definition(sink_code, "encode_json")
        sink["ports"][0]["type"] = deepcopy(sink["ports"][-1]["type"])
        sink["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
        sink["implementation"]["code"]["entrypoint"] = "execute"
        definitions["sink"] = _put(runtime, sink)
        edits += [_add("sink", definitions["sink"], {"sink": str(sink_path)}),
                  _connect("encode", "sink")]
    return _edit(runtime, root, edits), definitions


def _assert_error(failure, code):
    assert failure == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def test_heterogeneous_positions_duplicates_and_empty_singleton():
    assert json_reverse.reverse_values([1, {"id": "a"}, None, False, 1]) == [
        1, False, None, {"id": "a"}, 1]
    assert json_reverse.reverse_values([]) == []
    assert json_reverse.reverse_values([{"nested": [1, 2]}]) == [{"nested": [1, 2]}]
    assert encode_json(json_reverse.reverse_values(
        [None, False, 0, 0.0, -0.0, True, 1, 1.0, [2, 1], {"z": 1, "a": 2}])) == (
            b'[{"z":1,"a":2},[2,1],1.0,1,true,-0.0,0.0,0,false,null]')


def test_nested_aliases_unicode_types_and_signed_zeros_are_detached():
    shared = {"caf\u00e9\U0001f680": [None, False, 0, 0.0, -0.0],
              "$ref": {"object": "absent", "path": "not/fetched"}}
    values = [shared, ["first", "last"], shared]
    result = json_reverse.reverse_values(values)
    assert result == [shared, ["first", "last"], shared]
    assert result[0] is not result[2] and result[0] is not shared
    literals = result[0]["caf\u00e9\U0001f680"]
    assert literals[0] is None and literals[1] is False
    assert type(literals[2]) is int and type(literals[3]) is float
    assert math.copysign(1, literals[3]) == 1
    assert math.copysign(1, literals[4]) == -1
    result[0]["caf\u00e9\U0001f680"].append("changed")
    result[1].append("changed")
    assert result[2] == shared
    assert values == [shared, ["first", "last"], shared]
    shared["$ref"]["object"] = "edited"
    assert result[2]["$ref"]["object"] == "absent"


@pytest.mark.parametrize("value,code", [
    (None, "invalid_command"), (True, "invalid_command"),
    ((1,), "invalid_command"), ({}, "invalid_command"),
    ([{"later": object()}], "invalid_command"),
    ([1, {"later": (1,)}], "invalid_command"),
    ([1, {1: "private-payload"}], "invalid_command"),
    ([1, b"private-payload"], "invalid_command"),
    ([float("nan")], "invalid_command"),
    ([1, float("inf")], "invalid_command"),
    ([1, float("-inf")], "invalid_command"),
    (["private-payload\ud800"], "invalid_utf8"),
    ([1, {"private-payload\udfff": 0}], "invalid_utf8"),
])
def test_complete_input_refuses_invalid_members_without_payloads(value, code):
    previous = json_reverse.reverse_values([{"kept": [None, False]}])
    with pytest.raises(ApiError) as caught:
        json_reverse.reverse_values(value)
    _assert_error(caught.value.error, code)
    assert previous == [{"kept": [None, False]}]


def test_subclasses_cycles_and_integer_conversion_limits_are_not_coerced():
    class List(list):
        pass

    class Dict(dict):
        pass

    class Int(int):
        pass

    class Float(float):
        pass

    class Str(str):
        pass

    cycle = []
    cycle.append(cycle)
    for value in (List([]), [Dict()], [Int(1)], [Float(1)], [Str("x")],
                  [{Str("key"): 0}], [cycle]):
        with pytest.raises(ApiError) as caught:
            json_reverse.reverse_values(value)
        _assert_error(caught.value.error, "invalid_command")
    assert cycle[0] is cycle
    with pytest.raises(ApiError) as caught:
        json_reverse.reverse_values([10 ** 5000])
    _assert_error(caught.value.error, "size_limit")


def test_exact_member_byte_depth_and_value_boundaries_include_tags():
    values = ["old", *([None] * 1022), "new"]
    assert json_reverse.reverse_values(values) == ["new", *([None] * 1022), "old"]
    with pytest.raises(ApiError) as caught:
        json_reverse.reverse_values(values + [None])
    _assert_error(caught.value.error, "size_limit")

    # Port object + its key + tagged object + two keys + kind + array = 7.
    rows = [[0] * 14 for _ in range(1024)]
    rows[0].extend([1] * 1017)  # 7 + 1024 * 15 + 1017 = 16384
    result = json_reverse.reverse_values(rows)
    assert len(result) == 1024 and result[-1] == [0] * 14 + [1] * 1017
    rows[0].append(1)
    with pytest.raises(ApiError) as caught:
        json_reverse.reverse_values(rows)
    _assert_error(caught.value.error, "size_limit")

    nested = 0
    for _ in range(13):
        nested = [nested]
    assert json_reverse.reverse_values([nested]) == [nested]
    with pytest.raises(ApiError) as caught:
        json_reverse.reverse_values([[nested]])
    _assert_error(caught.value.error, "size_limit")

    limits = Limits(max_bytes=65536, max_depth=16, max_values=16384)
    overhead = len(encode_json({"input": _tag([""])}))
    payload = "\u00e9" * ((65536 - overhead) // 2)
    payload += "x" * (65536 - overhead - len(payload.encode("utf-8")))
    assert len(encode_json({"input": _tag([payload])}, limits=limits)) == 65536
    assert json_reverse.reverse_values([payload]) == [payload]
    complete = json_reverse.execute_reverse(None, {"input": {"value": _tag([payload])}})
    assert len(encode_json(complete, limits=limits)) == 65536
    # The bare array fits; the expanded tagged request/result cannot fit. No
    # prefix or partially reversed result may escape the complete-output bound.
    assert len(encode_json([payload + "x"], limits=limits)) < 65536
    with pytest.raises(ApiError) as caught:
        json_reverse.reverse_values([payload + "x"])
    _assert_error(caught.value.error, "size_limit")


def test_direct_leaf_rejects_missing_wrong_and_unused_malformed_tags():
    for inputs in ({}, {"input": []}, {"input": {}},
                   {"input": {"value": {"kind": "text", "value": []}}},
                   {"input": {"value": {"value": []}}},
                   {"input": {"value": {"kind": "json", "value": [], "extra": 0}}},
                   {"input": {"value": _tag([])}, "unused": {"value": object()}}):
        with pytest.raises(ApiError) as caught:
            json_reverse.execute_reverse(None, inputs)
        _assert_error(caught.value.error, "invalid_command")
    with pytest.raises(ApiError) as caught:
        json_reverse.execute_reverse(None, {"input": {"value": {
            "kind": "json", "value": [], "unused": "\ud800"}}})
    _assert_error(caught.value.error, "invalid_utf8")
    assert json_reverse.execute_reverse(None, {"input": {"value": _tag([1, False])}}) == {
        "value": _tag([False, 1])}


def test_definition_is_inert_detached_and_uses_exact_generic_schema(tmp_path, monkeypatch):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = _command(runtime, "composition.create", {"name": "Reverse"})["refs"]["composition"]
        code = _publish(runtime, root, json_reverse)
        original = deepcopy(code)
        generic = node_library.node_definition(code, "encode_json")["ports"][0]["type"]

        def forbidden(*args, **kwargs):
            pytest.fail("Declaration construction must not use Runtime or storage")

        with monkeypatch.context() as guard:
            for name in ("invoke", "evaluate", "read"):
                guard.setattr(runtime, name, forbidden)
            for name in ("read", "retain", "inspect"):
                guard.setattr(runtime.sources, name, forbidden)
            body = json_reverse.reverse_definition(code)
        assert body == {
            "ports": [
                {"id": key, "direction": direction, "type": schema,
                 "cardinality": "one", "mode": mode}
                for key, direction, schema, mode in (
                    ("input", "in", generic, "value"),
                    ("run", "in", {"type": "null"}, "action"),
                    ("value", "out", generic, "value"))],
            "defaults": {},
            "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
            "execution": {"behavior": "pure", "effects": []},
            "implementation": {"kind": "python", "code": {**original, "entrypoint": "execute_reverse"}}}
        body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
        body["implementation"]["code"]["source"]["object"] = "changed"
        assert code == original
        assert body["ports"][2]["type"] == generic
        assert json_reverse.reverse_definition(code)["ports"][0]["type"] == generic
        assert _execution_count(runtime) == 0


@pytest.mark.parametrize("field,expected", [
    ("sha256", "integrity_error"), ("artifact_sha256", "invalid_version")])
def test_real_source_and_installed_artifact_mismatches_refuse(tmp_path, field, expected):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = _command(runtime, "composition.create", {"name": "Pins"})["refs"]["composition"]
        body = json_reverse.reverse_definition(_publish(runtime, root, json_reverse))
        body["implementation"]["code"][field] = "b" * 64
        receipt = runtime.invoke({"id": "bad-code", "op": "definition.put", "args": {"body": body}})
        assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
        assert receipt["error"]["code"] == expected
        assert _execution_count(runtime) == 0


def test_installed_identity_matches_real_wheel_bytes(tmp_path):
    receipt = json.loads(importlib.metadata.distribution("plaina").read_text("direct_url.json"))
    wheel = Path(url2pathname(urlsplit(receipt["url"]).path))
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == digest
    with open_workspace(tmp_path / "workspace") as runtime:
        assert runtime.describe()["artifact_sha256"] == digest


def test_missing_wrong_tags_refuse_before_admission(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = _command(runtime, "composition.create", {"name": "Tags"})["refs"]["composition"]
        definition = _put(runtime, json_reverse.reverse_definition(_publish(runtime, root, json_reverse)))
        node = _edit(runtime, root, [_add("reverse", definition)])["reverse"]
        for inputs, expected in (({}, "missing_port"),
                                 ({"input": {"kind": "text", "value": "private"}}, "invalid_command"),
                                 ({"input": {"value": []}}, "invalid_command")):
            receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": "execution.submit",
                                      "args": _submit_args(node, definition, inputs)})
            assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
            assert receipt["error"]["code"] == expected
            assert _execution_count(runtime) == 0


def test_text_decode_reverse_encode_retains_consumption_across_edit_and_reopen(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    sink_path = tmp_path / "sink.json"
    sink_path.write_bytes(b"preimage\n")
    document = '[{"report":"old","detail":[1,2]},null,false,{"report":"new"}]'
    values = [{"report": "old", "detail": [1, 2]}, None, False, {"report": "new"}]
    expected = [{"report": "new"}, False, None, {"report": "old", "detail": [1, 2]}]
    # Runtime's persisted JSON objects use canonical key order.
    encoded = '[{"report":"new"},false,null,{"detail":[1,2],"report":"old"}]'
    with open_workspace(workspace) as runtime:
        limits = deepcopy(runtime.describe()["limits"])
        refs, definitions = _workflow(runtime, document, sink_path)
        retained_code = runtime.inspect(definitions["reverse"]["ref"])["body"]["implementation"]["code"]
        candidate_bytes = (ROOT / "src/plaina/json_reverse.py").read_bytes()
        assert retained_code["sha256"] == hashlib.sha256(candidate_bytes).hexdigest()
        assert retained_code["artifact_sha256"] == runtime.describe()["artifact_sha256"]
        source_revision = runtime.inspect(retained_code["source"])["revision"]
        assert source_revision == retained_code["sha256"]
        retained_source = runtime.read({"kind": "capture", "capture": retained_code["source"]})
        assert retained_source["value"]["value"].encode("utf-8") == candidate_bytes
        state = runtime.inspect(refs["text"])["body"]["state_revision"]
        graph_revision = runtime.inspect(refs["composition"])["body"]["graph_revision"]
        sources = [{"kind": "state", "ref": refs["text"], "revision": state},
                   {"kind": "definition", **definitions["text"]},
                   {"kind": "definition", **definitions["decode"]}]
        assert _execution_count(runtime) == 0
        assert runtime.evaluate({"node": refs["encode"], "port": "value"}) == {
            "value": {"kind": "text", "value": encoded},
            "sources": sources + [{"kind": "definition", **definitions[key]}
                                  for key in ("reverse", "encode")]}
        assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert _execution_count(runtime) == 0 and sink_path.read_bytes() == b"preimage\n"

        command = {"id": "retain-reverse", "op": "execution.submit",
                   "args": _submit_args(refs["reverse"], definitions["reverse"])}
        receipt = runtime.invoke(command)
        assert receipt["error"] is None and receipt["disposition"] == "accepted"
        saved = runtime.read(_output(receipt))
        assert saved == {"value": _tag(expected),
                         "sources": sources + [{"kind": "definition", **definitions["reverse"]}]}
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["definition"] == definitions["reverse"]
        assert execution["inputs"] == {"input": {"value": _tag(values), "sources": sources}}
        assert execution["outputs"] == {"value": saved}

        _set_text(runtime, refs["text"], '[1,{"id":"a"},null,false,1]')
        new_state = runtime.inspect(refs["text"])["body"]["state_revision"]
        assert new_state != state and _execution_count(runtime) == 1
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '[1,false,null,{"id":"a"},1]'}
        later = runtime.invoke({**command, "id": "retain-reverse-later"})
        assert later["error"] is None
        later_saved = runtime.read(_output(later))
        assert later_saved == {"value": _tag([1, False, None, {"id": "a"}, 1]),
            "sources": [{"kind": "state", "ref": refs["text"], "revision": new_state},
                        *sources[1:], {"kind": "definition", **definitions["reverse"]}]}
        conflict = runtime.invoke({**command, "args": _submit_args(
            refs["reverse"], definitions["reverse"], {"input": _tag([])})})
        assert conflict["error"]["code"] == "command_conflict"
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.inspect(refs["composition"])["body"]["graph_revision"] == graph_revision
        assert runtime.describe()["limits"] == limits
        assert _execution_count(runtime) == 2 and sink_path.read_bytes() == b"preimage\n"

    with open_workspace(workspace) as runtime:
        assert runtime.inspect(definitions["reverse"]["ref"])["body"]["implementation"]["code"] == retained_code
        assert runtime.inspect(retained_code["source"])["revision"] == source_revision
        assert runtime.read({"kind": "capture", "capture": retained_code["source"]}) == retained_source
        calls = []

        def forbidden(*args, **kwargs):
            calls.append("evaluation")
            raise AssertionError("Saved reads/replay must not evaluate or reload source")

        with monkeypatch.context() as guard:
            guard.setattr(runtime, "_leaf", forbidden)
            guard.setattr(runtime.sources, "read", forbidden)
            assert runtime.invoke(command) == receipt
            assert runtime.invoke({**command, "id": "retain-reverse-later"}) == later
            assert runtime.read(_output(receipt)) == saved
            assert runtime.read(_output(later)) == later_saved
            assert calls == []
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert _execution_count(runtime) == 2 and sink_path.read_bytes() == b"preimage\n"
        # Control: the connected sink really writes, only on its explicit run.
        _command(runtime, "execution.submit", _submit_args(refs["sink"], definitions["sink"]))
        assert sink_path.read_bytes() == b'preimage\n[1,false,null,{"id":"a"},1]'
        assert _execution_count(runtime) == 3


def test_later_nested_failure_survives_fresh_correction_and_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    # Decode JSON admits this ordinary value; Reverse's full tagged depth bound
    # rejects the later member instead of ignoring it or partially reversing.
    nested = 0
    for _ in range(14):
        nested = [nested]
    bad = [{"report": "old"}, nested]
    with open_workspace(workspace) as runtime:
        refs, definitions = _workflow(runtime, encode_json(bad).decode("utf-8"))
        args = _submit_args(refs["reverse"], definitions["reverse"])
        assert runtime.evaluate({"node": refs["reverse"], "port": "value"})["error"]["code"] == "size_limit"
        assert _execution_count(runtime) == 0
        receipt = _command(runtime, "execution.submit", args, "failed-reverse")
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["dispatch"] == "not_dispatched"
        _assert_error(failed["error"], "size_limit")
        assert failed["inputs"]["input"]["value"] == _tag(bad)
        assert runtime.read(_output(receipt))["error"]["code"] == "execution_unsuccessful"
        _set_text(runtime, refs["text"], '[{"report":"old"},{"report":"fixed"}]')
        assert _command(runtime, "execution.submit", args, "failed-reverse") == receipt
        recovered = _command(runtime, "execution.submit", args, "corrected-reverse")
        assert runtime.read(_output(recovered))["value"] == _tag([
            {"report": "fixed"}, {"report": "old"}])
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '[{"report":"fixed"},{"report":"old"}]'}
        assert _execution_count(runtime) == 2
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert _command(runtime, "execution.submit", args, "failed-reverse") == receipt
        assert _command(runtime, "execution.submit", args, "corrected-reverse") == recovered
        assert runtime.read(_output(receipt))["error"]["code"] == "execution_unsuccessful"
        assert runtime.read(_output(recovered))["value"] == _tag([
            {"report": "fixed"}, {"report": "old"}])
        assert _execution_count(runtime) == 2


def test_installed_member_limit_and_invalid_payload_failures_are_retained(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = _command(runtime, "composition.create", {"name": "Bounds"})["refs"]["composition"]
        definition = _put(runtime, json_reverse.reverse_definition(_publish(runtime, root, json_reverse)))
        node = _edit(runtime, root, [_add("reverse", definition)])["reverse"]
        exact = ["old", *([False] * 1022), "new"]
        receipt = _command(runtime, "execution.submit", _submit_args(
            node, definition, {"input": _tag(exact)}))
        assert runtime.read(_output(receipt))["value"] == _tag([
            "new", *([False] * 1022), "old"])
        for bad, code in (([None] * 1025, "size_limit"),
                          (["x" * 65536], "size_limit"),
                          (True, "invalid_command")):
            receipt = _command(runtime, "execution.submit", _submit_args(
                node, definition, {"input": _tag(bad)}))
            failed = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert failed["status"] == "failed" and failed["outputs"] is None
            _assert_error(failed["error"], code)
            assert failed["inputs"] == {"input": {"value": _tag(bad), "sources": []}}
        assert _execution_count(runtime) == 4
