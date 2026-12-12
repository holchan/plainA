# Boolean decisions

Use `plaina.logic_nodes` to combine current numeric comparison outputs into
ordinary AND, OR and NOT nodes. Preview reads current values without submitting
work. Explicit Run captures a decision and the input revisions it consumed.
Reading that saved decision later preserves the original evidence.

## Helpers

| Call | Literal result |
| --- | --- |
| `all_values([])` | `True` |
| `any_values([])` | `False` |
| `all_values([True, False])` | `False` |
| `any_values([False, True])` | `True` |
| `negate(False)` | `True` |
| `negate(True)` | `False` |

`all_values(values)` and `any_values(values)` accept only a built-in list of at
most 1024 built-in booleans. Empty AND is true; empty OR is false. Singletons and
duplicates retain their literal meaning. Input order and duplicates are preserved
in the consumed list, and the helpers never modify it. Every member is validated
before a decision is returned: `[False, 0]` and `[True, None]` both fail, even
though their first members would decide the reduction. `negate(value)` accepts
one built-in boolean.

There is no truthiness conversion. Nulls, numbers (including `0` and `1`),
strings, containers and subclasses cannot act as booleans. Tuples, iterators and
list subclasses cannot act as list operands. Malformed operands raise
`ApiError` with `invalid_command`; more than 1024 operands raises `size_limit`.
Messages are fixed and contain no operand payload. Refusal returns no partial
decision. `logic_definition(code, operation)` supports exactly `all`, `any` and
`not`; other operations raise `invalid_declaration`.

## Ordinary definitions and envelopes

Supply a Code record containing a retained capture of the installed
`logic_nodes.py` bytes, their SHA256, the installed wheel's `artifact_sha256`, and
an entrypoint. `logic_definition` detaches that record and selects only
`execute_all`, `execute_any` or `execute_not`. Construction does not read source,
register a node or activate work. Publish with `definition.put`; Runtime owns
source verification, artifact compatibility, graph resolution and persistence.

Every leaf declares pure execution with `effects=[]`, empty object state and no
defaults. Each has a `run` input action with cardinality one and null schema.

| Operation | Value input | Value output |
| --- | --- | --- |
| `all`, `any` | `values`, many tagged JSON boolean elements | `value`, one tagged JSON boolean |
| `not` | `input`, one required tagged JSON boolean | `value`, one tagged JSON boolean |

A boolean is `{"kind":"json","value":true}`, exactly the envelope/schema
emitted by [numeric comparisons](math-nodes.md). Bare booleans, other tags,
extra fields and numeric/null payloads are refused. Leaves validate complete
Observations, including sources, using the public strict serialization and
validation interfaces. Runtime adds the consumed sources and own definition
revision to outputs; logic nodes do not own instance state or captured evidence.

For All/Any, declare the **element schema**, not an array port schema. Runtime
sorts bindings by their unique `order` values, independent of placement or
connection insertion order, and supplies one many-input Observation:

```json
{"values":{"value":{"kind":"json","value":[
  {"kind":"json","value":true},
  {"kind":"json","value":false}
]},"sources":[]}}
```

The example omits actual producer sources for readability. The leaf unwraps
these tagged members after validating the complete envelope. An unconnected
All/Any receives the empty list. Use graph bindings; Runtime does not support
explicit submission of a many input. Missing Not input is `missing_port`.
Runtime's unchanged graph bound is 512 bindings and 128 owned nodes, with its
existing byte, depth and admission budgets. The direct helper's 1024-member
limit does not enlarge any Runtime limit or promise a 1024-producer graph.

## Compose, capture and reopen

The following installed-package example uses a state-bearing numeric producer
with `amount=8`, `greater_equal(amount, 5)`, `less_equal(amount, 10)`, All, Any
and Not. Binding insertion order differs from consumption order. All consumes
the lower bound twice and the upper bound once, preserving the duplicate. Any
consumes the two comparisons and All. Not consumes All.

Save as `decisions.py`, then run `python decisions.py ./decision-workspace`
with a new workspace path and an installed wheel. It prints `True True False`,
then `False True True`, then `True False`: the last pair shows the original and
revised saved All decisions after reopening.

```python
import hashlib
from pathlib import Path
import sys
import uuid

from plaina import logic_nodes, math_nodes
from plaina.logic_nodes import logic_definition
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


def capture(name, data):
    file = invoke("file.create", owner=root, relative_path=name,
                  content=data.decode("utf-8"), encoding="utf-8", immutable=True)["refs"]["file"]
    retained = invoke("source.capture", file=file)["refs"]["capture"]
    return {"source": retained, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def endpoint(child, port):
    return {"child": child, "port": port}


def preview(key):
    result = runtime.evaluate({"node": nodes[key], "port": "value"})
    if "error" in result:
        raise RuntimeError(result["error"])
    return result["value"]["value"]


def run_all():
    receipt = invoke("execution.submit", target={"node": nodes["all"], "port": "run"},
                     expected_definition=definitions["all"]["revision"], inputs={}, parent=None)
    execution = receipt["refs"]["execution"]
    body = runtime.inspect(execution)["body"]
    if body["status"] != "succeeded":
        raise RuntimeError(body["error"])
    return {"kind": "execution_output", "execution": execution, "port": "value"}


with open_workspace(sys.argv[1]) as runtime:
    artifact = runtime.describe()["artifact_sha256"]
    if artifact is None:
        raise RuntimeError("Install a wheel before running this example")
    root = invoke("composition.create", name="Decisions")["refs"]["composition"]
    logic = capture("logic_nodes.py", Path(logic_nodes.__file__).read_bytes())
    math = capture("math_nodes.py", Path(math_nodes.__file__).read_bytes())
    definitions = {op: publish(logic_definition(logic, op)) for op in ("all", "any", "not")}
    definitions.update({op: publish(math_definition(math, op))
                        for op in ("greater_equal", "less_equal")})
    producer = b'''def execute(context, inputs):
    state = context.runtime.read({"kind": "state_current", "instance": context.instance})
    return {"value": {"value": {"kind": "json", "value": state["value"]["value"]["amount"]},
                      "sources": state["sources"]}}
'''
    amount = math_definition(capture("amount.py", producer), "add")
    amount["ports"] = [amount["ports"][-1]]
    amount["state"] = {"schema": {"type": "object", "required": ["amount"],
        "additionalProperties": False, "properties": {"amount": {"type": "number"}}},
        "initial": {"amount": 8}}
    amount["implementation"]["code"]["entrypoint"] = "execute"
    definitions["amount"] = publish(amount)
    children = [{"kind": "add", "child": {"key": key, "definition": ref, "settings": (
        {"right": {"kind": "json", "value": 5}} if key == "greater_equal" else
        {"right": {"kind": "json", "value": 10}} if key == "less_equal" else {})}}
        for key, ref in definitions.items()]
    links = [("less_equal", "all", "values", 30),
             ("greater_equal", "all", "values", 10),
             ("greater_equal", "all", "values", 20),
             ("all", "any", "values", 30), ("less_equal", "any", "values", 20),
             ("greater_equal", "any", "values", 10), ("all", "not", "input", 0),
             ("amount", "greater_equal", "left", 0), ("amount", "less_equal", "left", 0)]
    edits = children + [{"kind": "connect", "binding": {
        "source": endpoint(source, "value"), "target": endpoint(target, port),
        "order": order, "read": "current"}} for source, target, port, order in links]
    nodes = invoke("graph.edit", composition=root,
                   expected_revision=runtime.inspect(root)["body"]["graph_revision"], edits=edits)["refs"]
    print(preview("all"), preview("any"), preview("not"))
    original = run_all()
    invoke("state.compare_set", instance=nodes["amount"], expected_revision="s0", value={"amount": 12})
    print(preview("all"), preview("any"), preview("not"))
    revised = run_all()

with open_workspace(sys.argv[1]) as runtime:
    print(runtime.read(original)["value"]["value"], runtime.read(revised)["value"]["value"])
```

Publication, placement, wiring and repeated preview create no occurrences. The
example explicitly retains only All; its consumers are not submitted. Use the
same `execution.submit` action on Any/Not to retain their own decisions. Inspect
the execution's `inputs` for the ordered consumed Observation, `definition` for
its pinned definition revision, and that definition's Code for its capture,
source digest and installed artifact identity. Outputs retain the source state
and definition revisions. Later state edits and workspace close/reopen do not
change those records. A new explicit Run consumes the revised inputs.

## Gates and effects

An old saved true All value is historical evidence. Existing equality gates read
their source's **current** Observation at the action boundary. A current false
decision must prevent routing even when an earlier saved decision was true.
Preview and retaining a decision do not route its downstream sink. Local command
acceptance also does not prove a sink consequence; inspect the execution/child
slots and independently check the destination's bytes.

The public equality gate accepts strict strings and booleans. A current tagged
boolean can therefore be routed directly with `equals=true`; strings remain
available for existing compositions. The gate compares the current Observation
at the action boundary and does not treat an old saved decision as permission.

The direct composition connects All's current tagged boolean output to
an equality gate with the literal boolean `equals=true`. For an action-only parent
with a `run` action and children named `all` and `sink`, the route declaration is:

```json
{"edge":"allow","source":{"child":"$entry","port":"run"},
 "target":{"child":"sink","port":"run"},
 "gate":{"source":{"child":"all","port":"value"},"equals":true}}
```

Give the parent only the action/output declarations this scenario needs, with
`exposed={}` and no output port requiring a conditional sink result. A false
route can then complete without any child result. The required behavior is one
sink child after a separate deliberate parent Run at amount 8, then none after a
revision-checked state change to 12, while the historical All decision stays true.
The test counts actual child slots and executions and checks a single append of
`b'allowed\n'`.

Existing string compositions remain unchanged. An explicit `encode_json` adapter
is optional when a downstream gate deliberately expects text; it is not needed
for a boolean equality gate. Retaining and reopening logical decisions remains
independent of action routing.

This uses the existing Runtime equality gate and makes no short-circuit
input-resolution, provider, browser or new routing guarantee. All/Any validate
every resolved operand even after a decisive value.

## Refusal, correction and verification

A falsely declared boolean producer returning `1` or null fails Runtime output
validation before a logical occurrence is accepted. Wrong tags and missing Not
input likewise refuse at their existing boundaries. Preview refusals change no
SQLite records or sink bytes. A well-shaped rejected command can retain a
rejected receipt and command reservation; that is separate from an execution.
Malformed command envelopes can fail before reservation. After a refusal, correct
producer state with `state.compare_set` and its current revision, or correct the
request/settings through public commands, then submit a fresh command ID.

Reading saved output or replaying the exact accepted command does not evaluate
again or produce another occurrence/effect. A retained rejected command also
replays its original refusal after correction. Changed reuse of a reserved ID
is `command_conflict`. Source digest and installed artifact mismatches refuse
publication; supply the correct Code and a fresh ID. Never rewrite earlier
success/refusal evidence to recover.

Build a wheel into a task-owned temporary directory, install it with
`pip install --no-index --no-deps --target <isolated-target> <wheel>`, and put
only that target on `PYTHONPATH`. Never install into shared dependencies. Run:

```powershell
python -B -m pytest tests/test_logic_nodes.py tests/test_math_nodes.py tests/test_node_library.py tests/test_definitions.py tests/test_runtime.py -q -p no:cacheprovider
```

The logic suite verifies installed source bytes and wheel identity, literal
truth tables, strict envelopes/counts, real FileStore captures, complete SQLite
preview preimages, ordered revision evidence, correction, reopen/replay and
independent filesystem effects. Existing consumer suites remain unedited.
