# Prepare overlapping array windows

`plaina.json_windows.window_batches(values, size, step)` prepares every complete
context batch from an already supplied JSON array. Starts are `0`, `step`,
`2*step`, and so on, while `start + size <= len(values)`.

```python
from plaina.json_windows import window_batches

assert window_batches([0, 1, 2, 3, 4], 3, 2) == [[0, 1, 2], [2, 3, 4]]
assert window_batches([0, 1, 2, 3, 4], 3, 1) == [
    [0, 1, 2], [1, 2, 3], [2, 3, 4]
]
assert window_batches([0, 1, 2, 3, 4], 2, 2) == [[0, 1], [2, 3]]
```

The last example deliberately omits the incomplete tail `[4]`. Empty input or a
window larger than the array returns `[]`. A step larger than the window leaves
intentional gaps: size `2`, step `4` over `[0,1,2,3,4,5]` gives `[[0,1],[4,5]]`.
Order, duplicates, JSON scalar types, signed zero and opaque reference-shaped
objects are preserved. Nested containers in different windows and the caller's
input are independent copies, even when windows overlap.

## Compose an editable workflow

Publish the installed candidate's Python source through FileStore captures,
pass its retained Code to `windows_definition(code)`, and register the returned
declaration with `definition.put`. Add and connect instances with `graph.edit`:

```text
Text "[0,1,2,3,4]" -> Decode JSON -> Windows.input
Text "3"           -> Decode JSON -> Windows.size
Text "2"           -> Decode JSON -> Windows.step
Windows.value -> Flatten -> Encode JSON
```

`windows_definition` declares required single `input`, `size` and `step` value
ports and a single `value` output, all using the existing tagged generic JSON
schema. This allows all three Decode JSON outputs to connect directly. The
ordinary Python leaf `execute_windows(context, inputs)` has empty object state,
empty defaults, pure behavior, `effects=[]` and a one/null `run` action.
Declaration construction detaches the caller's Code and performs no source reads
or registration.

The demonstrated graph previews `[[0,1,2],[2,3,4]]` at Windows and the literal
text `[0,1,2,2,3,4]` at Encode JSON. Flatten removes one array level; deliberate
overlap therefore appears as repeated members. Construction, wiring, editing
and preview create no execution occurrences. Submit an explicit Windows `run`
to retain its exact inputs, upstream state/definition revisions, captured source
and result. Editing the source Text to `[5,6,7,8,9]` and submitting a fresh command
produces `[[5,6,7],[7,8,9]]`. The original occurrence remains unchanged after
closing and reopening the workspace. Replaying the exact accepted command ID
returns its original receipt without evaluation.

## Limits and recovery

`values` must be a built-in list of at most 1024 members. `size` and `step` must
be built-in integers from 1 through 1024; booleans and subclasses are rejected.
At most 4096 member occurrences may be emitted across all windows. The count
is checked before constructing slices: 519 nulls with size 8, step 1 yields
512 windows (4096 members); 257 nulls with size 17, step 1 would yield 4097
members and fails atomically.

The complete combined request and complete tagged JSON result each use public
serialization limits of 65536 UTF-8 bytes, depth 16 and 16384 value occurrences.
Keys, containers and tag metadata count toward these limits. Nested contents
may exhaust serialization limits before the emitted-member cap. Runtime's
existing admission, execution and retention budgets also apply.

Invalid data anywhere in the source, including an omitted tail or a request
producing no windows, is rejected. Cycles, unsupported types, subclasses and
nonfinite numbers give `invalid_command`; invalid Unicode gives `invalid_utf8`;
array, parameter, expansion and serialization upper limits give `size_limit`.
Zero/negative or incorrectly typed size/step gives `invalid_command`, even for
empty input. Leaf errors use the fixed payload-free message
`JSON windows request rejected`.

A well-tagged size of zero is admitted and retained as a failed occurrence
with no output. Correct the upstream size Text to `2` and submit a fresh command
ID: the revised source above produces `[[5,6],[7,8]]`. The failure and original
successful evidence remain retained after reopening. Wrong tags and missing
required inputs are refused before admission and create no occurrence; correct
the input and submit a fresh command ID.

The focused behavioral suite is `python -m pytest tests/test_json_windows.py -q`.
Run it with the configured interpreter and `PYTHONPATH` pointing to an isolated
target installed from a wheel built from an owned source copy. The suite checks
installed/candidate module byte equality, real captures, persisted provenance,
reopen, replay, failure recovery and the inclusive expansion/serialization limits.
