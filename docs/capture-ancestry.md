# Trace a retained request

Use `plaina.capture_ancestry.capture_ancestry_definition(code)` with a Code
record for the retained `plaina.capture_ancestry` module. Use the installed
host's `artifact_sha256` from `/api/describe`, not the module digest. If it is
null, run the host from an installed wheel before publishing. Publish the definition
with `definition.put` and place it with `graph.edit`. Wire a capture output to
`capture`, or set `capture` to `{"kind": "capture", "value": request_ref}`.
Evaluate `value` for a JSON report. This `read` / `local_read` node uses only
`Runtime.inspect` snapshots. It does not open a live File, read retained text,
verify body bytes, retain another capture or invoke a provider.

The report contains `root` (the request Ref), `vertices`, `edges`, `vertex_count`
and `edge_count`. Each vertex has the [capture catalog](files.md#rediscover-retained-captures)
shape `{ref, revision, body}`. The body keeps the containing SHA-256, selection,
File, parent and original `derived_from` list. Edges point **from consumer to
contributor**, the reverse of searching the catalog for direct derivatives.
Each edge records `consumer` and `contributor` Refs and the zero-based `index`
in that consumer's list. `parent` describes revision history, not another input.
The walk never looks up a parent solely because it is a parent. Children of the
same parent must agree on their File (including no File), even when the parent
is absent from the report. If the parent is also a contributor, its File must
match too. A File Ref cannot double as a capture or parent Ref. Contradictions
and cycles among known links return `integrity_error` without a partial report.
History links never add edges to the output.

For a request F from `[J, N, J]` and preparation J from `[P, M]`, breadth-first
order is `[F, J, N, P, M]`. Both uses of J appear in the five edges. Even if N
and M contain identical bytes, their distinct Refs occupy separate vertices.
Wire `value` into Select's `input` and set its JSON path to `["vertices", 4, "ref"]`
to choose M in this example. Pass the resulting JSON payload as `manifest_ref`:

```python
passage = runtime.read({"kind": "capture", "capture": manifest_ref})
```

Omitting a replacement selection reads M's saved interval; the Source still
identifies the full containing bytes. No live manifest is required.

The walk admits at most 128 distinct Refs and 512 edges including repeats.
The per-capture limit of 256 contributors and Runtime JSON and execution budgets
still apply. Missing, foreign or inconsistent captures, cycles and overflow
fail the whole evaluation. Correct the `capture` setting with an explicit graph
edit or change its upstream input. Evaluating does not submit work. Submit `run`
deliberately to retain a report with the request and definition provenance;
read its `execution_output` on `value` after reopening, even if the node now
points to another request.
