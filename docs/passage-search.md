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

## Bounds and correction

Inputs must use built-in types, excluding booleans for integers and excluding
subclasses. Limits are inclusive:

| Boundary | Limit |
| --- | --- |
| Unique capture Refs in a built-in list | 0–16 |
| Nonempty strict-Unicode query | 1024 UTF-8 bytes |
| Context on each side | 0–256 code points |
| Match limit (`max_matches`) | 1–64; actual count may be zero |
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
The leaf checks that complete Observation as it searches, before Runtime can
return or retain a successful output. A direct helper result can therefore fit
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
