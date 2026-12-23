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
