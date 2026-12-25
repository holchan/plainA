# Node palette

`plaina/web/palette.js` exports `mountPalette`; `palette.css` supplies scoped
styles. Serve both assets from the same directory and import them from your page:

```js
import { mountPalette } from './palette.js';

const definitions = [
  { id: 'text', title: 'Text', ports: [{ id: 'value', label: 'Value', direction: 'out' }] },
];
const palette = mountPalette({
  container: document.querySelector('#palette'),
  state: { definitions, query: '' },
  onSelect(definition) {
    // The host decides whether and where to add this generic definition.
    console.log(definition.id);
  },
});
```

Include `<link rel="stylesheet" href="./palette.css">` in the hosting HTML.

Each definition has a nonempty unique `id`, a nonempty `title` and a `ports`
array. Port IDs are unique within a definition. Each port has a nonempty `id`, a
nonempty `label` and a `direction` of `in` or `out`. Additional definition fields
remain available on the original object passed to `onSelect`.

If two definitions have exactly the same title, look below the title for the
definition ID. For example, choose `operations/B` rather than `operations/A`
when both say **Build report**. The ID is also part of the accessible option
name. Whitespace that can otherwise be visually or audibly ambiguous gets a
visible note identifying its count and position, such as **1 trailing space**.
These notes do not change the ID used for search or placement. Search and
direction filters keep the ID visible even with only one match. A valid refresh
removes the ID when the title becomes unique in the supplied catalogue. The
palette neither fetches definitions nor checks provider availability.

The search matches substrings of definition IDs, titles, port IDs and labels without
regard to letter case. Leading and trailing query whitespace is ignored. IDs are
matched literally, including punctuation and Unicode; they are not patterns or
references to resolve. For example, a definition with ID `http-request`, title
`Send` and an `authorization` port labelled `Credential` matches ` HTTP-REQ `,
`AUTHORIZ` and `Credential`. Searching does not reorder or edit definitions and
never calls `onSelect`. Search fields use the accepted snapshot: later caller
mutations to IDs, titles or ports take effect only after a valid `setState`.
Use the search field with unmodified Arrow Up or Down to navigate results, Home or End to
reach the first or last result, and Enter to select the active result (the first match if
none is active). Selection hides the results and returns focus to search before
calling `onSelect` once with the original definition object. Arrow navigation
wraps at either end. Escape hides results and an empty-state message while
retaining the query; typing or using an arrow key opens matching results again. Pointer
selection calls the same host callback as keyboard selection. The field is a
combobox tied to an accessible listbox, and empty definitions and unmatched
searches display a live status message.

Use the native **Port direction** select to narrow the complete supplied
catalogue locally. **All directions** is the default and includes definitions
with no ports. **Has input** requires at least one declared `direction: 'in'`
port; **Has output** requires at least one `direction: 'out'` port. A definition
with both directions appears under either filter. Source order is retained.
Direction and text matching combine with AND: the definition must satisfy both,
but the text can match its ID, title or any port ID or label, including a port of the
opposite direction. Types, modes, cardinalities and connection compatibility
are not inferred. This local view filter does not perform backend exact-port
catalogue querying or request additional definitions.

Changing direction never calls `onSelect`. It keeps the exact query, search input
and caret, retains an active matching choice by stable ID, and clears a choice
that is excluded. A retained choice is revealed within the list without moving
host scroll or control focus. An oversized choice already spanning the list
viewport keeps its visible portion. Open results remain open; dismissed results stay dismissed
until deliberate typing or search navigation. Direction belongs to each mount
and survives both default and preserving `setState` refreshes. The select itself
is retained across accepted updates, including when it has focus. It is not a
field in the supplied state or an additional `setState` option.

Palette navigation, Escape dismissal and Enter selection require no modifiers.
Shift, Control, Meta, Alt, AltGraph and mixed modifiers leave native search-field
editing available without moving the active result, reopening dismissed results
or selecting a definition. In particular, Shift+Home/End selects search text.
The form-safe exception is modified Enter: it is prevented to avoid submitting an
enclosing form, but never selects a node. Unmodified Enter also prevents form
submission when results are empty or dismissed. Held Enter does not repeat a
selection. Keydowns already cancelled by a host listener (`defaultPrevented`),
per-event `isComposing` flags and legacy IME key code 229 do not perform palette
commands.

Each mount also tracks the search input's `compositionstart`/`compositionend`
lifecycle. Until composition ends, keys do not navigate, dismiss or select, even
when a keydown omits its composition flags. The palette leaves these keys
uncancelled and lets them propagate to the composing editor, including Enter.
Focus leaving the palette clears this state if no `compositionend` arrives;
ordinary keys work again on return. `setState` can replace the catalogue and query
during composition but does not end this guard. Subsequent navigation and
selection use the latest accepted state. Other mounts and explicit pointer
selection remain independent of the keyboard composition guard.

Pass a new `{ definitions, query }` state object to `setState(state)` to replace
the displayed definitions, clear the active choice and reopen matching results.
`setState(state, { preserveNavigation: false })` has the same reset behavior.
Search edits belong to the mounted view; they do not mutate the supplied state
or emit a host callback.

For a catalogue refresh, opt in with:

```js
palette.setState({ definitions: refreshedDefinitions, query: currentQuery }, {
  preserveNavigation: true,
});
```

Preservation applies only when the supplied query exactly equals the view's
current query, including case and whitespace. Search matching still ignores
outer whitespace; the input retains it verbatim. Hosts must supply that current
query explicitly; the palette does not maintain a separate query registry.
An unchanged query preserves open/dismissed state and retains the active matching
definition by its accepted `id`, even when definitions are inserted, reordered,
renamed or replaced with new objects. Search fields, titles and ports use the
newly accepted state. If that ID disappears or no longer matches the query and
chosen direction, the active choice is cleared, with no replacement automatically
highlighted. A later reappearance does not restore it. Ordinary navigation can choose again; explicit
Enter with no active choice keeps the existing first-match behavior. A changed
query uses the default navigation reset even with preservation enabled.

A preserving refresh never selects or focuses a control. It keeps the search
input, caret/selection and list scroll position, revealing a retained active
option within the list only if its current geometry requires it. Dismissed
results stay dismissed until ordinary explicit typing or navigation. If an
active option is taller than the list and already spans its viewport, refresh
keeps the visible portion rather than moving between the option's edges. The
composition lifecycle guard survives either kind of update. After refresh,
explicit selection returns the **latest accepted original definition object**
for that result, rather than the earlier object with the same ID.

`destroy()` removes this view and its listeners without clearing other content in
the container or affecting another palette. Both lifecycle operations belong to
the returned `{ setState, destroy }` handle. A destroyed palette rejects later
`setState` calls.

The optional second argument must be a plain object containing only the optional
boolean `preserveNavigation`; other fields, arrays, null and nonboolean values
are rejected. Mounting with malformed state or updating with malformed state or
options throws a `TypeError` before adopting any changes. Definitions and ports
must be dense arrays: missing slots are invalid, even after valid entries.
Invalid updates preserve the direction and exact last valid view, navigation,
focus and input selection so a corrected update can be accepted. Selection callback errors are not converted into
successful results or retried; host error handling and any subsequent view
updates belong in the callback.

The component makes no network requests, model calls or execution requests. The
host owns node instances, placement, persistence and any execution after a
selection. It stores no workspace state. To run the real Chromium input checks
from this checkout with Node.js 22+ and Chrome or Edge installed, use:

```powershell
node --test tests/browser/test_palette.mjs
```

The suite starts an ephemeral loopback asset server and a headless Chromium
profile, drives search and keyboard input through CDP, checks independent
instances, literal hostile labels, native modified text selection, pointer-opened
and keyboard-activated native direction options, host-cancelled
keys and enclosing-form submission counts, and removes its profile under `C:/tmp`
on Windows. Refresh checks cover replacement-object identity, literal refreshed
titles/ports, active-option geometry, selection/caret retention, dismissal,
invalid-update refusal (including sparse definitions and ports), direction/query
conjunctions, literal definition/port identifier matches, portless and bidirectional
definitions, snapshot isolation after caller mutations, retained controls after
destroy and mount isolation.
Refusal checks retain the exact accepted option and verify that later Enter returns
only its original definition before a corrected refresh is accepted. An oversized
option check uses real keyboard navigation and pointer-wheel scrolling, then
verifies repeated unchanged refreshes
keep the same visible portion. Every scenario checks for zero page fetch
calls; the fixture also rejects unexpected asset-server requests. The host callback
records selection only and exposes no save/run operations. Set `PLAINA_BROWSER`
to choose a Chromium executable or
`PLAINA_TEST_TMPDIR` to choose a scratch directory. Missing browser prerequisites
fail the run.

To exercise an installed asset directory with the same suite, set
`PLAINA_COMPONENT_ASSETS` to its absolute `plaina/web` path. That directory is
authoritative; missing JS or CSS fails without a source-checkout fallback.

The component checks cover the mounted UI with explicit in-memory host callbacks. They do
not establish a complete workspace's catalogue loading, node placement,
persistence or execution integration. Browser accessibility roles and keyboard
paths are checked. AltGraph, composition and repeat flags are injected into
browser events. Composition lifecycle checks inject `compositionstart` and
`compositionend`, then send unflagged keys through CDP; they do not establish
native OS IME behavior or native form behavior during a hardware IME session.
The fixture models an editor consuming Escape after observing that the palette
has not cancelled or stopped it; otherwise, outside a native IME session,
Chromium's search input clears the query by default.
The form-submission checks cover noncomposing Enter. These tests do not establish
physical AltGraph behavior.
Assistive-technology, native IME and mobile testing remain separate. There is no
list virtualization or performance claim for very large
catalogues.

To check same-title placement on the installed workspace page, run
`python -B -m pytest tests/test_workflow_palette_identity.py -q -p no:cacheprovider`
from the checkout with development and browser prerequisites installed. The test
uses the loopback host, Chrome input and accessibility data, and browser-local
Save/Load. It does not run either operation.
