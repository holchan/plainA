"""Literal multi-key oracles and installed, captured Runtime workflows."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib
import importlib.metadata
import json
import math
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

import pytest

from plaina.api import ApiError, validate_record
from plaina.definitions import text_definition
import plaina.json_sort_keys as sorting
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json
from plaina.sources import FileStore


ROWS = [
    {"id": "a", "team": "x", "rank": 1},
    {"id": "b", "team": "y", "rank": 2},
    {"id": "c", "team": "x", "rank": 3},
    {"id": "d", "team": "x", "rank": 3},
]
KEYS = [{"path": ["team"], "descending": False},
        {"path": ["rank"], "descending": True}]
ORDERED = [
    {"id": "c", "team": "x", "rank": 3},
    {"id": "d", "team": "x", "rank": 3},
    {"id": "a", "team": "x", "rank": 1},
    {"id": "b", "team": "y", "rank": 2},
]
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


def key(path, descending=False):
    return {"path": path, "descending": descending}


def refuses(values, keys, code):
    with pytest.raises(ApiError) as caught:
        sorting.sort_by_keys(values, keys)
    assert caught.value.error == {
        "code": code, "message": "JSON sort keys rejected: " + code,
        "refs": [], "evidence": []}


def test_primary_secondary_order_complete_records_and_detached_ties():
    rows, keys = deepcopy(ROWS), deepcopy(KEYS)
    result = sorting.sort_by_keys(rows, keys)
    assert result == ORDERED
    assert rows == ROWS and keys == KEYS
    result[0]["rank"] = []
    assert sorting.sort_by_keys(rows, keys) == ORDERED
    assert rows == ROWS
    shared = {"k": 1, "payload": [None, False, {"$ref": "literal"}]}
    result = sorting.sort_by_keys([shared, shared], [key(["k"])])
    result[0]["payload"][2]["$ref"] = "changed"
    assert result[1] == shared


@pytest.mark.parametrize("keys,ids", [
    ([key(["team"]), key(["rank"], True)], ["c", "d", "a", "b"]),
    ([key(["team"], True), key(["rank"])], ["b", "a", "c", "d"]),
    ([key(["rank"], True), key(["team"])], ["c", "d", "b", "a"]),
])
def test_mixed_directions_and_key_priority(keys, ids):
    assert [row["id"] for row in sorting.sort_by_keys(ROWS, keys)] == ids


def test_three_keys_nested_literal_paths_and_integer_columns():
    rows = [
        {"id": "a", "a/b": {"a.b": [{"": "x"}]}, "0": 2, "col": [1]},
        {"id": "b", "a/b": {"a.b": [{"": "x"}]}, "0": 2, "col": [3]},
        {"id": "c", "a/b": {"a.b": [{"": "x"}]}, "0": 1, "col": [0]},
        {"id": "d", "a/b": {"a.b": [{"": "y"}]}, "0": 0, "col": [9]},
    ]
    keys = [key(["a/b", "a.b", 0, ""]), key(["0"]), key(["col", 0], True)]
    assert [row["id"] for row in sorting.sort_by_keys(rows, keys)] == ["c", "b", "a", "d"]
    assert sorting.sort_by_keys([[1, "b"], [1, "a"]], [key([0]), key([1])]) == [[1, "a"], [1, "b"]]
    assert sorting.sort_by_keys([{"__proto__": 2}, {"__proto__": 1}], [key(["__proto__"])]) == [
        {"__proto__": 1}, {"__proto__": 2}]


def test_exact_large_numbers_equal_numeric_representations_and_zero_signs():
    rows = [{"id": label, "group": "x", "n": number} for label, number in [
        ("adjacent", 9007199254740993), ("one-float", 1.0), ("one-int", 1),
        ("negative-zero", -0.0), ("positive-zero", 0.0), ("zero-int", 0),
        ("near", 9007199254740992), ("huge", 10**400), ("finite", 1e308)]]
    result = sorting.sort_by_keys(rows, [key(["group"]), key(["n"], True)])
    assert [r["id"] for r in result] == [
        "huge", "finite", "adjacent", "near", "one-float", "one-int",
        "negative-zero", "positive-zero", "zero-int"]
    numbers = {row["id"]: row["n"] for row in result}
    assert type(numbers["huge"]) is int and numbers["huge"] == 10**400
    assert type(numbers["one-int"]) is int and type(numbers["one-float"]) is float
    assert math.copysign(1, numbers["negative-zero"]) == -1
    assert math.copysign(1, numbers["positive-zero"]) == 1


def test_scalar_empty_paths_unicode_without_coercion_or_normalization():
    assert sorting.sort_by_keys([3, 1, 2], [key([])]) == [1, 2, 3]
    assert sorting.sort_by_keys(["é", "a", "🚀", "e\u0301", "A", ""], [key([])]) == [
        "", "A", "a", "e\u0301", "é", "🚀"]
    assert sorting.sort_by_keys([], [key(["absent", 0])]) == []


@pytest.mark.parametrize("rows,keys", [
    ([{"k": 1}, {}], [key(["k"])]),
    ([{"a": 1, "b": 2}, {"a": 0}], [key(["a"]), key(["b"])]),
    ([{"a": 1, "b": 2}, {"a": 0, "b": "2"}], [key(["a"]), key(["b"])]),
    ([{"a": "x", "b": 2}, {"a": 0, "b": 1}], [key(["a"]), key(["b"])]),
    *[([{"k": value}], [key(["k"])]) for value in (None, True, False, [], {})],
    ([[1], []], [key([0])]),
    ([{"k": {"0": 1}}], [key(["k", 0])]),
    ([{"k": [1]}], [key(["k", "0"])]),
])
def test_missing_later_paths_and_mixed_families_reject_whole_request(rows, keys):
    before = deepcopy(rows)
    refuses(rows, keys, "invalid_selection")
    assert rows == before


class ListSubclass(list):
    pass


class DictSubclass(dict):
    pass


class StringSubclass(str):
    pass


class IntSubclass(int):
    pass


class FloatSubclass(float):
    pass


@pytest.mark.parametrize("rows,keys", [
    ((), [key([])]), (ListSubclass(), [key([])]), ([], (key([]),)),
    ([], ListSubclass([key([])])), ([], [DictSubclass(key([]))]),
    *[([], [spec]) for spec in ({}, {"path": []}, {"descending": False},
                                {**key([]), "unused": 1}, None, [])],
    *[([], [key(path)]) for path in ((), ListSubclass(), None)],
    *[([], [key([segment])]) for segment in (
        True, False, None, -1, 0.0, [], {}, StringSubclass("k"), IntSubclass(0))],
    *[([], [key([], flag)]) for flag in (0, 1, None, "false", [])],
    # A malformed unused spec must fail even after an otherwise valid key.
    ([], [key([]), {"path": [], "descending": False, "later": "private-payload"}]),
    *[([{"k": 1, "unselected": value}], [key(["k"])]) for value in (
        ListSubclass(), DictSubclass(), StringSubclass("x"), IntSubclass(1),
        FloatSubclass(1), (), b"x", float("nan"), float("inf"), -float("inf"))],
    ([{"k": 1}, {1: "later"}], [key(["k"])]),
])
def test_strict_types_and_complete_unselected_data(rows, keys):
    refuses(rows, keys, "invalid_command")


@pytest.mark.parametrize("rows,keys", [
    ([], [key(["\ud800"])]),
    ([], [key([]), key(["\udfff"])]),
    ([{"k": 1, "unselected": "\ud800"}], [key(["k"])]),
    ([{}, {"\ud800": 1}], [key(["missing"])]),
])
def test_invalid_unicode_in_later_selectors_and_unselected_data(rows, keys):
    refuses(rows, keys, "invalid_utf8")


def test_cycles_and_decimal_conversion_guard():
    cyclic = {"k": 1}
    cyclic["later"] = cyclic
    refuses([cyclic], [key(["k"])], "invalid_command")
    assert cyclic["later"] is cyclic
    cyclic_keys = [key([])]
    cyclic_keys[0]["path"].append(cyclic_keys)
    refuses([], cyclic_keys, "invalid_command")
    refuses([{"k": 1, "later": 10**5000}], [key(["k"])], "size_limit")


def test_inclusive_row_key_path_and_segment_integer_bounds():
    assert sorting.sort_by_keys([0] * 1024, [key([])] * 16) == [0] * 1024
    refuses([0] * 1025, [key([])], "size_limit")
    refuses([], [], "size_limit")
    refuses([], [key([])] * 17, "size_limit")
    assert sorting.sort_by_keys([], [key(["k"] * 32)]) == []
    refuses([], [key(["k"] * 33)], "size_limit")
    assert sorting.sort_by_keys([], [key([2**256 - 1])]) == []
    refuses([], [key([2**256])], "size_limit")
    refuses([[]], [key([2**256 - 1])], "invalid_selection")


def test_inclusive_combined_byte_budget():
    keys = [key(["k"])]
    overhead = len(encode_json({"values": [{"k": 0, "later": ""}], "keys": keys}))
    rows = [{"k": 0, "later": "x" * (65536 - overhead)}]
    assert len(encode_json({"values": rows, "keys": keys}, limits=LIMITS)) == 65536
    result = sorting.sort_by_keys(rows, keys)
    encode_json({"kind": "json", "value": result}, limits=LIMITS)
    assert result == rows
    rows[0]["later"] += "x"
    refuses(rows, keys, "size_limit")
    refuses([{"k": 0, "later": "x" * 33000}], [key(["x" * 33000])], "size_limit")


def test_inclusive_combined_depth_and_value_budgets():
    nested = 0
    for _ in range(14):
        nested = [nested]
    assert sorting.sort_by_keys([nested], [key([0] * 14)]) == [nested]
    refuses([[nested]], [key([])], "size_limit")
    # Twelve request/member/selector occurrences plus these scalar leaves.
    rows, keys = [[0] * 16372], [key([0])]
    encode_json({"values": rows, "keys": keys}, limits=LIMITS)
    assert sorting.sort_by_keys(rows, keys) == rows
    refuses([[0] * 16373], keys, "size_limit")


def test_detached_pure_declaration_and_direct_observation_abi():
    code = {"source": {"workspace": "absent", "object": "absent"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = sorting.sort_keys_definition(code)
    select = library.node_definition(code, "select")
    assert body["ports"][0] == select["ports"][0]
    assert body["ports"][1] == {**select["ports"][0], "id": "keys"}
    assert body["ports"][2:] == select["ports"][2:]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**code, "entrypoint": "execute_sort_keys"}}
    validate_record("Definition", body)
    body["ports"][1]["type"]["properties"]["kind"]["const"] = "changed"
    assert body["ports"][0]["type"] == select["ports"][0]["type"]
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert code == original
    assert sorting.sort_keys_definition(code) == {**select,
        "ports": [select["ports"][0], {**select["ports"][0], "id": "keys"}, *select["ports"][2:]],
        "implementation": {"kind": "python", "code": {**code, "entrypoint": "execute_sort_keys"}}}
    assert sorting.execute_sort_keys(None, {
        "input": {"value": tagged(ROWS), "sources": []},
        "keys": {"value": tagged(KEYS), "sources": []}}) == {"value": tagged(ORDERED)}


def tagged(value):
    return {"kind": "json", "value": value}


def command(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


def publish(runtime, module, factory, source_bytes=None):
    assert isinstance(runtime.sources, FileStore)
    data = Path(module.__file__).read_bytes() if source_bytes is None else source_bytes
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Run against an isolated installed candidate wheel"
    code = {"source": runtime.sources.retain(data), "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}
    body = factory(code)
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}, code


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]


def add(name, definition, settings=None, state=None):
    child = {"key": name, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def connect(source, target):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": "input"}, "order": 0, "read": "current"}}


def graph(runtime, rows=ROWS, keys=KEYS, sort_source=None):
    definitions, captures = {}, {}
    modules = {"text": importlib.import_module("plaina.text"), "sort": sorting,
               "decode_json": library, "select": library, "encode_json": library}
    for name, module in modules.items():
        factory = (text_definition if name == "text" else sorting.sort_keys_definition
                   if name == "sort" else lambda code, name=name: library.node_definition(code, name))
        definitions[name], captures[name] = publish(
            runtime, module, factory, sort_source if name == "sort" else None)
    root = command(runtime, "composition.create", {"name": "Team report"})["refs"]["composition"]
    refs = edit(runtime, root, [
        add("text", definitions["text"], state={"text": json.dumps(rows)}),
        add("decode", definitions["decode_json"]),
        add("sort", definitions["sort"], {"keys": tagged(keys)}),
        add("select", definitions["select"], {"path": tagged([0, "id"])}),
        add("encode", definitions["encode_json"]),
        connect("text", "decode"), connect("decode", "sort"),
        connect("sort", "select"), connect("sort", "encode"),
    ])
    return root, refs, definitions, captures


def execution_rows(runtime):
    # Independent database readback detects rewrites as well as new occurrences.
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return {table: db.execute(query).fetchall() for table, query in {
            "executions": "SELECT * FROM executions ORDER BY id",
            "objects": "SELECT * FROM objects WHERE kind='execution' ORDER BY id",
            "slots": "SELECT * FROM slots ORDER BY parent, edge, iteration",
            "revisions": "SELECT * FROM revisions WHERE object_id IN (SELECT id FROM executions) "
                         "ORDER BY object_id, kind, revision"}.items()}


def submission(runtime, node, inputs=None):
    return {"target": {"node": node, "port": "run"},
            "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
            "inputs": inputs or {}, "parent": None}


def output_request(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def evaluate(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


@contextmanager
def sort_calls():
    calls = []
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and frame.f_code.co_name == "sort_by_keys":
            calls.append(frame.f_code.co_filename)

    sys.setprofile(observe)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def test_installed_candidate_bytes_and_real_artifact_hash(tmp_path):
    source = Path(__file__).resolve().parents[1] / "src" / "plaina" / "json_sort_keys.py"
    installed = Path(sorting.__file__).resolve()
    assert installed != source
    assert installed.read_bytes() == source.read_bytes()
    metadata = importlib.metadata.distribution("plaina")
    receipt = json.loads(metadata.read_text("direct_url.json"))
    from urllib.parse import unquote, urlparse
    from urllib.request import url2pathname

    wheel = Path(url2pathname(unquote(urlparse(receipt["url"]).path)))
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert receipt["archive_info"]["hashes"]["sha256"] == digest
    with open_workspace(tmp_path / "workspace") as runtime:
        assert runtime.describe()["artifact_sha256"] == digest


@pytest.mark.parametrize("source_newlines", ["installed", "crlf"])
def test_retained_graph_fresh_edit_reopen_and_replay_without_evaluation(tmp_path, source_newlines):
    source_bytes = Path(sorting.__file__).read_bytes()
    if source_newlines == "crlf":
        source_bytes = source_bytes.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        assert b"\r\n" in source_bytes
        assert b"\n" not in source_bytes.replace(b"\r\n", b"")
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        assert all(not rows for rows in execution_rows(runtime).values())
        root, refs, definitions, captures = graph(runtime, sort_source=source_bytes)
        assert all(not rows for rows in execution_rows(runtime).values())
        baseline = execution_rows(runtime)
        assert evaluate(runtime, refs["sort"])["value"] == tagged(ORDERED)
        assert evaluate(runtime, refs["select"])["value"] == tagged("c")
        assert evaluate(runtime, refs["encode"])["value"] == {
            "kind": "text", "value": '[{"id":"c","rank":3,"team":"x"},{"id":"d","rank":3,"team":"x"},'
                                     '{"id":"a","rank":1,"team":"x"},{"id":"b","rank":2,"team":"y"}]'}
        edit(runtime, root, [{"kind": "settings", "child": "select", "settings": {"path": tagged([1, "id"])}}])
        assert evaluate(runtime, refs["select"])["value"] == tagged("d")
        assert execution_rows(runtime) == baseline
        args = submission(runtime, refs["sort"])
        accepted = {"id": "original", "op": "execution.submit", "args": args}
        with sort_calls() as calls:
            receipt = runtime.invoke(accepted)
        assert receipt["error"] is None
        assert len(calls) == 1 and calls[0].startswith("capture:")
        original = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert original["status"] == "succeeded" and original["definition"] == definitions["sort"]
        assert original["inputs"]["input"]["value"] == tagged(ROWS)
        assert original["inputs"]["keys"] == {"value": tagged(KEYS), "sources": []}
        state_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        sources = [{"kind": "state", "ref": refs["text"], "revision": state_revision},
                   {"kind": "definition", **definitions["text"]},
                   {"kind": "definition", **definitions["decode_json"]}]
        assert original["inputs"]["input"]["sources"] == sources
        saved = runtime.read(output_request(receipt))
        assert saved["value"] == tagged(ORDERED)
        assert saved == original["outputs"]["value"]
        assert saved["sources"] == sources + [{"kind": "definition", **definitions["sort"]}]
        capture = captures["sort"]
        retained_source = runtime.read({"kind": "capture", "capture": capture["source"]})
        assert retained_source["value"] == {"kind": "text", "value": source_bytes.decode("utf-8")}
        assert capture["sha256"] == hashlib.sha256(source_bytes).hexdigest()
        assert hashlib.sha256(retained_source["value"]["value"].encode()).hexdigest() == capture["sha256"]
        assert len(execution_rows(runtime)["executions"]) == 1
        baseline = execution_rows(runtime)
        command(runtime, "state.compare_set", {"instance": refs["text"], "expected_revision": state_revision,
            "value": {"text": '[{"id":"new","team":"z","rank":0}]'}})
        assert evaluate(runtime, refs["sort"])["value"] == tagged([{"id": "new", "team": "z", "rank": 0}])
        assert execution_rows(runtime) == baseline
        fresh = command(runtime, "execution.submit", args, "fresh")
        new_saved = runtime.read(output_request(fresh))
        assert new_saved["value"] == tagged([{"id": "new", "team": "z", "rank": 0}])
        assert sources[0] not in new_saved["sources"]
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == original
        baseline = execution_rows(runtime)
    with open_workspace(workspace) as runtime:
        with sort_calls() as calls:
            assert runtime.read(output_request(receipt)) == saved
            assert runtime.read(output_request(fresh)) == new_saved
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == original
            assert runtime.invoke(accepted) == receipt
            assert command(runtime, "execution.submit", args, "fresh") == fresh
        assert calls == []
        assert execution_rows(runtime) == baseline
        assert runtime.read({"kind": "capture", "capture": capture["source"]}) == retained_source
        detached = runtime.read(output_request(receipt))
        detached["value"]["value"][0]["id"] = "changed"
        assert runtime.read(output_request(receipt)) == saved


@pytest.mark.parametrize("rows,keys,error", [
    ([{"team": "x", "rank": 1}, {"team": "y"}], KEYS, "invalid_selection"),
    ([{"team": "x", "rank": 1}, {"team": "y", "rank": "private-payload"}], KEYS, "invalid_selection"),
    (ROWS, [key(["team"]), {**key(["rank"]), "unused": "private-payload"}], "invalid_command"),
    ([{"team": "x", "rank": 1, "extra": "x" * 65536}], KEYS, "size_limit"),
])
def test_failed_semantic_occurrence_correct_fresh_command_and_preserve_failure(tmp_path, rows, keys, error):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, refs, definitions, _ = graph(runtime, rows, keys)
        assert evaluate(runtime, refs["sort"])["error"]["code"] == error
        assert not execution_rows(runtime)["executions"]
        args = submission(runtime, refs["sort"])
        receipt = command(runtime, "execution.submit", args, "failed")
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert receipt["disposition"] == "accepted"
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["inputs"]["keys"] == {"value": tagged(keys), "sources": []}
        assert failed["error"] == {"code": error, "message": "JSON sort keys rejected: " + error,
                                   "refs": [], "evidence": []}
        assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        command(runtime, "state.compare_set", {"instance": refs["text"],
            "expected_revision": runtime.inspect(refs["text"])["body"]["state_revision"],
            "value": {"text": json.dumps(ROWS)}})
        edit(runtime, root, [{"kind": "settings", "child": "sort", "settings": {"keys": tagged(KEYS)}}])
        baseline = execution_rows(runtime)
        assert evaluate(runtime, refs["sort"])["value"] == tagged(ORDERED)
        assert execution_rows(runtime) == baseline
        with sort_calls() as calls:
            assert command(runtime, "execution.submit", args, "failed") == receipt
        assert calls == []
        recovered = command(runtime, "execution.submit", args, "corrected")
        assert runtime.inspect(recovered["refs"]["execution"])["body"]["status"] == "succeeded"
        assert runtime.read(output_request(recovered))["value"] == tagged(ORDERED)
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert len(execution_rows(runtime)["executions"]) == 2
        baseline = execution_rows(runtime)
    with open_workspace(workspace) as runtime:
        with sort_calls() as calls:
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
            assert runtime.read(output_request(receipt))["error"]["code"] == "execution_unsuccessful"
            assert command(runtime, "execution.submit", args, "failed") == receipt
            assert runtime.read(output_request(recovered))["value"] == tagged(ORDERED)
        assert calls == [] and execution_rows(runtime) == baseline


@pytest.mark.parametrize("case,error", [
    ("missing_input", "missing_port"), ("missing_keys", "missing_port"),
    ("wrong_input", "invalid_result"), ("wrong_keys", "invalid_result"),
    ("wrong_override", "invalid_command"),
])
def test_pre_admission_missing_or_wrong_tag_creates_no_occurrence(tmp_path, case, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        definition, _ = publish(runtime, sorting, sorting.sort_keys_definition)
        root = command(runtime, "composition.create", {"name": "Admission"})["refs"]["composition"]
        settings = {"input": tagged(ROWS), "keys": tagged(KEYS)}
        if case.startswith("missing_"):
            del settings[case.removeprefix("missing_")]
        elif case != "wrong_override":
            settings[case.removeprefix("wrong_")] = {"kind": "text", "value": "private-payload"}
        node = edit(runtime, root, [add("sort", definition, settings)])["sort"]
        args = submission(runtime, node, {"keys": {"kind": "text", "value": "private-payload"}}
                          if case == "wrong_override" else None)
        baseline = execution_rows(runtime)
        with sort_calls() as calls:
            receipt = runtime.invoke({"id": "refused", "op": "execution.submit", "args": args})
        assert receipt["disposition"] == "rejected" and receipt["error"]["code"] == error
        assert "private-payload" not in str(receipt)
        assert calls == [] and execution_rows(runtime) == baseline


def test_documented_graph_example():
    guide = Path(__file__).resolve().parents[1] / "docs" / "json-sort-keys.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(guide), "exec"), {})
