"""Scoped cancellation proposals through retained code and real persistence."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib.metadata
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from plaina import node_library, triggers
from plaina.api import ApiError, validate_record
from plaina.runtime import Runtime, open_workspace


CHECKPOINT = {"version": 1, "claimed": ["kept"], "cancelled": [["other", "clock"]],
              "interval_through": [["s", "clock", 3]]}
CANCELLED = {**CHECKPOINT, "cancelled": [["other", "clock"], ["s", "clock"]]}


def tagged(value):
    return {"kind": "json", "value": value}


def request(operation="cancel", state=None, scope="s", identity="clock"):
    return {"state": deepcopy(CHECKPOINT if state is None else state),
            "trigger": {"id": identity, "scope": scope}, "operation": operation}


def call(value):
    return triggers.execute_state(None, {"request": {"value": tagged(value), "sources": []}})


def test_canonical_cancel_resume_and_detached_requests():
    value = request()
    original = deepcopy(value)
    first = call(value)
    assert first == {"value": tagged(CANCELLED)}
    assert call(request(state=CANCELLED)) == first
    assert call(request("resume", CANCELLED)) == {"value": tagged(CHECKPOINT)}
    assert call(request("resume")) == {"value": tagged(CHECKPOINT)}
    first["value"]["value"]["claimed"].clear()
    first["value"]["value"]["interval_through"][0][2] = 99
    first["value"]["value"]["cancelled"].clear()
    assert value == original
    assert call(value) == {"value": tagged(CANCELLED)}
    value["state"]["claimed"].append("later edit")
    assert call(original) == {"value": tagged(CANCELLED)}


def test_unicode_identity_is_exact_and_cancellation_covers_every_trigger_kind():
    scope, identity = "界" * 255 + "é", "🧭" * 254 + "é"
    state = {"version": 1, "claimed": ["保留"], "cancelled": [[scope, identity]],
             "interval_through": []}
    assert call(request(state={**state, "cancelled": []}, scope=scope, identity=identity)) == {
        "value": tagged(state)}
    # Canonically equivalent spellings are distinct identities, with no normalization.
    assert call(request("resume", state, scope, identity[:-1] + "e\u0301")) == {"value": tagged(state)}
    assert call(request("resume", state, scope, identity)) == {
        "value": tagged({**state, "cancelled": []})}
    batch = {"changes": [{"ref": {"workspace": "w", "object": "o"}, "revision": "r",
                           "kind": "state", "command_id": "edit"}], "cursor": "c", "reset": False}
    for definition in [triggers.Manual(identity, scope), triggers.Interval(identity, 1, scope=scope),
                       triggers.SelectedEvent(identity, {"refs": [batch["changes"][0]["ref"]],
                                                          "kinds": ["state"]}, scope)]:
        planned = triggers.due([definition], 0, batch, triggers.State(),
                               manual_requests=[(scope, identity, "play")])
        assert len(planned.occurrences) == 1
        cancelled = triggers.decode_state(json.dumps(state, ensure_ascii=False).encode())
        assert triggers.due([definition], 0, batch, cancelled,
                            manual_requests=[(scope, identity, "play")]).occurrences == ()
        assert triggers.claim(planned, cancelled) == ((), cancelled)


def test_complete_request_validation_is_payload_free_even_on_noop_resume():
    good = request("resume")
    invalid = []
    for field in good:
        value = deepcopy(good)
        del value[field]
        invalid.append(value)
    invalid.extend({**good, **patch} for patch in [
        {"extra": "private-payload"}, {"operation": "pause-private-payload"}, {"operation": []},
        {"trigger": None}, {"trigger": {"id": "clock"}},
        {"trigger": {"scope": "s"}}, {"trigger": {"id": "clock", "scope": "s", "kind": "manual"}},
        {"trigger": {"id": "clock", "scope": "s", "kind": "unknown"}},
        {"trigger": {"id": "", "scope": "s"}}, {"trigger": {"id": True, "scope": "s"}},
        {"trigger": {"id": "clock", "scope": "x" * 257}},
        {"trigger": {"id": "private-payload\ud800", "scope": "s"}},
        {"trigger": {"id": "clock", "scope": "private-payload\udfff"}},
    ])
    for patch in [
        {"version": 2}, {"version": True}, {"extra": "private-payload"},
        {"claimed": ["a", "a"]}, {"claimed": ["private-payload\ud800"]},
        {"cancelled": [["s", "clock"], ["s", "clock"]]}, {"cancelled": [["s"]]},
        {"interval_through": [["s", "clock", 0], ["s", "clock", 1]]},
        {"interval_through": [["s", "clock", True]]}, {"interval_through": [["s", "clock", -1]]},
    ]:
        invalid.append({**good, "state": {**CHECKPOINT, **patch}})
    for state in [None, {}, {k: v for k, v in CHECKPOINT.items() if k != "claimed"}]:
        invalid.append({**good, "state": state})
    for value in invalid:
        original = deepcopy(value)
        with pytest.raises(ApiError) as refused:
            call(value)
        assert refused.value.error["code"] == "invalid_selection"
        assert "private-payload" not in json.dumps(refused.value.error)
        assert value == original


def test_complete_observation_is_validated_and_bounded():
    observation = {"value": tagged(request()), "sources": []}
    for inputs in [None, {}, {"request": observation, "extra": 0}, {"request": None},
                   {"request": {**observation, "extra": 0}},
                   {"request": {"value": tagged(request())}},
                   {"request": {**observation, "sources": [{}]}},
                   {"request": {**observation, "value": {"kind": "unknown", "value": request()}}},
                   {"request": {**observation, "value": {"kind": "text", "value": "private-payload"}}},
                   {"request": {**observation, "sources": [{"kind": "state",
                       "ref": {"workspace": "w", "object": "n"}, "revision": "private-payload\ud800"}]}}]:
        with pytest.raises(ApiError) as refused:
            triggers.execute_state(None, inputs)
        assert refused.value.error["code"] == "invalid_selection"
        assert "private-payload" not in json.dumps(refused.value.error)
    source = {"kind": "state", "ref": {"workspace": "w", "object": "n"},
              "revision": "private-payload" * 100000}
    with pytest.raises(ApiError) as refused:
        triggers.execute_state(None, {"request": {**observation, "sources": [source]}})
    assert refused.value.error["code"] == "size_limit"
    assert "private-payload" not in json.dumps(refused.value.error)


def test_capacity_and_codec_limits_refuse_whole_proposals_including_noop_resume():
    full = {**CHECKPOINT, "cancelled": sorted([["other", str(i)] for i in range(256)])}
    assert call(request("resume", full)) == {"value": tagged(full)}
    with pytest.raises(ApiError) as refused:
        call(request(state=full))
    assert refused.value.error["code"] == "invalid_selection"
    deep = None
    for _ in range(65):
        deep = [deep]
    cases = [
        ({**full, "cancelled": full["cancelled"] + [["other", "overflow"]]}, "invalid_selection"),
        ({**CHECKPOINT, "claimed": [str(i) for i in range(65537)]}, "invalid_selection"),
        ({**CHECKPOINT, "interval_through": [["s", str(i), 0] for i in range(257)]}, "invalid_selection"),
        ({**CHECKPOINT, "claimed": ["x" * 250 + str(i) for i in range(4200)]}, "size_limit"),
        ({**CHECKPOINT, "extra": [None] * 100000}, "size_limit"),
        ({**CHECKPOINT, "extra": deep}, "size_limit"),
    ]
    for state, category in cases:
        value = request("resume", state)
        original = deepcopy(value)
        with pytest.raises(ApiError) as refused:
            call(value)
        assert refused.value.error["code"] == category
        assert value == original


def command(runtime, identity, op, args):
    receipt = runtime.invoke({"id": identity, "op": op, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    return receipt["refs"]


def rows(path):
    with closing(sqlite3.connect(path / ".plaina" / "workspace.sqlite3")) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: db.execute('SELECT * FROM "' + name + '" ORDER BY rowid').fetchall()
                for (name,) in tables}


def graph(runtime, sink, initial):
    root = command(runtime, "root", "composition.create", {"name": "Scoped trigger control"})["composition"]
    artifact = runtime.describe()["artifact_sha256"]
    metadata = json.loads(importlib.metadata.distribution("plaina").read_text("direct_url.json"))
    assert artifact is not None and artifact == metadata["archive_info"]["hashes"]["sha256"]

    def code(name, source):
        file = command(runtime, name + "-file", "file.create", {"owner": root,
            "relative_path": name + ".py", "content": source.decode(), "encoding": "utf-8",
            "immutable": True})["file"]
        capture = command(runtime, name + "-capture", "source.capture", {"file": file})["capture"]
        assert runtime.read({"kind": "capture", "capture": capture})["value"]["value"].encode() == source
        return {"source": capture, "sha256": hashlib.sha256(source).hexdigest(),
                "artifact_sha256": artifact, "entrypoint": "execute"}

    def publish(name, body):
        ref = command(runtime, name + "-definition", "definition.put", {"body": body})["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

    source = Path(triggers.__file__).read_bytes()
    assert source == (Path(__file__).parents[1] / "src/plaina/triggers.py").read_bytes()
    retained = code("triggers", source)
    original = deepcopy(retained)
    body = triggers.trigger_state_definition(retained)
    assert retained == original
    assert body == {**triggers.trigger_definition(retained), "implementation": {
        "kind": "python", "code": {**retained, "entrypoint": "execute_state"}}}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["defaults"] == {}
    assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in body["ports"]] == [
        ("run", "in", "action", "one"), ("request", "in", "value", "one"), ("value", "out", "value", "one")]
    assert body["ports"][0]["type"] == {"type": "null"}
    object_type = body["ports"][1]["type"]
    definitions = {"state": publish("state", body)}
    producer_code = code("producer", b"def execute(context, inputs):\n"
        b"    state = context.runtime.read({'kind': 'state_current', 'instance': context.instance})\n"
        b"    return {'value': {'value': state['value']['value']['envelope'], 'sources': state['sources']}}\n")
    producer_body = deepcopy(body)
    producer_body["ports"] = [{"id": "value", "direction": "out", "mode": "value",
                                "cardinality": "one", "type": object_type}]
    producer_body["implementation"]["code"] = producer_code
    producer_body["state"] = {"schema": {"type": "object", "required": ["envelope"],
        "additionalProperties": False, "properties": {"envelope": {}}}, "initial": {"envelope": tagged(initial)}}
    definitions["request"] = publish("request", producer_body)
    definitions["planner"] = publish("planner", triggers.trigger_definition(retained))
    definitions["claim"] = publish("claim", triggers.trigger_claim_definition(retained))
    library = code("library", Path(node_library.__file__).read_bytes())
    for name, operation in [("select", "select"), ("encode", "encode_json"),
                            ("state_object", "object"), ("plan_object", "object"),
                            ("plan_request", "merge"), ("claim_request", "merge")]:
        declaration = node_library.node_definition(library, operation)
        if operation == "merge":
            next(p for p in declaration["ports"] if p["id"] == "value")["type"] = object_type
        definitions[name] = publish(name, declaration)
    sink_body = deepcopy(body)
    sink_body["ports"][1].update(id="input", type={})
    sink_body["ports"][2]["type"] = {}
    sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink_body["implementation"]["code"] = code("sink", b"from pathlib import Path\n"
        b"def execute(context, inputs):\n"
        b"    path = context.runtime.inspect(context.instance)['body']['settings']['sink']\n"
        b"    Path(path).write_bytes(b'delivered')\n"
        b"    return {'value': inputs['input']['value']}\n")
    definitions["sink"] = publish("sink", sink_body)
    planning = {"triggers": [{"kind": "interval", "scope": scope, "id": "clock", "every": 1,
        "start": 0, "missed": "all"} for scope in ["s", "t"]], "now": 5,
        "event_batch": {"changes": [], "cursor": "c", "reset": False},
        "manual_requests": [], "max_occurrences": 1024}
    settings = {"select": {"path": tagged([])}, "sink": {"sink": str(sink)},
        "state_object": {"key": {"kind": "text", "value": "state"}},
        "plan_object": {"key": {"kind": "text", "value": "plan"}}}
    for name, value in [("planning", planning), ("selection", {"occurrence_ids": None})]:
        partial = deepcopy(producer_body)
        partial["ports"][0]["type"] = body["ports"][2]["type"]
        partial["state"]["initial"] = {"envelope": tagged(value)}
        definitions[name] = publish(name, partial)
    edits = [{"kind": "add", "child": {"key": key, "definition": definition,
              "settings": settings.get(key, {})}} for key, definition in definitions.items()]
    for source_name, target, port, order in [
        ("request", "state", "request", 0), ("state", "select", "input", 0),
        ("select", "encode", "input", 0), ("encode", "sink", "input", 0),
        ("state", "state_object", "input", 0), ("state_object", "plan_request", "items", 0),
        ("planning", "plan_request", "items", 1), ("plan_request", "planner", "request", 0),
        ("planner", "plan_object", "input", 0), ("plan_object", "claim_request", "items", 0),
        ("state_object", "claim_request", "items", 1), ("selection", "claim_request", "items", 2),
        ("claim_request", "claim", "request", 0),
    ]:
        edits.append({"kind": "connect", "binding": {
            "source": {"child": source_name, "port": "value"}, "target": {"child": target, "port": port},
            "read": "current", "order": order}})
    nodes = command(runtime, "build", "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
    return {**nodes, "root": root, "code": retained, "producer_code": producer_code}


def edit(runtime, nodes, identity, value):
    command(runtime, identity, "state.compare_set", {"instance": nodes["request"],
        "expected_revision": runtime.inspect(nodes["request"])["body"]["state_revision"],
        "value": {"envelope": tagged(value)}})


def preview(runtime, nodes, child="state"):
    return runtime.evaluate({"node": nodes[child], "port": "value"})


def submission(runtime, nodes, identity):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": nodes["state"], "port": "run"},
        "expected_definition": runtime.inspect(nodes["state"])["body"]["definition"]["revision"],
        "inputs": {}, "parent": None}}


def interval_occurrence(scope, slot):
    # Independently authored wire identity, not a call to due or the proposal node.
    identity = ('{"cause":"slot:%d@%d/1","kind":"interval","scope":"%s","trigger":"clock"}'
                % (slot, slot, scope)).encode()
    return {"id": hashlib.sha256(identity).hexdigest(), "scope": scope, "trigger_id": "clock",
        "kind": "interval", "cause": f"slot:{slot}@{slot}/1", "interval_slot": slot,
        "scheduled_at": {"numerator": slot, "denominator": 1}, "event": None}


def test_composed_cancel_resume_preserves_claims_progress_and_never_delivers(tmp_path):
    sink = tmp_path / "sentinel.bin"
    sink.write_bytes(b"unchanged\x00")
    claimed = interval_occurrence("s", 4)["id"]
    state = {**deepcopy(CHECKPOINT), "claimed": [claimed, "kept"]}
    cancelled = {**state, "cancelled": [["other", "clock"], ["s", "clock"]]}
    other = [interval_occurrence("t", slot) for slot in range(6)]
    with open_workspace(tmp_path) as runtime:
        nodes = graph(runtime, sink, request(state=state))
        before = rows(tmp_path)
        assert before["executions"] == []
        assert preview(runtime, nodes)["value"] == tagged(cancelled)
        assert json.loads(preview(runtime, nodes, "encode")["value"]["value"]) == cancelled
        assert preview(runtime, nodes, "planner")["value"] == tagged({"occurrences": other, "skipped_through": []})
        proposed_claim = preview(runtime, nodes, "claim")["value"]["value"]
        assert proposed_claim == {"occurrences": other, "state": {**cancelled,
            "claimed": sorted([claimed, "kept"] + [item["id"] for item in other]),
            "interval_through": [["s", "clock", 3], ["t", "clock", 5]]}}
        assert preview(runtime, nodes, "sink")["error"]["code"] == "activation_required"
        assert rows(tmp_path) == before
        assert runtime.read({"kind": "state_current", "instance": nodes["request"]})["value"]["value"] == {
            "envelope": tagged(request(state=state))}
        # Only this explicit request edit supplies the cancelled checkpoint for resume.
        edit(runtime, nodes, "resume", request("resume", cancelled))
        before = rows(tmp_path)
        assert preview(runtime, nodes)["value"] == tagged(state)
        expected = [interval_occurrence("s", 5)] + other
        assert preview(runtime, nodes, "planner")["value"] == tagged({"occurrences": expected, "skipped_through": []})
        assert preview(runtime, nodes, "claim")["value"]["value"]["occurrences"] == expected
        assert preview(runtime, nodes, "claim")["value"]["value"]["occurrences"] == expected
        assert rows(tmp_path) == before
        assert before["executions"] == []
        assert sink.read_bytes() == b"unchanged\x00"


def test_retained_originals_survive_edit_failure_recovery_reopen_and_command_replay(tmp_path, monkeypatch):
    calls = []
    original_leaf = Runtime._leaf

    def observed_leaf(runtime, code):
        leaf = original_leaf(runtime, code)

        def execute(context, inputs):
            calls.append((code["sha256"], code["entrypoint"]))
            return leaf(context, inputs)

        return execute

    # Instrument calls while retaining the real loader, source validation and execution.
    monkeypatch.setattr(Runtime, "_leaf", observed_leaf)
    sink = tmp_path / "sentinel.bin"
    sink.write_bytes(b"unchanged")
    retained = []
    with open_workspace(tmp_path) as runtime:
        nodes = graph(runtime, sink, request())
        assert calls == []
        before = rows(tmp_path)
        observation = preview(runtime, nodes, "request")
        expected = preview(runtime, nodes)
        validate_record("Observation", expected)
        assert expected["value"] == tagged(CANCELLED)
        assert rows(tmp_path) == before
        submit = submission(runtime, nodes, "retain-cancel")
        receipt = runtime.invoke(submit)
        assert receipt["disposition"] == "accepted", receipt
        execution = receipt["refs"]["execution"]
        saved = runtime.inspect(execution)
        assert saved["body"]["status"] == "succeeded", saved
        assert saved["body"]["inputs"] == {"request": observation}
        state_source = runtime.read({"kind": "state_current", "instance": nodes["request"]})["sources"][0]
        assert state_source in observation["sources"]
        assert {item["kind"] for item in observation["sources"]} == {"state", "definition"}
        closure = runtime.inspect(saved["body"]["closure"])["body"]
        for child in ("root", "state", "request"):
            snapshot = runtime.inspect(nodes[child])["body"]
            authored = {key: value for key, value in snapshot.items()
                        if key not in {"state", "state_revision", "graph", "graph_revision"}}
            assert closure["nodes"][nodes[child]["object"]]["instance"] == authored
        root = runtime.inspect(nodes["root"])["body"]
        assert closure["nodes"][nodes["root"]["object"]]["definition"]["implementation"] == {
            "kind": "composition", **root["graph"]}
        assert closure["nodes"][nodes["state"]["object"]]["definition"]["implementation"]["code"] == {
            **nodes["code"], "entrypoint": "execute_state"}
        read = {"kind": "execution_output", "execution": execution, "port": "value"}
        assert runtime.read(read) == expected
        assert len(rows(tmp_path)["executions"]) == 1
        assert runtime.read({"kind": "state_current", "instance": nodes["state"]})["value"]["value"] == {}
        code_row = next(row for row in rows(tmp_path)["code"] if row[0] == nodes["code"]["sha256"])
        assert code_row[1] == nodes["code"]["artifact_sha256"]
        assert code_row[2] == Path(triggers.__file__).read_bytes()
        retained.append((submit, receipt, execution, saved, read, expected))

        # A schema-valid semantic refusal is accepted and retained with null outputs.
        invalid = request("pause-private-payload")
        edit(runtime, nodes, "invalid-operation", invalid)
        before = rows(tmp_path)
        assert preview(runtime, nodes)["error"]["code"] == "invalid_selection"
        assert rows(tmp_path) == before
        failed_submit = submission(runtime, nodes, "retain-failure")
        failed_receipt = runtime.invoke(failed_submit)
        assert failed_receipt["disposition"] == "accepted", failed_receipt
        failed_ref = failed_receipt["refs"]["execution"]
        failed = runtime.inspect(failed_ref)
        assert failed["body"]["status"] == "failed"
        assert failed["body"]["outputs"] is None
        assert failed["body"]["inputs"]["request"]["value"] == tagged(invalid)
        assert failed["body"]["error"]["code"] == "invalid_selection"
        assert "private-payload" not in json.dumps(failed["body"]["error"])
        failed_read = {**read, "execution": failed_ref}
        failed_output = runtime.read(failed_read)
        assert failed_output["error"]["code"] == "execution_unsuccessful"
        retained.append((failed_submit, failed_receipt, failed_ref, failed, failed_read, failed_output))

        edit(runtime, nodes, "correct-producer", request("resume", CANCELLED))
        before = rows(tmp_path)
        fresh = preview(runtime, nodes)
        assert fresh["value"] == tagged(CHECKPOINT)
        assert fresh["sources"] != expected["sources"]
        assert rows(tmp_path) == before
        recovery = runtime.invoke(submission(runtime, nodes, "fresh-resume"))
        recovered = runtime.inspect(recovery["refs"]["execution"])["body"]
        assert recovered["status"] == "succeeded"
        assert recovered["outputs"]["value"] == fresh
        assert len(rows(tmp_path)["executions"]) == 3
        assert sink.read_bytes() == b"unchanged"
    with open_workspace(tmp_path) as runtime:
        before, previous_calls = rows(tmp_path), list(calls)
        for submit, receipt, execution, saved, read, output in retained:
            current = runtime.inspect(execution)
            assert current["ref"] == saved["ref"]
            assert current["revision"] == saved["revision"]
            assert current["body"] == saved["body"]
            assert runtime.read(read) == output
            assert runtime.invoke(submit) == receipt
            changed = deepcopy(submit)
            changed["args"]["inputs"] = {"request": tagged(request("resume"))}
            refused = runtime.invoke(changed)
            assert refused["disposition"] == "rejected"
            assert refused["error"]["code"] == "command_conflict"
        assert calls == previous_calls  # Neither the producer nor any leaf was called.
        assert rows(tmp_path) == before
        assert sink.read_bytes() == b"unchanged"


def test_documented_cancel_resume_composition_runs_against_installed_wheel(tmp_path):
    doc = (Path(__file__).parents[1] / "docs/triggers.md").read_text(encoding="utf-8")
    example = doc.split("<!-- trigger-state-example -->", 1)[1].split("```python", 1)[1].split("```", 1)[0]
    result = subprocess.run([sys.executable, "-B", "-c", example], cwd=tmp_path,
                            capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "Cancel/resume proposals retained; caller checkpoint unchanged."
