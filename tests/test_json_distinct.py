"""Independent value and Runtime-boundary tests for stable JSON distinctness."""

from copy import deepcopy
from contextlib import closing
import hashlib
import importlib
import math
from pathlib import Path
import sqlite3
import uuid

import pytest

from plaina import json_distinct, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import encode_json


ROOT = Path(__file__).resolve().parents[1]
MESSAGE = "Stable distinct JSON values rejected the request"


def _tag(value):
    return {"kind": "json", "value": value}


def _command(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex,
                              "op": operation, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    assert receipt["error"] is None, receipt
    return receipt


def _publish(runtime, owner, module=None, *, name=None, content=None):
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
    root = _command(runtime, "composition.create", {"name": "Stable distinct"})["refs"]["composition"]
    distinct_code = _publish(runtime, root, json_distinct)
    library_code = _publish(runtime, root, node_library)
    text_code = _publish(runtime, root, importlib.import_module("plaina.text"))
    definitions = {
        "text": _put(runtime, text_definition(text_code)),
        "decode": _put(runtime, node_library.node_definition(library_code, "decode_json")),
        "distinct": _put(runtime, json_distinct.distinct_definition(distinct_code)),
        "encode": _put(runtime, node_library.node_definition(library_code, "encode_json")),
    }
    edits = [_add("text", definitions["text"], state={"text": document}),
             *[_add(key, definitions[key]) for key in ("decode", "distinct", "encode")],
             _connect("text", "decode"), _connect("decode", "distinct"),
             _connect("distinct", "encode")]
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


def test_distinct_values_use_stable_strict_structural_equality_and_detach():
    values = [None, False, 0, 0.0, -0.0, True, 1, 1.0,
              {"__proto__": {"a/b.": [None, False]}},
              {"a/b.": [None, False], "__proto__": {"x": 1}},
              [1, 2], [2, 1], [1, 2], None, False, 0, 0.0, -0.0,
              {"__proto__": {"x": 1}, "a/b.": [None, False]},
              {"workspace": "missing", "object": "never-dereferenced"},
              {"object": "never-dereferenced", "workspace": "missing"}]
    original = encode_json(values)
    result = json_distinct.distinct_values(values)

    assert encode_json(result) == (
        b'[null,false,0,0.0,-0.0,true,1,1.0,{"__proto__":{"a/b.":[null,false]}},'
        b'{"a/b.":[null,false],"__proto__":{"x":1}},[1,2],[2,1],'
        b'{"workspace":"missing","object":"never-dereferenced"}]')
    assert math.copysign(1.0, result[3]) == 1.0
    assert math.copysign(1.0, result[4]) == -1.0
    assert encode_json(values) == original
    result[8]["__proto__"]["added"] = True
    assert encode_json(values) == original


def _assert_error(error, code):
    assert error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


@pytest.mark.parametrize("value,code", [
    (None, "invalid_command"), ((), "invalid_command"),
    ([float("nan")], "invalid_command"), ([float("inf")], "invalid_command"),
    (["\ud800"], "invalid_utf8"), ({}, "invalid_command"),
])
def test_distinct_values_rejects_invalid_operands_without_payloads(value, code):
    with pytest.raises(ApiError) as failure:
        json_distinct.distinct_values(value)
    _assert_error(failure.value.error, code)


@pytest.mark.parametrize("later,code", [
    (object(), "invalid_command"), (float("nan"), "invalid_command"),
    (float("-inf"), "invalid_command"), ({1: "private"}, "invalid_command"),
    (("private",), "invalid_command"), (b"private", "invalid_command"),
    ("private\ud800", "invalid_utf8"), ({"private\udfff": 1}, "invalid_utf8"),
])
def test_invalid_later_members_cannot_hide_behind_duplicates(later, code):
    with pytest.raises(ApiError) as failure:
        json_distinct.distinct_values(["private", "private", later])
    _assert_error(failure.value.error, code)


def test_subclasses_are_not_builtin_json_values():
    class List(list):
        pass

    class Number(int):
        pass

    for value in (List([1]), [1, 1, Number(1)]):
        with pytest.raises(ApiError) as failure:
            json_distinct.distinct_values(value)
        _assert_error(failure.value.error, "invalid_command")


def test_distinct_validates_members_after_duplicates_and_bounded_whole_input():
    with pytest.raises(ApiError) as failure:
        json_distinct.distinct_values([1, 1, object()])
    assert failure.value.error["code"] == "invalid_command"

    cycle = []
    cycle.append(cycle)
    with pytest.raises(ApiError) as failure:
        json_distinct.distinct_values([cycle])
    assert failure.value.error["code"] == "invalid_command"
    assert cycle[0] is cycle

    with pytest.raises(ApiError) as failure:
        json_distinct.distinct_values([0] * 1025)
    assert failure.value.error["code"] == "size_limit"

    nested = 0
    for _ in range(16):
        nested = [nested]
    with pytest.raises(ApiError) as failure:
        json_distinct.distinct_values([nested])
    assert failure.value.error["code"] == "size_limit"


def test_inclusive_byte_value_count_and_depth_budgets():
    assert json_distinct.distinct_values([]) == []
    assert json_distinct.distinct_values([0] * 1024) == [0]
    # Compact UTF-8 wire bytes include the outer array and quotes: 4 + 65532.
    exact_bytes = ["\u00e9" * 32766]
    assert len(encode_json(exact_bytes)) == 65536
    assert json_distinct.distinct_values(exact_bytes) == exact_bytes
    # 1 outer array + 1023 * (1 array + 15 scalars) + (1 array + 14 scalars).
    exact_values = [[0] * 15 for _ in range(1023)] + [[0] * 14]
    assert json_distinct.distinct_values(exact_values) == [[0] * 15, [0] * 14]
    nested = 0
    for _ in range(15):
        nested = [nested]
    assert json_distinct.distinct_values([nested]) == [nested]
    overflows = [
        [exact_bytes[0] + "x"],
        exact_values[:-1] + [[0] * 15],
        [[nested]],
        [0] * 1025,
    ]
    for value in overflows:
        with pytest.raises(ApiError) as failure:
            json_distinct.distinct_values(value)
        _assert_error(failure.value.error, "size_limit")


def test_definition_declares_generic_pure_leaf_and_detaches_code():
    code = {"source": {"workspace": "w", "object": "capture"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    body = json_distinct.distinct_definition(code)
    assert [port["id"] for port in body["ports"]] == ["input", "run", "value"]
    assert body["ports"][0]["type"] == body["ports"][2]["type"]
    assert body["ports"][1] == {"id": "run", "direction": "in", "type": {"type": "null"},
                                 "cardinality": "one", "mode": "action"}
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False},
                              "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"]["entrypoint"] == "execute_distinct"
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert code["source"]["object"] == "capture"


def test_text_decode_distinct_encode_retains_result_and_replays_without_evaluation(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    sink_path = tmp_path / "sink.json"
    sink_path.write_bytes(b"scratch-preimage\n")
    document = '[null,false,0,0.0,-0.0,{"__proto__":2,"a/b.":1},{"a/b.":1,"__proto__":2},[1,2],[1,2]]'
    values = [None, False, 0, 0.0, -0.0, {"__proto__": 2, "a/b.": 1},
              {"a/b.": 1, "__proto__": 2}, [1, 2], [1, 2]]
    selected = [None, False, 0, 0.0, -0.0, {"__proto__": 2, "a/b.": 1}, [1, 2]]
    encoded = '[null,false,0,0.0,-0.0,{"__proto__":2,"a/b.":1},[1,2]]'
    changed = '["later","later",false]'
    with open_workspace(workspace) as runtime:
        refs, definitions = _workflow(runtime, document, sink_path)
        revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        sources = [{"kind": "state", "ref": refs["text"], "revision": revision},
                   {"kind": "definition", **definitions["text"]},
                   {"kind": "definition", **definitions["decode"]}]
        assert _execution_count(runtime) == 0
        output = runtime.evaluate({"node": refs["encode"], "port": "value"})
        assert output == {"value": {"kind": "text", "value": encoded},
                          "sources": sources + [{"kind": "definition", **definitions[key]}
                                                for key in ("distinct", "encode")]}
        assert runtime.evaluate({"node": refs["encode"], "port": "value"}) == output
        assert runtime.evaluate({"node": refs["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert _execution_count(runtime) == 0
        assert sink_path.read_bytes() == b"scratch-preimage\n"

        command = {"id": "retain-distinct", "op": "execution.submit",
                   "args": _submit_args(refs["distinct"], definitions["distinct"])}
        receipt = runtime.invoke(command)
        assert receipt["disposition"] == "accepted"
        assert receipt["error"] is None
        saved = runtime.read(_output(receipt))
        assert saved == {"value": _tag(selected),
            "sources": sources + [{"kind": "definition", **definitions["distinct"]}]}
        assert math.copysign(1.0, saved["value"]["value"][3]) == 1.0
        assert math.copysign(1.0, saved["value"]["value"][4]) == -1.0
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["definition"] == definitions["distinct"]
        assert execution["inputs"] == {
            "input": {"value": _tag([None, False, 0, 0.0, -0.0,
                                       {"__proto__": 2, "a/b.": 1},
                                       {"__proto__": 2, "a/b.": 1}, [1, 2], [1, 2]]),
                       "sources": sources}}
        assert execution["outputs"] == {"value": saved}
        assert _execution_count(runtime) == 1
        assert sink_path.read_bytes() == b"scratch-preimage\n"
        _set_text(runtime, refs["text"], changed)
        new_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        assert new_revision != revision
        assert _execution_count(runtime) == 1
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '["later",false]'}
        later = runtime.invoke({**command, "id": "retain-distinct-later"})
        assert later["error"] is None
        later_saved = runtime.read(_output(later))
        later_sources = [{"kind": "state", "ref": refs["text"], "revision": new_revision},
                         *sources[1:]]
        assert later_saved == {"value": _tag(["later", False]),
            "sources": later_sources + [{"kind": "definition", **definitions["distinct"]}]}
        assert runtime.inspect(later["refs"]["execution"])["body"]["inputs"] == {
            "input": {"value": _tag(["later", "later", False]), "sources": later_sources}}
        assert runtime.invoke(command) == receipt
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert _execution_count(runtime) == 2
        assert sink_path.read_bytes() == b"scratch-preimage\n"

    with open_workspace(workspace) as runtime:
        # Fail independently on fresh leaf/source reads, even if a buggy replay
        # discards a reevaluation and returns the same durable receipt.
        calls = []

        def forbidden_read(*args, **kwargs):
            calls.append("fresh read")
            raise AssertionError("Replay must not evaluate leaves or read sources")

        with monkeypatch.context() as replay:
            replay.setattr(runtime, "_leaf", forbidden_read)
            replay.setattr(runtime.sources, "read", forbidden_read)
            for _ in range(2):
                assert runtime.invoke(command) == receipt
                assert runtime.read(_output(receipt)) == saved
                assert runtime.read(_output(later)) == later_saved
            assert calls == []
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.inspect(later["refs"]["execution"])["body"]["status"] == "succeeded"
        assert _execution_count(runtime) == 2
        assert sink_path.read_bytes() == b"scratch-preimage\n"
        # Prove the ordinary connected consumer is capable of a real effect,
        # and that only its own explicit action activates it.
        _command(runtime, "execution.submit", _submit_args(refs["sink"], definitions["sink"]), "write-sink")
        assert sink_path.read_bytes() == b'scratch-preimage\n["later",false]'
        assert _execution_count(runtime) == 3


@pytest.mark.parametrize("value,code", [
    (["private", "private", "x" * 65536], "size_limit"),
    ([0] * 1025, "size_limit"),
    ([[0] * 15 for _ in range(1024)], "size_limit"),
    ("private-not-an-array", "invalid_command"),
])
def test_admitted_failures_corrected_fresh_commands_and_reopen(tmp_path, value, code):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = _command(runtime, "composition.create", {"name": "Recovery"})["refs"]["composition"]
        definition = _put(runtime, json_distinct.distinct_definition(_publish(runtime, root, json_distinct)))
        node = _edit(runtime, root, [_add("distinct", definition)])["distinct"]
        args = _submit_args(node, definition, {"input": _tag(value)})
        receipt = _command(runtime, "execution.submit", args, "failed-distinct")
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed"
        assert failed["outputs"] is None
        assert failed["dispatch"] == "not_dispatched"
        _assert_error(failed["error"], code)
        assert failed["inputs"] == {"input": {"value": _tag(value), "sources": []}}
        assert runtime.read(_output(receipt))["error"]["code"] == "execution_unsuccessful"
        corrected = _submit_args(node, definition, {"input": _tag(["fixed", "fixed", False, 0])})
        recovered = _command(runtime, "execution.submit", corrected, "corrected-distinct")
        assert recovered["refs"]["execution"] != receipt["refs"]["execution"]
        assert encode_json(runtime.read(_output(recovered))["value"]) == b'{"kind":"json","value":["fixed",false,0]}'
        assert _execution_count(runtime) == 2
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert runtime.read(_output(receipt))["error"]["code"] == "execution_unsuccessful"
        assert _command(runtime, "execution.submit", args, "failed-distinct") == receipt
        assert _command(runtime, "execution.submit", corrected, "corrected-distinct") == recovered
        assert runtime.read(_output(recovered))["value"] == _tag(["fixed", False, 0])
        assert _execution_count(runtime) == 2


def test_malformed_upstream_rejection_precedes_distinct_admission_and_recovers(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        refs, definitions = _workflow(runtime, '["private",')
        args = _submit_args(refs["distinct"], definitions["distinct"])
        rejected = runtime.invoke({"id": "malformed", "op": "execution.submit", "args": args})
        assert rejected["disposition"] == "rejected"
        assert rejected["refs"] == {}
        assert rejected["error"] == {"code": "invalid_json",
            "message": "Data transformation rejected: invalid_json", "refs": [], "evidence": []}
        assert _execution_count(runtime) == 0
        _set_text(runtime, refs["text"], '["fixed","fixed",null]')
        recovered = _command(runtime, "execution.submit", args, "corrected-json")
        assert runtime.read(_output(recovered))["value"] == _tag(["fixed", None])
        assert _execution_count(runtime) == 1
    with open_workspace(workspace) as runtime:
        assert runtime.invoke({"id": "malformed", "op": "execution.submit", "args": args}) == rejected
        assert runtime.read(_output(recovered))["value"] == _tag(["fixed", None])
        assert _execution_count(runtime) == 1
