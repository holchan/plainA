"""Literal gather oracles and retained workflows against an installed candidate."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import importlib.metadata
import json
import math
from pathlib import Path
import sqlite3
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname
import uuid

import pytest

from plaina import json_gather, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from plaina.sources import FileStore


ROOT = Path(__file__).resolve().parents[1]
MESSAGE = "JSON gather request rejected"
VALUES = [{"id": "a"}, None, False, {"id": "b"}]
INDICES = [3, 0, 3, 1]
SELECTED = [{"id": "b"}, {"id": "a"}, {"id": "b"}, None]
DOCUMENT = '[{"id":"a"},null,false,{"id":"b"}]'
REPORT = '[{"id":"b"},{"id":"a"},{"id":"b"},null]'


@pytest.fixture(scope="session", autouse=True)
def installed_candidate(tmp_path_factory):
    """Require real wheel provenance and independently compare candidate bytes."""
    direct = json.loads(importlib.metadata.distribution("plaina").read_text("direct_url.json"))
    wheel = Path(url2pathname(unquote(urlparse(direct["url"]).path)))
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert artifact == direct["archive_info"]["hashes"]["sha256"]
    modules = (json_gather, node_library, importlib.import_module("plaina.text"))
    evidence = {"wheel": str(wheel), "artifact_sha256": artifact, "modules": {}}
    for module in modules:
        installed = Path(module.__file__)
        assert not installed.is_relative_to(ROOT / "src")
        assert installed.read_bytes() == (ROOT / "src/plaina" / installed.name).read_bytes()
        evidence["modules"][module.__name__] = hashlib.sha256(installed.read_bytes()).hexdigest()
    scratch = tmp_path_factory.mktemp("gather-provenance")
    with open_workspace(scratch / "probe") as runtime:
        assert runtime.describe()["artifact_sha256"] == artifact
    (scratch / "provenance.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    return artifact


def tagged(value):
    return {"kind": "json", "value": value}


def refuses(values, indices, code):
    with pytest.raises(ApiError) as failure:
        json_gather.gather_values(values, indices)
    assert failure.value.error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def test_order_repetition_empty_and_independent_nested_members():
    assert json_gather.gather_values(VALUES, INDICES) == SELECTED
    assert json_gather.gather_values(VALUES, []) == []
    assert json_gather.gather_values([], []) == []
    shared = {"nested": [None, False, 0, 1.0, -0.0, "é🚀"]}
    values, indices = [shared, shared], [1, 0, 1]
    before = encode_json({"values": values, "indices": indices})
    result = json_gather.gather_values(values, indices)
    assert result == [shared, shared, shared]
    assert result[0]["nested"][0] is None and result[0]["nested"][1] is False
    assert type(result[0]["nested"][2]) is int
    assert type(result[0]["nested"][3]) is float
    assert math.copysign(1, result[0]["nested"][4]) == -1
    result[0]["nested"].append("output edit")
    assert result[1] == shared and result[2] == shared
    assert encode_json({"values": values, "indices": indices}) == before
    shared["nested"].append("caller edit")
    assert result[1]["nested"] == [None, False, 0, 1.0, -0.0, "é🚀"]


def test_position_boundaries_and_atomic_selection_refusal():
    assert json_gather.gather_values(list(range(1024)), [1023, 0]) == [1023, 0]
    assert json_gather.gather_values([None], [0] * 1024) == [None] * 1024
    refuses([None] * 1025, [], "size_limit")
    refuses([None], [0] * 1025, "size_limit")
    refuses([], [0], "invalid_selection")
    refuses(VALUES, [0, 4], "invalid_selection")
    refuses([1], [(1 << 256) - 1], "invalid_selection")
    refuses([1], [1 << 256], "size_limit")
    for index in (True, False, -1, 0.0, "0", None, [0]):
        refuses([1], [0, index], "invalid_command")


def test_builtin_types_full_unselected_validation_and_payload_free_errors():
    class ListSubclass(list):
        pass

    class DictSubclass(dict):
        pass

    class IntSubclass(int):
        pass

    class StringSubclass(str):
        pass

    for values, indices in (((), []), (ListSubclass(), []), ([], ()),
                            ([], ListSubclass()), ([1], [IntSubclass(0)])):
        refuses(values, indices, "invalid_command")
    cycle = []
    cycle.append(cycle)
    for invalid in (float("nan"), float("inf"), float("-inf"), cycle,
                    DictSubclass(), ListSubclass(), IntSubclass(1), StringSubclass("private"),
                    {1: "private"}, (1,), set(), b"private"):
        refuses(["selected", invalid], [], "invalid_command")
        refuses(["selected", invalid], [0], "invalid_command")
    refuses(["selected", "private\ud800"], [], "invalid_utf8")
    refuses(["selected", {"private\udfff": 1}], [0, 2], "invalid_utf8")
    refuses([10**5000], [], "size_limit")


def test_combined_request_and_complete_expanded_tagged_result_budgets():
    # Five wrapper/key/list occurrences plus the nested list and its children.
    assert json_gather.gather_values([[0] * 16378], []) == []
    refuses([[0] * 16379], [], "size_limit")
    nested = 0
    for _ in range(14):
        nested = [nested]
    assert json_gather.gather_values([nested], []) == []
    refuses([[nested]], [], "size_limit")
    base = len(b'{"values":[""],"indices":[]}')
    exact = "é" * ((65536 - base) // 2) + "x" * ((65536 - base) % 2)
    assert json_gather.gather_values([exact], []) == []
    refuses([exact + "x"], [], "size_limit")
    # Both operands fit individually; the complete request does not.
    large = "x" * 64000
    assert len(encode_json([large])) < 65536
    assert len(encode_json([0] * 1024)) < 65536
    refuses([large], [0] * 1024, "size_limit")
    # Repetition expands a small request beyond bytes or occurrence budgets.
    result_base = len(b'{"kind":"json","value":["",""]}')
    text = "x" * ((65536 - result_base) // 2)
    assert json_gather.gather_values([text], [0, 0]) == [text, text]
    assert len(encode_json({"values": [text + "x"], "indices": [0, 0]})) < 65536
    refuses([text + "x"], [0, 0], "size_limit")
    assert json_gather.gather_values([[0] * 14], [0] * 1024) == [[0] * 14] * 1024
    refuses([[0] * 15], [0] * 1024, "size_limit")


def command(runtime, op, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": op, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    assert receipt["error"] is None
    return receipt


def count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return db.execute("SELECT count(*) FROM executions").fetchone()[0]


def database_image(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return tuple(db.iterdump())


def publish(runtime, root, module):
    data = Path(module.__file__).read_bytes()
    file = command(runtime, "file.create", {"owner": root, "relative_path": Path(module.__file__).name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == {
        "kind": "text", "value": data.decode("utf-8")}
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]


def add(key, definition, text=None):
    child = {"key": key, "definition": definition, "settings": {}}
    if text is not None:
        child["initial_state"] = {"text": text}
    return {"kind": "add", "child": child}


def wire(source, target, port="input"):
    return {"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def args(runtime, node, inputs=None):
    return {"target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": inputs or {}, "parent": None}


def output(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def set_text(runtime, node, text):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"], "value": {"text": text}})


def state_source(runtime, node):
    return {"kind": "state", "ref": node, "revision": runtime.inspect(node)["body"]["state_revision"]}


def definition_source(definition):
    return {"kind": "definition", **definition}


@pytest.fixture
def host(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = command(runtime, "composition.create", {"name": "Ordered report"})["refs"]["composition"]
        code = publish(runtime, root, json_gather)
        yield runtime, root, code


def test_detached_ordinary_declaration_and_direct_leaf_abi(host):
    runtime, _, code = host
    original, before = deepcopy(code), database_image(runtime)
    body = json_gather.gather_definition(code)
    schema = node_library.node_definition(code, "encode_json")["ports"][0]["type"]
    assert body["ports"] == [
        *[{"id": name, "direction": "in", "mode": "value", "type": schema,
           "cardinality": "one"} for name in ("input", "indices")],
        {"id": "run", "direction": "in", "mode": "action", "type": {"type": "null"}, "cardinality": "one"},
        {"id": "value", "direction": "out", "mode": "value", "type": schema, "cardinality": "one"}]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"] == {**original, "entrypoint": "execute_gather"}
    body["implementation"]["code"]["source"]["object"] = "modified"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "text"
    assert code == original
    assert json_gather.gather_definition(code)["ports"][0]["type"] == schema
    assert database_image(runtime) == before
    observations = {"input": {"value": tagged(VALUES), "sources": []},
                    "indices": {"value": tagged(INDICES), "sources": []}}
    assert json_gather.execute_gather(None, observations) == {"value": tagged(SELECTED)}
    for bad in ({}, {**observations, "input": {"value": {"kind": "text", "value": DOCUMENT}}}):
        with pytest.raises(ApiError, match=MESSAGE):
            json_gather.execute_gather(None, bad)


def test_editable_two_decoded_arrays_retain_revisions_recover_and_reopen(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        assert runtime.describe()["limits"] == {"iterations": 2, "descendants": 8, "depth": 4,
            "retained_bytes": 1048576, "deadline_ms": 30000}
        root = command(runtime, "composition.create", {"name": "Selected report"})["refs"]["composition"]
        codes = {name: publish(runtime, root, module) for name, module in (
            ("gather", json_gather), ("library", node_library),
            ("text", importlib.import_module("plaina.text")))}
        definitions = {"text": put(runtime, text_definition(codes["text"])),
            "gather": put(runtime, json_gather.gather_definition(codes["gather"])),
            **{name: put(runtime, node_library.node_definition(codes["library"], name + "_json"))
               for name in ("decode", "encode")}}
        refs = edit(runtime, root, [add("text", definitions["text"], DOCUMENT),
            add("indices_text", definitions["text"], "[3,0,3,1]"),
            add("decode", definitions["decode"]), add("indices_decode", definitions["decode"]),
            add("gather", definitions["gather"]), add("encode", definitions["encode"]),
            wire("text", "decode"), wire("indices_text", "indices_decode"),
            wire("decode", "gather"), wire("indices_decode", "gather", "indices"),
            wire("gather", "encode")])
        # Exercise a real settings edit; connected values take precedence.
        edit(runtime, root, [{"kind": "settings", "child": "gather", "settings": {"indices": tagged([])}}])
        input_sources = [state_source(runtime, refs["text"]), definition_source(definitions["text"]),
                         definition_source(definitions["decode"])]
        index_sources = [state_source(runtime, refs["indices_text"]), definition_source(definitions["text"]),
                         definition_source(definitions["decode"])]
        # Shared definition sources are deduplicated by Runtime.
        before = database_image(runtime)
        preview = runtime.evaluate({"node": refs["gather"], "port": "value"})
        assert preview["value"] == tagged(SELECTED)
        assert preview["sources"] == input_sources + [index_sources[0], definition_source(definitions["gather"])]
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": REPORT}
        assert database_image(runtime) == before and count(runtime) == 0
        accepted_args = args(runtime, refs["gather"])
        receipt = command(runtime, "execution.submit", accepted_args, "original-gather")
        saved = runtime.read(output(receipt))
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded" and execution["dispatch"] == "not_dispatched"
        assert execution["definition"] == definitions["gather"]
        assert execution["inputs"] == {"input": {"value": tagged(VALUES), "sources": input_sources},
            "indices": {"value": tagged(INDICES), "sources": index_sources}}
        # Retained inputs are canonicalized by key (indices before input).
        assert saved == {"value": tagged(SELECTED), "sources": index_sources + [
            input_sources[0], definition_source(definitions["gather"])]}
        assert execution["outputs"] == {"value": saved}
        for name, definition in definitions.items():
            retained_code = runtime.inspect(definition["ref"])["body"]["implementation"]["code"]
            expected = codes["library" if name in ("decode", "encode") else name]
            assert retained_code == {**expected, "entrypoint": retained_code["entrypoint"]}
        set_text(runtime, refs["text"], '[{"id":"revised"},null,false,{"id":"new"}]')
        second = command(runtime, "execution.submit", accepted_args, "fresh-gather")
        fresh = runtime.read(output(second))
        assert fresh["value"] == tagged([{"id": "new"}, {"id": "revised"}, {"id": "new"}, None])
        assert state_source(runtime, refs["text"]) in fresh["sources"]
        assert input_sources[0] not in fresh["sources"]
        set_text(runtime, refs["indices_text"], "[0,4]")
        failed_receipt = command(runtime, "execution.submit", accepted_args, "bad-later-index")
        failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": "invalid_selection", "message": MESSAGE, "refs": [], "evidence": []}
        assert failed["inputs"]["indices"]["value"] == tagged([0, 4])
        assert runtime.read(output(failed_receipt))["error"]["code"] == "execution_unsuccessful"
        set_text(runtime, refs["indices_text"], "[2,1]")
        recovered = command(runtime, "execution.submit", accepted_args, "corrected-gather")
        assert runtime.read(output(recovered))["value"] == tagged([False, None])
        copy = runtime.read(output(receipt))
        copy["value"]["value"][0]["id"] = "changed observation"
        assert runtime.read(output(receipt)) == saved
        assert count(runtime) == 4
    with open_workspace(workspace) as runtime:
        before = database_image(runtime)
        calls = []

        def unexpected_evaluation(*args, **kwargs):
            calls.append("evaluation")
            raise AssertionError("replay must not evaluate or read code")

        with monkeypatch.context() as patch:
            patch.setattr(runtime, "_leaf", unexpected_evaluation)
            patch.setattr(runtime.sources, "read", unexpected_evaluation)
            assert command(runtime, "execution.submit", accepted_args, "original-gather") == receipt
            assert command(runtime, "execution.submit", accepted_args, "bad-later-index") == failed_receipt
            assert runtime.read(output(receipt)) == saved
            assert runtime.read(output(second)) == fresh
            assert runtime.read(output(recovered))["value"] == tagged([False, None])
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
            assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
        assert calls == [] and database_image(runtime) == before and count(runtime) == 4
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": "[false,null]"}
        assert count(runtime) == 4


def test_missing_and_wrong_tag_inputs_refuse_before_occurrence_admission(host):
    runtime, root, code = host
    definition = put(runtime, json_gather.gather_definition(code))
    node = edit(runtime, root, [add("gather", definition)])["gather"]
    for inputs, expected in (({}, "missing_port"), ({"input": tagged([])}, "missing_port"),
            ({"input": tagged([]), "indices": {"kind": "text", "value": "[]"}}, "invalid_command")):
        receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": "execution.submit", "args": args(runtime, node, inputs)})
        assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
        assert receipt["error"]["code"] == expected
        assert count(runtime) == 0


def test_expanded_output_budget_failure_is_retained_without_partial_output(host):
    runtime, root, code = host
    node = edit(runtime, root, [add("gather", put(runtime, json_gather.gather_definition(code)))])["gather"]
    inputs = {"input": tagged(["x" * 40000]), "indices": tagged([0, 0])}
    receipt = command(runtime, "execution.submit", args(runtime, node, inputs))
    execution = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert execution["status"] == "failed" and execution["outputs"] is None
    assert execution["error"] == {"code": "size_limit", "message": MESSAGE, "refs": [], "evidence": []}
    assert execution["inputs"] == {name: {"value": value, "sources": []} for name, value in inputs.items()}
