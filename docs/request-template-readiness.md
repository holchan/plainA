# Check a request before sending it

Use `plaina.text.template_readiness_definition(code)` beside Template to see
which fields a captured manifest still needs. Supply the same retained
`plaina.text` Code record as for `text_definition(code, "template")`. Publish
and place both definitions through the ordinary [Runtime](runtime.md) commands.
The check is a stateless pure leaf, not an operation trigger.

## Wire the same inputs to both nodes

1. Capture `manifest.json` with `source.capture`. Feed that capture to
   `capture_definition(code, "text")`, then connect its Text `value` to Decode
   JSON `input`. Connect the decoded `value` to the
   [json_to_string_map adapter](value-adapters.md) `input`.
2. Connect the adapter's `value` to **both** `values` inputs. Connect one
   editable Text node's `value` to **both** `pattern` inputs.
3. Connect Template's `value` to the external operation's Text input, for
   example `in.text`. Do not connect an action to the check to send the request.

For `Build $title for ${owner}: $ticket / $owner $$` and `{"title":"Q3"}`,
preview `missing` with one [host](host.md) `POST /api/evaluate` using
`{"port":{"node":check_ref,"port":"missing"},"frame":null}` (replace
`check_ref` with the placed node's Ref). The Observation's `value` is
`{"kind":"json","value":["owner","ticket"]}`. A separate preview of `ready`
returns `{"kind":"json","value":false}`. `missing` has a generic JSON port;
`ready` has a Boolean payload schema. Neither preview creates an execution.

## Keep the check, then correct the request

Explicitly submit the check's `run` action to retain both outputs, the manifest
capture and the pattern state revision. Keep its execution Ref. Editing the
file alone does not replace the capture. Capture the corrected content
`{"title":"Q3","owner":"Ada","ticket":"R7"}` and change the capture reader's
`capture` setting to the new Ref. The previews now show `[]` and `true`.

**Ready means only that all names are present.** It neither authorizes nor
freezes a request. A separately authorized, explicit run of the operation
reads the current wires and receives `Build Q3 for Ada: R7 / Ada $` if the
inputs are unchanged. After reopening, use `execution_output` on `/api/read`
with the check's execution Ref and `missing`, then the operation's execution
Ref and `evidence`. Compare their `sources` rather than rerunning either node.

Names are case-sensitive ASCII identifiers. `$name` and `${name}` count once
in first-reference order; `$$` escapes a dollar. Empty strings count as present
and replacement strings are never scanned. A malformed placeholder or invalid
map (even an unused invalid key or non-string value) prevents a report. Fix the
pattern or recapture valid data and preview again. Template still refuses to
render with missing names.
