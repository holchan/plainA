# Placement-derived replacement requests

A hand-maintained `required_ports` list drifts when an author adds or removes a
wire. Publish `placement_ports_definition(code)` from a retained capture of
`plaina.placement_ports`, its SHA256, and the installed artifact SHA256. It is a
`read`/`local_read` leaf: it inspects the selected composition and child through
`Context.runtime.inspect`, but never executes either definition or reads a
catalog. No provider is called and discovery grants no capability approval.

Give its `selector` input the current tagged JSON object:

```json
{"kind":"json","value":{"composition":{"workspace":"...","object":"..."},"expected_revision":"...","child":"Report"}}
```

Place the reader and a current [catalog node](catalog.md#querying-through-a-node)
in a separate composition so editing the selector doesn't change the graph
being inspected. Connect `derive.request` to `search.request` with an ordinary
`current` binding. The output has exactly the catalog request port schema;
its value is `{"kind":"json","value":{"required_ports":[...]}}`. The
`placement` output also reports the selected owner revision, child instance,
and child DefinitionRef for a caller that wants a visible identity alongside
the shortlist. Both outputs carry owner/child definition Sources.

The selector is deliberately a snapshot, not a live subscription. Read the
owner graph revision from `inspect(composition)`, select the child key shown in
that graph, and update the selector after an edit. A stale revision, foreign
owner, non-composition, missing child, or empty connected-port set is an error;
none means “search every definition.” The reader checks the placed instance
against the child declaration and rechecks the owner after inspecting the
pinned definitions. There is no lock across preview and a later edit.

Required ports are collected once in child declaration order. Incidence
includes bindings in either direction, action targets, exposed endpoints, and
gate sources on routes or exposures. `$entry` and `$succeeded` are action roles,
not declared child port names. Defaults and unconnected declarations are not
requirements. Catalog matching compares the exact complete port shapes on one
definition; a match is a shortlist, not proof of source availability, installed
capability, approval, or successful execution.

Preview `search.value` with `/api/evaluate` without submitting a command. For
example, a Report with an action route to `run`, a wire into `in.manifest` and
two consumers of `out.report` requires three ports. Disconnecting both consumers
and explicitly updating `expected_revision` removes only `out.report`. The
[catalog limits](catalog.md#finding-a-replacement-for-connected-ports) apply:
1–32 distinct ports and 65,536 bytes for the complete tagged request.

To keep the **request and identity together**, explicitly submit the reader's
`run` action. Save that execution Ref and read both observations after reopening:

```python
request, placement = [
    runtime.read({"kind": "execution_output", "execution": execution, "port": port})
    for port in ("request", "placement")
]
```

The `placement` value contains the selector fields, `instance`, `definition`
and `owner_definition`. To keep a **shortlist**, separately submit the catalog
node's `run` and read its `value` output. That action resolves the request
again. Neither action plays Report or changes previously retained evidence.

For adoption, choose a returned DefinitionRef deliberately and issue the
existing `graph.edit` `adopt` operation with the owner's current
`expected_revision`. The runtime validates the new placement; a stale revision
conflicts rather than overwriting newer wires. Re-read the graph, derive a new
selector, and review a new shortlist after conflicts or connection changes.
Adoption does not replay prior work; later explicit execution is a separate
choice.
