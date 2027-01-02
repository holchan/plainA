"""Policy oracles and injected claim-port witnesses, not raw queue conformance."""

from dataclasses import FrozenInstanceError
from copy import deepcopy
from contextlib import closing
from fractions import Fraction
import hashlib
from itertools import count, permutations
import json
from pathlib import Path
import sqlite3

import pytest

from plaina import node_library, queue_policy
from plaina.api import validate_record
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from plaina.queue_policy import (
    MAX_ITEMS, ClaimError, Item, Policy, definition, execute, order, plan, release,
)
from test_runtime import add, binding, command, definition as publish_leaf, edit, page, put, saved


def test_adjacent_priorities_beyond_float_precision():
    rows = [Item("low", 2**53, 0, 0), Item("high", 2**53 + 1, 0, 1)]
    assert order(rows, 30, Policy()) == ("high", "low")


@pytest.mark.parametrize(("now", "expected"), [
    (Fraction(299, 10), ("urgent", "old")),
    (30, ("old", "urgent")),
    (Fraction(301, 10), ("old", "urgent")),
])
def test_exact_age_boundary_for_new_urgent_arrival(now, expected):
    # A fresh urgent arrival competes with a waiting ordinary item. At exactly
    # one aging period they tie and insertion sequence selects the older item.
    rows = [Item("old", 0, 0, 0), Item("urgent", 1, now, 1)]
    assert order(rows, now, Policy()) == expected


def test_rational_priorities_and_aging_never_round():
    rows = [Item("lower", Fraction(10**30, 3), 0, 0),
            Item("higher", Fraction(10**30, 3) + Fraction(1, 10**30), 0, 1)]
    assert order(rows, Fraction(1, 3), Policy(Fraction(2, 3))) == ("higher", "lower")


def test_equal_scores_use_sequence_then_id_independent_of_snapshot_order():
    rows = [Item("z", 1, 30, 3), Item("a", 0, 0, 3), Item("first", 0, 0, 2)]
    for snapshot in permutations(rows):
        assert order(snapshot, 30, Policy()) == ("first", "a", "z")


def test_eligibility_is_a_projection_and_inputs_are_unchanged():
    rows = [Item("blocked", 100, 0, 0, False), Item("ready", -10, 0, 1)]
    original = rows.copy()
    assert order(rows, 60, Policy()) == ("ready",)
    assert rows == original
    with pytest.raises(FrozenInstanceError):
        rows[0].eligible = True


@pytest.mark.parametrize("now", [-1, True, 1.0, float("nan"), float("inf"), "30", None])
def test_invalid_clocks_are_refused_even_for_empty_input(now):
    with pytest.raises(ValueError):
        order([], now, Policy())


@pytest.mark.parametrize("eligible", [True, False])
def test_future_queue_timestamp_is_a_clock_error(eligible):
    with pytest.raises(ValueError, match="clock"):
        order([Item("future", 0, 11, 0, eligible)], 10, Policy())


@pytest.mark.parametrize("value", [0, -1, True, 1.5, float("nan"), float("inf")])
def test_invalid_aging_periods(value):
    with pytest.raises(ValueError):
        Policy(value)


@pytest.mark.parametrize("changes", [
    {"id": ""}, {"priority": 1.0}, {"priority": True},
    {"queued_at": -1}, {"queued_at": 0.0}, {"sequence": -1},
    {"sequence": True}, {"eligible": 1},
])
def test_invalid_item_projection(changes):
    values = dict(id="a", priority=0, queued_at=0, sequence=0, eligible=True)
    values.update(changes)
    with pytest.raises(ValueError):
        Item(**values)


def test_duplicate_ids_refused_including_ineligible_items():
    with pytest.raises(ValueError, match="unique"):
        order([Item("a", 0, 0, 0), Item("a", 0, 0, 1, False)], 0, Policy())


def test_snapshot_limit_stops_consuming_an_unbounded_input():
    observed = []
    def rows():
        for index in count():
            observed.append(index)
            yield Item(str(index), 0, 0, index)
    with pytest.raises(ValueError, match="count"):
        order(rows(), 0, Policy(max_items=3))
    assert observed == [0, 1, 2, 3]


def test_exact_snapshot_limit_and_global_limit():
    rows = [Item(str(i), 0, 0, i) for i in range(MAX_ITEMS)]
    assert order(rows, 0, Policy(max_items=MAX_ITEMS)) == tuple(str(i) for i in range(MAX_ITEMS))
    with pytest.raises(ValueError):
        Policy(max_items=MAX_ITEMS + 1)
    with pytest.raises(ValueError):
        Policy(max_items=True)


@pytest.mark.parametrize(("action", "expected"), [
    ("next", ("a",)), ("batch", ("a", "b")), ("drain", ("a", "b", "c")),
])
def test_actions_capture_a_frozen_scope(action, expected):
    ids = ["a", "b", "c"]
    frozen = plan(action, ids, 2)
    ids.insert(0, "late")
    ids.reverse()
    assert frozen == expected
    assert type(frozen) is tuple


@pytest.mark.parametrize("action", ["next", "batch", "drain"])
def test_empty_plan_and_batch_larger_than_snapshot(action):
    assert plan(action, [], 10) == ()
    assert plan(action, ["a"], 10) == ("a",)


@pytest.mark.parametrize(("action", "ids", "batch"), [
    ("auto", ["a"], 1), ("next", ["a", "a"], 1),
    ("batch", [""], 1), ("batch", [1], 1),
    ("drain", ["a"], 0), ("next", ["a"], True),
    ("batch", ["a"], MAX_ITEMS + 1),
])
def test_invalid_plans_refused(action, ids, batch):
    with pytest.raises(ValueError):
        plan(action, ids, batch)


def test_plan_limit_applies_before_slicing_next():
    with pytest.raises(ValueError, match="count"):
        plan("next", (str(i) for i in count()))


def receipt(item_id, accepted=True):
    return {"command_id": "claim-" + item_id,
            "disposition": "accepted" if accepted else "rejected",
            "refs": {}, "cursor": "1",
            "error": None if accepted else {"code": "conflict", "message": "Unavailable",
                                               "refs": [], "evidence": []}}


@pytest.mark.parametrize("action", ["next", "batch", "drain"])
def test_release_never_expands_plan_for_late_arrivals(action):
    pending = ["a", "b", "c"]
    frozen = plan(action, pending, 2)
    calls = []
    def claim(ids):
        calls.append(ids)
        if "late" not in pending:
            pending.append("late")
        pending.remove(ids[0])
        return receipt(ids[0])
    result = release(frozen, claim)
    assert result.claimed == frozen
    assert result.remaining == ()
    assert calls == [(item_id,) for item_id in frozen]
    assert "late" in pending
    assert "late" in plan("drain", pending)


def test_partial_refusal_retains_prior_claims_without_rollback_or_retry():
    claimed = []
    calls = []
    def claim(ids):
        calls.append(ids)
        if ids == ("b",):
            return receipt("b", False)
        claimed.extend(ids)
        return receipt(ids[0])
    result = release(("a", "b", "c"), claim)
    assert claimed == ["a"]
    assert result.claimed == ("a",)
    assert result.remaining == ("b", "c")
    assert result.receipts == (receipt("a"),)
    assert result.refusal == receipt("b", False)
    assert calls == [("a",), ("b",)]


def test_lost_ack_retains_confirmed_prefix_and_marks_current_attempt_unknown():
    world = []
    def claim(ids):
        world.extend(ids)
        if ids == ("b",):
            raise TimeoutError("fixture lost acknowledgement")
        return receipt(ids[0])
    with pytest.raises(ClaimError) as caught:
        release(("a", "b", "c"), claim)
    error = caught.value
    assert world == ["a", "b"]
    assert error.result.claimed == ("a",)
    assert error.result.receipts == (receipt("a"),)
    assert error.result.remaining == ("b", "c")
    assert error.unknown_item == "b"
    assert isinstance(error.__cause__, TimeoutError)


@pytest.mark.parametrize("bad", [None, {}, {"disposition": "accepted"},
    {**receipt("b"), "error": {}}, {**receipt("b", False), "error": None}])
def test_malformed_ack_is_unknown_and_does_not_hide_prior_receipts(bad):
    def claim(ids):
        return receipt("a") if ids == ("a",) else bad
    with pytest.raises(ClaimError) as caught:
        release(("a", "b", "c"), claim)
    assert caught.value.result.claimed == ("a",)
    assert caught.value.unknown_item == "b"


@pytest.mark.parametrize("bad", [
    {**receipt("b"), "refs": {"instance": None}},
    {**receipt("b", False), "error": {}},
    {**receipt("b", False), "refs": {"instance": {"workspace": "w", "object": "q"}}},
    {**receipt("b", False), "error": {
        "code": "invented", "message": "Unavailable", "refs": [], "evidence": []}},
    {**receipt("b"), "unexpected": "field"},
    {**receipt("b"), "refs": {"instance": {"workspace": "w", "object": ""}}},
    {**receipt("b"), "refs": {"instance": {"workspace": "w", "object": "q", "extra": 1}}},
    {**receipt("b", False), "error": {
        "code": "conflict", "message": "Unavailable", "refs": [None], "evidence": []}},
    {**receipt("b", False), "error": {
        "code": "conflict", "message": "Unavailable", "refs": [], "evidence": [{}]}},
    {**receipt("b", False), "error": {
        "code": "conflict", "message": "Unavailable", "refs": [], "evidence": [], "extra": 1}},
])
def test_invalid_complete_receipt_fences_attempt_and_preserves_confirmed_prefix(bad):
    calls = []
    world = []
    prior = receipt("a")
    prior["refs"] = {"instance": {"workspace": "w", "object": "q"}}
    saved = deepcopy(prior)

    def claim(ids):
        calls.append(ids)
        world.extend(ids)  # The effect may already exist despite an invalid response.
        return prior if ids == ("a",) else bad

    with pytest.raises(ClaimError) as caught:
        release(plan("drain", ("a", "b", "c")), claim)
    error = caught.value
    prior["refs"]["instance"]["object"] = "changed"
    assert error.result.claimed == ("a",)
    assert error.result.remaining == ("b", "c")
    assert error.result.receipts == (saved,)
    assert error.result.refusal is None
    assert error.unknown_item == "b"
    assert calls == [("a",), ("b",)]
    assert world == ["a", "b"]
    assert error.__cause__ is not None


@pytest.mark.parametrize("accepted", [True, False])
@pytest.mark.parametrize("wrong_command", ["claim-a", "another-occurrence-b"])
def test_mismatched_command_receipt_is_unknown_even_if_schema_valid(accepted, wrong_command):
    calls = []
    commands = {item: "claim-" + item for item in ("a", "b", "c")}

    def claim(ids):
        calls.append(ids)
        if ids == ("b",):
            return {**receipt("b", accepted), "command_id": wrong_command}
        return receipt(ids[0])

    with pytest.raises(ClaimError) as caught:
        release(("a", "b", "c"), claim, command_ids=commands)
    assert caught.value.result.claimed == ("a",)
    assert caught.value.result.remaining == ("b", "c")
    assert caught.value.result.receipts == (receipt("a"),)
    assert caught.value.result.refusal is None
    assert caught.value.unknown_item == "b"
    assert calls == [("a",), ("b",)]


def test_reused_command_receipt_cannot_confirm_another_item():
    calls = []

    def claim(ids):
        calls.append(ids)
        return receipt("a")

    with pytest.raises(ClaimError) as caught:
        release(("a", "b", "c"), claim)
    assert caught.value.result.receipts == (receipt("a"),)
    assert caught.value.result.claimed == ("a",)
    assert caught.value.result.remaining == ("b", "c")
    assert caught.value.unknown_item == "b"
    assert calls == [("a",), ("b",)]


@pytest.mark.parametrize("refs", [
    {}, {"instance": {"workspace": "other", "object": "q"}},
    {"instance": {"workspace": "w", "object": "other"}},
    {"execution": {"workspace": "w", "object": "submission"}},
])
def test_wrong_owner_or_submission_receipt_cannot_confirm_a_claim(refs):
    owner = {"workspace": "w", "object": "q"}
    prior = {**receipt("a"), "refs": {"instance": owner}}
    calls = []

    def claim(ids):
        calls.append(ids)
        return prior if ids == ("a",) else {**receipt("b"), "refs": refs}

    with pytest.raises(ClaimError) as caught:
        release(("a", "b", "c"), claim, owner=owner)
    assert caught.value.result.claimed == ("a",)
    assert caught.value.result.receipts == (prior,)
    assert caught.value.result.remaining == ("b", "c")
    assert caught.value.result.refusal is None
    assert caught.value.unknown_item == "b"
    assert calls == [("a",), ("b",)]


@pytest.mark.parametrize("expectations", [
    {"command_ids": {}}, {"command_ids": {"a": "claim-a"}},
    {"command_ids": {"a": "same", "b": "same"}},
    {"command_ids": {"a": "claim-a", "b": ""}},
    {"command_ids": {"a": "claim-a", "b": True}},
    {"owner": {"workspace": "w", "object": ""}},
    {"owner": {"workspace": "w", "object": "q", "extra": 1}},
])
def test_validate_identity_expectations_before_any_claim(expectations):
    calls = []
    with pytest.raises(ValueError):
        release(("a", "b"), lambda ids: calls.append(ids), **expectations)
    assert calls == []


INVALID_COMMAND_IDS = [
    pytest.param("private-\ud800-tail", id="high-surrogate"),
    pytest.param("private-\udfff-tail", id="low-surrogate"),
    pytest.param("private-" + chr(0xD83D) + chr(0xDE80) + "-tail", id="surrogate-pair"),
]
COMMAND_UNICODE_ERROR = "Command IDs must be strict-Unicode strings"


@pytest.mark.parametrize("bad_command", INVALID_COMMAND_IDS)
def test_surrogate_ack_after_invocation_still_has_unknown_outcome(bad_command):
    calls = []
    effects = []
    commands = {"a": "claim-a", "b": "claim-b", "c": "claim-c"}

    def claim(ids):
        calls.append(ids)
        effects.extend(ids)
        return ({**receipt("b"), "command_id": bad_command} if ids == ("b",)
                else receipt(ids[0]))

    with pytest.raises(ClaimError) as caught:
        release(("a", "b", "c"), claim, command_ids=commands)
    assert calls == [("a",), ("b",)]
    assert effects == ["a", "b"]
    assert caught.value.result.claimed == ("a",)
    assert caught.value.result.receipts == (receipt("a"),)
    assert caught.value.result.remaining == ("b", "c")
    assert caught.value.result.refusal is None
    assert caught.value.unknown_item == "b"
    assert caught.value.__cause__.error["code"] == "invalid_utf8"


@pytest.mark.parametrize("bad_command", INVALID_COMMAND_IDS)
@pytest.mark.parametrize(("items", "bad_item"), [
    (["first", "later"], "later"),
    (["first", "middle", "last"], "middle"),
    (["first", "middle", "last"], "last"),
])
def test_malformed_later_command_prevents_every_claim(tmp_path, items, bad_item, bad_command):
    commands = {item: "claim-" + item for item in items}
    commands[bad_item] = bad_command
    owner = {"workspace": "w", "object": "owner"}
    original = deepcopy((items, commands, owner))
    effect = tmp_path / "effect.txt"
    effect.write_bytes(b"untouched\n")
    calls = []

    def claim(ids):
        calls.append(ids)
        with effect.open("ab") as stream:
            stream.write((ids[0] + "\n").encode("utf-8"))
        return {**receipt(ids[0]), "command_id": commands[ids[0]],
                "refs": {"instance": owner}}

    with pytest.raises(ValueError) as caught:
        release(items, claim, command_ids=commands, owner=owner)
    assert type(caught.value) is ValueError
    assert str(caught.value) == COMMAND_UNICODE_ERROR
    assert calls == []
    assert (items, commands, owner) == original
    assert effect.read_bytes() == b"untouched\n"

    commands[bad_item] = "corrected-\U0001f680-" + bad_item
    assert calls == []
    result = release(items, claim, command_ids=commands, owner=owner)
    assert result.claimed == (("first", "later") if len(items) == 2
                              else ("first", "middle", "last"))
    assert result.remaining == () and result.refusal is None
    assert result.receipts == tuple({**receipt(item), "command_id": commands[item],
                                    "refs": {"instance": owner}} for item in items)
    for accepted in result.receipts:
        validate_record("Receipt", accepted)
    assert calls == [(item,) for item in items]
    assert effect.read_bytes() == (b"untouched\nfirst\nlater\n" if len(items) == 2
                                   else b"untouched\nfirst\nmiddle\nlast\n")


def test_scalar_and_long_expected_commands_and_empty_release():
    commands = {"a": "claim-\u0000-\u00e9-\u6771\u4eac-\ud7ff-\ue000",
                "b": "claim-\U0001f680-\U0010ffff", "c": "x" * 300}
    expected = tuple({**receipt(item), "command_id": commands[item]} for item in ("a", "b", "c"))
    calls = []

    def claim(ids):
        calls.append(ids)
        return expected[len(calls) - 1]

    result = release(iter(("a", "b", "c")), claim, command_ids=commands)
    assert result.claimed == ("a", "b", "c")
    assert result.receipts == expected
    assert result.remaining == () and result.refusal is None
    for accepted in result.receipts:
        validate_record("Receipt", accepted)
    assert calls == [("a",), ("b",), ("c",)]
    calls.clear()
    empty = release(iter(()), claim, command_ids={})
    assert (empty.claimed, empty.remaining, empty.receipts, empty.refusal) == ((), (), (), None)
    assert calls == []


def test_expected_commands_reject_subclasses_and_non_mapping_before_claim():
    class CommandString(str):
        pass

    for commands in (["claim-a", "claim-b"], {"a": "claim-a", "b": CommandString("claim-b")},
                     {"a": "claim-a", "b": None}, {"a": "claim-a", "b": "claim-b", "extra": "claim-c"}):
        original = deepcopy(commands)
        calls = []
        with pytest.raises(ValueError):
            release(("a", "b"), lambda ids: calls.append(ids), command_ids=commands)
        assert calls == []
        assert commands == original


def test_identity_expectations_are_frozen_and_valid_nested_refusal_is_retained():
    owner = {"workspace": "w", "object": "q"}
    commands = {"a": "claim-a", "b": "claim-b"}
    saved_owner = owner.copy()
    prior = {**receipt("a"), "refs": {"instance": saved_owner}}
    refused = receipt("b", False)
    refused["error"].update(refs=[saved_owner], evidence=[{"workspace": "w", "object": "e"}])
    saved_refusal = deepcopy(refused)
    calls = []

    def claim(ids):
        calls.append(ids)
        commands["b"] = "changed"
        owner["object"] = "changed"
        return prior if ids == ("a",) else refused

    result = release(("a", "b"), claim, command_ids=commands, owner=owner)
    refused["error"]["evidence"].clear()
    assert result.claimed == ("a",)
    assert result.remaining == ("b",)
    assert result.receipts == (prior,)
    assert result.refusal == saved_refusal
    assert calls == [("a",), ("b",)]


def test_receipts_are_detached_from_a_reused_adapter_buffer():
    buffer = {}
    def claim(ids):
        buffer.clear()
        buffer.update(receipt(ids[0]))
        return buffer
    result = release(("a", "b"), claim)
    buffer.clear()
    assert result.receipts == (receipt("a"), receipt("b"))


def test_validate_entire_release_scope_before_any_claim():
    calls = []
    with pytest.raises(ValueError):
        release(["a", "a"], lambda ids: calls.append(ids))
    assert calls == []
    assert release([], lambda ids: calls.append(ids)).claimed == ()
    assert calls == []


def request():
    return {"items": [
        {"id": "old", "priority": 0, "queued_at": 0, "sequence": 0, "eligible": True},
        {"id": "urgent", "priority": 1, "queued_at": 30, "sequence": 1, "eligible": True}],
        "now": {"numerator": 90, "denominator": 3}, "aging_seconds": 30,
        "max_items": 10, "action": "drain", "batch_size": 2}


def test_pure_leaf_plans_without_context_access_or_claims_and_preserves_sources():
    class NoEffects:
        def __getattr__(self, name):
            pytest.fail("Pure planning accessed runtime context")
    sources = [{"kind": "state", "ref": {"workspace": "w", "object": "s"}, "revision": "s1"}]
    observation = {"value": {"kind": "json", "value": request()}, "sources": sources}
    output = execute(NoEffects(), {"request": observation})
    assert output == {"plan": {"value": {"kind": "json", "value": ["old", "urgent"]},
                               "sources": sources}}
    sources.clear()
    assert len(output["plan"]["sources"]) == 1


@pytest.mark.parametrize("number", [1.0, True, {"numerator": 1, "denominator": 0},
    {"numerator": True, "denominator": 1}, {"numerator": 1, "denominator": -1}])
def test_leaf_rejects_inexact_or_invalid_json_clocks(number):
    data = request()
    data["now"] = number
    with pytest.raises(ValueError):
        execute(None, {"request": {"value": {"kind": "json", "value": data}, "sources": []}})


REQUEST_SHAPE_ERROR = (
    "Request must be a built-in dict with exactly items, now, aging_seconds, "
    "max_items, action and batch_size")
ITEM_SHAPE_ERROR = (
    "Each item must be a built-in dict with exactly id, priority, queued_at, sequence and eligible")
RATIONAL_SHAPE_ERROR = (
    "Rational objects must be built-in dicts with exactly numerator and denominator")


class DictSubclass(dict):
    pass


class ListSubclass(list):
    pass


def assert_request_refused(data, message):
    inputs = {"request": {"value": {"kind": "json", "value": data}, "sources": [
        {"kind": "state", "ref": {"workspace": "w", "object": "s"}, "revision": "s1"}]}}
    original = deepcopy(inputs)
    with pytest.raises(ValueError) as caught:
        execute(None, inputs)
    assert str(caught.value) == message
    assert inputs == original


@pytest.mark.parametrize("items", [
    pytest.param({}, id="empty-object"), pytest.param("", id="empty-string"),
    None, 0, True, 1.5, "private-row-value", (), DictSubclass(), ListSubclass(),
])
def test_leaf_refuses_non_list_items_without_changing_observations(items):
    data = request()
    data["items"] = items
    assert_request_refused(data, "items must be a built-in list")


@pytest.mark.parametrize("data", [None, [], "private-request-value", 1, DictSubclass(request())])
def test_leaf_requires_a_builtin_request_object(data):
    assert_request_refused(data, REQUEST_SHAPE_ERROR)


@pytest.mark.parametrize("field", ["items", "now", "aging_seconds", "max_items", "action", "batch_size"])
def test_leaf_refuses_missing_request_fields(field):
    data = request()
    del data[field]
    assert_request_refused(data, REQUEST_SHAPE_ERROR)


def test_leaf_refuses_extra_request_fields_without_disclosing_them():
    data = {**request(), "private-request-field": "private-request-value"}
    assert_request_refused(data, REQUEST_SHAPE_ERROR)


@pytest.mark.parametrize("row", [None, [], "private-row-value", 1, {}, DictSubclass(request()["items"][0])])
def test_leaf_requires_builtin_item_objects(row):
    data = request()
    data["items"] = [row]
    assert_request_refused(data, ITEM_SHAPE_ERROR)


@pytest.mark.parametrize("field", ["id", "priority", "queued_at", "sequence", "eligible"])
def test_leaf_refuses_missing_item_fields(field):
    data = request()
    del data["items"][0][field]
    assert_request_refused(data, ITEM_SHAPE_ERROR)


@pytest.mark.parametrize("action", ["next", "batch", "drain"])
@pytest.mark.parametrize("eligible", [True, False])
@pytest.mark.parametrize(("changes", "message"), [
    ({"private-item-field": "private-item-value"}, ITEM_SHAPE_ERROR),
    ({"sequence": "private-sequence-value"}, "sequence must be a nonnegative integer"),
])
def test_leaf_validates_later_rows_before_selection(action, eligible, changes, message):
    data = request()
    data.update(action=action, batch_size=1)
    # This low priority row is beyond either selected prefix, even when eligible.
    data["items"].append({"id": "later", "priority": -100, "queued_at": 0,
                          "sequence": 2, "eligible": eligible, **changes})
    assert_request_refused(data, message)


@pytest.mark.parametrize("field", ["now", "aging_seconds", "priority", "queued_at"])
@pytest.mark.parametrize("number", [
    {}, {"numerator": 1}, {"denominator": 3},
    {"numerator": 1, "denominator": 3, "private-rational-field": "private-value"},
    DictSubclass(numerator=1, denominator=3),
])
def test_leaf_refuses_malformed_rational_objects(field, number):
    data = request()
    target = data["items"][-1] if field in ("priority", "queued_at") else data
    target[field] = number
    assert_request_refused(data, RATIONAL_SHAPE_ERROR)


@pytest.mark.parametrize("action", ["next", "batch", "drain"])
@pytest.mark.parametrize("empty", ["no-items", "all-ineligible"])
def test_leaf_returns_literal_empty_plan_for_valid_empty_requests(action, empty):
    data = request()
    data["action"] = action
    if empty == "no-items":
        data["items"] = []
    else:
        for row in data["items"]:
            row["eligible"] = False
    inputs = {"request": {"value": {"kind": "json", "value": data}, "sources": []}}
    original = deepcopy(inputs)
    assert execute(None, inputs) == {"plan": {"value": {"kind": "json", "value": []}, "sources": []}}
    assert inputs == original


def test_declaration_exposes_a_pure_leaf_and_detaches_binding():
    code = {"source": {"workspace": "w", "object": "capture"}, "sha256": "a" * 64,
            "entrypoint": "unused", "artifact_sha256": "b" * 64}
    body = definition(code)
    code["source"]["object"] = "changed"
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"]["source"]["object"] == "capture"
    assert body["implementation"]["code"]["entrypoint"] == "execute"
    assert body["ports"][0] == {"id": "run", "direction": "in", "mode": "action",
                                "cardinality": "one", "type": {"type": "null"}}
    assert [port["id"] for port in body["ports"]] == ["run", "request", "plan"]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False},
                             "initial": {}}


def retained_code(runtime, root, module):
    """Capture the actual installed bytes through the public FileStore commands."""
    assert isinstance(runtime.sources, FileStore)
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Run these integration tests against an installed wheel"
    path = Path(module.__file__)
    data = path.read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    observed = runtime.read({"kind": "capture", "capture": capture})
    assert observed["value"] == {"kind": "text", "value": data.decode("utf-8")}
    assert observed["sources"][0]["sha256"] == hashlib.sha256(data).hexdigest()
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "entrypoint": "unused", "artifact_sha256": artifact}


def execution_records(runtime):
    # Read canonical persisted records independently of submission receipts/hints.
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return {key: json.loads(body) for key, body in db.execute(
            "SELECT id, body FROM objects WHERE kind='execution' ORDER BY id")}


def sqlite_rows(runtime):
    """Observe every persisted table, including receipts, events and FileStore."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = [name for (name,) in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {name: db.execute(
            'SELECT * FROM "' + name.replace('"', '""') + '" ORDER BY rowid').fetchall()
            for name in tables}


@pytest.mark.parametrize("bad_command", INVALID_COMMAND_IDS)
def test_command_preflight_preserves_real_workspace_then_corrected_release_persists(tmp_path, bad_command):
    workspace = tmp_path / "workspace"
    effect = tmp_path / "effect.txt"
    effect.write_bytes(b"untouched\n")
    items = ["first", "later"]
    commands = {"first": "release-first-\U0001f680", "later": bad_command}
    with open_workspace(workspace) as runtime:
        assert isinstance(runtime.sources, FileStore)
        root = page(runtime)
        owner_definition = publish_leaf(runtime, runtime.sources,
            "def execute(context, inputs):\n    return {}\n", [], state={
                "schema": {"type": "object", "required": ["claimed"],
                    "additionalProperties": False, "properties": {"claimed": {
                        "type": "array", "items": {"type": "string"}}}},
                "initial": {"claimed": []}})
        owner = edit(runtime, root, [add("owner", owner_definition)])["refs"]["owner"]
        before_owner = runtime.inspect(owner)
        before_rows = sqlite_rows(runtime)
        original = deepcopy((items, commands, owner))
        calls, submitted, accepted, states = [], [], [], []

        def claim(ids):
            calls.append(ids)
            current = runtime.inspect(owner)["body"]
            request = {"id": commands[ids[0]], "op": "state.compare_set", "args": {
                "instance": owner, "expected_revision": current["state_revision"],
                "value": {"claimed": current["state"]["claimed"] + list(ids)}}}
            submitted.append(deepcopy(request))
            actual = runtime.invoke(request)
            validate_record("Receipt", actual)
            assert actual == {"command_id": commands[ids[0]], "disposition": "accepted",
                              "refs": {"instance": owner}, "cursor": runtime.changes()["cursor"],
                              "error": None}
            accepted.append(deepcopy(actual))
            states.append(runtime.inspect(owner)["body"])
            with effect.open("ab") as stream:
                stream.write((ids[0] + "\n").encode("utf-8"))
            return actual

        with pytest.raises(ValueError) as caught:
            release(items, claim, command_ids=commands, owner=owner)
        assert type(caught.value) is ValueError
        assert str(caught.value) == COMMAND_UNICODE_ERROR
        assert (items, commands, owner) == original
        assert calls == submitted == accepted == states == []
        assert sqlite_rows(runtime) == before_rows
        assert runtime.inspect(owner) == before_owner
        assert execution_records(runtime) == {}
        assert effect.read_bytes() == b"untouched\n"

        commands["later"] = "release-corrected-\u6771\u4eac-" + "x" * 300
        assert sqlite_rows(runtime) == before_rows
        assert calls == []
        result = release(items, claim, command_ids=commands, owner=owner)
        assert calls == [("first",), ("later",)]
        assert result.claimed == ("first", "later")
        assert result.remaining == () and result.refusal is None
        assert result.receipts == tuple(accepted)
        assert [request["id"] for request in submitted] == [
            "release-first-\U0001f680", "release-corrected-\u6771\u4eac-" + "x" * 300]
        assert [request["args"]["value"] for request in submitted] == [
            {"claimed": ["first"]}, {"claimed": ["first", "later"]}]
        assert [state["state"] for state in states] == [
            {"claimed": ["first"]}, {"claimed": ["first", "later"]}]
        revisions = [before_owner["body"]["state_revision"]] + [
            state["state_revision"] for state in states]
        assert len(set(revisions)) == 3
        assert [request["args"]["expected_revision"] for request in submitted] == revisions[:2]
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            persisted = {identity: json.loads(body) for identity, body in db.execute(
                "SELECT id, body FROM receipts")}
            for actual in accepted:
                assert persisted[actual["command_id"]] == actual
            assert len(persisted) == len(before_rows["receipts"]) + 2
            state_rows = db.execute(
                "SELECT revision, body FROM cells WHERE object_id=? AND kind='state'",
                (owner["object"],)).fetchall()
            assert [(revision, json.loads(body)) for revision, body in state_rows] == [
                (revisions[2], {"claimed": ["first", "later"]})]
            history = db.execute(
                "SELECT revision, body FROM revisions WHERE object_id=? AND kind='state' ORDER BY rowid",
                (owner["object"],)).fetchall()
            assert [(revision, json.loads(body)) for revision, body in history] == [
                (revisions[0], {"claimed": []}),
                (revisions[1], {"claimed": ["first"]}),
                (revisions[2], {"claimed": ["first", "later"]})]
        assert execution_records(runtime) == {}
        assert effect.read_bytes() == b"untouched\nfirst\nlater\n"
        after_owner = runtime.inspect(owner)
        after_rows = sqlite_rows(runtime)

    with open_workspace(workspace) as runtime:
        assert runtime.inspect(owner) == after_owner
        assert sqlite_rows(runtime) == after_rows
        assert execution_records(runtime) == {}
        for request, actual in zip(submitted, accepted):
            assert runtime.invoke(request) == actual
        assert sqlite_rows(runtime) == after_rows
        assert effect.read_bytes() == b"untouched\nfirst\nlater\n"


def rational_request(action="drain", empty=False):
    return {"items": [
        {"id": "z", "priority": {"numerator": 1, "denominator": 2},
         "queued_at": {"numerator": 1, "denominator": 3}, "sequence": 3, "eligible": not empty},
        {"id": "blocked", "priority": 100, "queued_at": 0, "sequence": 0, "eligible": False},
        {"id": "a", "priority": 0, "queued_at": 0, "sequence": 3, "eligible": not empty},
        {"id": "first", "priority": 0, "queued_at": 0, "sequence": 2, "eligible": not empty},
        {"id": "low", "priority": -2, "queued_at": 0, "sequence": 4, "eligible": not empty}],
        "now": {"numerator": 1, "denominator": 3},
        "aging_seconds": {"numerator": 2, "denominator": 3},
        "max_items": 10, "action": action, "batch_size": 2}


def planner_graph(runtime, data, sentinel):
    root = page(runtime)
    body = definition(retained_code(runtime, root, queue_policy))
    planner = put(runtime, body)
    codec = retained_code(runtime, root, node_library)
    consumer_body = node_library.node_definition(codec, "encode_json")
    # Narrow the generic JSON consumer to this array envelope. Runtime requires
    # structurally equal schemas for a binding, even for valid JSON subtypes.
    consumer_body["ports"][0]["type"] = deepcopy(body["ports"][-1]["type"])
    consumer = put(runtime, consumer_body)
    sink = publish_leaf(runtime, runtime.sources, '''
from pathlib import Path
def execute(context, inputs):
    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]
    with Path(path).open("a", encoding="utf-8", newline="") as stream:
        stream.write(inputs["input"]["value"]["value"] + "\\n")
    return {}
''', [{"id": "run", "direction": "in", "cardinality": "one", "mode": "action",
       "type": {"type": "null"}},
      {**deepcopy(consumer_body["ports"][-1]), "id": "input", "direction": "in"}],
        "explicit", ["local_commit"])
    nodes = edit(runtime, root, [add("planner", planner, {"request": {"kind": "json", "value": data}}),
        add("consumer", consumer), add("sink", sink, {"path": str(sentinel)}),
        binding(("planner", "plan"), ("consumer", "input")),
        binding(("consumer", "value"), ("sink", "input"))])["refs"]
    return root, nodes, planner, codec, body


def connect_request(runtime, root, data, codec, planner_body):
    body = node_library.node_definition(codec, "decode_json")
    body["ports"][-1]["type"] = deepcopy(planner_body["ports"][1]["type"])
    decoder = put(runtime, body)
    edit(runtime, root, [add("corrected-request", decoder,
        {"input": {"kind": "text", "value": json.dumps(data)}}),
        binding(("corrected-request", "value"), ("planner", "request"))])
    return decoder


def capture_command(runtime, node, identity):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": {}, "parent": None}}


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize(("action", "first_ids", "later_ids", "encoded", "later_encoded"), [
    ("next", ["first"], ["late"], '["first"]', '["late"]'),
    ("batch", ["first", "a"], ["late", "a"], '["first","a"]', '["late","a"]'),
    ("drain", ["first", "a", "z", "low"], ["late", "a", "z", "low", "first"],
     '["first","a","z","low"]', '["late","a","z","low","first"]'),
])
def test_explicit_plan_retains_inputs_across_edits_reopen_and_command_replay(
        tmp_path, action, first_ids, later_ids, encoded, later_encoded, empty):
    data = rational_request(action, empty)
    original_request = deepcopy(data)
    if empty:
        first_ids, encoded = [], "[]"
    sentinel = tmp_path / "effect.txt"
    sentinel.write_bytes(b"untouched\n")
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, nodes, planner, codec, body = planner_graph(runtime, data, sentinel)
        expected_output = {"value": {"kind": "json", "value": first_ids},
                           "sources": [{"kind": "definition", **planner}]}
        assert runtime.evaluate({"node": nodes["planner"], "port": "plan"}) == expected_output
        assert runtime.evaluate({"node": nodes["consumer"], "port": "value"})["value"] == {
            "kind": "text", "value": encoded}
        assert execution_records(runtime) == {}
        assert sentinel.read_bytes() == b"untouched\n"

        original_command = capture_command(runtime, nodes["planner"], "plan-first")
        receipt = runtime.invoke(original_command)
        assert receipt["error"] is None, receipt
        records = execution_records(runtime)
        assert len(records) == 1
        first = records[receipt["refs"]["execution"]["object"]]
        validate_record("Execution", first)
        assert first["target"] == {"node": nodes["planner"], "port": "run"}
        assert first["status"] == "succeeded" and first["dispatch"] == "not_dispatched"
        assert first["error"] is None and first["parent"] is None
        assert first["inputs"] == {"request": {
            "value": {"kind": "json", "value": original_request}, "sources": []}}
        assert first["outputs"] == {"plan": expected_output}
        assert saved(runtime, receipt, "plan") == expected_output
        closure = runtime.inspect(first["closure"])["body"]
        assert closure["nodes"][nodes["planner"]["object"]]["definition"] == body
        assert runtime.read({"kind": "capture", "capture": body["implementation"]["code"]["source"]})[
            "value"]["value"].encode("utf-8") == Path(queue_policy.__file__).read_bytes()
        assert sentinel.read_bytes() == b"untouched\n"

        corrected = rational_request(action)
        corrected["items"][2]["priority"] = 5
        corrected["items"][3]["priority"] = -10
        corrected["items"].append({"id": "late", "priority": 7, "queued_at": corrected["now"],
                                   "sequence": 5, "eligible": True})
        decoder = connect_request(runtime, root, corrected, codec, body)
        expected_input = {"value": {"kind": "json", "value": corrected},
                          "sources": [{"kind": "definition", **decoder}]}
        later_output = {"value": {"kind": "json", "value": later_ids},
                        "sources": [{"kind": "definition", **decoder}, {"kind": "definition", **planner}]}
        assert runtime.evaluate({"node": nodes["planner"], "port": "plan"}) == later_output
        assert runtime.evaluate({"node": nodes["consumer"], "port": "value"})["value"] == {
            "kind": "text", "value": later_encoded}
        assert execution_records(runtime) == records
        later = runtime.invoke(capture_command(runtime, nodes["planner"], "plan-later"))
        assert later["error"] is None, later
        later_record = runtime.inspect(later["refs"]["execution"])["body"]
        assert later_record["status"] == "succeeded"
        assert later_record["dispatch"] == "not_dispatched"
        assert later_record["inputs"] == {"request": expected_input}
        assert later_record["outputs"] == {"plan": later_output}
        # Caller mutations and later graph inputs cannot rewrite captured evidence.
        data["items"].clear()
        expected_input["sources"].clear()
        assert runtime.inspect(later["refs"]["execution"])["body"] == later_record
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == first
        assert saved(runtime, receipt, "plan") == expected_output
        before_reopen = execution_records(runtime)
        assert len(before_reopen) == 2
        assert sentinel.read_bytes() == b"untouched\n"

    with open_workspace(workspace) as runtime:
        assert execution_records(runtime) == before_reopen
        assert saved(runtime, receipt, "plan") == expected_output
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == first
        assert runtime.invoke(original_command) == receipt
        assert runtime.evaluate({"node": nodes["planner"], "port": "plan"}) == later_output
        assert execution_records(runtime) == before_reopen
        assert sentinel.read_bytes() == b"untouched\n"


def test_scratch_sink_writes_only_when_explicitly_submitted(tmp_path):
    sentinel = tmp_path / "effect.txt"
    sentinel.write_bytes(b"untouched\n")
    with open_workspace(tmp_path / "workspace") as runtime:
        _, nodes, _, _, _ = planner_graph(runtime, rational_request(), sentinel)
        assert execution_records(runtime) == {}
        assert sentinel.read_bytes() == b"untouched\n"
        receipt = runtime.invoke(capture_command(runtime, nodes["sink"], "explicit-sink"))
        assert receipt["error"] is None, receipt
        records = execution_records(runtime)
        assert len(records) == 1
        execution = records[receipt["refs"]["execution"]["object"]]
        assert execution["target"] == {"node": nodes["sink"], "port": "run"}
        assert execution["status"] == "succeeded" and execution["dispatch"] == "observed"
        assert sentinel.read_bytes() == b'untouched\n["first","a","z","low"]\n'


@pytest.mark.parametrize("invalid", ["duplicate", "future", "denominator", "item_limit", "selection_limit"])
def test_invalid_explicit_request_has_no_plan_or_effect_and_can_be_corrected(tmp_path, invalid):
    data = rational_request()
    if invalid == "duplicate":
        data["items"][1]["id"] = "a"  # Also validate ineligible items.
    elif invalid == "future":
        data["items"][1]["queued_at"] = 1
    elif invalid == "denominator":
        data["aging_seconds"]["denominator"] = 0
    elif invalid == "item_limit":
        data["max_items"] = 4
    else:
        data["batch_size"] = MAX_ITEMS + 1
    sentinel = tmp_path / "effect.txt"
    sentinel.write_bytes(b"untouched\n")
    with open_workspace(tmp_path / "workspace") as runtime:
        root, nodes, _, codec, body = planner_graph(runtime, data, sentinel)
        for node, port in ((nodes["planner"], "plan"), (nodes["consumer"], "value")):
            failure = runtime.evaluate({"node": node, "port": port})
            validate_record("Failure", failure)
            assert failure["error"]["code"] == "invalid_result"
            assert "value" not in failure
        assert execution_records(runtime) == {}
        receipt = runtime.invoke(capture_command(runtime, nodes["planner"], "invalid-plan"))
        assert receipt["error"] is None, receipt  # Acceptance is not success.
        failed = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["dispatch"] == "not_dispatched"
        assert failed["error"]["code"] == "interrupted"
        assert failed["outputs"] is None
        assert "error" in saved(runtime, receipt, "plan")
        assert len(execution_records(runtime)) == 1
        assert sentinel.read_bytes() == b"untouched\n"
        connect_request(runtime, root, rational_request(), codec, body)
        corrected = runtime.invoke(capture_command(runtime, nodes["planner"], "corrected-plan"))
        assert corrected["error"] is None, corrected
        assert runtime.inspect(corrected["refs"]["execution"])["body"]["status"] == "succeeded"
        assert saved(runtime, corrected, "plan")["value"] == {
            "kind": "json", "value": ["first", "a", "z", "low"]}
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == failed
        assert len(execution_records(runtime)) == 2
        assert sentinel.read_bytes() == b"untouched\n"


@pytest.mark.parametrize("malformed", ["empty-object", "empty-string", "later-ineligible-row"])
def test_malformed_request_failure_survives_correction_reopen_and_replay(tmp_path, malformed):
    data = rational_request("next")
    if malformed == "empty-object":
        data["items"] = {}
    elif malformed == "empty-string":
        data["items"] = ""
    else:
        # A valid first selection must not hide a malformed later, ineligible row.
        data["items"].append({"id": "private-later-value", "priority": -100,
                              "queued_at": 0, "sequence": 5, "eligible": False,
                              "private-extra-field": "private-extra-value"})
    supplied = deepcopy(data)
    sentinel = tmp_path / "effect.txt"
    sentinel.write_bytes(b"untouched\n")
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root, nodes, planner, codec, body = planner_graph(runtime, data, sentinel)
        before_evaluation = sqlite_rows(runtime)
        for _ in range(3):
            for node, port in ((nodes["planner"], "plan"), (nodes["consumer"], "value")):
                failure = runtime.evaluate({"node": node, "port": port})
                validate_record("Failure", failure)
                assert failure == {"error": {
                    "code": "invalid_result",
                    "message": "Trusted Python evaluation did not return a result",
                    "refs": [], "evidence": []}}
            assert execution_records(runtime) == {}
            assert sqlite_rows(runtime) == before_evaluation
            assert sentinel.read_bytes() == b"untouched\n"

        failed_command = capture_command(runtime, nodes["planner"], "malformed-plan")
        failed_receipt = runtime.invoke(failed_command)
        validate_record("Receipt", failed_receipt)
        assert failed_receipt["disposition"] == "accepted"
        assert failed_receipt["error"] is None
        records = execution_records(runtime)
        assert len(records) == 1
        failed = records[failed_receipt["refs"]["execution"]["object"]]
        validate_record("Execution", failed)
        assert failed["status"] == "failed"
        assert failed["dispatch"] == "not_dispatched"
        assert failed["outputs"] is None
        assert failed["error"] == {
            "code": "interrupted", "message": "Trusted Python leaf did not return a result",
            "refs": [failed_receipt["refs"]["execution"]], "evidence": []}
        assert failed["inputs"] == {"request": {
            "value": {"kind": "json", "value": supplied}, "sources": []}}
        failed_read = saved(runtime, failed_receipt, "plan")
        assert failed_read["error"]["code"] == "execution_unsuccessful"
        assert sentinel.read_bytes() == b"untouched\n"

        corrected = rational_request("drain")
        decoder = connect_request(runtime, root, corrected, codec, body)
        expected = {"value": {"kind": "json", "value": ["first", "a", "z", "low"]},
                    "sources": [{"kind": "definition", **decoder}, {"kind": "definition", **planner}]}
        before_corrected_evaluation = sqlite_rows(runtime)
        assert runtime.evaluate({"node": nodes["planner"], "port": "plan"}) == expected
        assert runtime.evaluate({"node": nodes["consumer"], "port": "value"})["value"] == {
            "kind": "text", "value": '["first","a","z","low"]'}
        assert sqlite_rows(runtime) == before_corrected_evaluation
        corrected_command = capture_command(runtime, nodes["planner"], "corrected-plan")
        corrected_receipt = runtime.invoke(corrected_command)
        assert corrected_receipt["disposition"] == "accepted"
        assert corrected_receipt["error"] is None
        records = execution_records(runtime)
        assert len(records) == 2
        succeeded = records[corrected_receipt["refs"]["execution"]["object"]]
        validate_record("Execution", succeeded)
        assert succeeded["status"] == "succeeded"
        assert succeeded["dispatch"] == "not_dispatched"
        assert succeeded["error"] is None
        assert succeeded["inputs"] == {"request": {
            "value": {"kind": "json", "value": corrected},
            "sources": [{"kind": "definition", **decoder}]}}
        assert succeeded["outputs"] == {"plan": expected}
        assert saved(runtime, corrected_receipt, "plan") == expected
        assert records[failed_receipt["refs"]["execution"]["object"]] == failed
        assert saved(runtime, failed_receipt, "plan") == failed_read
        # Caller edits cannot rewrite either occurrence's consumed input.
        data.clear()
        corrected["items"].clear()
        assert execution_records(runtime) == records
        before_replay = sqlite_rows(runtime)
        for original, receipt in ((failed_command, failed_receipt), (corrected_command, corrected_receipt)):
            assert runtime.invoke(original) == receipt
        assert sqlite_rows(runtime) == before_replay
        assert sentinel.read_bytes() == b"untouched\n"

    with open_workspace(workspace) as runtime:
        assert execution_records(runtime) == records
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
        assert runtime.inspect(corrected_receipt["refs"]["execution"])["body"] == succeeded
        assert saved(runtime, failed_receipt, "plan") == failed_read
        assert saved(runtime, corrected_receipt, "plan") == expected
        reopened = sqlite_rows(runtime)
        for _ in range(2):
            for original, receipt in ((failed_command, failed_receipt), (corrected_command, corrected_receipt)):
                assert runtime.invoke(original) == receipt
            assert sqlite_rows(runtime) == reopened
            assert execution_records(runtime) == records
            assert sentinel.read_bytes() == b"untouched\n"


def test_old_value_only_declaration_keeps_topology_after_new_publication_and_reopen(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        code = retained_code(runtime, root, queue_policy)
        old_body = definition(code)
        old_body["ports"] = [port for port in old_body["ports"] if port["id"] != "run"]
        old = put(runtime, old_body)
        node = edit(runtime, root, [add("old", old, {
            "request": {"kind": "json", "value": rational_request()}})])["refs"]["old"]
        current = put(runtime, definition(code))
        assert current != old
    with open_workspace(tmp_path) as runtime:
        assert runtime.inspect(old["ref"])["body"] == old_body
        assert runtime.inspect(node)["body"]["definition"] == old
        assert runtime.evaluate({"node": node, "port": "plan"})["value"] == {
            "kind": "json", "value": ["first", "a", "z", "low"]}
        refused = runtime.invoke(capture_command(runtime, node, "old-run"))
        assert refused["error"]["code"] == "missing_port"
        assert execution_records(runtime) == {}


def test_planner_source_digest_mismatch_is_refused_before_publication(tmp_path):
    with open_workspace(tmp_path) as runtime:
        root = page(runtime)
        code = retained_code(runtime, root, queue_policy)
        actual = code["sha256"]
        code["sha256"] = "0" * 64
        rejected = runtime.invoke({"id": "wrong-source", "op": "definition.put",
                                   "args": {"body": definition(code)}})
        assert rejected["error"]["code"] == "integrity_error"
        assert rejected["refs"] == {}
        assert execution_records(runtime) == {}
        code["sha256"] = actual
        put(runtime, definition(code))
        assert execution_records(runtime) == {}
