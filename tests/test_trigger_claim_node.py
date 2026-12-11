"""Checkpoint proposals through retained code, public composition and real storage."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib.metadata
import json
from pathlib import Path
import sqlite3

import pytest

from plaina import node_library, triggers
from plaina.api import ApiError, validate_record
from plaina.runtime import open_workspace
from plaina.serialization import encode_json


EMPTY = {"version": 1, "claimed": [], "cancelled": [], "interval_through": []}
HINT = {"ref": {"workspace": "canvas", "object": "editor"},
        "revision": "r1", "kind": "state", "command_id": "edit-1"}
# Independently authored canonical identity bytes and wire times. No oracle calls
# claim/due, nor computes expected progress from the implementation's proposals.
IDENTITIES = [
    b'{"cause":"slot:0@1/3","kind":"interval","scope":"s","trigger":"a-clock"}',
    b'{"cause":"slot:1@5/6","kind":"interval","scope":"s","trigger":"a-clock"}',
    b'{"cause":"slot:2@4/3","kind":"interval","scope":"s","trigger":"a-clock"}',
    b'{"cause":"a","kind":"manual","scope":"s","trigger":"b-manual"}',
    b'{"cause":"z","kind":"manual","scope":"s","trigger":"b-manual"}',
    b'{"cause":"selected event","event":{"command_id":"edit-1","kind":"state",'
    b'"ref":{"object":"editor","workspace":"canvas"},"revision":"r1"},'
    b'"kind":"event","scope":"s","trigger":"c-event"}',
]
IDS = [hashlib.sha256(wire).hexdigest() for wire in IDENTITIES]


def wire_occurrence(index, time=None, slot=None):
    identity = json.loads(IDENTITIES[index])
    return {"id": IDS[index], "scope": "s", "trigger_id": identity["trigger"],
            "kind": identity["kind"], "cause": identity["cause"],
            "scheduled_at": time, "interval_slot": slot, "event": identity.get("event")}


OCCURRENCES = [
    wire_occurrence(0, {"numerator": 1, "denominator": 3}, 0),
    wire_occurrence(1, {"numerator": 5, "denominator": 6}, 1),
    wire_occurrence(2, {"numerator": 4, "denominator": 3}, 2),
    wire_occurrence(3), wire_occurrence(4), wire_occurrence(5),
]


def planner_request(policy="all"):
    return {"triggers": [
        {"kind": "interval", "id": "a-clock", "scope": "s", "every": {
            "numerator": 1, "denominator": 2}, "start": {"numerator": 1, "denominator": 3},
         "missed": policy},
        {"kind": "manual", "id": "b-manual", "scope": "s"},
        {"kind": "event", "id": "c-event", "scope": "s", "selector": {
            "refs": [HINT["ref"]], "kinds": ["state"]}}],
        "now": {"numerator": 4, "denominator": 3},
        "event_batch": {"changes": [deepcopy(HINT), deepcopy(HINT)], "cursor": "c", "reset": False},
        "state": deepcopy(EMPTY), "manual_requests": [["s", "b-manual", "z"], ["s", "b-manual", "a"]],
        "max_occurrences": 1024}


def request():
    return {"plan": {"occurrences": deepcopy(OCCURRENCES), "skipped_through": []},
            "state": deepcopy(EMPTY), "occurrence_ids": None}


def tagged(value):
    return {"kind": "json", "value": value}


def call(value):
    return triggers.execute_claim(None, {"request": {"value": tagged(value), "sources": []}})


def command(runtime, identity, op, args):
    receipt = runtime.invoke({"id": identity, "op": op, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    return receipt["refs"]


def rows(path):
    # sqlite3's transaction context does not close the native connection.
    with closing(sqlite3.connect(path / ".plaina" / "workspace.sqlite3")) as db:
        names = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        return {name: db.execute('SELECT * FROM "' + name + '" ORDER BY rowid').fetchall()
                for (name,) in names}


def code(runtime, root, name, source):
    file = command(runtime, name + "-file", "file.create", {
        "owner": root, "relative_path": name + ".py", "content": source.decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["file"]
    capture = command(runtime, name + "-capture", "source.capture", {"file": file})["capture"]
    return {"source": capture, "sha256": hashlib.sha256(source).hexdigest(),
            "entrypoint": "execute", "artifact_sha256": runtime.describe()["artifact_sha256"]}


def publish(runtime, name, body):
    ref = command(runtime, name + "-definition", "definition.put", {"body": body})["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def producer(runtime, root, name, initial, output_type):
    source = ("def execute(context, inputs):\n"
              "    state = context.runtime.read({'kind': 'state_current', 'instance': context.instance})\n"
              "    return {'value': {'value': state['value']['value']['envelope'], 'sources': state['sources']}}\n").encode()
    body = {"ports": [{"id": "value", "direction": "out", "mode": "value", "cardinality": "one",
                       "type": output_type}], "defaults": {}, "execution": {"behavior": "pure", "effects": []},
            "state": {"schema": {"type": "object", "required": ["envelope"], "additionalProperties": False,
                                  "properties": {"envelope": {}}}, "initial": {"envelope": initial}},
            "implementation": {"kind": "python", "code": code(runtime, root, name, source)}}
    return publish(runtime, name, body)


def graph(runtime, sink, *, state=None, selection=None, policy="all", supplied=None):
    artifact = runtime.describe()["artifact_sha256"]
    provenance = json.loads(importlib.metadata.distribution("plaina").read_text("direct_url.json"))
    assert artifact == provenance["archive_info"]["hashes"]["sha256"]
    assert artifact is not None, "Tests require the isolated installed candidate wheel"
    root = command(runtime, "root", "composition.create", {"name": "Checkpoint proposal"})["composition"]
    source = Path(triggers.__file__).read_bytes()
    assert source == (Path(__file__).parents[1] / "src" / "plaina" / "triggers.py").read_bytes()
    retained = code(runtime, root, "triggers", source)
    original = deepcopy(retained)
    claim = triggers.trigger_claim_definition(retained)
    assert retained == original
    assert claim["implementation"]["code"]["entrypoint"] == "execute_claim"
    assert claim["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert claim["execution"] == {"behavior": "pure", "effects": []}
    assert [(p["id"], p["direction"], p["mode"], p["cardinality"]) for p in claim["ports"]] == [
        ("run", "in", "action", "one"), ("request", "in", "value", "one"), ("value", "out", "value", "one")]
    assert claim["ports"][0]["type"] == {"type": "null"}
    json_type, object_type = claim["ports"][2]["type"], claim["ports"][1]["type"]
    definitions = {"claim": publish(runtime, "claim", claim)}
    settings = {}
    bindings = []

    def connect(source, target, port, order=0):
        bindings.append({"kind": "connect", "binding": {
            "source": {"child": source, "port": "value"},
            "target": {"child": target, "port": port}, "read": "current", "order": order}})

    library = code(runtime, root, "library", Path(node_library.__file__).read_bytes())
    for operation in ("select", "encode_json", "object", "merge"):
        body = node_library.node_definition(library, operation)
        if operation == "merge":
            # Ordinary merge produces objects; narrow its declaration to wire
            # exactly to the required tagged-object request port.
            next(p for p in body["ports"] if p["id"] == "value")["type"] = object_type
        definitions[operation] = publish(runtime, operation, body)
    settings["select"] = {"path": tagged(["state"])}
    connect("claim", "select", "input")
    connect("select", "encode_json", "input")
    if supplied is None:
        definitions["planner"] = publish(runtime, "planner", triggers.trigger_definition(retained))
        definitions["plan_request"] = producer(runtime, root, "plan_request", tagged(planner_request(policy)), object_type)
        definitions["request"] = producer(runtime, root, "request", tagged({
            "state": deepcopy(EMPTY if state is None else state), "occurrence_ids": selection}), json_type)
        settings["object"] = {"key": {"kind": "text", "value": "plan"}}
        connect("plan_request", "planner", "request")
        connect("planner", "object", "input")
        connect("object", "merge", "items")
        connect("request", "merge", "items", 1)
        connect("merge", "claim", "request")
    else:
        definitions["request"] = producer(runtime, root, "request", supplied, object_type)
        connect("request", "claim", "request")
    sink_source = ("from pathlib import Path\ndef execute(context, inputs):\n"
                   "    path = context.runtime.inspect(context.instance)['body']['settings']['sink']\n"
                   "    with Path(path).open('ab') as stream:\n        stream.write(b'delivered\\n')\n"
                   "    return {'value': inputs['input']['value']}\n").encode()
    sink_body = deepcopy(claim)
    sink_body["ports"][1].update(id="input", type={})
    sink_body["ports"][2]["type"] = {}
    sink_body["execution"] = {"behavior": "explicit", "effects": ["local_commit"]}
    sink_body["implementation"]["code"] = code(runtime, root, "sink", sink_source)
    definitions["sink"] = publish(runtime, "sink", sink_body)
    settings["sink"] = {"sink": str(sink)}
    connect("encode_json", "sink", "input")
    edits = [{"kind": "add", "child": {"key": key, "definition": definition,
                                          "settings": settings.get(key, {})}}
             for key, definition in definitions.items()]
    nodes = command(runtime, "build", "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits + bindings})
    return {**nodes, "root": root, "code": retained}


def edit(runtime, nodes, identity, envelope, child="request"):
    command(runtime, identity, "state.compare_set", {"instance": nodes[child],
        "expected_revision": runtime.inspect(nodes[child])["body"]["state_revision"],
        "value": {"envelope": envelope}})


def preview(runtime, nodes, child="claim"):
    return runtime.evaluate({"node": nodes[child], "port": "value"})


def submission(runtime, nodes, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": nodes["claim"], "port": "run"},
        "expected_definition": runtime.inspect(nodes["claim"])["body"]["definition"]["revision"],
        "inputs": {} if inputs is None else inputs, "parent": None}}


@pytest.fixture(scope="module")
def composed_proposals(tmp_path_factory):
    path = tmp_path_factory.mktemp("trigger-claim-proposals")
    sink = path / "effect-checkpoint.bin"
    sink.write_bytes(b"unchanged\x00checkpoint")
    with open_workspace(path) as runtime:
        # Retain and publish the candidate once; every scenario replaces both
        # complete producer states through public commands before evaluating.
        nodes = graph(runtime, sink)
        assert rows(path)["executions"] == []
        assert sink.read_bytes() == b"unchanged\x00checkpoint"
        yield runtime, nodes, path, sink
        assert rows(path)["executions"] == []
        assert sink.read_bytes() == b"unchanged\x00checkpoint"


@pytest.mark.parametrize("policy,selection,state,chosen,checkpoint", [
    ("all", None, EMPTY, OCCURRENCES,
     {"version": 1, "claimed": sorted(IDS), "cancelled": [], "interval_through": [["s", "a-clock", 2]]}),
    ("coalesce", None, EMPTY, OCCURRENCES[2:],
     {"version": 1, "claimed": sorted(IDS[2:]), "cancelled": [], "interval_through": [["s", "a-clock", 2]]}),
    ("skip", [], EMPTY, [],
     {"version": 1, "claimed": [], "cancelled": [], "interval_through": [["s", "a-clock", 2]]}),
    ("all", [], EMPTY, [], EMPTY),
    ("all", [IDS[5], IDS[0], IDS[3]], EMPTY, [OCCURRENCES[0], OCCURRENCES[3], OCCURRENCES[5]],
     {"version": 1, "claimed": sorted([IDS[0], IDS[3], IDS[5]]), "cancelled": [], "interval_through": [["s", "a-clock", 0]]}),
    ("all", [IDS[0], IDS[1]], {"version": 1, "claimed": [IDS[3], IDS[5]], "cancelled": [],
                              "interval_through": [["s", "a-clock", 0]]}, [OCCURRENCES[1]],
     {"version": 1, "claimed": sorted([IDS[1], IDS[3], IDS[5]]), "cancelled": [], "interval_through": [["s", "a-clock", 1]]}),
    ("all", None, {"version": 1, "claimed": [IDS[3]], "cancelled": [["s", "a-clock"], ["s", "c-event"]],
                   "interval_through": [["s", "a-clock", 9]]}, [OCCURRENCES[4]],
     {"version": 1, "claimed": sorted(IDS[3:5]), "cancelled": [["s", "a-clock"], ["s", "c-event"]],
      "interval_through": [["s", "a-clock", 9]]}),
    ("skip", [], {"version": 1, "claimed": [], "cancelled": [["s", "a-clock"]], "interval_through": []}, [],
     {"version": 1, "claimed": [], "cancelled": [["s", "a-clock"]], "interval_through": []}),
    ("all", None, {"version": 1, "claimed": [IDS[5]], "cancelled": [["s", "b-manual"]],
                   "interval_through": [["s", "a-clock", 9]]}, [],
     {"version": 1, "claimed": [IDS[5]], "cancelled": [["s", "b-manual"]],
      "interval_through": [["s", "a-clock", 9]]}),
])
def test_composed_checkpoint_proposals_are_pure(composed_proposals, policy, selection, state, chosen, checkpoint):
    runtime, nodes, path, sink = composed_proposals
    original = deepcopy((state, selection, chosen, checkpoint))
    identity = hashlib.sha256(encode_json([policy, selection, state])).hexdigest()
    edit(runtime, nodes, "plan-" + identity, tagged(planner_request(policy)), "plan_request")
    edit(runtime, nodes, "claim-" + identity, tagged({
        "state": deepcopy(state), "occurrence_ids": deepcopy(selection)}))
    before = rows(path)
    assert before["executions"] == []
    for _ in range(2):
        observation = preview(runtime, nodes)
        validate_record("Observation", observation)
        assert observation["value"] == tagged({"occurrences": chosen, "state": checkpoint})
        assert json.loads(preview(runtime, nodes, "encode_json")["value"]["value"]) == checkpoint
        observation["value"]["value"]["state"]["claimed"].append("caller mutation")
    assert preview(runtime, nodes, "sink")["error"]["code"] == "activation_required"
    assert rows(path) == before
    assert sink.read_bytes() == b"unchanged\x00checkpoint"
    assert (state, selection, chosen, checkpoint) == original


def test_capture_edit_reopen_and_replay_preserve_exact_original_evidence(tmp_path):
    sink = tmp_path / "effects.bin"
    sink.write_bytes(b"no effects")
    expected = {"occurrences": OCCURRENCES, "state": {
        "version": 1, "claimed": sorted(IDS), "cancelled": [], "interval_through": [["s", "a-clock", 2]]}}
    with open_workspace(tmp_path) as runtime:
        nodes = graph(runtime, sink)
        before = rows(tmp_path)
        current = preview(runtime, nodes)
        request_observation = preview(runtime, nodes, "merge")
        assert current["value"] == tagged(expected)
        assert rows(tmp_path) == before
        submit = submission(runtime, nodes, "capture-proposed-checkpoint")
        receipt = runtime.invoke(submit)
        assert receipt["disposition"] == "accepted", receipt
        execution = receipt["refs"]["execution"]
        saved = runtime.inspect(execution)
        assert saved["body"]["status"] == "succeeded", saved
        assert saved["body"]["target"] == {"node": nodes["claim"], "port": "run"}
        consumed = saved["body"]["inputs"]["request"]
        assert consumed == request_observation
        assert consumed["value"] == tagged(request())
        assert {item["kind"] for item in consumed["sources"]} >= {"definition", "state"}
        for child in ("request", "plan_request"):
            source = runtime.read({"kind": "state_current", "instance": nodes[child]})["sources"][0]
            assert source in consumed["sources"]
        closure = runtime.inspect(saved["body"]["closure"])["body"]
        assert any(node["definition"].get("implementation", {}).get("code") == {
            **nodes["code"], "entrypoint": "execute_claim"} for node in closure["nodes"].values())
        read = {"kind": "execution_output", "execution": execution, "port": "value"}
        output = runtime.read(read)
        assert output == current
        assert output["value"] == tagged(expected)
        after = rows(tmp_path)
        assert len(after["executions"]) == 1
        assert next(row for row in after["code"] if row[0] == nodes["code"]["sha256"])[2] == Path(triggers.__file__).read_bytes()
        edit(runtime, nodes, "newer-supplied-state", tagged({
            "state": expected["state"], "occurrence_ids": None}))
        before = rows(tmp_path)
        fresh = preview(runtime, nodes)
        assert fresh != current
        assert fresh["value"] == tagged({"occurrences": [], "state": expected["state"]})
        assert fresh["sources"] != current["sources"]
        assert rows(tmp_path) == before
        assert runtime.read(read) == output
        assert runtime.inspect(execution)["body"] == saved["body"]
        # Only this explicit test-host action persists a proposed checkpoint.
        checkpoint = tmp_path / "host-checkpoint.json"
        checkpoint.write_bytes(encode_json(expected["state"]))
        restored = json.loads(triggers.encode_state(triggers.decode_state(checkpoint.read_bytes())))
        planned = planner_request()
        planned["state"] = restored
        edit(runtime, nodes, "host-supplies-restored-checkpoint", tagged(planned), "plan_request")
        before = rows(tmp_path)
        assert preview(runtime, nodes, "planner")["value"] == tagged({"occurrences": [], "skipped_through": []})
        assert rows(tmp_path) == before
        assert sink.read_bytes() == b"no effects"
        # Returned observations and inspection are detached from saved evidence.
        deepcopy_output = deepcopy(output)
        output["value"]["value"]["state"]["claimed"].clear()
        assert runtime.read(read) == deepcopy_output
        output = deepcopy_output
    with open_workspace(tmp_path) as runtime:
        before = rows(tmp_path)
        assert runtime.read(read) == output
        assert runtime.inspect(execution)["body"] == saved["body"]
        assert runtime.inspect(execution)["revision"] == saved["revision"]
        # A new state read would now be empty; command replay must not evaluate it.
        assert runtime.invoke(submit) == receipt
        assert rows(tmp_path) == before
        assert len(before["executions"]) == 1
        assert checkpoint.read_bytes() == encode_json(expected["state"])
        assert sink.read_bytes() == b"no effects"


def invalid_requests():
    good = request()
    cases = []
    for field in good:
        value = deepcopy(good)
        del value[field]
        cases.append(("missing-" + field, value))
    for patch in [
        {"extra": "private-payload"}, {"plan": None}, {"plan": {}},
        {"plan": {**good["plan"], "extra": 1}},
        {"state": {}}, {"state": None}, {"state": {**EMPTY, "version": True}},
        {"state": {**EMPTY, "version": 2}}, {"state": {**EMPTY, "claimed": ["a", "a"]}},
        {"state": {**EMPTY, "interval_through": [["s", "i", 0], ["s", "i", 1]]}},
        {"state": {**EMPTY, "cancelled": [["s", "i"], ["s", "i"]]}},
        {"occurrence_ids": {}}, {"occurrence_ids": "private-payload"}, {"occurrence_ids": [True]},
        {"occurrence_ids": [IDS[0], IDS[0]]}, {"occurrence_ids": ["unknown-private-payload"]},
        {"occurrence_ids": [IDS[1]]}, {"occurrence_ids": [IDS[0]] * 1025},
    ]:
        cases.append(("request-" + str(len(cases)), {**deepcopy(good), **patch}))
    for patch in [
        {"id": "0" * 64}, {"kind": "unknown"}, {"kind": []}, {"cause": "private-payload"},
        {"event": HINT}, {"interval_slot": True}, {"interval_slot": -1},
        {"scheduled_at": None}, {"scheduled_at": 1},
        {"scheduled_at": {"numerator": 2, "denominator": 6}},
        {"scheduled_at": {"numerator": True, "denominator": 3}},
        {"scheduled_at": {"numerator": 1, "denominator": True}},
        {"scheduled_at": {"numerator": -1, "denominator": 3}},
        {"scheduled_at": {"numerator": 1, "denominator": 0}},
        {"scheduled_at": {"numerator": 1, "denominator": 3, "extra": 0}},
        {"scope": ""}, {"trigger_id": "x" * 257}, {"extra": "private-payload"},
    ]:
        value = deepcopy(good)
        value["plan"]["occurrences"][0].update(patch)
        cases.append(("occurrence-" + str(len(cases)), value))
    for field in good["plan"]["occurrences"][0]:
        value = deepcopy(good)
        del value["plan"]["occurrences"][0][field]
        cases.append(("missing-occurrence-" + field, value))
    for changes in [
        list(reversed(OCCURRENCES)), [OCCURRENCES[0], OCCURRENCES[0]],
        OCCURRENCES * 172, {},
    ]:
        cases.append(("order-count-" + str(len(cases)), {**deepcopy(good), "plan": {
            "occurrences": changes, "skipped_through": []}}))
    for skips in [None, [["s", "skip"]], [["s", "skip", True]], [["s", "skip", -1]],
                  [["s", "skip", 1], ["s", "skip", 2]], [["s", "a-clock", 2]],
                  [["z", "skip", 1], ["a", "skip", 2]], [["s", str(i), 1] for i in range(257)]]:
        value = deepcopy(good)
        value["plan"]["skipped_through"] = skips
        cases.append(("skips-" + str(len(cases)), value))
    # Later unselected evidence must be checked, rather than filtered first.
    for index, patch in [(5, {"event": {**HINT, "extra": "private-payload"}}),
                         (5, {"event": None}), (5, {"cause": "wrong event cause"}),
                         (5, {"interval_slot": 0}), (3, {"cause": ""}),
                         (3, {"event": HINT}), (3, {"scheduled_at": {"numerator": 0, "denominator": 1}})]:
        value = deepcopy(good)
        value["occurrence_ids"] = [IDS[0]]
        value["plan"]["occurrences"][index].update(patch)
        cases.append(("unselected-" + str(len(cases)), value))
    # Even a correctly rehashed identity cannot legitimize inconsistent cadence.
    value = deepcopy(good)
    row = value["plan"]["occurrences"][2]
    row["scheduled_at"] = {"numerator": 5, "denominator": 3}
    row["cause"] = "slot:2@5/3"
    row["id"] = hashlib.sha256(b'{"cause":"slot:2@5/3","kind":"interval","scope":"s","trigger":"a-clock"}').hexdigest()
    value["occurrence_ids"] = []
    cases.append(("inconsistent-rehashed-cadence", value))
    value = deepcopy(good)
    value["plan"]["occurrences"] = [{**OCCURRENCES[0], "interval_slot": 1,
        "scheduled_at": {"numerator": 0, "denominator": 1}, "cause": "slot:1@0/1",
        "id": hashlib.sha256(b'{"cause":"slot:1@0/1","kind":"interval","scope":"s","trigger":"a-clock"}').hexdigest()}]
    cases.append(("positive-slot-at-zero", value))
    return cases


@pytest.mark.parametrize("name,value", invalid_requests(), ids=lambda v: v if type(v) is str else None)
def test_complete_request_is_rejected_without_mutating_caller(name, value):
    original = deepcopy(value)
    with pytest.raises(ApiError) as refused:
        call(value)
    assert refused.value.error["code"] == "invalid_selection", (name, refused.value.error)
    assert "private-payload" not in json.dumps(refused.value.error)
    assert value == original


def test_runtime_refusals_are_visible_durable_and_recover_with_fresh_submission(tmp_path):
    sink = tmp_path / "effect-checkpoint.bin"
    sink.write_bytes(b"untouched")
    with open_workspace(tmp_path) as runtime:
        nodes = graph(runtime, sink, supplied=tagged(request()))
        failures = []
        for name, value in invalid_requests():
            edit(runtime, nodes, "edit-" + name, tagged(value))
            before = rows(tmp_path)
            assert preview(runtime, nodes)["error"]["code"] == "invalid_selection", name
            assert rows(tmp_path) == before
            submit = submission(runtime, nodes, "submit-" + name)
            receipt = runtime.invoke(submit)
            assert receipt["disposition"] == "accepted", (name, receipt)
            execution = receipt["refs"]["execution"]
            saved = runtime.inspect(execution)["body"]
            assert saved["status"] == "failed", (name, saved)
            assert saved["outputs"] is None
            assert saved["inputs"]["request"]["value"] == tagged(value)
            assert saved["error"]["code"] == "invalid_selection"
            assert "private-payload" not in json.dumps(saved["error"])
            assert runtime.read({"kind": "execution_output", "execution": execution,
                                 "port": "value"})["error"]["code"] == "execution_unsuccessful"
            after = rows(tmp_path)
            assert len(after["executions"]) == len(before["executions"]) + 1
            assert runtime.invoke(submit) == receipt
            assert rows(tmp_path) == after
            assert sink.read_bytes() == b"untouched"
            failures.append((submit, receipt, execution, saved))
        for name, envelope in [("wrong-tag", {"kind": "text", "value": "private-payload"}),
                               ("missing-value", {"kind": "json"})]:
            edit(runtime, nodes, "edit-" + name, envelope)
            before = rows(tmp_path)
            assert preview(runtime, nodes)["error"]["code"] == "invalid_result"
            assert rows(tmp_path) == before
            receipt = runtime.invoke(submission(runtime, nodes, "submit-" + name))
            assert receipt["disposition"] == "rejected"
            assert receipt["error"]["code"] == "invalid_result"
            assert rows(tmp_path)["executions"] == before["executions"]
        binding = {"source": {"child": "request", "port": "value"},
                   "target": {"child": "claim", "port": "request"}, "order": 0, "read": "current"}
        command(runtime, "disconnect-request", "graph.edit", {"composition": nodes["root"],
            "expected_revision": runtime.inspect(nodes["root"])["body"]["graph_revision"],
            "edits": [{"kind": "disconnect", "binding": binding}]})
        before = rows(tmp_path)
        assert preview(runtime, nodes)["error"]["code"] == "missing_port"
        assert rows(tmp_path) == before
        refused = runtime.invoke(submission(runtime, nodes, "missing-input"))
        assert refused["disposition"] == "rejected"
        assert refused["error"]["code"] == "missing_port"
        assert rows(tmp_path)["executions"] == before["executions"]
        command(runtime, "reconnect-request", "graph.edit", {"composition": nodes["root"],
            "expected_revision": runtime.inspect(nodes["root"])["body"]["graph_revision"],
            "edits": [{"kind": "connect", "binding": binding}]})
        edit(runtime, nodes, "correct-request", tagged(request()))
        before = rows(tmp_path)
        assert preview(runtime, nodes)["value"]["value"]["occurrences"] == OCCURRENCES
        assert rows(tmp_path) == before
        recovered = runtime.invoke(submission(runtime, nodes, "fresh-recovery"))
        assert runtime.inspect(recovered["refs"]["execution"])["body"]["status"] == "succeeded"
        for submit, receipt, execution, saved in failures:
            assert runtime.inspect(execution)["body"] == saved
            before = rows(tmp_path)
            assert runtime.invoke(submit) == receipt
            assert rows(tmp_path) == before
        assert sink.read_bytes() == b"untouched"
    with open_workspace(tmp_path) as runtime:
        before = rows(tmp_path)
        for submit, receipt, execution, saved in failures:
            assert runtime.inspect(execution)["body"] == saved
            assert runtime.invoke(submit) == receipt
        assert rows(tmp_path) == before
        assert sink.read_bytes() == b"untouched"


@pytest.mark.parametrize("inputs", [None, {}, {"request": None}, {"request": {}},
    {"request": {"value": tagged({}), "sources": [], "extra": 1}},
    {"request": {"value": tagged({}), "sources": "private-payload"}},
    {"request": {"value": {"kind": "text", "value": "private-payload"}, "sources": []}}])
def test_entrypoint_rejects_malformed_observations(inputs):
    with pytest.raises(ApiError) as refused:
        triggers.execute_claim(None, inputs)
    assert refused.value.error["code"] == "invalid_selection"
    assert "private-payload" not in json.dumps(refused.value.error)


def test_proposed_event_and_checkpoint_are_detached_from_caller_and_later_results():
    value = request()
    value["occurrence_ids"] = [IDS[5]]
    original = deepcopy(value)
    expected = {"occurrences": [OCCURRENCES[5]], "state": {
        "version": 1, "claimed": [IDS[5]], "cancelled": [], "interval_through": []}}
    first = call(value)
    assert first == {"value": tagged(expected)}
    first["value"]["value"]["occurrences"][0]["event"]["ref"]["object"] = "changed-result"
    first["value"]["value"]["state"]["claimed"].clear()
    assert value == original
    assert call(value) == {"value": tagged(expected)}
    value["plan"]["occurrences"][5]["event"]["revision"] = "changed-caller"
    assert call(original) == {"value": tagged(expected)}


@pytest.mark.parametrize("field", ["cause", "scope", "id", "event"])
def test_invalid_unicode_is_refused_at_transformation_boundary(field):
    value = request()
    if field == "event":
        value["plan"]["occurrences"][5]["event"]["revision"] = "private-payload\ud800"
    else:
        value["plan"]["occurrences"][0][field] = "private-payload\ud800"
    with pytest.raises(ApiError) as refused:
        call(value)
    assert refused.value.error["code"] == "invalid_selection"
    assert "private-payload" not in json.dumps(refused.value.error)


def test_input_and_checkpoint_budgets_refuse_whole_transformation():
    deep = None
    for _ in range(65):
        deep = [deep]
    values = [
        {**request(), "extra": "private-payload" * 100000},
        {**request(), "state": {**EMPTY, "claimed": ["x" * 250 + str(i) for i in range(4200)]}},
        {**request(), "state": {**EMPTY, "claimed": [str(i) for i in range(65536)]}},
        {**request(), "state": {**EMPTY, "interval_through": [["s", str(i), 0] for i in range(256)]}},
        {**request(), "extra": deep},
        {**request(), "extra": [None] * 100000},
    ]
    for value, category in zip(values, ["size_limit", "size_limit", "invalid_selection", "invalid_selection",
                                      "size_limit", "size_limit"]):
        original = deepcopy(value)
        with pytest.raises(ApiError) as refused:
            call(value)
        assert refused.value.error["code"] == category
        assert value == original
        assert "private-payload" not in json.dumps(refused.value.error)


def expanding_request():
    # Input is below 1 MiB. The chosen occurrence IDs expand the checkpoint,
    # making the complete output exceed 1 MiB without exceeding State capacity.
    value = request()
    occurrences = []
    for index in range(1024):
        cause = str(index).zfill(4) + "x" * 252
        identity = {"cause": cause, "kind": "manual", "scope": "s", "trigger": "m"}
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        occurrences.append({"id": digest, "scope": "s", "trigger_id": "m", "kind": "manual", "cause": cause,
                            "scheduled_at": None, "interval_slot": None, "event": None})
    value["plan"]["occurrences"] = sorted(occurrences, key=lambda item: item["id"])
    value["state"]["claimed"] = [str(index).zfill(6) + "y" * 194 for index in range(2610)]
    return value


def test_output_budget_is_enforced_after_valid_claim_without_partial_result():
    value = expanding_request()
    encode_json({"value": tagged(value), "sources": []})  # Real input codec admits it.
    with pytest.raises(ApiError) as refused:
        call(value)
    assert refused.value.error["code"] == "size_limit"


def test_retained_output_and_checkpoint_capacity_failures_have_no_partial_outputs(tmp_path):
    sink = tmp_path / "effect-checkpoint.bin"
    sink.write_bytes(b"unchanged checkpoint")
    with open_workspace(tmp_path) as runtime:
        nodes = graph(runtime, sink, supplied=tagged(request()))
        exhausted = request()
        exhausted["state"]["claimed"] = [str(i) for i in range(65536)]
        for name, value, category in [("output-overflow", expanding_request(), "size_limit"),
                                      ("checkpoint-capacity", exhausted, "invalid_selection")]:
            edit(runtime, nodes, "edit-" + name, tagged(value))
            before = rows(tmp_path)
            assert preview(runtime, nodes)["error"]["code"] == category
            assert rows(tmp_path) == before
            submit = submission(runtime, nodes, "submit-" + name)
            receipt = runtime.invoke(submit)
            assert receipt["disposition"] == "accepted", receipt
            saved = runtime.inspect(receipt["refs"]["execution"])["body"]
            assert saved["status"] == "failed", saved
            assert saved["error"]["code"] == category
            assert saved["outputs"] is None
            assert saved["inputs"]["request"]["value"] == tagged(value)
            after = rows(tmp_path)
            assert len(after["executions"]) == len(before["executions"]) + 1
            assert runtime.invoke(submit) == receipt
            assert rows(tmp_path) == after
            assert sink.read_bytes() == b"unchanged checkpoint"
