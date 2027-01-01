# Reuse an earlier execution's input

To compare a manifest after its File or producer has changed, use the input
admitted for the original operation. A saved-input node reads one **execution**
and one literal input port, not an instance's current settings or latest run.
It needs no provider binding after reopen.

## Locate and connect the input

1. POST the following JSON to `/api/read`, substituting the original workspace
   and command IDs:

   ```json
   {"kind":"command_receipt","workspace":"workspace-example","command_id":"manifest-job-1"}
   ```

   Check `value.value.receipt` for an accepted decision with `refs.execution`.
   A null receipt means no recorded decision for that exact ID. Do not guess a
   different occurrence or repeat the command. For a composition, use the
   execution of the child that actually consumed the port, not its parent.

2. Capture the installed `plaina.saved_inputs` module as Python code, using
   its source Ref, SHA-256 and installed artifact identity as for the
   [saved-output reader](saved-outputs.md). Publish the body returned by
   `saved_input_definition(code, "json")` with `definition.put`. Add an instance
   to the new graph with this setting, replacing the example Ref with the one
   from step 1:

   ```json
   {"request":{"kind":"json","value":{"execution":{"workspace":"workspace-example","object":"execution-example"},"port":"in.manifest"}}}
   ```

3. Connect `value` to the `input` of `node_definition(select_code, "select")`
   from `plaina.node_library` with a `current` binding. Set Select's `path` to
   `{"kind":"json","value":["message"]}`. Evaluate the reader's `value` with
   `/api/evaluate` and `frame: null`. For an admitted `{"message":"alpha","count":7}`
   it still returns the whole object after the original changes to `beta`.
   To keep just `"alpha"`, submit **Select** on `run` with a fresh command ID.
   After reopening, read that execution's `value` with `execution_output`.

## What the value proves

The read-only leaf inspects the named execution and returns `inputs[port]`
with its original Sources, including any capture digest and consumed revisions.
Runtime adds the request's provenance and the reader definition. Choose `text`,
`json`, `ref` or `capture` to match the saved tag. References are returned as
identities, not dereferenced. A `many` input is **one JSON observation** whose
payload is the ordered array of tagged Values, for example
`[{"kind":"text","value":"one"},{"kind":"text","value":"two"}]`, with combined
Sources. It is not an array of bare strings or of Observations.

Admission precedes dispatch. Even a running, failed or interrupted execution
can have readable inputs. An interrupted run may have no outputs and report
`execution_unsuccessful` on an output read. Seeing `draft A` on its input proves
neither delivery nor failure to deliver. Preview never retries, waits for or
settles the original operation. Reconcile unknown dispatch with the operation
owner before considering another effect.

## Correct a selection

The request payload must contain exactly `execution` (a Ref) and `port` (a
nonempty string). Dots are literal, not path separators. Malformed selections
and non-execution objects give `invalid_selection`; foreign or absent executions
give `missing_reference`. Check the input name for `missing_port` and the reader
tag for `invalid_result`. Correct the request or reader and preview again; the
original execution does not change.

The complete selector allows 65,536 UTF-8 JSON bytes, 16 levels and 16,384
values. The selected Observation, including Sources, is bounded to 1,048,576
bytes, 64 levels and 100,000 values. Runtime's record and cumulative budgets
also apply. Invalid Unicode (`invalid_utf8`), overflow (`size_limit`) or damaged
execution evidence (`integrity_error`) yields no partial value.

## Verify the installed reader

These recovery checks require an installed wheel, not an editable or source-only
import: the retained leaf pins the installed artifact identity. Build the wheel
as described in [development](development.md), then install it into a new,
dedicated target directory (never a shared dependency environment). From the
candidate checkout, using the interpreter that supplies pytest:

```powershell
python -B -m pip install --no-index --no-deps --target "$env:TEMP\saved-input-installed" .venv/wheels/plaina-0.1.0-py3-none-any.whl
$env:PYTHONPATH = "$env:TEMP\saved-input-installed"
python -B -m pytest -q -p no:cacheprovider tests/test_saved_workflow_inputs.py
```

The tests verify the installed reader matches this checkout's source, then use
WorkspaceServer HTTP to recover by exact command ID, preview the admitted input,
retain only the downstream selection and reopen without a provider binding.
The interrupted fixture records a possible dispatch before losing its reply;
correcting its input selector and reopening must issue no command or redispatch.
The provider is deterministic test code, not an authorized live external call.
