# Files and retained passages

`plaina.sources.FileStore` implements bounded local File/reference, current read,
capture read, immutable owned creation and File rename. It is part of the standalone
workspace package.
Referencing or inspecting a File never opens or copies its source bytes. Reading
current content explicitly retains exact bytes; opening a capture uses those bytes
even after the source changes or disappears.

This module supplies File storage for a runtime to call. Runtime command handling,
receipts, change notifications and state updates remain the runtime's
responsibility.

## Run the example

From the repository root, on Python 3.13 with the source package on the import path:

```powershell
$env:PYTHONPATH = 'src'
python -B -X utf8 examples/files.py
python -B -X utf8 -m pytest -p no:cacheprovider tests/test_sources.py -q -s
```

The example owns and removes its temporary directory. Expected output:

```text
Current: beta
Retained: βeta
Owned: Research/messages/answer.json
Reopened: βeta
```

An external reference remains at its original path. Owned files use understandable
workspace-relative paths, for example
`.plaina/files/Research/messages/answer.json`. `relative_path` supplies that entire
readable path; the module does not invent a second owner-name registry. Runtime
must choose paths according to its containment model. File identity survives
renaming its final name. Composition/directory renaming needs runtime coordination
and is not supplied here.

## Binding for runtime implementers

Construct `FileStore(workspace_root, workspace_id, byte_limit=1048576)` with the
workspace identity established by the workspace owner. One canonical database,
`.plaina/workspace.sqlite3`, holds this module's `source_*` tables alongside other
workspace tables. It stores targeted File/capture records and content-addressed
immutable BLOBs; it never reads or rewrites a whole workspace/history JSON row.
The File schema has its own version record and does not change SQLite
`user_version`, journal mode, another owner's tables or workspace configuration.

| Python operation | Input and result |
| --- | --- |
| `handle(op, args, operation_id=command_id)` | Canonical arguments for `file.reference`, `file.create`, `source.capture`, or File `object.rename`; returns named public Refs. |
| `read(request)` | Canonical `file_current` or `capture` ReadRequest; returns an Observation. |
| `inspect(ref)` | `(revision, detached_body)` for one File or capture; runtime wraps this in its Snapshot with its own cursor. No source/body read. |
| `query(text='', *, owner=None, owned=None, offset=0, limit=50)` | Detached live page of registered File metadata, ordered by stable File ID ascending. No contents read or publication. |
| `retain(data, file=None, selection=None, parent=None, derived_from=())` | Internal exact-byte retention for bytes already consumed by runtime; returns a capture Ref without rereading a path. |
| `recover()` | Complete pending File filesystem/metadata publication or raise with the journal preserved. Construction calls this too. |

`handle` returns `{"file": Ref}` for reference, `{"file": Ref, "capture": Ref}`
for create, `{"capture": Ref}` for source capture and `{"target": Ref}` for
rename. Create requires `encoding="utf-8"` and `immutable=True`. It publishes an
initial capture with the File; no later append/overwrite/delete API is enabled.
External rename is refused. Rename checks `expected_revision`, does not replace a
destination and changes only File metadata/locator, retaining all capture refs.
Invalid destination names reject with `invalid_command` before staging or
journaling, so retained reads and fresh workspace opens remain usable. Each path
component allows at most 255 UTF-16 code units on Windows (a supplementary
character uses two), or 255 filesystem-encoded bytes on other platforms. Owned
relative paths also retain their 1024-character limit. Windows absolute owned
paths must be shorter than 32767 UTF-16 code units; long-path-capable Python and a
local filesystem supporting these limits are required. Reserved device names,
including superscript COM/LPT aliases, trailing dots/spaces and invalid punctuation
are refused. Shorten or change the name, then submit again.

`plaina.sources.validate_owned_relative_path(value)` exposes the same pure name
validation used by create/rename and archive publication preflight. It returns the
original string unchanged or raises `SourceError`: `invalid_command` for invalid
syntax or an overlong native component, `size_limit` for more than 1024 characters,
and `invalid_utf8` for unpaired surrogates. It does not construct a FileStore, open
a workspace, inspect the filesystem or invoke a runtime command. Device checks
include `CON .txt`, `CONIN$`, `CONOUT$` and COM/LPT superscript 1/2/3 aliases with
extensions, regardless of case or component position. Valid names retain their
spelling without normalization or truncation.

Pure validation does not establish destination availability, access rights,
containment against filesystem links, or root-dependent absolute-path limits.
FileStore still checks the real destination at publication; filesystem races and
later failures retain the existing publication/reconciliation boundary. An archive
validates all selected destination names before dispatch but creates each File
separately; see [archive publication failures](archives.md#publication-failures-and-retries).

Runtime owns owner existence/authority checks, its object namespace, global command
identity/fingerprints, receipts, change hints, Snapshot cursors and all state CAS.
Validate an owner before calling `handle`; this module verifies only Ref shape and
workspace. Generated File/capture identities use `file-`/`capture-` UUID tokens.
Route File inspection/rename to this module, not a mirrored object row. There are
no chat tables, user-code callbacks, model calls or background recovery services.

For successful public commands, record runtime receipts only after `handle`
returns. Runtime must check its existing command receipt **before any fresh
resolution**. This module retains only operation fingerprints/result refs and a
filesystem journal: retrying the same File operation id recovers and returns the
original refs, even if a crash happened after File publication but before runtime's
receipt commit. A changed request under that id gives `command_conflict`.
Runtime must serialize workspace command admission and commit its own receipt/change
facts; module replay records do not implement global command deduplication or an
atomic File-plus-state transaction. Publish an owner reference list by a separate
owner CAS after these artifacts exist. A conflict can leave unreachable retained
artifacts. Such artifacts are not proof the owner list was published.

`SourceError.error` is a canonical Error with `code`, `message`, `refs`, `evidence`.
The runtime translates it to Failure/rejected Receipt where no publication is
pending. A `conflict` during pending publication requires reconciliation/recovery,
not a false assertion that no physical effect occurred. SQLite errors remain
visible exceptions with their original cause. No module method returns a public
Receipt or claims a cursor.

## Register a path before capturing it

Publish `plaina.sources.reference_definition(code)` with Code retained from
`plaina.sources` and the installed artifact digest. Place the definition and
wire a Text output to `path`, or supply a tagged Text input when playing `run`.
Use an absolute native path (strict Unicode, no NUL, at most 4096 characters).
The input map including provenance and the output map each allow 65,536 UTF-8
JSON bytes, 16 levels and 16,384 values.

Play registers the locator under the placed node, even if `manifest.json` does
not exist yet. It does not read the manifest. The saved `value` is tagged JSON
with payload `{"file": <File Ref>}`. To capture later, use the JSON reader from
`plaina.saved_outputs.saved_output_definition(code, "json")` with request payload
`{"execution": <registration execution Ref>, "port": "value"}`. Wire its `value`
to Capture's `request` and play Capture when the file is ready. The capture now
retains the bytes even if the original disappears. Within one containing frame,
wire registration `value` directly to Capture `request` as a `result` and route
registration success to Capture `run` if both actions should run together.

Preview cannot register a File. A relative path fails as `not_dispatched`;
correct it and submit a new occurrence. Repeating the identical submit command
recovers its receipt, not a new registration.

The node checks the receipt against FileStore's operation record and the
external File's owner and path without reading its contents. Even a rejected
receipt can follow a committed registration. A lost or inconsistent reply
leaves the execution `interrupted` with `dispatch_unknown` and no Capture
request. Before starting new work, check the File catalogue by node owner and
reconcile `store.reference_result("reference:" + execution["object"],
owner=node, path=path)` using the original input. This metadata lookup returns
the registered `{"file": <File Ref>}` or `None` for a missing operation record;
conflicting or unreadable evidence is not proof that nothing happened.

## Discover registered Files

Use `store.query()` to find registered Files without remembering their IDs. Filters
combine with AND: `text` matches a literal substring of the locator (`body.path`)
after Unicode casefold; `owner` selects an exact same-workspace Ref; `owned` selects
owned or external Files. For example, `store.query('STRASSE', owner=owner_ref,
owned=True, limit=10)` also finds an owned locator containing `Straße`. Wildcards,
regular expressions and SQL pattern characters have no special meaning.

`text` must be a built-in strict Unicode string of at most 256 characters. `owner`
is `None` or a Ref, and `owned` is `None` or a built-in bool. `offset` is a
nonnegative built-in integer; `limit` is a built-in integer from 1 through 100.
Bool and float offsets/limits are refused. Invalid types/Ref shapes give
`invalid_command`, invalid pagination/owned selections give `invalid_selection`,
overlong text gives `size_limit`, and surrogates give `invalid_utf8`. Messages do
not echo selections. A foreign owner gives `missing_reference`; an unknown local
owner gives an empty page. Query does not establish whether an owner exists.

The result is `{"entries": [{"ref": Ref, "revision": revision, "body": metadata}],
"total": matching_count, "offset": offset, "limit": limit}`. Each entry's revision
and body are exactly the File metadata returned by `inspect`: `kind="file"`,
`owner`, `path`, `owned`, `immutable`, `encoding="utf-8"`, and `sha256` for owned
Files only. It includes missing external locators. Results are detached; mutating
them never changes the store or an earlier observation.

Each page reads the canonical `source_files` metadata in one existing read
transaction, with the pending-publication check. It does not read retained bodies
or captures, stat/open locators, refresh contents or run recovery. There is no
second registry or schema change. Pages are live observations: registrations and
renames between calls can change totals, membership and offset positions. Walking
offset pages is not an immutable traversal of a changing workspace.

### Compose the catalog read node

`file_catalog_definition(code)` declares an ordinary empty-state node with read
behavior and `local_read`, a `run` action input, one required `request` value input
and one generic JSON `value` output. Retain the actual `plaina.sources` module
bytes, pin their SHA256 and the installed wheel artifact in the ordinary Code
record, and set `entrypoint="execute_catalog"`. Publish with `definition.put`,
place with `graph.edit` and connect through ordinary value bindings. No additional
Runtime command, catalog registration or host route is needed.

The input Value is `{"kind":"json","value":{"text":"notes","owned":true,
"offset":0,"limit":10}}`, wrapped in the usual input Observation. The request
payload must be an object containing only query's parameter names; omitted names
use query's defaults. An empty object requests the default page. The output Value
is `{"kind":"json","value":page}`, where `page` is the unchanged query result.
For example, connect it to the ordinary JSON Select node with path `["entries"]`
or `["total"]`.

The leaf validates and detaches the request before exactly one `sources.query`
call. Strict JSON byte/Unicode limits and Runtime port/result validation apply;
an invalid request or oversized result fails visibly without an empty-page
fallback. Reduce `limit` if a page exceeds the aggregate JSON budget.

Publishing, placing, connecting and current evaluation create no execution.
Current evaluation observes current metadata without saving a result. An explicit
`execution.submit` to `run` saves that occurrence's page in Runtime execution
evidence. Later registrations or renames change a fresh read; saved results remain
unchanged across reopen and replay of the original command ID. Saving an explicit
observation legitimately persists Runtime execution records, separately from File
metadata, contents, and explicit File publication.

Direct and node queries return the existing `conflict` while File publication is
pending, preserving the journal and records. The read never completes publication.
The host must explicitly finish existing `recover()` (or reopen after resolving
the obstruction), following [publication and recovery](#publication-and-recovery),
then perform a new read. A failed execution has no successful output; correcting
its request or completing host-owned recovery permits a later occurrence.

## Rediscover retained captures

Use `store.query_captures(*, file=None, parent=None, derived_from=None, file_source=None, offset=0, limit=50)` to discover retained
passages without rereading their bodies or current external files. `file=None`
includes every capture, including captures retained without a File (for example,
derived text or retained node source). Each non-null `file`, `parent` or `derived_from` requires an exact
`{"workspace": "...", "object": "..."}` Ref in the same workspace. A foreign Ref
gives `missing_reference`; a valid unknown local Ref gives an empty page.
Malformed Ref shapes or non-string/empty Ref fields give `invalid_command`, and
unpaired Unicode surrogates give `invalid_utf8`, before SQL is queried.

`parent=parent_ref` selects only immediate children whose stored `parent` is that
capture. It excludes the parent itself, grandchildren and captures that merely
list it in `derived_from`. Omitted or
null `parent` imposes no parent restriction; it does not select only root captures.
For example, `store.query_captures(file=file_ref, parent=parent_ref, limit=10)`
browses that parent's immediate descendants within one File. This is metadata
selection, without ancestry traversal or capture-body resolution.

`derived_from=manifest_ref` selects captures whose stored contributor list
contains that exact capture Ref, not another Ref with identical bytes. A request
from `[manifest_ref, manifest_ref]` appears once with both references intact.
A parent-only child and a capture derived only from that request do not match.
Omitting `derived_from` or passing `None` imposes no contributor restriction.
All filters combine with AND before counting and paging.

If a run cites a File Source but not the capture Ref, pass the original Source
from the `file_current` observation, not a new read of the live path:

```python
evidence = original_observation["sources"][0]
page = runtime.sources.query_captures(file_source=evidence, limit=1)
```

The Source requires `kind: "file"`, a local File `ref`, `encoding: "utf-8"`
and equal `revision` and `sha256` strings (64 lowercase hexadecimal digits for
the full bytes). An optional `selection` must give ordered nonnegative integer
code-point offsets `start` and `end`. The interval must match exactly. Omitting
it matches only whole captures, not even explicit full-length intervals; null
is invalid. Omitting `file_source` or passing `None` imposes no such restriction.
A separate `file` must agree with the Source. Valid unmatched evidence returns
an empty page, including intervals ending past the global File byte limit.
Repeated captures remain distinct: use `total` and `offset` to
browse all matching Refs, even after the original changes or disappears.

`offset` is a nonnegative built-in integer and `limit` is a built-in integer in
1..100, inclusive. Booleans, subclasses and other numeric types are refused with
`invalid_selection`. Arbitrarily large valid offsets beyond the total return an
empty page. The result is:

```python
{"entries": [{"ref": capture_ref, "revision": retained_sha256,
              "body": {"kind": "capture", "file": file_ref_or_none,
                       "sha256": retained_sha256, "encoding": "utf-8",
                       "selection": selection_or_none, "parent": parent_ref_or_none,
                       "derived_from": ordered_capture_refs}}],
 "total": matching_count, "offset": offset, "limit": limit}
```

Each entry matches `inspect(capture_ref)` exactly. The revision is the retained
full-body digest, including when several captures select different passages of
equal bytes. Parent references, selections and ordered repeated derivation
references are preserved. All nested results are detached. Deleting/changing
external originals or renaming a File does not change retained capture metadata.

Pages use ascending stable capture ID order, not capture time. They are live
observations in one read transaction: later captures can change totals and offset
positions. Offset pagination is not an immutable cursor traversal. The query
reads only existing `source_captures` metadata, never body BLOBs, digest
verification or original locators. It does not retain captures, load discovered
code, advance triggers, send consumers or finish pending publication. SQLite
failures remain visible. There is no second registry or migration.

Discover first, then explicitly choose a retained passage to read:

```python
page = runtime.sources.query_captures(file=file_ref, limit=10)
if page["entries"]:
    selected = page["entries"][0]["ref"]  # host/user chooses an identity
    passage = runtime.read({"kind": "capture", "capture": selected})
    # passage["value"] is tagged text, using that capture's saved selection.
```

### Compose the capture catalogue node

`capture_catalog_definition(code, include_parent=True)` declares an ordinary empty-state read node
with `local_read`, a `run` action, required tagged JSON object `request` and tagged
JSON `value` output. Retain the actual installed `plaina.sources` bytes and pin
their source digest and installed artifact in Code as for the File catalogue,
using `entrypoint="execute_capture_catalog"`. Publish/place/connect through the
existing Runtime commands; connect its output to JSON Select with path
`["entries"]` to compose the metadata observations.

The default `capture_catalog_definition(code)` preserves the original request
port schema accepting only `file`, `offset` and `limit`, so existing connected
request producers continue to bind. To use `parent`, publish a declaration with
`include_parent=True` and connect a producer declaring the same tagged JSON
schema with optional `file`, `offset`, `limit` and `parent` properties (each `{}`,
with `additionalProperties:false`). Literal settings and submitted requests on
that declaration also accept `parent`. Graph bindings still require identical
schemas; an existing producer can keep its original declaration or be republished
with the extended schema together with its consumer. Previously retained code
and definitions remain pinned; publication does not rewrite saved executions.

To recover a cited excerpt, publish
`capture_catalog_definition(code, include_file_source=True)` and set `request`
to `{"kind":"json","value":{"file_source":evidence,"limit":1}}`. This adds
only the optional `file_source` property (schema `{}`); enable `include_parent`
or `include_derived_from` independently to narrow the same query by lineage.

To find requests prepared from a manifest excerpt, publish
`capture_catalog_definition(code, include_derived_from=True)` and set `request`
to `{"kind":"json","value":{"derived_from":manifest_ref,"limit":1}}`.
This adds `derived_from` (schema `{}`) independently of `include_parent`;
enable both flags to filter by both relationships. A wired request producer
must declare the same optional fields. Connect `value` to Select with path
`["entries", 0]` on a nonempty page. Compare the Ref and digest with the Text
input capture on the operation that consumed Join's output. The capture remains
readable after deleting the original. Run the catalogue explicitly and read its
`execution_output` to keep the original page and total; evaluating again shows
current matches without rerunning the operation.

The request Value is `{"kind":"json","value":{"file":file_ref,"parent":parent_ref,
"offset":0,"limit":10}}`, inside the ordinary input Observation. With only `include_parent=True`,
`file`, `parent`, `offset` and `limit` are accepted. `{}` uses the direct API defaults;
explicit `file:null` imposes no File restriction and `parent:null` imposes no parent
restriction. The output is
`{"kind":"json","value":page}`. The complete bounded request is validated and
detached before one metadata query per valid evaluation. Strict JSON and Runtime
observation/retention budgets still apply: even 100 valid metadata entries can
exceed the aggregate budget through large lineage lists. Oversized responses
fail without truncation; request a smaller limit.

Preview saves no execution or capture. Explicit `run` saves that occurrence's
metadata page and consumed request; a later capture changes fresh discovery,
while the saved observation survives reopen and command replay unchanged. Replay
does not repeat the query or dispatch consumers. Reading a discovered capture's
text is a separate explicit operation.

Pending File publication gives `conflict` for both direct and node queries, with
the journal and existing captures intact. The host must explicitly call
`recover()` or reopen after resolving the obstruction, following
[publication and recovery](#publication-and-recovery), then request a new
observation. A request refused before admission creates no execution. An accepted
execution that fails retains its request and error with null outputs. Correct the
request or complete host-owned recovery and run a later occurrence; preserve the
old failure evidence.

## Bytes, revisions and limits

Public text uses strict UTF-8. Surrogates, invalid encodings, non-integer offsets
(including bools, floats and integer subclasses), reversed/out-of-bounds selections
and excess bytes reject before capture publication. There is a configurable
per-body/read cap within 0..1 MiB; a current read asks for at most cap+1 bytes and
requires a regular file. Selection does not bypass the whole-source byte limit.
The runtime separately owns cumulative execution/retention budgets.

Selections are zero-based half-open **Unicode code-point** intervals. For
`alpha\nβeta\n`, `[6,10)` selects `βeta`. Captures keep the complete original bytes,
encoding, full-body SHA256 and optional selection. `read(capture)` defaults to that
saved selection; an explicit selector addresses the complete retained text.
Source observations expose the applied selection and full-body digest. File
metadata revisions are independent from content revisions, which use SHA256.
CRLF, empty sources and supplementary Unicode characters are retained exactly.

`retain` materializes explicit derivation iterables once, preserving order and
duplicates, and validates all referenced captures/bodies. It allows at most 256
references and consumes at most 257 items to detect excess. A parent must belong
to the same File (or both have no File). Iterator failures, missing references and
invalid parents publish nothing. Derived captures do not acquire governing-state
authority by being retained.

A current read compares handle metadata before/after reading, then pathname
identity/size/mtime after closing. On Python 3.13 Windows, handle ctime and pathname
ctime have different semantics, so ctime is compared only between handle samples.
An observed mutation gives `source_changed`. Equal-size/equal-mtime edits between
calls are still read/hash-checked afresh. These checks do **not** promise an atomic
snapshot against an uncooperative in-place writer: a write can evade metadata
checks or occur after the last check. A digest identifies the bytes observed, not
an authoritative latest external revision. Runtime owned-content writes are
disabled; detected out-of-band owned changes give `integrity_error`.

Capture reads never consult a current locator. A missing record/body gives
`capture_missing`; wrong addressed bytes give `integrity_error`. SQL triggers
reject update/delete of retained bodies and captures. No capture deletion, garbage
collection, automatic migration or legacy-store cleanup is implemented. Unknown
File schema versions and known old source-store layouts are refused unchanged;
use the original reader or a new workspace. Other workspace owners remain
responsible for checking their own schema before binding this module.

## Publication and recovery

Creation validates/encodes first, writes and fsyncs a unique staging file, then
co-commits its retained body and a small pending publication record. Recovery
hard-links that stage to the owned destination without overwrite, then publishes
File, initial capture and result refs in one SQLite transaction. The stage is
unlinked after commit. A hard-link-capable local filesystem is required; failure
is explicit, with no copy/overwrite fallback.

Rename journals relative old/new paths, the expected digest and the original
filesystem device/file identity. Windows uses
native non-overwriting rename; other platforms use no-clobber link/unlink. Recovery
recognizes a completed physical move by that identity, verifies exact bytes and
commits the locator and metadata revision. Creation requires its original staging
file; an already published target must be the same physical file as that stage.
Missing staging files or changed rename identities give `conflict` with unknown
publication ownership, even if destination bytes match. Recovery preserves the
journal, destination and retained captures for explicit reconciliation. Existing
different destinations are conflicts; case-only
rename/case collisions, portable reserved names, path escapes, symlinks and
junctions in owned paths are refused. These are checks within a trusted local
workspace, not protection against hostile processes racing filesystem components.
Paths in journals are relative so an offline directory move preserving filesystem
identity can recover. Copying a pending rename workspace changes identity and
requires reconciliation; finish recovery before copying. Pending rename journals
from the earlier format have no identity evidence: they can recover while the
original source remains, but a missing source requires reconciliation. No schema
rewrite or automatic adoption of an unverified destination is performed.

All ordinary File operations are fenced while a journal remains. Recovery uses
the local SQLite writer lock while checking/moving the bounded file and publishing
metadata, so cooperating writers cannot run two recoveries at once. Current
source reading, encoding and initial stage fsync happen outside writer
transactions. The recovery transaction includes bounded filesystem work; it is
not a network/UI transaction and should be called off the UI event loop. Windows
sharing denial leaves the pending record and original bytes intact. Release the
handle/access conflict, then explicitly reopen/recover. Never blindly delete a
pending record or overwrite its destination.

If an older writer already journaled an invalid destination, this reader refuses
that name and preserves the journal. Preserve a backup of the workspace, stage,
source and destination before repair. Have the owning runtime/operator reconcile
the recorded operation and filesystem evidence; this module supplies no journal
editing/cancellation API. Restoring a verified original stage/source or removing
a separately identified foreign obstruction can allow `recover()` to proceed.
Equal bytes alone are insufficient to identify an original. Do not delete a
journal or recreate its source from retained bytes merely to bypass the fence.

The filesystem operation and SQLite commit are **not** one atomic transaction.
No receipt should announce acceptance before recovery completes. A crash
before journal creation, or after commit before stage cleanup, can leave an
unregistered stage; it is preserved for inspection, not silently deleted. A
different physical destination is never adopted merely because it has the same
name. Pending conflicts need manual reconciliation while retaining the journal.

SQLite commits use its normal local durability policy; this module does not tune
another owner's connection settings. File fsync and SQLite recovery are not a
claim of parent-directory fsync, filesystem/database power-loss atomicity,
network-share/cloud-sync safety or multi-owner transactions. Corrupt journals,
lost staging files or hostile filesystem edits can require manual recovery.

## Performance and compatibility limits

Ordinary File operations access targeted records and bodies rather than
deserializing or rewriting retained history. Reading, hashing and comparing a
selected body still cost its size. SQLite B-tree/page/journal I/O and directory
collision checks add filesystem work. There are no measured latency, memory-use
or long-history scaling guarantees, and no lifetime retention quota is enforced
by this module.

FileStore tests cover its own persistence and recovery boundary; runtime tests
exercise it through public commands. Browser interaction and live-provider
behavior are outside this module's scope.
