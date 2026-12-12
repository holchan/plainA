# Arithmetic and comparison nodes

Import `calculate`, `sum_values`, `product_values`, `minimum_values`, `maximum_values` and
`math_definition` from `plaina.math_nodes`. These are
ordinary local Python capabilities with no network, model, file access or mutable
execution state. Runtime owns activation, input resolution, captured source,
provenance and saved outputs; this module supplies pure calculations and declarations.

## Operations and numeric contract

`calculate(operation, left, right)` accepts built-in `int` and finite `float`
operands and returns a number or a boolean. Both inputs are required. Booleans,
strings, nulls, containers, Decimal/Fraction values and numeric subclasses are
rejected rather than converted.

| Operation | Result |
| --- | --- |
| `add` | `left + right` |
| `subtract` | `left - right` |
| `multiply` | `left * right` |
| `divide` | `left / right` (true division) |
| `equal`, `not_equal` | Numeric equality or inequality |
| `less_than`, `less_equal` | Strict or inclusive ascending comparison |
| `greater_than`, `greater_equal` | Strict or inclusive descending comparison |

Integer addition, subtraction and multiplication retain Python integer precision.
Division and mixed floating-point arithmetic follow Python semantics, including
rounding and underflow to zero. Equality is exact numeric equality, with no
tolerance: `calculate("equal", 3, 3.0)` is true, while comparing `0.1 + 0.2` with
`0.3` is false. Large integers are not converted to floats before comparison.
NaN and positive/negative infinity are never accepted as operands or results.
Runtime's JSON byte/depth limits and Python's integer serialization limits still
apply; arbitrary integer precision does not promise unbounded workspace payloads.
These nodes do not implement decimal currency arithmetic, units, vectors or
complex numbers.

Failures raise the existing `plaina.api.ApiError`, without operand payloads:

| Error code | Cause and correction |
| --- | --- |
| `invalid_declaration` | Unknown operation; use a name from the table. |
| `invalid_command` | Wrong operand type or nonfinite input; supply finite numbers. |
| `invalid_result` | Zero divisor (including `-0.0`), nonfinite result or float conversion overflow; change the operands. |

### Ordered totals

`sum_values(values)` accepts a built-in list of at most **1024** built-in finite
integers/floats. It starts with integer zero and adds each member from left to
right, preserving duplicates and leaving the list unchanged. An empty list returns
integer `0`; integer-only totals remain exact above float precision. Tuples,
iterators, list/numeric subclasses, booleans, nulls and coercible strings are
refused with `invalid_command`, as are nonfinite members and lists over the bound.

| Call | Result |
| --- | --- |
| `sum_values([])` | `0` (integer) |
| `sum_values([4, 4, -3])` | `5` |
| `sum_values([2**60 + 1, 3])` | `1152921504606846980` (exact integer) |
| `sum_values([1e16, -1e16, 1])` | `1.0` |
| `sum_values([1e16, 1, -1e16])` | `0.0` |

Float rounding occurs at each addition using Python's mixed numeric semantics;
this is an ordered fold, with no compensated or reordered summation. Any
nonfinite intermediate total or integer-to-float conversion overflow raises
`invalid_result`, even if later values could cancel it. For example,
`[1e308, 1e308, -1e308]` fails at the second member. No partial total is returned.
The errors use the same sanitized categories/messages as binary arithmetic and
never include operand payloads. `calculate` continues to accept only the binary
operations in its table; use `sum_values` for a list.

Runtime rejects invalid submitted values before acceptance. A calculation error
after acceptance leaves a failed execution with an error and no published outputs.
Inspect that execution, correct the inputs and submit a new occurrence. A saved
output is an observation of the original calculation and does not recompute it.

### Ordered products

`product_values(values)` accepts a built-in list of at most **1024** finite
built-in integers/floats. It validates every factor before multiplication, then
folds strictly left from integer `1` using `calculate("multiply", ...)`. The list
is unchanged; duplicates and signed floating zero are preserved. Containers,
subclasses, booleans, coercible values and nonfinite factors have the same
sanitized `invalid_command` boundary as the other list operations.

| Call | Result |
| --- | --- |
| `product_values([])` | `1` (integer) |
| `product_values([2, -3, 4])` | `-24` (integer) |
| `product_values([2**60 + 1, 3])` | `3458764513820540931` (exact integer) |
| `product_values([-0.0, 2])` | `-0.0` |
| `product_values([1e308, 1e-308, 2.0])` | `1.9999999999999998` |

Every intermediate multiplication must remain finite. `[1e308, 2.0, 1e-308]`
and `[1e308, 2.0, 0]` raise `invalid_result` at the second factor. Zero never
short-circuits validation or arithmetic: `[0, True]` is invalid, and
`[0.0, 10**400]` fails on integer-to-float conversion overflow. Invalid factors
are detected before arithmetic even in `[1e308, 2.0, "bad"]`. No partial product
is returned. Use `product_values` for a list; `calculate` retains its binary API.

### Ordered minima and maxima

`minimum_values(values)` and `maximum_values(values)` select the smallest and
largest operand respectively. Each requires a **nonempty built-in list of at
most 1024** finite built-in integers/floats. They validate every member, including
members after an otherwise valid extremum, and leave the complete list unchanged.
Empty/oversized lists, containers other than built-in lists, iterators, booleans,
numeric subclasses, coercible values and nonfinite members raise sanitized
`invalid_command` errors with no partial result or operand payloads.

Selection uses Python numeric comparisons without converting integers to floats.
Equal numeric values retain the **first operand's exact type and value**:
both operations return integer `1` for `[1, 1.0]` and float `1.0` for `[1.0, 1]`.
They preserve signed zero: `[-0.0, 0.0]` selects `-0.0`, while `[0.0, -0.0]`
selects `0.0`. An integer zero selected first remains an integer.

| Input | Minimum | Maximum |
| --- | --- | --- |
| `[-7, -12, -3]` | `-12` | `-3` |
| `[2, -3.5, 1.25]` | `-3.5` | `2` (integer) |
| `[2**53 + 1, float(2**53)]` | `9007199254740992.0` | `9007199254740993` (exact integer) |
| `[7]` | `7` | `7` |

Use these list functions directly, or the `minimum`/`maximum` definition adapters
below. `calculate` retains its existing binary operations.

## Definition adapter

`math_definition(code, operation)` returns a detached Definition body. `code` is
the Runtime Code record: a retained UTF-8 capture of **this module's source**,
its `sha256`, the installed host's `artifact_sha256` and an entrypoint field. The
adapter replaces the entrypoint with `execute_<operation>` in its copy. It does
not read files, publish definitions, activate nodes or modify the supplied record.
Runtime validates source and host artifact when publishing/loading the definition;
callers remain responsible for supplying the intended source, as for any trusted
Python definition. See [the Runtime guide](runtime.md) for the source contract.

Every operation declares `execution={"behavior": "pure", "effects": []}`, an
empty object state schema and no defaults. Binary operations have these ports:

| Port | Direction/mode | Cardinality and type |
| --- | --- | --- |
| `run` | Input action | One null occurrence; explicit Play is available. |
| `left`, `right` | Input value | One tagged JSON number each. |
| `value` | Output value | One tagged JSON number for arithmetic or boolean for comparisons. |

`math_definition(code, "sum")` uses the same `run` action and numeric `value`
output, replacing `left`/`right` with one input named `values` with cardinality
`many`. Its type is the existing tagged JSON **number element schema**, not an
array schema. Connect numeric producer outputs with unique `order` values; Runtime
sorts by those values, independently of node placement or connection storage
order. Repeated values and multiple bindings from the same producer are retained.
An unconnected Sum totals the empty list to integer zero.

`math_definition(code, "product")` has exactly Sum's pure, stateless
`run`/`values`/`value` interface, with the same many-number element schema and
numeric output. Its retained entrypoint is `execute_product`. An unconnected
Product returns integer one.

`math_definition(code, "minimum")` and `math_definition(code, "maximum")` have
the same ports as Sum: `run`, a `many` input `values` using the tagged number
element schema, and one tagged numeric `value` output. They have no defaults,
effects or state. Their retained `execute_minimum`/`execute_maximum` entrypoints
unwrap the same envelope and delegate to the direct reductions. Existing binary
and Sum declarations and persisted definitions keep their original interfaces.

The existing many-input ABI passes one Observation to the leaf, for example:

```json
{"values": {"value": {"kind": "json", "value": [
  {"kind": "json", "value": 4},
  {"kind": "json", "value": 4},
  {"kind": "json", "value": -3}
]}, "sources": []}}
```

Runtime supplies combined producer sources in `sources`; the empty list above
illustrates the shape only. Sum unwraps the tagged elements and calls
`sum_values`, returning tagged `5`. Use graph bindings: explicit submission of a
many input is unsupported by Runtime. Connect Sum's `value` to an ordinary Add,
comparison or other numeric consumer; no custom executor is required.

For a numeric range, connect each of three numeric producers with values
`[2**60 + 1, -7, 3]` to **both** Minimum and Maximum `values`, assigning unique
orders such as 10, 20 and 30. Connect Maximum `value` to Subtract `left`, Minimum
`value` to Subtract `right`, then Subtract `value` to Equal `left`. Comparing
against integer `1152921504606846984` at Equal `right` yields `true`. The extrema
are `-7` and exact integer `1152921504606846977`. The same ordinary bindings and
execution model handle the entire composition.

An effectful sink can consume Subtract's range through an ordinary value binding.
Leave its action unrouted to inspect or explicitly run either extremum without
writing to the sink. Submit the sink's own action to write the current range.

Numbers travel as `{"kind": "json", "value": 12.5}`; booleans as
`{"kind": "json", "value": true}`. The closed port schemas validate these
envelopes, not bare numbers. The Runtime ABI supplies input Observations and
adds consumed input and definition sources to output Observations. Binary inputs
remain required. Boolean outputs cannot bind directly
to numeric inputs. Pure outputs with resolved bindings support ordinary current
evaluation; constructing, connecting or inspecting a graph submits no occurrence.
Trusted Python declarations are not an OS sandbox.

Current evaluation of Sum creates no execution or downstream sink effect. An
explicit Play captures the ordered inputs and retains its total and sources.
Later producer state edits change new evaluations/occurrences; reopening or
replaying the original command preserves the original result. A producer that
violates the numeric schema is refused before acceptance. An overflowing fold
leaves a failed occurrence with no outputs. Correct the producer value or reduce
the number/magnitude of connected inputs, then submit a new explicit occurrence.
Replaying the failed command does not retry it with edited values. The 1024-member
fold bound does not enlarge Runtime's graph or retained-byte limits.

For a retained product workflow, publish `math_definition(code, "product")`
using a FileStore capture of the installed module bytes, then place three numeric
producers and connect their outputs to Product `values`. For factors
`[2**60 + 1, 3, 1]`, give the bindings orders 10, 20 and 30, regardless of
placement or connection storage order. Connect Product `value` to Greater Than
`left`; supplying `3458764513820540930` at `right` produces `true`. Preview,
placement, wiring and state editing create no occurrences or downstream effects.
An effectful consumer needs its own explicit action.

Run Product once with a new command identity to retain integer
`3458764513820540931`, the ordered consumed factors, their definition/state
source revisions and the captured calculation code. Change the third producer
from `1` to `2` with `state.compare_set`, then deliberately run with another
identity to retain `6917529027641081862`. Reopen the workspace and read each
`execution_output`: the first result and its original inputs/provenance remain
unchanged. Replaying either original command identity returns its original receipt
without another occurrence or effect.

For factors `[1e308, 2.0, 0]`, an admitted Run retains a failed execution with
`invalid_result` and `outputs: null`. Inspect that failure, change the second
producer to `0.5`, and submit a new command identity to retain `0.0`. The earlier
failure remains inspectable after reopen; replaying its command does not retry
with corrected factors. Product's 1024-factor bound does not increase Runtime's
graph, serialization or retained-byte limits.

Minimum and Maximum likewise preserve ordered consumed inputs and sources on an
explicit run. Current evaluation creates no occurrence or downstream sink effect;
an unrouted downstream action stays untouched when a reduction runs. State edits
affect current evaluation and new explicit commands, while saved outputs survive
reopening and original-command replay unchanged. Malformed producer outputs are
real Runtime validation failures and publish no successful reduction output.

An unconnected Minimum or Maximum has no value to select. Current evaluation
returns an error; an explicit run retains a visible failed execution with
`invalid_command` and no outputs, rather than fabricating zero. Connect a valid
numeric producer and submit a **new command ID** to recover. Replaying the failed
command preserves the original failure. For more than 1024 inputs, reduce the
connected selection before submitting again. The reduction bound does not
increase Runtime's graph, serialization or retained-byte limits.

## Composed calculation

This graph calculates a shared cost and compares it with a per-person limit:
`total = (price * quantity + fee) / people`, `over_limit = total > limit`.
It uses four ordinary definitions, three current-value bindings and exposed
inputs/outputs. The pure children need no separate action routes or execution
engine. Only the explicit submission creates the root occurrence.

Install a wheel in your own environment, save the following as `calculation.py`
and run `python calculation.py ./calculation-workspace` with a new workspace
path. It prints `8.0 True` and retains the execution. The example requires a
wheel's artifact identity; an editable/source-only install is refused.

```python
import hashlib
from pathlib import Path
import sys
import uuid

from plaina import math_nodes
from plaina.math_nodes import math_definition
from plaina.runtime import open_workspace


def invoke(op, **args):
    receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": op, "args": args})
    if receipt["error"] is not None:
        raise RuntimeError(receipt["error"])
    return receipt


def publish(body):
    ref = invoke("definition.put", body=body)["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def value_port(name, direction, kind="number"):
    return {"id": name, "direction": direction, "mode": "value", "cardinality": "one",
            "type": {"type": "object", "required": ["kind", "value"],
                     "additionalProperties": False,
                     "properties": {"kind": {"const": "json"}, "value": {"type": kind}}}}


def endpoint(child, port):
    return {"child": child, "port": port}


def expose(child, port):
    return [{"source": endpoint(child, port), "read": "current", "gate": None}]


with open_workspace(sys.argv[1]) as runtime:
    artifact = runtime.describe()["artifact_sha256"]
    if artifact is None:
        raise RuntimeError("Install a wheel before running this example")
    root = invoke("composition.create", name="Shared cost")["refs"]["composition"]
    source = Path(math_nodes.__file__).read_bytes()
    file = invoke("file.create", owner=root, relative_path="math_nodes.py",
                  content=source.decode("utf-8"), encoding="utf-8", immutable=True)["refs"]["file"]
    capture = invoke("source.capture", file=file)["refs"]["capture"]
    code = {"source": capture, "sha256": hashlib.sha256(source).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}
    leaves = {name: publish(math_definition(code, name))
              for name in ("multiply", "add", "divide", "greater_than")}
    links = [("multiply", "add"), ("add", "divide"), ("divide", "greater_than")]
    inputs_to_children = {"price": ("multiply", "left"), "quantity": ("multiply", "right"),
                          "fee": ("add", "right"), "people": ("divide", "right"),
                          "limit": ("greater_than", "right")}
    calculation = publish({
        "ports": [{"id": "run", "direction": "in", "mode": "action",
                   "cardinality": "one", "type": {"type": "null"}}]
                 + [value_port(name, "in") for name in inputs_to_children]
                 + [value_port("total", "out"), value_port("over_limit", "out", "boolean")],
        "defaults": {},
        "state": {"schema": {"type": "object", "additionalProperties": False}, "initial": {}},
        "execution": {"behavior": "pure", "effects": []},
        "implementation": {
            "kind": "composition",
            "children": [{"key": name, "definition": definition, "settings": {}}
                         for name, definition in leaves.items()],
            "bindings": [{"source": endpoint(source, "value"), "target": endpoint(target, "left"),
                          "order": 0, "read": "current"} for source, target in links],
            "actions": [],
            "exposed": {**{name: expose(*target) for name, target in inputs_to_children.items()},
                        "total": expose("divide", "value"),
                        "over_limit": expose("greater_than", "value")},
        },
    })
    placed = invoke("graph.edit", composition=root,
                    expected_revision=runtime.inspect(root)["body"]["graph_revision"],
                    edits=[{"kind": "add", "child": {"key": "cost", "definition": calculation,
                                                      "settings": {}}}])
    node = placed["refs"]["cost"]
    inputs = {name: {"kind": "json", "value": value} for name, value in
              {"price": 12.5, "quantity": 4, "fee": 6, "people": 7, "limit": 7.5}.items()}
    receipt = invoke("execution.submit", target={"node": node, "port": "run"},
                     expected_definition=calculation["revision"], inputs=inputs, parent=None)
    execution = receipt["refs"]["execution"]
    body = runtime.inspect(execution)["body"]
    if body["status"] != "succeeded":
        raise RuntimeError(body["error"])
    total = runtime.read({"kind": "execution_output", "execution": execution, "port": "total"})
    over = runtime.read({"kind": "execution_output", "execution": execution, "port": "over_limit"})
    print(total["value"]["value"], over["value"]["value"])
```

Changing `people` to zero yields a failed occurrence with `invalid_result`, not
an infinity or a partial published total. Opening the workspace later sends
nothing; read the saved output by its execution ref. A new explicit submission
uses the new inputs. Runtime controls command replay and provenance as described
in [runtime.md](runtime.md).

## Verification

Against a wheel containing this module, run:

```powershell
python -m pytest tests/test_math_nodes.py tests/test_definitions.py tests/test_runtime.py -q
```

The math suite uses literal answers and exact rational oracles, real source
captures, definition validation, SQLite executions, command replay, failures and
a fresh process running the composition above. It reopens the workspace, reads
the original saved result and verifies a later failed occurrence cannot replace
it. Ordered Sum tests connect three numeric producers in a different storage
order, capture the consumed list and propagated sources, compose a comparison,
and exercise state edits, reopen/replay and explicit sink behavior.
Product tests additionally cover the integer identity, exact integer and Fraction
oracles, signed zero, full validation before arithmetic, order-sensitive overflow
and zero without short-circuiting. Installed product workflows assert exact
ordered input sources, captured definitions/code, occurrence counts and durable
failure/correction receipts.
Extrema tests additionally check first-equal types and signed-zero bytes, exact
1024-member lists, full validation, range/comparator composition, empty-selection
recovery and original saved evidence after state changes and reopen. There are no
provider prerequisites or injected runtime implementations. With a shared Python
dependency environment, build the candidate wheel into a task-owned temporary
wheel directory, install it with `pip install --no-index --no-deps --target` into
a separate task-owned temporary target, and set `PYTHONPATH` to that target for
the tests. Never install the project into the shared environment.
