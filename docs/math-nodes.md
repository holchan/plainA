# Arithmetic and comparison nodes

Import `calculate` and `math_definition` from `plaina.math_nodes`. These are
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

Runtime rejects invalid submitted values before acceptance. A calculation error
after acceptance leaves a failed execution with an error and no published outputs.
Inspect that execution, correct the inputs and submit a new occurrence. A saved
output is an observation of the original calculation and does not recompute it.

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
empty object state schema, no defaults and these ports:

| Port | Direction/mode | Cardinality and type |
| --- | --- | --- |
| `run` | Input action | One null occurrence; explicit Play is available. |
| `left`, `right` | Input value | One tagged JSON number each. |
| `value` | Output value | One tagged JSON number for arithmetic or boolean for comparisons. |

Numbers travel as `{"kind": "json", "value": 12.5}`; booleans as
`{"kind": "json", "value": true}`. The closed port schemas validate these
envelopes, not bare numbers. The Runtime ABI supplies input Observations and
adds consumed input and definition sources to output Observations. No input
falls back to zero or an instance setting. Boolean outputs cannot bind directly
to numeric inputs. Pure outputs with resolved bindings support ordinary current
evaluation; constructing, connecting or inspecting a graph submits no occurrence.
Trusted Python declarations are not an OS sandbox.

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
it. There are no provider prerequisites or injected runtime implementations.
