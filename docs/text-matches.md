# Literal text match offsets

Use `plaina.text_matches.find_matches(value, needle, *, max_matches=64)` to
inspect exact positions in supplied Text. It returns every nonoverlapping
literal match, from left to right, as a detached list of records containing
exactly `start` and `end`. Offsets are half-open Unicode code-point positions:

```python
from plaina.text_matches import find_matches

assert find_matches("aaaaa", "aa") == [{"start": 0, "end": 2}, {"start": 2, "end": 4}]
assert find_matches("A🧭 beta\r\nbeta", "beta") == [
    {"start": 3, "end": 7}, {"start": 9, "end": 13}]
assert find_matches("", "x") == []
```

Both operands must be built-in strings containing strict Unicode scalar values;
`needle` must be nonempty. The count must be a built-in integer from 1 through
1,024, excluding booleans and subclasses. Matching is case-sensitive with no
regex, normalization, trimming or overlap mode. Combining characters, astral
characters, NUL and actual CR/LF are preserved literally. Positions count code
points, not bytes or graphemes. An empty input or absent match still validates
the entire request.

This operation transforms supplied text into offsets. It does not read Files,
references or retained captures, search an index, return excerpts/provenance
records or calculate a digest. Passage search over explicitly selected captures
is a separate operation.

## Traverse frequent matches in explicit pages

Use `find_match_page(value, needle, *, offset=0, limit=64)` when the supplied Text
has more matches than you want in one result. It returns exactly `matches`,
`offset` and `next_offset`. The offset counts nonoverlapping matches from the
start of this Text, while each range still uses half-open code-point positions:

```python
from plaina.text_matches import find_match_page

assert find_match_page("aaaaa", "aa", limit=1) == {
    "matches": [{"start": 0, "end": 2}], "offset": 0, "next_offset": 1}
assert find_match_page("aaaaa", "aa", offset=1, limit=1) == {
    "matches": [{"start": 2, "end": 4}], "offset": 1, "next_offset": None}
assert find_match_page("aaaaa", "aa", offset=2, limit=1) == {
    "matches": [], "offset": 2, "next_offset": None}

text = "x" * 1025
first = find_match_page(text, "x", limit=1024)
assert len(first["matches"]) == 1024 and first["next_offset"] == 1024
assert find_match_page(text, "x", offset=first["next_offset"], limit=1024) == {
    "matches": [{"start": 1024, "end": 1025}], "offset": 1024, "next_offset": None}
```

`offset` must be a built-in integer from 0 through 65,536; `limit` must be a
built-in integer from 1 through 1,024. Booleans and subclasses are rejected.
Both Text operands follow the same strict Unicode and literal matching rules
as `find_matches`. All operands and selectors are validated even for an empty
Text or an offset beyond the final match. The complete combined request
`{"input":value,"needle":needle,"offset":offset,"limit":limit}` is validated
and detached through public serialization with
`Limits(max_bytes=65536, max_depth=16, max_values=16384)` before searching.
The complete tagged page `{"kind":"json","value":page}` is validated and
detached with the same limits. Runtime's cumulative limits still apply.

Paging skips earlier matches without retaining their ranges and stops after
one lookahead match establishes `next_offset`. It never collects all later
matches. Following `next_offset` is an explicit caller action. A null value
means this search has no later matches; an offset beyond the end gives an empty
page and null continuation. An input edit defines a fresh search: an offset is
an ordinal in the current Text, not a durable snapshot cursor.

This differs from `find_matches`, which continues to refuse the entire result
when actual matches exceed `max_matches`. Both functions operate on supplied
Text, independently of captured-passage search over selected File captures.
Paging uses the same fixed, payload-free `invalid_command`, `invalid_utf8` and
`size_limit` errors described below, with no partial page on refusal.

`match_page_definition(code)` declares detached retained Code with entrypoint
`execute_page`. It performs no source reads, registration or execution. The
ordinary pure leaf has empty object state, no defaults, `effects: []`, required
single Text inputs `input` and `needle`, required single generic tagged-JSON
inputs `offset` and `limit`, a generic tagged-JSON output `value`, and one null
`run` action. Python helper defaults do not supply missing node inputs.
`execute_page(context, inputs)` consumes resolved Observations; Runtime owns
their provenance and retention. Selector envelopes are generic JSON, so a
well-tagged but semantically invalid selector can produce a retained failed Run.

Compose Text outputs into the page's `input` and `needle`, and give the page
settings `{"offset":{"kind":"json","value":1},"limit":{"kind":"json","value":1}}`.
For the Text `"A\U0001f9ed beta\r\nbeta"` and needle `"beta"`, the page is
`{"matches":[{"start":9,"end":13}],"offset":1,"next_offset":null}`.
Connect page `value` to existing Select with path
`{"kind":"json","value":["matches",0,"start"]}`, then Select to Encode JSON:
the previews are tagged integer `9` and tagged text `"9"`.
Use Select path `["next_offset"]` to inspect continuation; explicitly choose
the next offset and Run again to retain another page.

Retain the actual installed source and publish this factory through
`definition.put` as described for Matches below. Preview, wiring and Text edits
create zero executions. Submit `execution.submit` to the page's `run` action
using a fresh command ID to retain its exact page, consumed Text observations,
source/code identity and topology. Inspect execution status before claiming
success. Missing inputs and wrong envelope tags fail before admission; semantic
selector errors, an empty needle or an oversized combined request can fail after
admission with null outputs. Correct the producer or selector and use a fresh
command ID. Original success/failure evidence survives edits and reopen; exact
accepted command replay evaluates no leaves and preserves its original result.

## Bounds and failures

Before searching, the operation validates both raw texts and the complete compact
strict-JSON request `{"input":value,"needle":needle,"max_matches":max_matches}`
using public `Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Each raw
text and the combined request must fit 65,536 UTF-8 bytes, including request
keys, punctuation and JSON escaping. The complete tagged output
`{"kind":"json","value":[{"start":3,"end":7},{"start":9,"end":13}]}`
is checked against those same limits. Runtime's existing observation and
cumulative execution bounds also apply independently and remain unchanged.

Exactly `max_matches` matches succeeds. Finding one more fails with no prefix
result; searching stops at that excess match instead of accumulating the rest.
The count and request limits restrict offsets to five digits and output to at
most 28,697 bytes, below the complete-output budget.

`ApiError` codes are `invalid_command` for malformed operands, an empty needle
or an invalid count; `invalid_utf8` for invalid Unicode; and `size_limit` for
resource excess. Error messages are fixed and contain no supplied payload.
Refusals do not mutate inputs, previous results or declarations.

## Compose Text → Matches → Select → Encode JSON

`matches_definition(code)` returns an ordinary pure leaf with empty state,
`effects: []` and no defaults. It detaches Code and selects `execute_matches`.
The three value inputs are required, single inputs. The Python helper's default
count does not create a node default.

| Port | Direction | Exact envelope |
| --- | --- | --- |
| `input` | Input | `{"kind":"text","value":"A🧭 beta\r\nbeta"}` |
| `needle` | Input | `{"kind":"text","value":"beta"}` |
| `max_matches` | Input | `{"kind":"json","value":64}` |
| `value` | Output | `{"kind":"json","value":[{"start":3,"end":7},{"start":9,"end":13}]}` |
| `run` | Input action | One null occurrence |

Envelopes contain exactly `kind` and `value`. Text input schemas match ordinary
Text outputs; the count payload schema is integer, minimum 1, maximum 1024.
The output has the same generic tagged-JSON schema as existing Select and
Encode JSON. `execute_matches(context, inputs)` consumes resolved Observations,
each with its tagged envelope under `value`. Runtime owns source retention and
provenance. Supply values through bindings, tagged instance settings or submitted
inputs under the existing Runtime precedence rules.

Use an installed wheel. Retain the actual installed `plaina.text_matches` module
through `file.reference` and `source.capture`, read the capture and independently
compare its bytes with the candidate source. Code contains that capture in
`source`, its byte digest in `sha256`, and the non-null wheel identity from
`runtime.describe()["artifact_sha256"]` in `artifact_sha256`. Publish
`matches_definition(code)` through `definition.put`. Wrong digests or artifact
identities are refused. Retain unchanged installed `plaina.text` and
`plaina.node_library` sources the same way for the existing consumers.

Place an editable Text with state `{"text":"A🧭 beta\r\nbeta"}` (the escapes
represent actual CRLF), a second Text with `{"text":"beta"}`, and Matches with
setting `{"max_matches":{"kind":"json","value":64}}`. Bind the Text outputs
to Matches `input` and `needle`. Bind Matches `value` to an existing
`node_definition(code, "select")` input; give Select setting
`{"path":{"kind":"json","value":[1,"start"]}}`. Bind Select `value` to an
existing `node_definition(code, "encode_json")` input. Previews show the full
range list, tagged integer `9`, then tagged text `"9"`.

Construction, publication, placement, wiring, producer edits and previews create
no occurrences or downstream effects. A value connection to an explicit sink
does not activate it. A separate authorized sink run can write the composed
text; a Matches run alone does not write it.

## Retain, read, reopen and correct

To retain one Matches result, send `execution.submit` with a fresh command ID:

```python
receipt = runtime.invoke({
    "id": "matches-first", "op": "execution.submit", "args": {
        "target": {"node": matches_node, "port": "run"},
        "expected_definition": runtime.inspect(matches_node)["body"]["definition"]["revision"],
        "inputs": {}, "parent": None}})
result = runtime.read({"kind": "execution_output",
                       "execution": receipt["refs"]["execution"], "port": "value"})
```

Inspect the execution's status and outputs: an accepted receipt alone is not
transformation success. The succeeded occurrence retains the exact tagged list,
ordered consumed observations, producer state/definition/source revisions and
captured code identity. Consumed text captures and retained code captures remain
distinct. It creates only its own occurrence.

Revise an upstream Text through `state.compare_set`, supplying its current
`state_revision` as `expected_revision` and `{"text":"beta beta"}` as `value`.
A fresh preview and a fresh explicit command produce ranges `[0,4)` and `[5,9)`.
The first output and its original input/code evidence remain exact after closing
and reopening the workspace. Saved-output reads and original command replay
perform no transformation evaluation, new occurrence or sink effect. Reusing a
command ID with different arguments remains `command_conflict`.

Missing inputs and wrong tags are refused before admission. A well-typed empty
needle, excess actual matches, or excess combined request can reach the leaf
and fail: preview reports the error without persisting; explicit submission
retains an accepted, failed occurrence with `outputs: null`. Reading its output
reports `execution_unsuccessful`. Do not weaken input schemas to create failures.
Correct the producing Text with revision-checked `state.compare_set` and submit
a fresh command ID. The corrected success and original failure remain available
after reopen; replaying the failed command preserves the original failure.

See [Runtime](runtime.md), [Files](files.md) and [serialization](serialization.md).
`tests/test_text_matches.py` requires an isolated installed wheel on `PYTHONPATH`;
it tests real FileStore publication, SQLite rows, file effects and close/reopen,
and builds an additional wheel in a task-owned temporary directory to compare
installed bytes independently.
`tests/test_text_match_pages.py` uses the same installed-wheel requirement and
exercises page traversal, real retained inputs, edits, failures and reopen.
