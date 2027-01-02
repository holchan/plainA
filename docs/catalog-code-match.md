# Find definitions that use a report's preparation code

Start with the saved report execution and the preparation node's Ref. Give
both to the [occurrence source reader](occurrence-source.md), even if the
placement has since adopted a different definition. Use the `code` field of
its `identity` output, not the current placement or the digest on `text`.

```python
from plaina.catalog import DefinitionCatalog, catalog_definition

identity = runtime.evaluate({"node": reader, "port": "identity"})
code = identity["value"]["value"]["code"]
filters = {"code": code, "port_id": "manifest", "direction": "out", "limit": 1}
page = DefinitionCatalog(runtime.workspace).query(**filters)
```

For a [catalogue node](catalog.md#querying-through-a-node), publish
`catalog_definition(catalog_module_code, allow_code=True)` with the retained
catalogue module's own Code. Place or explicitly adopt that definition and
set `request` to `{"kind": "json", "value": filters}`. The ordinary
`catalog_definition(catalog_module_code)` request type stays unchanged, and
existing nodes do not gain the field automatically.

The selector requires a complete public Code. Its `source` must be a Ref in
this workspace. The catalogue checks that identity without opening the
capture or checking that it still exists. Python definitions match on the
literal `entrypoint`, `sha256` of the selected executable UTF-8 bytes and
`artifact_sha256`. Two captures of the same code can match even when their
containing files differ. Malformed records, extra fields and invalid digests
fail with `invalid_selection`; a foreign Ref fails with `missing_reference`.
Omit `code` rather than passing null to search without this restriction.

The catalogue intersects all filters before counting and paging. Two matching
`prepare_report` definitions give `total: 2`, even with `limit: 1`; request
`offset: 1` for the second. Compare the full DefinitionRefs, not just revisions.
No match gives zero entries. If the cursor changes between pages, restart the
live search. Explicitly run the query to retain a page: `execution_output`
still returns that page after reopening, even if a fresh evaluation finds
more definitions.

Discovery neither imports the matched code nor calls a provider. It lists
definitions, not placements. Equal code does not establish compatible settings
or wiring, a current installation of the artifact, or provider availability.
