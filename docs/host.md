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
| `GET /api/telemetry?limit=100&status=failed` | Canonical execution telemetry from the open workspace; optional exact target and continuation selection. |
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
evidence}}`: invalid content type is 415, rejected Host/Origin is 403, body
timeout is 408 `request_timeout`, and unexpected server failures are 500
`internal_error`. An unexpected failure or lost HTTP response can follow a
committed command; inspect state and reconcile using the original command ID.
HTTP success or a durable
acceptance receipt alone does not establish terminal execution or external success.

## Execution telemetry

`GET /api/telemetry` returns the existing [Telemetry](telemetry.md) snapshot
`{executions, next_cursor, through}`, derived from canonical RunHistory in the
host-owned open workspace. It retains no second history or browser-owned state.
Each request only reads: it does not collect observations, submit commands,
execute nodes, start a scheduler, persist a projection or refresh automatically.
Host startup recovery is separate from querying telemetry.

All query parameters are optional and may appear at most once:

| Parameter | Selection |
| --- | --- |
| `limit` | Decimal integer 1..1000, default 100; bounds returned executions. |
| `status` | Exact canonical `accepted`, `running`, `succeeded`, `failed` or `interrupted`; omitted means all statuses. |
| `target` | UTF-8 URL-encoded JSON instance Ref, `{workspace, object}`; omitted means all targets. |
| `cursor` | UTF-8 URL-encoded JSON object from `next_cursor`, passed unchanged with the same status and target filters. |

For example, explicitly fetch a filtered page and its continuation:

```python
import json
from urllib.parse import urlencode
from urllib.request import urlopen

base = "http://127.0.0.1:8000/api/telemetry?"
selection = {"limit": 25, "status": "failed"}
with urlopen(base + urlencode(selection)) as response:
    page = json.load(response)
if page["next_cursor"] is not None:
    selection["cursor"] = json.dumps(page["next_cursor"])
    with urlopen(base + urlencode(selection)) as response:
        continuation = json.load(response)
```

Rows follow newest execution creation order. `through` is a persisted event
boundary, not a timestamp. Continue until `next_cursor` is null; an empty valid
selection returns `executions: []`. A continuation preserves that boundary and
its observations across later executions, completions and host close/reopen.
Page size may change. Omit the cursor to explicitly refresh current history.

Execution status, dispatch and receipt disposition retain their distinct
canonical meanings. An accepted receipt can accompany a failed or interrupted
execution; unknown dispatch stays unknown. Local success does not establish
remote effect completion. Timing and usage observations remain null when
unknown; counts do not imply elapsed time, cost or usage. Labels default to
execution IDs; the route accepts no custom labels. Input/output payloads and
arbitrary error text are excluded by the canonical summary.

The encoded query is limited to 4096 ASCII characters; non-ASCII values must be
UTF-8 percent-encoded. Malformed encoding/JSON, duplicate keys or parameters,
unknown parameters, blank selections and invalid limits return structured HTTP
400 errors. Canonical invalid selections and changed, foreign or future cursors
return 400 `invalid_selection`, rather than an empty snapshot or a cursor reset.
Foreign target refs return 404 `missing_reference`. Oversized queries or encoded
responses return 413 `size_limit`; reduce the page size for a response overflow.
No partial snapshot is returned as success. Storage failures use the host's
visible error path. Existing request-line bounds and Host/Origin checks apply.

## Ownership and limits

`WorkspaceServer(path, host='127.0.0.1', port=8000)` owns the Runtime and socket.
For embedding, call `serve_forever()` in its serving thread; call `shutdown()`
from another thread, join that thread, then `server_close()` (or exit its context).
Closing drains request handlers before releasing the workspace lock. Socket or
workspace startup failure releases resources already acquired.

At most 16 request handlers run at once; excess connections receive 503. Accepted
sockets retain their five-second inactivity timeout. After framing, content-type
and length validation, acquiring a POST body also has one ten-second monotonic
budget (`BODY_TIMEOUT`). Incremental reads observe both limits; arriving bytes
restart only the inactivity interval. This tightens compatibility: even a client
continuously sending data must finish the declared body within ten seconds.
Header acquisition retains its existing inactivity contract.

Expiry returns 408 `request_timeout` without parsing the partial body or calling
Runtime. Closing the host interrupts an unfinished body wait, observed at most
every 50 milliseconds, through the same timeout response and handler cleanup.
A timed-out, never-dispatched command may be corrected and explicitly submitted
in a fresh request; the host never automatically resends it.

After an admitted handler flushes an error response and publishes EOF on its
write side, it drains unread socket input for at most one second and at most
1 MiB. This separate monotonic cleanup budget does not restart when bytes arrive;
peer EOF, socket failure or host
closing can end it sooner. The handler then releases its admission slot even if
the peer keeps its write side open. Publishing the response before draining
preserves readable errors on Windows, where closing unread input can reset them.

Commands run synchronously in request threads, using Runtime's actual concurrency
and SQLite rules. The body budget ends when the complete body is acquired; it
adds no execution deadline. Error cleanup has its separate budget after response
publication. Neither budget times out execution, retries a command or resolves a
lost acknowledgement. A trusted Python leaf already running cannot be forcibly
interrupted; graceful shutdown waits for it. Forced process termination relies
on OS resource release and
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
python -m pytest tests/test_host.py tests/test_telemetry.py tests/test_run_history.py -q
```

Tests use ephemeral ports, temporary workspaces, actual HTTP requests, SQLite
readback and reopen, including an explicit Python leaf with an independently
observed file effect. Error-cleanup tests use one admitted slot, independently
expected JSON errors and a peer trickling bytes faster than the inactivity
timeout. They check handler exit, restored admission and shutdown/workspace
reopen while the peer remains open, plus unchanged SQLite rows and effect bytes
after malformed framing and refused origins. The browser-shell resource test
injects only a temporary package resource directory; it does not prove the full
shell or its runtime adapter. Full browser interaction and the combined installed
assets require the corresponding browser implementation and its tests.

Body-acquisition tests independently check exact 408 JSON, handler exit, restored
admission and shutdown/workspace reopen while a peer continues sending an
incomplete body faster than the inactivity timeout. Complete canonical SQLite
rows and effect bytes stay unchanged until an explicit fresh command. A Unicode
body split within a codepoint completes near the total budget, dispatches once
through Runtime and runs a real trusted leaf past that budget during graceful
shutdown.

Telemetry HTTP tests include persisted filtered pages across host close/reopen,
an unchanged cursor boundary after a newer execution, a real process crash with
unknown dispatch, and SQLite/effect-sentinel comparisons around read-only queries.
The telemetry suite also requires Node.js 22+ and Chromium for its real dashboard
fixtures; see [telemetry verification](telemetry.md#verification).

Default-port authority tests send real HTTP to ephemeral sockets while advertising
port 80 on the server. They cover Host and Origin separately, explicit and omitted
`:80`, and rejection of duplicate/foreign headers and omitted nondefault ports.
They do not bind fixed port 80 or exercise a browser.
