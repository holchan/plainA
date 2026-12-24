# Placement comparison

`placement_comparison_definition(code)` creates an ordinary `read` /
`local_read` Python leaf. Its `execution` input is explicit tagged JSON containing
an execution `Ref`; it does not discover a run from a name, child key, provider
handle, or latest-history query. The `run` action deliberately retains a
comparison, while evaluating either output reads only the supplied execution and
its current target instance.

The `value` output returns the execution Ref, its exact target `PortRef`, the
captured and current `DefinitionRef` records, and the current instance record
revision. `same_definition` is a tagged JSON boolean. Equality compares both
fields of the complete DefinitionRef, not display labels, operation names, or
child keys. Output Observations preserve definition Sources for the captured
and current revisions; equal definitions are listed once.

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
handles. A true result establishes declaration identity only: it says nothing
about input freshness, handle validity, provider state, or authority to inspect
or change external work. The reported current definition and instance revision
are the current snapshots observed by that comparison; a later edit requires a
new comparison to obtain fresh evidence.
