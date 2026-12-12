# Retain numeric prefix totals

Connect editable Text through Decode JSON and Prefix Totals to obtain the
cumulative total after each array member. Connect Prefix Totals to Select to
inspect one offset, or Encode JSON to render the complete output:

```text
Text("[3,-1,2]") -> Decode JSON -> Prefix Totals -> Select(path=[1]) -> Encode JSON
```

Prefix Totals produces `[3,2,4]`; the selected second offset is `2`. Construction,
wiring, edits and value previews do not create execution occurrences. Submit its
`run` action deliberately to retain the exact input observation and totals.
Editing the Text instance changes later evaluations and fresh command IDs; the
previous output remains readable after closing and reopening the workspace.
Replaying an accepted command ID returns its receipt without reevaluation.

`plaina.numeric_prefix` exports `prefix_totals(values)`,
`prefix_definition(code)` and the Runtime ABI entrypoint
`execute_prefix(context, inputs)`. The input and output use the existing generic
tagged JSON schema. The definition is a detached pure leaf with empty state and
defaults, no effects, required one-value `input`, one-null `run` action and
one-value `value` output. A retained observation looks like
`{"input":{"value":{"kind":"json","value":[3,-1,2]},"sources":[]}}`;
the output is `{"value":{"kind":"json","value":[3,2,4]}}`.

The leaf accepts a built-in list of at most 1024 finite built-in integers and
floats, excluding booleans. It validates and detaches the full combined request
before calculating, including every later member and Observation source. Totals
fold left from integer zero using ordinary finite Python arithmetic: integers
stay exact, and float order and rounding stay observable. Thus `[2**100,1]`
produces exact integer totals, while `[1e16,1,-1e16]` produces
`[1e16,1e16,0.0]`. It does not sort, reassociate or compensate the sum.

The request and complete tagged result use the public JSON codec with
`Limits(max_bytes=65536,max_depth=16,max_values=16384)`. Unsupported payloads,
cycles, subclasses, booleans in the numeric array and nonfinite input numbers
fail with `invalid_command`; invalid Unicode fails with `invalid_utf8`; member,
codec or complete-output excess fails with `size_limit`. Any intermediate float
overflow fails with `invalid_result`, without returning earlier totals. Errors
contain no input payload. Runtime's existing execution limits and persistence
validation are unchanged. A well-tagged invalid array submitted to `run` retains
a failed occurrence with null output; correct it upstream and use a fresh
command ID so the failed evidence remains intact.

Publish the installed module bytes through FileStore and publish its definition
using the source digest and installed artifact identity. The ordinary graph can
feed Prefix Totals to Select and Encode JSON; any connected effectful sink stays
idle until its own explicit action is submitted.

Verify an isolated installed candidate with
`python -B -m pytest tests/test_numeric_prefix.py -q -p no:cacheprovider`.
The check covers literal prefixes and numeric types, complete payload and result
bounds, retained source provenance, command replay, edits, failure recovery and
reopen persistence.
