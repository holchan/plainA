# Exact common factors and repeat intervals

Use `plaina.integer_common.gcd_values(values)` to find a common integer factor,
or `lcm_values(values)` to find a repeat interval. Supply one built-in list of
signed built-in integers. Results are nonnegative exact integers, with no float
conversion, coercion or rounding.

| Values | GCD | LCM |
| --- | --- | --- |
| `[84,-30,18]` | `6` | `1260` |
| `[]` | `0` | `1` |
| `[-7]` | `7` | `7` |
| `[0,6]` | `6` | `0` |

The list may contain at most 1024 integers. Each absolute magnitude and every
intermediate LCM must fit in 256 bits (at most `2**256 - 1`). LCM divides by the
common factor before multiplying and checks the bound before constructing the
product. The fold follows list order: an overflowing intermediate is refused even
if a later zero would make the final mathematical LCM zero. All operands are
validated first, including those after zero. `[0,6,true]` decoded from JSON fails;
it never silently returns zero.

## Compose and retain a calculation

`common_definition(code, operation)` accepts exactly `"gcd"` or `"lcm"`. It
returns a detached ordinary Python definition with pure execution, `effects=[]`,
empty object state, no defaults, one required single `values` input, one single
`value` output and one null `run` action. The input uses the public generic
tagged JSON schema; the output uses the existing Math tagged-number schema.
No registry changes or custom Runtime hooks are required.

The installed-wheel test executes this composition through public commands:

1. Publish the actual installed `integer_common.py`, `text.py`, `node_library.py`
   and `math_nodes.py` bytes using `file.create` and `source.capture`. Supply the
   capture reference, source SHA256 and non-null installed host artifact SHA256
   in each Code record. The common definition selects `execute_gcd` or
   `execute_lcm` without changing the caller's Code record.
2. Place Text containing `[84,-30,18]` and wire its output to Decode JSON's
   `input`. Wire Decode JSON's output to both common nodes' `values` inputs.
3. Wire each common node's `value` output to Math equal's `left` input. Set the
   corresponding `right` input to `{"kind":"json","value":6}` or
   `{"kind":"json","value":1260}`. Both comparisons return tagged `true`.
4. Submit the chosen node's `run` using `execution.submit`, a fresh command ID,
   its expected definition revision, `inputs={}` and `parent=null`. Inspect the
   execution status and read `execution_output` for port `value`.

For example, GCD's retained output value is `{"kind":"json","value":6}`.
The execution also retains the consumed `[84,-30,18]` Observation, ordered Text
state/definition and Decode JSON definition sources, its own definition revision,
and a closure pinning the captured source and installed artifact. Deliberately
running Text, Decode JSON, GCD, LCM or a comparison retains each leaf separately.

Definition construction, placement, wiring, producer edits and repeated previews
create no occurrences and do not activate connected effects. The test connects
a real file-writing sentinel after a comparison and verifies unchanged bytes
through these actions. A separate explicit Run proves the sentinel writes once.

## Refusal and correction

Floats (including integral floats), booleans, subclasses, non-list collections and
noninteger members raise payload-free `ApiError` with `invalid_command`. Invalid
operation selections use `invalid_selection`. Cycles, unsupported values and
nonfinite numbers use `invalid_command`; invalid Unicode uses `invalid_utf8`;
count, magnitude, intermediate-result or serialization excess uses `size_limit`.
JSON-shaped references remain literal data and are never dereferenced.

The complete combined tagged request `{"values":{"kind":"json","value":values}}`
and complete tagged result each pass through strict public serialization with
`Limits(max_bytes=65536,max_depth=16,max_values=16384)`. Budgets are inclusive and
include keys, tags and escaping. Thus 1024 individually valid large integers may
still exceed the combined byte budget. A valid result is at most 78 decimal digits
and fits the tagged result budget. Python's configured decimal conversion guard
and Runtime Observation/provenance budgets remain unchanged. The entrypoints
validate the complete original Observations under their ordinary bounds before
selecting operands. Returned containers are independent of caller and retained
containers.

Missing `values` or a Text-tagged input can be refused before admission, creating
no occurrence. A well-formed generic JSON list containing a later invalid operand
can be admitted and then fail semantically: the receipt is accepted, while the
execution records `failed`, an error and null outputs. Acceptance alone does not
mean a successful calculation.

To recover, change the Text producer from `[0,6,true]` to `[84,-30,18]` with
revision-checked `state.compare_set`, then submit a fresh command ID. The new
LCM is `1260`. Earlier successes and the admitted failure remain unchanged after
actual workspace close/reopen. Read saved output using
`runtime.read({"kind":"execution_output","execution":execution_ref,"port":"value"})`.
Saved reads and exact command replay use retained evidence without reevaluating
producers or repeating the connected sentinel. Reading a failed execution's output
returns `execution_unsuccessful`. Reusing an ID with different inputs returns
`command_conflict`.

## Focused verification

Using the configured Python interpreter, first run:

```text
python -B tests/test_integer_common.py --install-candidate C:/tmp/plaina-common-candidate
```

Use a new task-owned scratch path each time. This builds copied candidate sources
into a wheel and installs only into that path's `target`; it does not install into
the shared dependency environment. Put the printed target on `PYTHONPATH`, then run:

```text
python -B -m pytest tests/test_integer_common.py -q -p no:cacheprovider
```

The tests check installed module bytes against this candidate, wheel digest and
Runtime artifact identity, real FileStore captures, SQLite persistence, ordered
source revisions, replay, correction, source/artifact refusals and actual reopen.
Literal numeric oracles, inclusive/one-over collection and escaped-envelope limits,
large coprime products and malformed later operands cover the calculation boundary.
Full installed-product qualification belongs to the integrator.
