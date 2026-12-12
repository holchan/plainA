# Compose nested request defaults

`plaina.json_deep_overlay` combines supplied defaults with dynamic overrides.
When a literal key has an object value in both operands, their members combine
recursively. Every other override replaces the complete value. Arrays replace
whole, including an empty array. Null is an ordinary value and never deletes.
An empty object override preserves the corresponding existing object.

```python
from plaina.json_deep_overlay import overlay_nested

base = {"transport": {"timeout": 30, "retries": 2}, "tags": ["a"], "keep": True}
overrides = {"transport": {"timeout": 5}, "tags": [], "new": None}
assert overlay_nested(base, overrides) == {
    "transport": {"timeout": 5, "retries": 2}, "tags": [], "keep": True, "new": None}
```

Both operands must be built-in JSON objects. Empty, `a/b`, dotted, `__proto__`
and Unicode keys remain literal strings. Reference-shaped objects remain data;
the operation never reads their targets. Scalar/object changes replace exactly.
Inputs and returned results remain independent under nested mutation.

This operation is distinct from [shallow overlay](json-overlay.md), which
replaces the complete shared top-level value, and
[literal path editing](json-update.md), which replaces one existing location.
The existing operations retain their behavior.

## Ports and retained Python ABI

`deep_overlay_definition(code)` returns a detached ordinary Python declaration
selecting `execute_overlay`. It reads, registers and executes nothing. Publish
the actual installed module bytes through `file.create` and `source.capture`,
then supply that Code record to `definition.put`, as shown in the
[installed overlay example](json-overlay.md#editable-installed-package-example).
For this operation, capture `json_deep_overlay` and construct its declaration
with `json_deep_overlay.deep_overlay_definition(code)`. The shallow example's
expected results belong to its own replacement semantics.

Required single value inputs `base` and `overrides` and the single value output
`value` use the existing generic tagged JSON schema
`{"kind":"json","value":payload}`. Object shape is checked at consumption.
The single action input `run` has a null schema. Defaults and initial state are
empty objects; state permits no additional properties. Behavior is pure with
`effects: []`.

`execute_overlay(context, inputs)` consumes ordinary Observations, for example
`inputs['base'] = {"value":{"kind":"json","value":base},"sources":[...]}`,
and returns `{"value":{"kind":"json","value":result}}`. Runtime owns
provenance, revisions, occurrences and command receipts.

For a nested request workflow, connect editable Text producers through existing
Decode JSON nodes to `base` and `overrides`. Connect Deep overlay to existing
Select with `path={"kind":"json","value":["transport","retries"]}`, then
connect Select to Encode JSON. With the example operands, the encoded preview
is the literal text `2`.

Construction, wiring, editing and preview create no occurrences. Deliberately
Run Deep overlay to retain its complete consumed operands, state/definition/code
revisions and original output. Correcting a producer changes subsequent preview
and fresh command IDs; the original occurrence remains readable across reopen.
Replaying its command ID returns the original receipt without reevaluation.

## Validation and recovery

The complete `{"base":base,"overrides":overrides}` request is validated and
detached before transformation, including values that will be overwritten. The
complete tagged output is validated and detached again. Both use public
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Wrappers, keys,
UTF-8 bytes, container levels and value occurrences count. Every object anywhere
in either input or the result has at most 1024 members, including objects inside
arrays and nested objects formed by combining individually valid operands.
Runtime observation, command and retained-byte budgets remain unchanged.

Cycles, subclasses, unsupported types, nonfinite numbers, invalid Unicode and
budget excesses fail with no prefix, truncated or default output. Errors have
fixed payload-free messages and categories: `invalid_command` for malformed
operands, `invalid_utf8` for invalid Unicode, and `size_limit` for member, byte,
depth, value or integer-conversion excesses.

Missing inputs or wrong tags fail admission. A well-tagged request with invalid
object shape or excessive combined size can be admitted and then fail the
transformation: its retained output is null and its complete consumed inputs
remain evidence. Correct the producer and Run with a fresh command ID. Reusing
the old ID returns the old receipt. Source digest or installed artifact mismatch
is refused at definition publication; capture the intended installed code and
use its actual source digest and artifact identity.

## Focused installed-candidate verification

Build the candidate wheel in scratch, install it with `pip install --target`
into a dedicated temporary target, and select that target with `PYTHONPATH`.
Never install into a shared dependency cache. From the checkout run:

```powershell
python -m pytest tests/test_json_deep_overlay.py tests/test_json_overlay.py -q -p no:cacheprovider
```

The tests compare installed candidate bytes, publish real FileStore captures and
exercise public Runtime persistence, correction, reopen and replay boundaries.
