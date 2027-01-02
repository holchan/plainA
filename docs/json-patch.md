# Apply a supplied JSON Patch

`plaina.json_patch.apply_patch(document, operations)` applies an ordered RFC 6902
edit document and returns the complete detached JSON result. It consumes supplied
data only: it does not fetch references, save documents, execute graph commands or
publish a request. Both operands remain unchanged, including on failure.

```python
from plaina.json_patch import apply_patch

document = {"a": [1, 2], "v": 1}
operations = [
    {"op": "test", "path": "/v", "value": 1},
    {"op": "add", "path": "/a/1", "value": 9},
    {"op": "copy", "from": "/a/0", "path": "/b"},
    {"op": "move", "from": "/a/2", "path": "/a/0"},
    {"op": "replace", "path": "/v", "value": 2},
    {"op": "remove", "path": "/b"},
]
assert apply_patch(document, operations) == {"a": [2, 1, 9], "v": 2}
assert document == {"a": [1, 2], "v": 1}
```

## Pointers and ordered edits

`path` and `from` are RFC 6901 JSON Pointer strings. Empty string selects the
root; `/` selects an empty object key. Each slash separates a segment. Decode
`~1` as `/` and `~0` as `~`, once: `/a~1b/~01` selects key `a/b`, then key `~1`.
Malformed escapes, non-string pointers and nonempty pointers without a leading
slash are refused. URI fragments and percent encoding are not interpreted.
Dots, Unicode, `$ref` and `__proto__` are literal data, with no dereferencing or
Unicode normalization.

Object segments select exact keys. Array segments are ASCII decimal indices,
without leading zeros except `0`. Insertion permits indices from zero through
array length. `-` appends only at the final destination segment of add semantics
(`add`, `copy`, `move`); it cannot read an array member or traverse an intermediate
array. Object keys named `-` or `01` remain ordinary keys.

| Operation | Behavior |
| --- | --- |
| `add` | Insert an array member or create/replace an object member; requires `value`. |
| `remove` | Delete an existing member, shifting later array members left. |
| `replace` | Replace an existing target; requires `value`. |
| `copy` | Read existing `from`, detach its subtree, then add at `path`. |
| `move` | Read and remove existing `from`, then resolve and add at `path` against the remaining document. |
| `test` | Require an existing target equal to `value`; produce no edit. |

All parents must already exist; no containers are inferred. Moving a value into
its proper descendant is refused. Moving an existing value to itself is a no-op.
Root add, replace, test and copy are supported. Moving a non-root value to the
root is supported, as is moving the root to itself. **Root removal is explicitly
refused with `invalid_selection`**: this bounded API must return a JSON document,
and absence of a document is not JSON null. Moving the root into a proper
descendant is also refused.

Tests use RFC equality: objects ignore key order; arrays preserve order; numbers
use mathematical equality (`1` equals `1.0`, and signed zeros compare equal).
Booleans remain distinct from numbers, including inside containers. No strict
typed-distinct comparator is used. Extra operation members have no semantic
effect, but every value in them is validated. An empty operation array returns a
detached unchanged document. No failure returns a partial revised document.

## Complete validation and bounds

Before any edit, the complete combined request
`{"document": document, "operations": operations}` is validated and detached with
public `Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Unused document
fields, discarded values, ignored operation members and later operation values
are checked in full. Every operation's required fields and pointers are parsed
before transformation. At most 128 operations and 32 decoded segments per pointer
are admitted. Each intermediate and final complete tagged result
`{"kind":"json","value": result}` must fit those same limits, bounding copy
growth even if a later operation would remove the excess. Envelope containers,
keys and values count toward the inclusive budgets.

Only built-in JSON types are accepted. Subclasses, cycles, nonfinite numbers,
unsupported objects and invalid Unicode are refused without coercion, truncation
or partial output. CRLF, NUL and supplementary characters are preserved.

| Code | Meaning |
| --- | --- |
| `invalid_command` | Malformed operands, operation fields or pointer syntax. |
| `invalid_selection` | Failed test, absent target/parent, invalid array selection, forbidden move or root removal. |
| `invalid_utf8` | Invalid Unicode. |
| `size_limit` | Byte, nesting, value, number conversion, operation or segment limit exceeded. |

Errors have fixed payload-free messages and empty `refs`/`evidence`. Runtime's
existing admission, Observation, cumulative evaluation and execution budgets
apply independently and remain unchanged. Runtime may reject missing ports or
wrong tags before leaf admission. An admitted transformation failure records a
failed occurrence with `outputs: null`; an accepted submission receipt alone
does not mean the patch succeeded.

## Ordinary node and retained workflow

`patch_definition(code)` builds a detached pure Python leaf with `effects: []`,
empty defaults and empty object state. Its public Code record selects
`execute_patch`; construction does not register, read or evaluate anything.
Capture the actual installed `plaina.json_patch` module with `file.reference`
and `source.capture`, then publish the declaration with `definition.put`.
The Code record carries the capture reference, source SHA-256, installed artifact
SHA-256 and entrypoint, as described in [Runtime](runtime.md).

All ports have cardinality `one`:

| Port | Direction/mode | Envelope |
| --- | --- | --- |
| `input` | required in/value | `{"kind":"json","value": document}` |
| `operations` | required in/value | `{"kind":"json","value": operations}` |
| `run` | in/action | Null schema; explicit occurrence action. |
| `value` | out/value | `{"kind":"json","value": complete_result}` |

Generic JSON schemas match the existing node-library schemas verbatim; the
operations port is generic JSON, with protocol validation inside the leaf.
`execute_patch(context, inputs)` consumes Runtime Observations
(`inputs["input"]["value"]` and `inputs["operations"]["value"]` hold the tagged
values) and returns `{"value":{"kind":"json","value": complete_result}}`.
Runtime alone owns source/code/topology/input provenance and occurrence retention.

Compose editable Text -> Decode JSON -> Patch -> Encode JSON, and connect a
second Text -> Decode JSON to Patch's `operations` port. Use
`text_definition(code)` for Text and `node_definition(code, "decode_json")` /
`node_definition(code, "encode_json")` for the existing serialization leaves.
These nodes use the existing tagged Text schema without conversion hooks.

Placement, wiring, edits and repeated preview create no occurrences and cannot
activate an effectful producer or connected sink. Submit Patch's `run` through
`execution.submit` to retain the complete result, consumed Observations and
captured source, definition and topology revisions. Inspect the occurrence's
status and error. A connected publisher still needs its own deliberate run.

For recovery, try this operations Text on the example input.

```json
[{"op":"add","path":"/a/1","value":9},{"op":"test","path":"/v","value":2}]
```

The guard fails because `/v` is still `1`. The occurrence retains both inputs
but produces no output, even for the earlier insertion. Replace the operations
Text with the six edits in the first example using revision-checked
`state.compare_set`. Preview now shows `{"a":[2,1,9],"v":2}`. Replaying the
original command still returns the failed run's receipt without evaluating the
corrected Text. Changing the arguments under that ID gives `command_conflict`.

Submit with a **fresh command ID** to retain the corrected result. Later edits
affect fresh runs only. Close/reopen preserves successful outputs, admitted
failures and their consumed revisions. Read `execution_output` for saved output
without reevaluation. Reading the failed occurrence's output gives
`execution_unsuccessful`.

The focused tests compare installed candidate module bytes to the checkout,
publish actual installed sources through FileStore/Runtime commands, run the
editable workflow and reopen its temporary workspace. They check that the
SQLite reader used to inspect retained execution limits closes after each read.
Build the wheel and install it into a separate scratch target as described in
[development](development.md). Set `PYTHONPATH` to that target so Runtime can
identify the installed artifact. From the checkout, use the development Python
interpreter to run the focused tests.

```powershell
python -m pytest tests/test_json_patch.py -q -p no:cacheprovider
```

Keep the shared dependency cache unchanged. No live-provider conformance is claimed.
