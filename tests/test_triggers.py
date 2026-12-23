"""Deterministic trigger planning against caller-owned time, hints and state."""

from contextlib import closing
from fractions import Fraction
from copy import deepcopy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sqlite3
import sys

import pytest

from plaina.triggers import State, claim, decode_state, due, encode_state, interval, manual, selected_event
from plaina.runtime import open_workspace
from plaina.serialization import SerializationError
from plaina import node_library, text, triggers
from plaina.api import ApiError, validate_record
from plaina.definitions import text_definition


SOURCE = {"workspace": "canvas", "object": "source"}
SELECTOR = {"refs": [SOURCE], "kinds": ["state"]}


def batch(*changes, reset=False):
    return {"changes": list(changes), "cursor": "cursor-1", "reset": reset}


def hint(revision="r1", kind="state"):
    return {"ref": SOURCE, "revision": revision, "kind": kind, "command_id": "edit-1"}


# Authored wire examples, not output captured from encode_state. The mixed IDs
# identify default/run/click-1 and default/on-edit/hint() respectively.
EMPTY_CHECKPOINT = b'{"version":1,"claimed":[],"cancelled":[],"interval_through":[]}'
MIXED_CHECKPOINT = (
    '{"version":1,"claimed":["6f6da10a9b1ca9f05f7f1cde31f32b4e73c55ac9850009027b86735faba68a9d",'
    '"bfd363f5d99ae3003779172ff5c07a6d7d2de865224fb042f31e898bf818998a"],'
    '"cancelled":[["left","run"],["右🌱","run"]],'
    '"interval_through":[["右🌱","clock",9007199254740993],["left","clock",0]]}'
).encode("utf-8")


@pytest.mark.parametrize(("wire", "expected"), [
    (EMPTY_CHECKPOINT, State()),
    (MIXED_CHECKPOINT, State(frozenset({
        "bfd363f5d99ae3003779172ff5c07a6d7d2de865224fb042f31e898bf818998a",
        "6f6da10a9b1ca9f05f7f1cde31f32b4e73c55ac9850009027b86735faba68a9d"}),
                             frozenset({("右🌱", "run"), ("left", "run")}),
                             (("右🌱", "clock", 9007199254740993), ("left", "clock", 0)))),
])
def test_checkpoint_wire_fixtures_preserve_state_and_deterministic_set_order(wire, expected):
    assert decode_state(wire) == expected
    assert encode_state(expected) == wire
    assert decode_state(wire) is not expected


def test_checkpoint_accepts_unordered_sets_without_reordering_progress():
    wire = (b'{"interval_through":[["z","clock",2],["a","clock",3]],'
            b'"cancelled":[["z","run"],["a","run"]],'
            b'"claimed":["z","a"],"version":1}')
    state = decode_state(wire)
    assert state == State(frozenset({"a", "z"}), frozenset({("a", "run"), ("z", "run")}),
                          (("z", "clock", 2), ("a", "clock", 3)))
    assert encode_state(state) == (
        b'{"version":1,"claimed":["a","z"],"cancelled":[["a","run"],["z","run"]],'
        b'"interval_through":[["z","clock",2],["a","clock",3]]}')


def test_mixed_wire_fixture_fences_original_manual_and_event_claims():
    state = decode_state(MIXED_CHECKPOINT)
    definitions = [manual("run"), selected_event("on-edit", SELECTOR)]
    plan = due(definitions, 0, batch(hint()), state,
               manual_requests=[("default", "run", "click-1")])
    assert plan.occurrences == ()


@pytest.mark.parametrize("field", ["version", "claimed", "cancelled", "interval_through"])
def test_checkpoint_rejects_missing_fields(field):
    value = json.loads(EMPTY_CHECKPOINT)
    del value[field]
    with pytest.raises(SerializationError, match="^invalid_trigger_state$"):
        decode_state(json.dumps(value).encode())


@pytest.mark.parametrize("patch", [
    {"extra": "private-marker"},
    {"version": 0}, {"version": 2}, {"version": True}, {"version": 1.0}, {"version": "1"},
    {"claimed": None}, {"claimed": {}}, {"claimed": [True]},
    {"claimed": [""]}, {"claimed": ["x" * 257]}, {"claimed": ["private-marker"] * 2},
    {"cancelled": {}}, {"cancelled": ["private-marker"]}, {"cancelled": [["s"]]},
    {"cancelled": [["s", "t", "extra"]]}, {"cancelled": [[True, "t"]]},
    {"cancelled": [["s", ""]]}, {"cancelled": [["s", "t"]] * 2},
    {"interval_through": {}}, {"interval_through": ["private-marker"]},
    {"interval_through": [["s", "t"]]}, {"interval_through": [["s", "t", 0, "extra"]]},
    {"interval_through": [["s", "t", True]]}, {"interval_through": [["s", "t", -1]]},
    {"interval_through": [["s", "t", 1.0]]}, {"interval_through": [["s", "t", "0"]]},
    {"interval_through": [["", "t", 0]]},
    {"interval_through": [["s", "t", 1], ["s", "t", 2]]},
])
def test_invalid_checkpoint_is_visible_sanitized_and_leaves_caller_state_unchanged(patch):
    original = decode_state(MIXED_CHECKPOINT)
    current = original
    value = {**json.loads(EMPTY_CHECKPOINT), **patch}
    with pytest.raises(SerializationError) as error:
        current = decode_state(json.dumps(value).encode())
    assert error.value.code in {"invalid_trigger_state", "unsupported_trigger_state_version"}
    assert str(error.value) == error.value.code
    assert "private-marker" not in str(error.value)
    assert current is original
    assert encode_state(current) == MIXED_CHECKPOINT


@pytest.mark.parametrize(("wire", "code"), [
    (b'[]', "invalid_trigger_state"), (b'null', "invalid_trigger_state"),
    (b'{', "invalid_json"), (EMPTY_CHECKPOINT + b' null', "invalid_json"),
    (b'\xff', "invalid_utf8"),
    (EMPTY_CHECKPOINT.replace(b'"claimed":[]', b'"claimed":["\\ud800"]'), "invalid_unicode"),
    (EMPTY_CHECKPOINT.replace(b'"cancelled":[]', b'"cancelled":[["\\udfff","run"]]'), "invalid_unicode"),
    (EMPTY_CHECKPOINT.replace(b'"version":1', b'"version":1,"ver\\u0073ion":1'), "duplicate_key"),
    (EMPTY_CHECKPOINT.replace(b'"claimed":[]', b'"claimed":["a","\\u0061"]'), "invalid_trigger_state"),
    (EMPTY_CHECKPOINT.replace(b'"version":1', b'"version":NaN'), "non_finite_number"),
    ("{}", "unsupported_type"), (bytearray(EMPTY_CHECKPOINT), "unsupported_type"),
])
def test_checkpoint_rejects_invalid_wire(wire, code):
    with pytest.raises(SerializationError) as error:
        decode_state(wire)
    assert str(error.value) == error.value.code == code


@pytest.mark.parametrize(("wire", "code"), [
    (EMPTY_CHECKPOINT + b' ' * 1_048_576, "byte_limit"),
    (b'[[[[]]]]', "depth_limit"),
    (b'[' + b'null,' * 70_000 + b'null]', "value_limit"),
], ids=["byte-budget", "depth-budget", "value-budget"])
def test_checkpoint_decode_enforces_serialization_budgets(wire, code):
    with pytest.raises(SerializationError) as error:
        decode_state(wire)
    assert str(error.value) == error.value.code == code


def test_checkpoint_encode_refuses_oversize_state_without_evicting_claims():
    state = State(frozenset(f"{i:04d}" + "界" * 252 for i in range(2000)))
    with pytest.raises(SerializationError, match="^byte_limit$"):
        encode_state(state)
    assert len(state.claimed) == 2000
    with pytest.raises(SerializationError, match="^invalid_trigger_state$"):
        encode_state({})


def test_checkpoint_budgets_admit_state_cardinality_limits_and_exact_byte_limit():
    state = State(frozenset(f"{i:05d}" for i in range(65536)),
                  frozenset(("scope", str(i)) for i in range(256)),
                  tuple(("scope", str(i), i) for i in range(256)))
    assert decode_state(encode_state(state)) == state
    assert decode_state(EMPTY_CHECKPOINT + b' ' * (1_048_576 - len(EMPTY_CHECKPOINT))) == State()


@pytest.mark.parametrize(("field", "rows"), [
    ("claimed", [str(i) for i in range(65537)]),
    ("cancelled", [["scope", str(i)] for i in range(257)]),
    ("interval_through", [["scope", str(i), i] for i in range(257)]),
], ids=["claim-capacity", "cancellation-capacity", "progress-capacity"])
def test_checkpoint_reuses_state_capacity_validation(field, rows):
    value = {**json.loads(EMPTY_CHECKPOINT), field: rows}
    with pytest.raises(SerializationError, match="^invalid_trigger_state$"):
        decode_state(json.dumps(value).encode())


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


def run_fresh_python(code, *args):
    result = subprocess.run([sys.executable, "-B", "-c", code, *map(str, args)],
                            capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


@pytest.mark.parametrize(("policy", "expected_slots", "next_slots"), [
    ("all", [2, 3, 4], [2, 3, 4]), ("coalesce", [], [6]), ("skip", [], [6]),
])
def test_explicit_checkpoint_restores_planning_in_fresh_process(tmp_path, policy, expected_slots, next_slots):
    left, right = manual("blocked", scope="left"), manual("blocked", scope="right")
    definitions = [manual("run"), selected_event("on-edit", SELECTOR), left, right]
    requests = [("default", "run", "click-1"), ("left", "blocked", "old"), ("right", "blocked", "old")]
    plan = due(definitions, 50, batch(hint()), State(), manual_requests=requests, max_occurrences=4)
    chosen, state = claim(plan, State())
    assert sorted(item.kind for item in chosen) == ["event", "manual", "manual", "manual"]
    clock = interval("clock", 10, missed=policy)
    plan = due([clock], 50, batch(), state, max_occurrences=3)
    # Leave an actual unclaimed prefix remainder in the 'all' policy.
    ids = [item.id for item in plan.occurrences[:2]]
    _, state = claim(plan, state, occurrence_ids=ids)
    state = state.cancel(left).cancel(right)
    checkpoint = tmp_path / "planner.json"
    checkpoint.write_bytes(encode_state(state))  # Explicit test-host storage.
    observed = run_fresh_python('''
import json
from pathlib import Path
import sys
from plaina.triggers import decode_state, due, interval, manual, selected_event

state = decode_state(Path(sys.argv[1]).read_bytes())
source = {"workspace": "canvas", "object": "source"}
event = {"ref": source, "revision": "r1", "kind": "state", "command_id": "edit-1"}
batch = {"changes": [event, event], "cursor": "cursor-1", "reset": False}
left, right = manual("blocked", scope="left"), manual("blocked", scope="right")
definitions = [manual("run"), selected_event("on-edit", {"refs": [source], "kinds": ["state"]}),
               interval("clock", 10, missed=sys.argv[2]), left, right]
requests = [("default", "run", "click-1"), ("left", "blocked", "old"),
            ("right", "blocked", "old"), ("left", "blocked", "new"), ("right", "blocked", "new")]
backwards = due(definitions, 0, batch, state, manual_requests=requests)
backlog = due([definitions[2]], 50, batch, state, max_occurrences=3)
next_plan = due([definitions[2]], 60, batch, state, max_occurrences=3)
resumed = due([left, right], 50, batch, state.resume(left), manual_requests=requests)
new = due(definitions[:2], 50, {**batch, "changes": [{**event, "revision": "r2"}]}, state,
          manual_requests=[("default", "run", "click-2")])
print(json.dumps({"backwards": len(backwards.occurrences),
                  "slots": [item.interval_slot for item in backlog.occurrences],
                  "skips": list(backlog.skipped_through),
                  "next_slots": [item.interval_slot for item in next_plan.occurrences],
                  "resumed": [[item.scope, item.trigger_id, item.cause] for item in resumed.occurrences],
                  "new": sorted(item.kind for item in new.occurrences),
                  "cancelled": sorted(state.cancelled)}))
''', checkpoint, policy)
    assert observed == {"backwards": 0, "slots": expected_slots, "skips": [], "next_slots": next_slots,
                        "resumed": [["left", "blocked", "new"]], "new": ["event", "manual"],
                        "cancelled": [["left", "blocked"], ["right", "blocked"]]}
    assert checkpoint.read_bytes() == encode_state(state)


def test_real_runtime_hints_plan_without_effects_and_explicit_delivery_replays_once(tmp_path):
    example_path = Path(__file__).resolve().parents[1] / "examples" / "events.py"
    spec = importlib.util.spec_from_file_location("trigger_example", example_path)
    example = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(example)
    sink = tmp_path / "output.txt"
    expected_bytes = ("draft Ω" + os.linesep).encode("utf-8")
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
        execution = runtime.inspect(receipt["refs"]["execution"])
        assert execution["body"]["status"] == "succeeded"
        output_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
        output = runtime.read(output_request)
        assert sink.read_text(encoding="utf-8") == "draft Ω\n"
        assert sink.read_bytes() == expected_bytes
        assert claim(plan, state) == ((), state)
        assert due([trigger], 1, hints, state).occurrences == ()
        checkpoint = tmp_path / "planner.json"
        checkpoint.write_bytes(encode_state(state))
        evidence = {"hints": hints, "source": nodes["text"], "execution": execution,
                    "output_request": output_request, "output": output,
                    "changes": runtime.changes(None, 1000)}
        evidence_path = tmp_path / "expected-evidence.json"
        evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
    del state
    # Only the explicit checkpoint carries planner state into the new process.
    observed = run_fresh_python('''
import json
from pathlib import Path
import sys
from plaina.runtime import open_workspace
from plaina.triggers import decode_state, due, selected_event

workspace = Path(sys.argv[1])
expected = json.loads((workspace / "expected-evidence.json").read_text(encoding="utf-8"))
with open_workspace(workspace) as runtime:
    before = runtime.changes(None, 1000)
    state = decode_state((workspace / "planner.json").read_bytes())
    trigger = selected_event("on-edit", {"refs": [expected["source"]], "kinds": ["state"]})
    plan = due([trigger], 2, expected["hints"], state)
    print(json.dumps({"occurrences": len(plan.occurrences),
        "sink_hex": (workspace / "output.txt").read_bytes().hex(),
        "effect_count": len((workspace / "output.txt").read_bytes().splitlines()),
        "execution": runtime.inspect(expected["execution"]["ref"]),
        "output": runtime.read(expected["output_request"]),
        "before": before, "after": runtime.changes(None, 1000)}))
''', tmp_path)
    assert observed == {"occurrences": 0, "sink_hex": expected_bytes.hex(), "effect_count": 1,
                        "execution": execution, "output": output,
                        "before": evidence["changes"], "after": evidence["changes"]}
    # Preserve the independent explicit command replay oracle after restoration.
    with open_workspace(tmp_path) as runtime:
        restored = decode_state(checkpoint.read_bytes())
        before = runtime.changes(None, 1000)
        assert due([trigger], 2, hints, restored).occurrences == ()
        assert runtime.invoke(command) == receipt
        assert sink.read_bytes() == expected_bytes
        assert runtime.inspect(receipt["refs"]["execution"]) == execution
        assert runtime.read(output_request) == output
        assert runtime.changes(None, 1000) == before


# Independently authored identity JSON and retained SHA256 expectations. These
# fixtures do not call due or derive scheduled times from planner output.
PLAN_IDENTITIES = [
    (b'{"cause":"slot:0@1/3","kind":"interval","scope":"s","trigger":"a-clock"}',
     "bfd1a9062cc44628e6b5920910a7ff070fb02e5646a765efabb5b74dee366ed1"),
    (b'{"cause":"slot:1@5/6","kind":"interval","scope":"s","trigger":"a-clock"}',
     "f9645f4ac0d13815b0d23eca0b1a4fddc51e5026dafe9b0467fc1ffa0695f2ac"),
    (b'{"cause":"slot:2@4/3","kind":"interval","scope":"s","trigger":"a-clock"}',
     "8ce98345c0aa320e9be4f54328ad6a0f9bba2b0d1afb4714e7ab34c41c05cf9f"),
    (b'{"cause":"z","kind":"manual","scope":"s","trigger":"b-manual"}',
     "47aca292059e2f673867e619183b14c76a29bb798a438a8e90455009b9991061"),
    (b'{"cause":"a","kind":"manual","scope":"s","trigger":"b-manual"}',
     "40e523b91ff05af54369083b87848b38af422a99dfc864afe7221e48da61bab8"),
]


def expected_proposal(index, *, scheduled_at=None, interval_slot=None):
    fixture, identity = PLAN_IDENTITIES[index]
    assert hashlib.sha256(fixture).hexdigest() == identity
    fields = json.loads(fixture)
    return {"id": identity, "scope": fields["scope"], "trigger_id": fields["trigger"],
            "kind": fields["kind"], "cause": fields["cause"],
            "scheduled_at": scheduled_at, "interval_slot": interval_slot, "event": None}


RATIONAL_PROPOSALS = [
    expected_proposal(0, scheduled_at={"numerator": 1, "denominator": 3}, interval_slot=0),
    expected_proposal(1, scheduled_at={"numerator": 5, "denominator": 6}, interval_slot=1),
    expected_proposal(2, scheduled_at={"numerator": 4, "denominator": 3}, interval_slot=2),
]
MANUAL_PROPOSALS = [expected_proposal(4), expected_proposal(3)]


def plan_request():
    return {"triggers": [
        {"kind": "manual", "id": "b-manual", "scope": "s"},
        {"kind": "interval", "id": "a-clock", "scope": "s", "every": {
            "numerator": 2, "denominator": 4}, "start": {"numerator": 2, "denominator": 6},
         "missed": "all"}],
        "now": {"numerator": 4, "denominator": 3}, "event_batch": batch(),
        "state": json.loads(EMPTY_CHECKPOINT),
        "manual_requests": [["s", "b-manual", "z"], ["s", "b-manual", "a"],
                            ["s", "b-manual", "z"]], "max_occurrences": 1024}


def planner_command(runtime, identity, operation, args):
    receipt = runtime.invoke({"id": identity, "op": operation, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    return receipt["refs"]


def workspace_rows(path):
    # Independent SQLite connections observe all rows, not runtime-reported
    # cursors/counts. Explicit publication/submission is accounted separately.
    with closing(sqlite3.connect(path / ".plaina" / "workspace.sqlite3")) as connection:
        tables = connection.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: connection.execute('SELECT * FROM "' + name + '" ORDER BY rowid').fetchall()
                for (name,) in tables}


def publish_code(runtime, root, name, source, entrypoint):
    file = planner_command(runtime, name + "-file", "file.create", {
        "owner": root, "relative_path": name + ".py", "content": source.decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["file"]
    capture = planner_command(runtime, name + "-capture", "source.capture", {"file": file})["capture"]
    return {"source": capture, "sha256": hashlib.sha256(source).hexdigest(),
            "entrypoint": entrypoint, "artifact_sha256": runtime.describe()["artifact_sha256"]}


def publish_definition(runtime, name, body):
    ref = planner_command(runtime, name + "-definition", "definition.put", {"body": body})["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def request_definition(runtime, root, name, envelope):
    # A literal producer changes through ordinary definition adoption, so a
    # revision-checked graph edit replaces the current request without state I/O.
    source = ('def execute(context, inputs):\n    return {"value": ' + repr(envelope) + '}\n').encode()
    request_type = {"type": "object", "required": ["kind", "value"], "additionalProperties": False,
                    "properties": {"kind": {"const": "json"}, "value": {"type": "object"}}}
    body = {"ports": [{"id": "value", "direction": "out", "mode": "value",
                       "cardinality": "one", "type": request_type}], "defaults": {},
            "execution": {"behavior": "pure", "effects": []},
            "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
            "implementation": {"kind": "python", "code": publish_code(runtime, root, name, source, "execute")}}
    return publish_definition(runtime, name, body)


def replace_request(runtime, nodes, name, envelope):
    definition = request_definition(runtime, nodes["root"], name, envelope)
    planner_command(runtime, name + "-adopt", "graph.edit", {
        "composition": nodes["root"],
        "expected_revision": runtime.inspect(nodes["root"])["body"]["graph_revision"],
        "edits": [{"kind": "adopt", "child": "request", "definition": definition}]})


def planner_graph(runtime, sink, request):
    assert runtime.describe()["artifact_sha256"] is not None, "Install the candidate wheel into a task-owned target"
    root = planner_command(runtime, "planner-page", "composition.create", {"name": "Trigger proposals"})["composition"]
    code = publish_code(runtime, root, "triggers", Path(triggers.__file__).read_bytes(), "ignored")
    original = deepcopy(code)
    body = triggers.trigger_definition(code)
    assert code == original
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
        ("run", "in", "action", "one"), ("request", "in", "value", "one"), ("value", "out", "value", "one")]
    assert body["ports"][0]["type"] == {"type": "null"}
    definitions = {"planner": publish_definition(runtime, "planner", body),
                   "request": request_definition(runtime, root, "request", {"kind": "json", "value": request})}
    library = publish_code(runtime, root, "library", Path(node_library.__file__).read_bytes(), "unused")
    for operation in ("select", "encode_json"):
        definitions[operation] = publish_definition(runtime, operation, node_library.node_definition(library, operation))
    text_code = publish_code(runtime, root, "text", Path(text.__file__).read_bytes(), "plaina.text:text")
    definitions["text"] = publish_definition(runtime, "text", text_definition(text_code))
    sink_source = ("from pathlib import Path\ndef execute(context, inputs):\n"
                   "    path = context.runtime.inspect(context.instance)['body']['settings']['sink']\n"
                   "    with Path(path).open('a', encoding='utf-8') as stream:\n"
                   "        stream.write(inputs['input']['value']['value'] + '\\n')\n"
                   "    return {'value': inputs['input']['value']}\n").encode()
    sink_body = deepcopy(body)
    sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink_body["ports"][1] = {"id": "input", "direction": "in", "mode": "value", "cardinality": "one", "type": {}}
    sink_body["ports"][2]["type"] = {}
    sink_body["implementation"]["code"] = publish_code(runtime, root, "sink", sink_source, "execute")
    definitions["sink"] = publish_definition(runtime, "sink", sink_body)
    edits = [{"kind": "add", "child": {"key": name, "definition": definition, "settings": (
        {"path": {"kind": "json", "value": ["occurrences"]}} if name == "select" else
        {"sink": str(sink)} if name == "sink" else {})}} for name, definition in definitions.items()]
    for source, target, port in [("request", "planner", "request"), ("planner", "select", "input"),
                                  ("select", "encode_json", "input"), ("encode_json", "sink", "input")]:
        edits.append({"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
                     "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
    nodes = planner_command(runtime, "planner-build", "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
    return {**nodes, "root": root, "code": code}


def plan_submission(runtime, nodes, identity):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": nodes["planner"], "port": "run"},
        "expected_definition": runtime.inspect(nodes["planner"])["body"]["definition"]["revision"],
        "inputs": {}, "parent": None}}


def preview_plan(runtime, nodes):
    return runtime.evaluate({"node": nodes["planner"], "port": "value"})


@pytest.mark.parametrize(("scenario", "expected", "skips"), [
    ("all", RATIONAL_PROPOSALS + MANUAL_PROPOSALS, []),
    ("coalesce", RATIONAL_PROPOSALS[2:] + MANUAL_PROPOSALS, []),
    ("skip", MANUAL_PROPOSALS, [["s", "a-clock", 2]]),
    ("skip-current", RATIONAL_PROPOSALS[:1] + MANUAL_PROPOSALS, []),
    ("bounded", RATIONAL_PROPOSALS[:1], []),
    ("cancelled", MANUAL_PROPOSALS, []),
    ("checkpoint", RATIONAL_PROPOSALS[1:] + MANUAL_PROPOSALS, []),
    ("empty", [], []),
])
def test_retained_planner_composes_literal_plans_without_execution(tmp_path, scenario, expected, skips):
    request = plan_request()
    if scenario in ("coalesce", "skip", "skip-current"):
        request["triggers"][1]["missed"] = "skip" if scenario == "skip-current" else scenario
    if scenario == "skip-current":
        request["now"] = {"numerator": 1, "denominator": 3}
    if scenario == "bounded":
        request["max_occurrences"] = 1
    if scenario == "cancelled":
        request["state"]["cancelled"] = [["s", "a-clock"]]
    if scenario == "checkpoint":
        request["state"]["interval_through"] = [["s", "a-clock", 0]]
    if scenario == "empty":
        request["triggers"] = []
    original = deepcopy(request)
    sink = tmp_path / "sink.txt"
    sink.write_bytes(b"unchanged\n")
    with open_workspace(tmp_path) as runtime:
        nodes = planner_graph(runtime, sink, request)
        before = workspace_rows(tmp_path)
        assert before["executions"] == []
        for _ in range(2):
            observation = preview_plan(runtime, nodes)
            validate_record("Observation", observation)
            assert observation["value"] == {"kind": "json", "value": {
                "occurrences": expected, "skipped_through": skips}}
            encoded = runtime.evaluate({"node": nodes["encode_json"], "port": "value"})
            assert json.loads(encoded["value"]["value"]) == expected
        assert runtime.evaluate({"node": nodes["sink"], "port": "value"})["error"]["code"] == "activation_required"
        assert workspace_rows(tmp_path) == before
        assert sink.read_bytes() == b"unchanged\n"
    assert request == original


def test_retained_planner_captures_real_hints_and_preserves_old_execution_after_edit_and_reopen(tmp_path):
    request = plan_request()
    original = deepcopy(request)
    sink = tmp_path / "sink.txt"
    sink.write_bytes(b"unchanged\n")
    with open_workspace(tmp_path) as runtime:
        nodes = planner_graph(runtime, sink, request)
        cursor = runtime.inspect(nodes["text"])["cursor"]
        state_revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        planner_command(runtime, "real-edit", "state.compare_set", {"instance": nodes["text"],
            "expected_revision": state_revision, "value": {"text": "changed"}})
        hint_rows = runtime.changes(cursor, 64)
        revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        event = {"ref": nodes["text"], "revision": revision, "kind": "state", "command_id": "real-edit"}
        assert hint_rows["changes"] == [event]
        request["triggers"].append({"kind": "event", "id": "c-event", "scope": "s",
                                   "selector": {"refs": [nodes["text"]], "kinds": ["state"]}})
        request["event_batch"] = {**hint_rows, "changes": [event, deepcopy(event)]}
        replace_request(runtime, nodes, "with-events", {"kind": "json", "value": request})
        # The fixture names a real supplied state-change hint. No expected plan
        # comes from due, and exact event bytes/identity remain independently checked.
        identity_fixture = {"cause": "selected event", "kind": "event", "scope": "s",
                            "trigger": "c-event", "event": event}
        event_id = hashlib.sha256(json.dumps(identity_fixture, sort_keys=True,
            ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        event_proposal = {"id": event_id, "scope": "s", "trigger_id": "c-event", "kind": "event",
                          "cause": "selected event", "scheduled_at": None, "interval_slot": None, "event": event}
        expected = {"occurrences": RATIONAL_PROPOSALS + MANUAL_PROPOSALS + [event_proposal], "skipped_through": []}
        before = workspace_rows(tmp_path)
        assert preview_plan(runtime, nodes)["value"]["value"] == expected
        assert preview_plan(runtime, nodes)["value"]["value"] == expected
        assert workspace_rows(tmp_path) == before
        command = plan_submission(runtime, nodes, "capture-plan")
        receipt = runtime.invoke(command)
        assert receipt["disposition"] == "accepted", receipt
        execution_ref = receipt["refs"]["execution"]
        saved = runtime.inspect(execution_ref)
        assert saved["body"]["status"] == "succeeded", saved
        assert saved["body"]["inputs"]["request"]["value"] == {"kind": "json", "value": request}
        sources = saved["body"]["inputs"]["request"]["sources"]
        assert any(item["kind"] == "definition" for item in sources)
        closure = runtime.inspect(saved["body"]["closure"])["body"]
        assert any(node["definition"].get("implementation", {}).get("code") == {
                       **nodes["code"], "entrypoint": "execute_plan"}
                   for node in closure["nodes"].values())
        read = {"kind": "execution_output", "execution": execution_ref, "port": "value"}
        output = runtime.read(read)
        assert output["value"] == {"kind": "json", "value": expected}
        rows = workspace_rows(tmp_path)
        assert len(rows["executions"]) == 1  # Explicit proposal capture, no delivery.
        code_row = next(row for row in rows["code"] if row[0] == nodes["code"]["sha256"])
        assert code_row[2] == Path(triggers.__file__).read_bytes()
        retained_request = deepcopy(request)
        # Host-side claim is deliberate. Only the explicitly supplied checkpoint
        # affects a later node observation; the node never adopts it itself.
        caller_plan = due([interval("a-clock", Fraction(1, 2), start=Fraction(1, 3), missed="all", scope="s"),
                           manual("b-manual", scope="s"), selected_event("c-event", request["triggers"][2]["selector"], scope="s")],
                          Fraction(4, 3), request["event_batch"], State(), manual_requests=request["manual_requests"])
        _, checkpoint = claim(caller_plan, State())
        request["state"] = json.loads(encode_state(checkpoint.cancel(manual("b-manual", scope="s"))))
        request["manual_requests"].append(["s", "b-manual", "new-cancelled-request"])
        replace_request(runtime, nodes, "claimed", {"kind": "json", "value": request})
        before = workspace_rows(tmp_path)
        assert preview_plan(runtime, nodes)["value"]["value"] == {"occurrences": [], "skipped_through": []}
        assert workspace_rows(tmp_path) == before
        second = runtime.invoke(plan_submission(runtime, nodes, "capture-empty"))
        second_ref = second["refs"]["execution"]
        assert runtime.read({**read, "execution": second_ref})["value"]["value"] == {"occurrences": [], "skipped_through": []}
        assert runtime.inspect(second_ref)["body"]["inputs"]["request"]["value"]["value"] == request
        assert saved["body"]["inputs"]["request"]["value"]["value"] == retained_request
        assert runtime.inspect(execution_ref)["body"] == saved["body"]
        assert runtime.inspect(execution_ref)["revision"] == saved["revision"]
        assert runtime.read(read) == output
        assert len(workspace_rows(tmp_path)["executions"]) == 2
        # Reset batches remove only selected-event proposals, with no state adoption.
        reset_request = deepcopy(retained_request)
        reset_request["event_batch"]["reset"] = True
        replace_request(runtime, nodes, "reset", {"kind": "json", "value": reset_request})
        assert preview_plan(runtime, nodes)["value"]["value"] == {
            "occurrences": RATIONAL_PROPOSALS + MANUAL_PROPOSALS, "skipped_through": []}
        assert sink.read_bytes() == b"unchanged\n"
    with open_workspace(tmp_path) as runtime:
        before = workspace_rows(tmp_path)
        assert runtime.read(read) == output
        assert runtime.inspect(execution_ref)["body"] == saved["body"]
        assert runtime.inspect(execution_ref)["revision"] == saved["revision"]
        assert runtime.invoke(command) == receipt
        assert preview_plan(runtime, nodes)["value"]["value"] == {
            "occurrences": RATIONAL_PROPOSALS + MANUAL_PROPOSALS, "skipped_through": []}
        assert workspace_rows(tmp_path) == before
        assert len(before["executions"]) == 2
        assert sink.read_bytes() == b"unchanged\n"
    assert original == plan_request()


def invalid_plan_envelopes():
    good = plan_request()
    for envelope in ({"kind": "text", "value": "private-payload"}, {"kind": "json"},
                     {"kind": "json", "value": good, "extra": "private-payload"},
                     {"kind": "json", "value": []}):
        yield "envelope", envelope
    for key in good:
        request = deepcopy(good)
        del request[key]
        yield "missing-" + key, {"kind": "json", "value": request}
    patches = [
        {"extra": "private-payload"}, {"triggers": {}},
        {"triggers": [{"kind": "unknown", "id": "m", "scope": "s"}]},
        {"triggers": [{"id": "m", "scope": "s"}]},
        {"triggers": [{"kind": "manual", "id": "m", "scope": "s", "extra": 1}]},
        {"triggers": [good["triggers"][0], good["triggers"][0]]},
        {"triggers": [{"kind": "event", "id": "e", "scope": "s", "selector": {"refs": [], "kinds": ["state"]}}]},
        {"triggers": [{**good["triggers"][1], "every": 0}]},
        {"triggers": [{**good["triggers"][1], "every": 0.5}]},
        {"triggers": [{**good["triggers"][1], "start": -1}]},
        {"triggers": [{**good["triggers"][1], "missed": "unknown"}]},
        {"event_batch": {**batch(), "extra": "private-payload"}},
        {"event_batch": batch({"kind": "state", "private-payload": True})},
        {"event_batch": batch(*[hint()] * 65)},
        {"state": None}, {"state": {}},
        {"state": {**good["state"], "version": 2}},
        {"state": {**good["state"], "claimed": ["private-payload", "private-payload"]}},
        {"state": {**good["state"], "interval_through": [["s", "i", True]]}},
        {"state": {**good["state"], "interval_through": [["s", "i", 0], ["s", "i", 1]]}},
        {"manual_requests": {}}, {"manual_requests": [["s", "m"]]},
        {"manual_requests": [["s", "m", ""]]}, {"manual_requests": [["s", "m", True]]},
        {"manual_requests": [["s", "m", "r"]] * 1025},
        {"triggers": [{"kind": "manual", "id": str(i), "scope": "s"} for i in range(257)]},
        {"max_occurrences": 0}, {"max_occurrences": True}, {"max_occurrences": 1025},
    ]
    for value in [True, 1.25, -1, {"numerator": 1, "denominator": 0},
                  {"numerator": 1, "denominator": True}, {"numerator": True, "denominator": 2},
                  {"numerator": 1, "denominator": -2}, {"numerator": -1, "denominator": 2},
                  {"numerator": 1.0, "denominator": 2}, {"numerator": 1, "denominator": 2, "extra": 0}]:
        patches.append({"now": value})
    missing_start = deepcopy(good["triggers"][1])
    del missing_start["start"]
    patches.append({"triggers": [missing_start]})
    # One tiny request expands to >1 MiB; no successful truncated plan is allowed.
    patches.append({"triggers": [{"kind": "interval", "id": "界" * 256, "scope": "界" * 256,
                                  "every": 1, "start": 0, "missed": "all"}],
                    "now": 1023, "manual_requests": []})
    for index, patch in enumerate(patches):
        yield "invalid-" + str(index), {"kind": "json", "value": {**deepcopy(good), **patch}}


def test_retained_planner_refusals_preserve_workspace_and_recover_explicitly(tmp_path):
    good = plan_request()
    sink = tmp_path / "sink.txt"
    sink.write_bytes(b"unchanged\n")
    with open_workspace(tmp_path) as runtime:
        nodes = planner_graph(runtime, sink, good)
        for index, (name, envelope) in enumerate(invalid_plan_envelopes()):
            original = deepcopy(envelope)
            replace_request(runtime, nodes, "bad-" + str(index), envelope)
            before = workspace_rows(tmp_path)
            for _ in range(2):
                failure = preview_plan(runtime, nodes)
                validate_record("Failure", failure)
                assert set(failure) == {"error"}, (name, failure)
                assert failure["error"]["code"] in {"invalid_command", "invalid_result", "invalid_selection", "size_limit"}, (name, failure)
                assert "private-payload" not in json.dumps(failure), name
                assert workspace_rows(tmp_path) == before, name
            command = plan_submission(runtime, nodes, "refused-" + str(index))
            receipt = runtime.invoke(command)
            validate_record("Receipt", receipt)
            after = workspace_rows(tmp_path)
            if receipt["disposition"] == "accepted":
                # A failed explicit occurrence legitimately persists its inputs
                # and failure, but has no successful output and no delivery.
                execution = runtime.inspect(receipt["refs"]["execution"])["body"]
                assert execution["status"] == "failed", (name, execution)
                assert execution["outputs"] is None
                assert execution["error"]["code"] in {"invalid_selection", "size_limit"}
                assert "private-payload" not in json.dumps(execution["error"])
                assert len(after["executions"]) == len(before["executions"]) + 1
                read = runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})
                assert read["error"]["code"] == "execution_unsuccessful"
            else:
                assert len(after["executions"]) == len(before["executions"])
            assert runtime.invoke(command) == receipt
            assert workspace_rows(tmp_path) == after
            assert envelope == original
            assert sink.read_bytes() == b"unchanged\n"
        replace_request(runtime, nodes, "corrected", {"kind": "json", "value": good})
        before = workspace_rows(tmp_path)
        assert preview_plan(runtime, nodes)["value"]["value"] == {
            "occurrences": RATIONAL_PROPOSALS + MANUAL_PROPOSALS, "skipped_through": []}
        assert workspace_rows(tmp_path) == before
        receipt = runtime.invoke(plan_submission(runtime, nodes, "recovered"))
        assert receipt["disposition"] == "accepted"
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert len(workspace_rows(tmp_path)["executions"]) == len(before["executions"]) + 1
        assert sink.read_bytes() == b"unchanged\n"


@pytest.mark.parametrize("observation", [None, {}, {"value": {"kind": "json", "value": {}}, "sources": [], "extra": 1},
    {"value": {"kind": "json", "value": {}}, "sources": "private-payload"}])
def test_plan_entrypoint_refuses_malformed_observations(observation):
    original = deepcopy(observation)
    with pytest.raises(ApiError) as error:
        triggers.execute_plan(None, {"request": observation})
    assert error.value.error["code"] == "invalid_selection"
    assert "private-payload" not in json.dumps(error.value.error)
    assert observation == original
