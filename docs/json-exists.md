# Check whether a literal JSON path exists

`plaina.json_exists.path_exists(value, path)` answers whether the complete path
is present in one JSON value. It returns a built-in boolean. A present null,
false, zero, empty string, empty array or empty object all count as present;
absence is false and never becomes null.

Path strings address exact object keys. Nonnegative integers address array
indices. For example, `['records', 0, 'a.b/c']` traverses those three literal
segments; dots and slashes have no special meaning. Empty keys, `__proto__`,
and Unicode keys are ordinary names. An empty path returns true because the
root value is present. A missing key, out-of-range index or wrong container at
any step returns false.

```python
from plaina.json_exists import path_exists

document = {"records": [{"a.b/c": None}], "enabled": False}
assert path_exists(document, ["records", 0, "a.b/c"]) is True
assert path_exists(document, ["enabled"]) is True
assert path_exists(document, ["records", 1]) is False
```

`value` must be a complete built-in JSON value and `path` a built-in list of at
most 32 built-in strings or nonnegative built-in integers. Booleans are not
indices. The complete combined request is validated before traversal, even when
an earlier path segment is absent. Subclasses, cycles, nonfinite numbers,
unsupported values, invalid Unicode and resource excess are refused with a
payload-free `ApiError`. Validation uses limits of 65536 UTF-8 bytes, 16
container levels and 16384 value occurrences including the request wrapper and
path. Unsupported path segments use `invalid_command`, Unicode uses
`invalid_utf8`, and resource excess uses `size_limit`.

## Use the pure node

Capture the actual `plaina.json_exists` source with the workspace's source
store and pass its source reference, SHA256 and installed artifact identity to
`existence_definition(code)`. The declaration is detached and names
`execute_exists`; Runtime continues to validate retained source and revisions.
It declares required generic tagged JSON `input` and `path` values, an empty
pure state, no effects and a tagged JSON boolean `value` output. Its action
input is `run`. Constructing a declaration does not publish or execute it.

Connect editable Text to `decode_json`, the decoded value to Exists, and the
Exists result to `encode_json`. Path is an ordinary tagged JSON value, for
example `{"kind":"json","value":["records",0,"a.b/c"]}`. The result of
encoding is JSON text, `true` or `false`; that text can feed the Runtime's
existing string equality gate. The gate observes the boolean through this
encoding while the Exists output remains a tagged JSON boolean.

Evaluating the composition is a pure preview and creates no execution. Submit
explicitly to the Exists node's `run` action to retain the exact consumed input
observations and output. Accepted command replay and output reads return the
persisted occurrence without reevaluating the node; later Text state or
definition revisions affect fresh commands only.
