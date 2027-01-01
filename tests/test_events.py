"""Independent invoke counts plus real installed-runtime and process witnesses."""

from collections import Counter
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from plaina.api import ApiError, DispatchRefused, detached, encode, validate_record, validate_schema
from plaina import events
from plaina.runtime import Context, open_workspace


OWNER = {"workspace": "w", "object": "trigger"}
SOURCE = {"workspace": "w", "object": "text"}
TARGET = {"workspace": "w", "object": "output"}
SELECTOR = {"refs": [SOURCE], "kinds": ["state", "instance"]}
EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "events.py"


def hint(revision="s2", ref=SOURCE, kind="state"):
    return {"ref": detached(ref), "revision": revision, "kind": kind, "command_id": "edit"}


def batch(*hints, reset=False):
    return {"changes": list(hints), "cursor": "w:10", "reset": reset}


def authorized(identity="send-1"):
    return {"source": detached(SOURCE), "command": {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": detached(TARGET), "port": "run"}, "expected_definition": "d1",
        "inputs": {}, "parent": None}}}


class World:
    """Independent external world: effects deliberately have NO idempotency."""

    def __init__(self):
        self.state = events.initial_state()
        self.state_revision = 0
        self.response = batch(hint())
        self.source_revision = "s2"
        self.target_definition = "d1"
        self.calls = []
        self.inspections = Counter()
        self.effect = None
        self.on_changes = None
        self.conflict_on_save = None

    def inspect(self, ref):
        self.inspections[ref["object"]] += 1
        if ref == OWNER:
            body = {"state": detached(self.state), "state_revision": str(self.state_revision)}
        elif ref == SOURCE:
            body = {"state_revision": self.source_revision}
        else:
            body = {"definition": {"revision": self.target_definition}}
        return {"ref": detached(ref), "revision": "object-1", "body": body, "cursor": "w:10"}

    def describe(self):
        return {"interface_sha256": events.INTERFACE_SHA256,
                "operations": ["state.compare_set", "execution.submit"]}

    def changes(self, cursor, limit):
        if self.on_changes:
            self.on_changes(cursor, limit)
        return detached(self.response)

    def invoke(self, command):
        self.calls.append(detached(command))
        receipt = {"command_id": command["id"], "disposition": "accepted", "refs": {}, "cursor": "w:10", "error": None}
        if command["op"] == "state.compare_set":
            if (self.conflict_on_save == self.state_revision
                    or command["args"]["expected_revision"] != str(self.state_revision)):
                return {**receipt, "disposition": "rejected", "error": {
                    "code": "conflict", "message": "State changed", "refs": [OWNER], "evidence": []}}
            self.state = detached(command["args"]["value"])
            self.state_revision += 1
        elif self.effect:
            self.effect(command)
        return receipt

    @property
    def submissions(self):
        return [command for command in self.calls if command["op"] == "execution.submit"]


def assert_public_failure(error, code):
    failure = {"error": error.value.error}
    assert validate_record("Failure", failure) == failure
    assert failure["error"]["code"] == code


def run(world, identity="send-1", **kwargs):
    return events.tick(world, OWNER, SELECTOR, [authorized(identity)], **kwargs)


INCONSISTENT_RECORDS = [
    "pending-receipt", "accepted-null", "accepted-empty", "accepted-malformed",
    "rejected-null", "rejected-empty", "rejected-malformed", "wrong-command",
    "wrong-disposition", "accepted-error", "accepted-invalid-ref",
    "rejected-null-error", "rejected-nonempty-refs", "rejected-invalid-error",
    "extra-receipt-field", "empty-identity",
]
LEDGER_ERROR = {"code": "invalid_state",
    "message": "Trigger command ledger is inconsistent; inspect and correct the owner state",
    "refs": [], "evidence": []}


def contradictory_record(case, identity, receipt, fingerprint):
    """Caller-authored contradictions; no production validator builds the oracle."""
    receipt = detached(receipt)
    rejection = {"code": "conflict", "message": "private receipt payload", "refs": [], "evidence": []}
    rejected = {**receipt, "disposition": "rejected", "refs": {}, "error": rejection}
    status = "accepted"
    if case == "pending-receipt":
        status = "pending"
    elif case in ("accepted-null", "rejected-null"):
        receipt = None
    elif case in ("accepted-empty", "rejected-empty"):
        receipt = {}
    elif case in ("accepted-malformed", "rejected-malformed"):
        del receipt["cursor"]
    elif case == "wrong-command":
        receipt["command_id"] = "private-other-command"
    elif case == "wrong-disposition":
        receipt = rejected
    elif case == "accepted-error":
        receipt["error"] = rejection
    elif case == "accepted-invalid-ref":
        receipt["refs"] = {"execution": {"workspace": "private-ref"}}
    elif case == "rejected-null-error":
        receipt = {**rejected, "error": None}
    elif case == "rejected-nonempty-refs":
        receipt = {**rejected, "refs": {"execution": TARGET}}
    elif case == "rejected-invalid-error":
        receipt = {**rejected, "error": {**rejection, "evidence": "private-invalid-evidence"}}
    elif case == "extra-receipt-field":
        receipt["private-extra-field"] = "private payload"
    elif case == "empty-identity":
        identity = ""
    else:
        raise AssertionError(case)
    if case.startswith("rejected-"):
        status = "rejected"
    return identity, {"fingerprint": fingerprint, "status": status, "receipt": receipt}


@pytest.mark.parametrize("case", INCONSISTENT_RECORDS)
@pytest.mark.parametrize("selected", [True, False])
def test_inconsistent_stored_receipts_refuse_before_changes_or_any_write(case, selected):
    world = World()
    identity = "send-1" if selected else "private-unselected-later"
    receipt = {"command_id": identity, "disposition": "accepted", "refs": {}, "cursor": "w:1", "error": None}
    key, record = contradictory_record(case, identity, receipt, "a" * 64)
    # A valid first record must not hide an invalid later, unselected record.
    world.state["commands"] = {"first-valid": {"fingerprint": "b" * 64, "status": "pending", "receipt": None},
                                key: record}
    world.on_changes = lambda *_: pytest.fail("Invalid ledger reached changes retrieval")
    inputs = [detached(OWNER), detached(SELECTOR), [authorized()]]
    before = detached([world.state, *inputs])
    with pytest.raises(ApiError) as error:
        events.tick(world, *inputs)
    assert_public_failure(error, "invalid_state")
    assert error.value.error == LEDGER_ERROR
    assert [world.state, *inputs] == before
    assert world.state_revision == 0
    assert world.calls == []  # Neither CAS nor submission.
    assert world.inspections == {"trigger": 1}


@pytest.mark.parametrize("case", INCONSISTENT_RECORDS)
def test_inconsistent_ledger_cannot_be_published(case):
    world = World()
    snapshot = world.inspect(OWNER)
    state = events.initial_state()
    receipt = {"command_id": "private-id", "disposition": "accepted", "refs": {}, "cursor": "w:1", "error": None}
    key, record = contradictory_record(case, "private-id", receipt, "a" * 64)
    state["commands"][key] = record
    before = detached([snapshot, state])
    with pytest.raises(ApiError) as error:
        events._save(world, OWNER, snapshot, state, events._Budget({}, lambda: 0))
    assert error.value.error == LEDGER_ERROR
    assert [snapshot, state] == before
    assert world.state == events.initial_state()
    assert world.calls == []


@pytest.mark.parametrize("status", ["accepted", "rejected", "pending"])
def test_valid_long_unicode_command_id_remains_fenced_and_results_are_detached(status):
    world = World()
    identity = "caller-" + "\u96ea\U0001f642e\u0301" * 300
    command = authorized(identity)["command"]
    receipt = {"command_id": identity, "disposition": status, "refs": {}, "cursor": "w:1", "error": None}
    if status == "pending":
        receipt = None
    elif status == "rejected":
        receipt["error"] = {"code": "conflict", "message": "Refused", "refs": [], "evidence": []}
    world.state["commands"][identity] = {"fingerprint": hashlib.sha256(encode(command)).hexdigest(),
                                         "status": status, "receipt": detached(receipt)}
    result = run(world, identity)
    assert result["commands"] == [{"id": identity, "status": status, "receipt": receipt}]
    before = detached(world.state)
    if receipt is not None:
        result["commands"][0]["receipt"]["refs"]["edited-result"] = detached(TARGET)
        if status == "rejected":
            result["commands"][0]["receipt"]["error"]["refs"].append(detached(TARGET))
    else:
        result["commands"][0]["receipt"] = {}
    assert world.state == before
    assert world.submissions == []


def test_non_unicode_ledger_identity_keeps_strict_codec_refusal():
    world = World()
    world.state["commands"]["\ud800"] = {"fingerprint": "a" * 64, "status": "pending", "receipt": None}
    with pytest.raises(ApiError) as error:
        run(world)
    assert_public_failure(error, "invalid_utf8")
    assert world.calls == []


def test_fresh_invocation_invalid_state_still_has_unknown_dispatch():
    world = World()

    def fail(_):
        raise ApiError("invalid_state", "Target boundary failed")

    world.effect = fail
    with pytest.raises(ApiError) as error:
        run(world)
    assert_public_failure(error, "dispatch_unknown")
    assert world.state["commands"]["send-1"]["status"] == "pending"
    assert len(world.submissions) == 1


@pytest.mark.parametrize("boundary", ["before-reservation", "after-dispatch"])
def test_later_owner_read_validates_unselected_entries_without_overwriting_them(boundary):
    world = World()
    original = world.inspect
    corrupted = []

    def corrupt():
        world.state["commands"]["z-unselected"] = {"fingerprint": "a" * 64,
                                                    "status": "accepted", "receipt": None}
        corrupted.append(detached(world.state))

    def inspect(ref):
        if boundary == "before-reservation" and ref == OWNER and world.inspections["trigger"] == 1:
            corrupt()
        return original(ref)

    world.inspect = inspect
    if boundary == "after-dispatch":
        world.effect = lambda _: corrupt()
    with pytest.raises(ApiError) as error:
        run(world)
    assert error.value.error == LEDGER_ERROR
    assert world.state == corrupted[0]
    assert not isinstance(error.value, DispatchRefused)
    assert len(world.submissions) == (1 if boundary == "after-dispatch" else 0)
    assert len(world.calls) == (3 if boundary == "after-dispatch" else 1)


def test_pure_selection_match_and_raw_projection_do_not_submit_or_mutate():
    world = World()
    original = batch(hint(), hint("s1"), hint(ref=TARGET))
    selected = events.select(original, SELECTOR)
    assert selected == batch(hint(), hint("s1"))
    assert events.match(hint(), SELECTOR) is True
    assert events.match(hint(ref=TARGET), SELECTOR) is False
    assert events.project(hint(), ["ref", "revision"]) == {"ref": SOURCE, "revision": "s2"}
    selected["changes"][0]["ref"]["object"] = "edited-preview"
    assert original["changes"][0]["ref"] == SOURCE
    assert world.calls == []


def test_recovery_hints_and_long_caller_identities_remain_raw():
    recovery = {**hint(), "command_id": None}
    long_id = {**hint(), "command_id": "caller-" + "x" * 1024}
    assert events.select(batch(recovery, long_id), SELECTOR) == batch(recovery, long_id)
    assert events.project(recovery, ["command_id"]) == {"command_id": None}
    for fields in ([], ["unknown"], ["ref", "ref"], "ref"):
        with pytest.raises(ApiError) as error:
            events.project(recovery, fields)
        assert_public_failure(error, "invalid_selection")


def test_incompatible_runtime_refuses_before_any_mutation():
    world = World()
    world.describe = lambda: {"interface_sha256": "wrong", "operations": []}
    with pytest.raises(ApiError) as error:
        run(world)
    assert_public_failure(error, "invalid_version")
    assert world.calls == []


def test_duplicate_reordered_stale_hints_submit_a_fixed_id_once():
    world = World()
    world.response = batch(hint("s1"), hint(), hint(), hint("s1"))
    assert run(world)["commands"][0]["status"] == "accepted"
    world.response["changes"].reverse()
    run(world)
    assert [command["id"] for command in world.submissions] == ["send-1"]
    run(world, "send-2")
    assert [command["id"] for command in world.submissions] == ["send-1", "send-2"]
    changed = authorized()
    changed["command"]["args"]["inputs"] = {"text": {"kind": "text", "value": "different"}}
    with pytest.raises(ApiError, match="identity") as error:
        events.tick(world, OWNER, SELECTOR, [changed])
    assert_public_failure(error, "command_conflict")
    assert len(world.submissions) == 2


def test_reset_reinspects_all_selected_truth_without_historical_replay_or_dropping_known_state():
    world = World()
    run(world)
    world.state["cursor"] = "foreign:999"
    world.source_revision = "s3"
    world.response = batch(hint(), reset=True)
    before = world.inspections["text"]
    result = run(world, "send-2")
    assert result == {"status": "reset", "cursor": "w:10", "commands": []}
    assert world.inspections["text"] == before + 1
    assert world.state["observed"] == [{"ref": SOURCE, "revision": "object-1", "state_revision": "s3"}]
    assert len(world.submissions) == 1
    world.response = batch()
    run(world, "send-2")
    assert world.state["observed"][0]["state_revision"] == "s3"
    assert "send-1" in world.state["commands"]
    assert "send-2" not in world.state["commands"]


def test_stale_hint_does_not_authorize_current_state_or_remove_an_observation():
    world = World()
    world.response = batch(hint("s1"))
    assert run(world)["commands"] == []
    assert world.state["observed"][0]["state_revision"] == "s2"
    assert world.submissions == []


def test_changed_source_at_consequence_boundary_does_not_submit():
    world = World()
    original = world.inspect

    def inspect(ref):
        if ref == SOURCE and world.inspections["text"] == 1:
            world.source_revision = "s3"
        return original(ref)

    world.inspect = inspect
    assert run(world)["commands"] == []
    assert world.submissions == []


def test_lost_acknowledgement_records_pending_and_never_retries():
    world = World()

    def lose_ack(command):
        raise OSError("lost acknowledgement")

    world.effect = lose_ack
    with pytest.raises(ApiError) as error:
        run(world)
    assert_public_failure(error, "dispatch_unknown")
    assert world.state["commands"]["send-1"]["status"] == "pending"
    assert run(world)["commands"][0]["status"] == "pending"
    assert len(world.submissions) == 1


@pytest.mark.parametrize("save", [0, 1, 2])
def test_cas_conflict_never_overwrites_and_post_submission_conflict_is_unknown(save):
    world = World()
    world.conflict_on_save = save
    with pytest.raises(ApiError) as error:
        run(world)
    assert len(world.submissions) == (1 if save == 2 else 0)
    assert_public_failure(error, ("dispatch_unknown" if save == 2 else "conflict"))
    if save == 2:
        assert world.state["commands"]["send-1"]["status"] == "pending"


@pytest.mark.parametrize("selector", [{}, {"refs": [], "kinds": ["state"]},
    {"refs": [SOURCE], "kinds": []}, {"refs": [SOURCE, SOURCE], "kinds": ["state"]},
    {"refs": [OWNER], "kinds": ["state"]}, {"refs": [TARGET, SOURCE], "kinds": ["state"]}])
def test_invalid_or_recursive_selectors_refuse_before_any_mutation(selector):
    world = World()
    with pytest.raises(ApiError) as error:
        events.tick(world, OWNER, selector, [authorized()])
    assert_public_failure(error, "invalid_selection")
    assert world.calls == []


def test_recursive_callback_cannot_start_a_second_tick():
    world = World()
    refused = []

    def nested(command):
        with pytest.raises(ApiError) as error:
            run(world, "nested")
        refused.append(error.value.error["code"])

    world.effect = nested
    run(world)
    assert refused == ["depth_limit"]
    assert len(world.submissions) == 1
    # The guard unwinds after return; an explicit later occurrence remains legal.
    world.effect = None
    run(world, "later")
    assert len(world.submissions) == 2


@pytest.mark.parametrize("bounds", [{"batch": 0}, {"depth": 5}, {"bytes": True}, {"unknown": 1}])
def test_invalid_bounds_refuse_before_any_mutation(bounds):
    world = World()
    with pytest.raises(ApiError) as error:
        run(world, bounds=bounds)
    assert_public_failure(error, "invalid_selection")
    assert world.calls == []


def test_batch_and_command_bounds_apply_before_submissions():
    world = World()
    world.response = batch(hint(), hint())
    with pytest.raises(ApiError) as error:
        run(world, bounds={"batch": 1})
    assert_public_failure(error, "size_limit")
    assert world.calls == []
    with pytest.raises(ApiError):
        events.tick(world, OWNER, SELECTOR, [authorized("one"), authorized("two")], bounds={"commands": 1})
    assert world.calls == []


def test_byte_bound_counts_request_and_boundary_results():
    world = World()
    with pytest.raises(ApiError) as error:
        run(world, bounds={"bytes": 100})
    assert_public_failure(error, "size_limit")
    assert world.calls == []
    world.response["cursor"] = "x" * 2000
    with pytest.raises(ApiError) as error:
        run(world, bounds={"bytes": 1800})
    assert_public_failure(error, "size_limit")
    assert world.calls == []


def test_deadline_after_boundary_return_prevents_any_submission():
    world = World()
    now = [0.0]
    world.on_changes = lambda cursor, limit: now.__setitem__(0, 2.0)
    with pytest.raises(ApiError) as error:
        run(world, bounds={"milliseconds": 1000}, clock=lambda: now[0])
    assert_public_failure(error, "deadline")
    assert world.calls == []


def test_deadline_after_possible_dispatch_fences_the_pending_identity():
    world = World()
    now = [0.0]
    world.effect = lambda command: now.__setitem__(0, 2.0)
    with pytest.raises(ApiError) as error:
        run(world, clock=lambda: now[0])
    assert_public_failure(error, "dispatch_unknown")
    assert world.state["commands"]["send-1"]["status"] == "pending"
    run(world, clock=lambda: now[0])
    assert len(world.submissions) == 1


def test_ledger_capacity_never_evicts_known_commands_to_enable_replay():
    world = World()
    world.state["commands"] = {f"old-{index}": {"fingerprint": "a" * 64, "status": "pending", "receipt": None}
                               for index in range(events.MAX_COMMANDS)}
    with pytest.raises(ApiError) as error:
        run(world)
    assert_public_failure(error, "size_limit")
    assert len(world.state["commands"]) == 128
    assert world.submissions == []


def test_changed_target_and_unselected_command_are_refused():
    world = World()
    world.target_definition = "d2"
    with pytest.raises(ApiError) as error:
        run(world)
    assert_public_failure(error, "conflict")
    invalid = authorized()
    invalid["source"] = TARGET
    with pytest.raises(ApiError):
        events.tick(world, OWNER, SELECTOR, [invalid])
    invalid = authorized()
    invalid["command"] = {"id": "rename", "op": "object.rename", "args": {
        "target": TARGET, "expected_revision": "r1", "name": "hidden mutation"}}
    with pytest.raises(ApiError) as error:
        events.tick(world, OWNER, SELECTOR, [invalid])
    assert_public_failure(error, "unsupported_operation")
    assert world.submissions == []


@pytest.fixture
def example():
    spec = importlib.util.spec_from_file_location("events_example", EXAMPLE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def submit_tick(runtime, example, nodes, identity, output_id):
    request = {"selector": {"refs": [nodes["text"]], "kinds": ["instance", "state"]},
               "authorizations": [example.authorization(runtime, nodes, output_id)],
               "bounds": {"milliseconds": 30000}}
    refs = example.accepted(runtime, identity, "execution.submit", {
        "target": {"node": nodes["tick"], "port": "run"},
        "expected_definition": runtime.inspect(nodes["tick"])["body"]["definition"]["revision"],
        "inputs": {"request": {"kind": "json", "value": request}}, "parent": None})
    terminal = runtime.inspect(refs["execution"])["body"]
    assert terminal["status"] == "succeeded", terminal
    return terminal


def edit_text(runtime, example, nodes, identity, value):
    snapshot = runtime.inspect(nodes["text"])
    example.accepted(runtime, identity, "state.compare_set", {"instance": nodes["text"],
        "expected_revision": snapshot["body"]["state_revision"], "value": {"text": value}})


def test_real_explicit_tick_retains_output_and_reopen_never_replays(tmp_path, example):
    sink = tmp_path / "output.txt"
    with open_workspace(tmp_path) as runtime:
        nodes = example.setup(runtime, sink)
        assert runtime.describe()["artifact_sha256"] is not None
        tick_definition = runtime.inspect(runtime.inspect(nodes["tick"])["body"]["definition"]["ref"])["body"]
        code = tick_definition["implementation"]["code"]
        retained_source = runtime.read({"kind": "capture", "capture": code["source"]})["value"]["value"]
        assert hashlib.sha256(retained_source.encode("utf-8")).hexdigest() == code["sha256"]
        assert code["sha256"] == hashlib.sha256(Path(events.__file__).read_bytes()).hexdigest()
        assert code["artifact_sha256"] == runtime.describe()["artifact_sha256"]
        edit_text(runtime, example, nodes, "draft-1", "alpha Ω")
        assert runtime.evaluate({"node": nodes["text"], "port": "value"})["value"]["value"] == "alpha Ω"
        assert "error" in runtime.evaluate({"node": nodes["tick"], "port": "value"})
        assert not sink.exists()
        first = submit_tick(runtime, example, nodes, "tick-1", "output-1")
        assert sink.read_text(encoding="utf-8") == "alpha Ω\n"
        state = runtime.read({"kind": "state_current", "instance": nodes["tick"]})["value"]["value"]
        receipt = state["commands"]["output-1"]["receipt"]
        saved = runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})
        assert saved["value"] == {"kind": "text", "value": "alpha Ω"}
        edit_text(runtime, example, nodes, "draft-2", "beta")
        # A fresh tick with the same fixed effect id must not resolve/write again.
        submit_tick(runtime, example, nodes, "tick-2", "output-1")
        assert sink.read_text(encoding="utf-8") == "alpha Ω\n"
    with open_workspace(tmp_path) as runtime:
        assert sink.read_text(encoding="utf-8") == "alpha Ω\n"
        assert runtime.evaluate({"node": nodes["text"], "port": "value"})["value"]["value"] == "beta"
        edit_text(runtime, example, nodes, "draft-3", "gamma")
        submit_tick(runtime, example, nodes, "tick-3", "output-2")
        assert sink.read_text(encoding="utf-8") == "alpha Ω\ngamma\n"
        assert first["outputs"]["value"]["value"]["value"]["status"] == "observed"


def add_constants(runtime, example, nodes, outputs, *, project_to_match=False):
    root = runtime.inspect(nodes["text"])["body"]["owner"]
    source = ('def execute(context, inputs):\n'
              '    return context.runtime.inspect(context.instance)["body"]["settings"]["outputs"]\n')
    file = example.accepted(runtime, "constants-file", "file.create", {"owner": root,
        "relative_path": "constants.py", "content": source, "encoding": "utf-8", "immutable": True})["file"]
    capture = example.accepted(runtime, "constants-capture", "source.capture", {"file": file})["capture"]
    json_type = {"type": "object", "required": ["kind", "value"],
                 "properties": {"kind": {"const": "json"}, "value": {}}}
    body = {"ports": [{"id": name, "direction": "out", "mode": "value", "cardinality": "one", "type": json_type}
                      for name in outputs], "defaults": {}, "execution": {"behavior": "pure", "effects": []},
            "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
            "implementation": {"kind": "python", "code": {"source": capture,
                "sha256": hashlib.sha256(source.encode()).hexdigest(), "entrypoint": "execute",
                "artifact_sha256": runtime.describe()["artifact_sha256"]}}}
    ref = example.accepted(runtime, "constants-definition", "definition.put", {"body": body})["definition"]
    edits = [{"kind": "add", "child": {"key": "constants", "definition": {
        "ref": ref, "revision": runtime.inspect(ref)["revision"]}, "settings": {"outputs": {
            name: {"kind": "json", "value": value} for name, value in outputs.items()}}}}]
    for operation, inputs in {"select": ["batch", "selector"], "match": ["event", "selector"],
                              "project": ["event", "fields"], "inspect": ["ref"]}.items():
        for name in inputs:
            source = {"child": "constants", "port": name}
            if project_to_match and operation == "match" and name == "event":
                source = {"child": "project", "port": "value"}
            edits.append({"kind": "connect", "binding": {"source": source,
                "target": {"child": operation, "port": name}, "order": 0, "read": "current"}})
    example.accepted(runtime, "constants-connect", "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})


def test_real_inspector_and_selection_nodes_are_available_without_sending(tmp_path, example):
    sink = tmp_path / "output.txt"
    with open_workspace(tmp_path) as runtime:
        nodes = example.setup(runtime, sink)
        event = {"ref": nodes["text"], "revision": "raw-old-revision", "kind": "state", "command_id": "edit"}
        selector = {"refs": [nodes["text"]], "kinds": ["state"]}
        raw = batch(event)
        add_constants(runtime, example, nodes, {"batch": raw, "event": event,
            "selector": selector, "fields": ["ref", "command_id"], "ref": nodes["text"]})
        expected = {"select": raw, "match": True, "project": {"ref": nodes["text"], "command_id": "edit"}}
        for name, value in expected.items():
            result = runtime.evaluate({"node": nodes[name], "port": "value"})
            assert "error" not in result, result
            assert result["value"] == {"kind": "json", "value": value}
        inspected = runtime.evaluate({"node": nodes["inspect"], "port": "value"})
        assert "error" not in inspected, inspected
        assert inspected["value"]["value"]["body"]["state"] == {"text": "ready"}
        assert not sink.exists()


def test_project_output_connects_to_match_and_evaluates_without_effects(tmp_path, example):
    sink = tmp_path / "output.txt"
    with open_workspace(tmp_path) as runtime:
        nodes = example.setup(runtime, sink)
        event = {"ref": nodes["text"], "revision": "source-revision", "kind": "state", "command_id": None}
        add_constants(runtime, example, nodes, {"batch": batch(event), "event": event,
            "selector": {"refs": [nodes["text"]], "kinds": ["state"]},
            "fields": ["ref", "revision", "kind", "command_id"], "ref": nodes["text"]},
            project_to_match=True)
        before = runtime.changes(None, 1000)
        projected = runtime.evaluate({"node": nodes["project"], "port": "value"})
        matched = runtime.evaluate({"node": nodes["match"], "port": "value"})
        assert projected["value"] == {"kind": "json", "value": event}
        assert matched["value"] == {"kind": "json", "value": True}
        validate_record("Observation", projected)
        validate_record("Observation", matched)
        assert runtime.changes(None, 1000) == before
        assert not sink.exists()


@pytest.mark.parametrize("invalid", ["selector", "event", "fields", "batch", "bytes"])
def test_pure_node_failures_are_public_and_do_not_change_workspace(tmp_path, example, invalid):
    sink = tmp_path / "output.txt"
    with open_workspace(tmp_path) as runtime:
        nodes = example.setup(runtime, sink)
        event = {"ref": nodes["text"], "revision": "source-revision", "kind": "state", "command_id": None}
        values = {"batch": batch(event), "event": event,
            "selector": {"refs": [nodes["text"]], "kinds": ["state"]},
            "fields": ["revision"], "ref": nodes["text"]}
        operations = ["select", "match", "project"]
        if invalid == "selector":
            values["selector"] = {"refs": [], "kinds": ["state"]}
            values["fields"] = []
        elif invalid == "event":
            del event["command_id"]
        elif invalid == "fields":
            values["fields"] = ["revision", "revision"]
            operations = ["project"]
        elif invalid == "batch":
            values["batch"]["reset"] = "false"
            operations = ["select"]
        else:
            values["batch"]["changes"][0]["command_id"] = "x" * 262144
            operations = ["select"]
        add_constants(runtime, example, nodes, values)
        before = runtime.changes(None, 1000)
        for operation in operations:
            failure = runtime.evaluate({"node": nodes[operation], "port": "value"})
            assert validate_record("Failure", failure) == failure
            assert failure["error"]["code"] == ("size_limit" if invalid == "bytes" else "invalid_selection")
            assert failure["error"]["message"]
        assert runtime.changes(None, 1000) == before
        assert not sink.exists()


@pytest.mark.parametrize("tick_request", [{}, {"selector": {}, "authorizations": []},
    {"selector": SELECTOR, "authorizations": [], "bounds": {"bytes": 0}},
    {"selector": SELECTOR, "authorizations": [], "bounds": {"bytes": 1}}])
def test_tick_execution_errors_validate_against_public_schema(tmp_path, example, tick_request):
    sink = tmp_path / "output.txt"
    with open_workspace(tmp_path) as runtime:
        nodes = example.setup(runtime, sink)
        before = runtime.read({"kind": "state_current", "instance": nodes["tick"]})
        refs = example.accepted(runtime, "negative-tick", "execution.submit", {
            "target": {"node": nodes["tick"], "port": "run"},
            "expected_definition": runtime.inspect(nodes["tick"])["body"]["definition"]["revision"],
            "inputs": {"request": {"kind": "json", "value": tick_request}}, "parent": None})
        terminal = runtime.inspect(refs["execution"])["body"]
        assert validate_record("Execution", terminal) == terminal
        # The explicit runtime conservatively normalizes post-dispatch errors.
        assert terminal["status"] == "interrupted"
        assert terminal["error"]["code"] == "dispatch_unknown"
        assert runtime.read({"kind": "state_current", "instance": nodes["tick"]}) == before
        assert not sink.exists()


@pytest.mark.parametrize("disposition", ["accepted", "rejected"])
def test_injected_mismatched_receipt_leaves_durable_pending_without_replay(tmp_path, example, disposition):
    sink = tmp_path / "output.txt"
    with open_workspace(tmp_path) as runtime:
        nodes = example.setup(runtime, sink)
        edit_text(runtime, example, nodes, "stale-receipt-draft", "one effect")
        command = example.authorization(runtime, nodes, "send-A")
        original = runtime.invoke
        effects = []

        def stale_receipt(submitted):
            receipt = original(submitted)
            if submitted["id"] == "send-A":
                effects.append(submitted["id"])
                # Inject a stale boundary response after the real sink write.
                receipt = {**receipt, "command_id": "some-other-command", "disposition": disposition,
                    "refs": receipt["refs"] if disposition == "accepted" else {},
                    "error": None if disposition == "accepted" else {
                        "code": "conflict", "message": "Other command refused", "refs": [], "evidence": []}}
                validate_record("Receipt", receipt)
            return receipt

        runtime.invoke = stale_receipt
        refs = example.accepted(runtime, "tick-stale-receipt", "execution.submit", {
            "target": {"node": nodes["tick"], "port": "run"},
            "expected_definition": runtime.inspect(nodes["tick"])["body"]["definition"]["revision"],
            "inputs": {"request": {"kind": "json", "value": {
                "selector": {"refs": [nodes["text"]], "kinds": ["state"]},
                "authorizations": [command], "bounds": {"milliseconds": 30000}}}}, "parent": None})
        terminal = runtime.inspect(refs["execution"])["body"]
        validate_record("Execution", terminal)
        assert terminal["error"] is not None, terminal
        assert terminal["error"]["code"] == "dispatch_unknown"
        assert terminal["error"]["refs"] == [refs["execution"]]
        pending = {"fingerprint": hashlib.sha256(encode(command["command"])).hexdigest(),
                   "status": "pending", "receipt": None}
        state = runtime.read({"kind": "state_current", "instance": nodes["tick"]})["value"]["value"]
        assert state["commands"]["send-A"] == pending
        assert effects == ["send-A"]
        assert sink.read_text(encoding="utf-8") == "one effect\n"
    with open_workspace(tmp_path) as runtime:
        state = runtime.read({"kind": "state_current", "instance": nodes["tick"]})["value"]["value"]
        assert state["commands"]["send-A"] == pending
        edit_text(runtime, example, nodes, "after-stale-receipt", "another draft")
        result = events.tick(runtime, nodes["tick"], {"refs": [nodes["text"]], "kinds": ["state"]},
                             [command], bounds={"milliseconds": 30000})
        assert result["commands"] == [{"id": "send-A", "status": "pending", "receipt": None}]
        assert sink.read_text(encoding="utf-8") == "one effect\n"


def test_real_sink_failure_acknowledges_submission_without_claiming_success_or_replay(tmp_path, example):
    sink = tmp_path / "unwritable-sink"
    sink.mkdir()
    with open_workspace(tmp_path) as runtime:
        nodes = example.setup(runtime, sink)
        submit_tick(runtime, example, nodes, "tick-sink-failure", "failed-output")
        state = runtime.read({"kind": "state_current", "instance": nodes["tick"]})["value"]["value"]
        record = state["commands"]["failed-output"]
        assert record["status"] == "accepted"
        validate_record("Receipt", record["receipt"])
        execution = runtime.inspect(record["receipt"]["refs"]["execution"])["body"]
        validate_record("Execution", execution)
        assert execution["status"] == "interrupted"
        assert execution["dispatch"] == "unknown"
        assert execution["error"]["code"] == "dispatch_unknown"
        assert execution["outputs"] is None
        assert list(sink.iterdir()) == []
    with open_workspace(tmp_path) as runtime:
        edit_text(runtime, example, nodes, "edit-after-sink-failure", "new draft")
        before = runtime.changes(None, 1000)
        result = events.tick(runtime, nodes["tick"], {"refs": [nodes["text"]], "kinds": ["state"]},
            [example.authorization(runtime, nodes, "failed-output")], bounds={"milliseconds": 30000})
        assert result["commands"] == [{"id": "failed-output", "status": "accepted", "receipt": record["receipt"]}]
        after = runtime.changes(None, 1000)
        assert {encode(h["ref"]) for h in before["changes"] if h["kind"] == "execution"} == {
            encode(h["ref"]) for h in after["changes"] if h["kind"] == "execution"}
        assert list(sink.iterdir()) == []


def test_invalid_cell_declaration_and_tick_request_have_public_failures():
    world = World()
    del world.state["commands"]
    with pytest.raises(ApiError) as error:
        run(world)
    assert_public_failure(error, "invalid_state")
    assert world.calls == []
    with pytest.raises(ApiError) as error:
        events.event_definition({}, "unknown")
    assert_public_failure(error, "invalid_declaration")
    with pytest.raises(ApiError) as error:
        events.execute_tick(None, {"request": {"value": {"kind": "json", "value": {}}}})
    assert_public_failure(error, "invalid_selection")


def process_example(workspace, *args):
    return subprocess.run([sys.executable, str(EXAMPLE), str(workspace), *args],
                          capture_output=True, text=True, encoding="utf-8", timeout=30)


def test_fresh_process_crash_after_real_sink_write_leaves_pending_and_no_replay(tmp_path, example):
    created = process_example(tmp_path, "--edit", "before crash")
    assert created.returncode == 0, created.stderr
    assert not (tmp_path / "output.txt").exists()
    crashed = process_example(tmp_path, "--tick", "crash-1", "--crash")
    assert crashed.returncode == 23, (crashed.stdout, crashed.stderr)
    assert (tmp_path / "output.txt").read_text(encoding="utf-8") == "before crash\n"
    reopened = process_example(tmp_path)
    assert reopened.returncode == 0, reopened.stderr
    assert (tmp_path / "output.txt").read_text(encoding="utf-8") == "before crash\n"
    with open_workspace(tmp_path) as runtime:
        nodes = example.setup(runtime, tmp_path / "output.txt")
        state = runtime.read({"kind": "state_current", "instance": nodes["tick"]})["value"]["value"]
        assert state["commands"]["crash-1"]["status"] == "pending"
        # Inspect all bounded execution hints; the sink execution is interrupted/unknown.
        changes = runtime.changes(None, 1000)
        executions = [runtime.inspect(event["ref"])["body"] for event in changes["changes"]
                      if event["kind"] == "execution"]
        output = [record for record in executions if record["command_id"] == "crash-1"]
        assert output and all(record["status"] == "interrupted" and record["dispatch"] == "unknown" for record in output)
        # A distinct explicit tick still cannot resubmit the pending fixed id.
        edit_text(runtime, example, nodes, "post-crash-edit", "after crash")
        command = example.authorization(runtime, nodes, "crash-1", crash=True)
        result = events.tick(runtime, nodes["tick"], {"refs": [nodes["text"]], "kinds": ["state"]}, [command],
                             bounds={"milliseconds": 30000})
        assert result["commands"][0]["status"] == "pending"
        assert (tmp_path / "output.txt").read_text(encoding="utf-8") == "before crash\n"


def database_records(runtime):
    """Independent persisted-record witness, including receipts and revisions."""
    with runtime.workspace.read() as connection:
        tables = [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {table: sorted(tuple(row) for row in connection.execute(f'SELECT * FROM "{table}"'))
                for table in tables}


def tick_command(runtime, nodes, identity, authorizations):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": nodes["tick"], "port": "run"},
        "expected_definition": runtime.inspect(nodes["tick"])["body"]["definition"]["revision"],
        "inputs": {"request": {"kind": "json", "value": {
            "selector": {"refs": [nodes["text"]], "kinds": ["state"]},
            "authorizations": authorizations, "bounds": {"milliseconds": 30000}}}}, "parent": None}}


def assert_only_outer_tick_evidence(before, after, command, receipt):
    """Account for all SQL differences, independently of Tick's returned result."""
    added_objects = set(after["objects"]) - set(before["objects"])
    assert Counter(row[1] for row in added_objects) == {"closure": 1, "execution": 1}
    object_ids = {row[0] for row in added_objects}
    execution_id = receipt["refs"]["execution"]["object"]
    for table in before:
        if table == "sqlite_sequence":
            assert dict(after[table])["events"] == max(row[0] for row in after["events"])
            continue
        assert set(before[table]) <= set(after[table]), table
        added = set(after[table]) - set(before[table])
        if table in ("objects", "revisions"):
            assert all(row[0] in object_ids for row in added), table
        elif table == "events":
            assert all(row[1] in object_ids and row[4] == command["id"] for row in added)
        elif table == "executions":
            assert {row[0] for row in added} == {execution_id}
        elif table == "receipts":
            assert added == {(command["id"], hashlib.sha256(encode(command)).hexdigest(), encode(receipt))}
        elif table == "commands":
            assert all(row[0] == command["id"] for row in added)
        else:
            assert not added, table


@pytest.mark.parametrize("case", INCONSISTENT_RECORDS)
def test_real_contradictory_cell_refuses_reopen_and_explicit_caller_repair(tmp_path, example, monkeypatch, case):
    sink = tmp_path / "output.txt"
    settled_id = "z-settled-" + "\u96ea\U0001f642e\u0301" * 100
    with open_workspace(tmp_path) as runtime:
        nodes = example.setup(runtime, sink)
        assert runtime.describe()["artifact_sha256"] is not None
        assert Path(events.__file__).read_bytes() == (EXAMPLE.parent.parent / "src/plaina/events.py").read_bytes()
        edit_text(runtime, example, nodes, "seed-draft", "original effect")
        settled = example.authorization(runtime, nodes, settled_id)
        seed_command = tick_command(runtime, nodes, "seed-tick", [settled])
        seed_receipt = runtime.invoke(seed_command)
        assert seed_receipt["disposition"] == "accepted"
        seed_execution = runtime.inspect(seed_receipt["refs"]["execution"])["body"]
        assert seed_execution["status"] == "succeeded"
        seed_output = runtime.read({"kind": "execution_output", "execution": seed_receipt["refs"]["execution"], "port": "value"})
        valid_record = runtime.inspect(nodes["tick"])["body"]["state"]["commands"][settled_id]
        assert valid_record["fingerprint"] == hashlib.sha256(encode(settled["command"])).hexdigest()
        validate_record("Receipt", valid_record["receipt"])
        target_execution = runtime.inspect(valid_record["receipt"]["refs"]["execution"])["body"]
        assert target_execution["status"] == "succeeded"
        assert target_execution["command_id"] == settled_id
        assert runtime.read({"kind": "execution_output", "execution": valid_record["receipt"]["refs"]["execution"],
                             "port": "value"})["value"] == {"kind": "text", "value": "original effect"}

        # A real admission with a lost acknowledgement creates genuine pending.
        edit_text(runtime, example, nodes, "pending-draft", "original effect")
        pending = example.authorization(runtime, nodes, "a-unresolved")
        original_invoke = runtime.invoke

        def lose_ack(command):
            result = original_invoke(command)
            if command["id"] == pending["command"]["id"]:
                assert result["disposition"] == "accepted"
                raise OSError("acknowledgement lost after actual sink effect")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(runtime, "invoke", lose_ack)
            with pytest.raises(ApiError) as error:
                events.tick(runtime, nodes["tick"], {"refs": [nodes["text"]], "kinds": ["state"]}, [pending],
                            bounds={"milliseconds": 30000})
        assert_public_failure(error, "dispatch_unknown")
        pending_record = runtime.inspect(nodes["tick"])["body"]["state"]["commands"]["a-unresolved"]
        assert pending_record == {"fingerprint": hashlib.sha256(encode(pending["command"])).hexdigest(),
                                  "status": "pending", "receipt": None}

        rejected = example.authorization(runtime, nodes, "b-rejected")
        rejected["command"]["args"]["expected_definition"] = "wrong-definition"
        rejection = runtime.invoke(rejected["command"])
        assert rejection["disposition"] == "rejected"
        validate_record("Receipt", rejection)
        state = detached(runtime.inspect(nodes["tick"])["body"]["state"])
        state["commands"]["b-rejected"] = {"fingerprint": hashlib.sha256(encode(rejected["command"])).hexdigest(),
                                           "status": "rejected", "receipt": rejection}
        malformed_id, malformed = contradictory_record(case, settled_id, valid_record["receipt"], valid_record["fingerprint"])
        if malformed_id != settled_id:
            del state["commands"][settled_id]
        state["commands"][malformed_id] = malformed
        validate_schema(events.STATE_SCHEMA, state)  # Deliberately admissible v1 wire shape.
        example.accepted(runtime, "persist-malformed-cell", "state.compare_set", {"instance": nodes["tick"],
            "expected_revision": runtime.inspect(nodes["tick"])["body"]["state_revision"], "value": state})
        assert sink.read_bytes() == (f"original effect{os.linesep}" * 2).encode("utf-8")
        owner_before = runtime.inspect(nodes["tick"])["body"]
        rows_before = database_records(runtime)
        sink_before = sink.read_bytes()
        fresh = example.authorization(runtime, nodes, "fresh-output")
        direct_inputs = detached([nodes["tick"], {"refs": [nodes["text"]], "kinds": ["state"]}, [fresh]])
        original_inputs = detached(direct_inputs)

        def refuse(host):
            calls = []
            with monkeypatch.context() as patch:
                for name in ("inspect", "changes", "invoke"):
                    original = getattr(host, name)

                    def counted(*args, _name=name, _original=original):
                        calls.append((_name, detached(list(args))))
                        return _original(*args)

                    patch.setattr(host, name, counted)
                with pytest.raises(ApiError) as error:
                    events.tick(host, *direct_inputs, bounds={"milliseconds": 30000})
            assert error.value.error == LEDGER_ERROR
            assert calls == [("inspect", [nodes["tick"]])]
            assert direct_inputs == original_inputs
            assert host.inspect(nodes["tick"])["body"] == owner_before
            assert database_records(host) == rows_before
            assert sink.read_bytes() == sink_before

        refuse(runtime)
        refuse(runtime)
    with open_workspace(tmp_path) as runtime:
        refuse(runtime)
        failed_command = tick_command(runtime, nodes, "refused-outer-tick", [fresh])
        failed_receipt = runtime.invoke(failed_command)
        assert failed_receipt["disposition"] == "accepted"
        failed_execution = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
        validate_record("Execution", failed_execution)
        assert failed_execution["status"] == "failed"
        assert failed_execution["dispatch"] == "not_dispatched"
        assert failed_execution["error"] == LEDGER_ERROR
        assert failed_execution["outputs"] is None
        assert runtime.inspect(nodes["tick"])["body"] == owner_before
        assert sink.read_bytes() == sink_before
        rows_after_outer = database_records(runtime)
        assert_only_outer_tick_evidence(rows_before, rows_after_outer, failed_command, failed_receipt)

        # Inspect canonical receipts independently before the host corrects its cell.
        persisted_receipts = {row[0]: json.loads(row[2]) for row in rows_after_outer["receipts"]}
        assert persisted_receipts[settled_id] == valid_record["receipt"]
        assert persisted_receipts["a-unresolved"]["disposition"] == "accepted"
        assert persisted_receipts["b-rejected"] == rejection
        if case == "empty-identity":
            # An empty identity cannot be repaired while preserving every key.
            return
        corrected = detached(owner_before["state"])
        corrected["commands"][settled_id] = detached(valid_record)
        assert {key: entry["fingerprint"] for key, entry in corrected["commands"].items()} == {
            key: entry["fingerprint"] for key, entry in state["commands"].items()}
        example.accepted(runtime, "host-correct-cell", "state.compare_set", {"instance": nodes["tick"],
            "expected_revision": owner_before["state_revision"], "value": corrected})
        assert sink.read_bytes() == sink_before
        assert runtime.inspect(nodes["tick"])["body"]["state"] == corrected

        # Observe after repair without admitting any fresh command.
        repaired_command = tick_command(runtime, nodes, "repaired-tick", [pending, settled])
        repaired_receipt = runtime.invoke(repaired_command)
        repaired_execution = runtime.inspect(repaired_receipt["refs"]["execution"])["body"]
        assert repaired_execution["status"] == "succeeded"
        repaired_output = runtime.read({"kind": "execution_output", "execution": repaired_receipt["refs"]["execution"], "port": "value"})
        assert sink.read_bytes() == sink_before
        edit_text(runtime, example, nodes, "fresh-draft", "fresh effect")
        result = events.tick(runtime, nodes["tick"], direct_inputs[1], [pending, settled, fresh], bounds={"milliseconds": 30000})
        assert [entry["status"] for entry in result["commands"]] == ["pending", "accepted", "accepted"]
        assert sink.read_bytes() == sink_before + f"fresh effect{os.linesep}".encode("utf-8")
        # Supply another eligible source hint: retained IDs still fence all work.
        edit_text(runtime, example, nodes, "later-draft", "must remain unsent")
        events.tick(runtime, nodes["tick"], direct_inputs[1], [pending, settled, fresh], bounds={"milliseconds": 30000})
        final_state = runtime.inspect(nodes["tick"])["body"]["state"]
        assert final_state["commands"]["a-unresolved"] == pending_record
        assert final_state["commands"][settled_id] == valid_record
        assert final_state["commands"]["b-rejected"]["receipt"] == rejection
        assert sink.read_bytes() == sink_before + f"fresh effect{os.linesep}".encode("utf-8")
        with runtime.workspace.read() as connection:
            targets = [json.loads(row[0]) for row in connection.execute("SELECT body FROM objects WHERE kind='execution'")]
        assert Counter(body["command_id"] for body in targets if body["target"]["node"] == nodes["output"]) == {
            settled_id: 1, "a-unresolved": 1, "fresh-output": 1}
        final_rows = database_records(runtime)
    with open_workspace(tmp_path) as runtime:
        assert database_records(runtime) == final_rows
        for command, receipt, terminal, saved in (
            (seed_command, seed_receipt, seed_execution, seed_output),
            (repaired_command, repaired_receipt, repaired_execution, repaired_output),
            (failed_command, failed_receipt, failed_execution, None),
        ):
            assert runtime.invoke(command) == receipt
            assert runtime.inspect(receipt["refs"]["execution"])["body"] == terminal
            if saved is not None:
                assert runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}) == saved
        assert runtime.inspect(nodes["tick"])["body"]["state"] == final_state
        assert database_records(runtime) == final_rows
        assert sink.read_bytes() == sink_before + f"fresh effect{os.linesep}".encode("utf-8")


def test_real_outer_tick_ledger_refusal_records_failed_occurrence(tmp_path, example):
    """An accepted outer occurrence must retain the pre-dispatch refusal category."""
    sink = tmp_path / "output.txt"
    with open_workspace(tmp_path) as runtime:
        nodes = example.setup(runtime, sink)
        edit_text(runtime, example, nodes, "seed-draft", "original effect")
        settled = example.authorization(runtime, nodes, "settled-output")
        selector = {"refs": [nodes["text"]], "kinds": ["state"]}
        result = events.tick(runtime, nodes["tick"], selector, [settled], bounds={"milliseconds": 30000})
        actual_receipt = result["commands"][0]["receipt"]
        validate_record("Receipt", actual_receipt)
        assert actual_receipt["disposition"] == "accepted"
        assert runtime.inspect(actual_receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        assert sink.read_bytes() == f"original effect{os.linesep}".encode("utf-8")

        snapshot = runtime.inspect(nodes["tick"])
        malformed = detached(snapshot["body"]["state"])
        record = malformed["commands"]["settled-output"]
        assert record["fingerprint"] == hashlib.sha256(encode(settled["command"])).hexdigest()
        assert record["receipt"] == actual_receipt
        record["receipt"] = None
        example.accepted(runtime, "persist-contradiction", "state.compare_set", {
            "instance": nodes["tick"], "expected_revision": snapshot["body"]["state_revision"],
            "value": malformed})
        owner_before = runtime.inspect(nodes["tick"])["body"]
        sink_before = sink.read_bytes()
        rows_before = database_records(runtime)

        fresh = example.authorization(runtime, nodes, "must-not-dispatch")
        command = tick_command(runtime, nodes, "refused-outer", [fresh])
        receipt = runtime.invoke(command)
        validate_record("Receipt", receipt)
        assert receipt["disposition"] == "accepted"
        terminal = runtime.inspect(receipt["refs"]["execution"])["body"]
        validate_record("Execution", terminal)
        assert terminal["outputs"] is None
        assert runtime.inspect(nodes["tick"])["body"] == owner_before
        assert sink.read_bytes() == sink_before
        rows_after = database_records(runtime)
        assert_only_outer_tick_evidence(rows_before, rows_after, command, receipt)

    with open_workspace(tmp_path) as runtime:
        assert database_records(runtime) == rows_after
        assert runtime.invoke(command) == receipt
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == terminal
        assert runtime.inspect(nodes["tick"])["body"] == owner_before
        assert sink.read_bytes() == sink_before
        assert database_records(runtime) == rows_after

    # Keep the required classification separate from target-admission evidence.
    assert terminal["status"] == "failed"
    assert terminal["dispatch"] == "not_dispatched"
    assert terminal["error"] == LEDGER_ERROR


@pytest.mark.parametrize("boundary", ["after-cursor", "after-dispatch"])
def test_real_later_ledger_refusal_preserves_unknown_effects(tmp_path, example, monkeypatch, boundary):
    sink = tmp_path / "output.txt"
    sink.write_bytes(b"sentinel\n")
    with open_workspace(tmp_path) as runtime:
        nodes = example.setup(runtime, sink)
        edit_text(runtime, example, nodes, "late-draft", "real effect")
        owner_before = runtime.inspect(nodes["tick"])["body"]
        authorization = example.authorization(runtime, nodes, "late-output")
        command = tick_command(runtime, nodes, "late-tick", [authorization])
        original_invoke = runtime.invoke
        corrupted = []

        def corrupt_after_effect(submission):
            receipt = original_invoke(submission)
            at_boundary = (submission["op"] == "state.compare_set" if boundary == "after-cursor"
                           else submission["id"] == "late-output")
            if at_boundary and not corrupted:
                assert receipt["disposition"] == "accepted"
                snapshot = runtime.inspect(nodes["tick"])
                state = detached(snapshot["body"]["state"])
                state["commands"]["z-unselected"] = {
                    "fingerprint": "a" * 64, "status": "accepted", "receipt": None}
                repair = original_invoke({"id": "concurrent-owner-edit", "op": "state.compare_set", "args": {
                    "instance": nodes["tick"], "expected_revision": snapshot["body"]["state_revision"],
                    "value": state}})
                assert repair["disposition"] == "accepted"
                corrupted.append(runtime.inspect(nodes["tick"])["body"])
            return receipt

        with monkeypatch.context() as patch:
            patch.setattr(runtime, "invoke", corrupt_after_effect)
            receipt = runtime.invoke(command)
        assert receipt["disposition"] == "accepted"
        terminal = runtime.inspect(receipt["refs"]["execution"])["body"]
        validate_record("Execution", terminal)
        assert terminal["status"] == "interrupted"
        assert terminal["dispatch"] == "unknown"
        assert terminal["error"]["code"] == "dispatch_unknown"
        assert terminal["outputs"] is None
        assert runtime.inspect(nodes["tick"])["body"] == corrupted[0]
        assert corrupted[0]["state"]["cursor"] != owner_before["state"]["cursor"]
        rows = database_records(runtime)
        with runtime.workspace.read() as connection:
            targets = [json.loads(row[0]) for row in connection.execute(
                "SELECT body FROM objects WHERE kind='execution'")]
        target_count = sum(body["command_id"] == "late-output" for body in targets)
        assert target_count == (1 if boundary == "after-dispatch" else 0)
        expected_bytes = b"sentinel\n" + (f"real effect{os.linesep}".encode("utf-8")
                                                if boundary == "after-dispatch" else b"")
        assert sink.read_bytes() == expected_bytes

    with open_workspace(tmp_path) as runtime:
        assert database_records(runtime) == rows
        assert runtime.invoke(command) == receipt
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == terminal
        with pytest.raises(ApiError) as failure:
            events.tick(runtime, nodes["tick"], {"refs": [nodes["text"]], "kinds": ["state"]},
                        [authorization], bounds={"milliseconds": 30000})
        assert failure.value.error == LEDGER_ERROR
        assert runtime.inspect(nodes["tick"])["body"] == corrupted[0]
        assert database_records(runtime) == rows
        assert sink.read_bytes() == expected_bytes


class CountChanges:
    """Observe calls to the real boundary; optionally corrupt its returned value."""

    def __init__(self, runtime, transform=lambda value: value):
        self.original = runtime.changes
        self.calls = []
        self.results = []
        self.transform = transform
        runtime.changes = self

    def __call__(self, cursor, limit):
        self.calls.append((cursor, limit))
        result = self.transform(self.original(cursor, limit))
        self.results.append(detached(result))
        return result


def place_changes(runtime, example, nodes, request):
    """Reuse the actual FileStore capture to publish/place Changes and Select."""
    root = runtime.inspect(nodes["text"])["body"]["owner"]
    select_ref = runtime.inspect(nodes["select"])["body"]["definition"]
    select_body = runtime.inspect(select_ref["ref"])["body"]
    code = select_body["implementation"]["code"]
    retained = runtime.read({"kind": "capture", "capture": code["source"]})
    assert retained["value"]["value"].encode("utf-8") == Path(events.__file__).read_bytes()
    before = database_records(runtime)
    body = events.event_definition(code, "changes")
    assert database_records(runtime) == before
    assert body["execution"] == {"behavior": "read", "effects": ["local_read"]}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
        ("run", "in", "action", "one"), ("request", "in", "value", "one"),
        ("value", "out", "value", "one")]
    assert body["defaults"] == {}
    assert body["implementation"]["code"]["entrypoint"] == "execute_changes"
    assert body["ports"][-1]["type"] == select_body["ports"][0]["type"]
    ref = example.accepted(runtime, "changes-definition", "definition.put", {"body": body})["definition"]
    tick_state = runtime.read({"kind": "state_current", "instance": nodes["tick"]})
    refs = example.accepted(runtime, "changes-place", "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": [
            {"kind": "add", "child": {"key": "changes", "definition": {
                "ref": ref, "revision": runtime.inspect(ref)["revision"]}, "settings": {
                    "request": {"kind": "json", "value": request}}}},
            {"kind": "add", "child": {"key": "change_select", "definition": select_ref,
                "settings": {"selector": {"kind": "json", "value": {
                    "refs": [nodes["text"]], "kinds": ["state"]}}}}},
            {"kind": "connect", "binding": {"source": {"child": "changes", "port": "value"},
                "target": {"child": "change_select", "port": "batch"}, "order": 0, "read": "current"}}]})
    assert runtime.read({"kind": "state_current", "instance": nodes["tick"]}) == tick_state
    assert database_records(runtime)["executions"] == before["executions"] == []
    return {**nodes, "changes": refs["changes"], "change_select": refs["change_select"]}


def read_changes(runtime, nodes, request):
    definition = runtime.inspect(nodes["changes"])["body"]["definition"]
    return events.execute_changes(Context(runtime, nodes["changes"], None, definition), {
        "request": {"value": {"kind": "json", "value": request}, "sources": []}})["value"]["value"]


def test_changes_to_select_observes_exact_revisions_without_commits_or_delivery(tmp_path, example):
    sink = tmp_path / "output.txt"
    sink.write_bytes(b"sink sentinel\n")
    with open_workspace(tmp_path) as runtime:
        nodes = example.setup(runtime, sink)
        cursor = runtime.inspect(nodes["text"])["cursor"]
        request = {"cursor": cursor, "limit": 64}
        nodes = place_changes(runtime, example, nodes, request)
        expected = []
        for identity, value in [("first-edit", "alpha"), ("second-edit", "beta")]:
            edit_text(runtime, example, nodes, identity, value)
            expected.append({"ref": nodes["text"], "revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
                             "kind": "state", "command_id": identity})
        before = database_records(runtime)
        state = runtime.read({"kind": "state_current", "instance": nodes["tick"]})
        counter = CountChanges(runtime)
        for _ in range(3):
            result = runtime.evaluate({"node": nodes["change_select"], "port": "value"})
            validate_record("Observation", result)
            assert result["value"] == {"kind": "json", "value": {
                "changes": expected, "cursor": runtime.inspect(nodes["text"])["cursor"], "reset": False}}
        assert counter.calls == [(cursor, 64)] * 3
        assert database_records(runtime) == before
        assert runtime.read({"kind": "state_current", "instance": nodes["tick"]}) == state
        assert sink.read_bytes() == b"sink sentinel\n"


def test_changes_pages_resets_and_cursor_reuse_keep_caller_ownership(tmp_path, example):
    sink = tmp_path / "output.txt"
    sink.write_bytes(b"sink sentinel\n")
    with open_workspace(tmp_path) as runtime:
        nodes = place_changes(runtime, example, example.setup(runtime, sink), {"cursor": None, "limit": 64})
        root = runtime.inspect(nodes["text"])["body"]["owner"]
        start = runtime.inspect(root)["cursor"]
        for index in range(3):
            edit_text(runtime, example, nodes, f"page-edit-{index}", str(index))
        added = example.accepted(runtime, "page-graph", "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": [{"kind": "add", "child": {
                "key": "page_text", "definition": runtime.inspect(nodes["text"])["body"]["definition"],
                "settings": {}, "initial_state": {"text": "graph draft"}}}]})["page_text"]
        before = database_records(runtime)
        rows = [row for row in before["events"] if row[0] > int(start.rsplit(":", 1)[1])]
        expected = [{"ref": {"workspace": root["workspace"], "object": row[1]}, "revision": row[2],
                     "kind": row[3], "command_id": row[4]} for row in rows]
        assert [h["command_id"] for h in expected[:3]] == [f"page-edit-{i}" for i in range(3)]
        assert {h["kind"] for h in expected[3:]} == {"definition", "graph", "instance", "state"}
        assert {"ref": added, "revision": runtime.inspect(added)["body"]["state_revision"],
                "kind": "state", "command_id": "page-graph"} in expected
        assert {"ref": root, "revision": runtime.inspect(root)["body"]["graph_revision"],
                "kind": "graph", "command_id": "page-graph"} in expected
        counter = CountChanges(runtime)
        cursor, collected = start, []
        while True:
            page = read_changes(runtime, nodes, {"cursor": cursor, "limit": 2})
            assert page["reset"] is False
            assert len(page["changes"]) <= 2
            if not page["changes"]:
                assert page["cursor"] == cursor
                break
            collected.extend(page["changes"])
            cursor = page["cursor"]
        assert collected == expected
        first = read_changes(runtime, nodes, {"cursor": start, "limit": 2})
        assert first["changes"] == expected[:2]
        assert read_changes(runtime, nodes, {"cursor": start, "limit": 2}) == first
        initial = read_changes(runtime, nodes, {"cursor": None, "limit": 1})
        row = before["events"][0]
        assert initial["changes"] == [{"ref": {"workspace": root["workspace"], "object": row[1]},
            "revision": row[2], "kind": row[3], "command_id": row[4]}]
        for invalid_cursor in ("foreign:1", "malformed", root["workspace"] + ":9999999999999999999",
                               root["workspace"] + ":²", root["workspace"] + ":-1", "x" * 256):
            assert read_changes(runtime, nodes, {"cursor": invalid_cursor, "limit": 2}) == {
                "changes": [], "cursor": cursor, "reset": True}
        assert len(counter.calls) == (len(expected) + 1) // 2 + 1 + 2 + 1 + 6
        assert database_records(runtime) == before
        assert sink.read_bytes() == b"sink sentinel\n"


@pytest.mark.parametrize("selection_request", [None, [], "request", {}, {"limit": 1}, {"cursor": None},
    {"cursor": None, "limit": 1, "extra": True},
    *[{"cursor": cursor, "limit": 1} for cursor in (False, 0, [], {}, "", "x" * 257, "x" * 262144)],
    *[{"cursor": None, "limit": limit} for limit in (False, True, None, 0, -1, 65, 1.0, 1.5, "1")]],
    ids=[f"invalid-{i}" for i in range(23)])
def test_changes_invalid_requests_never_call_boundary(tmp_path, example, selection_request):
    sink = tmp_path / "output.txt"
    sink.write_bytes(b"sink sentinel\n")
    with open_workspace(tmp_path) as runtime:
        nodes = place_changes(runtime, example, example.setup(runtime, sink), selection_request)
        before = database_records(runtime)
        counter = CountChanges(runtime)
        failure = runtime.evaluate({"node": nodes["changes"], "port": "value"})
        validate_record("Failure", failure)
        assert failure["error"]["code"] in ("invalid_selection", "size_limit")
        assert counter.calls == []
        assert database_records(runtime) == before
        assert sink.read_bytes() == b"sink sentinel\n"


@pytest.mark.parametrize("response,code", [(None, "invalid_result"), ([], "invalid_result"),
    ({}, "invalid_result"), ({**batch(), "extra": True}, "invalid_result"),
    ({**batch(), "reset": "false"}, "invalid_result"),
    ({**batch(), "cursor": ""}, "invalid_result"),
    (batch({"ref": SOURCE}), "invalid_result"),
    (batch(*[hint()] * 65), "invalid_result"),
    (batch({**hint(), "command_id": 1}), "invalid_result"),
    (batch(hint(), hint(), hint()), "size_limit"),
    (batch({**hint(), "command_id": "x" * 262144}), "size_limit"),
    ({"error": ApiError("conflict", "Boundary unavailable").error}, "conflict"),
    ({"error": None}, "invalid_result")])
def test_changes_boundary_failures_stay_visible(tmp_path, example, response, code):
    sink = tmp_path / "output.txt"
    with open_workspace(tmp_path) as runtime:
        nodes = place_changes(runtime, example, example.setup(runtime, sink), {"cursor": None, "limit": 2})
        before = database_records(runtime)
        counter = CountChanges(runtime, lambda real: response)
        failure = runtime.evaluate({"node": nodes["changes"], "port": "value"})
        validate_record("Failure", failure)
        assert failure["error"]["code"] == code
        assert counter.calls == [(None, 2)]
        assert database_records(runtime) == before
        assert not sink.exists()


def test_changes_preserves_duplicate_order_nullable_ids_and_reset_hints(tmp_path, example):
    sink = tmp_path / "output.txt"
    with open_workspace(tmp_path) as runtime:
        nodes = example.setup(runtime, sink)
        cursor = runtime.inspect(nodes["text"])["cursor"]
        nodes = place_changes(runtime, example, nodes, {"cursor": cursor, "limit": 64})
        recovery = {**hint(ref=nodes["text"]), "command_id": None}
        older = hint("older", ref=nodes["text"])
        raw = batch(recovery, older, recovery, reset=True)
        counter = CountChanges(runtime, lambda real: detached(raw))
        inspected = []
        original_inspect = runtime.inspect

        def inspect(ref):
            inspected.append(ref)
            return original_inspect(ref)

        runtime.inspect = inspect
        result = runtime.evaluate({"node": nodes["change_select"], "port": "value"})
        assert result["value"] == {"kind": "json", "value": raw}
        assert counter.calls == [(cursor, 64)]
        assert nodes["text"] not in inspected
        result["value"]["value"]["changes"].clear()
        assert counter.results == [raw]
        assert not sink.exists()


def test_changes_rejects_installed_source_mismatch_before_read(tmp_path, example):
    with open_workspace(tmp_path) as runtime:
        nodes = example.setup(runtime, tmp_path / "output.txt")
        root = runtime.inspect(nodes["text"])["body"]["owner"]
        source = Path(events.__file__).read_text(encoding="utf-8") + "\n# Modified retained source\n"
        file = example.accepted(runtime, "modified-file", "file.create", {"owner": root,
            "relative_path": "modified-events.py", "content": source, "encoding": "utf-8", "immutable": True})["file"]
        capture = example.accepted(runtime, "modified-capture", "source.capture", {"file": file})["capture"]
        body = events.event_definition({"source": capture, "sha256": hashlib.sha256(source.encode()).hexdigest(),
            "entrypoint": "execute_changes", "artifact_sha256": runtime.describe()["artifact_sha256"]}, "changes")
        ref = example.accepted(runtime, "modified-definition", "definition.put", {"body": body})["definition"]
        refs = example.accepted(runtime, "modified-place", "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": [{"kind": "add", "child": {
                "key": "changes", "definition": {"ref": ref, "revision": runtime.inspect(ref)["revision"]},
                "settings": {"request": {"kind": "json", "value": {"cursor": None, "limit": 1}}}}}]})
        counter = CountChanges(runtime)
        before = database_records(runtime)
        failure = runtime.evaluate({"node": refs["changes"], "port": "value"})
        validate_record("Failure", failure)
        assert failure["error"]["code"] == "integrity_error"
        assert counter.calls == []
        assert database_records(runtime) == before


def test_explicit_changes_retains_original_batch_across_edit_reopen_and_replay(tmp_path, example):
    sink = tmp_path / "output.txt"
    sink.write_bytes(b"sink sentinel\n")
    with open_workspace(tmp_path) as runtime:
        nodes = place_changes(runtime, example, example.setup(runtime, sink), {"cursor": None, "limit": 64})
        start = runtime.inspect(nodes["text"])["cursor"]
        edit_text(runtime, example, nodes, "captured-edit", "original")
        original_revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        command = {"id": "capture-changes", "op": "execution.submit", "args": {
            "target": {"node": nodes["changes"], "port": "run"},
            "expected_definition": runtime.inspect(nodes["changes"])["body"]["definition"]["revision"],
            "inputs": {"request": {"kind": "json", "value": {"cursor": start, "limit": 64}}}, "parent": None}}
        state = runtime.read({"kind": "state_current", "instance": nodes["tick"]})
        counter = CountChanges(runtime)
        receipt = runtime.invoke(command)
        assert receipt["error"] is None
        execution = receipt["refs"]["execution"]
        terminal = runtime.inspect(execution)["body"]
        assert terminal["status"] == "succeeded", terminal
        terminal_revision = runtime.inspect(execution)["revision"]
        saved = runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})
        raw = saved["value"]["value"]
        assert raw == counter.results[0]
        assert raw["changes"][0] == {"ref": nodes["text"], "revision": original_revision,
            "kind": "state", "command_id": "captured-edit"}
        # The explicit reader records closure/accepted/running before it observes.
        own = raw["changes"][1:]
        assert [h["kind"] for h in own] == ["closure", "execution", "execution"]
        assert all(h["command_id"] == "capture-changes" for h in own)
        assert [h["ref"] for h in own[1:]] == [execution, execution]
        assert own[1]["revision"] != own[2]["revision"]
        edit_text(runtime, example, nodes, "later-edit", "later")
        later_revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        before = database_records(runtime)
        assert runtime.invoke(command) == receipt
        assert counter.calls == [(start, 64)]
        assert runtime.read({"kind": "execution_output", "execution": execution, "port": "value"}) == saved
        assert database_records(runtime) == before
        assert runtime.read({"kind": "state_current", "instance": nodes["tick"]}) == state
    with open_workspace(tmp_path) as runtime:
        before = database_records(runtime)
        counter = CountChanges(runtime)
        assert runtime.invoke(command) == receipt
        assert counter.calls == []
        assert runtime.read({"kind": "execution_output", "execution": execution, "port": "value"}) == saved
        fresh = read_changes(runtime, nodes, {"cursor": raw["cursor"], "limit": 64})
        assert fresh["changes"] == [
            {"ref": execution, "revision": terminal_revision,
             "kind": "execution", "command_id": "capture-changes"},
            {"ref": nodes["text"], "revision": later_revision, "kind": "state", "command_id": "later-edit"}]
        assert counter.calls == [(raw["cursor"], 64)]
        assert len(before["executions"]) == 1
        assert database_records(runtime) == before
        assert runtime.read({"kind": "state_current", "instance": nodes["tick"]}) == state
        assert sink.read_bytes() == b"sink sentinel\n"
