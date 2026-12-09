"""Deterministic trigger planning against caller-owned time, hints and state."""

from fractions import Fraction
import importlib.util
from pathlib import Path

import pytest

from plaina.triggers import State, claim, due, interval, manual, selected_event
from plaina.runtime import open_workspace


SOURCE = {"workspace": "canvas", "object": "source"}
SELECTOR = {"refs": [SOURCE], "kinds": ["state"]}


def batch(*changes, reset=False):
    return {"changes": list(changes), "cursor": "cursor-1", "reset": reset}


def hint(revision="r1", kind="state"):
    return {"ref": SOURCE, "revision": revision, "kind": kind, "command_id": "edit-1"}


def test_manual_occurrence_needs_explicit_request_and_claim_fences_duplicates():
    trigger = manual("run")
    empty_batch = batch()
    assert due([trigger], 100, empty_batch, State()).occurrences == ()
    plan = due([trigger], 100, empty_batch, State(), manual_requests=[("default", "run", "click-1")])
    assert len(plan.occurrences) == 1
    occurrence = plan.occurrences[0]
    claimed, state = claim(plan, State())
    assert claimed == (occurrence,)
    duplicate = due([trigger], 100, empty_batch, state,
                    manual_requests=[("default", "run", "click-1")])
    assert duplicate.occurrences == ()
    other_request = due([trigger], 100, empty_batch, state,
                        manual_requests=[("default", "run", "click-2")])
    assert other_request.occurrences[0].id != occurrence.id


@pytest.mark.parametrize(("policy", "expected_slots", "skipped"), [
    ("all", [0, 1, 2, 3], []),
    ("coalesce", [3], []),
    ("skip", [], [3]),
])
def test_interval_time_jump_uses_explicit_missed_run_policy(policy, expected_slots, skipped):
    trigger = interval("heartbeat", 10, start=Fraction(1, 2), missed=policy)
    plan = due([trigger], Fraction(40, 1), batch(), State())
    assert [item.interval_slot for item in plan.occurrences] == expected_slots
    assert [item[2] for item in plan.skipped_through] == skipped
    # Claim is the explicit progress boundary. A skip policy advances over
    # missed occurrences here, so the same elapsed slots do not return forever.
    _, state = claim(plan, State())
    later = due([trigger], 41, batch(), state)
    assert [item.interval_slot for item in later.occurrences] == [4]


def test_interval_claimed_occurrence_stays_unique_after_time_advances():
    trigger = interval("poll", 5)
    first = due([trigger], 5, batch(), State())
    claimed, state = claim(first, State())
    assert claimed[0].scheduled_at == 5
    assert due([trigger], 5, batch(), state).occurrences == ()
    next_plan = due([trigger], 10, batch(), state)
    assert [(item.interval_slot, item.scheduled_at) for item in next_plan.occurrences] == [(2, Fraction(10))]


def test_selected_event_uses_public_event_selector_and_stable_hint_identity():
    trigger = selected_event("on-edit", SELECTOR)
    duplicate = hint()
    original_batch = batch(duplicate, duplicate)
    plan = due([trigger], 2, original_batch, State())
    assert len(plan.occurrences) == 1
    original_batch["changes"][0]["revision"] = "mutated"
    assert plan.occurrences[0].event["revision"] == "r1"

    claimed, state = claim(plan, State())
    assert due([trigger], 3, batch(hint()), state).occurrences == ()
    changed = due([trigger], 3, batch(hint("r2")), state)
    assert len(changed.occurrences) == 1
    assert changed.occurrences[0].id != claimed[0].id


def test_event_reset_does_not_manufacture_occurrences_and_absent_events_do_nothing():
    trigger = selected_event("on-edit", SELECTOR)
    assert due([trigger], 1, batch(hint(), reset=True), State()).occurrences == ()
    assert due([trigger], 1, batch(hint(kind="graph")), State()).occurrences == ()
    assert due([trigger], 1, batch(), State()).occurrences == ()


def test_scopes_are_independent_for_cancellation_dedupe_and_interval_progress():
    first = interval("clock", 1, scope="left")
    second = interval("clock", 1, scope="right")
    first_plan = due([first, second], 1, batch(), State())
    assert len(first_plan.occurrences) == 2  # one current slot per scope
    left = [item for item in first_plan.occurrences if item.scope == "left"]
    assert len({item.id for item in first_plan.occurrences}) == 2
    _, state = claim(first_plan, State(), occurrence_ids=[left[0].id])
    assert due([first, second], 1, batch(), state).occurrences

    cancelled = state.cancel(first)
    remaining = due([first, second], 1, batch(), cancelled)
    assert all(item.scope == "right" for item in remaining.occurrences)
    assert cancelled.resume(first).cancelled == frozenset()


def test_planning_does_not_change_state_and_inputs_are_validated():
    trigger = interval("fast", 1, missed="all")
    state = State()
    planned = due([trigger], 4, batch(), state, max_occurrences=4)
    assert state == State()
    assert len(planned.occurrences) == 4
    bounded = due([trigger], 4, batch(), state, max_occurrences=3)
    assert [item.interval_slot for item in bounded.occurrences] == [0, 1, 2]
    with pytest.raises(ValueError, match="unique"):
        due([trigger, trigger], 4, batch(), state)
    with pytest.raises(ValueError, match="manual requests"):
        due([manual("m")], 0, batch(), state, manual_requests=[("m", "request")])


def test_bounded_interval_plan_retains_unclaimed_slots_and_claim_requires_prefix():
    trigger = interval("catch-up", 1, missed="all")
    state = State()
    first = due([trigger], 5, batch(), state, max_occurrences=3)
    assert [item.interval_slot for item in first.occurrences] == [0, 1, 2]
    with pytest.raises(ValueError, match="prefix"):
        claim(first, state, occurrence_ids=[first.occurrences[1].id])
    _, state = claim(first, state)
    second = due([trigger], 5, batch(), state, max_occurrences=3)
    assert [item.interval_slot for item in second.occurrences] == [3, 4, 5]


@pytest.mark.parametrize("policy", ["coalesce", "skip"])
@pytest.mark.parametrize("select_ids", [False, True])
def test_old_interval_plan_cannot_reclaim_retired_slots(policy, select_ids):
    trigger = interval("refresh", 10, missed=policy)
    old = due([trigger], 0, batch(), State())
    current = due([trigger], 20, batch(), State())
    _, state = claim(current, State())
    assert state.interval_through == (("default", "refresh", 2),)
    options = {"occurrence_ids": [old.occurrences[0].id]} if select_ids else {}
    claimed, unchanged = claim(old, state, **options)
    assert claimed == ()
    assert unchanged == state


@pytest.mark.parametrize("policy", ["coalesce", "skip"])
def test_stale_interval_prefix_is_checked_against_only_current_eligible_slots(policy):
    trigger = interval("refresh", 10, missed="all")
    old = due([trigger], 40, batch(), State())
    current_trigger = interval("refresh", 10, missed=policy)
    _, state = claim(due([current_trigger], 20, batch(), State()), State())
    # Slots 0..2 have already progressed. They must not block selecting slot 3,
    # nor may selecting an obsolete slot make slot 4 a valid current prefix.
    with pytest.raises(ValueError, match="prefix"):
        claim(old, state, occurrence_ids=[old.occurrences[0].id, old.occurrences[4].id])
    chosen, state = claim(old, state, occurrence_ids=[old.occurrences[0].id, old.occurrences[3].id])
    assert [item.interval_slot for item in chosen] == [3]
    assert state.interval_through == (("default", "refresh", 3),)
    chosen, state = claim(old, state)
    assert [item.interval_slot for item in chosen] == [4]


@pytest.mark.parametrize("kind", ["manual", "interval", "event"])
@pytest.mark.parametrize(("scope", "trigger_id"), [
    ("s", "m" * 256), ("s" * 256, "m"),
    ("s" * 256, "m" * 256), ("界" * 256, "é" * 256),
], ids=["long-trigger", "long-scope", "both-long", "unicode-boundaries"])
def test_accepted_trigger_identity_can_be_claimed(kind, scope, trigger_id):
    definitions = {
        "manual": manual(trigger_id, scope=scope),
        "interval": interval(trigger_id, 10, scope=scope),
        "event": selected_event(trigger_id, SELECTOR, scope=scope),
    }
    requests = [(scope, trigger_id, "r" * 256)]
    plan = due([definitions[kind]], 0, batch(hint()), State(), manual_requests=requests)
    assert len(plan.occurrences) == 1
    chosen, state = claim(plan, State())
    assert len(chosen) == 1
    assert chosen[0].id in state.claimed
    assert len(chosen[0].id) <= 256
    assert claim(plan, state) == ((), state)
    assert due([definitions[kind]], 0, batch(hint()), state, manual_requests=requests).occurrences == ()


def test_event_evidence_is_detached_on_every_read_and_stays_bound_to_identity():
    trigger = selected_event("on-edit", SELECTOR)
    plan = due([trigger], 0, batch(hint()), State())
    occurrence = plan.occurrences[0]
    view = occurrence.event
    view["revision"] = "r2"
    view["ref"]["object"] = "another-source"
    assert occurrence.event == hint()
    chosen, state = claim(plan, State())
    assert chosen[0].event == hint()
    assert chosen[0].id == occurrence.id
    chosen[0].event["ref"]["workspace"] = "another-workspace"
    assert occurrence.event == hint()
    assert due([trigger], 1, batch(hint()), state).occurrences == ()
    changed = due([trigger], 1, batch(hint("r2")), state)
    assert changed.occurrences[0].id != occurrence.id


def test_selected_event_selector_is_detached_at_construction_and_on_each_read():
    selector = {"refs": [dict(SOURCE)], "kinds": ["state"]}
    trigger = selected_event("on-edit", selector)
    selector["refs"][0]["object"] = "changed-input"
    selector["kinds"].append("graph")
    view = trigger.selector
    view["refs"][0]["object"] = "changed-view"
    view["kinds"].clear()
    assert trigger.selector == SELECTOR
    assert len(due([trigger], 0, batch(hint()), State()).occurrences) == 1
    assert due([trigger], 0, batch(hint(kind="graph")), State()).occurrences == ()


def test_current_cancellation_fences_old_plans_and_resume_keeps_progress():
    left = interval("clock", 10, scope="left")
    right = interval("clock", 10, scope="right")
    old = due([left, right], 0, batch(), State())
    cancelled = State().cancel(left)
    chosen, state = claim(old, cancelled)
    assert [item.scope for item in chosen] == ["right"]
    assert state.interval_through == (("right", "clock", 0),)
    chosen, state = claim(old, state.resume(left))
    assert [item.scope for item in chosen] == ["left"]
    assert claim(old, state) == ((), state)


def test_backward_clock_jump_cannot_reopen_interval_progress():
    trigger = interval("clock", 10)
    _, state = claim(due([trigger], 30, batch(), State()), State())
    assert due([trigger], 0, batch(), state).occurrences == ()
    next_plan = due([trigger], 40, batch(), state)
    assert [item.scheduled_at for item in next_plan.occurrences] == [40]


def test_real_runtime_hints_plan_without_effects_and_explicit_delivery_replays_once(tmp_path):
    example_path = Path(__file__).resolve().parents[1] / "examples" / "events.py"
    spec = importlib.util.spec_from_file_location("trigger_example", example_path)
    example = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(example)
    sink = tmp_path / "output.txt"
    with open_workspace(tmp_path) as runtime:
        nodes = example.setup(runtime, sink)
        current = runtime.inspect(nodes["text"])
        cursor = current["cursor"]
        example.accepted(runtime, "edit-draft", "state.compare_set", {
            "instance": nodes["text"], "expected_revision": current["body"]["state_revision"],
            "value": {"text": "draft Ω"}})
        assert runtime.evaluate({"node": nodes["text"], "port": "value"})["value"]["value"] == "draft Ω"
        hints = runtime.changes(cursor, 64)
        trigger = selected_event("on-edit", {"refs": [nodes["text"]], "kinds": ["state"]})
        before = runtime.changes(None, 1000)
        plan = due([trigger], 0, hints, State())
        chosen, state = claim(plan, State())
        assert len(chosen) == 1
        assert chosen[0].event["revision"] == runtime.inspect(nodes["text"])["body"]["state_revision"]
        assert runtime.changes(None, 1000) == before
        assert not sink.exists()
        command = example.authorization(runtime, nodes, chosen[0].id)["command"]
        receipt = runtime.invoke(command)
        assert receipt["disposition"] == "accepted", receipt
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert sink.read_text(encoding="utf-8") == "draft Ω\n"
        assert claim(plan, state) == ((), state)
        assert due([trigger], 1, hints, state).occurrences == ()
    # The caller retains its state. Reopening the runtime itself does not deliver
    # anything; runtime command replay also cannot write the same line twice.
    with open_workspace(tmp_path) as runtime:
        assert due([trigger], 2, hints, state).occurrences == ()
        assert runtime.invoke(command) == receipt
        assert sink.read_text(encoding="utf-8") == "draft Ω\n"
