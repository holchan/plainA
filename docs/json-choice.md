# Choose a complete JSON request

Use `plaina.json_choice` to select one complete supplied value from a typed
boolean decision. For example, connect an existing GreaterEqual comparison
(`left=8`, `right=5`) to Choice's `condition`, and two independent editable
Text → Decode JSON chains to `when_true` and `when_false`:

```text
{"prompt":"Review","options":{"temperature":-0.0}}
{"prompt":"Hold","options":{"temperature":1}}
```

Choice returns the complete Review request. Connect its `value` to the existing
Select node with path `["prompt"]` to obtain `"Review"`, or to Encode JSON to
obtain `{"options":{"temperature":-0.0},"prompt":"Review"}`. Runtime's
ordinary retained JSON representation orders object keys. Change the numeric
producer's state to `3` through revision-checked `state.compare_set`: fresh
previews and new explicit runs choose the complete Hold request and `"Hold"`.
Each Text producer can be edited independently through the same state command.

## Values and declaration

```python
from plaina.json_choice import choose_value, choice_definition

assert choose_value(True, {"prompt": "Review", "temperature": 0}, None) == {
    "prompt": "Review", "temperature": 0}
assert choose_value(False, {"prompt": "Review", "temperature": 0}, None) is None
assert choose_value(False, None, False) is False
```

`condition` must be a built-in `bool`; numbers, strings and subclasses are
refused without truthiness conversion. Both branches may contain any supported
built-in JSON value: null, boolean, finite integer/float, strict Unicode string,
list or string-keyed object. Integer/float distinctions and floating zero signs
survive selection. Containers are detached from the caller and from repeated
nested aliases. References, path-looking keys and request fields are opaque
data: selection performs no reference reads, path evaluation, merging or fallback.
Unsupported types, cycles and nonfinite values refuse the whole request.

`choice_definition(code)` detaches the supplied ordinary retained Code record
and chooses `execute_choose`. It declares empty object state, no defaults,
`behavior="pure"`, `effects=[]`, three required single value inputs, one single
`value` output and one `run` action with null schema. `condition` uses exactly
the tagged-boolean schema returned by the existing math comparison. By default both
branches and the output use the generic tagged-JSON schema used by Decode,
Select and Encode JSON. Runtime passes inputs as Observations:

```text
condition:  {value: {kind: "json", value: true}, sources: [...]}
when_true:  {value: {kind: "json", value: <complete JSON>}, sources: [...]}
when_false: {value: {kind: "json", value: <complete JSON>}, sources: [...]}
```

The leaf returns `{value: {kind: "json", value: <selected complete JSON>}}`.
Runtime retains ordered consumed Observations for **all three** inputs and
inherits their source evidence in the output. Preview inheritance follows declared
port order; persisted runs inherit from the existing canonical input-map order
(`condition`, `when_false`, `when_true`). Each input's source list stays ordered.
Construction and evaluation grant
no conditional-execution or lazy-input guarantee: Runtime eagerly resolves both
ordinary value inputs. An invalid unchosen Decode JSON producer can therefore
refuse admission before Choice runs. This is value composition; action gates,
current authorization and deliberate submission of an effectful consumer remain
separate responsibilities. Connecting, editing or previewing submits neither branch.

## Budgets and refusals

The complete combined request
`{"condition": condition, "when_true": when_true, "when_false": when_false}`
is validated and detached **before** selection using public
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. UTF-8 bytes include
compact JSON punctuation and escaping; the request object counts toward depth
and its keys count as value occurrences. Both branches share these budgets even
when each branch fits individually. The complete tagged result
`{"kind":"json","value":...}` uses the same inclusive limits. The larger
request envelope can make a result unreachable even when that result alone fits.
Ordinary Runtime Value/Observation validation and retention limits still apply.

Failures use fixed payload-free `invalid_command`, `invalid_utf8` or `size_limit`
errors with message `JSON value choice rejected the request`. Missing/wrong
tagged inputs and a schema-invalid condition are real pre-admission refusals;
they create no occurrence. Valid tagged inputs whose aggregate exceeds the
leaf budget can be admitted and then fail: inspect the occurrence for `failed`,
the consumed inputs, the error and null outputs. An accepted receipt alone does
not establish successful transformation.

## Capture, run, read and correct

1. Use an installed wheel and require a non-null
   `runtime.describe()["artifact_sha256"]`. Capture that installation's
   `json_choice.py` bytes through an ordinary FileStore `file.create` and
   `source.capture`. Form Code from the capture, its actual SHA256, the installed
   artifact SHA256 and an entrypoint placeholder. `definition.put` verifies the
   source/digest/artifact; neither the constructor nor a preview publishes work.
2. Publish `choice_definition(code)` with `definition.put`; place and wire it
   using revision-checked `graph.edit`. Use `evaluate` for fresh current values.
   Both branches' current state and definition revisions are consumed. Connected
   consumers remain inactive.
3. Deliberately invoke `execution.submit` targeting Choice's `run`, with the
   current `expected_definition`, `inputs={}`, `parent=None` and a new command
   ID. Inspect its execution and require `status="succeeded"` and exact output.
   Each separate run retains its own occurrence, captured definition/code
   identity and ordered consumed source revisions.
4. Read saved output with
   `runtime.read({"kind":"execution_output", "execution": receipt["refs"]["execution"], "port":"value"})`.
   Close the workspace and reopen it with `open_workspace` at the same path:
   original output and consumed evidence remain exact despite later edits.
   Saved-output reads and replay of the identical accepted command do not
   reevaluate upstream/transformation nodes or create occurrences/effects.
   Reusing its ID with different arguments returns `command_conflict`.
5. After a failure, correct producer state with `state.compare_set` using its
   actual `expected_revision`, preview the correction, and submit with a **fresh**
   command ID. The old failed occurrence and its null outputs remain evidence;
   replaying its command does not retry the transformation.

## Choose a retained job for Inspect

Take the **whole** Value type from the published Inspect definition. Given its
definition Ref and the captured Code records for `saved_outputs` and `json_choice`:

```python
from plaina.definitions import ports
from plaina.json_choice import choice_definition
from plaina.saved_outputs import saved_output_definition

prior = ports(runtime.inspect(inspect_ref)["body"])["prior"]["type"]
reader = saved_output_definition(reader_code, "json", value_schema=prior)
choice = choice_definition(choice_code, value_schema=prior)
```

`value_schema` must be a supported closed object schema requiring exactly
`kind` (constant `"json"`) and `value`. Do not pass just the payload schema.
Choice copies it independently to `when_true`, `when_false` and `value`,
including local `$defs` and `$ref`. This does not change graph compatibility,
the boolean input, or the shared size limits. References must target supported
subschema locations, not a schema map or literal data inside `const`/`enum`.

Publish both definitions. Place two instances of the reader with `request`
values `{"execution": first_ref, "port": "evidence"}` and
`{"execution": second_ref, "port": "evidence"}` as tagged JSON. Connect their
`value` ports through one pure record check each to `when_true` and `when_false`
respectively, and Choice's `value` to `Inspect.prior`. Supply a tagged boolean to `condition`.
With false, evaluate
Choice alone: the result contains the second original request and native handle,
but its sources cover **both** histories. Neither job is started or inspected.
A missing port, scalar, missing request or missing native handle from the first
reader must block preview and Inspect admission. The published `Inspect.prior`
type only requires an object; typed readers and Choice alone do **not** validate
the full lifecycle record. Capture this ordinary check as authored Python:

```python
from plaina.api import ApiError
from plaina.external_operations import ExternalOperation

def execute(context, inputs):
    description = inputs["description"]["value"]["value"]
    class RecordedDescription:
        def describe(self, operation_id):
            return description
        def invoke(self, request):
            raise ApiError("unsupported_operation", "Record validation cannot dispatch")
        inspect = cancel = invoke
    operation = ExternalOperation(RecordedDescription(), description["operation_id"])
    record = inputs["prior"]["value"]["value"]
    operation.as_observation(record)
    if record["native"]["handle"] is None:
        raise ApiError("missing_reference", "Retained job needs a native handle")
    return {"value": inputs["prior"]}
```

Declare each check with single value inputs `prior` and `description`, output
`value`, all with the exact `prior` type above, empty closed state, and
`execution={"behavior":"pure","effects":[]}`. Default `description` to the
tagged JSON description retained in the original Invoke definition's
`defaults.binding.value.description`, **not** a newly selected provider.
`RecordedDescription` returns captured metadata and refuses all dispatch methods;
it performs no capability lookup. `as_observation` validates
the complete request/native record and identities without contacting a provider.
Return the original Observation unchanged to retain both histories. Eager
resolution checks both jobs even when one is unselected. Correct a refused
reader selection before trying again; generic Choice still accepts JSON objects
without imposing this workflow's lifecycle policy.

Close the unconfigured host before reopening with the matching provider.
Submit **Inspect**, not Invoke, once. Its retained `inputs.prior` preserves the
decision; read that execution's `evidence` for the provider's new observation.
Changing the condition to true now previews the first job without changing the
saved result. Replaying the identical submission ID and arguments returns the
original receipt. A matching wire type does not authorize a different provider;
check execution status and reconcile any unknown dispatch rather than retrying.

## Verification from an isolated wheel

Build a temporary copy of this checkout's `src`, `pyproject.toml`, `README.md`
and `MANIFEST.in`, with the declared setuptools backend available. Use
`python -I -m pip wheel --no-index --no-deps --no-build-isolation --wheel-dir <wheels> <copy>`,
then `python -I -m pip install --no-index --no-deps --no-compile --target <target> <wheel>`.
Keep all build/install directories task-owned; do not install into a shared
dependency cache. Set `PYTHONPATH` to that target and optionally set
`PLAINA_CHOICE_WHEEL` to the actual wheel path for an independent artifact check.
From the checkout, using the configured Python interpreter, run:

```text
python -B -m pytest tests/test_workflow_prior_choice.py tests/test_saved_output_schema_wire.py tests/test_json_choice.py tests/test_math_nodes.py tests/test_node_library.py tests/test_definitions.py tests/test_serialization.py -q -p no:cacheprovider
```

The choice suite requires installed imports, compares their bytes independently
to candidate source, uses real captured leaves and SQLite persistence, verifies
read-only database preimages and scratch sink bytes, and exercises a separate
deliberate sink run to establish the connected sink's effect capability.
