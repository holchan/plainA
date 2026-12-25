# Placement comparison

`placement_comparison_definition(code)` creates an ordinary `read` /
`local_read` Python leaf. Its `execution` input is explicit tagged JSON containing
an execution `Ref`; it does not discover a run from a name, child key, provider
handle, or latest-history query. The `run` action deliberately retains a
comparison, while evaluating an output reads local evidence and the execution's
current target instance without submitting work.

The `value` output returns the execution Ref, its exact target `PortRef`, the
captured and current `DefinitionRef` records, and the current instance record
revision. `same_definition` is a tagged JSON boolean. Equality compares both
fields of the complete DefinitionRef, not display labels, operation names, or
child keys. Output Observations preserve definition Sources for the captured
and current revisions; equal definitions are listed once.

## Check effective settings

To see what changed under the same definition, retain the current
`plaina.placement_comparison` source and publish
`placement_comparison_definition(code, include_settings=True)`. The default
declaration and its outputs remain definition-only. The opt-in declaration adds
the tagged JSON boolean `same_settings` and three sorted lists to `value`:

- `added`: top-level names present only on the current instance.
- `removed`: names present only in the execution closure's target instance.
- `changed`: names present in both with different values.

For example, changing `preconditions` from approved to denied and renaming the
operation leaves `same_definition` true but makes `same_settings` false. The
report includes `"added": [], "removed": [], "changed": ["preconditions"]`.
The definition, settings and `instance_revision` come from one current target
snapshot per comparison. Separate evaluations can observe different edits.

Both instances already include definition defaults overlaid with placed
overrides. Explicitly setting the default therefore counts as equal. The
comparison uses sorted-key JSON encoding: nested object order is immaterial,
array order matters, and `false` differs from `0`. Neither setting values nor
resolved invocation inputs or live capability details are returned. Equality
does not authorize another invocation or reconcile an unresolved job.

## Compare and retain

Publish the adapter using the normal retained-source process, then add its
instance and wire a JSON Value containing the selected execution Ref to its
`execution` input. A preview can use the same read path and does not submit work.
For a durable comparison, explicitly submit the adapter's `run` action with the
selected Ref as an ordinary input:

```python
comparison = runtime.invoke({
    "id": "compare-run-7-to-placement-1",
    "op": "execution.submit",
    "args": {
        "target": {"node": comparison_node, "port": "run"},
        "expected_definition": comparison_instance["definition"]["revision"],
        "inputs": {"execution": {"kind": "json", "value": execution_ref}},
        "parent": None,
    },
})
comparison_execution = comparison["refs"]["execution"]
value = runtime.read({"kind": "execution_output", "execution": comparison_execution,
                      "port": "value"})
same = runtime.read({"kind": "execution_output", "execution": comparison_execution,
                     "port": "same_definition"})
```

The comparison action is a separate local read occurrence; it never replays the
original execution. If the original target was renamed, the comparison still
uses the execution's exact target Ref. If that same instance adopted another
definition, the captured reference stays unchanged and `same_definition` is
false. Another instance with the same name cannot stand in for the target.

Saved output remains readable after reopening the workspace. A malformed,
foreign, non-execution, or missing execution reference produces a bounded error;
correct it with a new comparison action rather than resubmitting the original
work. Read and compare do not restore provider capabilities or inspect remote
handles. A true `same_definition` establishes declaration identity only: it says nothing
about input freshness, handle validity, provider state, or authority to inspect
or change external work. The reported current definition and instance revision
are the current snapshots observed by that comparison; a later edit requires a
new comparison to obtain fresh evidence.

For an opt-in run, read `same_settings` with the same `execution_output`
request and comparison execution Ref. Restoring the earlier settings makes a
new evaluation equal, but `/api/read` still returns the retained differences,
revision and definition Sources after reopen. A missing or malformed captured
target or settings object is an integrity error, not an empty settings map.
Before returning any opt-in output, the reader checks the captured target's
definition body against the immutable definition and revision pinned by the
execution, not the definition placed today. Missing or inconsistent evidence
returns `integrity_error`; a later valid adoption can still compare unequal
definitions with equal settings.
