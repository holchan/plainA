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

The search matches substrings of definition titles and port labels without regard
to letter case. Leading and trailing query whitespace is ignored. It does not
reorder or edit definitions and never calls `onSelect`. Use the
search field with unmodified Arrow Up or Down to navigate results, Home or End to
reach the first or last result, and Enter to select the active result (the first match if
none is active). Selection hides the results and returns focus to search before
calling `onSelect` once with the original definition object. Arrow navigation
wraps at either end. Escape hides results and an empty-state message while
retaining the query; typing or using an arrow key opens matching results again. Pointer
selection calls the same host callback as keyboard selection. The field is a
combobox tied to an accessible listbox, and empty definitions and unmatched
searches display a live status message.

Palette navigation, Escape dismissal and Enter selection require no modifiers.
Shift, Control, Meta, Alt, AltGraph and mixed modifiers leave native search-field
editing available without moving the active result, reopening dismissed results
or selecting a definition. In particular, Shift+Home/End selects search text.
The form-safe exception is modified Enter: it is prevented to avoid submitting an
enclosing form, but never selects a node. Unmodified Enter also prevents form
submission when results are empty or dismissed. Held Enter does not repeat a
selection. Keydowns already cancelled by a host listener (`defaultPrevented`),
composition events and legacy IME key code 229 do not perform palette commands.

Pass a new `{ definitions, query }` state object to `setState(state)` to replace
the displayed definitions and reset navigation. Search edits belong to the
mounted view; they do not mutate the supplied state or emit a host callback.
`destroy()` removes this view and its listeners without clearing other content in
the container or affecting another palette. Both lifecycle operations belong to
the returned `{ setState, destroy }` handle. A destroyed palette rejects later
`setState` calls.

Mounting or updating with malformed state throws a `TypeError` before changing
the DOM. Invalid updates preserve the last valid view. Selection callback errors
are not converted into successful results or retried; host error handling and
any subsequent view updates belong in the callback.

The component makes no network requests, model calls or execution requests. The
host owns node instances, placement, persistence and any execution after a
selection. It stores no workspace state. To run the real Chromium input checks
from this checkout with Node.js 22+ and Chrome or Edge installed, use:

```powershell
node --test tests/browser/test_palette.mjs
```

The suite starts an ephemeral loopback asset server and a headless Chromium
profile, drives search and keyboard input through CDP, checks independent
instances, literal hostile labels, native modified text selection, host-cancelled
keys and enclosing-form submission counts, and removes its profile under `C:/tmp`
on Windows. Set `PLAINA_BROWSER` to choose a Chromium executable or
`PLAINA_TEST_TMPDIR` to choose a scratch directory. Missing browser prerequisites
fail the run.

To exercise an installed asset directory with the same suite, set
`PLAINA_COMPONENT_ASSETS` to its absolute `plaina/web` path. That directory is
authoritative; missing JS or CSS fails without a source-checkout fallback.

These checks cover the mounted UI with explicit in-memory host callbacks. They do
not establish a complete workspace's catalogue loading, node placement,
persistence or execution integration. Browser accessibility roles and keyboard
paths are checked. AltGraph, composition and repeat flags are injected into
browser events; they do not establish physical AltGraph or native IME behavior.
Assistive-technology, native IME and mobile testing remain separate. There is no
list virtualization or performance claim for very large
catalogues.
