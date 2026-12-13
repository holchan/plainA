# Calculate decimal amounts exactly

Convert decimal report Text to integer units before using the existing Math
nodes. Scale is the number of fractional decimal places: at scale 2, one integer
unit is 0.01, so `1230` represents `12.30`. Keep operands at the same scale for
addition, subtraction and comparison. Multiplication changes the scale units;
ordinary Math division uses floating point and does not promise exact decimals.

```python
from plaina.scaled_decimal import parse_scaled, format_scaled
from plaina.math_nodes import calculate

left = parse_scaled("0.10", 2)   # integer 10
right = parse_scaled("0.20", 2)  # integer 20
assert calculate("add", left, right) == 30
assert format_scaled(30, 2) == "0.30"
assert parse_scaled("-0.05", 2) == -5
assert parse_scaled("0.1", 2) == 10
assert format_scaled(12, 0) == "12"
assert format_scaled(1, 18) == "0.000000000000000001"
```

Scale must be a built-in integer from 0 through 18. Parse accepts only built-in
strict-Unicode Text matching ASCII `-?(0|[1-9][0-9]*)(\.[0-9]+)?` in its entirety.
It accepts at most `scale` fractional digits, pads missing fractional digits
with zeros, and never rounds. It rejects whitespace, plus signs, exponents,
separators and non-ASCII digits. Negative zero becomes integer zero. Format
accepts only a built-in integer, excluding bool, float and subclasses, and emits
exactly `scale` fractional digits without an exponent or negative zero. No float,
locale or ambient Decimal context participates in conversion; integers above
`2**53` retain their exact precision.

## Reconcile scales deliberately

Use `rescale_integer(integer, from_scale, to_scale, rounding)` to convert an
existing coefficient to another declared scale. Both scales are built-in integers
from 0 through 18. Expansion appends decimal zeros; reduction applies the explicit
rounding policy. Equal scales preserve the coefficient exactly. Rounding must be
one of these exact built-in Text values even for zero, equal scales or expansion:

| Policy | Reduction behavior |
| --- | --- |
| `reject` | Fail with `invalid_command` if any nonzero precision would be lost. |
| `toward_zero` | Discard fractional units, including for negative coefficients. |
| `half_even` | Round to the nearest integer; a tie chooses the even integer. |

```python
from plaina.scaled_decimal import rescale_integer

assert rescale_integer(123, 2, 4, "reject") == 12300
assert rescale_integer(1200, 3, 2, "reject") == 120
assert rescale_integer(125, 2, 1, "half_even") == 12
assert rescale_integer(135, 2, 1, "half_even") == 14
assert rescale_integer(-135, 2, 1, "half_even") == -14
assert rescale_integer(-139, 2, 1, "toward_zero") == -13
```

The input and result each have at most 256 absolute decimal digits. Expansion
that exceeds this bound fails with `size_limit`, even when the input fits.
Rescaling uses integer arithmetic throughout and never produces negative zero.
It does not infer a scale or attach currency ownership to a coefficient.

## Compose and retain a calculation

`scaled_decimal_definition(code, operation)` accepts exactly `"parse"` or
`"format"` and detaches the supplied ordinary Code record. It selects retained
`execute_parse(context, inputs)` or `execute_format(context, inputs)` entrypoints.
Publish actual module bytes through FileStore source captures, supplying the
capture reference, source SHA256 and installed wheel artifact SHA256 in Code.
Runtime validates those pins; see [Runtime](runtime.md).

Both definitions are pure leaves with `effects=[]`, empty object state and no
defaults. All ports have cardinality one. `run` is an input action with a null
schema; `input`, `scale` and output `value` are ordinary value ports. Parse's
input uses the existing tagged Text schema and its output uses Math's tagged JSON
number schema. Format reverses those types. Both `scale` ports use Math's number
schema but consume only exact built-in integers, as does Format's `input`.
Required inputs can be supplied through ordinary bindings/settings or explicitly
on Run. There are no special executors or decimal state owners.

`rescale_definition(code)` selects retained `execute_rescale(context, inputs)`
using the same Code pins and pure, stateless definition contract. Its required
`input`, `from_scale`, `to_scale` and output `value` ports use the same numeric
schema as Parse's output; `rounding` uses the existing tagged Text schema. It has
one null-schema `run` action and no defaults. Coefficient and scale values are
validated as built-in integers when consumed, despite their numeric wire schema.

```text
Text("1.25") -> Parse(scale=2)
Parse.value -> Rescale(from_scale=2, to_scale=1, rounding="half_even")
Rescale.value -> Format(scale=1) -> Text "1.2"
```

```text
Text("0.10") -> Parse(scale=2) -> Add.left
Text("0.20") -> Parse(scale=2) -> Add.right
Add.value -> Format(scale=2) -> Text "0.30"
```

Publication, wiring, edits and current-value preview create no occurrences.
Explicit Run retains exact consumed observations, original producer revisions,
code closure and result. Reopening and reading saved results submit nothing;
replaying an accepted command returns its original receipt and evidence. Later
edits affect current evaluation and new commands, preserving saved results.

## Refusal and recovery

The input coefficient has at most 256 digits, counting all whole and supplied
fractional digits but excluding sign and decimal point. The resulting scaled
integer must also have at most 256 absolute decimal digits, including any padding
introduced by scale. Format enforces that same integer bound before converting
to Text. The complete combined tagged request and tagged result are validated
with `Limits(max_bytes=65536, max_depth=16, max_values=16384)` before publication;
the entrypoints also bound full observations and the output map. Existing Runtime
limits remain unchanged.

Rescale validates and detaches its complete tagged helper request, full retained
input Observations (including every Source), and complete output map with public
`Limits(max_bytes=65536, max_depth=16, max_values=32768)`. Unsupported types,
subclasses, cycles and malformed envelopes fail with sanitized `invalid_command`;
invalid Unicode fails with `invalid_utf8` and budget overflow with `size_limit`.
It returns no partial result and leaves Runtime budgets unchanged.

Wrong types, invalid scale, grammar and excess fractional precision produce
`invalid_command`. Coefficient or serialization budget overflow produces
`size_limit`. Invalid Unicode produces `invalid_utf8`. Error messages do not echo
input payloads. Malformed tags or missing ports may be rejected at Runtime
admission without an occurrence.

Text `"0.001"` is schema-valid but cannot be parsed at scale 2. Running Parse
accepts an occurrence and retains a failed execution with `invalid_command` and
no output. Correct the Text to `"0.01"` or deliberately choose an appropriate
scale, then Run with a fresh command ID. The failure remains available after
correction and reopen. Replaying the failed command preserves the failure;
reusing its ID with different arguments produces `command_conflict`.

Similarly, coefficient `125` rescaled from 2 to 1 with `reject` retains a failed
execution with `invalid_command` and no output. Change only `rounding` to
`half_even` and Run with a fresh command ID to retain integer `12`. Both
observations keep their original input and rounding revisions across reopen;
replaying either command returns its original evidence without evaluating the
producers again.

## Installed verification

Build a wheel from a task-owned temporary source copy using the configured
interpreter and `pip wheel --no-index --no-deps --no-build-isolation`. Install it
with `pip install --no-index --no-deps --target <isolated-target> <wheel>`.
Keep the wheel available for digest and member checks. Replace any source-tree
`PYTHONPATH` with the absolute installation target for the test process and its
children. Pytest's `-o pythonpath=` alone leaves the environment variable in
effect. From the checkout, check that the printed module path is under the
installation target before running the suites.

```powershell
python -c "import plaina.scaled_decimal as decimal; print(decimal.__file__)"
python -m pytest tests/test_scaled_decimal.py tests/test_math_nodes.py -q
python -m pytest tests/test_scaled_decimal_rescale.py tests/test_scaled_decimal.py -q
```

The codec suite checks literal/rational oracles, precision above `2**53`, strict
types/grammar, scales 0 and 18, coefficient and serialization boundaries, and the
real graph above. It compares installed bytes and captured source to the candidate,
asserts exact retained integer inputs 10/20 and Add result 30, then exercises failed
precision, correction, reopen and command replay through FileStore and SQLite.
The rescale suite adds literal signed tie/non-tie vectors with independent
Fraction and local-context Decimal oracles, inclusive coefficient bounds and
expansion overflow. Its named
`test_installed_rescale_graph_retains_rounding_failure_correction_and_reopen`
compares the imported Text and scaled-decimal modules with the installed
distribution, original wheel members and checkout bytes. It captures the
installed files through FileStore and checks that replay calls neither Text
nor any decimal producer.
