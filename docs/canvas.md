# Graph canvas

`plaina/web/canvas.js` exports `mountCanvas({container, state, onChange,
onRun})`. The module is DOM-only: it does not fetch, persist, execute nodes, or
create a shared singleton. Load `canvas.css` with it and give `container` a
height.

## State and lifecycle

The state is plain JSON:

```js
{
  nodes: [
    {
      id: 'source', label: 'Source', x: 80, y: 120,
      ports: [{id: 'out', label: 'Value', direction: 'out'}]
    },
    {
      id: 'sink', label: 'Sink', x: 420, y: 120,
      ports: [{id: 'in', label: 'Input', direction: 'in'}]
    }
  ],
  edges: [{
    id: 'wire', source: {node: 'source', port: 'out'},
    target: {node: 'sink', port: 'in'}
  }]
}
```

Each node ID is unique, and port IDs are unique within their node. Positions are
finite canvas coordinates. An edge must point from an `out` port to an `in` port; invalid initial state or
`setState` input throws a `TypeError` and leaves the current view intact,
including any selected group, provisional gesture and retained failed proposal.

Mounting returns `{setState(nextState), destroy()}`. The component copies state
at the boundary, so later edits to the caller's object or to an `onChange`
snapshot cannot change the mounted graph. `setState` replaces the graph and
cancels an in-progress gesture. `destroy` removes the DOM and listeners and is
safe to call more than once. Wire geometry refreshes when a hidden container is
shown and when viewport or node layout changes. Each mount owns its resize
observer and disconnects it on destroy.

`onChange(nextState)` receives a fresh graph snapshot after a completed node
drag, accepted keyboard move, connection, or deletion. Panning, zooming, mounting,
cancelled gestures, and invalid updates do not call it. The host owns persistence and can
accept or override the proposed edit through `setState`, including synchronously
inside `onChange`. The supplied graph wins without another callback. If a node
card has focus, replacement restores focus and selection to that node's stable
ID when it still exists, as a singleton. The mount-local group is cleared by
valid replacement; the host owns adoption of each complete proposal. Invalid
replacement leaves the usable graph intact.

If the synchronous `onChange` callback throws, the visible edit stays in place.
An edit reporting indicator says the outcome is unconfirmed and offers a
**Retry edit** button. The indicator exposes no exception details or graph
contents. A thrown callback may already have acted: hosts remain responsible
for reconciling their own effects before explicitly retrying. This indicator
does not establish host refusal, rollback, persistence or execution outcome.

Retry sends a fresh detached copy of the exact retained proposal through the
same callback, even after deletion or with no node selected. Another throw
keeps it available. Only the latest failed complete proposal is retained per
mount: a later ordinary edit reports its new graph and replaces the retry
proposal if it throws, or clears the reporting failure if it returns normally.
A normal return only clears that failure; the callback's return value is not
an acknowledgement protocol and does not mean accepted, saved or executed.
Panning, zooming, selection, focus and gesture cancellation do not retry or
discard the retained proposal. Retry cancels any unfinished pointer or keyboard
connection gesture before reporting the completed proposal. There is no timer
or automatic retry.

A valid authoritative `setState` silently supersedes the failed proposal and
clears its indicator; invalid replacement preserves both the usable graph and
retry state. This also applies when the host calls `setState` inside `onChange`
and subsequently throws: the replacement wins. Destroy discards recovery state
and disables listeners, including on retained, detached controls. Reporting
recovery performs no Run, storage or network operation of its own.

## Interaction

- Shift plus a primary card press toggles membership in a mount-local node set.
  Tab to a card and press Control+Space or Command+Space to toggle it by keyboard.
  Exactly one command modifier is required, without Shift, Alt or AltGraph;
  held Space keydowns do not toggle again until release. Host-cancelled and
  composing keys are ignored using the guards below. Toggling does not move,
  connect, report an edit or Run. Selected cards have a visible selection border
  and an accessible pressed state; the dashed focus outline is separate.
  Tab and other focus navigation preserve an explicitly toggled set, including
  empty and singleton sets. Ordinary card focus otherwise selects that card.
  An ordinary press on an unselected card establishes a singleton; pressing a
  selected card preserves its group for dragging. Clicking the background clears
  selection. Clicking a connection selects only that connection and clears the
  node set; Enter/Space on a focused connection also selects it explicitly.
  Selecting nodes clears connection selection.
- Drag any selected node with the primary pointer to move the entire set by
  the same world delta, preserving relative geometry and all connections.
  Release reports one detached final graph, without snapping or allocating IDs.
  Pointer capture keeps coordinates stable
  when the pointer leaves the viewport, including while zoomed. Press Escape to
  cancel the current node or pan gesture. Escape, pointer cancellation, lost
  capture, Fit graph, valid `setState`, Retry edit and destroy roll back every
  provisional member and release capture without a later stale release edit.
- Tab to a selected card, then use ArrowLeft/Right/Up/Down to move its set by one canvas
  unit; Shift plus an arrow moves it by ten. Each accepted keydown, including
  each held-key repeat, emits one detached `onChange` snapshot and retains
  selection and card focus. A focused unselected card moves alone and becomes
  the singleton. Deltas use graph coordinates regardless of zoom, pan
  or native viewport scroll. Ports, connections and the background are not
  movement targets. Control, Meta, Alt, AltGraph, host-cancelled events and IME
  composition suppress movement, as do pending pointer gestures or keyboard
  port connections. Every member's resulting coordinates must be finite before
  any group movement is applied. An invalid pointer delta restores the complete
  gesture preimage; a later corrected move remains usable. Nonfinite keyboard
  results leave the whole group unchanged without an edit.
  Positioning is presentation only: it never runs nodes or changes connections,
  and the host owns acceptance and persistence.
- Drag from either port to the opposite direction. The view normalizes the
  orientation to output-to-input, previews the wire, rejects same-direction and
  duplicate connections, and reports accepted wires through `onChange`.
  Keyboard users can focus a port and press Enter, focus the other port, and
  press Enter again.
- Delete/Backspace or the toolbar's Delete selection button removes the complete
  node set and every incident connection once, in one `onChange` snapshot.
  Surviving nodes and connections keep their collection order and data. With a
  connection selected, deletion removes just that connection.
- Canvas Delete/Backspace, Escape, and Enter/Space on node cards or connections
  require no Shift, Control, Meta or Alt modifier. Like arrow positioning, they
  ignore keys already cancelled by the host, active composition in this mount,
  `isComposing`, legacy key code 229 and AltGraph. A refused key leaves selection,
  focus, the graph, gesture previews and pending keyboard connections intact;
  the canvas neither cancels nor stops that event and calls neither `onChange`
  nor `onRun`. After the guard ends, ordinary Escape still rolls back a gesture
  to its starting position or cancels a pending keyboard connection.
  Composition ends on `compositionend` or when focus leaves the entire mount,
  so a missed end event outside the canvas cannot leave its commands disabled.
  Moving focus within the mount retains composition; other mounts have their
  own lifecycle. These rules cover the canvas keyboard handlers, not the
  browser's native Enter/Space activation of buttons such as ports or Run.
- Drag empty space to pan. The wheel zooms around the pointer; the toolbar has
  zoom in, zoom out, and reset controls. These view changes are local and do
  not alter graph coordinates or call `onChange`.
- Choose **Fit graph** to frame every card, even with a selection. To focus on
  a working group, Shift-click its cards and choose **Fit selection**. Click
  either button or Tab to it and press Enter. **Fit selection** is disabled
  when only a connection or nothing is selected. With one or more cards
  selected, it centers just those cards and reports **Selection fitted.**
  Other cards can remain offscreen. The same nodes stay selected for Run.
  Both actions measure the target cards and usable viewport with fractional CSS
  pixel precision. They measure card widths and varying port-row heights
  without the current camera transform, so the result does
  not depend on the previous pan or zoom, including at the 35% fit boundary.
  Fitting uses the space below the toolbar, even when it wraps in a narrow panel.
  The zoom label reserves stable space so percentage changes do not reflow it.
  At the minimum zoom boundary, fractional coordinate arithmetic can round below
  35%; Fit checks the actual rendered bounds at 35% before refusing that view.
  Fitting centers their occupied bounds and chooses the largest uniform zoom
  between 35% and 250% that leaves at least 24 CSS pixels on each side. It resets
  native viewport scrolling and changes only this mount's local camera; it does
  not rearrange nodes, save, call `onChange`, or Run. An empty graph returns to
  the origin at 100% zoom with zero scroll.
  Fit first cancels unfinished node drags, pans and pointer or keyboard
  connections through the normal rollback and pointer-capture cleanup. A node
  drag returns to its starting coordinates without reporting an edit. Selection
  identity and any retained failed edit proposal survive; fitting never retries
  or discards that proposal.
  If the canvas is hidden or too small for the padding, show or enlarge it and
  choose the same action again. If a distant node prevents fitting the graph at
  35%, select a smaller group and choose **Fit selection**. If the selection
  still spans too far, Shift-click distant members to remove them from the
  selection or enlarge the canvas, then retry. Unrepresentable node geometry
  requires a corrected graph. A local status explains the refusal. The graph,
  selection, camera and native scroll after gesture cancellation stay intact.
  Becoming visible, resizing and receiving a graph do not automatically fit it.
  Fitting covers node rectangles and keeps normal wire endpoints aligned with
  their ports; it does not promise containment of every Bezier curve excursion.
  The host owns viewport persistence and Runtime topology edits; Fit provides
  neither.
- Tab can reveal distant nodes through native viewport scrolling. Wires, pointer
  coordinates, and wheel zoom account for that scroll as well as pan and zoom.
  Starting a pan, node drag, or wheel zoom folds the native scroll offset into
  the local view without moving the visible scene. Dragging follows each pointer
  delta and wheel zoom holds the point under the pointer even when moving or
  shrinking distant content reduces the scrollable area. This also works while
  zoomed. Escape restores the position from the start of a node or pan gesture.
- Run calls `onRun(selectedNodeIds)` in accepted graph order, independent of
  toggle order, or `onRun(allNodeIds)` with no nodes selected (including single
  connection selection). It first rolls back any unfinished gesture. It is the
  only execution callback; editing and view changes never run the graph.

Visible labels and status messages use `textContent`. Nodes, ports, connections,
the canvas workspace, Run, zoom controls, and deletion have accessible names or
keyboard paths. The component does not implement focus-visible styling for
every host theme; consumers may extend the supplied CSS.

The canvas is a generic editor. It does not define node semantics, evaluate
edges, save workspaces, or guarantee that an `onRun` request was accepted or
completed. Hosts remain responsible for those boundaries and for reporting
durability and execution results.

Run the real browser checks from the repository root with:

```text
node --test tests/browser/test_canvas.mjs
```

The check uses an ephemeral loopback server and a real headless Chromium
boundary. If Chromium is not installed, set `PLAINA_BROWSER` to its executable;
a missing browser is a missing prerequisite for this acceptance check.
