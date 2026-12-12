# Prepare ordered JSON pairs

`plaina.json_product.product_values(left, right)` prepares a finite parameter
matrix from two independently supplied built-in JSON arrays. It returns pairs
in left-major order, preserving duplicates and every JSON type:

```python
product_values(["A", "B"], [1, 2])
# [["A", 1], ["A", 2], ["B", 1], ["B", 2]]
```

Each side accepts at most 1024 members. The pair count must also be at most
1024: 32×32 succeeds for small members; 33×32 fails before allocating pairs.
Either empty side returns `[]`, after validating both complete inputs. A bad
later member on the other side still fails. Matrices are never truncated.

The complete combined request `{"left": left, "right": right}` and complete
tagged result `{"kind": "json", "value": pairs}` each use the public serialization
limits of 65536 UTF-8 bytes, 16 container levels and 16384 value occurrences.
Repeated nested members count on every occurrence in the expanded output, so a
request can fit while its result fails. Every output member is independently
detached, including repeated members within or across pairs. No caller data is
mutated. Cycles, subclasses, non-finite numbers, invalid Unicode, unsupported
types and non-string object keys are rejected throughout both inputs.

Errors are payload-free `ApiError` records with the fixed message
`JSON array product rejected the request`: `invalid_command` for invalid types
or values, `invalid_utf8` for invalid Unicode, and `size_limit` for count or
serialization limits. Runtime retains its own admission and execution budgets.

## Compose and retain a matrix

`product_definition(code)` declares an ordinary pure Python leaf with no effects,
empty object state and no defaults. `left` and `right` are required single generic
tagged JSON value inputs; `value` is a single generic tagged JSON output. `run`
is a single null action. `execute_product` implements the Runtime Observation ABI.
The declaration and its Code record are detached from caller objects.

Publish the installed `json_product.py` bytes through ordinary FileStore
`file.create` and `source.capture`, then pass the capture reference, source digest
and installed artifact hash in the Code record to `product_definition`. Publish
it with `definition.put` and place/connect instances using `graph.edit`. Use the
existing Text and `node_library` Decode JSON, Select and Encode JSON definitions:

```text
Text ["A","B"] -> Decode JSON -> Product.left
Text [1,2]     -> Decode JSON -> Product.right
                                Product.value -> Select [2] -> Encode JSON
```

Set Select's `path` setting to `{"kind":"json","value":[2]}`. Preview of
Encode JSON returns the literal text `["B",1]`; Product's preview returns the
whole matrix shown above. Construction, state editing, wiring and preview create
zero executions. Submit `execution.submit` explicitly to Product's `run` port
with the expected definition revision, a fresh command ID, empty inputs (the
wires supply them) and `parent: null`. That one occurrence retains the entire
matrix, exact consumed inputs, upstream state/definition revisions and captured
code. Preparing pairs does not execute one operation per pair; choosing an
operation to run is a separate action.

Change the second Text to `[3]` using `state.compare_set`. Later preview and a
fresh explicit submission produce `[["A",3],["B",3]]`. The original occurrence
and matrix remain unchanged after closing and reopening the workspace. Replaying
the original accepted command returns its original receipt without reevaluation.

Wrong tags or missing required inputs are refused before admission, creating no
occurrence. A well-tagged JSON object supplied instead of an array, an excessive
pair count, or an oversized expanded output creates a retained failed occurrence
with no output. Correct the supplied data and submit a fresh command ID; keep the
earlier failure as evidence. Retrying its original ID returns that saved receipt.

`tests/test_json_product.py` exercises these graphs and recovery paths through
real captured module bytes and persistent workspaces. Build the candidate wheel
from an owned source copy, install it only into an isolated target, and run the
focused suite with that target on `PYTHONPATH`:

```powershell
$env:PYTHONPATH = '<isolated-installed-target>'
python -m pytest tests/test_json_product.py -q
```

The suite checks the installed wheel's actual SHA-256 identity, archive bytes and
matching candidate module bytes. Source-only imports do not satisfy this check.
