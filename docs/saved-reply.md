# Reopen a named observation

`plaina.saved_reply` is a public Python composition over `FileStore`. Retain a
reply once, keep its returned capture reference in the surrounding host's saved
work, and resolve a later selection against that exact reference. There is no
global label registry, latest-reply lookup, service or second storage system.

The shared view is exactly:

```json
{"reply_id":"reading-1","caption":"Measured clearance","choices":[{"label":"B","text":"0.20 mm","capture":{"workspace":"measurements","object":"capture-..."}}]}
```

`text` is a bounded presentation summary, not verified source text or permission
to edit. The capture is the original observation reference; its ordinary read
returns the retained text, digest and source reference. Inspecting that capture
also exposes its original File and any selection. No raw asset payload goes in a
selection: it is exactly `{"reply_id":"reading-1","label":"B"}`. The host must
also supply the enclosing retained reply reference, not infer it from `B`.

## Runnable sequence

With plainA installed on Python 3.13+, run this from a disposable directory. It
creates two replies with B, replaces then removes the external reading, and
resolves both in fresh Python processes. With an existing workspace use the
host's `runtime.sources` instead of inventing another workspace identity.

```python
import json
from pathlib import Path
import subprocess
import sys

from plaina.saved_reply import retain_reply
from plaina.sources import FileStore

root = Path("saved-reply-workspace").resolve()
source = Path("reading.txt").resolve()
store = FileStore(root, "measurements")
source.write_text("clearance: 0.20 mm", encoding="utf-8")
file = store.handle("file.reference", {
    "owner": {"workspace": "measurements", "object": "notes"},
    "path": str(source)}, operation_id="reference")["file"]
retained = []
for identity, value in (("reading-1", "0.20 mm"), ("reading-2", "0.30 mm")):
    source.write_text("clearance: " + value, encoding="utf-8")
    capture = store.read({"kind": "file_current", "file": file})["value"]["value"]
    retained.append(retain_reply(store, {
        "reply_id": identity, "caption": "Measured clearance", "choices": [
            {"label": "B", "text": value, "capture": capture}]}))

reopen = """
import json, sys
from plaina.saved_reply import read_reply, resolve_choice
from plaina.sources import FileStore
store = FileStore(sys.argv[1], 'measurements')
for ref in json.loads(sys.argv[2]):
    view = read_reply(store, ref)
    selection = {'reply_id': view['reply_id'], 'label': 'B'}
    observation = resolve_choice(store, ref, selection)
    print(view['choices'][0]['text'], observation['value']['value'],
          json.dumps(observation['sources']))
"""
source.write_text("clearance: 0.90 mm", encoding="utf-8")
subprocess.run([sys.executable, "-B", "-c", reopen, str(root), json.dumps(retained)], check=True)
source.unlink()
subprocess.run([sys.executable, "-B", "-c", reopen, str(root), json.dumps(retained)], check=True)
```

Both reopens print `0.20 mm clearance: 0.20 mm` then
`0.30 mm clearance: 0.30 mm`, followed by the respective original capture source
and SHA-256. The counterexample is a current-file read, which would instead
capture 0.90 mm or fail after removal. Neither is the observation meant by old B.

## Contract and recovery

- `retain_reply(store, view)` validates the view and existing local capture
  references, then retains a versioned JSON capture with `derived_from` pointing
  to the choices. Only existing FileStore captures provide durable storage.
- `read_reply(store, retained_reply)` returns the detached shared view. It does
  not read current files or require every choice's evidence to remain available.
- `resolve_choice(store, retained_reply, selection)` validates exact reply ID and
  label, then returns `store.read({"kind":"capture","capture": ...})` unchanged.
  Saved capture selections remain effective. It performs no write or execution.
- IDs are nonempty and at most 128 characters; captions and each summary are at
  most 1024; there are 1-64 choices with nonempty labels of at most 64 characters.
  Labels are case-sensitive and unique within a reply. Unknown fields, including
  payloads or replacement targets in a selection, are rejected. The FileStore
  byte limit still applies to the encoded retained reply and evidence.
- Invalid input raises `ApiError` with canonical public `Error` codes. Duplicate
  labels use `invalid_command`; mismatched reply IDs and unknown labels use
  `invalid_selection`. The message distinguishes each cause. These errors can
  be retained by Runtime as terminal failed executions of a `local_read` node;
  an accepted submission receipt is not a successful choice resolution.
  Wrong-workspace references raise `missing_reference`. Missing captures/bodies
  raise `SourceError` with `capture_missing`; corrupt bytes retain FileStore's
  `integrity_error`. There is no fallback to a newer reading. A host can show the
  saved summary with evidence unavailable, preserve the reference, and ask for
  recovery; it must not present that summary as a successful evidence read.
- Keep the workspace identity and returned reply capture reference with the
  surrounding work. No discovery index, UI selection wiring, cross-workspace
  copying, write authorization or automatic execution is supplied here. A
  historical observation never authorizes a later edit.

## Source binding

This bounded composition follows owner dialogue line 8954, SHA-256
`0d2ed96a7e8ca59b2550b873c6b9d8f67456072d617dfb06d5cc0892e2779827`,
and the later engineering correction at line 16638, SHA-256
`f1b6b6b611aa11308fa102e5000a681670ec74d18602081459b7876684fad8e7`
(locate with Engineering's `product_dialogue.py show LINE`). The former supports
small named references instead of requiring universal geometry selection. The
latter cautions against bespoke administrative machinery. Here the observable
difference from a label-only/latest-file assumption is that old B still resolves
to the original observation after a later B and an external edit or removal.
