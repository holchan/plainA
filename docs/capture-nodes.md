# Capture a registered File and compose retained Text

`plaina.capture_nodes.capture_definition(code, operation)` supports exactly
`"capture"` and `"text"`. Publish its returned declaration with `definition.put`
and place it with `graph.edit`. The factory detaches Code and declarations and
selects `execute_capture` or `execute_text` through the ordinary retained Python
leaf ABI. Import, construction, publication and placement do not read the selected
File. There is no node registry or automatic capture on connection.

Both nodes have empty defaults/state, a one/null-schema `run` action and a one
`value` output. Capture has explicit behavior with `local_read/local_commit`;
retained Text has read behavior with `local_read`.

## Envelopes and selection

Capture's required `request` input uses the generic tagged JSON port schema:

```json
{"kind":"json","value":{"file":{"workspace":"example","object":"file-example"},"selection":{"start":5,"end":8}}}
```

Only `file` and optional `selection` are permitted in the payload. Omit selection
to capture the whole source; null is not an omitted selection. Refs use the public
`workspace/object` shape. Offsets are built-in nonnegative integers, measured in
Unicode code points, with `start <= end <= len(text)`. Empty selections are valid.
The adapter validates the entire request before delegating once to
`context.runtime.read({"kind":"file_current", ...payload})`.

Capture returns the genuine tagged capture Value and ordered file Sources as an
Observation. Its output schema is identical to archive capture inputs:

```json
{"value":{"kind":"capture","value":{"workspace":"example","object":"capture-example"}},"sources":[{"kind":"file","ref":{"workspace":"example","object":"file-example"},"revision":"<full-body-sha256>","sha256":"<full-body-sha256>","encoding":"utf-8","selection":{"start":5,"end":8}}]}
```

The required Text input is named `capture` and accepts that tagged capture Value.
In the Python leaf ABI each input Value is wrapped in an Observation
`{"value": Value, "sources": [...]}`. Text delegates exactly one public
`read({"kind":"capture","capture": Ref})`, with **no selection override**. It
returns the complete Text Observation and actual retained Sources. Runtime adds
consumed input and definition provenance to saved node outputs.

For exact bytes `b"alpha\xf0\x9f\xa7\xad\r\nbeta\n"`, selection `[5,8)` returns
`"\U0001f9ed\r\n"` (compass plus actual CRLF), encoded as
`[240,159,167,173,13,10]`. The capture retains the **complete** original body and
its full-body SHA-256, along with the selection; the selection does not change the
digest to a selected-text digest. New explicit captures have different identities
even over equal bytes. Text never refreshes the original locator.

## Read a smaller excerpt after capture

Use `plaina.capture_nodes.excerpt_definition(code)` when the saved Text is too
large for the reader or only a fragment belongs in a request. Publish and place
it like Text. It has the same `capture` input, Text `value` output, null `run`
action and `read` / `local_read` behavior. Supply the additional required `range`
input as tagged JSON, for example:

```json
{"kind":"json","value":{"start":70000,"end":70003}}
```

Offsets are zero-based Unicode code points **relative to the saved selection**
(or the whole capture if none was saved). Only `start` and `end` are allowed.
Both must be integers, not booleans or floats. The start is inclusive and the
end exclusive; `0 <= start <= end <= saved length`. An empty interval at the
end is valid. The reader inspects capture metadata and requests the absolute
interval from the retained body, never the current File. The Source identifies
the original capture, full-body digest and absolute interval, not a new capture.

For 70,000 `x` characters followed by `A🚀B` and five `y` characters,
the example reads `A🚀B` (three code points) after deleting the File and
reopening. For a capture saved with `[69999,70004)`, set `range` to
`{"kind":"json","value":{"start":1,"end":4}}` instead. Both reads report
`[70000,70003)`. Wire `value` to Join `parts` before a Text `!`, then wire
Join `value` to a Text `in.manifest` port. Previewing Join does not invoke the
operation. Explicitly run the operation to retain its consumed Text and Sources.

The ordinary whole reader still returns HTTP 413 for this manifest. The excerpt
reader applies the same limits to the complete inputs and selected output,
including provenance. A range outside the saved interval (`invalid_selection`)
or an oversized result (`size_limit`) returns no partial Text. Edit the range
separately and preview again. Editing does not change a prior execution; replay
of its command ID reads the original receipt rather than running the new range.

## Follow a line number in a retained manifest

When a report cites line 2, publish `plaina.capture_nodes.line_range_definition(code)`
using the same module Code as Excerpt. Give both readers the **same** tagged
`capture`. Set Line Range's required `line` to `{"kind":"json","value":2}` and
connect its `value` directly to Excerpt's `range`. Preview Excerpt to see the
original line without submitting the report again. To save that Text as an
occurrence, run Excerpt and read its `execution_output` on port `value`.

Line numbers start at one within the saved selection. CRLF counts as one
ending; lone CR and LF also end lines. The range excludes the ending. An
empty line has equal offsets. Empty input has no lines, and a final ending
does not add a line. A missing line or a value other than a positive integer
returns `invalid_selection`. Correct `line` and preview again; use a new command
ID to retain a different excerpt without changing the earlier one.

For a selection beginning at code point 5 with 70,000 `x` characters followed
by `\r\nA🚀B\rend`, line 2 yields `{"kind":"json","value":{"start":70002,"end":70005}}`.
Excerpt returns `A🚀B` with absolute Source `[70007,70010)` and the original
full-body digest. The range carries the saved selection's Source; Runtime adds
the readers' definition pins.

Line Range is a `read` / `local_read` node. It reads the saved capture once
without overriding the selection, scanning only as far as needed without
building all Lines records. The complete internal read must fit Runtime's
1,048,576-byte JSON limit. Only the range and Sources cross the output port;
the ordinary 65,536-byte adapter limits still apply to inputs, outputs and
Excerpt's Text. Neither preview nor historical readback opens the live File.

## Compose and read

Build a composition with an entry `run` route to Capture.run, then a route from
Capture.`$succeeded` to Text.run. Bind Capture.value to Text.capture with
`read="result"` inside that exact containing invocation. Bind Text.value, also
with `read="result"`, to the existing Join.parts input. Bind Join.value through
`read="current"` to `node_definition(code, "encode_text")`'s input. The encoder
returns a tagged JSON octet array. Expose its current output from the composition.
This creates three occurrences: the parent, Capture and Text. Pure Join/UTF-8
formatting does not create occurrences. A value connection to an explicit sink
does not activate it; writing needs a separately authorized action route/submit.

Current evaluation of Capture returns `activation_required`; it does not retain
live bytes. Preview of Text supplied with an existing retained identity reads
only retained data and creates no execution/capture. A result binding without its
exact containing occurrence also requires activation. Read a saved output with
`read({"kind":"execution_output","execution": execution_ref,"port":"value"})`.
Historical reading does not replay a producer. After deleting the original,
closing/reopening still permits retained Text and execution-output reads.

To capture current changed bytes, explicitly submit a fresh command ID. Equal
length and a restored timestamp do not suppress a real read/hash. Replaying an
accepted command ID returns its original receipt without new resolution or
effects; changed arguments under that ID give `command_conflict`.

## Publish chosen Text as a File

Place `plaina.capture_nodes.retain_text_definition(code)`. Wire Text, Encode JSON,
or the `value` of a saved Text reader selecting `out.text` to `content`. Set or wire
`relative_path` to a [portable name](files.md) such as `reports/answer.txt`.
Only explicit `run` writes under `.plaina/files/`, preserving UTF-8 and newlines.
Edits, preview and reopen do not submit. Replay returns the original receipt.

The writer verifies the placement-owned immutable `file` and initial `capture`
against their metadata, content digest and `retain-text:<execution object>` receipt.
In another graph, wire a saved `capture` reader's `value` to retained Text.

Preflight refuses missing File support (`unsupported_operation`) or a blocked
catalog (`conflict`). For `not_dispatched` with `path_collision`, use a fresh ID and this override:
`"inputs":{"relative_path":{"kind":"text","value":"reports/answer-2.txt"}}`.
Publication and execution commit separately. A journaled collision can still publish.
An unverifiable collision or acknowledgement leaves `interrupted/dispatch_unknown`
without outputs. Preserve staged bytes and obstructions; reconcile the journal,
receipt and File before resubmitting. The writer never retries.

## Refusals and durability

The adapter bounds and detaches complete input and output envelopes using
`Limits(max_bytes=65536, max_depth=16, max_values=16384)` from the strict JSON
codec. JSON punctuation/escaping and provenance count. Runtime's existing
per-source and cumulative execution budgets still apply. There is no truncation
or successful empty-text fallback. Invalid shape/selection uses
`invalid_selection`, invalid Unicode uses `invalid_utf8`, and codec budgets use
`size_limit`. Adapter errors contain only the fixed message
`Capture adapter rejected: <code>`. Public delegated refusal categories survive
the adapter with sanitized messages and no diagnostic payload/refs.

Missing File support (`unsupported_operation`), foreign/missing/wrong-kind refs,
nonregular paths, detected source changes, invalid UTF-8 and retained integrity
failures remain visible. Windows may refuse opening a directory with `conflict`
before regular-file validation; platforms allowing it return `invalid_command`.
Missing retained records/bodies return `capture_missing`, damaged bytes return
`integrity_error`; neither falls back to current content.

Runtime rejects missing/wrong tagged inputs before admission, with no execution.
After admission, Capture validation and definite public read refusals retain
`failed`, `not_dispatched`, null outputs and the sanitized specific category.
Retained Text refusals also retain `failed` and their specific category.

Trusted leaf authors may raise `plaina.api.DispatchRefused`, an `ApiError`
subclass, only when they can guarantee no effect dispatched. Runtime owns recording
that definite refusal. Capture uses it before delegation and after a validated
public refusal response. A thrown read exception, an unknown/interrupted response
or an invalid/oversized output after possible retention remains an ordinary error;
the effectful occurrence retains `interrupted/dispatch_unknown`. An ordinary
`ApiError` does not assert that dispatch was refused. This is a trusted leaf ABI
contract, not a rollback mechanism or a sandbox guarantee.
FileStore raises `plaina.sources.SourceRefused` (a `SourceError` subclass) for
validation and current-source read failures before attempting retention. Runtime
preserves this definite-refusal distinction across the source boundary. Ordinary
`SourceError`/`ApiError` exceptions or Failure responses after delegation do not
establish a refusal: the public current-File read returns `dispatch_unknown`.
The same applies when Runtime cannot validate/detach the returned Observation.
Retention may already have committed even if storage never acknowledged it.
Retained Text reads have no such retention consequence.

Correct the scratch source or request explicitly and submit a fresh ID. Earlier
failure evidence remains after reopen. Do not retry a possibly retained capture
merely because acknowledgement/output failed. FileStore retention commits
separately from outer execution completion: a real retained row survives later
acknowledgement, codec/output or execution-budget failure. A failed/null outer
output does not establish rollback. Reconcile retained metadata and execution
evidence before deliberately capturing again. See [Files](files.md) for source
snapshot and durability limits and [runtime](runtime.md) for command ownership.

## Installed public API example

Install a wheel into an isolated target and put that target on `PYTHONPATH`.
Run this from a scratch working directory. The example requires a non-null wheel
artifact identity, captures the actual installed module through public commands,
and uses independent literal expected text. It owns its temporary workspace.

<!-- installed-example -->
```python
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import plaina.capture_nodes as nodes
from plaina.runtime import open_workspace

with TemporaryDirectory(dir=Path.cwd()) as temporary:
    directory = Path(temporary)
    original = directory / "notes.txt"
    original.write_bytes(b"alpha\xf0\x9f\xa7\xad\r\nbeta\n")
    workspace = directory / "workspace"
    with open_workspace(workspace) as runtime:
        def invoke(op, args):
            receipt = runtime.invoke({"id": uuid4().hex, "op": op, "args": args})
            assert receipt["error"] is None, receipt
            return receipt["refs"]

        owner = invoke("composition.create", {"name": "Notes"})["composition"]
        installed = Path(nodes.__file__).resolve()
        code_file = invoke("file.reference", {"owner": owner, "path": str(installed)})["file"]
        code_capture = invoke("source.capture", {"file": code_file})["capture"]
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact is not None
        code = {"source": code_capture, "sha256": hashlib.sha256(installed.read_bytes()).hexdigest(),
                "artifact_sha256": artifact, "entrypoint": "selected_by_factory"}
        declarations = {}
        for operation in ("capture", "text"):
            ref = invoke("definition.put", {"body": nodes.capture_definition(code, operation)})["definition"]
            declarations[operation] = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}
        file = invoke("file.reference", {"owner": owner, "path": str(original)})["file"]
        refs = invoke("graph.edit", {"composition": owner,
            "expected_revision": runtime.inspect(owner)["body"]["graph_revision"],
            "edits": [{"kind": "add", "child": {"key": op,
                "definition": declarations[op], "settings": {}}} for op in declarations]})
        assert runtime.evaluate({"node": refs["capture"], "port": "value"})["error"]["code"] == "activation_required"
        execution = invoke("execution.submit", {"target": {"node": refs["capture"], "port": "run"},
            "expected_definition": declarations["capture"]["revision"], "parent": None,
            "inputs": {"request": {"kind": "json", "value": {"file": file,
                "selection": {"start": 5, "end": 8}}}}})["execution"]
        retained = runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})["value"]
        invoke("graph.edit", {"composition": owner,
            "expected_revision": runtime.inspect(owner)["body"]["graph_revision"],
            "edits": [{"kind": "settings", "child": "text", "settings": {"capture": retained}}]})
        original.unlink()
        assert runtime.evaluate({"node": refs["text"], "port": "value"})["value"] == {
            "kind": "text", "value": "\U0001f9ed\r\n"}
    with open_workspace(workspace) as runtime:
        assert runtime.evaluate({"node": refs["text"], "port": "value"})["value"] == {
            "kind": "text", "value": "\U0001f9ed\r\n"}
        assert runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})["value"] == retained
```

The installed tests additionally compose Capture → exact result binding → Text →
Join → UTF-8, inspect complete persisted evidence, and exercise correction,
reopen, replay, corruption and post-retention acknowledgement failure.
