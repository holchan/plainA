# Local workspace host

With a plainA wheel installed in Python 3.13+, start the foreground host from any
directory:

```powershell
python -m plaina.host ./workspace --port 8000
```

Open the printed `http://127.0.0.1:8000/` address. Use `--port 0` to choose an
available port; the printed URL contains the selected port. The only supported
`--host` is `127.0.0.1`. Stop with Ctrl+C. Startup failure exits with status 1;
argument errors exit with status 2. Opening a workspace creates its local SQLite
database if needed, acquires its exclusive foreground lock and recovers unfinished
runtime occurrences without submitting work.

The host serves installed package resources with `importlib.resources`, never
workspace files, source-checkout paths or directory listings. `/` and
`/index.html` select `plaina/web/index.html`. The asset allowlist includes `.js`
and `.css` for `workbench`, `canvas`, `tabs`, `palette`, `inspector`, `dashboard`
and `components`. Missing allowlisted assets return HTTP 503 `missing_asset`;
unknown paths return 404. There is no generated replacement UI. A distribution
must include the browser shell and component resources to open the full UI.
Serving those resources does not connect a shell's adapter callbacks to Runtime
automatically; embedding code must use the explicit HTTP operations below.

## HTTP operations

All JSON bodies and responses use strict UTF-8, finite JSON and a 1 MiB encoded
limit. POST requires one decimal `Content-Length` and
`Content-Type: application/json` (optionally `charset=utf-8`). Chunked transfer,
duplicate framing headers, duplicate JSON keys, invalid Unicode, excessive
nesting and non-object bodies are rejected. Connections close after each response.
Assets have explicit HTML/JavaScript/CSS content types; all responses disable
caching and MIME sniffing. HEAD returns GET headers without a body.

| Route | Request and result |
| --- | --- |
| `GET /api/describe` | Unmodified `Runtime.describe()`: interface identity, actual operations, capabilities and limits. |
| `GET /api/snapshot?cursor=...&limit=100` | Bounded change page and current snapshots of its distinct referenced objects. |
| `POST /api/command` | A Runtime Command `{id, op, args}`; returns its Receipt. |
| `POST /api/inspect` | A Ref `{workspace, object}`; returns `Runtime.inspect(ref)`. |
| `POST /api/read` | A Runtime ReadRequest; returns `Runtime.read(request)`. |
| `POST /api/evaluate` | Exactly `{port: {node: Ref, port: string}, frame: null \| Ref}`; returns a current Observation. |

The host does not translate graph drafts, canvas coordinates or Run selections
into commands. Use the actual [Runtime contracts](runtime.md) and inspect revision
tokens before edits. For example, create an empty composition explicitly:

```powershell
$command = @{id='create-research'; op='composition.create'; args=@{name='Research'}}
$receipt = Invoke-RestMethod http://127.0.0.1:8000/api/command `
    -Method Post -ContentType application/json -Body ($command | ConvertTo-Json -Depth 20)
$receipt.refs.composition
Invoke-RestMethod http://127.0.0.1:8000/api/snapshot
```

The returned ref identifies the persisted composition. Repeating that exact
command ID and payload retrieves its original receipt. A different payload with
the same ID returns `command_conflict`. A new ID is a deliberate new operation;
do not substitute one after a lost acknowledgement without reconciliation.
Snapshot GET, inspection, reading and preview never submit explicit work. State
editing uses `state.compare_set`; execution requires `execution.submit`. No
model harness, automatic Play, scheduler, retry or adapter discovery is created.

## Snapshot pages and errors

A page is `{workspace, changes, cursor, reset, more, snapshots}`. `changes` and
`cursor` come from `Runtime.changes`; `snapshots` are current `Runtime.inspect`
results for distinct refs in that page. `limit` bounds change hints (1..100),
not total workspace objects. Omit `cursor` to start from the beginning. Continue
with the returned cursor while `more` is true; a full final page can require an
extra empty request. Do not automatically chase new pages forever on a busy
workspace. Hints are neither durable delivery nor triggers. Multiple hints can
inspect the same latest object; pages are not a single transaction across all
objects. Inspection errors remain visible in the snapshots array.

An invalid, foreign or future cursor returns `reset: true`, no snapshots and the
current cursor. Discard the derived view and restart without a cursor to rebuild.
If aggregate snapshots exceed 1 MiB, the request returns 413: reduce `limit` or
inspect individual refs. No partial page is represented as complete.

Successful operations return HTTP 200. Runtime errors retain their original
error records, and rejected commands retain the full Receipt. Conflicts return
409; missing references/captures return 404; size limits return 413; other Runtime
refusals return 400. Transport failures return `{error: {code, message, refs,
evidence}}`: invalid content type is 415, rejected Host/Origin is 403, idle body
timeout is 408, and unexpected server failures are 500 `internal_error`. An
unexpected failure or lost HTTP response can follow a committed command; inspect
state and reconcile using the original command ID. HTTP success or a durable
acceptance receipt alone does not establish terminal execution or external success.

## Ownership and limits

`WorkspaceServer(path, host='127.0.0.1', port=8000)` owns the Runtime and socket.
For embedding, call `serve_forever()` in its serving thread; call `shutdown()`
from another thread, join that thread, then `server_close()` (or exit its context).
Closing drains request handlers before releasing the workspace lock. Socket or
workspace startup failure releases resources already acquired.

At most 16 request handlers run at once; excess connections receive 503. Accepted
sockets have a five-second inactivity timeout. This is not an absolute deadline
for a client continuously transmitting bytes. Commands run synchronously in
request threads, using Runtime's actual concurrency and SQLite rules. A trusted
Python leaf already running cannot be forcibly interrupted; graceful shutdown
waits for it. Forced process termination relies on OS resource release and
Runtime's recovery at the next open, without undoing possible effects.

The host validates numeric loopback binding, Host, Origin and cross-site browser
requests, sends no CORS permission headers, prevents framing and path ambiguity,
and avoids request/payload logging. Host and Origin accept `127.0.0.1` and
`localhost` with the listening port. On port 80 only, either header may omit the
default port (for example, `Host: 127.0.0.1` and `Origin: http://127.0.0.1`).
Other ports must be explicit. Duplicate headers and foreign origins are rejected.
It is a local trusted-user service, without
authentication, TLS or isolation from other local programs. Runtime commands can
publish trusted Python code and access files through supported operations; the
HTTP transport is not a Python sandbox. Do not expose it through a remote proxy.

## Verification

From a development checkout with its source selected:

```powershell
$env:PYTHONPATH = 'src'
python -m pytest tests/test_host.py -q
```

Tests use ephemeral ports, temporary workspaces, actual HTTP requests, SQLite
readback and reopen, including an explicit Python leaf with an independently
observed file effect. The browser-shell resource test injects only a temporary
package resource directory; it does not prove the full shell or its runtime
adapter. Full browser interaction and the combined installed assets require the
corresponding browser implementation and its tests.

Default-port authority tests send real HTTP to ephemeral sockets while advertising
port 80 on the server. They cover Host and Origin separately, explicit and omitted
`:80`, and rejection of duplicate/foreign headers and omitted nondefault ports.
They do not bind fixed port 80 or exercise a browser.
