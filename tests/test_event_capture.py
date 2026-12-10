"""Retained derived observations through installed leaves and real FileStore/SQL."""

from collections import Counter
import hashlib
from pathlib import Path

import pytest

from plaina import events
from plaina.api import detached, encode, validate_record
from plaina.runtime import open_workspace


JSON_TYPE = {"type": "object", "required": ["kind", "value"],
             "properties": {"kind": {"const": "json"}, "value": {}}}
EMPTY_STATE = {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
RAW_REF = {"workspace": "hint-workspace", "object": "draft"}
OTHER_REF = {"workspace": "hint-workspace", "object": "other"}
SELECTOR = {"refs": [RAW_REF], "kinds": ["state"]}
RAW_HINT = {"ref": RAW_REF, "revision": "historical-revision", "kind": "state", "command_id": None}
OLDER_HINT = {"ref": RAW_REF, "revision": "older-revision", "kind": "state", "command_id": "edit"}
HOSTILE_HINT = {"ref": {"workspace": "<script>Ω", "object": "../雪\n${run}"},
                "revision": "\"; DROP TABLE objects; --", "kind": "<img onerror=run()>",
                "command_id": "😀\u202e\n$(run)"}
RAW_BATCH = {"changes": [RAW_HINT, {**RAW_HINT, "ref": OTHER_REF}, OLDER_HINT, RAW_HINT],
             "cursor": "hint-workspace:91", "reset": True}
SELECTED_BATCH = {"changes": [RAW_HINT, OLDER_HINT, RAW_HINT],
                  "cursor": "hint-workspace:91", "reset": True}


def tagged(value):
    return {"kind": "json", "value": detached(value)}


def port(name, direction="out", action=False):
    return {"id": name, "direction": direction, "mode": "action" if action else "value",
            "cardinality": "one", "type": {"type": "null"} if action else detached(JSON_TYPE)}


def records(runtime):
    """Read all durable rows, independently of Runtime's result reporting."""
    with runtime.workspace.read() as connection:
        tables = [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {table: sorted(tuple(row) for row in connection.execute(f'SELECT * FROM "{table}"'))
                for table in tables}


def execution_targets(runtime):
    with runtime.workspace.read() as connection:
        return Counter(row[0] for row in connection.execute(
            "SELECT json_extract(CAST(body AS TEXT), '$.target.node.object') "
            "FROM objects WHERE kind='execution'"))


class Reads:
    """Transparent counters around real selected boundaries, never replacement data."""

    def __init__(self, runtime):
        self.calls = Counter()
        for name in ("inspect", "read", "changes"):
            original = getattr(runtime, name)

            def delegated(*args, _name=name, _original=original, **kwargs):
                self.calls[(_name, encode(list(args)))] += 1
                return _original(*args, **kwargs)

            setattr(runtime, name, delegated)


class Canvas:
    def __init__(self, runtime):
        self.runtime = runtime
        self.serial = 0
        self.producers = set()
        self.root = self.command("composition.create", {"name": "Observations"})["refs"]["composition"]
        installed = Path(events.__file__).read_bytes()
        assert installed == (Path(__file__).resolve().parents[1] / "src/plaina/events.py").read_bytes()
        self.code = self.source(installed.decode("utf-8"))
        assert self.runtime.read({"kind": "capture", "capture": self.code["source"]})["value"]["value"].encode("utf-8") == installed
        self.definitions = {}

    def command(self, op, args):
        self.serial += 1
        result = self.runtime.invoke({"id": f"canvas-{self.serial}", "op": op, "args": args})
        validate_record("Receipt", result)
        assert result["disposition"] == "accepted", result
        return result

    def source(self, source):
        file = self.command("file.create", {"owner": self.root, "relative_path": f"source-{self.serial}.py",
            "content": source, "encoding": "utf-8", "immutable": True})["refs"]["file"]
        capture = self.command("source.capture", {"file": file})["refs"]["capture"]
        return {"source": capture, "sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
                "entrypoint": "execute", "artifact_sha256": self.runtime.describe()["artifact_sha256"]}

    def publish(self, body):
        ref = self.command("definition.put", {"body": body})["refs"]["definition"]
        return {"ref": ref, "revision": self.runtime.inspect(ref)["revision"]}

    def event(self, operation, settings=None, key=None):
        definition = self.publish(events.event_definition(self.code, operation))
        key = key or operation
        self.definitions[key] = definition
        return self.add(key, definition, settings)

    def edit(self, edits):
        return self.command("graph.edit", {"composition": self.root,
            "expected_revision": self.runtime.inspect(self.root)["body"]["graph_revision"], "edits": edits})

    def add(self, key, definition, settings=None, initial=None):
        child = {"key": key, "definition": definition, "settings": settings or {}}
        if initial is not None:
            child["initial_state"] = initial
        return self.edit([{"kind": "add", "child": child}])["refs"][key]

    def connect(self, source, target):
        self.edit([{"kind": "connect", "binding": {"source": {"child": source[0], "port": source[1]},
            "target": {"child": target[0], "port": target[1]}, "order": 0, "read": "current"}}])

    def producer(self, key, value):
        code = self.source('def execute(context, inputs):\n'
            '    observation = context.runtime.read({"kind": "state_current", "instance": context.instance})\n'
            '    observation["value"]["value"] = observation["value"]["value"]["payload"]\n'
            '    return {"value": observation}\n')
        definition = self.publish({"ports": [port("value")], "defaults": {},
            "execution": {"behavior": "read", "effects": ["local_read"]},
            "state": {"schema": {}, "initial": {}}, "implementation": {"kind": "python", "code": code}})
        ref = self.add(key, definition, initial={"payload": value})
        self.producers.add(ref["object"])
        return ref

    def sink(self, path):
        code = self.source('from pathlib import Path\nfrom plaina.api import encode\n'
            'def execute(context, inputs):\n'
            '    path = context.runtime.inspect(context.instance)["body"]["settings"]["path"]\n'
            '    Path(path).write_bytes(encode(inputs["input"]["value"]))\n'
            '    return {"value": inputs["input"]}\n')
        definition = self.publish({"ports": [port("run", "in", True), port("input", "in"), port("value")],
            "defaults": {}, "execution": {"behavior": "explicit", "effects": ["local_commit"]},
            "state": {"schema": {}, "initial": {"note": "original"}},
            "implementation": {"kind": "python", "code": code}})
        return self.add("sink", definition, {"path": str(path)})

    def state(self, ref, value):
        if ref["object"] in self.producers:
            value = {"payload": value}
        return self.command("state.compare_set", {"instance": ref,
            "expected_revision": self.runtime.inspect(ref)["body"]["state_revision"], "value": value})


def submission(runtime, ref, identity, inputs=None):
    return {"id": identity, "op": "execution.submit", "args": {
        "target": {"node": ref, "port": "run"},
        "expected_definition": runtime.inspect(ref)["body"]["definition"]["revision"],
        "inputs": {} if inputs is None else detached(inputs), "parent": None}}


def snapshot_at_run(runtime, snapshot, command_id):
    # The target body/revision comes from a separate pre-run inspection. Only
    # the workspace-wide cursor changes when the reader records its own run.
    with runtime.workspace.read() as connection:
        rows = connection.execute("SELECT seq FROM events WHERE command_id=? AND kind='execution' ORDER BY seq",
                                  (command_id,)).fetchall()
    assert len(rows) == 3  # accepted, running, terminal; read leaves have no dispatch effect.
    return {**snapshot, "cursor": f'{snapshot["ref"]["workspace"]}:{rows[1][0]}'}


def captured(runtime, command, expected, *, inspection=False):
    receipt = runtime.invoke(command)
    validate_record("Receipt", receipt)
    assert receipt["disposition"] == "accepted", receipt
    execution = receipt["refs"]["execution"]
    terminal = runtime.inspect(execution)["body"]
    validate_record("Execution", terminal)
    assert terminal["status"] == "succeeded", terminal
    if inspection:
        expected = snapshot_at_run(runtime, expected, command["id"])
    assert terminal["outputs"]["value"]["value"] == tagged(expected)
    saved = runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})
    assert saved == terminal["outputs"]["value"]
    return receipt, terminal, saved


@pytest.mark.parametrize("operation,inputs,expected", [
    ("select", {"batch": RAW_BATCH, "selector": SELECTOR}, SELECTED_BATCH),
    ("match", {"event": RAW_HINT, "selector": SELECTOR}, True),
    ("match", {"event": {**RAW_HINT, "ref": OTHER_REF}, "selector": SELECTOR}, False),
    ("project", {"event": RAW_HINT, "fields": ["command_id", "revision"]},
        {"command_id": None, "revision": "historical-revision"}),
    ("project", {"event": HOSTILE_HINT, "fields": ["ref", "revision", "kind", "command_id"]}, HOSTILE_HINT),
    ("inspect", None, None),
])
def test_direct_capture_retains_exact_tagged_result_inputs_and_definition(tmp_path, operation, inputs, expected):
    with open_workspace(tmp_path) as runtime:
        canvas = Canvas(runtime)
        target = canvas.producer("target", {"draft": "雪", "nested": [1, None]})
        node = canvas.event(operation)
        definition = canvas.definitions[operation]
        body = runtime.inspect(definition["ref"])["body"]
        names = {"select": ["batch", "selector"], "match": ["event", "selector"],
                 "project": ["event", "fields"], "inspect": ["ref"]}[operation]
        assert body["ports"] == [*[port(name, "in") for name in names], port("value"), port("run", "in", True)]
        assert body["execution"] == {"behavior": "read" if operation == "inspect" else "pure",
                                      "effects": ["local_read"] if operation == "inspect" else []}
        assert body["state"] == EMPTY_STATE
        assert body["defaults"] == {}
        assert body["implementation"]["code"] == {**canvas.code, "entrypoint": "execute_" + operation}
        if operation == "inspect":
            inputs, expected = {"ref": target}, runtime.inspect(target)
        submitted = {name: tagged(value) for name, value in inputs.items()}
        command = submission(runtime, node, "retain", submitted)
        reads = Reads(runtime)
        receipt, terminal, saved = captured(runtime, command, expected, inspection=operation == "inspect")
        assert reads.calls[("read", encode([{"kind": "state_current", "instance": target}]))] == 0
        assert reads.calls[("inspect", encode([target]))] == (1 if operation == "inspect" else 0)
        if operation == "inspect":
            expected = snapshot_at_run(runtime, expected, command["id"])
        assert terminal["definition"] == definition
        assert terminal["inputs"] == {name: {"value": value, "sources": []} for name, value in submitted.items()}
        assert saved["sources"] == [{"kind": "definition", **definition}]
        closure = runtime.inspect(terminal["closure"])["body"]
        assert closure["nodes"][node["object"]]["definition"] == body
        assert runtime.read({"kind": "capture", "capture": canvas.code["source"]})["value"]["value"].encode() == Path(events.__file__).read_bytes()
        # A caller can edit detached return values without changing retained evidence.
        terminal["inputs"].clear()
        saved["value"]["value"] = "edited view"
        submitted.clear()
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["inputs"]
        assert execution_targets(runtime) == Counter({node["object"]: 1})
    with open_workspace(tmp_path) as runtime:
        before = records(runtime)
        reads = Reads(runtime)
        assert runtime.invoke(command) == receipt
        assert reads.calls == Counter()
        retained = runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})
        assert retained["value"] == tagged(expected)
        assert records(runtime) == before


def test_composed_captures_observe_current_values_without_delivery_and_survive_reopen(tmp_path):
    path = tmp_path / "sink.json"
    path.write_bytes(b"sentinel\n")
    with open_workspace(tmp_path) as runtime:
        canvas = Canvas(runtime)
        sink = canvas.sink(path)
        tick = canvas.event("tick")
        checkpoint = runtime.read({"kind": "state_current", "instance": tick})
        request = canvas.producer("request", {"cursor": None, "limit": 64})
        changes = canvas.event("changes")
        selector = {"refs": [sink], "kinds": ["state"]}
        select = canvas.event("select", {"selector": tagged(selector)})
        project = canvas.event("project", {"event": tagged(RAW_HINT), "fields": tagged(["ref", "revision", "kind", "command_id"])})
        match = canvas.event("match", {"selector": tagged(SELECTOR)})
        inspector = canvas.event("inspect", {"ref": tagged(sink)})
        canvas.connect(("request", "value"), ("changes", "request"))
        canvas.connect(("changes", "value"), ("select", "batch"))
        canvas.connect(("project", "value"), ("match", "event"))
        canvas.connect(("select", "value"), ("sink", "input"))
        start = runtime.inspect(sink)["cursor"]
        canvas.state(request, {"cursor": start, "limit": 64})
        edit = canvas.state(sink, {"note": "first"})
        first_snapshot = runtime.inspect(sink)
        first_hint = {"ref": sink, "revision": first_snapshot["body"]["state_revision"],
                      "kind": "state", "command_id": edit["command_id"]}
        before = records(runtime)
        for _ in range(3):
            assert runtime.evaluate({"node": select, "port": "value"})["value"] == tagged({
                "changes": [first_hint], "cursor": first_snapshot["cursor"], "reset": False})
            assert runtime.evaluate({"node": match, "port": "value"})["value"] == tagged(True)
        assert records(runtime) == before
        assert execution_targets(runtime) == Counter()
        assert path.read_bytes() == b"sentinel\n"
        commands, receipts, terminals, outputs = [], [], [], []
        # Save independent expected body/revision immediately before Inspect consumes it.
        for node, expected, identity in [(inspector, first_snapshot, "inspect-first"),
                (project, RAW_HINT, "project-first"), (match, True, "match-first")]:
            command = submission(runtime, node, identity)
            receipt, terminal, saved = captured(runtime, command, expected, inspection=node == inspector)
            commands.append(command)
            receipts.append(receipt)
            terminals.append(terminal)
            outputs.append(saved)
        select_command = submission(runtime, select, "select-first")
        raw_rows = [row for row in records(runtime)["events"] if row[0] > int(start.rsplit(":", 1)[1])]
        expected_raw = {"changes": [{"ref": {"workspace": sink["workspace"], "object": row[1]},
            "revision": row[2], "kind": row[3], "command_id": row[4]} for row in raw_rows],
            "cursor": f'{sink["workspace"]}:{raw_rows[-1][0]}', "reset": False}
        receipt = runtime.invoke(select_command)
        assert receipt["disposition"] == "accepted", receipt
        terminal = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert terminal["status"] == "succeeded", terminal
        consumed = terminal["inputs"]["batch"]["value"]["value"]
        # Select resolves its Changes input before admission. The saved page
        # includes earlier reader occurrences, but cannot include its own run.
        assert consumed == expected_raw
        assert consumed["changes"][1] == first_hint
        own = [hint for hint in consumed["changes"] if hint["command_id"] == "select-first"]
        assert own == []
        persisted_own = [row for row in records(runtime)["events"] if row[4] == "select-first"]
        assert [row[3] for row in persisted_own] == ["closure", "execution", "execution", "execution"]
        assert [row[1] for row in persisted_own[1:]] == [receipt["refs"]["execution"]["object"]] * 3
        expected_selected = {"changes": [first_hint], "cursor": consumed["cursor"], "reset": False}
        saved = runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})
        assert saved["value"] == tagged(expected_selected)
        assert {"kind": "state", "ref": request,
                "revision": runtime.inspect(request)["body"]["state_revision"]} in terminal["inputs"]["batch"]["sources"]
        assert not any(source["ref"] == sink for source in saved["sources"])
        commands.append(select_command)
        receipts.append(receipt)
        terminals.append(terminal)
        outputs.append(saved)
        assert execution_targets(runtime) == Counter({node["object"]: 1 for node in (select, project, match, inspector)})
        assert runtime.read({"kind": "state_current", "instance": tick}) == checkpoint
        assert path.read_bytes() == b"sentinel\n"
        # Change the request through the producer's state cell, without a settings command.
        later_start = runtime.inspect(sink)["cursor"]
        canvas.state(request, {"cursor": later_start, "limit": 64})
        later_edit = canvas.state(sink, {"note": "second", "unicode": "雪"})
        later_snapshot = runtime.inspect(sink)
        later_hint = {"ref": sink, "revision": later_snapshot["body"]["state_revision"],
                      "kind": "state", "command_id": later_edit["command_id"]}
        assert runtime.evaluate({"node": select, "port": "value"})["value"] == tagged({
            "changes": [later_hint], "cursor": later_snapshot["cursor"], "reset": False})
        assert runtime.evaluate({"node": inspector, "port": "value"})["value"] == tagged(later_snapshot)
        captured(runtime, submission(runtime, inspector, "inspect-second"), later_snapshot, inspection=True)
        second = runtime.invoke(submission(runtime, select, "select-second"))
        assert runtime.inspect(second["refs"]["execution"])["body"]["status"] == "succeeded"
        second_saved = runtime.read({"kind": "execution_output", "execution": second["refs"]["execution"], "port": "value"})
        assert second_saved["value"]["value"]["changes"] == [later_hint]
        assert path.read_bytes() == b"sentinel\n"
    with open_workspace(tmp_path) as runtime:
        before = records(runtime)
        reads = Reads(runtime)
        for command, receipt in zip(commands, receipts):
            assert runtime.invoke(command) == receipt
        assert reads.calls == Counter()  # No selected reads, source reads or evaluation on replay.
        assert records(runtime) == before
        for receipt, terminal, output in zip(receipts, terminals, outputs):
            execution = receipt["refs"]["execution"]
            assert runtime.inspect(execution)["body"] == terminal
            assert runtime.read({"kind": "execution_output", "execution": execution, "port": "value"}) == output
        assert runtime.read({"kind": "state_current", "instance": tick}) == checkpoint
        assert path.read_bytes() == b"sentinel\n"
        # A separate authorized sink occurrence resolves a fresh selected batch.
        sink_command = submission(runtime, sink, "deliver-separately")
        delivered = runtime.invoke(sink_command)
        execution = runtime.inspect(delivered["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded", execution
        assert path.read_bytes() == encode(execution["inputs"]["input"]["value"])
        assert execution["inputs"]["input"]["value"]["value"]["changes"] == [later_hint]
        assert execution_targets(runtime)[sink["object"]] == 1


@pytest.mark.parametrize("operation,inputs", [
    ("select", {"batch": RAW_BATCH, "selector": SELECTOR}),
    ("match", {"event": RAW_HINT, "selector": SELECTOR}),
    ("project", {"event": RAW_HINT, "fields": ["revision"]}),
    ("inspect", {"ref": RAW_REF}),
])
@pytest.mark.parametrize("defect,code", [("wrong_tag", "invalid_command"), ("missing", "missing_port")])
def test_input_refusal_precedes_admission(tmp_path, operation, inputs, defect, code):
    with open_workspace(tmp_path) as runtime:
        canvas = Canvas(runtime)
        node = canvas.event(operation)
        submitted = {key: tagged(value) for key, value in inputs.items()}
        first = next(iter(submitted))
        if defect == "missing":
            del submitted[first]
        else:
            submitted[first] = {"kind": "text", "value": "wrong tagged type"}
        before = records(runtime)
        result = runtime.invoke(submission(runtime, node, "refused", submitted))
        assert result["disposition"] == "rejected"
        assert result["error"]["code"] == code
        assert result["refs"] == {}
        assert records(runtime)["executions"] == before["executions"] == []
        assert records(runtime)["events"] == before["events"]


@pytest.mark.parametrize("operation,port_name,invalid,valid,code", [
    ("select", "selector", {"refs": [], "kinds": ["state"]}, SELECTOR, "invalid_selection"),
    ("match", "selector", {"refs": [RAW_REF, RAW_REF], "kinds": ["state"]}, SELECTOR, "invalid_selection"),
    ("project", "fields", ["revision", "revision"], ["revision"], "invalid_selection"),
    ("select", "batch", {**RAW_BATCH, "reset": "false"}, RAW_BATCH, "invalid_selection"),
    ("select", "batch", {**RAW_BATCH, "changes": [RAW_HINT] * 65}, RAW_BATCH, "invalid_selection"),
    ("select", "batch", {**RAW_BATCH, "changes": [{**RAW_HINT, "command_id": "x" * 262144}]}, RAW_BATCH, "size_limit"),
    ("inspect", "ref", {"workspace": "foreign", "object": "missing"}, None, "missing_reference"),
    ("inspect", "ref", "local-missing", None, "capture_missing"),
])
def test_accepted_invalid_operation_keeps_failure_and_recovers_with_new_state(tmp_path, operation, port_name, invalid, valid, code):
    with open_workspace(tmp_path) as runtime:
        canvas = Canvas(runtime)
        target = canvas.producer("target", {"note": "independently inspectable"})
        if operation == "inspect":
            valid = target
            if invalid == "local-missing":
                invalid = {"workspace": target["workspace"], "object": "missing"}
        producer = canvas.producer("request", invalid)
        settings = {"select": {"batch": tagged(RAW_BATCH), "selector": tagged(SELECTOR)},
                    "match": {"event": tagged(RAW_HINT), "selector": tagged(SELECTOR)},
                    "project": {"event": tagged(RAW_HINT), "fields": tagged(["revision"])}, "inspect": {}}[operation]
        settings.pop(port_name, None)
        node = canvas.event(operation, settings)
        canvas.connect(("request", "value"), (operation, port_name))
        failed_command = submission(runtime, node, "invalid-operation")
        receipt = runtime.invoke(failed_command)
        assert receipt["disposition"] == "accepted", receipt
        execution = receipt["refs"]["execution"]
        failed = runtime.inspect(execution)["body"]
        assert failed["status"] == "failed", failed
        assert failed["outputs"] is None
        assert failed["error"]["code"] == code
        assert failed["dispatch"] == "not_dispatched"
        assert failed["inputs"][port_name]["value"] == tagged(invalid)
        assert runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})["error"]
        canvas.state(producer, valid)
        expected = {"select": SELECTED_BATCH, "match": True,
                    "project": {"revision": "historical-revision"}, "inspect": runtime.inspect(target)}[operation]
        captured(runtime, submission(runtime, node, "recovered-operation"), expected, inspection=operation == "inspect")
        assert runtime.inspect(execution)["body"] == failed
        assert execution_targets(runtime) == Counter({node["object"]: 2})
    with open_workspace(tmp_path) as runtime:
        before = records(runtime)
        reads = Reads(runtime)
        assert runtime.invoke(failed_command) == receipt
        assert reads.calls == Counter()
        assert runtime.inspect(execution)["body"] == failed
        assert records(runtime) == before


def test_legacy_value_only_definition_requires_explicit_revision_checked_adoption(tmp_path):
    with open_workspace(tmp_path) as runtime:
        canvas = Canvas(runtime)
        # Authored independently of event_definition: old persisted declarations
        # remain value-only even when the installed module gains a run adapter.
        legacy = {"ports": [port("batch", "in"), port("selector", "in"), port("value")],
            "defaults": {}, "execution": {"behavior": "pure", "effects": []},
            "state": detached(EMPTY_STATE), "implementation": {"kind": "python",
                "code": {**canvas.code, "entrypoint": "execute_select"}}}
        old = canvas.publish(legacy)
        node = canvas.add("legacy", old, {"batch": tagged(RAW_BATCH), "selector": tagged(SELECTOR)})
        old_snapshot = runtime.inspect(old["ref"])
        original_state = runtime.read({"kind": "state_current", "instance": node})
        assert runtime.evaluate({"node": node, "port": "value"})["value"] == tagged(SELECTED_BATCH)
        command = submission(runtime, node, "legacy-run")
        refused = runtime.invoke(command)
        assert refused["error"]["code"] == "missing_port"
        assert execution_targets(runtime) == Counter()
        root = canvas.root
        event_code = canvas.code
    with open_workspace(tmp_path) as runtime:
        assert runtime.inspect(old["ref"]) == old_snapshot
        assert runtime.inspect(node)["body"]["definition"] == old
        before = records(runtime)
        assert runtime.evaluate({"node": node, "port": "value"})["value"] == tagged(SELECTED_BATCH)
        assert runtime.invoke(command) == refused
        assert records(runtime) == before
        body = events.event_definition(event_code, "select")
        receipt = runtime.invoke({"id": "additive-definition", "op": "definition.put", "args": {"body": body}})
        assert receipt["disposition"] == "accepted", receipt
        new_ref = receipt["refs"]["definition"]
        replacement = {"ref": new_ref, "revision": runtime.inspect(new_ref)["revision"]}
        graph_revision = runtime.inspect(root)["body"]["graph_revision"]
        adopt = {"id": "adopt-additive", "op": "graph.edit", "args": {"composition": root,
            "expected_revision": graph_revision, "edits": [{"kind": "adopt", "child": "legacy", "definition": replacement}]}}
        stale = detached(adopt)
        stale["id"] = "stale-adoption"
        stale["args"]["expected_revision"] = "stale"
        assert runtime.invoke(stale)["error"]["code"] == "conflict"
        assert runtime.inspect(node)["body"]["definition"] == old
        assert runtime.invoke(adopt)["disposition"] == "accepted"
        assert runtime.inspect(root)["body"]["children"]["legacy"] == node
        assert runtime.inspect(node)["body"]["definition"] == replacement
        assert runtime.read({"kind": "state_current", "instance": node}) == original_state
        assert runtime.inspect(old["ref"]) == {**old_snapshot, "cursor": runtime.inspect(root)["cursor"]}
        assert runtime.inspect(old["ref"])["body"] == legacy
        captured(runtime, submission(runtime, node, "adopted-capture"), SELECTED_BATCH)
        assert runtime.inspect(old["ref"]) == {**old_snapshot, "cursor": runtime.inspect(root)["cursor"]}
