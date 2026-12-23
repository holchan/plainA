# Occurrence source reader

`occurrence_source_definition(code)` declares an ordinary `read` / `local_read`
leaf with a JSON `request` value, a null `run` action, and `text` and `identity`
outputs. The request is exactly `{ "execution": Ref, "node": Ref }`.

The reader inspects the named execution and its immutable closure through the
runtime, then requires the exact node reference to be present in that closure
and to contain a Python implementation. It reads only the retained capture
named by that historical `Code` record. It never follows the current placement,
opens the current File, imports or compiles the captured code, invokes the
provider, or submits a command.

The `text` observation preserves the capture's containing digest, encoding and
saved selection, and adds the historical definition source. The `identity`
JSON value is exactly the closure identity tuple: `execution`, `closure`,
`node`, `definition`, and the complete `code` record (including `entrypoint`
and `artifact_sha256`). The capture digest identifies the containing retained
bytes; the `Code.sha256` identifies the selected executable text, so selected
captures are not confused with their container digest.

Requests, including their source list, are detached and bounded to 65,536
bytes, depth 16, and 16,384 values. A missing or foreign reference, non-Python
composition, malformed selection, or integrity mismatch returns an explicit
error and no partial value. Runtime's existing output limits bound the complete
result.

## Catalog and provider boundaries

Catalog inspection describes an authored definition. This reader starts from a
saved execution and resolves the definition captured in that occurrence, so a
later adoption of the placed node cannot change the answer. Reading an external
provider implementation is a different operation: it would require a provider
owned source reference and authority. This reader only reads plainA's retained
Python capture and performs no external operation.
