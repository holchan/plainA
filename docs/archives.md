# Archives from retained Files

`plaina.archives` lists, selects and decodes ZIP members, exports explicitly
selected retained text captures, and publishes selected text members as immutable
owned Files. It uses Python's standard-library `zipfile`, with no additional
runtime service, filesystem store, automatic source refresh or mandatory copy
workflow. Linking an existing File leaves it in place.

## Run an example

Requires Python 3.13 and an installed plainA wheel containing the package,
runtime, File and archive modules. From the repository root, in a local virtual
environment with setuptools 80.9.0 and pytest 9.1.1:

```powershell
python -m pip wheel --no-build-isolation --no-deps . --wheel-dir .codex/archive-wheels
python -m pip install --no-deps .codex/archive-wheels/plaina-0.1.0-py3-none-any.whl
python -B -X utf8 examples/archives.py
python -B -X utf8 -m pytest -p no:cacheprovider tests/test_archives.py -q
```

These build commands require the dependency modules and package metadata to be
present. The archive slice alone does not supply them. The example uses and
removes a temporary workspace. It references notes, captures their original
revision, edits the live notes, exports the retained revision, evaluates an
inspectable text leaf, explicitly publishes the selection, closes and reopens.
Expected output:

```text
Retained text: 'alpha😀\r\nβeta\n'
Members: ['研究/notes.txt']
Published: 1 immutable File
Reopened bytes: exact
```

## Operations and transport

| Operation | Boundary and result |
| --- | --- |
| `open_archive(bytes, limits=Limits())` | Native library input. Validates every member and CRC before returning `Archive` with exact original bytes and SHA256. No paths are read or written. |
| `read_archive(runtime, capture, limits=Limits())` | Public `read({kind: "capture", capture: Ref})` only. Requires canonical base64 ASCII text, without whitespace or a data-URL prefix. Returns the archive with the original observation's capture sources. |
| `list_members(archive)` | Ordered names, directory flags, decompressed byte sizes and CRC32 values. |
| `select_members(archive, names)` | Exact non-directory names, once each, in caller order. No globbing or implicit selection. |
| `decode_text(archive, name, selection=None)` | Strict UTF-8; optional zero-based half-open `{start, end}` Unicode code-point selection. CRLF, combining marks and supplementary characters remain exact. |
| `export_archive(runtime, [(name, capture), ...], limits=Limits())` | Public retained reads only. UTF-8 encodes each selected capture observation exactly, including its saved selection. Returns stored ZIP bytes and the consumed source records. No publication or live read. |
| `publish_text(runtime, archive, names, owner=..., prefix=..., command_id=...)` | Revalidates original ZIP bytes, all selected UTF-8 and safe target names, then calls existing public `file.create` separately for each member. Returns ordered `{member, receipt}` records. |

The pinned public Value and File interfaces support UTF-8 text, not arbitrary
binary blobs. A raw `.zip` cannot be read through this File implementation.
Base64 is an explicit application text format carried by existing text captures;
it is not a new Value kind or runtime operation. An external caller may supply
already-read ZIP bytes to `open_archive`, but that is a native library boundary,
not public File capture evidence. Binary members are inspectable/selectable as
library bytes; decoding or publishing them as text rejects invalid UTF-8 before
any publication. Arbitrary binary File publication remains unsupported.

To preserve a produced ZIP through public File operations, explicitly create an
immutable `.zip.b64` File with `base64.b64encode(archive.data).decode("ascii")`.
Retain its receipt/capture and the export's `sources` if original input lineage is
needed. Public `file.create` does not automatically record that derivation. The
capture source digest identifies the **base64 UTF-8 bytes**; `archive.sha256`
identifies the decoded original ZIP bytes. `archive.data` preserves headers,
comments and all original evidence even when only one member is selected. The
module does not persist a separate provenance registry or overwrite that evidence.

## Supported format and bounds

Defaults, which callers may lower but cannot raise:

| Resource | Maximum |
| --- | --- |
| ZIP input | 1,048,576 bytes |
| Central-directory entries, including directories | 128 |
| Decompressed bytes per member | 1,048,576 |
| Total decompressed bytes | 4,194,304 |
| Declared decompressed/compressed ratio per member | 100 |
| Path depth | 16 components |
| Path / component length | 1024 / 255 Unicode code points |

Public File's separate 1 MiB text limit also applies: base64 overhead reduces a
publicly transportable ZIP to at most 786,432 bytes, and public command/observation
serialization can reduce the available budget further. Export uses ZIP_STORED
and a fixed ZIP timestamp, avoiding a freshly created archive failing its own
ratio admission. Input supports ordinary stored and DEFLATE ZIPs. ZIP64, split
volumes, prefixed/self-extracting ZIPs, trailing bytes, encryption, other
compression methods and unsupported member flags/versions are refused.

Central-directory byte layout and entry count are bounded before `zipfile`
allocates its member list. All names, types, declared sizes and ratios are checked
before decompression. Actual member reads are capped, with exact length and CRC
checks, including unselected members and empty directories. Nested ZIP files
remain opaque members; there is no recursive archive expansion. Work and memory
are bounded by input, directory, decompressed-byte and path limits, not archive
history. No latency or hostile-process sandbox guarantee is claimed.

Names must be portable relative paths with `/` separators. Traversal, empty/dot
components, absolute/drive/UNC paths, backslashes, control/NUL characters, Windows
reserved characters/devices, trailing dots/spaces, symlinks and special files
reject. Exact duplicates, case collisions, NFC-equivalent names and collisions
between files, directories and implicit parent paths reject. Original spelling
is preserved, not normalized in the output. Selection uses that exact spelling.
ZIP metadata is untrusted; no `extract`/`extractall` writes are performed.

## Nodes and publication failures

`archive_definition(code, "list" | "text")` declares ordinary stateless **read**
leaves with `local_read`. `code` must bind this module's source capture/digest,
`execute_list` or `execute_text` entrypoint and installed wheel artifact SHA256.
The archive input is an existing Capture Value; the text operation also takes a
Text Value naming one member. Outputs are ordinary JSON listing or Text Values,
with original capture provenance. Runtime adds definition provenance. These
declarations have no action port and cannot publish Files. Editing, graph
connection, inspection and reopen do not execute publication. Explicit evaluation
may decode retained bytes; it does not create an execution or refresh a live File.

Import and export's binary handling and publication are direct Python library
boundaries in this slice. No export/import runtime node or new public protocol is
claimed. A future explicit publishing leaf must declare `local_commit` and use
the same public File commands; it must not become previewable through a pure/read
wrapper. Streams, Work/wake, interruption/resume, external writes and cross-owner
transactions are not supplied here.

`ArchiveError.code` identifies format, transport, path, selection and limit
refusals. Read leaves translate these to the pinned public Error categories;
unsupported binary/format transport gives `unsupported_operation`, unsafe or
damaged ZIPs give `invalid_command`, and size/UTF-8/selection errors retain their
public categories.

Publication uses command IDs `command_id:0`, `command_id:1`, etc. Retain the exact
ordered selection and prefix with that ID. Reusing identical commands retrieves
existing receipts; changing their arguments is a command conflict. A new ID is
a new explicit attempt, which may collide with already-created paths. There is
no automatic retry or all-archive rollback.

On rejection, `PublicationError.receipts` includes prior accepted receipts and
the rejecting receipt; `member` identifies the failed member. An exception from
`invoke` sets `unknown=True` and preserves acknowledged receipts. The attempted
member may already exist: inspect/reconcile that command before retrying, retaining
the original archive. File-store journal recovery remains its existing owner's
responsibility. A crash can leave a partial import, and this module does not
persist a batch journal. Each accepted receipt proves its own immutable File
publication, not an atomic archive import or later owner-list update.

## Source and verification scope

This implementation follows the explicit user ZIP-to-text pipeline in frozen
message M074 and ordinary-capability direction in M125 (R090's locator); M148
rejects a mandatory copy workflow and favors natural owned/generated Files with
external references. M074's broader whole-workspace export and layout/storage
ideas remain future/open scope. Assistant storage proposals are not wholesale
accepted semantics. Source pins:

- Frozen conversation SHA256: `f99450d8e39045037c663fbc4c28cfe795cb7dbe70a7749aeb18ab4f62218146`.
- Requirement-map locator SHA256: `43b71937f78404434a1b220b759db541b707d0d7218925cca3b456dce7232f92`.
- Public interface SHA256: `e30c041e48703339a64c84fc817d5ed79d9ce14004eb0f98ff8e048f7c88dfa3`.
- Package candidate: `81449a00b65ca14216f10a031326c178efa7358f`.
- Runtime candidate: `f95e102aa6d83034adb89fab0897ae4f52160c0a`.
- File candidate: `e5e23aca2c6faf4b20c64bd459bdb80119b1224a`.

Tests use independent `zipfile` listing/CRC and literal expected bytes, real
public File publication and independent filesystem/SQLite readback, hostile ZIP
fixtures, actual installed read leaves with captured source/artifact pins, and
workspace close/reopen. Lost-acknowledgement injection occurs after real File
publication and is labelled a simulation. These are local assembled-candidate
checks against immutable dependency bytes, not independent acceptance of those
dependencies, an integrated merged tree, plainO pairing or browser qualification.
The package foundation's corrective successor remains a prerequisite to combined
qualification/integration. Package metadata and exports remain with their owner;
this module needs inclusion as `plaina.archives` in the existing package, with no
new dependency or top-level export required.
