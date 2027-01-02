# Inspect a supplied binary ZIP

`plaina.zip_unpack.unpack_zip(octets)` inspects one complete supplied ZIP and
returns ordered records with exactly `name`, `directory` and `octets`. It delegates
all ZIP parsing and validation to public `plaina.archives.open_archive`. It never
registers a File, reads a capture, extracts a member or publishes filesystem data.
Names retain their original spelling and order; contents remain raw integer
octets, including non-UTF-8 data. Directories have empty octets. An empty ZIP gives
`[]`. No partial result escapes if a later member fails validation.

This executable example authors a protocol fixture independently with Python's
standard library. No ZIP pack node is needed:

```python
from io import BytesIO
from zipfile import ZipFile, ZIP_STORED
from plaina.hex_nodes import decode_hex
from plaina.zip_unpack import unpack_zip
from plaina.json_projection import project_values
from plaina.serialization import encode_json

stream = BytesIO()
with ZipFile(stream, "w", compression=ZIP_STORED) as archive:
    archive.writestr("reports/", b"")
    archive.writestr("reports/a.txt", b"A\r\n")
    archive.writestr("raw.bin", bytes([0, 255]))
supplied_hex = stream.getvalue().hex()
members = unpack_zip(decode_hex(supplied_hex))
assert members == [
    {"name": "reports/", "directory": True, "octets": []},
    {"name": "reports/a.txt", "directory": False, "octets": [65, 13, 10]},
    {"name": "raw.bin", "directory": False, "octets": [0, 255]},
]
assert encode_json(project_values(members, ["name"])).decode("utf-8") == (
    '["reports/","reports/a.txt","raw.bin"]')
```

Compose the same operations as ordinary nodes:

```text
Text(supplied_hex) -> Hex Decode -> Unpack -> Projection(path=["name"]) -> Encode JSON
                                        -> JSON Select(path=[2,"octets"])
```

Projection produces the report above; Select produces `[0,255]`. Use
`text_definition`, `hex_definition(code, "decode")`, `unpack_definition(code)`,
`projection_definition`, and `node_library.node_definition` with `"encode_json"`
or `"select"`. Set each path input to its tagged JSON value in instance settings.
Connect each producer's `value` to the next node's `input` using `graph.edit`.
See [hex nodes](hex-nodes.md) for the shared source-publication and graph contracts.

`unpack_definition(code)` detaches its Code record and selects `execute_unpack`.
Publish the actual installed `plaina.zip_unpack` module bytes through
`file.reference`, `source.capture` and `definition.put`, with their SHA-256 and
Runtime's non-null installed `artifact_sha256`. Runtime verifies both pins.
The factory itself performs no I/O. The declaration is a pure Python leaf with
`effects=[]`, empty object state and defaults, a required `input` value port, a
one-cardinality null-schema `run` action and a `value` output. Input is exactly
the Hex Decode octet-output schema; output is the generic tagged-JSON schema.

`execute_unpack(context, inputs)` accepts the ordinary observation shape
`{"input":{"value":{"kind":"json","value":[...]},"sources":[...]}}`
and returns `{"value":{"kind":"json","value":[MEMBER,...]}}`. It does not
invent Source records or digests for derived data. Runtime alone owns provenance,
captured code revisions and execution.

## Bounds and failures

Supply a built-in list of at most 16384 built-in integer octets in `0..255`.
Booleans, subclasses, iterators and coercible values are rejected, including
invalid later octets. Callers must not mutate inputs during validation.
The complete tagged input and output are validated and detached using public
`Limits(max_bytes=65536,max_depth=16,max_values=32768)`. The leaf additionally
bounds its complete observation request (including inherited sources) and output
map. JSON punctuation counts; a helper result can fit while the leaf wrapper
does not. A result over budget is refused in full, never truncated.

The archive validator receives
`Limits(archive_bytes=16384,entries=32,member_bytes=16384,total_bytes=16384)`
with its default ratio (100), depth and portable-path restrictions. Only stored
and DEFLATE ZIPs are supported. The expanded byte limit applies across members.
Two 8192-byte members fit that limit. Adding one byte to the second member
rejects the whole ZIP even if the compressed input and JSON result both fit.
Every member is checked, including CRC, even
when a downstream selection would ignore it. Nested archives remain opaque
octets. Traversal, case collisions and other unsafe paths are refused. Malformed,
CRC-damaged and trailing ZIP data are refused.

Payload-free `ApiError` results use `invalid_command` for malformed payloads/ZIPs,
`invalid_utf8` for invalid Unicode in serialization, `size_limit` for archive or
codec bounds, `unsupported_operation` for unsupported ZIP features and
`invalid_selection` for unsafe or colliding names. Their message is
`ZIP inspection rejected`. Runtime admission and cumulative evaluation budgets
still apply independently.

## Retain, correct and reopen

Construction, publication, placement, wiring, preview and Text edits create no
occurrences. Preview with `runtime.evaluate({"node": node,"port":"value"})`.
To retain Unpack deliberately, use the placed Unpack instance and its current
definition revision:

```python
request = {
    "id": "retain-supplied-zip", "op": "execution.submit",
    "args": {
        "target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": {}, "parent": None,
    },
}
receipt = runtime.invoke(request)
execution = receipt["refs"]["execution"]
evidence = runtime.inspect(execution)["body"]
saved = runtime.read({"kind":"execution_output","execution":execution,"port":"value"})
```

Check `evidence["status"]` and `error`; acceptance alone does not prove success.
One deliberate Run retains one Unpack result, its exact input observation,
consumed upstream state/definition revisions and captured code pins. Pure
upstream evaluation creates no producer occurrences; downstream nodes do not run
unless evaluated or submitted separately. Supplied octets create no File or
publication commands.

Changing the Text producer through revision-checked `state.compare_set` changes
fresh previews and Runs with fresh command IDs. Old evidence remains unchanged.
After closing and reopening the workspace, saved reads and exact-command replay
return historical evidence without a leaf invocation or new occurrence. Reusing
an accepted ID with different arguments yields `command_conflict`.

Wrong tags and missing inputs refuse admission. Admissible octets containing an
invalid ZIP, such as Text `"50524b"` decoded to `[80,82,75]`, reach the leaf:
preview reports the error without persistence, while deliberate Run retains a
failed occurrence with `outputs=null`. A CRC failure in the last member also
leaves no earlier member available for Select or Projection. Reading the failed output reports
`execution_unsuccessful`. Correct the same Text producer, then submit a fresh
command ID. Both failed and successful records survive reopen. Replaying the
failed command does not retry it.

## Candidate verification

From the checkout root in PowerShell, use the development interpreter and a
fresh directory for each build, following [development](development.md).
The builder installs the wheel only into the new target directory.

```powershell
$python = '.venv/Scripts/python.exe'
$scratch = Join-Path 'C:/tmp' ('plaina-zip-' + [guid]::NewGuid().ToString('N'))
& $python -B tests/test_zip_unpack.py $scratch
if ($LASTEXITCODE) { throw 'Candidate installation failed' }
$env:PYTHONPATH = Join-Path $scratch 'target'
$env:TEMP = Join-Path $scratch 'temporary'
$env:TMP = $env:TEMP
& $python -B -m pytest tests/test_zip_unpack.py -q -p no:cacheprovider -W error
```

The builder records wheel/module hashes in `provenance.json`. Tests compare
installed and source bytes, publish real captures and exercise actual workspace
close/reopen, retained failures, revision changes and replay. Full configured
qualification of the merged candidate remains the integrator's responsibility.
