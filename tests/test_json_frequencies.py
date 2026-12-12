"""Structural counting oracles and installed Runtime persistence boundaries."""

from contextlib import closing
import hashlib
import importlib
from pathlib import Path
import sqlite3
import sys
import uuid

import pytest

from plaina import json_frequencies, json_sort, node_library
from plaina.api import ApiError, validate_record
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json


ROOT = Path(__file__).resolve().parents[1]
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
MESSAGE = "JSON value frequencies rejected the request"
ROWS = [{"value": "queued", "count": 2}, {"value": "done", "count": 1}]


def _tag(value):
    return {"kind": "json", "value": value}


def _refuses(value, code):
    with pytest.raises(ApiError) as caught:
        json_frequencies.frequencies(value)
    assert caught.value.error == {
        "code": code, "message": MESSAGE, "refs": [], "evidence": []}


def test_empty_and_first_occurrence_counts():
    assert json_frequencies.frequencies([]) == []
    assert json_frequencies.frequencies(["queued", "done", "queued"]) == ROWS
    result = json_frequencies.frequencies([
        1, 1.0, True, {"a": 1, "b": 2}, {"b": 2, "a": 1}, 1])
    assert encode_json(result) == (
        b'[{"value":1,"count":2},{"value":1.0,"count":1},'
        b'{"value":true,"count":1},{"value":{"a":1,"b":2},"count":2}]')
    assert all(type(row["count"]) is int and row["count"] > 0 for row in result)


def test_nested_structural_values_types_signed_zero_and_first_object_order():
    values = [
        {"b": [1, {"x": False}], "a": None},
        {"a": None, "b": [1, {"x": False}]},
        {"b": [1.0, {"x": False}], "a": None},
        [1, 2], [2, 1], [1, 2],
        None, False, 0, 0.0, -0.0, 0.0, -0.0, False,
        {"workspace": "missing", "object": "never-dereferenced"},
        {"object": "never-dereferenced", "workspace": "missing"},
    ]
    before = encode_json(values)
    result = json_frequencies.frequencies(values)
    assert encode_json(result) == (
        b'[{"value":{"b":[1,{"x":false}],"a":null},"count":2},'
        b'{"value":{"b":[1.0,{"x":false}],"a":null},"count":1},'
        b'{"value":[1,2],"count":2},{"value":[2,1],"count":1},'
        b'{"value":null,"count":1},{"value":false,"count":2},'
        b'{"value":0,"count":1},{"value":0.0,"count":2},'
        b'{"value":-0.0,"count":2},'
        b'{"value":{"workspace":"missing","object":"never-dereferenced"},"count":2}]')
    assert encode_json(values) == before


def test_nested_aliases_are_detached_in_both_directions():
    shared = {"a/b.": [None, {"__proto__": "original"}]}
    values = [{"left": shared, "right": shared}] * 2
    result = json_frequencies.frequencies(values)
    assert result == [{"value": {"left": shared, "right": shared}, "count": 2}]
    result[0]["value"]["left"]["a/b."][1]["__proto__"] = "result edit"
    assert result[0]["value"]["right"]["a/b."][1]["__proto__"] == "original"
    assert shared["a/b."][1]["__proto__"] == "original"
    shared["a/b."].append("source edit")
    assert len(result[0]["value"]["right"]["a/b."]) == 2
    assert json_frequencies.frequencies(["other"]) == [{"value": "other", "count": 1}]


def test_non_lists_and_subclasses_are_refused():
    class List(list):
        pass

    class Number(int):
        pass

    class Object(dict):
        pass

    class String(str):
        pass

    for value in (None, 1, True, "private", {}, (), List([1]),
                  [1, 1, {"later": Number(1)}], [Object(a=1)], [String("private")]):
        _refuses(value, "invalid_command")


def test_malformed_later_nested_values_cannot_hide_after_repeats():
    cycle = []
    cycle.append(cycle)
    for later in (object(), float("nan"), float("inf"), float("-inf"),
                  {1: "private"}, ("private",), b"private", cycle):
        _refuses(["private", "private", {"nested": [later]}], "invalid_command")
    assert cycle[0] is cycle
    for later in ("private\ud800", {"private\udfff": 1}):
        _refuses(["private", "private", {"nested": [later]}], "invalid_utf8")


def test_member_limit_includes_1024_complete_values():
    assert json_frequencies.frequencies([None] * 1024) == [{"value": None, "count": 1024}]
    assert json_frequencies.frequencies(list(range(1024))) == [
        {"value": number, "count": 1} for number in range(1024)]
    _refuses([None] * 1025, "size_limit")


def test_whole_tagged_input_byte_and_value_limits():
    # Tagged JSON envelope + two equal strings and an empty string: 34 + 2*n bytes.
    text = "\u00e9" * 16375 + "x"
    exact_bytes = [text, text, ""]
    assert len(encode_json(_tag(exact_bytes), limits=LIMITS)) == 65536
    assert json_frequencies.frequencies(exact_bytes) == [
        {"value": text, "count": 2}, {"value": "", "count": 1}]
    _refuses([text, text, "x"], "size_limit")

    # Five envelope/array occurrences + 1023*(array + 15 scalars) + array + 10.
    exact_values = [[0] * 15 for _ in range(1023)] + [[0] * 10]
    encode_json(_tag(exact_values), limits=LIMITS)
    assert json_frequencies.frequencies(exact_values) == [
        {"value": [0] * 15, "count": 1023}, {"value": [0] * 10, "count": 1}]
    _refuses(exact_values[:-1] + [[0] * 11], "size_limit")


def test_row_expansion_byte_value_and_depth_limits():
    # A single row has 48 bytes of tagged JSON overhead, including its string quotes.
    text = "x" * 65488
    exact_rows = [{"value": text, "count": 1}]
    assert len(encode_json(_tag(exact_rows), limits=LIMITS)) == 65536
    assert json_frequencies.frequencies([text]) == exact_rows
    encode_json(_tag([text + "x"]), limits=LIMITS)
    _refuses([text + "x"], "size_limit")

    # A single row containing an array has ten non-scalar value occurrences.
    wide = [0] * 16374
    encode_json(_tag([{"value": wide, "count": 1}]), limits=LIMITS)
    assert json_frequencies.frequencies([wide]) == [{"value": wide, "count": 1}]
    encode_json(_tag([wide + [0]]), limits=LIMITS)
    _refuses([wide + [0]], "size_limit")

    nested = 0
    for _ in range(13):
        nested = [nested]
    assert json_frequencies.frequencies([nested]) == [{"value": nested, "count": 1}]
    encode_json(_tag([[nested]]), limits=LIMITS)  # Input fits 16 levels; rows need 17.
    _refuses([[nested]], "size_limit")
    _refuses([[[nested]]], "size_limit")  # Input itself also exceeds the limit.


def test_definition_declares_the_generic_pure_leaf_and_detaches_code():
    code = {"source": {"workspace": "w", "object": "capture"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    body = json_frequencies.frequencies_definition(code)
    validate_record("Definition", body)
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    assert body["ports"] == [
        {"id": "input", "direction": "in", "type": schema, "cardinality": "one", "mode": "value"},
        {"id": "run", "direction": "in", "type": {"type": "null"},
         "cardinality": "one", "mode": "action"},
        {"id": "value", "direction": "out", "type": schema, "cardinality": "one", "mode": "value"},
    ]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**code, "entrypoint": "execute_frequencies"}}
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert code["source"]["object"] == "capture"


def _command(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": operation, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    assert receipt["error"] is None, receipt
    return receipt


def _publish(runtime, owner, module):
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Install the candidate wheel into an isolated target and set PYTHONPATH"
    path = Path(module.__file__).resolve()
    assert not path.is_relative_to(ROOT / "src"), "Use the installed candidate"
    data = path.read_bytes()
    assert data == (ROOT / "src" / "plaina" / path.name).read_bytes()
    file = _command(runtime, "file.create", {
        "owner": owner, "relative_path": path.name, "content": data.decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = _command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": data.decode("utf-8")}
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def _put(runtime, body):
    ref = _command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def _workflow(runtime, document):
    root = _command(runtime, "composition.create", {"name": "Value frequencies"})["refs"]["composition"]
    codes = {key: _publish(runtime, root, module) for key, module in (
        ("frequencies", json_frequencies), ("sort", json_sort), ("library", node_library),
        ("text", importlib.import_module("plaina.text")))}
    bodies = {
        "text": text_definition(codes["text"]),
        "decode": node_library.node_definition(codes["library"], "decode_json"),
        "frequencies": json_frequencies.frequencies_definition(codes["frequencies"]),
        "sort": json_sort.sort_definition(codes["sort"]),
        "select": node_library.node_definition(codes["library"], "select"),
        "encode": node_library.node_definition(codes["library"], "encode_json"),
    }
    definitions = {key: _put(runtime, body) for key, body in bodies.items()}
    edits = []
    for key, definition in definitions.items():
        child = {"key": key, "definition": definition, "settings": {}}
        if key == "text":
            child["initial_state"] = {"text": document}
        elif key == "sort":
            child["settings"] = {"path": _tag(["count"]), "descending": _tag(True)}
        elif key == "select":
            child["settings"] = {"path": _tag([0, "value"])}
        edits.append({"kind": "add", "child": child})
    for source, target in (("text", "decode"), ("decode", "frequencies"),
                           ("frequencies", "sort"), ("sort", "encode"), ("sort", "select")):
        edits.append({"kind": "connect", "binding": {
            "source": {"child": source, "port": "value"},
            "target": {"child": target, "port": "input"}, "order": 0, "read": "current"}})
    refs = _command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]
    return refs, definitions, bodies


def _execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as connection:
        return connection.execute("SELECT count(*) FROM executions").fetchone()[0]


def _submit_command(refs, definitions, identity):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": refs["frequencies"], "port": "run"},
        "expected_definition": definitions["frequencies"]["revision"], "inputs": {}, "parent": None}}


def _output(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def _set_text(runtime, node, document):
    return _command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": document}})


def test_installed_composition_retains_revisions_and_replays_across_reopen(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        refs, definitions, bodies = _workflow(runtime, '["queued","done","queued"]')
        revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        sources = [{"kind": "state", "ref": refs["text"], "revision": revision},
                   {"kind": "definition", **definitions["text"]},
                   {"kind": "definition", **definitions["decode"]}]
        assert runtime.evaluate({"node": refs["frequencies"], "port": "value"}) == {
            "value": _tag(ROWS), "sources": sources + [{"kind": "definition", **definitions["frequencies"]}]}
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '[{"count":2,"value":"queued"},{"count":1,"value":"done"}]'}
        assert runtime.evaluate({"node": refs["select"], "port": "value"})["value"] == _tag("queued")
        assert _execution_count(runtime) == 0

        command = _submit_command(refs, definitions, "retain-frequencies")
        # Observe the real retained source invocation, independently of the receipt.
        calls = []

        def observe(frame, event, arg):
            if event == "call" and frame.f_code.co_name == "execute_frequencies":
                calls.append(frame.f_code.co_filename)

        previous = sys.getprofile()
        sys.setprofile(observe)
        try:
            receipt = runtime.invoke(command)
        finally:
            sys.setprofile(previous)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        assert len(calls) == 1 and calls[0].startswith("capture:")
        saved = runtime.read(_output(receipt))
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["definition"] == definitions["frequencies"]
        assert execution["inputs"] == {"input": {
            "value": _tag(["queued", "done", "queued"]), "sources": sources}}
        assert execution["outputs"] == {"value": saved}
        assert saved == {"value": _tag(ROWS),
                         "sources": sources + [{"kind": "definition", **definitions["frequencies"]}]}
        assert runtime.inspect(definitions["frequencies"]["ref"])["body"] == bodies["frequencies"]
        assert _execution_count(runtime) == 1

        _set_text(runtime, refs["text"], '["done","queued","queued","hold","queued","hold"]')
        new_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        assert new_revision != revision
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '[{"count":3,"value":"queued"},{"count":2,"value":"hold"},{"count":1,"value":"done"}]'}
        later_command = {**command, "id": "retain-later-frequencies"}
        later = runtime.invoke(later_command)
        assert later["disposition"] == "accepted" and later["error"] is None
        later_saved = runtime.read(_output(later))
        assert later_saved["value"] == _tag([
            {"value": "done", "count": 1}, {"value": "queued", "count": 3}, {"value": "hold", "count": 2}])
        assert later_saved["sources"] == [{"kind": "state", "ref": refs["text"], "revision": new_revision},
                                         *saved["sources"][1:]]
        assert runtime.read(_output(receipt)) == saved
        assert _execution_count(runtime) == 2

    with open_workspace(workspace) as runtime:
        def forbidden(*args, **kwargs):
            raise AssertionError("Replay must not evaluate or read retained source again")

        with monkeypatch.context() as replay:
            replay.setattr(runtime, "_leaf", forbidden)
            replay.setattr(runtime.sources, "read", forbidden)
            assert runtime.invoke(command) == receipt
            assert runtime.invoke(later_command) == later
            assert runtime.read(_output(receipt)) == saved
            assert runtime.read(_output(later)) == later_saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.inspect(definitions["frequencies"]["ref"])["body"] == bodies["frequencies"]
        assert _execution_count(runtime) == 2


def test_scalar_failure_corrected_text_fresh_command_and_durable_failure_replay(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        refs, definitions, _ = _workflow(runtime, '"private-not-an-array"')
        command = _submit_command(refs, definitions, "failed-frequencies")
        receipt = runtime.invoke(command)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed"
        assert failed["outputs"] is None
        assert failed["dispatch"] == "not_dispatched"
        assert failed["error"] == {"code": "invalid_command", "message": MESSAGE, "refs": [], "evidence": []}
        assert failed["inputs"]["input"]["value"] == _tag("private-not-an-array")
        assert runtime.read(_output(receipt))["error"]["code"] == "execution_unsuccessful"
        _set_text(runtime, refs["text"], '["queued","done","queued"]')
        corrected = {**command, "id": "corrected-frequencies"}
        recovered = runtime.invoke(corrected)
        assert recovered["disposition"] == "accepted" and recovered["error"] is None
        assert recovered["refs"]["execution"] != receipt["refs"]["execution"]
        assert runtime.read(_output(recovered))["value"] == _tag(ROWS)
        assert _execution_count(runtime) == 2
    with open_workspace(workspace) as runtime:
        assert runtime.invoke(command) == receipt
        assert runtime.invoke(corrected) == recovered
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert runtime.read(_output(receipt))["error"]["code"] == "execution_unsuccessful"
        assert runtime.read(_output(recovered))["value"] == _tag(ROWS)
        assert _execution_count(runtime) == 2
