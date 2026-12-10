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

`archive_definition(code, "list" | "text")` declares stateless read leaves with
`local_read`. `code` binds the module's retained source capture and SHA256,
`execute_list` or `execute_text` entrypoint, and installed wheel artifact SHA256.
The example shows how to capture the installed module and create the definition.

Both operations take a Capture Value containing base64 ZIP text. The text leaf
also takes a Text Value naming one member. Outputs are ordinary JSON listings or
Text Values with capture and definition sources. Editing, connecting, inspecting
and reopening do not publish Files. Evaluation reads retained bytes and does not
refresh an external File or submit an execution.

ZIP export and File publication are Python library calls; there is no publishing
archive node or arbitrary binary File transport. Read leaves report unsupported
formats/transport as `unsupported_operation`, damaged or unsafe ZIPs as
`invalid_command`, and preserve size, UTF-8 and selection error categories.
These operations do not provide streaming, interruption/resume, external writes
or cross-owner transactions. Resource limits do not provide a hostile-code
sandbox or a latency guarantee.
