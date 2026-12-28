# Recover saved evidence after losing a Run reply

Keep the workspace ID and exact command ID before submitting work. If the
reply is lost, **do not submit again**. Open the same workspace with a host
that supports the [command receipt read](runtime.md#recover-a-lost-command-acknowledgement).
No provider binding is needed to recover a saved observation.

## Wire the lookup

Use two ordinary `read` nodes with `local_read` effects. Capture the installed
source bytes of each module separately. Supply each Code record with its
capture Ref, source SHA-256 and the installed wheel's `artifact_sha256` from
`runtime.describe()`. The factories set the entrypoints. Publish each body
through `definition.put` and place both with `graph.edit`.

```python
from plaina.receipt_selection import receipt_selection_definition
from plaina.saved_outputs import saved_output_definition

selector_body = receipt_selection_definition(selector_code)
reader_body = saved_output_definition(reader_code, "json")
```

On the child named `selector`, set `settings.request` to this tagged value,
substituting the original workspace ID. A generic JSON wire can also supply it.

```json
{"kind":"json","value":{"workspace":"workspace-example","command_id":"report-pending-1","port":"evidence"}}
```

Connect `selector.selection` to `reader.request` with this graph edit:

```json
{"kind":"connect","binding":{"source":{"child":"selector","port":"selection"},"target":{"child":"reader","port":"request"},"order":0,"read":"current"}}
```

After reopening, evaluate the reader's `value` via the [loopback host](host.md).
Send this body to `POST /api/evaluate` with the reader's placed Ref:

```json
{"port":{"node":{"workspace":"workspace-example","object":"reader-instance-id"},"port":"value"},"frame":null}
```

This preview needs no command. For a pending report, `value.value` can show
`dispatch: "observed"`, `native.status: "accepted"`, the original
`native.invocation_id` and `native.handle: {"job":"job-1"}`. These describe the
saved observation, not current progress or completion. No provider invocation,
inspection, cancellation or polling occurs.

## Interpret and retain the selection

The selector performs one `command_receipt` read per evaluation. Its three
outputs are tagged JSON. `decision` preserves `{workspace, command_id, receipt}`.

- `receipt: null` means no recorded decision. Check the workspace and command
  ID and reconcile uncertain effects. Absence never authorizes a retry.
- A rejected receipt retains its `error_code`. An accepted non-execution
  receipt retains its own refs. Neither selects a result, even if a graph
  edit added a child named `execution`.
- Only an accepted execution receipt with a valid same-workspace Ref yields
  `ready: true` and `selection: {execution, port}`. Otherwise `ready` is false
  and `selection` is JSON null. Check `decision` before following a null wire:
  the [saved-output reader](saved-outputs.md) refuses it as `invalid_selection`.

Readiness does not promise a terminal execution or a saved port. For example,
`Evidence` instead of `evidence` can give `ready: true` but `missing_port` at
the reader. Correct the selector's `request` with a revision-checked `settings`
edit or change its input wire, then evaluate again. IDs and ports are literal,
nonempty Unicode strings. Extra or malformed fields fail with `invalid_selection`;
a foreign workspace gives `missing_reference`. Lookup failures propagate.

To keep the choice separately, deliberately submit `execution.submit` for
`selector.run` with a fresh command ID, its definition revision, empty `inputs`
and `parent: null`. This looks up the decision again and saves only the
selector occurrence. Inspect its execution Ref for the captured `inputs.request`,
`definition` and all three `outputs`, even after later edits. Preview alone
does not retain a new occurrence.

The full input map, including the request observation and sources, is bounded
at 65,536 UTF-8 JSON bytes, depth 16 and 16,384 values. The lookup reply and
combined output map each allow 1 MiB, depth 64 and 100,000 values, subject to
Runtime budgets. Invalid Unicode and overflow fail without truncation.

## Recover a report when the writer lost the File reply

The Text writer can lose the reply **after** `file.create` was accepted.
The outer writer execution can still be `interrupted` with `unknown` dispatch
and null outputs. The execution selector cannot recover a port the writer
never saved. Look up the inner publication decision instead. This does not
settle the outer execution or authorize another publication.

Publish and place these two local readers using the same steps as above,
with Code records for `plaina.receipt_selection` and `plaina.capture_nodes`:

```python
from plaina.receipt_selection import publication_receipt_definition
from plaina.capture_nodes import capture_definition

selector_body = publication_receipt_definition(selector_code)
reader_body = capture_definition(capture_code, "text")
```

Set `selector.request` to exactly the workspace and inner command ID, with
the same request limits as above. For the Text writer, use `retain-text:`
followed by the writer execution Ref's `object`, not its submission ID:

```json
{"kind":"json","value":{"workspace":"workspace-example","command_id":"retain-text:execution-example"}}
```

Connect `selector.capture` to `reader.capture` with `read: "current"`.
Check `selector.ready` before evaluating `reader.value` via `/api/evaluate`.
The reader returns the retained Text even if `reports/alpha.txt` has changed
on disk. Neither node refreshes the path, invokes a provider or sends a command.

`decision` preserves the original `command_receipt` result. Only an accepted,
error-free decision naming exactly a local File and capture can yield `ready:
true`. The selector checks both identities, immutable ownership, the full
underived capture's File link, SHA-256 and revision. A path, ID prefix or
equal content alone is not proof. `pair` then holds the two Refs as JSON
`{file, capture}`; `file` and `capture` also carry typed values.

Missing, rejected and unrelated decisions remain distinguishable in `decision`.
They yield `ready: false`, JSON null `pair` and no typed outputs. Following
an absent port returns `missing_port`. A foreign workspace fails with
`missing_reference`. Reconcile missing or inconsistent evidence before acting.

To preserve the lookup, explicitly run `selector.run` as described above.
After editing the selector or reopening, inspect that lookup execution for
its request and definition revision. Use `/api/read` with `kind: "execution_output"`,
that execution Ref and `port: "pair"` to recover the earlier choice.

## Recover an external File when registration lost its reply

If [File registration](files.md) saved no output, reopen the workspace and
use the **original registration execution Ref**. If you only have the submit
command ID, read its receipt and take `refs.execution`. Do not submit again
or choose a File by path: another node may have registered the same manifest.

Publish and place a local reader and an explicit Capture as described above:

```python
from plaina.receipt_selection import registration_readback_definition
from plaina.capture_nodes import capture_definition

recover_body = registration_readback_definition(selector_code)
capture_body = capture_definition(capture_code, "capture")
```

Set `recover.execution` to the tagged Ref, with no path or owner override:

```json
{"kind":"json","value":{"workspace":"workspace-example","object":"execution-example"}}
```

Preview `recover.value` via `POST /api/evaluate` with `frame: null`. The
reader verifies the original `run` target and pinned File reference definition
in the execution closure. It uses the exact captured Text path and that
instance, not current settings. Read the three observations separately:

- `status: "interrupted"` and `dispatch: "unknown"` describe the original
  execution. Its outputs remain null.
- `inner_disposition` describes `reference:execution-example`. Inspect
  `recover.decision` for the full command decision. A rejected receipt can
  follow a committed registration; a missing receipt gives null disposition.
- `registration: "registered"` means FileStore verified the operation,
  external File, owner and locator. `recover.ready` is true and
  `recover.request` carries exactly `{"kind":"json","value":{"file":Ref}}`,
  even with a rejected receipt. This does not prove the path still exists.

A missing operation gives `registration: "unknown"`, false readiness and no
`request` output (`missing_port`). Conflicting fingerprints, changed File
metadata or an accepted decision naming a different File fail the lookup.
Reconcile missing or inconsistent evidence; none of these results permits replay.

Connect `recover.request` to `capture.request` with `read: "current"`.
Preview neither opens the manifest nor creates a File or capture. Only play
Capture when you intend to read and retain the File's **current** bytes.
