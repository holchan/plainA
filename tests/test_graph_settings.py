"""Atomic authored settings, real retained code, execution evidence and recovery."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import sys
from threading import Barrier, Event
from types import ModuleType, SimpleNamespace

import pytest

from plaina import text
from plaina.api import (ApiError, INTERFACE_SHA256, MAX_BYTES, _DEFS, decode,
                        detached, encode, require_capabilities, validate_record)
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from test_graph_edits import (OUTPUT_SOURCE, disconnect, effects, instance_states,
                              records, request, route)
from test_runtime import (EMPTY_STATE, add, binding, command, definition, edit,
                          page, port, put, saved, submit)


def literal(value):
    return {"kind": "text", "value": value}


def settings(child, value):
    return {"kind": "settings", "child": child, "settings": value}


def program(runtime, sink, pause_source=None):
    """Publish the package's actual Text/Join/Template through retained File commands."""
    assert isinstance(runtime.sources, FileStore)
    owner = page(runtime)
    source = Path(text.__file__).read_bytes()
    file = command(runtime, "file.create", {"owner": owner, "relative_path": "text.py",
        "content": source.decode("utf-8"), "encoding": "utf-8", "immutable": True})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    assert runtime.read({"kind": "capture", "capture": capture})["value"] == literal(source.decode("utf-8"))
    code = {"source": capture, "sha256": hashlib.sha256(source).hexdigest(),
        "entrypoint": "plaina.text:text", "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64}
    definitions = {operation: put(runtime, text_definition(code, operation))
                   for operation in ("text", "join", "template")}
    output = definition(runtime, runtime.sources, OUTPUT_SOURCE,
        [port("run", "in", action=True), port("input", "in"), port("value")],
        "explicit", ["local_commit"])
    children = [add(key, definitions["text"], initial={"text": value})["child"]
                for key, value in (("a", "alpha"), ("b", "beta"))]
    children += [add("join", definitions["join"], {"separator": "|", "obsolete": ["remove"]})["child"],
        add("template", definitions["template"], {"pattern": literal("[$name]"),
            "values": {"kind": "json", "value": {"name": "old"}}, "obsolete": True})["child"],
        add("output", output, {"sink": str(sink), "input": literal("before 🧭")})["child"]]
    actions = [route("write", "$entry", "output")]
    if pause_source is not None:
        pause = definition(runtime, runtime.sources, pause_source,
                           [port("run", "in", action=True)], "explicit")
        children.append(add("pause", pause)["child"])
        actions = [route("pause", "$entry", "pause"), route("write", "pause", "output")]
    declaration = put(runtime, {"ports": [port("run", "in", action=True), port("value")],
        "defaults": {}, "state": EMPTY_STATE,
        "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "composition", "children": children,
            "bindings": [binding((key, "value"), ("join", "parts"), order)["binding"]
                         for order, key in enumerate(("a", "b"))],
            "actions": actions, "exposed": {"value": [{
                "source": {"child": "output", "port": "value"}, "read": "result", "gate": None}]}}})
    node = edit(runtime, owner, [add("program", declaration)])["refs"]["program"]
    return owner, node, runtime.inspect(node)["body"]["children"]


def preview(runtime, child):
    return runtime.evaluate({"node": child, "port": "value"})


def authored(runtime, node, key):
    return next(child for child in runtime.inspect(node)["body"]["graph"]["children"] if child["key"] == key)


def canonical(runtime):
    """Read every canonical SQLite table, including rejected-command evidence."""
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        tables = [row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {table: sorted(db.execute(f'SELECT * FROM "{table}"').fetchall()) for table in tables}


def assert_only_rejection(before, after, rejected, receipt):
    for table in before.keys() - {"commands", "receipts"}:
        assert after[table] == before[table], table
    fingerprint = hashlib.sha256(encode(rejected)).hexdigest()
    assert after["commands"] == sorted(before["commands"] + [(rejected["id"], fingerprint)])
    assert after["receipts"] == sorted(before["receipts"] + [(rejected["id"], fingerprint, encode(receipt))])


def test_add_then_settings_preserves_command_fingerprint_and_replay_after_reopen(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.txt"
    with open_workspace(workspace) as runtime:
        _, node, children = program(runtime, sink)
        join = runtime.inspect(children["join"])["body"]["definition"]
        selected = request(runtime, node, [
            add("another_join", join, {"separator": "original"}),
            settings("another_join", {"separator": " 🧭 "}),
            binding(("a", "value"), ("another_join", "parts"), 0),
            binding(("b", "value"), ("another_join", "parts"), 1),
        ], "add-corrected-join")
        original = detached(selected)
        before = effects(runtime)
        receipt = runtime.invoke(selected)
        assert receipt["disposition"] == "accepted", receipt
        assert selected == original
        added = receipt["refs"]["another_join"]
        assert authored(runtime, node, "another_join")["settings"] == {"separator": " 🧭 "}
        assert runtime.inspect(added)["body"]["settings"] == {"separator": " 🧭 "}
        assert preview(runtime, added)["value"] == literal("alpha 🧭 beta")
        assert effects(runtime) == before
        accepted = canonical(runtime)
        assert runtime.invoke(original) == receipt
        assert canonical(runtime) == accepted
        fingerprint = hashlib.sha256(encode(original)).hexdigest()
        assert (original["id"], fingerprint) in accepted["commands"]
        assert (original["id"], fingerprint, encode(receipt)) in accepted["receipts"]
        # Caller-owned nested declarations cannot alter the committed graph.
        selected["args"]["edits"][0]["child"]["settings"]["separator"] = "caller mutation"
        selected["args"]["edits"][1]["settings"]["separator"] = "caller mutation"
        assert canonical(runtime) == accepted
        assert not sink.exists()
    with open_workspace(workspace) as runtime:
        before = canonical(runtime)
        assert runtime.invoke(original) == receipt
        assert canonical(runtime) == before == accepted
        assert runtime.inspect(node)["body"]["children"]["another_join"] == added
        assert preview(runtime, added)["value"] == literal("alpha 🧭 beta")
        conflicting = detached(original)
        conflicting["args"]["edits"][1]["settings"]["separator"] = "different request"
        assert runtime.invoke(conflicting)["error"]["code"] == "command_conflict"
        assert canonical(runtime) == before
        assert not sink.exists()


def test_add_then_settings_with_later_invalid_edit_retains_rejection_and_recovers(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.txt"
    with open_workspace(workspace) as runtime:
        _, node, children = program(runtime, sink)
        join = runtime.inspect(children["join"])["body"]["definition"]
        selected = request(runtime, node, [
            add("another_join", join, {"separator": "original"}),
            settings("another_join", {"separator": "replacement β"}),
            settings("missing", {}),
        ], "refused-add-settings")
        original = detached(selected)
        before = canonical(runtime)
        receipt = runtime.invoke(selected)
        assert selected == original
        assert receipt["disposition"] == "rejected", receipt
        assert receipt["error"]["code"] == "missing_reference", receipt
        assert receipt["error"]["refs"] == [node]
        assert_only_rejection(before, canonical(runtime), original, receipt)
        rejected = canonical(runtime)
        assert runtime.invoke(original) == receipt
        assert canonical(runtime) == rejected
        assert not sink.exists()
    with open_workspace(workspace) as runtime:
        assert canonical(runtime) == rejected
        assert runtime.invoke(original) == receipt
        assert canonical(runtime) == rejected
        corrected = detached(original)
        corrected["args"]["edits"].pop()
        assert runtime.invoke(corrected)["error"]["code"] == "command_conflict"
        assert canonical(runtime) == rejected
        corrected["id"] = "fresh-add-settings"
        fresh = runtime.invoke(corrected)
        assert fresh["disposition"] == "accepted", fresh
        assert authored(runtime, node, "another_join")["settings"] == {"separator": "replacement β"}
        assert runtime.inspect(fresh["refs"]["another_join"])["body"]["settings"] == {
            "separator": "replacement β"}
        current = canonical(runtime)
        assert set(rejected["commands"]) <= set(current["commands"])
        assert set(rejected["receipts"]) <= set(current["receipts"])
        assert runtime.invoke(original) == receipt
        assert canonical(runtime) == current
        assert not sink.exists()


def test_replace_preview_reset_and_nested_copy_preserve_identity_state_and_no_effects(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.txt"
    with open_workspace(workspace) as runtime:
        owner, node, children = program(runtime, sink)
        # Settings must preserve an independently renamed child and changed state.
        command(runtime, "object.rename", {"target": children["join"], "name": "Readable join",
            "expected_revision": runtime.inspect(children["join"])["body"]["metadata_revision"]})
        command(runtime, "state.compare_set", {"instance": children["a"],
            "expected_revision": "s0", "value": {"text": "α"}})
        refs = {"owner": owner, "program": node, **children}
        states = instance_states(runtime, refs)
        snapshots = {key: runtime.inspect(ref)["body"] for key, ref in refs.items()}
        original = runtime.inspect(node)["body"]["graph"]
        replacement = {"pattern": literal("Hello ${name} — $$"),
                       "values": {"kind": "json", "value": {"name": "世界"}}}
        edits = [settings("join", {"separator": " 🧭\n"}), settings("template", replacement)]
        selected = request(runtime, node, edits, "correct-settings")
        before = effects(runtime)
        receipt = runtime.invoke(selected)
        assert receipt["error"] is None, receipt
        # Public command and inspection results cannot alias caller-owned objects.
        selected["args"]["edits"][0]["settings"]["separator"] = "caller mutation"
        replacement["values"]["value"]["name"] = "caller mutation"
        detached_body = runtime.inspect(children["template"])["body"]
        detached_body["settings"]["values"]["value"]["name"] = "inspection mutation"
        assert preview(runtime, children["join"])["value"] == literal("α 🧭\nbeta")
        assert preview(runtime, children["template"])["value"] == literal("Hello 世界 — $")
        expected_template = {"pattern": literal("Hello ${name} — $$"),
                             "values": {"kind": "json", "value": {"name": "世界"}}}
        assert authored(runtime, node, "join")["settings"] == {"separator": " 🧭\n"}
        assert authored(runtime, node, "template")["settings"] == expected_template
        assert runtime.inspect(children["join"])["body"]["settings"] == {"separator": " 🧭\n"}
        assert runtime.inspect(children["template"])["body"]["settings"] == expected_template
        for key, ref in children.items():
            body = runtime.inspect(ref)["body"]
            if key in ("join", "template"):
                assert {k: v for k, v in body.items() if k != "settings"} == {
                    k: v for k, v in snapshots[key].items() if k != "settings"}
            else:
                assert body == snapshots[key]
        final = runtime.inspect(node)["body"]
        assert final["children"] == children
        assert final["graph"]["bindings"] == original["bindings"]
        assert final["graph"]["actions"] == original["actions"]
        assert final["graph"]["exposed"] == original["exposed"]
        assert instance_states(runtime, refs) == states
        assert effects(runtime) == before
        assert not sink.exists()
        enclosing = runtime.inspect(owner)["body"]
        assert authored(runtime, owner, "program")["definition"] == final["definition"]
        assert runtime.inspect(enclosing["definition"]["ref"])["body"]["implementation"] == enclosing["graph"]
        # Place the revised *enclosing* definition, traversing both ownership links.
        copy_owner = page(runtime)
        copy = edit(runtime, copy_owner, [add("copy", enclosing["definition"])])["refs"]["copy"]
        copy_program = runtime.inspect(copy)["body"]["children"]["program"]
        copy_children = runtime.inspect(copy_program)["body"]["children"]
        assert copy != owner and copy_program != node
        assert all(copy_children[key] != ref for key, ref in children.items())
        assert preview(runtime, copy_children["join"])["value"] == literal("alpha 🧭\nbeta")
        assert preview(runtime, copy_children["template"])["value"] == literal("Hello 世界 — $")
        # Authored initial state is preserved; live state is not copied as settings.
        assert runtime.read({"kind": "state_current", "instance": copy_children["a"]})["value"]["value"] == {"text": "alpha"}
        before = effects(runtime)
        edit(runtime, node, [settings("join", {}), settings("template", {})])
        assert authored(runtime, node, "join")["settings"] == {}
        assert authored(runtime, node, "template")["settings"] == {}
        assert runtime.inspect(children["join"])["body"]["settings"] == {"separator": ""}
        assert runtime.inspect(children["template"])["body"]["settings"] == {}
        assert preview(runtime, children["join"])["value"] == literal("αbeta")
        assert preview(runtime, children["template"])["error"]["code"] == "missing_port"
        assert preview(runtime, copy_children["template"])["value"] == literal("Hello 世界 — $")
        assert instance_states(runtime, refs) == states
        assert effects(runtime) == before
        final = runtime.inspect(node)["body"]
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(node)["body"] == final
        assert instance_states(runtime, refs) == states
        assert preview(runtime, children["join"])["value"] == literal("αbeta")
        assert preview(runtime, children["template"])["error"]["code"] == "missing_port"
        assert not sink.exists()


def test_bound_input_shadows_settings_until_atomic_disconnect_and_replacement(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        _, node, children = program(runtime, tmp_path / "sink.txt")
        wire = binding(("a", "value"), ("template", "pattern"))
        edit(runtime, node, [wire])
        value = {"pattern": literal("corrected $name"), "values": {"kind": "json", "value": {"name": "β"}}}
        before = effects(runtime)
        edit(runtime, node, [settings("template", value)])
        assert preview(runtime, children["template"])["value"] == literal("alpha")
        assert runtime.inspect(children["template"])["body"]["settings"] == value
        value["pattern"] = literal("fallback ${name}!")
        edit(runtime, node, [settings("template", value), disconnect(wire["binding"])])
        assert authored(runtime, node, "template")["settings"] == value
        assert preview(runtime, children["template"])["value"] == literal("fallback β!")
        assert effects(runtime) == before


@pytest.mark.parametrize("settings_first", [False, True])
@pytest.mark.parametrize("overrides", [{}, {"separator": "override 🧭"}])
def test_settings_and_adoption_use_final_defaults_without_resetting_state(tmp_path, settings_first, overrides):
    with open_workspace(tmp_path / "workspace") as runtime:
        owner, node, children = program(runtime, tmp_path / "sink.txt")
        current = runtime.inspect(children["join"])["body"]["definition"]
        body = runtime.inspect(current["ref"])["body"]
        body["defaults"] = {"separator": "default β", "new_default": {"nested": True}}
        replacement = put(runtime, body)
        adoption = {"kind": "adopt", "child": "join", "definition": replacement}
        changes = [settings("join", overrides), adoption] if settings_first else [adoption, settings("join", overrides)]
        refs = {"owner": owner, "program": node, **children}
        states = instance_states(runtime, refs)
        before = effects(runtime)
        edit(runtime, node, changes)
        assert authored(runtime, node, "join")["settings"] == overrides
        assert authored(runtime, node, "join")["definition"] == replacement
        effective = {"separator": "default β", "new_default": {"nested": True}, **overrides}
        assert runtime.inspect(children["join"])["body"]["settings"] == effective
        expected = "alphaoverride 🧭beta" if overrides else "alphadefault βbeta"
        assert preview(runtime, children["join"])["value"] == literal(expected)
        assert runtime.inspect(node)["body"]["children"] == children
        assert instance_states(runtime, refs) == states
        assert effects(runtime) == before


def test_settings_on_composition_preserve_owned_descendants(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        owner, node, children = program(runtime, tmp_path / "sink.txt")
        original = runtime.inspect(node)["body"]
        before = effects(runtime)
        edit(runtime, owner, [settings("program", {"configuration": ["nested", "🧭"]})])
        current = runtime.inspect(node)["body"]
        assert current["settings"] == {"configuration": ["nested", "🧭"]}
        assert {k: v for k, v in current.items() if k != "settings"} == {
            k: v for k, v in original.items() if k != "settings"}
        assert current["children"] == children
        assert effects(runtime) == before


def output_execution(runtime, root_receipt):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        child_id, = db.execute("SELECT child FROM slots WHERE parent=? AND edge='write'",
                              (root_receipt["refs"]["execution"]["object"],)).fetchone()
    ref = runtime.workspace.ref(child_id)
    return ref, runtime.inspect(ref)["body"]


def test_literal_results_and_consumed_evidence_survive_edit_replay_and_reopen(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.txt"
    with open_workspace(workspace) as runtime:
        _, node, children = program(runtime, sink)
        first = submit(runtime, node, "before-settings")
        old_ref, old_execution = output_execution(runtime, first)
        old_output = saved(runtime, first)
        old_closure = runtime.inspect(old_execution["closure"])["body"]
        assert old_execution["inputs"]["input"]["value"] == literal("before 🧭")
        assert old_output["value"] == literal("before 🧭")
        assert sink.read_bytes() == "before 🧭\n".encode("utf-8")
        accepted = request(runtime, node, [settings("output", {
            "sink": str(sink), "input": literal("after 世界")})], "replace-literal")
        before = effects(runtime)
        receipt = runtime.invoke(accepted)
        assert receipt["error"] is None, receipt
        assert effects(runtime) == before
        assert sink.read_bytes() == "before 🧭\n".encode("utf-8")
        second = submit(runtime, node, "after-settings")
        new_ref, new_execution = output_execution(runtime, second)
        assert new_ref != old_ref
        assert new_execution["inputs"]["input"]["value"] == literal("after 世界")
        assert saved(runtime, second)["value"] == literal("after 世界")
        assert saved(runtime, first) == old_output
        assert runtime.inspect(old_ref)["body"] == old_execution
        assert runtime.inspect(old_execution["closure"])["body"] == old_closure
        assert old_closure["nodes"][children["output"]["object"]]["instance"]["settings"]["input"] == literal("before 🧭")
        assert sink.read_bytes() == "before 🧭\nafter 世界\n".encode("utf-8")
    with open_workspace(workspace) as runtime:
        assert saved(runtime, first) == old_output
        assert runtime.inspect(old_ref)["body"] == old_execution
        assert runtime.inspect(old_execution["closure"])["body"] == old_closure
        assert runtime.inspect(new_ref)["body"] == new_execution
        before = canonical(runtime)
        assert runtime.invoke(accepted) == receipt
        assert canonical(runtime) == before
        assert sink.read_bytes() == "before 🧭\nafter 世界\n".encode("utf-8")
        reused = detached(accepted)
        reused["args"]["edits"][0]["settings"]["input"] = literal("conflicting")
        assert runtime.invoke(reused)["error"]["code"] == "command_conflict"
        assert canonical(runtime) == before


def boundary(monkeypatch, name):
    entered, release = Event(), Event()
    module = ModuleType(name)

    def pause():
        entered.set()
        assert release.wait(10), "test did not release the leaf boundary"

    module.pause = pause
    monkeypatch.setitem(sys.modules, name, module)
    return entered, release


def test_accepted_closure_resolves_old_literal_after_settings_edit(tmp_path, monkeypatch):
    entered, release = boundary(monkeypatch, "settings_running_boundary")
    source = 'from settings_running_boundary import pause\ndef execute(context, inputs):\n    pause()\n    return {}\n'
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.txt"
    with open_workspace(workspace) as runtime:
        _, node, children = program(runtime, sink, source)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(submit, runtime, node, "captured-settings")
            try:
                assert entered.wait(10), "accepted composition did not reach pause"
                assert len(records(runtime, "executions")["executions"]) == 2
                before = effects(runtime)
                edit(runtime, node, [settings("output", {"sink": str(sink), "input": literal("new literal β")})])
                assert effects(runtime) == before
                assert not sink.exists()
                # Direct public inspection remains a current observation.
                assert runtime.inspect(children["output"])["body"]["settings"]["input"] == literal("new literal β")
            finally:
                release.set()
            first = future.result(timeout=10)
        child_ref, child = output_execution(runtime, first)
        assert child["status"] == "succeeded", child
        assert child["inputs"]["input"]["value"] == literal("before 🧭")
        closure = runtime.inspect(child["closure"])["body"]
        assert closure["nodes"][children["output"]["object"]]["instance"]["settings"]["input"] == literal("before 🧭")
        old_output = saved(runtime, first)
        assert old_output["value"] == literal("before 🧭")
        assert sink.read_bytes() == "before 🧭\n".encode("utf-8")
        second = submit(runtime, node, "new-settings-root")
        _, new_child = output_execution(runtime, second)
        assert new_child["inputs"]["input"]["value"] == literal("new literal β")
        assert saved(runtime, second)["value"] == literal("new literal β")
        assert sink.read_bytes() == "before 🧭\nnew literal β\n".encode("utf-8")
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(child_ref)["body"] == child
        assert runtime.inspect(child["closure"])["body"] == closure
        assert saved(runtime, first) == old_output
        assert sink.read_bytes() == "before 🧭\nnew literal β\n".encode("utf-8")


def test_root_admission_refuses_settings_changed_during_input_resolution(tmp_path, monkeypatch):
    entered, release = boundary(monkeypatch, "settings_resolution_boundary")
    source = '''
from settings_resolution_boundary import pause
def execute(context, inputs):
    pause()
    return {"value": inputs["input"]}
'''
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.txt"
    with open_workspace(workspace) as runtime:
        _, node, children = program(runtime, sink)
        upstream = definition(runtime, runtime.sources, source, [port("input", "in"), port("value")])
        edit(runtime, node, [add("upstream", upstream, {"input": literal("stale literal")}),
                             binding(("upstream", "value"), ("output", "input"))])
        target = children["output"]
        selected = {"id": "stale-resolution", "op": "execution.submit", "args": {
            "target": {"node": target, "port": "run"}, "expected_definition":
                runtime.inspect(target)["body"]["definition"]["revision"], "inputs": {}, "parent": None}}
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(runtime.invoke, selected)
            try:
                assert entered.wait(10), "root resolution did not reach boundary"
                assert records(runtime, "executions")["executions"] == []
                before = effects(runtime)
                edit(runtime, node, [settings("upstream", {"input": literal("fresh literal")})])
                assert effects(runtime) == before
            finally:
                release.set()
            receipt = future.result(timeout=10)
        assert receipt["disposition"] == "rejected", receipt
        assert receipt["error"]["code"] == "conflict"
        assert records(runtime, "executions", "slots") == {"executions": [], "slots": []}
        assert not sink.exists()
        before = canonical(runtime)
        assert runtime.invoke(selected) == receipt
        assert canonical(runtime) == before
        corrected = submit(runtime, target, "fresh-resolution")
        assert saved(runtime, corrected)["value"] == literal("fresh literal")
        assert sink.read_bytes() == b"fresh literal\n"
    with open_workspace(workspace) as runtime:
        before = canonical(runtime)
        assert runtime.invoke(selected) == receipt
        assert canonical(runtime) == before
        assert sink.read_bytes() == b"fresh literal\n"


@pytest.mark.parametrize("failure", ["stale", "missing", "descendant", "later_missing", "invalid_graph", "retained_state"])
def test_refused_settings_batch_preserves_all_records_except_rejection_evidence(tmp_path, failure):
    with open_workspace(tmp_path / "workspace") as runtime:
        _, node, children = program(runtime, tmp_path / "sink.txt")
        changes = [settings("join", {"separator": "corrected"})]
        expected = "missing_reference"
        if failure == "missing":
            changes = [settings("unknown", {})]
        elif failure == "descendant":
            # The selector is a direct child key, never an object ref or path.
            changes = [settings("program/join", {})]
        elif failure == "later_missing":
            changes += [settings("unknown", {})]
        elif failure == "invalid_graph":
            changes += [binding(("unknown", "value"), ("join", "parts"))]
            expected = "invalid_declaration"
        elif failure == "retained_state":
            changes += [{"kind": "adopt", "child": "a", "definition":
                         runtime.inspect(children["join"])["body"]["definition"]}]
            expected = "invalid_state"
        selected = request(runtime, node, changes, "refused-settings")
        if failure == "stale":
            selected["args"]["expected_revision"] = "stale"
            expected = "conflict"
        before = canonical(runtime)
        receipt = runtime.invoke(selected)
        assert receipt["disposition"] == "rejected", receipt
        assert receipt["error"]["code"] == expected, receipt
        assert_only_rejection(before, canonical(runtime), selected, receipt)
        failed_evidence = canonical(runtime)
        assert runtime.invoke(selected) == receipt
        assert canonical(runtime) == failed_evidence
        edit(runtime, node, [settings("join", {"separator": "fresh β"})])
        assert preview(runtime, children["join"])["value"] == literal("alphafresh βbeta")
        assert runtime.invoke(selected) == receipt
        current = canonical(runtime)
        assert set(failed_evidence["receipts"]) <= set(current["receipts"])
        assert set(failed_evidence["commands"]) <= set(current["commands"])


def test_competing_settings_edits_commit_exactly_one_changed_revision(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        _, node, children = program(runtime, tmp_path / "sink.txt")
        selected = [request(runtime, node, [settings("join", {"separator": value})], f"race-{i}")
                    for i, value in enumerate(("one", "two"))]
        start = Barrier(2)

        def invoke(value):
            start.wait(timeout=10)
            return runtime.invoke(value)

        before = effects(runtime)
        states = instance_states(runtime, children)
        with ThreadPoolExecutor(max_workers=2) as executor:
            receipts = list(executor.map(invoke, selected))
        winners = [i for i, receipt in enumerate(receipts) if receipt["error"] is None]
        assert len(winners) == 1, receipts
        winner = winners[0]
        assert receipts[1 - winner]["error"]["code"] == "conflict"
        expected = {"separator": "one" if winner == 0 else "two"}
        assert authored(runtime, node, "join")["settings"] == expected
        assert runtime.inspect(children["join"])["body"]["settings"] == expected
        assert instance_states(runtime, children) == states
        assert effects(runtime) == before


@pytest.mark.parametrize("malformed,code", [
    ({"kind": "settings", "child": "join"}, "invalid_command"),
    ({"kind": "settings", "settings": {}}, "invalid_command"),
    (settings("", {}), "invalid_command"),
    (settings({"object": "join"}, {}), "invalid_command"),
    (settings("join", []), "invalid_command"),
    (settings("join", None), "invalid_command"),
    ({**settings("join", {}), "patch": True}, "invalid_command"),
    (settings("join", {"secret-marker": float("nan")}), "invalid_command"),
    (settings("join", {"secret-marker": {1, 2}}), "invalid_command"),
    (settings("join", {"secret-marker": "x" * MAX_BYTES}), "size_limit"),
    (settings("join", {"secret-marker": "\ud800"}), "invalid_utf8"),
])
def test_settings_validation_is_sanitized_and_publishes_no_records(tmp_path, malformed, code):
    with open_workspace(tmp_path / "workspace") as runtime:
        _, node, _ = program(runtime, tmp_path / "sink.txt")
        selected = request(runtime, node, [malformed], "malformed-settings")
        before = canonical(runtime)
        receipt = runtime.invoke(selected)
        assert receipt["error"]["code"] == code, receipt
        assert "secret-marker" not in str(receipt)
        assert canonical(runtime) == before


def test_settings_capability_pins_and_strict_json_contract(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        assert INTERFACE_SHA256 == hashlib.sha256(encode(_DEFS)).hexdigest()
        negotiated = require_capabilities(runtime, INTERFACE_SHA256, ["graph.edit"], graph_edits=["settings"])
        for prior in ("e30c041e48703339a64c84fc817d5ed79d9ce14004eb0f98ff8e048f7c88dfa3",
                      "932583682574417ee4ad977c5a9596461cb6e8ad76b08d612eb823ab8111edc2"):
            assert require_capabilities(runtime, prior, ["graph.edit"], graph_edits=["settings"]) == negotiated
            old_host = SimpleNamespace(describe=lambda: {"interface_sha256": prior,
                "operations": ["graph.edit"], "capabilities": {"graph_edits": ["adopt"]}})
            with pytest.raises(ApiError) as error:
                require_capabilities(old_host, prior, graph_edits=["settings"])
            assert error.value.error["code"] == "unsupported_operation"
        value = settings("join", {"separator": "🧭"})
        assert validate_record("Edit", value) == value
        assert decode(encode(value), "Edit") == value
        with pytest.raises(ApiError) as error:
            decode(b'{"kind":"settings","child":"join","settings":{},"settings":{}}', "Edit")
        assert error.value.error["code"] == "invalid_command"
