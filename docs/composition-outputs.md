# Publish a single report output

If only `$entry.run` → `a.run` is routed, expose `a.evidence` as the
composition's `report` value. In `implementation.exposed`, use:

```json
{"report": [{"source": {"child": "a", "port": "evidence"}, "read": "result", "gate": null}]}
```

A route controls which action runs, not which source is selected. Adding
`b.evidence` with another null gate always selects two entries, even if `b`
never runs. Repeating an endpoint or mixing `current` and `result` reads
also counts. Each output is checked separately. Inputs can still fan out.

`definition.put` rejects this declaration with HTTP 400 `invalid_declaration`
and no definition reference. Replaying the same command returns that rejection.
Remove the extra source, publish with a fresh command ID, then use `graph.edit`
to adopt the returned definition. Publishing and adopting do not run the workflow.

For alternatives, gate each entry on a distinct value of the same selector.
An unconditional source is not a fallback: it remains selected when a gate
matches. Publication does not evaluate gates. At [runtime](runtime.md), zero
or multiple matches yield `invalid_result`, possibly after a child has run.
Inspect the original execution before deciding whether to run again.
