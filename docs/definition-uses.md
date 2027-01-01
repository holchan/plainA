# Locate definition placements

`plaina.definition_uses.definition_uses_definition(code)` declares a `read`
node with `local_read` behavior. It accepts a tagged JSON request containing the
selected page `composition` Ref and exact published `definition` DefinitionRef.
Play the node explicitly; its output is generic JSON:

```json
{"kind":"json","value":{
  "composition":{"workspace":"workspace-id","object":"page-instance"},
  "definition":{"ref":{"workspace":"workspace-id","object":"provider-definition"},"revision":"published-revision"}
}}
```

For example, place provider definitions `A` at child keys `west` and `east`,
and `B` at `other`. Capture and decode the request above, bind it to the read
node, and bind the read output to the ordinary `Select` node with path
`["matches", 0]` to choose `west`. Explicitly run the read node to retain its
observation before editing. The output has this shape:

```json
{
  "composition": {"workspace": "workspace-id", "object": "instance-id"},
  "graph_revision": "graph-revision",
  "matches": [
    {
      "key": "west",
      "instance": {"workspace": "workspace-id", "object": "west-instance"},
      "definition": {
        "ref": {"workspace": "workspace-id", "object": "definition-id"},
        "revision": "definition-revision"
      }
    }
  ]
}
```

Matches are direct children only, in the authored graph order. Both the
published definition Ref and revision must match exactly; labels, ports, and
compatible candidates are not placement identity. The node validates the
revision through `DefinitionCatalog`, then obtains the selected page's current
graph revision, authored child records, and child instance map from one runtime
inspection. Incomplete child maps fail as a whole rather than returning a
partial selection. A foreign, stale, missing, or wrong-kind reference is refused.
The request and result use the read leaf's bounded JSON encoding.

Adopt `B` at `west` with a `graph.edit` that uses the returned `graph_revision`.
The next read lists only `east`; the adopted child retains its instance Ref but
now uses the exact `B` DefinitionRef. Repeating the edit with the old graph
revision conflicts. A separately placed page is never searched or used to
repair a missing selection; choose that page explicitly in a new request.

The node does not recurse, inspect provider capabilities, import child code,
access credentials, or call a provider. Reads describe the current page only;
selection and adoption are separate. After restart, read the retained execution
output to recover the earlier list and its original revision, then run the
reader again to get the current list. A lookup does not reserve placements: on
conflict, read and choose again. Restoring an old list is not a rollback or
proof that an old provider effect can be repeated safely.
