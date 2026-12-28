# Compose equal-length JSON arrays positionally

`plaina.json_zip` pairs two supplied JSON arrays by index. It is a pure,
stateless leaf: the first member of each input becomes the first two-element
output array, and so on.

```python
from plaina.json_zip import zip_values

assert zip_values([{"id": "a"}, {"id": "b"}], [10, 20]) == [
    [{"id": "a"}, 10], [{"id": "b"}, 20]
]
assert zip_values([], []) == []
```

Both operands must be built-in lists of JSON values and must have the same
length. A mismatch is an `invalid_selection` error. The operation never pads,
truncates, reorders, deduplicates or creates a cartesian product. Null,
booleans, integers, floats (including signed zero), duplicate records and
reference-shaped JSON remain ordinary opaque values.

The complete combined input and complete result are validated and detached
with the existing 65536-byte, 16-level and 16384-value serialization budgets.
All nested members count, including members that do not affect the positional
pairing. Unsupported types, subclasses, nonfinite numbers, invalid Unicode,
cycles and budget excesses are explicit errors. Inputs and output therefore
share no mutable containers.

## Runtime composition

Publish the module's UTF-8 source with `file.create`, retain it with
`source.capture`, and put the resulting Code record (capture, SHA256 and the
installed host artifact digest) into `zip_definition(code)`. The declaration
has generic tagged JSON `left` and `right` value inputs, a generic tagged JSON
`value` output, and the standard null `run` action. Declaration construction
does not publish, register, read or execute anything.

The source capture and SHA256 preserve the exact UTF-8 bytes, including LF or
CRLF line endings; code identity must not use newline-normalized text.

An editable workflow can use two Text producers, one Decode JSON node per
producer, this Zip node, and Encode JSON for the output. Connect each decoded
value to `left` or `right`, and connect Zip's `value` to Encode JSON's input.
For example, the documents `["a","b"]` and `[1,2]` produce the exact text
`[["a",1],["b",2]]`. Value-only consumers remain inactive until their own
explicit action.

`execution.submit` to Zip's `run` records the current definition revision and
the consumed observations. A malformed tag or missing input is refused before
admission. Equal-length typed arrays can be admitted and then fail with
retained `invalid_selection` or `size_limit` evidence when the lengths or
transformation result violate the leaf contract. Correct the producer through
`state.compare_set`, submit a fresh command, and the earlier occurrence stays
readable. Closing and reopening the workspace preserves the first command,
its consumed inputs and its output or failure; replaying that command reads
the retained receipt without evaluating the graph again.

The module has no implicit effects and does not dereference values that happen
to resemble plainA references.

## Name a saved result using a captured manifest

Use `named_pairs_definition(code)` instead of `zip_definition(code)` when
the first array contains field names. It uses the same retained module and
artifact pins. Its `names` and `values` inputs and `value` output carry
generic tagged JSON. Unlike positional Zip, it emits ordered entry records:

```python
from plaina.json_zip import named_pairs
from plaina.json_entries import object_from_entries

entries = named_pairs(["total", "job", "checks"], [12, "J7", ["sum"]])
assert entries[0] == {"key": "total", "value": 12}
assert object_from_entries(entries) == {"total": 12, "job": "J7", "checks": ["sum"]}
```

1. Capture the UTF-8 manifest `["total","job","checks"]` with `source.capture`.
   Set the Capture Text node's `capture` input to the tagged capture reference.
   Wire its `value` through Decode JSON to Named Pairs `names`.
2. Set `saved_output_definition(code, "json")`'s `request` to tagged JSON
   containing the original `execution` reference and `port` (for example,
   `out.vector`). Wire its `value` to Named Pairs `values`.
3. Connect Named Pairs `value` to the `input` of From Entries
   (`entries_definition(code, "from_entries")`), then its `value` to the
   next operation's generic JSON input, for example `in.report`. Use each
   node's own module capture when constructing its definition.
4. Preview From Entries `value` with `/api/evaluate`. This reads the saved
   result without running either provider. To retain the mapping and object,
   explicitly run Named Pairs and From Entries. Run the downstream operation
   separately when ready. Current wires are evaluated again at submission;
   a preview is not a frozen request.

Both complete arrays must fit the Zip budgets. Names are literal, distinct
strings (no trimming, case folding or path lookup). A duplicate or non-string
name gives `invalid_command`, unequal lengths give `invalid_selection`, and
more than 1024 entries or an oversized tagged result gives `size_limit`.
No partial mapping reaches the next operation. After a rejected request,
correct the manifest, capture it again and select the new capture before
submitting a fresh command. Previously retained executions still expose the
original inputs, Sources, definition revisions and outputs after reopening.
