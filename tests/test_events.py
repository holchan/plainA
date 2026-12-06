"""Independent invoke counts plus real installed-runtime and process witnesses."""

from collections import Counter
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

from plaina.api import ApiError, detached, encode
from plaina import events
from plaina.runtime import open_workspace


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


def run(world, identity="send-1", **kwargs):
    return events.tick(world, OWNER, SELECTOR, [authorized(identity)], **kwargs)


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
        with pytest.raises(ApiError):
            events.project(recovery, fields)


def test_incompatible_runtime_refuses_before_any_mutation():
    world = World()
    world.describe = lambda: {"interface_sha256": "wrong", "operations": []}
    with pytest.raises(ApiError) as error:
        run(world)
    assert error.value.error["code"] == "invalid_version"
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
    assert error.value.error["code"] == "command_conflict"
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
    assert error.value.error["code"] == "reconcile_required"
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
    assert error.value.error["code"] == ("reconcile_required" if save == 2 else "conflict")
    if save == 2:
        assert world.state["commands"]["send-1"]["status"] == "pending"


@pytest.mark.parametrize("selector", [{}, {"refs": [], "kinds": ["state"]},
    {"refs": [SOURCE], "kinds": []}, {"refs": [SOURCE, SOURCE], "kinds": ["state"]},
    {"refs": [OWNER], "kinds": ["state"]}, {"refs": [TARGET, SOURCE], "kinds": ["state"]}])
def test_invalid_or_recursive_selectors_refuse_before_any_mutation(selector):
    world = World()
    with pytest.raises(ApiError) as error:
        events.tick(world, OWNER, selector, [authorized()])
    assert error.value.error["code"] == "invalid_selector"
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
    assert error.value.error["code"] == "invalid_bound"
    assert world.calls == []


def test_batch_and_command_bounds_apply_before_submissions():
    world = World()
    world.response = batch(hint(), hint())
    with pytest.raises(ApiError) as error:
        run(world, bounds={"batch": 1})
    assert error.value.error["code"] == "size_limit"
    assert world.calls == []
    with pytest.raises(ApiError):
        events.tick(world, OWNER, SELECTOR, [authorized("one"), authorized("two")], bounds={"commands": 1})
    assert world.calls == []


def test_byte_bound_counts_request_and_boundary_results():
    world = World()
    with pytest.raises(ApiError) as error:
        run(world, bounds={"bytes": 100})
    assert error.value.error["code"] == "size_limit"
    assert world.calls == []
    world.response["cursor"] = "x" * 2000
    with pytest.raises(ApiError) as error:
        run(world, bounds={"bytes": 1800})
    assert error.value.error["code"] == "size_limit"
    assert world.calls == []


def test_deadline_after_boundary_return_prevents_any_submission():
    world = World()
    now = [0.0]
    world.on_changes = lambda cursor, limit: now.__setitem__(0, 2.0)
    with pytest.raises(ApiError) as error:
        run(world, bounds={"milliseconds": 1000}, clock=lambda: now[0])
    assert error.value.error["code"] == "time_limit"
    assert world.calls == []


def test_deadline_after_possible_dispatch_fences_the_pending_identity():
    world = World()
    now = [0.0]
    world.effect = lambda command: now.__setitem__(0, 2.0)
    with pytest.raises(ApiError) as error:
        run(world, clock=lambda: now[0])
    assert error.value.error["code"] == "reconcile_required"
    assert world.state["commands"]["send-1"]["status"] == "pending"
    run(world, clock=lambda: now[0])
    assert len(world.submissions) == 1


def test_ledger_capacity_never_evicts_known_commands_to_enable_replay():
    world = World()
    world.state["commands"] = {f"old-{index}": {"fingerprint": "a" * 64, "status": "pending", "receipt": None}
                               for index in range(events.MAX_COMMANDS)}
    with pytest.raises(ApiError) as error:
        run(world)
    assert error.value.error["code"] == "size_limit"
    assert len(world.state["commands"]) == 128
    assert world.submissions == []


def test_changed_target_and_unselected_command_are_refused():
    world = World()
    world.target_definition = "d2"
    with pytest.raises(ApiError) as error:
        run(world)
    assert error.value.error["code"] == "conflict"
    invalid = authorized()
    invalid["source"] = TARGET
    with pytest.raises(ApiError):
        events.tick(world, OWNER, SELECTOR, [invalid])
    invalid = authorized()
    invalid["command"] = {"id": "rename", "op": "object.rename", "args": {
        "target": TARGET, "expected_revision": "r1", "name": "hidden mutation"}}
    with pytest.raises(ApiError) as error:
        events.tick(world, OWNER, SELECTOR, [invalid])
    assert error.value.error["code"] == "unsupported_operation"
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


def add_constants(runtime, example, nodes, outputs):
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
        edits.extend({"kind": "connect", "binding": {"source": {"child": "constants", "port": name},
            "target": {"child": operation, "port": name}, "order": 0, "read": "current"}} for name in inputs)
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
