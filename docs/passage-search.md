# Find passages in retained captures

`plaina.passage_search` searches the content of an explicitly ordered list of
immutable capture Refs. It does not discover Files or captures. The
[File catalogue](files.md) locates current File metadata; metadata discovery does
not read captured content. Choose retained captures explicitly before searching.
Search never refreshes their external originals, creates a capture, maintains an
index, or submits downstream work.

## Request and result

The direct API returns an Observation and raises public `ApiError` on refusal:

```python
from plaina.passage_search import search_captures

observation = search_captures(
    runtime, [first_capture, selected_capture], "beta",
    context_chars=1, max_matches=64,
)
```

The ordinary node uses `passage_search_definition(code)`. Supply a retained Code
record containing `source`, `sha256`, `entrypoint` and `artifact_sha256`; the
builder detaches it and sets `entrypoint` to `execute_search`. Publish with
`definition.put`, place and connect using normal graph commands. Publication
verifies the source and installed artifact. Construction does no source access,
registration or execution. The node has empty state, `read` behavior and
`local_read` effect, a required single `request` input, a null-schema `run` action
and a generic tagged JSON `value` output.

The request input is a tagged JSON object, carried in the usual input Observation:

```json
{"kind":"json","value":{"captures":[{"workspace":"example","object":"capture-a"}],"query":"beta","context_chars":1,"max_matches":64}}
```

`captures` and `query` are required. Only `context_chars` (default 40) and
`max_matches` (default 64) are optional. Refs have exactly `workspace` and `object`,
both nonempty strings. Selection is the capture's saved selection; request Refs
cannot override it. Two distinct capture identities containing equal bytes remain
two inputs. Duplicate identities are refused.

The output Observation's tagged payload is exactly `{"matches":[...]}`. Each
match has exactly these fields:

```json
{"source":{"kind":"capture","ref":{"workspace":"example","object":"capture-a"},"revision":"2676f6c0cf3a093b6fabb21ea58c699adf8100de80c193ac1120613bfa049654","sha256":"2676f6c0cf3a093b6fabb21ea58c699adf8100de80c193ac1120613bfa049654","encoding":"utf-8"},"start":0,"end":4,"excerpt_start":0,"excerpt_end":5,"excerpt":"beta "}
```

This example's retained text is `beta beta`. The Observation's `sources` contains
every searched capture Source in caller order, including captures with no
matches. Runtime additionally attaches consumed request and definition evidence
when evaluating or retaining the ordinary node.

Matching is exact, case-sensitive Unicode code-point comparison, left to right
within each capture, with nonoverlapping matches. `aa` in `aaaaa` yields `[0,2)`
and `[2,4)`. Regex punctuation is literal. CRLF, NUL, astral characters, combining
marks and whitespace are preserved; there is no normalization or ranking.
Context expands each match on both sides and clamps at the selected text's ends.

All bounds are half-open code-point offsets **relative to the text returned by
the capture read**, including a saved selection. For selected text
`\U0001f9ed beta\r\nbeta e\u0301`, the `beta` matches are `[2,6)` and `[8,12)`;
with one context character, excerpts are `" beta\r"` and `"\nbeta "`. Occurrences
outside the saved selection are absent. Offsets are neither original byte
offsets nor absolute positions in the unselected document.

The complete Source is original evidence: its digest addresses the original
retained bytes, with the original saved selection when present. An excerpt is a
derived string. Search does not replace that digest with an excerpt digest or
pretend that relative offsets describe a new original source.

## Read an explicit page

For frequent matches, request a bounded page instead of a complete result:

```python
from plaina.passage_search import search_capture_page

observation = search_capture_page(
    runtime, [first_capture, second_capture], "a",
    offset=0, limit=2, context_chars=0,
)
payload = observation["value"]["value"]
```

The tagged JSON payload has exactly `matches`, `offset` and `next_offset`.
Matches have the same fields, original Sources and selection-relative code-point
positions as complete search. `offset` counts matches across the caller's ordered
capture list, rather than bytes or characters. With captures `a a a` and `a a`,
the explicit requests return:

| Requested offset | `(capture, start)` pairs | `next_offset` |
| --- | --- | --- |
| 0 | `(first, 0)`, `(first, 2)` | 2 |
| 2 | `(first, 4)`, `(second, 0)` | 4 |
| 4 | `(second, 2)` | `null` |

`next_offset` is `offset + len(matches)` only when another match exists. A final
page can be full and still have `next_offset: null`. An offset at or beyond the
end returns an empty page with `next_offset: null`; its `offset` remains the
requested value. No matches and an empty capture list also succeed.

The request requires `captures` and `query`. Its only optional fields are
`offset` (default 0), `limit` (default 32) and `context_chars` (default 40).
`offset` is a nonnegative built-in integer of at most 256 bits, and `limit` is a
built-in integer from 1 through 64. Boolean, float and integer-subclass selectors
are refused. `max_matches` belongs only to complete search. That API and
`passage_search_definition` still refuse more than `max_matches` matches with
`size_limit`; a 65-match capture is traversable through pages.

Publish `passage_page_definition(code)` with the exact retained
`plaina.passage_search` module bytes and the installed artifact identity. It sets
the retained entrypoint to `execute_page`. The ordinary node has the same ports,
empty state and read behavior as complete search, with the page request fields
above. Connect Page `value` to Select `input`, use path `["matches",0,"excerpt"]`,
then connect Select `value` to Encode JSON `input`. For the first page in the
table, Encode JSON returns the exact text `"a"`, including the quotes.

Each page is a fresh stateless read over the explicitly selected immutable capture
identities. Keep their order, query and context when requesting the next offset.
Changing the request changes later pages; it does not rewrite earlier retained
occurrences. The caller explicitly edits the request and previews or submits Run
for each page. Reading `next_offset` does not schedule work.

Every selected capture is read and validated once per successful page, including
captures after the requested matches and lookahead have been found. Every original
capture Source stays in the Observation, including captures without returned
matches, followed by inherited request/definition evidence for the node. A later
missing/corrupt capture or cumulative selected-text excess refuses the whole page.
The operation holds only the selected match page and a lookahead fact; it does not
build a complete match list, index, live-file cache or continuation store. Later
pages reread retained captures, so paging bounds match output rather than total
capture reads.

The request, query, context, aggregate text and complete output/provenance budgets
below also apply to pages. Output overflow returns `size_limit` without partial
success. Explicitly reduce `limit` or context, or correct the selected scope;
there is no automatic page-size reduction. Preview creates no occurrence or
capture. Explicit Run retains the consumed request, original Sources and exact
page output. After reopen, reading that execution output or replaying its command
returns the original evidence without rereading captures or creating work, as in
the retention example below.

## Bounds and correction

Inputs must use built-in types, excluding booleans for integers and excluding
subclasses. Limits are inclusive:

| Boundary | Limit |
| --- | --- |
| Unique capture Refs in a built-in list | 0–16 |
| Nonempty strict-Unicode query | 1024 UTF-8 bytes |
| Context on each side | 0–256 code points |
| Match limit (`max_matches`) | 1–64; actual count may be zero |
| Page size (`limit`) | 1–64; default 32; actual count may be zero |
| Match-page offset (`offset`) | 0 through `2**256 - 1` |
| Detached request payload | 65536 compact strict-JSON bytes, 16 nested containers, 8192 value/key occurrences |
| Cumulative selected text | 1048576 UTF-8 bytes |
| Complete returned Observation, including Sources | 65536 compact strict-JSON bytes |

Existing Runtime, FileStore and codec limits also apply. The entire request is
validated and detached before any capture read, even for an empty capture list
or a malformed later Ref. Each selected capture is read once in order through
`Runtime.read({"kind":"capture","capture":ref})`. Valid empty text and genuine
no matches succeed with an empty matches list.

For the ordinary node, the 65536-byte output budget includes inherited request
Sources and the captured definition Source, as well as every match and searched
capture Source. These Sources are kept in first-seen order without duplicates.
Duplicate identity uses public `plaina.api.encode` bytes, as Runtime does, not
Python dictionary equality. For example, integer and integral-float selection
offsets remain distinct Sources when their encodings differ; byte-identical
Sources count once. This includes inherited inputs and the search definition.
The leaf checks that complete Observation before Runtime can return or retain a
successful output. A direct helper result can therefore fit
while the same request through a node exceeds the budget because of provenance.

Malformed requests fail with `invalid_selection`, invalid Unicode with
`invalid_utf8`, and resource excess with `size_limit`. Search-owned error messages
are fixed and contain no payload. Genuine public capture-read errors retain
their categories, such as `capture_missing`, `missing_reference`, `integrity_error`
and `conflict`. A later missing capture, corrupt bytes, invalid Observation, or
any budget excess fails the whole operation. Results are never truncated or
replaced by an empty-success fallback. Reads already performed remain reads;
search publishes no partial result or capture.

Correct the request, reduce its scope/context, explicitly choose a valid retained
capture, or resolve the storage refusal through its owner. Then preview again or
submit a fresh command ID. Reusing the original command returns its receipt;
changing its arguments under the same ID is `command_conflict`. Missing or
wrong-tagged node inputs are refused before admission. A well-typed request that
fails transformation after admission retains a failed occurrence with null
outputs. Correction does not erase that evidence.

## Compose and retain an observation

Wire an ordinary state-bearing request producer to Search's `request`, Search's
`value` to the existing [Select](node-library.md) node's `input`, and Select's
`value` to Encode JSON's `input`. For the two captures above, choose Select path
`["matches",3,"excerpt"]`; its JSON value is `"\nbeta "`. Encode JSON produces
the exact text `"\"\\nbeta \""` (a JSON string document including its quotes).

Editing the producer through `state.compare_set`, placement, wiring and repeated
preview create no execution occurrence. Preview reads the retained captures but
does not activate a value-connected effectful sink. Deliberately submit Search's
`run` to retain the full observation independently of the derived excerpt:

```python
receipt = runtime.invoke({
    "id": "retain-passages", "op": "execution.submit",
    "args": {
        "target": {"node": search_instance, "port": "run"},
        "expected_definition": search_definition["revision"],
        "inputs": {}, "parent": None,
    },
})
assert receipt["error"] is None
saved_request = {
    "kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value",
}
saved_observation = runtime.read(saved_request)
```

Inspect the execution status: an accepted receipt can refer to a failed
occurrence. A succeeded Search retains its exact output, code identity, consumed
request evidence and capture Sources. Select/Encode remain ordinary editable
consumers; explicitly submit their own `run` if that derived observation should
also be retained. A connected sink needs its own deliberate action.

To retain the encoded excerpt as a separate artifact, deliberately call
`file.create` with an owner, `relative_path: "excerpts/chosen.json"`, `content`
equal to Encode JSON's exact text, `encoding: "utf-8"` and `immutable: true`.
The receipt includes File and capture Refs. You can explicitly issue
`source.capture` on that File and read the returned Ref with
`runtime.read({"kind":"capture","capture":excerpt_capture_ref})`, including
after workspace reopen. This separate capture's digest identifies the derived
JSON bytes; the retained search occurrence preserves the original Source evidence.

Change the query or selected Refs through the producer's `state.compare_set` for
fresh preview/new work. Old execution output stays exact. After closing and
reopening the workspace with `open_workspace(workspace_path)`, read
`saved_request` again to inspect that same observation and provenance, even if
the external original files changed or disappeared. Replaying the original
accepted command creates no new evaluation, capture read, occurrence or effect.

```python
from plaina.runtime import open_workspace

runtime.close()
with open_workspace(workspace_path) as reopened:
    assert reopened.read(saved_request) == saved_observation
```

The page and complete-result contracts are exercised with real FileStore/Runtime
persistence and retained candidate code. From this checkout, use an
[isolated installed wheel](development.md#install-and-run-locally) and run:

```powershell
python -m pytest tests/test_wired_passage_page.py tests/test_passage_search_pages.py tests/test_passage_search.py -q
```

## Search ordered Capture wires

Use `wired_page_definition(code)` to search saved reports without copying Capture
IDs into a request. For each report, select its execution and output port with a
[saved Capture reader](saved-outputs.md) and connect `value` to `captures`.
Set each binding's `order` to choose the search order, independent of where you
placed the nodes. Runtime resolves the wires as one Observation containing a
JSON list of tagged Capture values. Connect an ordinary Text node to `query`.

The optional JSON input `options` defaults to `{"kind":"json","value":{}}`.
Its payload accepts only `offset`, `limit` and `context_chars`, with the same
bounds and defaults as `search_capture_page`. For example, bind `beta late`
at order 0 and `early beta` at order 1. With query `beta` and payload
`{"limit":1,"context_chars":0}`, preview returns `beta` at `[0,4)` in the first
report and `next_offset: 1`. Set `offset` to that match count and preview again
to get `[6,10)` in the second report and `next_offset: null`. Start at zero
after changing the query, selection or wire order.

Use at most 16 distinct Capture Refs. If two readers select the same capture,
change one reader's selection before trying again. A missing or corrupt report
rejects the entire page, even after lookahead. Preview never runs the report
producers or refreshes Files. Run the search node explicitly to retain one page
and its evidence. Read that execution's `value` with `execution_output` after
editing the query or reopening the workspace.
