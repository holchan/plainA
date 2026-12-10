"""Persisted connection edits through the public runtime and real FileStore."""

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
from plaina.api import ApiError, INTERFACE_SHA256, detached, require_capabilities, validate_record
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.sources import FileStore
from test_runtime import (EMPTY_STATE, add, binding, command, definition, edit, page,
                          port, put, saved, submit)


OUTPUT_SOURCE = '''
from pathlib import Path

def execute(context, inputs):
    settings = context.runtime.inspect(context.instance)["body"]["settings"]
    with Path(settings["sink"]).open("ab") as stream:
        stream.write((inputs["input"]["value"]["value"] + "\\n").encode("utf-8"))
    return {"value": inputs["input"]}
'''


def route(edge, source, target):
    return {"edge": edge, "source": {"child": source, "port": "run" if source == "$entry" else "$succeeded"},
            "target": {"child": target, "port": "run"}, "gate": None}


def graph(runtime, sink, pause_source=None):
    """Text/Join/Output inside an owned composition, with deliberately sparse orders."""
    assert isinstance(runtime.sources, FileStore)
    source = Path(text.__file__).read_bytes()
    code = {"source": runtime.sources.retain(source), "sha256": hashlib.sha256(source).hexdigest(),
            "entrypoint": "plaina.text:text", "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64}
    text_ref = put(runtime, text_definition(code))
    join_ref = put(runtime, text_definition(code, "join"))
    output = definition(runtime, runtime.sources, OUTPUT_SOURCE,
        [port("run", "in", action=True), port("input", "in"), port("value")],
        "explicit", ["local_commit"])
    children = [add(key, text_ref, initial={"text": value})["child"]
                for key, value in (("a", "alpha"), ("b", "beta"), ("c", "gamma"))]
    children += [add("join", join_ref, {"separator": "|"})["child"],
                 add("output", output, {"sink": str(sink)})["child"]]
    bindings = [binding((key, "value"), ("join", "parts"), order)["binding"]
                for key, order in (("c", 30), ("a", 10), ("b", 20))]
    bindings.append(binding(("join", "value"), ("output", "input"))["binding"])
    actions = [route("write", "$entry", "output")]
    if pause_source is not None:
        pause = definition(runtime, runtime.sources, pause_source,
                           [port("run", "in", action=True)], "explicit")
        children.append(add("pause", pause)["child"])
        actions = [route("pause", "$entry", "pause"), route("write", "pause", "output")]
    composition = put(runtime, {"ports": [port("run", "in", action=True), port("value")],
        "defaults": {}, "state": EMPTY_STATE,
        "execution": {"behavior": "explicit", "effects": ["local_commit"]},
        "implementation": {"kind": "composition", "children": children,
            "bindings": bindings, "actions": actions, "exposed": {"value": [
                {"source": {"child": "join", "port": "value"}, "read": "current", "gate": None}]}}})
    owner = page(runtime)
    node = edit(runtime, owner, [add("graph", composition)])["refs"]["graph"]
    return owner, node, runtime.inspect(node)["body"]["children"]


def request(runtime, node, edits, command_id="edit"):
    return {"id": command_id, "op": "graph.edit", "args": {"composition": node,
        "expected_revision": runtime.inspect(node)["body"]["graph_revision"], "edits": edits}}


def disconnect(selected):
    return {"kind": "disconnect", "binding": detached(selected)}


def records(runtime, *tables):
    with closing(sqlite3.connect(runtime.workspace.database)) as db:
        return {table: db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall() for table in tables}


def effects(runtime):
    return records(runtime, "executions", "slots", "source_files", "source_bodies",
                   "source_captures", "source_results", "source_pending")


def instance_states(runtime, refs):
    return {key: runtime.read({"kind": "state_current", "instance": ref}) for key, ref in refs.items()}


@pytest.mark.parametrize("connect_first", [False, True])
def test_disconnect_ordered_join_and_atomically_replace_output_persist_without_play(tmp_path, connect_first):
    workspace, sink = tmp_path / "workspace", tmp_path / "output.txt"
    with open_workspace(workspace) as runtime:
        owner, node, children = graph(runtime, sink)
        states = instance_states(runtime, {"owner": owner, "graph": node, **children})
        original = runtime.inspect(node)["body"]["graph"]
        before = effects(runtime)
        edit(runtime, node, [disconnect(original["bindings"][2])])
        current = runtime.inspect(node)["body"]["graph"]
        assert current["bindings"] == [original["bindings"][i] for i in (0, 1, 3)]
        assert current["actions"] == original["actions"]
        assert runtime.evaluate({"node": children["join"], "port": "value"})["value"] == {
            "kind": "text", "value": "alpha|gamma"}
        assert effects(runtime) == before
        assert not sink.exists()
        first = submit(runtime, children["output"], "first-play")
        historical = saved(runtime, first)
        assert historical["value"] == {"kind": "text", "value": "alpha|gamma"}
        assert sink.read_bytes() == b"alpha|gamma\n"
        before = effects(runtime)
        # Final validation permits replacing a one-input wire in either edit order.
        replacement = binding(("b", "value"), ("output", "input"))
        edits = [disconnect(original["bindings"][3]), replacement]
        if connect_first:
            edits.reverse()
        accepted = request(runtime, node, edits, "replace")
        receipt = runtime.invoke(accepted)
        assert receipt["error"] is None, receipt
        assert effects(runtime) == before
        assert sink.read_bytes() == b"alpha|gamma\n"
        assert saved(runtime, first) == historical
        final = runtime.inspect(node)["body"]
        assert final["children"] == children
        assert final["graph"]["bindings"] == [original["bindings"][i] for i in (0, 1)] + [replacement["binding"]]
        assert instance_states(runtime, {"owner": owner, "graph": node, **children}) == states
        parent = runtime.inspect(owner)["body"]
        assert parent["graph"]["children"][0]["definition"] == final["definition"]
        assert runtime.inspect(parent["definition"]["ref"])["body"]["implementation"] == parent["graph"]
        second = submit(runtime, children["output"], "replacement-play")
        assert saved(runtime, second)["value"] == {"kind": "text", "value": "beta"}
        assert sink.read_bytes() == b"alpha|gamma\nbeta\n"
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(node)["body"] == final
        assert runtime.inspect(owner)["body"] == parent
        assert instance_states(runtime, {"owner": owner, "graph": node, **children}) == states
        assert saved(runtime, first) == historical
        before = effects(runtime)
        assert runtime.invoke(accepted) == receipt
        assert effects(runtime) == before
        assert sink.read_bytes() == b"alpha|gamma\nbeta\n"


def test_unroute_preserves_accepted_closure_and_historical_outputs_after_reopen(tmp_path, monkeypatch):
    entered, release = Event(), Event()
    boundary = ModuleType("graph_edit_boundary")

    def pause():
        entered.set()
        assert release.wait(10), "execution was not released"

    boundary.pause = pause
    monkeypatch.setitem(sys.modules, boundary.__name__, boundary)
    pause_source = '''
from graph_edit_boundary import pause
def execute(context, inputs):
    pause()
    return {}
'''
    workspace, sink = tmp_path / "workspace", tmp_path / "output.txt"
    with open_workspace(workspace) as runtime:
        owner, node, children = graph(runtime, sink, pause_source)
        initial = runtime.inspect(node)["body"]
        states = instance_states(runtime, {"owner": owner, "graph": node, **children})
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(submit, runtime, node, "captured-play")
            try:
                assert entered.wait(10), "accepted execution did not reach pause child"
                assert len(records(runtime, "executions")["executions"]) == 2
                assert not sink.exists()
                before = effects(runtime)
                edit(runtime, node, [{"kind": "unroute", "edge": "write"}])
                assert effects(runtime) == before
                assert not sink.exists()
                assert runtime.inspect(node)["body"]["graph"]["actions"] == initial["graph"]["actions"][:1]
            finally:
                release.set()
            first = future.result(timeout=10)
        first_execution = runtime.inspect(first["refs"]["execution"])["body"]
        assert first_execution["status"] == "succeeded", first_execution
        closure = runtime.inspect(first_execution["closure"])["body"]
        assert closure["nodes"][node["object"]]["definition"]["implementation"] == initial["graph"]
        assert sink.read_bytes() == b"alpha|beta|gamma\n"
        with closing(sqlite3.connect(runtime.workspace.database)) as db:
            child_id, = db.execute("SELECT child FROM slots WHERE parent=? AND edge='write'",
                                  (first["refs"]["execution"]["object"],)).fetchone()
        child_execution = runtime.workspace.ref(child_id)
        child_output = runtime.read({"kind": "execution_output", "execution": child_execution, "port": "value"})
        assert child_output["value"] == {"kind": "text", "value": "alpha|beta|gamma"}
        first_output = saved(runtime, first)
        second = submit(runtime, node, "edited-play")
        assert runtime.inspect(second["refs"]["execution"])["body"]["status"] == "succeeded"
        assert saved(runtime, second)["value"] == {"kind": "text", "value": "alpha|beta|gamma"}
        assert sink.read_bytes() == b"alpha|beta|gamma\n"
        assert len(records(runtime, "executions")["executions"]) == 5
        assert instance_states(runtime, {"owner": owner, "graph": node, **children}) == states
        final = runtime.inspect(node)["body"]
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(node)["body"] == final
        assert runtime.inspect(first["refs"]["execution"])["body"] == first_execution
        assert runtime.inspect(first_execution["closure"])["body"] == closure
        assert saved(runtime, first) == first_output
        assert runtime.read({"kind": "execution_output", "execution": child_execution, "port": "value"}) == child_output
        assert sink.read_bytes() == b"alpha|beta|gamma\n"


@pytest.mark.parametrize("failure", ["source", "target", "source_port", "target_port", "order", "read", "edge", "repeat_binding",
                                     "repeat_edge", "invalid_graph", "late_adoption"])
def test_failed_batch_rolls_back_graph_definitions_and_state(tmp_path, failure):
    sink = tmp_path / "output.txt"
    with open_workspace(tmp_path / "workspace") as runtime:
        owner, node, children = graph(runtime, sink)
        original = runtime.inspect(node)["body"]["graph"]
        selected = original["bindings"][2]
        missing = detached(selected)
        if failure in ("source", "target"):
            missing[failure]["child"] = "unknown"
        elif failure in ("source_port", "target_port"):
            missing[failure.removesuffix("_port")]["port"] = "unknown"
        elif failure == "order":
            missing["order"] = 21
        elif failure == "read":
            missing["read"] = "result"
        invalid = [disconnect(missing)]
        expected = "missing_reference"
        if failure == "edge":
            invalid = [{"kind": "unroute", "edge": "unknown"}]
        elif failure == "repeat_binding":
            invalid = [disconnect(selected), disconnect(selected)]
        elif failure == "repeat_edge":
            invalid = [{"kind": "unroute", "edge": "write"}] * 2
        elif failure == "invalid_graph":
            invalid = [disconnect(selected), binding(("a", "value"), ("output", "input"))]
            expected = "invalid_declaration"
        elif failure == "late_adoption":
            # Adoption also checks retained state after final graph validation.
            incompatible = runtime.inspect(children["join"])["body"]["definition"]
            invalid = [disconnect(selected), {"kind": "adopt", "child": "a", "definition": incompatible}]
            expected = "invalid_state"
        # A valid add before the refusal must never publish an instance or a definition.
        text_ref = runtime.inspect(children["a"])["body"]["definition"]
        before = records(runtime, "objects", "cells", "revisions", "code")
        effects_before = effects(runtime)
        receipt = runtime.invoke(request(runtime, node, [add("extra", text_ref)] + invalid))
        assert receipt["disposition"] == "rejected", receipt
        assert receipt["error"]["code"] == expected, receipt
        assert records(runtime, "objects", "cells", "revisions", "code") == before
        assert effects(runtime) == effects_before
        assert runtime.inspect(node)["body"]["children"] == children
        assert runtime.inspect(owner)["body"]["graph"]["children"][0]["definition"] == runtime.inspect(node)["body"]["definition"]
        assert not sink.exists()


def test_revision_conflict_idempotent_retry_and_command_id_conflict(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        _, node, _ = graph(runtime, tmp_path / "output.txt")
        selected = runtime.inspect(node)["body"]["graph"]["bindings"][2]
        accepted = request(runtime, node, [disconnect(selected)])
        stale = detached(accepted)
        stale["id"] = "stale"
        receipt = runtime.invoke(accepted)
        assert receipt["error"] is None, receipt
        before = records(runtime, "objects", "cells", "revisions", "events")
        assert runtime.invoke(accepted) == receipt
        assert runtime.invoke(stale)["error"]["code"] == "conflict"
        reused = request(runtime, node, [{"kind": "unroute", "edge": "write"}])
        assert runtime.invoke(reused)["error"]["code"] == "command_conflict"
        assert records(runtime, "objects", "cells", "revisions", "events") == before


def test_concurrent_connection_edits_publish_only_one_revision_winner(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        _, node, _ = graph(runtime, tmp_path / "output.txt")
        original = runtime.inspect(node)["body"]["graph"]
        requests = [request(runtime, node, [disconnect(original["bindings"][i])], f"race-{i}") for i in (0, 2)]
        barrier = Barrier(2)

        def invoke(selected):
            barrier.wait(timeout=10)
            return runtime.invoke(selected)

        before = effects(runtime)
        with ThreadPoolExecutor(max_workers=2) as executor:
            receipts = list(executor.map(invoke, requests))
        winners = [i for i, receipt in enumerate(receipts) if receipt["error"] is None]
        assert len(winners) == 1, receipts
        winner = winners[0]
        assert receipts[1 - winner]["error"]["code"] == "conflict"
        removed = requests[winner]["args"]["edits"][0]["binding"]
        assert runtime.inspect(node)["body"]["graph"]["bindings"] == [b for b in original["bindings"] if b != removed]
        assert effects(runtime) == before


def test_edit_contract_negotiation_and_strict_selectors(tmp_path):
    with open_workspace(tmp_path / "workspace") as runtime:
        negotiated = require_capabilities(runtime, INTERFACE_SHA256, ["graph.edit"],
                                         graph_edits=["disconnect", "unroute"])
        assert set(negotiated["capabilities"]["graph_edits"]) == {
            "add", "connect", "disconnect", "route", "unroute", "adopt", "settings"}
        with pytest.raises(ApiError) as error:
            require_capabilities(runtime, INTERFACE_SHA256, graph_edits=["delete"])
        assert error.value.error["code"] == "unsupported_operation"
        previous_pin = "e30c041e48703339a64c84fc817d5ed79d9ce14004eb0f98ff8e048f7c88dfa3"
        assert negotiated["interface_sha256"] != previous_pin
        assert require_capabilities(runtime, previous_pin, ["graph.edit"]) == negotiated
        old_host = SimpleNamespace(describe=lambda: {
            "interface_sha256": previous_pin, "operations": ["graph.edit"], "capabilities": {}})
        with pytest.raises(ApiError) as error:
            require_capabilities(old_host, INTERFACE_SHA256, ["graph.edit"])
        assert error.value.error["code"] == "invalid_version"
        with pytest.raises(ApiError) as error:
            require_capabilities(old_host, previous_pin, ["graph.edit"], graph_edits=["disconnect"])
        assert error.value.error["code"] == "unsupported_operation"
        for malformed in ({"kind": "disconnect", "binding": {"source": {"child": "a", "port": "value"}}},
                          {"kind": "unroute", "edge": ""},
                          {"kind": "unroute", "edge": "write", "target": "output"}):
            with pytest.raises(ApiError) as error:
                validate_record("Edit", malformed)
            assert error.value.error["code"] == "invalid_command"
