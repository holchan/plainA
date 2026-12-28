# Recover a child output after a report fails

Capture `plaina.slot_selection` and publish `slot_selection_definition(code)` with its source Ref,
SHA-256 and installed artifact digest. Set `request` using the [report](external-workflow.md) execution Ref:

```json
{"kind":"json","value":{"parent":{"workspace":"workspace-id","object":"execution-id"},"edge":"invoke","iteration":0,"port":"evidence"}}
```

Wire `selection` (`execution`, `port`) to `request` on a [saved reader](saved-outputs.md) declared with
`saved_output_definition(reader_code, "json")`. Use a `current` binding. Evaluate `value` with a null frame
and compare `request.invocation_id` to the child ID. Local success can still mean `native.status` is `running`.
Preview never submits or polls. Submit the selector's null `run` to retain its request and both outputs.
Repeating the same command ID and payload returns the original receipt after reopening.

`summary` reports parent, edge, iteration, execution, historical target, definition, status and dispatch.
Composition edges inherit the incoming iteration (zero at root); repeat `body` uses its own index.
Missing, foreign or non-execution parents and empty slots give `missing_reference`. Unreadable records or
contradictory incoming slots, backlinks, captured routes or revisions give `integrity_error`. Only the reader
checks success and port availability. Reconcile unknown effects before retrying. Use literal nonempty IDs
and integer iterations 0 through 2^63 - 1. Each input or output map allows 65,536 UTF-8 JSON bytes, depth 16 and 16,384 values including keys.
