"""Exact reply-scoped choices through public FileStore reads and real reopen."""

from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import json
import sqlite3
import subprocess
import sys

import pytest

from plaina.api import ApiError, encode, validate_record
from plaina.runtime import open_workspace
from plaina.saved_reply import read_reply, resolve_choice, retain_reply
from plaina.sources import FileStore, SourceError


def reply(identity, capture, text="0.20 mm"):
    return {"reply_id": identity, "caption": "Measured clearance", "choices": [
        {"label": "B", "text": text, "capture": capture}]}


@pytest.fixture
def observations(tmp_path):
    store = FileStore(tmp_path / "workspace", "measurements")
    path = tmp_path / "reading.txt"
    path.write_bytes(b"clearance: 0.20 mm\r\n")
    file = store.handle("file.reference", {
        "owner": {"workspace": store.workspace, "object": "notes"}, "path": str(path)},
        operation_id="reference")["file"]
    old = store.read({"kind": "file_current", "file": file})["value"]["value"]
    first = retain_reply(store, reply("first", old))
    path.write_bytes(b"clearance: 0.30 mm\r\n")
    newer = store.read({"kind": "file_current", "file": file})["value"]["value"]
    second = retain_reply(store, reply("second", newer, "0.30 mm"))
    return store, path, file, old, newer, first, second


def test_reopen_exact_reply_in_fresh_process_after_edit_and_removal(observations, tmp_path):
    store, path, file, old, newer, first, second = observations
    program = """
import json, sys
from plaina.saved_reply import read_reply, resolve_choice
from plaina.sources import FileStore
store = FileStore(sys.argv[1], 'measurements')
first, second = json.loads(sys.argv[2])
result = []
for ref, identity in ((first, 'first'), (second, 'second')):
    result.append({'view': read_reply(store, ref), 'observation': resolve_choice(
        store, ref, {'reply_id': identity, 'label': 'B'})})
print(json.dumps(result))
"""
    for removed in (False, True):
        if removed:
            path.unlink()
            with pytest.raises(SourceError):
                store.read({"kind": "file_current", "file": file})
        else:
            path.write_bytes(b"clearance: 0.90 mm\r\n")
            current = store.read({"kind": "file_current", "file": file})["value"]["value"]
            assert store.read({"kind": "capture", "capture": current})["value"]["value"] == (
                "clearance: 0.90 mm\r\n")
        process = subprocess.run([sys.executable, "-B", "-c", program, str(store.root),
                                  json.dumps([first, second])], cwd=tmp_path,
                                 capture_output=True, text=True, timeout=30)
        assert process.returncode == 0, process.stderr
        results = json.loads(process.stdout)
        for result, identity, capture, value in zip(results, ("first", "second"), (old, newer),
                ("clearance: 0.20 mm\r\n", "clearance: 0.30 mm\r\n"), strict=True):
            assert result["view"]["reply_id"] == identity
            assert result["observation"] == {
                "value": {"kind": "text", "value": value},
                "sources": [{"kind": "capture", "ref": capture,
                    "revision": sha256(value.encode()).hexdigest(),
                    "sha256": sha256(value.encode()).hexdigest(), "encoding": "utf-8"}]}
    with closing(sqlite3.connect(store.database)) as database:
        assert database.execute("SELECT body FROM source_bodies WHERE digest=?",
                                (sha256(b"clearance: 0.20 mm\r\n").hexdigest(),)).fetchone() == (
                                    b"clearance: 0.20 mm\r\n",)


def test_selection_cannot_switch_reply_or_inject_payload(observations):
    store, path, file, old, newer, first, second = observations
    for selection, code in (({"reply_id": "second", "label": "B"}, "invalid_selection"),
                            ({"reply_id": "first", "label": "C"}, "invalid_selection"),
                            ({"reply_id": "first", "label": "B", "capture": newer}, "invalid_command"),
                            ({"reply_id": "first", "label": "B", "payload": "write"}, "invalid_command")):
        with pytest.raises(ApiError) as failure:
            resolve_choice(store, first, selection)
        validate_record("Error", failure.value.error)
        assert failure.value.error["code"] == code
    assert path.read_bytes() == b"clearance: 0.30 mm\r\n"


def test_wrong_workspace_and_wrong_reply_reference_do_not_fall_back(observations, tmp_path):
    store, path, file, old, newer, first, second = observations
    other = FileStore(tmp_path / "other", "other")
    with pytest.raises(ApiError) as failure:
        resolve_choice(other, first, {"reply_id": "first", "label": "B"})
    assert failure.value.error["code"] == "missing_reference"
    empty = FileStore(tmp_path / "empty", store.workspace)
    with pytest.raises(SourceError) as failure:
        resolve_choice(empty, first, {"reply_id": "first", "label": "B"})
    assert failure.value.error["code"] == "capture_missing"
    with pytest.raises(ApiError) as failure:
        resolve_choice(store, second, {"reply_id": "first", "label": "B"})
    validate_record("Error", failure.value.error)
    assert failure.value.error["code"] == "invalid_selection"
    assert failure.value.error["message"] == "Selection does not name this retained reply"


def test_duplicate_labels_rejected_even_in_an_imported_reply(observations):
    store, path, file, old, newer, first, second = observations
    duplicate = reply("ambiguous", old)
    duplicate["choices"].append({"label": "B", "text": "0.30 mm", "capture": newer})
    with pytest.raises(ApiError) as failure:
        retain_reply(store, duplicate)
    validate_record("Error", failure.value.error)
    assert failure.value.error["code"] == "invalid_command"
    assert failure.value.error["message"] == "Labels must be unique within the retained reply"
    imported = store.retain(encode({"format": "plaina.saved-reply/1", "reply": duplicate}))
    with pytest.raises(ApiError) as failure:
        resolve_choice(store, imported, {"reply_id": "ambiguous", "label": "B"})
    validate_record("Error", failure.value.error)
    assert failure.value.error["code"] == "invalid_command"


@pytest.mark.parametrize("missing", ["capture", "body"])
def test_missing_evidence_is_unavailable_while_other_reply_remains_readable(observations, missing):
    store, path, file, old, newer, first, second = observations
    with closing(sqlite3.connect(store.database)) as database, database:
        if missing == "capture":
            database.execute("DROP TRIGGER source_captures_no_delete")
            database.execute("DELETE FROM source_captures WHERE id=?", (old["object"],))
        else:
            database.execute("DROP TRIGGER source_bodies_no_delete")
            database.execute("DELETE FROM source_bodies WHERE digest=?",
                             (sha256(b"clearance: 0.20 mm\r\n").hexdigest(),))
    reopened = FileStore(store.root, store.workspace)
    assert read_reply(reopened, first)["choices"][0]["text"] == "0.20 mm"
    with pytest.raises(SourceError) as failure:
        resolve_choice(reopened, first, {"reply_id": "first", "label": "B"})
    assert failure.value.error["code"] == "capture_missing"
    assert resolve_choice(reopened, second, {"reply_id": "second", "label": "B"})[
        "value"]["value"] == "clearance: 0.30 mm\r\n"


def test_preserve_selection_and_original_source_reference(observations):
    store, path, file, old, newer, first, second = observations
    selected = store.retain(b"prefix 0.20 mm suffix", file=file, selection={"start": 7, "end": 14})
    view = reply("selected", selected)
    retained = retain_reply(store, view)
    view["choices"][0]["capture"] = newer
    assert read_reply(store, retained) == reply("selected", selected)
    observation = resolve_choice(store, retained, {"reply_id": "selected", "label": "B"})
    assert observation["value"] == {"kind": "text", "value": "0.20 mm"}
    assert observation["sources"][0]["ref"] == selected
    assert observation["sources"][0]["selection"] == {"start": 7, "end": 14}
    assert store.inspect(selected)[1]["file"] == file
    assert store.inspect(retained)[1]["derived_from"] == [selected]


def test_reject_invalid_views_and_non_capture_targets(observations):
    store, path, file, old, newer, first, second = observations
    invalid = [reply("bad", file), reply("bad", {"workspace": "other", "object": old["object"]}),
               reply("bad", {"workspace": store.workspace, "object": "capture-absent"}),
               reply("bad", old, "x" * 1025)]
    extra = deepcopy(reply("bad", old))
    extra["raw_asset"] = "not a view"
    invalid.append(extra)
    for view in invalid:
        with pytest.raises((ApiError, SourceError)):
            retain_reply(store, view)
    for data in (b'{"format":"plaina.saved-reply/2","reply":{}}', b'not json'):
        with pytest.raises(ApiError):
            read_reply(store, store.retain(data))


def test_runtime_choice_refusal_finishes_and_survives_reopen(tmp_path):
    workspace = tmp_path / "runtime"
    with open_workspace(workspace) as runtime:
        store = runtime.sources
        capture = store.retain(b"clearance: 0.20 mm")
        retained = retain_reply(store, reply("first", capture))

        def invoke(identity, operation, args):
            receipt = runtime.invoke({"id": identity, "op": operation, "args": args})
            validate_record("Receipt", receipt)
            assert receipt["error"] is None, receipt
            return receipt["refs"]

        code = b'''from plaina.saved_reply import resolve_choice
def execute(context, inputs):
    request = inputs["request"]["value"]["value"]
    observation = resolve_choice(context.runtime.sources, request["reply"], request["selection"])
    return {"value": observation["value"]}
'''
        text_schema = {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False, "properties": {
                "kind": {"const": "text"}, "value": {"type": "string"}}}
        json_schema = {"type": "object", "required": ["kind", "value"],
            "additionalProperties": False, "properties": {
                "kind": {"const": "json"}, "value": {}}}
        ports = [{"id": identity, "direction": direction, "mode": mode,
                  "cardinality": "one", "type": schema}
                 for identity, direction, mode, schema in (
                     ("run", "in", "action", {"type": "null"}),
                     ("request", "in", "value", json_schema),
                     ("value", "out", "value", text_schema))]
        definition = invoke("definition", "definition.put", {"body": {
            "ports": ports, "defaults": {},
            "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
            "execution": {"behavior": "explicit", "effects": ["local_read"]},
            "implementation": {"kind": "python", "code": {
                "source": store.retain(code), "sha256": sha256(code).hexdigest(),
                "entrypoint": "execute",
                "artifact_sha256": runtime.describe()["artifact_sha256"] or "a" * 64}}}
        })["definition"]
        revision = runtime.inspect(definition)["revision"]
        composition = invoke("composition", "composition.create", {"name": "Observations"})[
            "composition"]
        node = invoke("place", "graph.edit", {"composition": composition,
            "expected_revision": runtime.inspect(composition)["body"]["graph_revision"],
            "edits": [{"kind": "add", "child": {"key": "reader",
                "definition": {"ref": definition, "revision": revision}, "settings": {}}}]})["reader"]
        executions = {}
        for label in ("B", "C"):
            executions[label] = invoke("select-" + label, "execution.submit", {
                "target": {"node": node, "port": "run"}, "expected_definition": revision,
                "inputs": {"request": {"kind": "json", "value": {
                    "reply": retained, "selection": {"reply_id": "first", "label": label}}}},
                "parent": None})["execution"]
            result = runtime.inspect(executions[label])["body"]
            assert result["status"] == ("succeeded" if label == "B" else "failed"), result
            if label == "B":
                assert result["error"] is None
                assert runtime.read({"kind": "execution_output", "execution": executions[label],
                    "port": "value"})["value"] == {"kind": "text", "value": "clearance: 0.20 mm"}
            else:
                validate_record("Error", result["error"])
                assert result["error"]["code"] == "invalid_selection"
                assert result["error"]["message"] == "Label is absent from this retained reply"
                assert result["outputs"] is None
    with open_workspace(workspace) as reopened:
        assert reopened.inspect(executions["B"])["body"]["status"] == "succeeded"
        failed = reopened.inspect(executions["C"])["body"]
        assert failed["status"] == "failed"
        validate_record("Error", failed["error"])
        assert failed["error"]["code"] == "invalid_selection"
