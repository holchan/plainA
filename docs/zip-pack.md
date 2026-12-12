# Package supplied binary ZIP members

`plaina.zip_pack.pack_zip(entries)` returns a complete ZIP as an integer octet
list. Supply ordered objects containing exactly `name` and `octets`:

```python
from io import BytesIO
from zipfile import ZipFile
from plaina.zip_pack import pack_zip

octets = pack_zip([
    {"name": "payload.bin", "octets": [0, 255, 128, 13, 10]},
    {"name": "empty.txt", "octets": []},
])
with ZipFile(BytesIO(bytes(octets))) as archive:
    assert archive.namelist() == ["payload.bin", "empty.txt"]
    assert archive.read("payload.bin") == b"\x00\xff\x80\r\n"
    assert archive.read("empty.txt") == b""
    assert archive.testzip() is None
```

Entries and octets must be built-in lists, members built-in dictionaries, names
nonempty strict Unicode strings, and octets built-in integers from 0 through 255.
Booleans and subclasses reject. Empty input produces a valid empty ZIP. Names,
order and empty members are preserved. Members use ZIP_STORED, timestamp
1980-01-01 00:00:00 and regular-file mode 0600, without comments or extra fields.
Identical input produces identical bytes.

Names follow the public [archive validator](archives.md): portable relative `/`
paths, without traversal, Windows device names, case/NFC collisions or conflicts
with implicit parent directories. Directory records reject. Names are never
normalized or renamed. Packaging reads no Files or captures, registers nothing
and publishes nothing; the returned ZIP is supplied data rather than a File.

## Compose and retain

`pack_definition(code)` declares a pure Python leaf with empty state/defaults and
no effects. Its required `input` is generic tagged JSON, its `run` action has
cardinality one and null schema, and its `value` is the same tagged octet-list
schema accepted by [Encode Hex](hex-nodes.md) and [Encode Base64](base64-nodes.md).
`execute_pack(context, inputs)` implements the ordinary Runtime observation ABI.
There is no operation selector; unsupported Code fields or malformed declarations
reject. Construction and wiring do not execute the writer.

Capture the installed `plaina.zip_pack` module using `file.reference` and
`source.capture`, then supply its capture Ref, SHA256 and the installed artifact
SHA256 in the ordinary [Code record](runtime.md). Publish the declaration with
`definition.put` and place it with `graph.edit`. An editable composition is:

```text
Text -> Decode JSON -> Pack ZIP -> Encode Hex
```

Set Text to the JSON array shown above. Decode JSON uses the existing
`node_library.node_definition(code, "decode_json")`; Encode Hex uses
`hex_definition(code, "encode")`. Connect each `value` to the next `input`.
Preview Pack's `value` for ZIP octets, or Hex's `value` for transport text.
Preview creates no occurrence or persistence mutation. A value wire submits no
work. Submit Pack's own action to retain the package:

```python
# runtime and pack_node refer to the open workspace and placed Pack instance.
receipt = runtime.invoke({"id": "retain-package", "op": "execution.submit", "args": {
    "target": {"node": pack_node, "port": "run"},
    "expected_definition": runtime.inspect(pack_node)["body"]["definition"]["revision"],
    "inputs": {}, "parent": None}})
if receipt["disposition"] != "accepted":
    raise RuntimeError(receipt["error"])
execution = receipt["refs"]["execution"]
record = runtime.inspect(execution)["body"]
if record["status"] != "succeeded":
    raise RuntimeError(record["error"])
output = runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})
```

Runtime owns the occurrence, original resolved observations, consumed state and
definition revisions, captured code/topology and saved output. The derived ZIP
does not mint a capture digest for member bytes. Submit Hex's own `run` under a
fresh ID to retain its current transport result. Each explicit command reads the
current upstream values; separate commands do not lock the producer together.

## Limits and correction

At most 32 members, 8192 aggregate raw bytes and 16384 completed ZIP bytes are
accepted. Headers and central-directory names count toward the container limit.
Complete tagged requests/results, including the leaf input observations and
output map, must also fit public serialization limits of 65536 UTF-8 JSON bytes,
16 container levels and 32768 value occurrences. These limits can reduce usable
capacity. Runtime budgets are unchanged. Inputs detach before writing; callers
must not mutate them during validation. Temporary ZIP allocation is bounded by
the accepted member counts, encoded names and raw data. This is a complete-value
operation, without streaming or partial output.

`ApiError` categories contain fixed payload-free messages: `invalid_command` for
malformed members, octets, unsafe paths or collisions; `invalid_utf8` for invalid
Unicode; `size_limit` for resource excess. Wrong tags and unsupported declaration
data fail visibly. Runtime can refuse bad input types before admission. A
well-typed JSON request with a bad later member instead retains an accepted
occurrence with status `failed`, its original inputs and null outputs. Acceptance
alone is not success.

Correct the Text state using `state.compare_set` with its current revision, then
preview or explicitly submit a fresh command ID. New work adopts the edit; old
outputs and failure evidence retain their consumed revisions across workspace
close/reopen. Replaying the identical accepted command retrieves its receipt
without reevaluation; changed arguments under that ID conflict. Reading saved
outputs never reruns the writer. Reopening submits nothing.
