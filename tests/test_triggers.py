"""Deterministic trigger planning against caller-owned time, hints and state."""

from fractions import Fraction
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from plaina.triggers import State, claim, decode_state, due, encode_state, interval, manual, selected_event
from plaina.runtime import open_workspace
from plaina.serialization import SerializationError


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
