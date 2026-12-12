"""Left report oracles and installed Runtime persistence across edits/reopen."""

from copy import deepcopy
from decimal import Decimal
import json
import math
from pathlib import Path

import pytest

from plaina import json_record_join as join
from plaina.api import ApiError
from plaina.runtime import open_workspace
from plaina.serialization import Limits, SerializationError, encode_json
from plaina.sources import FileStore

import test_json_record_join as support


# Reuse the existing real wheel/provenance fixture and public-command builders.
installed_candidate = support.installed_candidate
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)
LEFT = [{"id": "b", "metadata": {"keep": [False, None]}},
        {"id": "x", "label": "Optional\r\n\0"}, {"id": "b"}]
RIGHT = [{"key": "b", "v": 1}, {"key": "b", "v": 2}, {"key": "unused"}]
PAIRS = [
    {"left": {"id": "b", "metadata": {"keep": [False, None]}}, "right": {"key": "b", "v": 1}},
    {"left": {"id": "b", "metadata": {"keep": [False, None]}}, "right": {"key": "b", "v": 2}},
    {"left": {"id": "x", "label": "Optional\r\n\0"}, "right": None},
    {"left": {"id": "b"}, "right": {"key": "b", "v": 1}},
    {"left": {"id": "b"}, "right": {"key": "b", "v": 2}},
]


def refuse(left, right, lk="id", rk="key", code="size_limit"):
    with pytest.raises(ApiError) as failure:
        join.left_join_records(left, right, lk, rk)
    assert failure.value.error == {"code": code, "message": support.MESSAGE,
                                   "refs": [], "evidence": []}


def test_duplicate_expansion_unmatched_order_and_independent_complete_records():
    assert join.left_join_records(
        [{"id": "b"}, {"id": "x"}, {"id": "b"}],
        [{"key": "b", "v": 1}, {"key": "b", "v": 2}], "id", "key") == [
            {"left": {"id": "b"}, "right": {"key": "b", "v": 1}},
            {"left": {"id": "b"}, "right": {"key": "b", "v": 2}},
            {"left": {"id": "x"}, "right": None},
            {"left": {"id": "b"}, "right": {"key": "b", "v": 1}},
            {"left": {"id": "b"}, "right": {"key": "b", "v": 2}}]
    left, right = deepcopy(LEFT), deepcopy(RIGHT)
    result = join.left_join_records(left, right, "id", "key")
    assert result == PAIRS
    result[0]["left"]["metadata"]["keep"].append("local")
    result[0]["right"]["v"] = 99
    result[2]["left"]["label"] = "changed"
    assert result[1] == PAIRS[1] and result[3:] == PAIRS[3:]
    assert left == LEFT and right == RIGHT
    shared = {"id": "x", "nested": [[]]}
    detached = join.left_join_records([shared, shared], [], "id", "key")
    detached[0]["left"]["nested"][0].append(1)
    assert detached[1] == {"left": {"id": "x", "nested": [[]]}, "right": None}
    shared["nested"].clear()
    assert detached[1]["left"]["nested"] == [[]]


def test_literal_keys_and_strict_typed_matching_with_unmatched_scalars():
    left = [{"a.b/c": value} for value in (
        None, False, 0, 1, 1.0, -0.0, 0.0, 9007199254740993,
        9007199254740992, 1.0000000000000002, "1", "e\u0301")]
    right = [{"": value} for value in (
        0.0, 9007199254740992, None, 1.0, False, "1", 0,
        9007199254740993, 1.0000000000000002, "\u00e9")]
    expected = [
        {"left": {"a.b/c": None}, "right": {"": None}},
        {"left": {"a.b/c": False}, "right": {"": False}},
        {"left": {"a.b/c": 0}, "right": {"": 0}},
        {"left": {"a.b/c": 1}, "right": None},
        {"left": {"a.b/c": 1.0}, "right": {"": 1.0}},
        {"left": {"a.b/c": -0.0}, "right": None},
        {"left": {"a.b/c": 0.0}, "right": {"": 0.0}},
        {"left": {"a.b/c": 9007199254740993}, "right": {"": 9007199254740993}},
        {"left": {"a.b/c": 9007199254740992}, "right": {"": 9007199254740992}},
        {"left": {"a.b/c": 1.0000000000000002}, "right": {"": 1.0000000000000002}},
        {"left": {"a.b/c": "1"}, "right": {"": "1"}},
        {"left": {"a.b/c": "e\u0301"}, "right": None}]
    actual = join.left_join_records(left, right, "a.b/c", "")
    assert encode_json(actual) == encode_json(expected)
    for pair, oracle in zip(actual, expected, strict=True):
        for side, key in (("left", "a.b/c"), ("right", "")):
            if oracle[side] is not None:
                assert type(pair[side][key]) is type(oracle[side][key])
                if type(oracle[side][key]) is float:
                    assert math.copysign(1, pair[side][key]) == math.copysign(1, oracle[side][key])
    assert join.left_join_records([{"__proto__": None, "opaque": {"kind": "ref", "value": "absent"}}],
                                  [{"\u00e9": None}], "__proto__", "\u00e9") == [
        {"left": {"__proto__": None, "opaque": {"kind": "ref", "value": "absent"}},
         "right": {"\u00e9": None}}]


def test_empty_sides_and_all_later_members_are_validated_before_returning():
    assert join.left_join_records([], RIGHT, "id", "key") == []
    assert join.left_join_records([], [], "", "__proto__") == []
    assert join.left_join_records(LEFT, [], "id", "key") == [
        {"left": row, "right": None} for row in LEFT]
    cases = [
        ({}, [], "invalid_command"), ([], None, "invalid_command"),
        ([{"id": "b"}, 7], RIGHT, "invalid_command"),
        ([], [{"key": 1}, None], "invalid_command"),
        ([{"id": "b"}, {}], RIGHT, "invalid_selection"),
        ([{"id": None}], [{}], "invalid_selection"),
        ([], [{"key": 1}, {}], "invalid_selection"),
        ([{"id": []}], [], "invalid_selection"),
        ([], [{"key": {}}], "invalid_selection"),
        ([{"id": "b"}], [{"key": "b"}, {"key": []}], "invalid_selection"),
        ([{"id": "b", "unused": "\ud800"}], [], "invalid_utf8"),
        ([], [{"key": 1, "unused": float("inf")}], "invalid_command"),
        ([{"id": float("nan")}], [], "invalid_command"),
        ([{"id": 1, "unused": Decimal("1")}], [], "invalid_command"),
        ([{"id": 1, 1: "bad"}], [], "invalid_command"),
        ([{"id": 10 ** 5000}], [], "size_limit"),
    ]
    before = encode_json([LEFT, RIGHT])
    retained = join.left_join_records(LEFT, RIGHT, "id", "key")
    for left, right, code in cases:
        refuse(left, right, code=code)
    for lk, rk, code in ((0, "key", "invalid_command"), ("id", [], "invalid_command"),
                         ("\ud800", "key", "invalid_utf8"), ("id", "\udfff", "invalid_utf8")):
        refuse([], [], lk, rk, code)
    class Rows(list):
        pass
    class Record(dict):
        pass
    class Key(str):
        pass
    refuse(Rows(), [], code="invalid_command")
    refuse([Record(id=1)], [], code="invalid_command")
    refuse([], [], Key("id"), code="invalid_command")
    cycle = {"id": 1}
    cycle["unused"] = cycle
    refuse([cycle], [], code="invalid_command")
    assert cycle["unused"] is cycle
    assert encode_json([LEFT, RIGHT]) == before and retained == PAIRS
    assert join.left_join_records(LEFT, RIGHT, "id", "key") == PAIRS


def test_row_and_pair_limits_include_unmatched_rows():
    assert join.left_join_records([{"id": 1}] * 1024, [], "id", "key") == [
        {"left": {"id": 1}, "right": None}] * 1024
    assert join.left_join_records([], [{"key": 1}] * 1024, "id", "key") == []
    assert len(join.left_join_records([{"id": 1}] * 32, [{"key": 1}] * 32, "id", "key")) == 1024
    refuse([{"id": 1}] * 1025, [])
    refuse([], [{"key": 1}] * 1025)
    refuse([{"id": 1}] * 33, [{"key": 1}] * 32)
    refuse([{"id": 1}] * 32 + [{"id": "unmatched"}], [{"key": 1}] * 32)


def test_complete_combined_request_byte_depth_and_value_boundaries():
    base = len(encode_json({"left": [{"id": 1, "data": ""}],
        "right": [{"key": 2, "data": ""}], "left_key": "id", "right_key": "key"}))
    left = [{"id": 1, "data": "a" * 32000}]
    right = [{"key": 2, "data": "b" * (65536 - base - 32000)}]
    assert join.left_join_records(left, right, "id", "key") == [{"left": left[0], "right": None}]
    right[0]["data"] += "b"
    refuse(left, right)
    nested = 0
    for _ in range(13):
        nested = [nested]
    assert join.left_join_records([], [{"key": 1, "data": nested}], "id", "key") == []
    refuse([], [{"key": 1, "data": [nested]}])
    # Combined request has 14 wrapper/record/key/list occurrences before data.
    assert join.left_join_records([], [{"key": 1, "data": [0] * 16370}], "id", "key") == []
    refuse([], [{"key": 1, "data": [0] * 16371}])


def test_complete_tagged_output_byte_depth_and_value_boundaries():
    right = [{"key": 1}, {"key": 1, "extra": ""}]
    expected = support.tagged([
        {"left": {"id": 1, "data": ""}, "right": {"key": 1}},
        {"left": {"id": 1, "data": ""}, "right": {"key": 1, "extra": ""}}])
    base = len(encode_json(expected))
    if (65536 - base) % 2:
        right[1]["extra"] = "x"
        base += 1
    count = (65536 - base) // 2
    left = [{"id": 1, "data": "x" * count}]
    result = join.left_join_records(left, right, "id", "key")
    assert len(encode_json(support.tagged(result), limits=LIMITS)) == 65536
    left[0]["data"] += "x"
    refuse(left, right)
    nested = 0
    for _ in range(12):
        nested = [nested]
    assert join.left_join_records([{"id": 1, "data": nested}], [], "id", "key") == [
        {"left": {"id": 1, "data": nested}, "right": None}]
    refuse([{"id": 1, "data": [nested]}], [])
    # Complete tagged duplicate output: 30 fixed + 2*8177 data = 16384 values.
    right = [{"key": 1, "extra": []}, {"key": 1}]
    left = [{"id": 1, "data": [0] * 8177}]
    assert len(join.left_join_records(left, right, "id", "key")) == 2
    refuse([{"id": 1, "data": [0] * 8178}], right)
    refuse(left + [{"id": 2}], right)
    # A bare payload fits where its complete tagged output does not.
    bare = [{"left": {"id": 1, "data": [0] * 8178}, "right": row} for row in right]
    encode_json(bare, limits=LIMITS)
    with pytest.raises(SerializationError) as failure:
        encode_json(support.tagged(bare), limits=LIMITS)
    assert failure.value.code == "value_limit"


def test_definition_preserves_inner_interface_and_detaches_left_declaration():
    code = {"source": {"workspace": "w", "object": "c"}, "sha256": "a" * 64,
            "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    before = deepcopy(code)
    inner = join.join_definition(code)
    assert inner == join.join_definition(code, operation="inner")
    left = join.join_definition(code, operation="left")
    expected = deepcopy(inner)
    expected["implementation"]["code"]["entrypoint"] = "execute_left_join"
    assert left == expected
    assert left["defaults"] == {} and left["state"]["initial"] == {}
    assert left["execution"] == {"behavior": "pure", "effects": []}
    left["implementation"]["code"]["source"]["object"] = "local"
    left["ports"][0]["type"]["properties"]["kind"]["const"] = "local"
    assert code == before and join.join_definition(code) == inner
    for invalid in (None, True, 0, [], {}, "LEFT", "outer", "", "inner "):
        with pytest.raises(ApiError) as failure:
            join.join_definition(code, operation=invalid)
        assert failure.value.error == {"code": "invalid_command", "message": support.MESSAGE,
                                       "refs": [], "evidence": []}
    inputs = {name: {"value": value, "sources": []} for name, value in
              support.join_inputs(LEFT, RIGHT, "id", "key").items()}
    assert join.execute_left_join(None, inputs) == {"value": support.tagged(PAIRS)}
    assert join.execute_join(None, inputs) == {"value": support.tagged([*PAIRS[:2], *PAIRS[3:]])}


def build_report(runtime, root, sink):
    refs, definitions, records = support.build_workflow(runtime, root, sink)
    definitions["join"] = support.put(runtime, join.join_definition(records["join"][0], "left"))
    support.edit(runtime, root, [
        {"kind": "adopt", "child": "join", "definition": definitions["join"]},
        {"kind": "settings", "child": "select", "settings": {"path": support.tagged([2])}}])
    support.set_state(runtime, refs["left"], {"text": json.dumps(LEFT)})
    support.set_state(runtime, refs["right"], {"text": json.dumps(RIGHT)})
    support.set_state(runtime, refs["right_key"], {"text": "key"})
    return refs, definitions, records


def test_editable_report_retains_observations_code_output_and_replays_after_reopen(tmp_path, monkeypatch):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink"
    sink.write_bytes(b"before\n")
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        limits = runtime.describe()["limits"]
        root = support.command(runtime, "composition.create", {"name": "Optional observations"})["refs"]["composition"]
        refs, definitions, records = build_report(runtime, root, sink)
        support.assert_source_bytes(runtime, records)
        states = {name: runtime.inspect(refs[name])["body"]["state_revision"]
                  for name in ("left", "right", "left_key", "right_key")}
        def sources(name, decoded=False):
            return [{"kind": "state", "ref": refs[name], "revision": states[name]},
                    {"kind": "definition", **definitions["text"]}] + (
                [{"kind": "definition", **definitions["decode_json"]}] if decoded else [])
        before = support.database_image(runtime)
        encoded = '{"left":{"id":"x","label":"Optional\\r\\n\\u0000"},"right":null}'
        for _ in range(2):
            assert support.preview(runtime, refs["join"])["value"] == support.tagged(PAIRS)
            assert support.preview(runtime, refs["select"])["value"] == support.tagged(PAIRS[2])
            assert support.preview(runtime, refs["encode"])["value"] == support.text(encoded)
        assert support.database_image(runtime) == before
        assert support.execution_count(runtime) == 0 and sink.read_bytes() == b"before\n"
        args = support.submit_args(runtime, refs["join"])
        receipt = support.command(runtime, "execution.submit", args, "original-left-report")
        request = support.output_request(receipt)
        saved = runtime.read(request)
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded" and execution["dispatch"] == "not_dispatched"
        assert execution["definition"] == definitions["join"]
        closure = runtime.inspect(execution["closure"])["body"]
        assert closure["nodes"][refs["join"]["object"]]["definition"]["implementation"]["code"] == {
            **records["join"][0], "entrypoint": "execute_left_join"}
        captures = {}
        for name, literal in (("left_key", "id"), ("right_key", "key")):
            capture = execution["inputs"][name]["sources"][-1]
            assert capture["kind"] == "capture"
            assert runtime.inspect(capture["ref"])["revision"] == capture["revision"]
            assert runtime.read({"kind": "capture", "capture": capture["ref"]})["value"] == support.text(literal)
            captures[name] = capture
        assert execution["inputs"] == {
            "left": {"value": support.tagged(LEFT), "sources": sources("left", True)},
            "right": {"value": support.tagged(RIGHT), "sources": sources("right", True)},
            "left_key": {"value": support.text("id"), "sources": sources("left_key") + [captures["left_key"]]},
            "right_key": {"value": support.text("key"), "sources": sources("right_key") + [captures["right_key"]]}}
        assert saved == {"value": support.tagged(PAIRS), "sources": sources("left", True) + [
            sources("left_key")[0], captures["left_key"], sources("right")[0],
            sources("right_key")[0], captures["right_key"], {"kind": "definition", **definitions["join"]}]}
        assert execution["outputs"] == {"value": saved}
        saved["value"]["value"][2]["left"]["label"] = "local"
        saved = runtime.read(request)
        assert saved["value"] == support.tagged(PAIRS)
        retained = support.immutable_preimage(runtime)
        support.set_state(runtime, refs["left"], {"text": '[{"new":"z","label":"Fresh"}]'})
        support.set_state(runtime, refs["right"], {"text": '[{"new":"z","v":3}]'})
        for name in ("left_key", "right_key"):
            support.set_state(runtime, refs[name], {"text": "new"})
        expected = [{"left": {"new": "z", "label": "Fresh"}, "right": {"new": "z", "v": 3}}]
        before = support.database_image(runtime)
        fresh = support.preview(runtime, refs["join"])
        assert fresh["value"] == support.tagged(expected)
        for name in states:
            revision = runtime.inspect(refs[name])["body"]["state_revision"]
            assert revision != states[name]
            assert {"kind": "state", "ref": refs[name], "revision": revision} in fresh["sources"]
            assert {"kind": "state", "ref": refs[name], "revision": states[name]} not in fresh["sources"]
        assert support.database_image(runtime) == before
        assert support.execution_count(runtime) == 1
        corrected = support.command(runtime, "execution.submit", args, "fresh-left-report")
        assert runtime.read(support.output_request(corrected))["value"] == support.tagged(expected)
        assert runtime.read(request) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        support.preserve_preimage(runtime, retained)
        assert runtime.describe()["limits"] == limits
        assert support.execution_count(runtime) == 2 and sink.read_bytes() == b"before\n"
    with open_workspace(workspace) as runtime:
        def unexpected(*args, **kwargs):
            pytest.fail("Saved read or replay evaluated upstream code/source")
        with monkeypatch.context() as patch:
            patch.setattr(runtime, "_leaf", unexpected)
            patch.setattr(runtime.sources, "read", unexpected)
            before = support.database_image(runtime)
            for _ in range(2):
                assert runtime.read(request) == saved
                assert support.command(runtime, "execution.submit", args, "original-left-report") == receipt
            assert support.database_image(runtime) == before
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        support.assert_source_bytes(runtime, records)
        support.edit(runtime, root, [{"kind": "settings", "child": "select", "settings": {"path": support.tagged([0])}}])
        support.command(runtime, "execution.submit", support.submit_args(runtime, refs["sink"]), "write-report")
        assert sink.read_bytes() == b'before\n{"left":{"label":"Fresh","new":"z"},"right":{"new":"z","v":3}}'
        assert support.execution_count(runtime) == 3


def test_malformed_later_unmatched_producer_retains_failure_across_correction_and_reopen(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink"
    with open_workspace(workspace) as runtime:
        root = support.command(runtime, "composition.create", {"name": "Correct optional report"})["refs"]["composition"]
        refs, _, records = build_report(runtime, root, sink)
        support.set_state(runtime, refs["left"], {"text": '[{"id":"b"},{"label":"Missing"}]'})
        args = support.submit_args(runtime, refs["join"])
        before = support.database_image(runtime)
        for _ in range(2):
            assert support.preview(runtime, refs["join"])["error"]["code"] == "invalid_selection"
        assert support.database_image(runtime) == before and support.execution_count(runtime) == 0
        receipt = support.command(runtime, "execution.submit", args, "malformed-left-report")
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"] == {"code": "invalid_selection", "message": support.MESSAGE,
                                   "refs": [], "evidence": []}
        assert failed["inputs"]["left"]["value"] == support.tagged([{"id": "b"}, {"label": "Missing"}])
        assert runtime.read(support.output_request(receipt))["error"]["code"] == "execution_unsuccessful"
        retained = support.immutable_preimage(runtime)
        support.set_state(runtime, refs["left"], {"text": '[{"id":"x","label":"Corrected"}]'})
        corrected = support.command(runtime, "execution.submit", args, "corrected-left-report")
        expected = support.tagged([{"left": {"id": "x", "label": "Corrected"}, "right": None}])
        assert runtime.read(support.output_request(corrected))["value"] == expected
        support.preserve_preimage(runtime, retained)
        support.assert_source_bytes(runtime, records)
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert support.command(runtime, "execution.submit", args, "malformed-left-report") == receipt
        assert runtime.read(support.output_request(corrected))["value"] == expected
        assert support.execution_count(runtime) == 2 and not sink.exists()


def test_typed_keys_and_null_pairs_survive_sqlite_reopen(tmp_path):
    workspace = tmp_path / "workspace"
    left = [{"id": False}, {"id": 0}, {"id": 1}, {"id": 1.0},
            {"id": -0.0}, {"id": 0.0}, {"id": 9007199254740993}, {"id": None}]
    right = [{"key": 0.0}, {"key": False}, {"key": 9007199254740992},
             {"key": 1.0}, {"key": None}]
    expected = [
        {"left": {"id": False}, "right": {"key": False}},
        {"left": {"id": 0}, "right": None},
        {"left": {"id": 1}, "right": None},
        {"left": {"id": 1.0}, "right": {"key": 1.0}},
        {"left": {"id": -0.0}, "right": None},
        {"left": {"id": 0.0}, "right": {"key": 0.0}},
        {"left": {"id": 9007199254740993}, "right": None},
        {"left": {"id": None}, "right": {"key": None}}]
    with open_workspace(workspace) as runtime:
        root = support.command(runtime, "composition.create", {"name": "Typed optional rows"})["refs"]["composition"]
        code, _, _ = support.publish_code(runtime, root, join)
        definition = support.put(runtime, join.join_definition(code, "left"))
        node = support.edit(runtime, root, [support.add("join", definition)])["join"]
        args = support.submit_args(runtime, node, support.join_inputs(left, right, "id", "key"))
        receipt = support.command(runtime, "execution.submit", args, "typed-left-report")
    with open_workspace(workspace) as runtime:
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert encode_json(execution["inputs"]["left"]["value"]["value"]) == encode_json(left)
        assert encode_json(execution["inputs"]["right"]["value"]["value"]) == encode_json(right)
        actual = runtime.read(support.output_request(receipt))["value"]["value"]
        assert encode_json(actual) == encode_json(expected)
        for pair, oracle in zip(actual, expected, strict=True):
            for side, key in (("left", "id"), ("right", "key")):
                if oracle[side] is not None:
                    assert type(pair[side][key]) is type(oracle[side][key])
                    if type(oracle[side][key]) is float:
                        assert math.copysign(1, pair[side][key]) == math.copysign(1, oracle[side][key])
        assert support.command(runtime, "execution.submit", args, "typed-left-report") == receipt
        assert support.execution_count(runtime) == 1


def test_documented_example_uses_installed_candidate():
    document = (Path(__file__).resolve().parents[1] / "docs" / "json-left-join.md").read_text(encoding="utf-8")
    example = document.split("```python\n", 1)[1].split("```", 1)[0]
    exec(compile(example, "docs/json-left-join.md", "exec"), {})
