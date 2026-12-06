# plainA

plainA is being built as a workspace where reusable nodes can be connected into
programs. Its goal is to let you inspect and change both a program and the
operations inside it. plainO will use plainA to build an inspectable conversational
assistant; plainA also serves programs that do not use an assistant.

The current Python package provides three pure text operations: preserve a text
value, join ordered text inputs, and fill a template. You can compose them directly:

```python
from plaina.text import join, template, text

body = join((text("Preserve order."), text("Check failure cases.")), "\n")
request = template("Review request:\n${body}", {"body": body})
```

This produces:

```text
Review request:
Preserve order.
Check failure cases.
```

The package requires Python 3.13 or later and has no runtime dependencies.
For local installation, a runnable example, API details and tests, follow
[development instructions](docs/development.md).

A canvas, graph execution, Play, autosave, workspace persistence and a conversational
harness are not implemented in this package yet.
