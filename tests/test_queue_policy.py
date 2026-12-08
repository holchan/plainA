"""Policy oracles and injected claim-port witnesses, not raw queue conformance."""

from dataclasses import FrozenInstanceError
from copy import deepcopy
from fractions import Fraction
from itertools import count, permutations

import pytest

from plaina.queue_policy import (
    MAX_ITEMS, ClaimError, Item, Policy, definition, execute, order, plan, release,
)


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


def test_declaration_exposes_a_pure_leaf_and_detaches_binding():
    code = {"source": {"workspace": "w", "object": "capture"}, "sha256": "a" * 64,
            "entrypoint": "unused", "artifact_sha256": "b" * 64}
    body = definition(code)
    code["source"]["object"] = "changed"
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"]["code"]["source"]["object"] == "capture"
    assert body["implementation"]["code"]["entrypoint"] == "execute"
