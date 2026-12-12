# Reverse supplied JSON reports

`plaina.json_reverse.reverse_values(values)` reverses the positions of an
already supplied JSON array. For chronological reports, the last report becomes
the first:

```python
from plaina.json_reverse import reverse_values

assert reverse_values([1, {"id": "a"}, None, False, 1]) == [
    1, False, None, {"id": "a"}, 1]
assert reverse_values([]) == []
assert reverse_values([[1, 2]]) == [[1, 2]]
```

Members are never compared, sorted, deduplicated or dereferenced. Nested arrays
keep their original order. Null, booleans, integer versus float types, both
floating zero signs, Unicode and duplicates survive. Returned containers are
fully detached from the caller and each other, including repeated aliases.
Do not mutate inputs during a call.

The input must be a built-in list of at most 1024 members. Supported members
are built-in null, boolean, integer, finite float, string, list and object values
with built-in string keys. Unsupported families, subclasses, cycles and
nonfinite numbers raise `ApiError` with `invalid_command`. Invalid Unicode uses
`invalid_utf8`; excessive members, bytes, nesting, value occurrences or integer
conversion use `size_limit`. Errors contain no supplied payload. There is no
coercion, truncation or partial output.

Validation and detachment use the public serialization codec with
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. The complete request
`{"input": {"kind": "json", "value": values}}` is validated before reversal,
even for a singleton or later invalid nested member. The complete output
`{"value": {"kind": "json", "value": result}}` is validated under the same
bounds before returning. These wrappers consume budget too. Positional reversal
preserves serialized size, nesting and occurrence count; it adds no member
wrappers. A bare array fitting the limit can still exceed the tagged boundary.
Runtime's own admission and persistence limits remain in force.

## Retain a Reverse node

Capture the actual `json_reverse.py` bytes through ordinary `file.create` and
`source.capture` commands. Pass the capture reference, its SHA-256 and the
installed wheel's `artifact_sha256` in a public Code record to
`reverse_definition(code)`. Publish the returned declaration with
`definition.put`, then place and connect it through `graph.edit`. Publication
verifies source and artifact pins. The factory detaches Code and the declaration;
it performs no publication, reading or evaluation itself. There is one fixed
operation and no operation selector.

The declaration has empty defaults and object state, `pure` behavior and
`effects=[]`. Its required `input` and returned `value` ports use the existing
generic tagged JSON schema with cardinality `one`. The `run` port is a
cardinality-one null-schema action. `execute_reverse(context, inputs)` consumes
the ordinary Runtime Observation on `input` and returns the tagged JSON result.

Compose ordinary nodes as **Text → Decode JSON → Reverse → Encode JSON**.
For example, Text containing
`[{"report":"old","detail":[1,2]},null,false,{"report":"new"}]`
previews as
`[{"report":"new"},false,null,{"detail":[1,2],"report":"old"}]`
(Runtime persists object keys in canonical order).
Publication, wiring, editing and preview create no occurrences and do not
activate attached effect consumers. Submit `execution.submit` explicitly to
retain the consumed observations, source/state/definition revisions and output.

Edit Text and use a fresh command ID for another run. The old output and
evidence survive close/reopen. Identical command replay and saved-output reads
do not reevaluate producers or activate consumers; changing arguments under an
existing ID gives `command_conflict`. Missing or wrong tags refuse before
admission. A well-typed payload that fails Reverse's validation retains a failed
occurrence with null outputs; fix the producer and submit a fresh ID without
erasing that failure. No index generation, queue reorder or graph reorder is
involved.

Run the focused checks against a candidate wheel installed into a separate
temporary target, with `PYTHONPATH` pointing to that target (see
[development](development.md)):

```powershell
python -B -m pytest tests/test_json_reverse.py -q -p no:cacheprovider
```

The checks require a real installed artifact identity and compare the captured
module bytes with the candidate source. They exercise FileStore publication,
the editable pipeline, explicit retention, pin refusals and close/reopen recovery.
