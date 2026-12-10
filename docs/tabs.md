# Workspace tabs

`plaina/web/tabs.js` exports `mountTabs`. Serve it as an ES module and load
`plaina/web/tabs.css`. The component renders headers and close/reopen controls;
the host owns workspace contents, drafts, storage and execution.

```html
<link rel="stylesheet" href="/assets/tabs.css">
<div id="tabs"></div>
<main id="workspace"></main>
<script type="module">
  import { mountTabs } from '/assets/tabs.js';

  let workspace = {
    tabs: [{ id: 'notes', title: 'Notes' }, { id: 'flow', title: 'Flow' }],
    activeId: 'notes',
  };
  const tabs = mountTabs({
    container: document.querySelector('#tabs'),
    state: workspace,
    onChange(nextState) {
      workspace = nextState;
      document.querySelector('#workspace').textContent =
        `Showing ${workspace.tabs.find(tab => tab.id === workspace.activeId)?.title ?? 'no workspace'}`;
    },
  });
  // Later external changes: tabs.setState(workspace).
  // On host teardown: tabs.destroy().
</script>
```

Map `/assets/` to the packaged `plaina/web` resources in your host. No server,
fetch, framework, persistence or content renderer is created by this component.

## State and lifecycle

Pass one options object with `container` (a DOM element), `state`, and the
required synchronous `onChange(nextState)` callback. State has the shape
`{tabs: [{id, title}], activeId}`. IDs are unique nonempty strings; titles are
strings, including empty strings. `activeId` names an open tab, or is `null`
when `tabs` is empty. Invalid state throws `TypeError` before changing the view.
The complete state, including extra state/tab fields, must be plain JSON data:
null, booleans, strings, finite numbers, dense arrays and plain objects with
enumerable string data properties. Null-prototype dictionaries are also accepted.
Non-JSON values (such as Map, Date, BigInt, undefined, non-finite numbers and
cycles), custom prototypes, accessors, symbol/nonenumerable properties and extra
array properties throw `TypeError`. Validation does not invoke getters. Rejection
by either `mountTabs` or `setState` leaves DOM, focus and closed-tab history intact
and emits no `onChange`. Convert metadata to JSON data before retrying.
Extra state/tab fields are preserved, including when reopening; they do not
affect the controls. Titles render as literal text.

The mount snapshots inputs and emits an independent snapshot after each actual
user change. It never mutates the caller's objects. User actions update the
local view immediately; `onChange` reports that presentation state, not a durable
save or execution result. A host can synchronously call `setState` in the callback
to apply its current governing state. Callback errors are not caught or retried;
the local change has already occurred. Storage failures and recovery belong to
the host.

`setState(state)` validates and replaces the open tabs without emitting
`onChange`. It preserves keyboard focus by ID where possible, falling back to
the active tab or the reopen control when a focused tab disappears. It does
not move focus into the component from elsewhere. Mutating an input after
`setState` has no effect; call `setState` again to render another change.

`destroy()` removes only this mount's DOM and listeners, discards its closed-tab
history, and leaves existing host content alone. Repeated destruction and later
`setState` calls have no effect. Multiple mounts have independent state,
callbacks, focus handling and history.

## Close, reopen and keyboard use

- Clicking a header activates it. Selecting the active header again emits no
  change.
- Each tab has a visible close button with an accessible name `Close <title>`.
  Closing an inactive tab preserves the active ID. Closing the active tab selects
  the next tab to its right, otherwise the tab to its left. Closing the last tab
  produces `{tabs: [], activeId: null}`. Close moves focus to the active header,
  or to the reopen button when empty.
- **Reopen closed tab** restores the most recently closed tab with its original
  ID, title and metadata, inserts it at its former index clamped to the current
  list length, and activates/focuses it. Repeated reopen uses reverse close order.
  The button is disabled when history is empty.
- Left/Right arrows wrap across headers and activate/focus the next header.
  Home/End activate/focus the first/last header. After a host update preserves
  focus on an inactive header, these keys still focus their target even if it is
  already selected; moving focus alone emits no `onChange`.
  Delete closes the focused header.
  Native Enter/Space activate focused buttons. Tab visits the active header,
  its close button, then the enabled reopen button. Inactive headers and close
  buttons are reached through arrow navigation or pointer input.
- **Ctrl+Shift+ArrowLeft / Ctrl+Shift+ArrowRight** moves the focused header one
  position left/right without wrapping. At the corresponding end it does nothing
  and emits no change. A move preserves the active ID, all tab/state metadata and
  focus on the same tab, including an inactive header retained after a host
  update. The strip scrolls to keep the focused header visible. The shortcut
  applies only to headers, requires Ctrl+Shift without Alt or Meta, and does not
  reorder tabs while typing in host controls.

Header navigation, Delete and Ctrl+Shift arrow reordering honor a keydown already
cancelled with `preventDefault()`, for example by a capturing host listener. They
also ignore keys during this mount's composition lifecycle and events marked
`isComposing`, legacy `keyCode` 229 or AltGraph. Refused keys leave order, selection,
metadata, focus and closed-tab history unchanged, emit no `onChange`, and continue
propagating without the component cancelling them. Ordinary pointer and native
button activation retain their existing behavior.

Composition tracking starts on `compositionstart` within the mount and clears on
`compositionend` or when focus leaves the mount. Moving focus between its controls
keeps the lifecycle active, including internal pointer activation and header
replacement by `setState` that restores focus inside the mount. Each mount tracks
its own lifecycle; the next eligible key works without remounting, and synchronous
host `setState` acceptance or override still governs the resulting presentation.

Reordering changes only the presentation order of open tabs. Each successful
move emits exactly one detached `onChange` snapshot; the host still owns contents,
drafts and persisted presentation. The host can synchronously accept the proposed
order with `setState(nextState)` or replace it with its governing order, silently
and with focus preserved by ID where possible. Closing a moved tab records its
current index; reopen restores that position using the clamped-index rule above.

History exists only for closes performed in this mount. `setState` retains that
history, dropping entries whose IDs are already open to prevent duplicates.
External removals are not recorded as closes. Remount to start a different
workspace with empty history. Reload/restart restoration, tab creation, rename,
drag reordering and global reopen shortcuts are not supplied. Closing/reopening
a header never deletes, reloads or executes its underlying content; retain that
content by stable tab ID in the host. Tab panel DOM and any `aria-controls`
relationships belong to the host, so the component creates no placeholder panels.

## Browser verification

From the repository root, use Node.js 22+ and an installed Chromium browser:

```powershell
node --test tests/browser/test_tabs.mjs
```

Chrome/Edge are discovered at common locations, or set `PLAINA_BROWSER` to an
explicit Chromium executable. Missing prerequisites fail rather than skip.
The suite owns an ephemeral loopback server, temporary browser profile and hidden
headless process. It drives real clicks and keys and reads selection, focus,
callback snapshots, literal titles, atomic non-JSON rejection and independent
mount behavior. Reorder checks include synchronous host overrides and actual
header/scroll geometry in a constrained-width strip. Set
`PLAINA_COMPONENT_ASSETS` to an installed `plaina/web` directory to serve those
exact JS/CSS bytes instead; missing resources fail without a checkout fallback.
These are component checks, not a complete workspace host or assistive-technology
conformance check.
Cancellation checks use a capturing host listener and real Chromium CDP keys after
Tab focuses a header. Composition lifecycle events and per-event `isComposing`,
keyCode 229 and AltGraph signals are injected; these checks establish component
guards and recovery, not hardware IME or keyboard-layout conformance.
Regression checks also retain the lifecycle across unchanged host replacements
and internal header clicks, then verify recovery on composition end or focus
departure with the original closed-tab metadata intact.
