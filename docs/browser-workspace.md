# Browser workspace

The workspace shell composes the canvas, tabs, palette, inspector and execution
dashboard. It owns the accepted local workspace snapshot; components receive
copies and report proposals through their published callbacks. Opening, editing,
connecting, selecting and switching tabs never invoke an executor.

## Open the page

Serve the complete `plaina/web` asset directory over HTTP. From a source checkout:

```powershell
python -m http.server 8000 --bind 127.0.0.1 --directory src/plaina/web
```

Open `http://127.0.0.1:8000/`. The directory must contain `workbench.js`,
`workbench.css`, `index.html` and the `canvas`, `tabs`, `palette`, `inspector` and
`dashboard` JS/CSS pairs. Missing components produce a startup error, never a
replacement implementation. For an installed wheel, locate this directory with
`importlib.resources.files('plaina').joinpath('web')` and serve it instead.

The initial graph contains a Text output connected to a Display input. Use the
palette to add nodes. **Inspect node** selects the node whose label and inputs
appear in the inspector; selection belongs to the shell and does not depend on
an undocumented canvas selection callback. Apply inspector changes explicitly.
The canvas owns its own visual selection and geometry interactions.

Connect output and input ports using the canvas, or the labelled **Connect ports**
controls below it. The shell connection controls accept only published port
directions and suppress duplicate endpoint pairs. They provide a keyboard route
that also works when canvas visual selection differs from inspector selection.
Changing a graph updates the inspector choices and accepted topology immediately.

**New graph** creates an empty independent page. Tabs switch between graphs.
Closing a tab retains its page by ID, so reopening restores its authored contents.
No tab action runs, reloads or deletes a graph. Replacing the workspace with Load
or `setState` resets the tab component's transient close history.

The shell owns graph titles in `tabs.tabs`; page IDs remain stable. Edit
**Graph title**, then activate **Rename graph** by clicking or by Tab followed by
Enter. Typing alone is a draft. Renaming accepts Unicode and surrounding whitespace
verbatim, changes only the active tab's title, and preserves its graph, metadata,
tab order, closed-tab history and unsent inspector draft. Reusing the accepted
title is a no-op. A blank or whitespace-only proposal shows an error; enter at
least one non-whitespace character and activate **Rename graph** again. The draft
and accepted title remain available after rejection. Switching graphs resets the
field to the newly active title; title editing is disabled with no open graph.
Successful Load or `setState` displays its accepted title. Invalid replacement
snapshots retain the current usable workspace and title.

**Save** writes the captured snapshot to browser `localStorage`. **Load** explicitly
reads it. Mounting and refreshing the page always start with the example; they
do not load storage or replay work. Storage is scoped to the browser profile and
HTTP origin, including its port. It is a local convenience, not a filesystem,
archive, server durability or cross-window conflict protocol. Storage quota and
access failures remain visible; newer edits made during a save remain unsaved.
Titles are included in that snapshot and restored by Load. Typing and renaming
never call the adapter. A rename during Save remains visibly unsaved after the
captured save is acknowledged; a rename during Load prevents that stale load from
overwriting the edit. Renaming preserves captured Run requests and any unknown-run
fence; it neither submits nor reconciles work.

The static page has no configured executor. **Run graph** explicitly calls its
adapter and displays **Run rejected** with the unavailable-executor explanation.
It creates no success or usage records. Supply an execution adapter when embedding
the workspace to run real work.

## Mount API

Imports have no DOM, storage or execution effects. Load `workbench.css` and the
five component stylesheets yourself, then:

```js
import {mountWorkspace, createExampleState} from './workbench.js';

const workspace = mountWorkspace({
  container: document.querySelector('#workspace'),
  state: createExampleState(),
  adapter: {
    load: () => repository.loadWorkspace(),
    save: snapshot => repository.saveWorkspace(snapshot), // => {status: 'saved'}
    run: request => executor.submit(request),             // => run receipt below
    reconcile: request => executor.lookup(request.id),    // optional
  },
});

// Explicitly supplied observations, including current telemetry:
workspace.setState(nextWorkspaceSnapshot);
const detachedSnapshot = workspace.getState();
workspace.destroy();
```

`repository` and `executor` above are application-owned examples, not shipped
backend APIs. All three required adapter methods may return directly or return
a Promise. Methods are called as adapter methods, preserving their `this`.
`reconcile` is optional. No fetch, framework, singleton, model request, polling,
autosave or event subscription is installed by the shell.

The default state is a fresh example on every mount. State is plain JSON with
finite numbers, this versioned shape and the component node/port contracts:

```js
{
  version: 1,
  tabs: {tabs: [{id: 'notes', title: 'Notes graph'}], activeId: 'notes'},
  pages: [{
    id: 'notes', selectedId: 'text-1',
    graph: {
      nodes: [{id: 'text-1', definitionId: 'text', label: 'Notes', x: 60, y: 70,
        inputs: {text: 'Release notes'},
        ports: [{id: 'text', label: 'Text', direction: 'out'}]}],
      edges: [],
    },
  }],
  definitions: [{id: 'text', title: 'Text', inputs: {text: ''},
    ports: [{id: 'text', label: 'Text', direction: 'out'}]}],
  executions: [],
}
```

IDs are unique within each collection. Open tabs require retained pages; an empty
tab list uses `activeId: null`. A page uses `selectedId: null` for no inspector
selection. Edges use `{id, source:{node,port}, target:{node,port}}`, referencing
existing output/input ports respectively. Definitions' optional `inputs` default
to `{}` for new nodes. Node `inputs` may be omitted and appear as `{}` in the
inspector. Added nodes copy the canonical definition by ID, including ports and
inputs; component callback-side mutations cannot change the catalogue.

Canvas updates own node and edge collection order, IDs, positions, labels, ports
and connection endpoint identities (`node` and `port`). Existing node records
merge by ID, retaining shell-owned inputs, definition identity and unrelated
fields. Graph-level JSON fields outside `nodes` and `edges` remain owned by the
accepted workspace, including viewport or panel metadata; these opaque fields
are retained rather than interpreted as canvas view controls.

Surviving edges retain accepted style and other extra fields by edge ID. Each
source or target retains its own extra fields only while both its node and port
identity stay unchanged. Retargeting drops that endpoint's old annotations;
new wires accept structural fields only. Opaque fields in a callback cannot add
or overwrite shell-owned metadata, including when a stale proposal follows an
authoritative `setState` or Load. Removed nodes and edges stay removed; proposals
with invalid endpoints leave the complete accepted workspace unchanged. Explicit
Save and Run capture the full edited graph, and Load and tab close/reopen retain
its metadata. These are local presentation and adapter boundaries, not backend
persistence, execution success or rollback guarantees. Inspector updates
change only the selected node's label and inputs. Caller data, adapter arguments,
`getState` results and component arguments are detached copies. Definition titles
and definition port labels must be nonempty, matching the palette's constraints.
Invalid initial or replacement snapshots throw before adoption; invalid loaded
snapshots leave the current workspace intact. Replacement applies component
views before publishing accepted state. If a component rejects application,
the shell restores the prior accepted views and retains tab close history; a
subsequent Save captures the prior snapshot. If view restoration itself fails,
the shell reports that recovery failure and blocks Run until a successful
replacement or remount. Later Save or Load failures still report their settled
result alongside the remount guidance; neither clears the Run fence. Save can
still capture the retained accepted snapshot even when views need recovery.
A load arriving after a local edit is not applied;
the status asks the user to Load again if replacement is intended. `setState`
never saves or runs and does not clear an unresolved run fence.

Each mount appends its own root, preserving unrelated container children. Handles
and listeners belong to that mount. `destroy()` is idempotent and removes them;
later `setState` is inert. Disposal ignores pending UI results and does not cancel
or undo adapter effects. `getState()` remains a detached copy of the last local
snapshot. The embedding application must preserve any unsent inspector drafts
before changing selection, replacing the workspace or destroying the mount.

## Adapter results and execution evidence

- `load()` returns a complete version-1 workspace snapshot.
- `save(snapshot)` returns `{status:'saved'}` only after its declared persistence
  boundary succeeds. An exception or another result displays a save failure.
- `run(request)` receives `{id, pageId, ids, graph}`. The graph and IDs are captured
  at the explicit Run action; later edits cannot modify that request. The toolbar
  runs every node in the active graph; canvas `onRun(ids)` passes its explicit
  subset. Empty or unknown node IDs never reach the adapter. Each admitted Run
  action generates a fresh opaque request ID using the mounted document window's
  cryptographic `crypto.randomUUID()`. Request identity is independent of graph,
  node and edge presentation IDs and prior editing actions. Identical workspaces
  in separate mounts, remounts or explicit saved-snapshot loads receive distinct
  IDs for separately requested Runs; reconciliation retains the original ID.
- A run or reconciliation returns `{status:'accepted'|'rejected'|'unknown',
  message?:string, executions?:[...]}`. Acceptance establishes admission at the
  adapter's boundary, not execution completion. Messages render literally.
  `executions`, when present, replaces the dashboard snapshot with actual adapter
  observations. Omit unavailable timestamps and usage; the shell invents neither
  execution rows nor success, durations or zero usage.

Only one Load, Save, Run or reconciliation awaits acknowledgement per mount.
Editing stays available. A thrown/rejected run or malformed receipt means its
outcome is unknown. The shell blocks another Run and workspace Load until an
explicit **Check run outcome** obtains a definite accepted or rejected receipt.
`reconcile(request)` receives a fresh detached copy of the original captured
request and ID on every check, without allocating another identity or invoking
`run`. Adapter argument mutations, local edits, failed persistence and authoritative
`setState` replacements cannot rewrite that capture. Without that
callback the fence remains visible and the check control is disabled. No timeout
or automatic retry guesses an outcome. Save remains available after an unknown
run and never retries that run.

If secure identity generation is unavailable or throws, **Run not submitted**
explains that a browser with cryptographic UUID support on HTTPS or localhost is
required. The refusal calls no adapter, writes no admission or execution record
and creates no unknown-outcome fence. Editing, Save and Load remain available.
After restoring that browser capability, explicitly choose Run again; nothing is
resent automatically. There is no counter, timestamp or reused-identity fallback,
and native exception details or captured graph values are not shown in the error.

Request IDs add correlation across mounts so a shared adapter can distinguish
deliberate submissions from replay of one captured request. They do not establish
remote idempotency or durable exactly-once delivery. The application still owns
durable admission across mounts, unresolved-outcome recovery after reload/disposal,
deduplication, authorization,
validation, runtime binding, queue policy and cancellation. Definitions and graphs
here are authored browser data; their names do not register backend operations.
No archive, filesystem or native execution conformance is claimed by this shell.

`createLocalAdapter(storage, key = 'plaina.workspace.v1')` is the explicit static
page adapter. It accesses the supplied Storage-compatible object only on Load or
Save, acknowledges synchronous `setItem`, and always rejects Run as unconfigured.
It does not validate graphs independently of `mountWorkspace`.

## Browser verification

Use Node.js 22+ and installed Chromium/Chrome/Edge. Set `PLAINA_BROWSER` to an
explicit executable if it is outside standard locations. The suite owns a hidden
headless browser, an ephemeral static server and a temporary profile (`C:/tmp` on
Windows). Missing browsers or assets fail; required checks never silently skip.

```powershell
node --test tests/browser/test_workbench.mjs
```

This default mode requires all five real component modules and styles. It drives
adding, inspector editing, keyboard connection selection, explicit Run, tabs,
pointer and keyboard graph renaming, browser-storage reload, failure/reconciliation
and cleanup. Rename checks compare complete snapshots, literal tab/close labels,
draft preservation, close/reopen history, pending persistence, mount isolation,
form submissions and retained controls after disposal. It checks captured
adapter arguments, retained state and visible DOM rather than claimed success.
Run correlation checks use one ID-keyed test receiver shared by matching mounts,
real pointer and Tab/Enter activation, remounts and browser-storage Load. They
count unchanged native UUID output, compare complete captured requests and
receiver admissions, and exercise repeated reconciliation with mutated arguments,
editing and replacement while fenced. Injected secure-identity boundary failures
check local refusal and a later explicit Run through the same mount. These local
fixtures establish neither backend execution nor durable admission or recovery.
An independently authored metadata-bearing graph also exercises native keyboard
movement of a focused card, pointer dragging, connection selectors and incident
node deletion. Complete expected snapshots check metadata, explicit storage
Save/Load, tab close/reopen, captured Run requests and mount isolation.
`PLAINA_WORKSPACE_ASSETS` may name a complete authoritative installed `plaina/web`
directory; missing installed files never fall back to checkout assets.

To check composition with the real tabs, palette, inspector and dashboard while
the canvas prerequisite is absent, explicitly substitute only its boundary:

```powershell
$env:PLAINA_WORKSPACE_FIXTURE_COMPONENTS = 'canvas'
node --test tests/browser/test_workbench.mjs
Remove-Item Env:PLAINA_WORKSPACE_FIXTURE_COMPONENTS
```

`PLAINA_WORKSPACE_FIXTURE_COMPONENTS` accepts comma-separated component names.
Every component not named must exist at the selected asset path. Inspector
editing uses the published `name=label` and `name=inputs` controls. Tests cover
rejected Load and `setState` snapshots against the real palette when supplied,
checking retained data, rendered fields and the following Save. The canvas
fixture also exposes explicit stale proposals and an application failure after
rendering, to check field ownership and restoration of partially updated views.
Its stale-proposal cases check current graph, edge and unchanged-endpoint
metadata after host updates, retargeted endpoints, and recovery from an invalid
dangling endpoint. This fixture evidence supplements real canvas behavior.
Recovery checks also reject later Save and Load acknowledgements after both
application and rollback fail, checking visible failure and remount guidance,
retained data, reenabled persistence controls and a continuing Run fence.
Those injected sequences establish shell behavior, not native canvas behavior.

For shell-only development before any component assets are available:

```powershell
$env:PLAINA_WORKSPACE_CONTRACT_FIXTURES = '1'
node --test tests/browser/test_workbench.mjs
Remove-Item Env:PLAINA_WORKSPACE_CONTRACT_FIXTURES
```

This explicitly serves minimal test-only component boundaries with the published
callbacks and inspector field names, while driving the real shell and a real
browser. It additionally checks canvas callback forwarding and field ownership.
Fixture-mode results
establish shell behavior only; they do not qualify real canvas geometry,
component validation/navigation, combined styles, or combined application
integration. Run default mode and the component suites after those assets land.
