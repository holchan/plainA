"""Literal ordering oracles and real installed Runtime persistence boundaries."""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib
import math
from pathlib import Path
import sqlite3
import sys
import uuid

import pytest

from plaina.api import ApiError, validate_record
from plaina.definitions import text_definition
import plaina.json_sort as sorting
import plaina.node_library as library
from plaina.runtime import open_workspace
from plaina.serialization import encode_json
from plaina.sources import FileStore


RECORDS = [
    {"id": "b", "rank": 2, "extra": None},
    {"id": "a", "rank": 1, "extra": False},
    {"id": "c", "rank": 2, "extra": 0},
]
ASCENDING = [
    {"id": "a", "rank": 1, "extra": False},
    {"id": "b", "rank": 2, "extra": None},
    {"id": "c", "rank": 2, "extra": 0},
]
DESCENDING = [
    {"id": "b", "rank": 2, "extra": None},
    {"id": "c", "rank": 2, "extra": 0},
    {"id": "a", "rank": 1, "extra": False},
]
DOCUMENT = '[{"id":"b","rank":2,"extra":null},{"id":"a","rank":1,"extra":false},{"id":"c","rank":2,"extra":0}]'
ENCODED = '[{"extra":false,"id":"a","rank":1},{"extra":null,"id":"b","rank":2},{"extra":0,"id":"c","rank":2}]'


def refuses(values, path, code, **kwargs):
    with pytest.raises(ApiError) as caught:
        sorting.sort_values(values, path, **kwargs)
    assert caught.value.error == {"code": code, "message": "JSON sort rejected: " + code,
                                  "refs": [], "evidence": []}


@pytest.mark.parametrize("descending,expected", [(False, ASCENDING), (True, DESCENDING)])
def test_complete_records_and_stable_ties(descending, expected):
    values, path = deepcopy(RECORDS), ["rank"]
    result = sorting.sort_values(values, path, descending=descending)
    assert result == expected
    assert values == RECORDS and path == ["rank"]
    result[0]["extra"] = {"changed": []}
    assert sorting.sort_values(values, path, descending=descending) == expected
    assert values == RECORDS


def test_nested_literal_keys_and_array_columns():
    values = [
        {"a/b": {"a.b": [{"": 2}]}, "__proto__": {"$ref": "absent"}, "all": [None, False]},
        {"a/b": {"a.b": [{"": 1}]}, "__proto__": {"$ref": "also-absent"}, "all": [0, {}]},
    ]
    assert sorting.sort_values(values, ["a/b", "a.b", 0, ""]) == [
        {"a/b": {"a.b": [{"": 1}]}, "__proto__": {"$ref": "also-absent"}, "all": [0, {}]},
        {"a/b": {"a.b": [{"": 2}]}, "__proto__": {"$ref": "absent"}, "all": [None, False]},
    ]
    assert sorting.sort_values([["b", {"score": 2}], ["a", {"score": 1}],
                                ["c", {"score": 2}]], [1, "score"], descending=True) == [
        ["b", {"score": 2}], ["c", {"score": 2}], ["a", {"score": 1}]]
    assert sorting.sort_values([{"0": 2}, {"0": 1}], ["0"]) == [{"0": 1}, {"0": 2}]


@pytest.mark.parametrize("descending,expected", [
    (False, ["", "A", "a", "e\u0301", "\u00e9", "\U0001f680"]),
    (True, ["\U0001f680", "\u00e9", "e\u0301", "a", "A", ""]),
])
def test_unicode_code_points_without_normalization(descending, expected):
    assert sorting.sort_values(["\u00e9", "a", "\U0001f680", "e\u0301", "A", ""], [],
                               descending=descending) == expected


def test_empty_scalar_and_duplicate_members_are_detached():
    assert sorting.sort_values([], ["valid", 0]) == []
    assert sorting.sort_values([3, -1, 2], []) == [-1, 2, 3]
    assert sorting.sort_values([3, -1, 2], [], descending=True) == [3, 2, -1]
    duplicate = {"rank": 1, "data": [None, False, {"kind": "ref", "value": {"object": "missing"}}]}
    result = sorting.sort_values([duplicate, duplicate], ["rank"])
    assert result == [
        {"rank": 1, "data": [None, False, {"kind": "ref", "value": {"object": "missing"}}]},
        {"rank": 1, "data": [None, False, {"kind": "ref", "value": {"object": "missing"}}]},
    ]
    result[0]["data"][2]["value"]["object"] = "changed"
    assert result[1]["data"][2]["value"]["object"] == "missing"
    assert duplicate["data"][2]["value"]["object"] == "missing"


def test_nested_unselected_numbers_keep_types_and_zero_signs():
    result = sorting.sort_values([
        {"rank": 1, "payload": {"numbers": [-0.0, 0.0, 1, 1.0, 9007199254740993]}},
    ], ["rank"])
    assert result == [{"rank": 1, "payload": {"numbers": [-0.0, 0.0, 1, 1.0, 9007199254740993]}}]
    numbers = result[0]["payload"]["numbers"]
    assert [type(value) for value in numbers] == [float, float, int, float, int]
    assert math.copysign(1, numbers[0]) == -1
    assert math.copysign(1, numbers[1]) == 1


@pytest.mark.parametrize("descending,ids", [
    (False, ["positive-zero", "negative-zero", "integer-zero", "float-one", "integer-one", "near", "adjacent", "finite", "huge"]),
    (True, ["huge", "finite", "adjacent", "near", "float-one", "integer-one", "positive-zero", "negative-zero", "integer-zero"]),
])
def test_exact_numeric_comparisons_and_representations(descending, ids):
    values = [
        {"id": "adjacent", "k": 9007199254740993},
        {"id": "float-one", "k": 1.0}, {"id": "integer-one", "k": 1},
        {"id": "positive-zero", "k": 0.0}, {"id": "negative-zero", "k": -0.0},
        {"id": "integer-zero", "k": 0}, {"id": "near", "k": 9007199254740992},
        {"id": "huge", "k": 10**400}, {"id": "finite", "k": 1e308},
    ]
    result = sorting.sort_values(values, ["k"], descending=descending)
    assert [item["id"] for item in result] == ids
    by_id = {item["id"]: item["k"] for item in result}
    for key in ("adjacent", "near", "huge", "integer-one", "integer-zero"):
        assert type(by_id[key]) is int
    for key in ("float-one", "positive-zero", "negative-zero", "finite"):
        assert type(by_id[key]) is float
    assert by_id["adjacent"] == 9007199254740993
    assert by_id["huge"] == 10**400
    assert math.copysign(1, by_id["positive-zero"]) == 1
    assert math.copysign(1, by_id["negative-zero"]) == -1


@pytest.mark.parametrize("values,path", [
    ([{"k": 1}, {}], ["k"]), ([{"k": 1}, {"k": "1"}], ["k"]),
    ([{"k": "1"}, {"k": 1}], ["k"]),
    *[([{"k": 1}, {"k": key}], ["k"]) for key in (None, True, False, [], {})],
    ([[1], []], [0]), ([{"k": [1]}, {"k": {"0": 1}}], ["k", 0]),
    ([{"k": {"a": 1}}, {"k": [1]}], ["k", "a"]),
    ([{"$ref": "absent"}], ["rank"]), ([None], []), ([{}], []),
])
def test_traversal_or_family_refuses_the_complete_request(values, path):
    before = deepcopy(values)
    earlier = sorting.sort_values(RECORDS, ["rank"])
    refuses(values, path, "invalid_selection")
    assert values == before
    assert earlier == ASCENDING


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


@pytest.mark.parametrize("values,path,descending", [
    ((), [], False), ({}, [], False), (ListSubclass(), [], False),
    ([], (), False), ([], ListSubclass(), False),
    *[([], [segment], False) for segment in (True, False, None, -1, 0.0, [], {}, StringSubclass("k"), IntSubclass(0))],
    *[([], [], flag) for flag in (0, 1, None, "false", [])],
    *[([{"k": 1, "unselected": value}], ["k"], False)
      for value in (ListSubclass(), DictSubclass(), StringSubclass("x"), IntSubclass(1), FloatSubclass(1.0), (), b"x", float("nan"), float("inf"), -float("inf"))],
    ([{"k": 1}, {"k": float("inf")}], ["k"], False),
    ([{"k": 1}, {1: 2}], ["k"], False),
    ([{}], ["missing", True], False),
])
def test_strict_types_include_empty_selectors_and_unselected_fields(values, path, descending):
    refuses(values, path, "invalid_command", descending=descending)


@pytest.mark.parametrize("values,path", [
    ([], ["\ud800"]), ([{"k": 1, "later": "\udfff"}], ["k"]),
    ([{"k": 1}, {"k": 2, "\ud800": False}], ["k"]),
    # Whole-request validation precedes even an earlier missing selection.
    ([{}, {"unselected": "\ud800"}], ["absent"]),
])
def test_invalid_unicode_is_payload_free(values, path):
    refuses(values, path, "invalid_utf8")


def test_cycles_and_number_conversion_refuse_without_mutation():
    cyclic = {"k": 1}
    cyclic["cycle"] = cyclic
    refuses([cyclic], ["k"], "invalid_command")
    assert cyclic["cycle"] is cyclic
    refuses([{"k": 1, "later": 10**5000}], ["k"], "size_limit")


def test_inclusive_member_selector_and_integer_bounds():
    assert sorting.sort_values([0] * 1024, []) == [0] * 1024
    refuses([0] * 1025, [], "size_limit")
    assert sorting.sort_values([], ["k"] * 32) == []
    refuses([], ["k"] * 33, "size_limit")
    assert sorting.sort_values([], [2**256 - 1]) == []
    refuses([], [2**256], "size_limit")
    refuses([[]], [2**256 - 1], "invalid_selection")


def test_inclusive_combined_byte_budget():
    overhead = len(encode_json({"values": [{"k": 0, "later": ""}], "path": ["k"], "descending": False}))
    values = [{"k": 0, "later": "x" * (65536 - overhead)}]
    assert len(encode_json({"values": values, "path": ["k"], "descending": False})) == 65536
    assert sorting.sort_values(values, ["k"]) == values
    values[0]["later"] += "x"
    refuses(values, ["k"], "size_limit")
    # Selectors share the byte budget even though input and selector fit alone.
    refuses([{"k": 1, "later": "x" * 33000}], ["x" * 33000], "size_limit")


def test_inclusive_combined_depth_and_value_budgets():
    # root request + values + fourteen nested lists = sixteen containers.
    nested = 0
    for _ in range(14):
        nested = [nested]
    assert sorting.sort_values([{"k": 0}], ["k"]) == [{"k": 0}]
    assert sorting.sort_values([nested], [0] * 14) == [nested]
    refuses([[nested]], [], "size_limit")
    # root, its three keys, values/path lists, descending, member list and
    # index consume nine occurrences; 16,375 scalar occurrences reach 16,384.
    values = [[0] * 16375]
    assert sorting.sort_values(values, [0]) == values
    refuses([[0] * 16376], [0], "size_limit")


def test_declaration_reuses_public_ports_and_detaches_without_source_access():
    code = {"source": {"workspace": "absent", "object": "absent"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = sorting.sort_definition(code)
    select = library.node_definition(code, "select")
    assert body["ports"][:2] == select["ports"][:2]
    assert body["ports"][-2:] == select["ports"][-2:]
    assert body["ports"][2] == {
        "id": "descending", "direction": "in", "cardinality": "one", "mode": "value",
        "type": {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
                 "properties": {"kind": {"const": "json"}, "value": {"type": "boolean"}}}}
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**code, "entrypoint": "execute_sort"}}
    validate_record("Definition", body)
    untouched = deepcopy(body)
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    body["ports"][2]["type"]["properties"]["value"]["type"] = "string"
    body["implementation"]["code"]["source"]["object"] = "changed"
    assert sorting.sort_definition(code) == untouched
    assert code == original
    refuses([{"k": 0}, {"k": None}], ["k"], "invalid_selection")
    assert sorting.sort_definition(code) == untouched


def command(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


def code(runtime, module):
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Runtime scenarios require the installed candidate wheel"
    data = Path(module.__file__).read_bytes()
    return {"source": runtime.sources.retain(data), "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def connect(source, target, port="input"):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current"}}


def edit(runtime, root, edits):
    return command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]


def json_value(value):
    return {"kind": "json", "value": value}


def settings(values=None, path=None):
    return {"input": json_value(deepcopy(RECORDS if values is None else values)),
            "path": json_value(deepcopy(["rank"] if path is None else path)), "descending": json_value(False)}


def submission(runtime, node, inputs=None):
    return {"target": {"node": node, "port": "run"},
            "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
            "inputs": inputs or {}, "parent": None}


def output_request(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def evaluate(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def execution_rows(runtime):
    # Independent connections read every column, including persisted bodies and
    # budgets. Counts alone would miss an accidental rewrite of old evidence.
    with closing(sqlite3.connect(runtime.workspace.database)) as database:
        return {
            "objects": database.execute("SELECT * FROM objects WHERE kind='execution' ORDER BY id").fetchall(),
            "executions": database.execute("SELECT * FROM executions ORDER BY id").fetchall(),
            "slots": database.execute("SELECT * FROM slots ORDER BY parent, edge, iteration").fetchall(),
            "revisions": database.execute("SELECT * FROM revisions WHERE object_id IN "
                "(SELECT id FROM executions) ORDER BY object_id, kind, revision").fetchall(),
        }


@contextmanager
def sort_calls():
    calls = []
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and frame.f_code.co_name == "sort_values":
            calls.append(frame.f_code.co_filename)

    sys.setprofile(observe)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def file_sink(runtime, captured):
    source = b'''from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["sink"]
    with Path(path).open("ab") as stream:
        stream.write(inputs["input"]["value"]["value"].encode("utf-8"))
    return {"value": inputs["input"]}
'''
    body = library.node_definition(captured, "encode_json")
    body["ports"][0]["type"] = deepcopy(body["ports"][-1]["type"])
    body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    body["implementation"]["code"].update(source=runtime.sources.retain(source),
        sha256=hashlib.sha256(source).hexdigest(), entrypoint="execute")
    return put(runtime, body)


def composition(runtime, tmp_path, document=DOCUMENT):
    captured = {"sort": code(runtime, sorting), "library": code(runtime, library),
                "text": code(runtime, importlib.import_module("plaina.text"))}
    definitions = {operation: put(runtime, library.node_definition(captured["library"], operation))
                   for operation in ("decode_json", "select", "encode_json")}
    definitions["sort"] = put(runtime, sorting.sort_definition(captured["sort"]))
    definitions["text"] = put(runtime, text_definition(captured["text"]))
    definitions["sink"] = file_sink(runtime, captured["library"])
    root = command(runtime, "composition.create", {"name": "Ranked report"})["refs"]["composition"]
    source_sink, value_sink = tmp_path / "source.txt", tmp_path / "ordered.txt"
    source_sink.write_bytes(b"source unchanged\n")
    value_sink.write_bytes(b"value unchanged\n")
    refs = edit(runtime, root, [
        add("text", definitions["text"], state={"text": document}),
        add("decode", definitions["decode_json"]),
        add("sort", definitions["sort"], {"path": json_value(["rank"]), "descending": json_value(False)}),
        add("select", definitions["select"], {"path": json_value([0, "id"])}),
        add("encode", definitions["encode_json"]),
        add("source_sink", definitions["sink"], {"sink": str(source_sink)}),
        add("value_sink", definitions["sink"], {"sink": str(value_sink)}),
        connect("text", "decode"), connect("decode", "sort"),
        connect("sort", "select"), connect("sort", "encode"),
        connect("text", "source_sink"), connect("encode", "value_sink"),
    ])
    return refs, definitions, captured


def assert_sinks_unchanged(tmp_path):
    assert (tmp_path / "source.txt").read_bytes() == b"source unchanged\n"
    assert (tmp_path / "ordered.txt").read_bytes() == b"value unchanged\n"


def test_retained_composition_revisions_replay_and_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        assert execution_rows(runtime) == {"objects": [], "executions": [], "slots": [], "revisions": []}
        refs, definitions, captured = composition(runtime, tmp_path)
        before = execution_rows(runtime)
        assert before == {"objects": [], "executions": [], "slots": [], "revisions": []}
        declarations = {key: runtime.inspect(value["ref"])["body"] for key, value in definitions.items()}
        for _ in range(2):
            assert evaluate(runtime, refs["sort"])["value"] == json_value(ASCENDING)
            assert evaluate(runtime, refs["select"])["value"] == json_value("a")
            assert evaluate(runtime, refs["encode"])["value"] == {"kind": "text", "value": ENCODED}
        assert execution_rows(runtime) == before
        assert_sinks_unchanged(tmp_path)
        args = submission(runtime, refs["sort"])
        with sort_calls() as calls:
            receipt = command(runtime, "execution.submit", args, "original-sort")
        assert len(calls) == 1 and calls[0].startswith("capture:")
        original = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert original["status"] == "succeeded"
        assert original["target"] == {"node": refs["sort"], "port": "run"}
        assert original["definition"] == definitions["sort"]
        assert list(original["inputs"]) == ["descending", "input", "path"]  # canonical persisted map
        assert original["inputs"]["input"]["value"] == json_value(RECORDS)
        assert original["inputs"]["path"] == {"value": json_value(["rank"]), "sources": []}
        assert original["inputs"]["descending"] == {"value": json_value(False), "sources": []}
        state_revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        expected_sources = [
            {"kind": "state", "ref": refs["text"], "revision": state_revision},
            {"kind": "definition", **definitions["text"]},
            {"kind": "definition", **definitions["decode_json"]},
        ]
        assert original["inputs"]["input"]["sources"] == expected_sources
        saved = runtime.read(output_request(receipt))
        assert saved["value"] == json_value(ASCENDING)
        assert saved == original["outputs"]["value"]
        assert saved["sources"] == expected_sources + [{"kind": "definition", **definitions["sort"]}]
        sources = {}
        for key, record in captured.items():
            sources[key] = runtime.read({"kind": "capture", "capture": record["source"]})
            module = {"sort": sorting, "library": library, "text": importlib.import_module("plaina.text")}[key]
            assert sources[key]["value"] == {"kind": "text", "value": Path(module.__file__).read_bytes().decode("utf-8")}
            assert hashlib.sha256(sources[key]["value"]["value"].encode("utf-8")).hexdigest() == record["sha256"]
            assert declarations[{"sort": "sort", "library": "decode_json", "text": "text"}[key]]["implementation"]["code"]["source"] == record["source"]
        assert len(execution_rows(runtime)["executions"]) == 1
        # Editing a consumer setting and previewing do not rewrite saved rows.
        baseline = execution_rows(runtime)
        root = runtime.inspect(refs["sort"])["body"]["owner"]
        edit(runtime, root, [{"kind": "settings", "child": "select", "settings": {"path": json_value([0, "id"])}}])
        assert evaluate(runtime, refs["encode"])["value"] == {"kind": "text", "value": ENCODED}
        assert execution_rows(runtime) == baseline
        command(runtime, "state.compare_set", {"instance": refs["text"], "expected_revision": state_revision,
            "value": {"text": '[{"id":"new","rank":0,"extra":[]},{"id":"last","rank":3,"extra":{}}]'}})
        expected_new = [{"id": "new", "rank": 0, "extra": []}, {"id": "last", "rank": 3, "extra": {}}]
        assert evaluate(runtime, refs["sort"])["value"] == json_value(expected_new)
        assert execution_rows(runtime) == baseline
        fresh = command(runtime, "execution.submit", args, "fresh-sort")
        new_saved = runtime.read(output_request(fresh))
        assert new_saved["value"] == json_value(expected_new)
        assert expected_sources[0] not in new_saved["sources"]
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == original
        for key, record in definitions.items():
            assert runtime.inspect(record["ref"])["body"] == declarations[key]
        assert_sinks_unchanged(tmp_path)
        baseline = execution_rows(runtime)
    with open_workspace(workspace) as runtime:
        with sort_calls() as calls:
            assert runtime.read(output_request(receipt)) == saved
            assert runtime.read(output_request(fresh)) == new_saved
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == original
            assert command(runtime, "execution.submit", args, "original-sort") == receipt
            assert command(runtime, "execution.submit", args, "fresh-sort") == fresh
            conflict = runtime.invoke({"id": "original-sort", "op": "execution.submit",
                "args": {**args, "inputs": {"descending": json_value(True)}}})
            assert conflict["error"]["code"] == "command_conflict"
        assert calls == []
        assert execution_rows(runtime) == baseline
        for key, record in captured.items():
            assert runtime.read({"kind": "capture", "capture": record["source"]}) == sources[key]
        assert evaluate(runtime, refs["sort"])["value"] == json_value(expected_new)
        # Returned observations are detached from retained evidence and later reads.
        detached = runtime.read(output_request(receipt))
        detached["value"]["value"][0]["extra"] = "changed"
        detached["sources"].clear()
        assert runtime.read(output_request(receipt)) == saved
        assert_sinks_unchanged(tmp_path)


@pytest.mark.parametrize("case,expected_error", [
    ("missing_input", "missing_port"), ("missing_path", "missing_port"),
    ("missing_descending", "missing_port"), ("wrong_input", "invalid_result"),
    ("wrong_path", "invalid_result"), ("wrong_descending", "invalid_result"),
    ("numeric_descending", "invalid_result"), ("boolean_path", "invalid_result"),
    ("wrong_override", "invalid_command"),
])
def test_pre_admission_refusals_create_no_occurrence(tmp_path, case, expected_error):
    with open_workspace(tmp_path / "workspace") as runtime:
        body = sorting.sort_definition(code(runtime, sorting))
        definition = put(runtime, body)
        root = command(runtime, "composition.create", {"name": "Admission"})["refs"]["composition"]
        supplied = settings()
        if case.startswith("missing_"):
            del supplied[case.removeprefix("missing_")]
        elif case == "numeric_descending":
            supplied["descending"] = json_value(0)
        elif case == "boolean_path":
            supplied["path"] = json_value([True])
        elif case.startswith("wrong_") and case != "wrong_override":
            supplied[case.removeprefix("wrong_")] = {"kind": "text", "value": "private-payload"}
        node = edit(runtime, root, [add("sort", definition, supplied)])["sort"]
        args = submission(runtime, node, {"input": {"kind": "text", "value": "private-payload"}}
                          if case == "wrong_override" else None)
        baseline = execution_rows(runtime)
        with sort_calls() as calls:
            refused = runtime.invoke({"id": "refused", "op": "execution.submit", "args": args})
        assert refused["disposition"] == "rejected"
        assert refused["error"]["code"] == expected_error
        assert refused["refs"] == {} and calls == []
        assert "private-payload" not in str(refused)
        assert execution_rows(runtime) == baseline
        assert runtime.inspect(definition["ref"])["body"] == body


@pytest.mark.parametrize("document,path,error,corrected_path", [
    ('[{"rank":1},{"later":"private-payload"}]', ["rank"], "invalid_selection", ["rank"]),
    ('[{"rank":1},{"rank":"private-payload"}]', ["rank"], "invalid_selection", ["rank"]),
    ('[{"rank":1},{"rank":null}]', ["rank"], "invalid_selection", ["rank"]),
    (DOCUMENT, ["rank", "later"], "invalid_selection", ["rank"]),
    ('[{"rank":1,"unselected":"' + "x" * 65536 + '"}]', ["rank"], "size_limit", ["rank"]),
], ids=["missing-later-key", "mixed-later-key", "null-later-key", "wrong-path", "request-budget"])
def test_transform_failure_is_retained_and_explicit_correction_recovers(
        tmp_path, document, path, error, corrected_path):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        refs, definitions, _ = composition(runtime, tmp_path, document)
        declared = runtime.inspect(definitions["sort"]["ref"])["body"]
        root = runtime.inspect(refs["sort"])["body"]["owner"]
        edit(runtime, root, [{"kind": "settings", "child": "sort", "settings": {
            "path": json_value(path), "descending": json_value(False)}}])
        assert evaluate(runtime, refs["sort"])["error"]["code"] == error
        assert execution_rows(runtime)["executions"] == []
        args = submission(runtime, refs["sort"])
        failed_receipt = command(runtime, "execution.submit", args, "failed-sort")
        failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
        assert failed_receipt["disposition"] == "accepted"
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": error, "message": "JSON sort rejected: " + error,
                                   "refs": [], "evidence": []}
        assert "private-payload" not in str(failed["error"])
        assert failed["inputs"]["path"]["value"] == json_value(path)
        assert runtime.read(output_request(failed_receipt))["error"]["code"] == "execution_unsuccessful"
        assert len(execution_rows(runtime)["executions"]) == 1
        assert runtime.inspect(definitions["sort"]["ref"])["body"] == declared
        revision = runtime.inspect(refs["text"])["body"]["state_revision"]
        command(runtime, "state.compare_set", {"instance": refs["text"], "expected_revision": revision,
                                               "value": {"text": DOCUMENT}})
        edit(runtime, root, [{"kind": "settings", "child": "sort", "settings": {
            "path": json_value(corrected_path), "descending": json_value(False)}}])
        assert evaluate(runtime, refs["sort"])["value"] == json_value(ASCENDING)
        assert command(runtime, "execution.submit", args, "failed-sort") == failed_receipt
        recovered = command(runtime, "execution.submit", args, "corrected-sort")
        assert runtime.inspect(recovered["refs"]["execution"])["body"]["status"] == "succeeded"
        assert runtime.read(output_request(recovered))["value"] == json_value(ASCENDING)
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
        assert len(execution_rows(runtime)["executions"]) == 2
        assert runtime.inspect(definitions["sort"]["ref"])["body"] == declared
        assert_sinks_unchanged(tmp_path)
        baseline = execution_rows(runtime)
    with open_workspace(workspace) as runtime:
        with sort_calls() as calls:
            assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
            assert runtime.read(output_request(failed_receipt))["error"]["code"] == "execution_unsuccessful"
            assert runtime.read(output_request(recovered))["value"] == json_value(ASCENDING)
            assert command(runtime, "execution.submit", args, "failed-sort") == failed_receipt
        assert calls == []
        assert execution_rows(runtime) == baseline
        assert_sinks_unchanged(tmp_path)


@pytest.mark.parametrize("fault,error", [("digest", "integrity_error"), ("artifact", "invalid_version")])
def test_real_source_digest_and_installed_artifact_refusals(tmp_path, fault, error):
    with open_workspace(tmp_path / "workspace") as runtime:
        captured = code(runtime, sorting)
        body = sorting.sort_definition(captured)
        body["implementation"]["code"]["sha256" if fault == "digest" else "artifact_sha256"] = "0" * 64
        baseline = execution_rows(runtime)
        with sort_calls() as calls:
            refused = runtime.invoke({"id": "bad-source", "op": "definition.put", "args": {"body": body}})
        assert refused["error"]["code"] == error
        assert refused["disposition"] == "rejected" and calls == []
        assert execution_rows(runtime) == baseline
        assert captured["sha256"] == hashlib.sha256(Path(sorting.__file__).read_bytes()).hexdigest()


def test_documented_runtime_example():
    guide = Path(__file__).resolve().parents[1] / "docs" / "json-sorting.md"
    example = guide.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, str(guide), "exec"), {})


def test_retained_descending_override_and_declaration_observations_are_detached(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        body = sorting.sort_definition(code(runtime, sorting))
        definition = put(runtime, body)
        root = command(runtime, "composition.create", {"name": "Descending"})["refs"]["composition"]
        supplied = settings()
        node = edit(runtime, root, [add("sort", definition, supplied)])["sort"]
        supplied["input"]["value"][0]["extra"] = "changed"
        assert evaluate(runtime, node)["value"] == json_value(ASCENDING)
        observed = runtime.inspect(definition["ref"])["body"]
        observed["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
        assert runtime.inspect(definition["ref"])["body"] == body
        receipt = command(runtime, "execution.submit",
            submission(runtime, node, {"descending": json_value(True)}), "descending-sort")
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["inputs"]["descending"] == {"value": json_value(True), "sources": []}
        assert runtime.read(output_request(receipt))["value"] == json_value(DESCENDING)
        assert evaluate(runtime, node)["value"] == json_value(ASCENDING)
        assert len(execution_rows(runtime)["executions"]) == 1
