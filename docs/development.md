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

The functions are ordinary reusable leaves for a forthcoming definition registry.
A registry exposing them must declare `{"behavior": "pure", "effects": []}`.
Join and template are stateless; their intended state declaration shape
is `{"schema": {"type": "object", "additionalProperties": false}, "initial": {}}`.
Text's editable draft belongs to a future instance's declared `{text: string}`
state and its independent revision. This function only preserves the resolved
value it receives; it owns no draft, capture or revision.

There is no registry/decorator or `execute(context, inputs)` adapter here. The
registry must bind ports, validated state, implementation source/artifact
identity and a leaf calling convention. This package does not define that
registration interface. Pure leaf declarations must not make an effectful
upstream producer implicitly executable.

Direct composition runs only the Text functions. Graph Play, editing through a
canvas, autosave, persistence, source-revision capture and delivery are not
implemented. Compatibility with a plainO harness has not been established.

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

See [architecture](architecture.md) for the package boundary and the workspace
capabilities that are not implemented yet.
