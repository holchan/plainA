# Developing plainA

## Install and run locally

From the root of a checkout or extracted source distribution, use CPython 3.13 or
later. The commands below use PowerShell and a local virtual environment; they
do not change shared Python. The build backend is pinned to setuptools 80.9.0;
the development extra pins pytest
9.1.1 and the same backend so distribution tests can build offline once installed.
Initial installation needs those packages available from your configured package
index or cache. No runtime dependencies are installed by plainA itself.

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install -e ".[dev]"
.venv/Scripts/python.exe -I -X utf8 examples/text.py
.venv/Scripts/python.exe -B -m pytest tests/test_text.py tests/test_package.py -q -p no:cacheprovider --basetemp .venv/test-tmp
```

On POSIX, use `.venv/bin/python` for the virtual-environment interpreter.
The example prints:

```text
Review request:
Preserve input order and exact whitespace.
Check empty inputs and Unicode: café / 東京.
```

Tests exit nonzero on failure. The package tests build a source distribution in a
temporary copy, build a wheel from the extracted distribution, install it without
dependencies or index access into a fresh virtual environment, then import and
exercise it from outside the checkout with Python isolated mode. They also run
the example against that installed wheel. Keep `--basetemp` dedicated to tests:
pytest replaces its contents. The example and tests make no model requests.

To build a wheel for a local consumer after the development install:

```powershell
.venv/Scripts/python.exe -m pip wheel --no-index --no-deps --no-build-isolation --wheel-dir .venv/wheels .
```

Install the resulting wheel by its actual path in the consumer's own isolated
environment. This is a local package boundary; nothing here publishes a release.

The complete regression suite requires an installed wheel's artifact identity;
source-only or editable imports do not satisfy its installed-runtime checks.
In your own local development environment, replace the editable install with the
built wheel before running it. Also install Node.js 22+ and a Chromium browser as
described in [browser checks](view-components.md#browser-checks):

```powershell
.venv/Scripts/python.exe -m pip install --no-index --no-deps --force-reinstall .venv/wheels/plaina-0.1.0-py3-none-any.whl
.venv/Scripts/python.exe -B -m pytest tests -q -p no:cacheprovider --basetemp .venv/full-test-tmp
node --test tests/browser/test_components.mjs
```

The Python suite includes browser checks against installed wheel assets. Package
checks import every shipped Python module, compare installed runtime dependency
metadata to the project declaration, run `pip check`, and exercise graph preview,
explicit Play, command replay and archive/File persistence in isolated processes.
They install only into their own temporary environment. A missing browser is a
failed prerequisite, not a passing skip. When using a shared dependency environment,
never install this project into it: install the wheel with `pip install --target` into a
dedicated temporary directory and set `PYTHONPATH` to that directory for the test
run instead. Keep packaging installations and test scratch directories separate.

## Text operations

Import functions from `plaina.text`. These editable Python leaves have no mutable
module state, I/O, implicit resolution or conversion. They accept already resolved
strings and return strings. They neither trim whitespace nor normalize Unicode,
line endings or embedded nulls.

| Function | Behavior |
| --- | --- |
| `text(value="")` | Return the supplied string unchanged. |
| `join(parts, separator="")` | Join an ordered sequence of strings in its given order. Preserve duplicates and empty elements; an empty sequence returns `""`. |
| `template(pattern, values)` | Substitute `$name` or `${name}` once, with `$$` for a literal dollar. Names are case-sensitive ASCII identifiers: letters or underscore first, then letters, digits or underscore. |

`join` accepts sequences such as lists and tuples. It rejects a bare string/bytes,
sets, mappings and one-shot iterators deliberately, so validation cannot consume
and silently lose selected inputs. It validates without making another list of
the input references, then uses Python's string join. The caller owns its sequence
and must not mutate it during the call. Output storage grows with the resulting
text; this is an in-memory operation, not a bounded stream.

`template` accepts a mapping of names to strings, including a read-only mapping.
Unused values are permitted and validated. Substituted text is never expanded
again or evaluated as code. Braces without a dollar are literal text.

Wrong parameter types raise `TypeError`. Malformed template syntax, invalid names
or missing substitutions raise `ValueError`; values are never silently coerced or
left unresolved. For example, `template("${body}", {})` fails; supply `body`, or
write `$${body}` to request literal `${body}`. Errors do not include input text.

## Definition boundary and current limits

The functions remain ordinary reusable leaves. `plaina.definitions.text_definition`
provides node declarations for Text, Join and Template with pure behavior and no
effects. Join and Template have empty state; each placed Text instance owns its
independent `{text: string}` state and revision. The direct `text` function only
preserves the resolved string it receives.

Use `text_definition(code, operation="template")` with the same retained `text.py`
source capture and source/artifact digest pin used for Text and Join. Publication
through `definition.put` verifies the capture before accepting the declaration;
`load_leaf` adapts the retained `plaina.text.template` implementation to the ordinary
Runtime leaf interface. It does not introduce another executor or a node registry.

Template declares these value ports, each with cardinality `one`:

| Port | Direction | Tagged value envelope |
| --- | --- | --- |
| `pattern` | Input | `{"kind": "text", "value": "Review: ${body}"}` |
| `values` | Input | `{"kind": "json", "value": {"body": "Check order."}}` |
| `value` | Output | `{"kind": "text", "value": "Review: Check order."}` |

Both envelopes require exactly `kind` and `value`. The `values` payload must be a
JSON object whose members are all strings, including unused members. Supply inputs
through connected ports with matching declared schemas, or place their tagged
envelopes under the instance settings keys `pattern` and `values`. Ordinary
bindings take precedence over settings. There are no implicit input defaults.

For example, create the three declarations using a retained `code` pin:

```python
text_body = text_definition(code)
template_body = text_definition(code, operation="template")
join_body = text_definition(code, operation="join")
```

Publish each body through `definition.put`. Place a Text with initial state
`{"text": "Review: ${body}\r\n"}`, a Template with
settings `{"values": {"kind": "json", "value": {"body": "Check order."}}}`, and a
Join. Connect Text `value` to Template `pattern`, then Template `value` to Join
`parts` at order 0. Connect another Text containing `"Ready."` to Join `parts` at
order 1. With Join's default empty separator, current evaluation returns exactly
`"Review: Check order.\r\nReady."`. Connect Join `value` to an explicit output
sink's text input as in `examples/graph.py`; only an explicit `execution.submit`
on the sink's action port writes output. Publishing, placing, connecting and
evaluating create no execution records or sink effects.

### Retain an explicit text result

New Text, Join and Template declarations append a `run` input after their value
ports. It has mode `action`, cardinality `one` and schema `{"type": "null"}`.
Their behavior stays `pure` with no effects. Submit `run` through the ordinary
`execution.submit` command to retain an occurrence and its output. Join retains
its ordered consumed parts; Template retains its consumed pattern and values;
Text output identifies the state revision actually read. This action does not
activate downstream nodes, refresh sources or write a sink. A connected sink
still needs its own explicit submission.

Current evaluation is a preview, not a saved occurrence. A locally accepted
receipt means an occurrence was admitted; inspect its status before treating its
output as successful. A well-typed Template can be accepted and then fail with
sanitized `invalid_result` and null outputs for a missing name or malformed
placeholder. Missing required inputs, wrong tagged types and explicit overrides
of Join's many input are refused before admission. Output budget failures never
publish a truncated successful result. Correct inputs through state editing or
graph commands and submit a fresh command ID to recover; earlier evidence stays
readable. State is observed at its existing consumption boundary, not frozen at
initial command acceptance.

The caller owns command IDs: keep the original request to reconcile/replay it.
Replaying that ID returns its original receipt without executing again; using it
for a different request returns `command_conflict`. Deliberately capturing a later
value requires a new ID.

Run this example from a scratch directory with an installed wheel and a new
`capture-demo` workspace. Its fixed IDs identify the individual caller requests;
the assertions check the retained output after a real close/reopen.

<!-- text-capture-example -->
```python
import hashlib
import importlib
from pathlib import Path

from plaina.definitions import text_definition
from plaina.runtime import open_workspace


def invoke(runtime, command_id, operation, args):
    receipt = runtime.invoke({"id": command_id, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt["refs"]


with open_workspace("capture-demo") as runtime:
    root = invoke(runtime, "create-page", "composition.create", {"name": "Notes"})["composition"]
    source = Path(importlib.import_module("plaina.text").__file__).resolve()
    file = invoke(runtime, "reference-code", "file.reference", {"owner": root, "path": str(source)})["file"]
    capture = invoke(runtime, "capture-code", "source.capture", {"file": file})["capture"]
    code = {"source": capture, "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "plaina.text:text"}
    assert code["artifact_sha256"] is not None
    ref = invoke(runtime, "publish-text", "definition.put", {"body": text_definition(code)})["definition"]
    declaration = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}
    node = invoke(runtime, "place-text", "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": [
            {"kind": "add", "child": {"key": "note", "definition": declaration, "settings": {}}}]})["note"]
    invoke(runtime, "edit-text", "state.compare_set", {"instance": node,
        "expected_revision": "s0", "value": {"text": "Review café\r\n"}})
    assert runtime.evaluate({"node": node, "port": "value"})["value"] == {
        "kind": "text", "value": "Review café\r\n"}
    request = {"id": "retain-note", "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "expected_definition": declaration["revision"],
        "inputs": {}, "parent": None}}
    receipt = runtime.invoke(request)
    assert receipt["error"] is None
    execution = receipt["refs"]["execution"]
    assert runtime.inspect(execution)["body"]["status"] == "succeeded"
    output_request = {"kind": "execution_output", "execution": execution, "port": "value"}
    original = runtime.read(output_request)
    assert original["value"] == {"kind": "text", "value": "Review café\r\n"}

with open_workspace("capture-demo") as runtime:
    assert runtime.read(output_request) == original
    assert runtime.invoke(request) == receipt
```
<!-- /text-capture-example -->

Previously stored value-only declarations remain unchanged, preview normally and
refuse direct `run` submission with `missing_port`. Publish a new factory
declaration, then explicitly adopt it using `graph.edit` with the composition's
current `expected_revision` and an edit of the form
`{"kind": "adopt", "child": "note", "definition": declaration}`. Adoption keeps
the same instance and compatible Text state; old definitions and historical
results remain intact. Nothing migrates automatically. These capture, failure,
adoption and example behaviors are exercised in `tests/test_text_capture.py`.

Template preserves Unicode and CR/LF bytes when encoded as UTF-8. Replacement text
such as `${another_name}` stays literal after one substitution. Missing or
case-mismatched names, malformed placeholders and invalid identifiers (even unused
ones) return sanitized `invalid_result` errors. Missing inputs return `missing_port`;
malformed tagged values or wrong declared types are refused by Runtime validation
without conversion. No result is published and downstream sink admission fails.
Correct a connected Text through `state.compare_set`, or connect valid inputs to
replace missing/invalid settings, then submit a new explicit command occurrence.
Replaying the rejected command ID returns its original refusal.

A successful sink submission retains the consumed text and source observations.
Later Text state edits change current evaluation while the original output and its
observed revisions remain unchanged. After reopening the workspace, the original
output remains readable; replaying its command returns the original receipt
without writing again. A refused source digest does not replace an accepted
definition or invalidate the existing graph. These boundaries are exercised by
`tests/test_template_node.py` using FileStore captures and a real workspace.

The runtime binds declared ports, validated state and captured implementation
source/artifact identity to its `execute(context, inputs)` leaf convention.
See [graph execution](runtime.md) and `examples/graph.py` for publication, placement,
preview and explicit Play. A pure value read never implicitly plays an effectful
upstream producer. A complete browser canvas and integrated autosave remain
unimplemented; the [browser views](view-components.md) require host operations.

### Retained Python module initialization

Retained Python uses the same `execute(context, inputs)` interface as other
leaves. Publication verifies the captured source and digest; publication and
placement do not execute it. An explicit current evaluation or submitted run
initializes the module on first use. Before executing source, the loader registers
its module in `sys.modules` under a name derived from the source and artifact
digests. This supports defining-module inspection and ordinary decorators,
including dataclasses with postponed annotations:

```python
from __future__ import annotations
from dataclasses import asdict, dataclass
import sys
from typing import ClassVar


@dataclass
class Parcel:
    name: str
    count: int
    unit: ClassVar[str] = "pieces"


def execute(context, inputs):
    assert sys.modules[__name__].Parcel is Parcel
    return {"value": {"kind": "json", "value": asdict(Parcel("bolts", 3))}}
```

Declare a JSON value output named `value`; this example returns
`{"kind": "json", "value": {"name": "bolts", "count": 3}}`. The `ClassVar` is
excluded from instance fields. Declare a `run` action input for direct submission.
Only a fully initialized module enters the successful loader cache. Loader locking
serializes concurrent first loads; later evaluations and placements using the same
source/artifact digests share that module and its globals within the interpreter.
Declared state cells remain independently owned by each placed instance.

If initialization raises, the loader removes its attempted registration only if
that entry still points to its module, restoring a prior entry when present.
Unrelated modules and a registration replaced by authored code are left alone.
The failed module never enters the successful cache. Ordinary initialization
exceptions follow Runtime's existing sanitized error path without publishing
successful output. That evaluation does not retry initialization;
a later, separately requested evaluation may try again after the cause is fixed.

Python leaves are trusted code, not a sandbox; they can also terminate the host.
Imports, filesystem writes and other
initialization effects are not rolled back on failure, and may recur on a later
attempt. Keep consequential work in an explicitly activated leaf and reconcile
unknown outcomes before repeating it. A fresh interpreter has a fresh module
lifetime. Reopening a workspace or reading saved execution output does not import
the leaf; explicitly evaluating it initializes it again in that interpreter.

## Compose and extend Text operations

Call the functions from your own Python code to compose reusable behavior. For
example, this function formats a review request without sending it:

```python
from plaina.text import join, template, text


def review_request(instructions: str, checks: str) -> str:
    body = join((text(instructions), text(checks)), separator="\n")
    return template("Review request:\n${body}", {"body": body})


print(review_request("Preserve order.", "Check empty inputs."))
```

This prints three lines: `Review request:`, `Preserve order.` and
`Check empty inputs.`. Save it as a Python file and run it with the interpreter
from the environment where you installed plainA. Your calling code owns any draft,
storage or delivery; these functions only transform the supplied strings.

To change the leaves themselves, the source distribution includes
[their implementation](../src/plaina/text.py),
[behavior tests](../tests/test_text.py) and a
[runnable example](../examples/text.py). With the editable install above, source
edits are used on the next Python invocation. Run the Text and package checks above
after changing behavior, and keep examples consistent with the public signatures
and errors. A consumer installed from a wheel needs a rebuilt and reinstalled
wheel to use those edits.

See [architecture](architecture.md) for the package boundary, implemented workspace
capabilities and remaining product work.
