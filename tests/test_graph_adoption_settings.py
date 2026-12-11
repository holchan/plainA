"""Adoption rebuilds current settings without rewriting captured occurrences."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

from plaina import text
from plaina.api import detached
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from test_graph_edits import OUTPUT_SOURCE, effects, instance_states, request, route
from test_graph_settings import (assert_only_rejection, boundary, canonical, literal,
                                 output_execution, preview)
from test_runtime import (EMPTY_STATE, add, binding, command, definition, edit,
                          page, port, put, saved, submit)


def adopt(key, definition_ref):
    return {"kind": "adopt", "child": key, "definition": definition_ref}


def revised(runtime, definition_ref, **changes):
    body = runtime.inspect(definition_ref["ref"])["body"]
    body.update(changes)
    return put(runtime, body)


def declared(body, key):
    return next(child for child in body["implementation"]["children"] if child["key"] == key)


def program(runtime, sink, pause_source=None):
    """Publish actual package leaves using public FileStore capture commands."""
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
    definitions["join"] = revised(runtime, definitions["join"],
        defaults={"separator": " · ", "obsolete_default": ["old"], "flag": True})
    definitions["template"] = revised(runtime, definitions["template"], defaults={
        "pattern": literal("[$name]"), "values": {"kind": "json", "value": {"name": "old"}},
        "obsolete_default": True})
    definitions["output"] = definition(runtime, runtime.sources, OUTPUT_SOURCE,
        [port("run", "in", action=True), port("input", "in"), port("value")],
        "explicit", ["local_commit"], defaults={"input": literal("before 🧭"), "obsolete_default": True})
    children = [add(key, definitions["text"], initial={"text": value})["child"]
                for key, value in (("a", "α"), ("b", "世界"))]
    children += [add("join", definitions["join"], {"authored": ["keep"]})["child"],
        add("sibling", definitions["join"], {"separator": " / "})["child"],
        add("template", definitions["template"], {"obsolete_override": True})["child"],
        add("output", definitions["output"], {"sink": str(sink)})["child"]]
    actions = [route("write", "$entry", "output")]
    if pause_source is not None:
        pause = definition(runtime, runtime.sources, pause_source, [port("run", "in", action=True)], "explicit")
        children.append(add("pause", pause)["child"])
        actions = [route("pause", "$entry", "pause"), route("write", "pause", "output")]
    body = {"ports": [port("run", "in", action=True), port("value")],
        "defaults": {"level": "old", "obsolete_default": True}, "state": EMPTY_STATE,
        "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "composition", "children": children,
            "bindings": [binding((key, "value"), (target, "parts"), order)["binding"]
                         for target in ("join", "sibling") for order, key in enumerate(("a", "b"))],
            "actions": actions, "exposed": {"value": [{
                "source": {"child": "output", "port": "value"}, "read": "result", "gate": None}]}}}
    declaration = put(runtime, body)
    node = edit(runtime, owner, [add("program", declaration, {"persist": None})])["refs"]["program"]
    return SimpleNamespace(owner=owner, node=node, children=runtime.inspect(node)["body"]["children"],
                           definitions=definitions, declaration=declaration, body=body)


def preserved(runtime, refs):
    """Properties adoption must preserve, independently of definition/settings."""
    keys = ("name", "metadata_revision", "state_revision", "state", "owner", "children")
    return {key: {field: runtime.inspect(ref)["body"][field] for field in keys}
            for key, ref in refs.items()}


def test_adoption_only_refreshes_defaults_preserves_overrides_and_replays_after_reopen(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.txt"
    with open_workspace(workspace) as runtime:
        p = program(runtime, sink)
        command(runtime, "object.rename", {"target": p.children["join"], "name": "Joined words",
            "expected_revision": runtime.inspect(p.children["join"])["body"]["metadata_revision"]})
        command(runtime, "state.compare_set", {"instance": p.children["a"], "value": {"text": "Olá 🧭"},
            "expected_revision": runtime.inspect(p.children["a"])["body"]["state_revision"]})
        refs = {"owner": p.owner, "program": p.node, **p.children}
        before = preserved(runtime, refs)
        graph = runtime.inspect(p.node)["body"]["graph"]
        replacement = revised(runtime, p.definitions["join"], defaults={"separator": " 🌿\n", "flag": False})
        selected = request(runtime, p.node, [adopt("join", replacement), adopt("sibling", replacement)], "adopt-default")
        original = detached(selected)
        before_effects = effects(runtime)
        receipt = runtime.invoke(selected)
        assert receipt["error"] is None, receipt
        assert selected == original
        assert preview(runtime, p.children["join"])["value"] == literal("Olá 🧭 🌿\n世界")
        assert preview(runtime, p.children["sibling"])["value"] == literal("Olá 🧭 / 世界")
        assert runtime.inspect(p.children["join"])["body"]["settings"] == {
            "separator": " 🌿\n", "flag": False, "authored": ["keep"]}
        assert runtime.inspect(p.children["sibling"])["body"]["settings"] == {"separator": " / ", "flag": False}
        assert preserved(runtime, refs) == before
        current = runtime.inspect(p.node)["body"]["graph"]
        assert current["bindings"] == graph["bindings"]
        assert current["actions"] == graph["actions"]
        assert current["exposed"] == graph["exposed"]
        assert runtime.inspect(replacement["ref"])["body"]["ports"] == runtime.inspect(
            p.definitions["join"]["ref"])["body"]["ports"]
        assert effects(runtime) == before_effects
        accepted = canonical(runtime)
        selected["args"]["edits"][0]["definition"]["revision"] = "caller mutation"
        receipt["refs"]["composition"]["object"] = "result mutation"
        snapshot = runtime.inspect(p.children["join"])
        snapshot["body"]["settings"]["authored"].append("result mutation")
        assert canonical(runtime) == accepted
        receipt = runtime.invoke(original)
        assert canonical(runtime) == accepted
        assert not sink.exists()
    with open_workspace(workspace) as runtime:
        assert canonical(runtime) == accepted
        assert runtime.invoke(original) == receipt
        assert canonical(runtime) == accepted
        conflicting = detached(original)
        conflicting["args"]["edits"].pop()
        assert runtime.invoke(conflicting)["error"]["code"] == "command_conflict"
        assert canonical(runtime) == accepted
        assert preserved(runtime, refs) == before
        assert not sink.exists()


def test_nested_adoption_uses_revised_child_declarations_and_matches_fresh_placement(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        p = program(runtime, tmp_path / "sink.txt")
        outer_body = {"ports": [], "defaults": {"outer": "old", "obsolete_default": True},
            "state": EMPTY_STATE, "execution": {"behavior": "explicit", "effects": ["local_commit"]},
            "implementation": {"kind": "composition", "children": [add("inner", p.declaration, {
                "obsolete_override": True, "level": "override old"})["child"]],
                "bindings": [], "actions": [], "exposed": {}}}
        outer_def = put(runtime, outer_body)
        outer = edit(runtime, p.owner, [add("outer", outer_def, {"outer_override": []})])["refs"]["outer"]
        inner = runtime.inspect(outer)["body"]["children"]["inner"]
        descendants = runtime.inspect(inner)["body"]["children"]
        refs = {"outer": outer, "inner": inner, **descendants}
        before = preserved(runtime, refs)
        sibling = runtime.inspect(p.node)
        replacement_join = revised(runtime, p.definitions["join"],
            defaults={"separator": "新", "flag": True, "null": "default", "zero": 5, "empty": "default"})
        replacement_template = revised(runtime, p.definitions["template"], defaults={
            "pattern": literal("${name}!"), "values": {"kind": "json", "value": {"name": "default"}},
            "fresh": ["default"]})
        inner_body = detached(p.body)
        inner_body["defaults"] = {"level": "new", "fresh": {"inner": True}}
        declared(inner_body, "join").update(definition=replacement_join,
            settings={"separator": " 🧭 ", "flag": False, "null": None, "zero": 0, "empty": "", "list": [], "object": {}})
        declared(inner_body, "template").update(definition=replacement_template,
            settings={"values": {"kind": "json", "value": {"name": "世界"}}})
        # Existing child with an unchanged definition must still lose obsolete overrides.
        declared(inner_body, "sibling")["settings"] = {}
        inner_body["implementation"]["children"].append(add("new", replacement_template)["child"])
        inner_def = put(runtime, inner_body)
        outer_body["defaults"] = {"outer": "new"}
        declared(outer_body, "inner").update(definition=inner_def, settings={"level": "authored new", "null": None})
        replacement = put(runtime, outer_body)
        effects_before = effects(runtime)
        edit(runtime, p.owner, [adopt("outer", replacement)])
        expected = {
            "outer": {"outer": "new", "outer_override": []},
            "inner": {"level": "authored new", "fresh": {"inner": True}, "null": None},
            "join": {"separator": " 🧭 ", "flag": False, "null": None, "zero": 0, "empty": "", "list": [], "object": {}},
            "template": {"pattern": literal("${name}!"), "values": {"kind": "json", "value": {"name": "世界"}}, "fresh": ["default"]},
            "sibling": {"separator": " · ", "obsolete_default": ["old"], "flag": True},
            "a": {}, "b": {},
            "output": {"input": literal("before 🧭"), "obsolete_default": True, "sink": str(tmp_path / "sink.txt")},
            "new": {"pattern": literal("${name}!"), "values": {"kind": "json", "value": {"name": "default"}}, "fresh": ["default"]},
        }
        existing = runtime.inspect(inner)["body"]["children"]
        all_refs = {"outer": outer, "inner": inner, **existing}
        for key, values in expected.items():
            assert runtime.inspect(all_refs[key])["body"]["settings"] == values, key
        after = preserved(runtime, refs)
        assert after["inner"].pop("children") == {**descendants, "new": existing["new"]}
        before["inner"].pop("children")
        assert after == before
        assert runtime.inspect(p.node)["body"] == sibling["body"]
        assert effects(runtime) == effects_before
        enclosing = runtime.inspect(p.owner)["body"]["definition"]
        fresh_owner = page(runtime)
        copy = edit(runtime, fresh_owner, [add("copy", enclosing)])["refs"]["copy"]
        fresh_outer = runtime.inspect(copy)["body"]["children"]["outer"]
        fresh_inner = runtime.inspect(fresh_outer)["body"]["children"]["inner"]
        fresh_refs = {"outer": fresh_outer, "inner": fresh_inner, **runtime.inspect(fresh_inner)["body"]["children"]}
        assert {ref["object"] for ref in all_refs.values()}.isdisjoint(ref["object"] for ref in fresh_refs.values())
        for key, values in expected.items():
            assert runtime.inspect(fresh_refs[key])["body"]["settings"] == values, key
        for refs_to_check in (all_refs, fresh_refs):
            assert preview(runtime, refs_to_check["join"])["value"] == literal("α 🧭 世界")
            assert preview(runtime, refs_to_check["template"])["value"] == literal("世界!")
            assert preview(runtime, refs_to_check["new"])["value"] == literal("default!")


def test_adopted_literal_keeps_old_occurrence_evidence_after_reopen(tmp_path):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.txt"
    with open_workspace(workspace) as runtime:
        p = program(runtime, sink)
        first = submit(runtime, p.node, "before-adopt")
        old_ref, old_execution = output_execution(runtime, first)
        old_output = saved(runtime, first)
        old_closure = runtime.inspect(old_execution["closure"])["body"]
        assert old_execution["inputs"]["input"]["value"] == literal("before 🧭")
        assert old_output["value"] == literal("before 🧭")
        assert old_closure["nodes"][p.children["output"]["object"]]["instance"]["settings"] == {
            "input": literal("before 🧭"), "obsolete_default": True, "sink": str(sink)}
        replacement = revised(runtime, p.definitions["output"], defaults={"input": literal("after 世界")})
        selected = request(runtime, p.node, [adopt("output", replacement)], "adopt-literal")
        before_effects = effects(runtime)
        receipt = runtime.invoke(selected)
        assert receipt["error"] is None, receipt
        assert effects(runtime) == before_effects
        assert sink.read_bytes() == "before 🧭\n".encode("utf-8")
        second = submit(runtime, p.node, "after-adopt")
        new_ref, new_execution = output_execution(runtime, second)
        assert new_ref != old_ref
        assert new_execution["inputs"]["input"]["value"] == literal("after 世界")
        assert saved(runtime, second)["value"] == literal("after 世界")
    with open_workspace(workspace) as runtime:
        assert saved(runtime, first) == old_output
        assert runtime.inspect(old_ref)["body"] == old_execution
        assert runtime.inspect(old_execution["closure"])["body"] == old_closure
        assert runtime.inspect(new_ref)["body"] == new_execution
        before = canonical(runtime)
        assert runtime.invoke(selected) == receipt
        assert canonical(runtime) == before
        conflicting = detached(selected)
        conflicting["args"]["edits"][0]["definition"] = p.definitions["output"]
        assert runtime.invoke(conflicting)["error"]["code"] == "command_conflict"
        assert canonical(runtime) == before
        assert sink.read_bytes() == "before 🧭\nafter 世界\n".encode("utf-8")


def test_accepted_composition_resolves_captured_literal_after_recursive_adoption(tmp_path, monkeypatch):
    entered, release = boundary(monkeypatch, "adoption_running_boundary")
    source = 'from adoption_running_boundary import pause\ndef execute(context, inputs):\n    pause()\n    return {}\n'
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.txt"
    with open_workspace(workspace) as runtime:
        p = program(runtime, sink, source)
        replacement_output = revised(runtime, p.definitions["output"], defaults={"input": literal("after 世界")})
        body = detached(p.body)
        declared(body, "output")["definition"] = replacement_output
        replacement = put(runtime, body)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(submit, runtime, p.node, "captured-adoption")
            try:
                assert entered.wait(10), "accepted composition did not reach the leaf boundary"
                before = effects(runtime)
                assert len(before["executions"]) == 2
                edit(runtime, p.owner, [adopt("program", replacement)])
                assert effects(runtime) == before
                assert not sink.exists()
                assert runtime.inspect(p.children["output"])["body"]["settings"] == {
                    "input": literal("after 世界"), "sink": str(sink)}
            finally:
                release.set()
            first = future.result(timeout=10)
        old_ref, old_execution = output_execution(runtime, first)
        assert old_execution["status"] == "succeeded", old_execution
        assert old_execution["inputs"]["input"]["value"] == literal("before 🧭")
        old_output = saved(runtime, first)
        assert old_output["value"] == literal("before 🧭")
        old_closure = runtime.inspect(old_execution["closure"])["body"]
        assert old_closure["nodes"][p.children["output"]["object"]]["instance"]["settings"] == {
            "input": literal("before 🧭"), "obsolete_default": True, "sink": str(sink)}
        second = submit(runtime, p.node, "new-adoption")
        assert saved(runtime, second)["value"] == literal("after 世界")
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(old_ref)["body"] == old_execution
        assert runtime.inspect(old_execution["closure"])["body"] == old_closure
        assert saved(runtime, first) == old_output
        assert sink.read_bytes() == "before 🧭\nafter 世界\n".encode("utf-8")


@pytest.mark.parametrize("failure", ["state", "invalid_graph", "stale", "later_edit"])
def test_failed_adoption_rolls_back_all_records_except_registered_rejection(tmp_path, failure):
    workspace, sink = tmp_path / "workspace", tmp_path / "sink.txt"
    with open_workspace(workspace) as runtime:
        p = program(runtime, sink)
        submit(runtime, p.node, "original-output")
        replacement = revised(runtime, p.definitions["join"], defaults={"separator": "new 🧭"})
        changes = [adopt("join", replacement)]
        expected = "missing_reference"
        if failure == "state":
            # The join adoption writes before the later Output's retained state fails.
            changes.append(adopt("output", p.definitions["text"]))
            expected = "invalid_state"
        elif failure == "invalid_graph":
            changes.append(binding(("unknown", "value"), ("join", "parts")))
            expected = "invalid_declaration"
        elif failure == "later_edit":
            changes.append(adopt("unknown", replacement))
        selected = request(runtime, p.node, changes, "refused-adoption")
        if failure == "stale":
            selected["args"]["expected_revision"] = "stale"
            expected = "conflict"
        original = detached(selected)
        before = canonical(runtime)
        receipt = runtime.invoke(selected)
        assert selected == original
        assert receipt["disposition"] == "rejected", receipt
        assert receipt["error"]["code"] == expected, receipt
        assert_only_rejection(before, canonical(runtime), original, receipt)
        rejected = canonical(runtime)
        assert runtime.invoke(original) == receipt
        assert canonical(runtime) == rejected
        assert sink.read_bytes() == "before 🧭\n".encode("utf-8")
    with open_workspace(workspace) as runtime:
        assert canonical(runtime) == rejected
        assert runtime.invoke(original) == receipt
        assert canonical(runtime) == rejected
        corrected = request(runtime, p.node, [adopt("join", replacement)], "fresh-adoption")
        assert runtime.invoke(corrected)["error"] is None
        assert preview(runtime, p.children["join"])["value"] == literal("αnew 🧭世界")
        assert effects(runtime) == {table: rejected[table] for table in effects(runtime)}
        assert sink.read_bytes() == "before 🧭\n".encode("utf-8")


def test_competing_adoptions_at_one_revision_have_one_winner(tmp_path):
    sink = tmp_path / "sink.txt"
    with open_workspace(tmp_path / "workspace") as runtime:
        p = program(runtime, sink)
        replacements = [revised(runtime, p.definitions["join"], defaults={"separator": value})
                        for value in ("one", "two")]
        selected = [request(runtime, p.node, [adopt("join", value)], f"race-{i}")
                    for i, value in enumerate(replacements)]
        start = Barrier(2)

        def invoke(value):
            start.wait(timeout=10)
            return runtime.invoke(value)

        before_effects = effects(runtime)
        states = instance_states(runtime, p.children)
        with ThreadPoolExecutor(max_workers=2) as executor:
            receipts = list(executor.map(invoke, selected))
        assert sorted(receipt["disposition"] for receipt in receipts) == ["accepted", "rejected"]
        winner = next(i for i, receipt in enumerate(receipts) if receipt["disposition"] == "accepted")
        loser = 1 - winner
        assert receipts[loser]["error"]["code"] == "conflict"
        assert runtime.inspect(p.children["join"])["body"]["definition"] == replacements[winner]
        separator = ("one", "two")[winner]
        assert runtime.inspect(p.children["join"])["body"]["settings"] == {"separator": separator, "authored": ["keep"]}
        assert preview(runtime, p.children["join"])["value"] == literal(f"α{separator}世界")
        edit(runtime, p.node, [adopt("join", replacements[loser])])
        assert runtime.inspect(p.children["join"])["body"]["definition"] == replacements[loser]
        assert instance_states(runtime, p.children) == states
        assert effects(runtime) == before_effects
        assert not sink.exists()
