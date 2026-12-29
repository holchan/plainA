# Read and publish ZIP contents

Use `plaina.archives` to list ZIP members, decode selected text, export retained
text captures, or publish selected members as immutable owned Files. Linking an
external File leaves it in place. Reading a retained capture uses its saved
contents, even if the external file has since changed or disappeared.

## Try the example

Requires Python 3.13 or later and an installed plainA wheel containing archive,
runtime and File support. From the repository root, with that environment active:

```powershell
python -B -X utf8 examples/archives.py
```

The example creates a temporary workspace, captures notes, edits the external
notes, and exports the retained text. It reads the archive through a text node,
explicitly publishes one member, and checks the saved capture and actual file
bytes after reopening the workspace. It removes its temporary files on exit.

```text
Retained text: 'alpha😀\r\nβeta\n'
Members: ['研究/notes.txt']
Published: 1 immutable File
Reopened bytes: exact
```

## Open bytes and select text

For ZIP bytes already available to a Python caller:

```python
from pathlib import Path
from plaina.archives import open_archive, list_members, decode_text

archive = open_archive(Path("notes.zip").read_bytes())
print(list_members(archive))
text = decode_text(archive, "研究/notes.txt")
first_character = decode_text(archive, "研究/notes.txt", selection={"start": 0, "end": 1})
```

The caller owns the initial filesystem read; `open_archive` bounds and validates
the supplied bytes. It checks **every member**, including unselected files and
empty directories, before returning. For DEFLATE, it requires a complete stream,
no extra compressed data, the exact expanded length and the CRC of all expanded
bytes. A forged size or CRC cannot turn a member into a valid text prefix.

`list_members` returns names, directory flags, expanded byte counts and CRC32
values in archive order. `select_members(archive, names)` returns non-directory
members in the requested order. Names are exact, case-sensitive strings; no
globbing or implicit selection occurs, and repeated names reject.

`decode_text` requires strict UTF-8. Its optional selection uses zero-based,
half-open Unicode code-point offsets, preserving CRLF, combining marks and
supplementary characters. Binary members remain available as library bytes;
invalid UTF-8 rejects when decoded or selected for text publication.

## Use retained File captures

Public File reads support UTF-8 text rather than arbitrary binary blobs. Store
a ZIP as canonical base64 ASCII text in a `.zip.b64` File to use it through a
retained capture. Whitespace, noncanonical padding and data-URL prefixes reject.

```python
import base64
from plaina.archives import read_archive, export_archive, publish_text

# runtime, owner and notes_capture refer to an open workspace and retained notes.
exported = export_archive(runtime, [("研究/notes.txt", notes_capture)])
receipt = runtime.invoke({"id": "save-zip", "op": "file.create", "args": {
    "owner": owner, "relative_path": "notes.zip.b64",
    "content": base64.b64encode(exported.data).decode("ascii"),
    "encoding": "utf-8", "immutable": True}})
if receipt["disposition"] != "accepted":
    raise RuntimeError(receipt["error"])
archive = read_archive(runtime, receipt["refs"]["capture"])
published = publish_text(runtime, archive, ["研究/notes.txt"], owner=owner,
                         prefix="Imports", command_id="publish-notes")
```

`export_archive` takes explicit `(safe_relative_name, capture)` pairs. It reads
each retained text observation and encodes it as UTF-8, including any selection
already saved in the capture. It returns a ZIP using stored members and a fixed
timestamp. Export does not refresh live Files or publish anything.

`read_archive` reads only the specified retained capture. Its `sources` identify
the captured **base64 text bytes**; `archive.sha256` identifies the decoded ZIP
bytes. `archive.data` retains the exact original headers, comments and member
order. Export also returns the consumed source records in `sources`. Keep these
records if you need the original input lineage: creating a new File does not
automatically record the export derivation. There is no separate archive store.

## Bounds and supported ZIPs

Pass `limits=Limits(...)` to `open_archive`, `read_archive` or `export_archive` to
lower these limits. They cannot be raised above the defaults:

| Resource | Maximum |
| --- | --- |
| ZIP input or exported ZIP | 1,048,576 bytes |
| Entries, including directories | 128 |
| Expanded bytes per member | 1,048,576 |
| Total expanded bytes | 4,194,304 |
| Expanded/compressed bytes per member | 100 times the compressed size, with a one-byte denominator minimum |
| Path depth | 16 components |
| Path / component length | 1024 / 255 Unicode code points |

Directory allocation and declared sizes are checked before decompression. Actual
output is capped by the member, remaining total and ratio budgets independently
of declared expanded sizes. At most one additional output byte is requested to
detect an exceeded budget; it is never accepted. Input byte limits also bound
compressed data. Nested archives stay opaque; there is no recursive expansion.

Public File's separate 1 MiB text limit applies to base64 transport. Base64 alone
reduces the maximum ZIP to 786,432 bytes; command and observation serialization
may reduce the available budget further. `publish_text` revalidates the original
archive using default limits before issuing any File commands.

Ordinary stored and DEFLATE ZIPs are supported, including data descriptors.
ZIP64, split volumes, prefixed/self-extracting archives, trailing bytes,
encryption, unsupported flags/versions and other compression methods reject.
Local headers, compressed ranges and data descriptors must agree with the
directory. No `extract` or `extractall` writes are performed.

Names must be portable relative paths with `/` separators. Traversal, empty or
dot components, absolute/drive/UNC paths, backslashes, control/NUL characters,
Windows reserved characters/devices and trailing dots/spaces reject. Symlinks
and special files reject. Exact duplicates, case collisions, NFC-equivalent
names and conflicts between files, directories and implicit parents reject.
Device aliases include `CON .txt`, `CONIN$`, `CONOUT$` and COM/LPT superscript
1/2/3 aliases with extensions, in any case and any component. Original spelling
is preserved for selection and publication; names are never normalized or truncated.

## Publication failures and retries

`publish_text` validates the complete archive, all selections, selected UTF-8
and target names before the first `file.create`. It applies the pure
`plaina.sources.validate_owned_relative_path(value)` interface used by FileStore
create/rename to the prefix and every combined selected destination. In addition
to ZIP's character-count and depth limits, each destination component must fit
255 UTF-16 code units on Windows (two per supplementary character), or 255
filesystem-encoded bytes elsewhere. The owned relative path limit is 1024 Unicode
characters. These checks need no FileStore, workspace or filesystem inspection.
Deterministic name refusals raise `ArchiveError` with code `unsafe_path`, issue
zero runtime commands and create no receipts or File journals. Correct the name
and explicitly import again; the unused command ID can be reused.

After preflight, publication creates separate immutable Files under `prefix`,
returning ordered `{member, receipt}` records.
Preflight does not check destination occupancy, access rights, filesystem races
or root-dependent absolute-path limits. Failures at those later boundaries can
leave a partial import with earlier accepted Files and receipts intact. There is
no all-archive transaction, rollback, automatic retry or batch recovery journal.

`ArchiveError.code` identifies format, transport, path, selection and resource
refusals. On a File rejection, `PublicationError.receipts` includes prior accepted
receipts and the rejecting receipt; `member` identifies the failure. Previously
accepted Files remain, and existing foreign data is not overwritten.

An exception from `invoke` sets `PublicationError.unknown=True` and retains only
acknowledged receipts. The attempted member may already exist. Inspect and
reconcile the original command before retrying. Retain the archive, ordered
selection, prefix and command ID. Publication uses IDs `command_id:0`,
`command_id:1`, and so on. Reusing identical commands retrieves their receipts;
changed arguments conflict. A new ID starts a distinct attempt and may collide
with existing paths. File recovery belongs to the File store. An accepted File
receipt does not also update another node's references or state.

## Use archive read nodes

`archive_definition(code, operation)` declares a stateless `local_read` leaf for
`list`, `text`, `export` or `export_capture`. `code` binds the module's retained
source capture and SHA256, the matching `execute_<operation>` entrypoint and
the installed wheel artifact SHA256.
The example shows how to capture the installed module and create the definition.

List and text take a Capture Value containing base64 ZIP text. The text leaf
also takes a Text Value naming one member. Outputs are ordinary JSON listings or
Text Values with capture and definition sources. Editing, connecting, inspecting
and reopening do not publish Files. Evaluation reads retained bytes and does not
refresh an external File or submit an execution.

List and Text each append a `run` input action (cardinality `one`, null schema)
after their existing value ports. Submit that action directly to retain an exact
observation, independently of any downstream consumer:

```python
# list_node and text_node are placed instances with archive/member value inputs.
receipt = runtime.invoke({"id": "retain-member-list", "op": "execution.submit", "args": {
    "target": {"node": list_node, "port": "run"},
    "expected_definition": runtime.inspect(list_node)["body"]["definition"]["revision"],
    "inputs": {}, "parent": None}})
if receipt["disposition"] != "accepted":
    raise RuntimeError(receipt["error"])
execution = receipt["refs"]["execution"]
observation = runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})
if "error" in observation:
    raise RuntimeError(observation["error"])
# Use text_node and a fresh command id to retain the selected member text.
```

Preview returns a current observation without saving an execution. An explicit
List/Text run saves its tagged output and consumed input/source evidence; reading
that execution output after close/reopen never recomputes it. Both read the
already retained base64 capture, so changing or deleting the external original
affects neither saved nor current archive readings. The source digest identifies
the base64 text, not the decoded ZIP; reading a member creates no member File or
member capture provenance. Runtime may retain the member-name Text input as a
derived capture, which is distinct from member contents.

Connect List to ordinary JSON Select and Encode, or Text to Join, and connect a
consumer to an explicit sink using value bindings. Graph bindings require equal
schemas: refine Select's `input` schema to List's JSON array envelope when
authoring that declaration. Capturing List/Text submits only that read occurrence;
a value wire does not run a consumer, write the sink or publish a File. Request
the sink's own action separately to write. Publication through `publish_text`
remains a separate operation with the durability limits described above.

To change a wired capture or selected member, use an ordinary state-bearing
producer and `state.compare_set` with its current state revision. Preview and
fresh explicit reads use the replacement, while prior execution outputs and
ordered inputs retain the original evidence. Replaying the original identical
accepted command returns its receipt without another read or effect; changed
arguments under that ID return `command_conflict`.

Previously persisted value-only List/Text declarations remain unchanged and can
still preview after reopen. Direct submission of `run` on those declarations
refuses `missing_port`. Publish the additive declaration with `definition.put`,
then explicitly adopt its ref/revision using `graph.edit` with the composition's
current `expected_revision` and an edit such as
`{"kind": "adopt", "child": "list", "definition": new_definition}`. Adoption
preserves instance identities, compatible state and historical records. There is
no implicit migration or adoption.

Read leaves report unsupported
formats/transport as `unsupported_operation`, damaged or unsafe ZIPs as
`invalid_command`, and preserve size, UTF-8 and selection error categories.
Missing or wrongly tagged required inputs refuse before admission. A well-typed
capture with bad base64, corrupt ZIP bytes, missing member, invalid UTF-8 or an
oversized output can instead yield an accepted occurrence with status `failed`
and null outputs. Inspect the execution and its structured error; acceptance
alone is not success. Correct the producer state and explicitly submit a fresh
command ID. Earlier failure evidence remains readable, and no truncated success
or publication is produced.

These operations do not provide streaming, interruption/resume, external writes
or cross-owner transactions. Resource limits do not provide a hostile-code
sandbox or a latency guarantee.

## Export one saved report

To package one retained File without building a selections array, use
`archive_definition(code, "export_capture")` with `execute_export_capture`.
Connect two ordinary value wires:

- Select the earlier **Retain Text** execution's `capture` port with a
  [saved Capture reader](saved-outputs.md). Connect its `value` to `capture`.
  Use the capture, not the File ref or the original provider's Text output.
- Connect a Text node's `value` to `member`, for example `reports/J7.txt`.
  This is the name inside the ZIP, not a workspace destination.

Preview `value` for canonical base64 ZIP Text. The exporter reads the retained
UTF-8 bytes, including any saved selection, and preserves CRLF. The observation
includes the capture source and the wired Text revision. Preview creates no
File and does not run the provider. Submit `run` to save the export result.
Editing `member` changes the next export, not that saved result. Unsafe names
such as `../bad` reject before publication; correct the Text and submit fresh work.

To read the original after reopening, select the export execution's `value`
with a saved Text reader. Wire it to Retain Text's `content` and explicitly
retain it as `original.zip.b64`. Select **that** execution's `capture` with
a saved Capture reader and wire its `value` to the archive `text` leaf's
`archive` input. Set `member` to the original `reports/J7.txt` and preview
the report. Both export modes share the same ZIP and observation limits.

## Compose an export with text consumers

The export leaf has a `run` input action, one required `selections` value input
and one `value` output. It has empty state, read behavior and only `local_read`.
Its entrypoint is `execute_export`; the export declaration and helpers retain
their existing contract. The input is a tagged JSON array, not a list of current File refs:

```python
selections = {"kind": "json", "value": [
    {"name": "研究/notes.txt", "capture": notes_capture},
    {"name": "selected.txt", "capture": selected_capture},
    {"name": "copy.txt", "capture": notes_capture},
]}
# Each capture is a public Ref: {"workspace": "...", "object": "..."}.
```

Each array element contains exactly `name` and `capture`. The complete envelope,
entry count and Ref shapes validate before retained reads; all portable ZIP
paths and collisions also validate before reads. Missing or foreign captures
reject without a successful output. Names retain their spelling and requested
order. Repeating a capture under distinct names is valid. An empty array returns
a valid empty ZIP. A capture's saved code-point selection applies automatically;
no new selection field is accepted. UTF-8, Unicode and CRLF remain exact.

The output is `{"kind": "text", "value": "UEs..."}`: canonical base64 ASCII of
the complete stored ZIP, with fixed timestamps. Connect it to an ordinary Text
Value consumer and then an explicit text sink. For example, given an open
`runtime`, composition `owner`, the export `code` pins described above, and
published `consumer_definition` and `sink_definition` refs with revisions:

```python
from plaina.archives import archive_definition

def invoke(command_id, operation, args):
    receipt = runtime.invoke({"id": command_id, "op": operation, "args": args})
    if receipt["disposition"] != "accepted":
        raise RuntimeError(receipt["error"])
    return receipt

definition = invoke("export-definition", "definition.put", {
    "body": archive_definition(code, "export")})["refs"]["definition"]
export_definition = {"ref": definition, "revision": runtime.inspect(definition)["revision"]}

def wire(source, target):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": "input"}, "order": 0, "read": "current"}}

# Consumer: Text Value input 'input', output 'value', pure behavior.
# Sink: Text Value input 'input', 'run' action, explicit local_commit behavior.
# Its authored implementation writes UTF-8 text to its configured destination.
placed = invoke("place-export", "graph.edit", {
    "composition": owner,
    "expected_revision": runtime.inspect(owner)["body"]["graph_revision"],
    "edits": [
        {"kind": "add", "child": {"key": "export", "definition": export_definition,
                                  "settings": {"selections": selections}}},
        {"kind": "add", "child": {"key": "text", "definition": consumer_definition,
                                  "settings": {}}},
        {"kind": "add", "child": {"key": "sink", "definition": sink_definition,
                                  "settings": {}}},
        wire("export", "text"), wire("text", "sink"),
    ]})["refs"]

# This current observation creates no execution or sink effect.
available = runtime.evaluate({"node": placed["text"], "port": "value"})
if "error" in available:
    raise RuntimeError(available["error"])

# Only this explicit command runs the sink. Replaying this identical command ID
# and arguments retrieves the receipt without another write.
receipt = invoke("save-export-text", "execution.submit", {
    "target": {"node": placed["sink"], "port": "run"},
    "expected_definition": runtime.inspect(placed["sink"])["body"]["definition"]["revision"],
    "inputs": {}, "parent": None})
```

An explicit submission to the export node's own `run` action saves its output
and sources as execution evidence without writing a sink. Current evaluation
does not save an execution, read a current File, refresh a capture, create a File,
publish, or submit downstream work. Changing or deleting external originals
does not change the retained bytes. To edit a wired request, publish a revised
ordinary JSON producer and adopt it through `graph.edit`; fresh work uses that
request while old saved output and sources survive reopening. Reopening sends
nothing. Editing an already placed definition's defaults does not change its
instance settings.

Export Observations carry the consumed capture records in first-use order with
their original refs, containing-byte SHA256 digests and saved selections. The
runtime deduplicates identical sources, so repeated members retain one shared
source record. Definition provenance is added normally. Explicit execution saves
output Observations and also retains text inputs as derived captures; these do
not replace original lineage.

All raw ZIP limits above apply before encoding. Base64 uses
`4 * ceil(zip_bytes / 3)` ASCII bytes: the 1 MiB transport ceiling alone permits
at most 786,432 raw ZIP bytes. Runtime's existing 1 MiB serialized observation
budget includes envelopes and provenance, reducing this maximum further.
Current evaluation also counts all resolved node outputs cumulatively: an
export that fits alone can exceed the budget when passed through another text
consumer. Explicit execution has its own retained-byte accounting. Oversized
requests fail with `size_limit`; there is no truncation or partial successful
ZIP output. Correct or reduce the request and explicitly submit new work.

There is no archive publication node, binary File transport or new import
recovery policy. File publication remains the separate Python `publish_text`
helper or an explicitly authored sink, with its own effect boundary.
