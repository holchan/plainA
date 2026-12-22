# plainA

plainA is a standalone node canvas and workspace project. It owns workspace
persistence, files and archives, generic nodes and ports, triggers, concurrent
execution and queue policies, browser UI, tabs and telemetry. Programs and their
operations should be inspectable and editable through the same node model.

The current package includes persistent graph execution, File and archive
operations, explicit event triggers, queue planning and browser Text/output
components. The pure text operations can also be composed directly:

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

Run a persistent Text/Join/Output graph with [the graph example](docs/runtime.md),
work with [Files](docs/files.md) and [archives](docs/archives.md), or embed the
[browser components](docs/view-components.md). See [architecture](docs/architecture.md)
for ownership and limits. A complete browser canvas with tabs, integrated autosave,
a concurrent background scheduler and telemetry UI remains to be implemented.

## License

Copyright (C) 2026 Holchan Souza Gomes.

plainA is dual-licensed under **GNU Affero General Public License v3.0 only (`AGPL-3.0-only`)** (see [`LICENSE`](LICENSE)) and a **commercial license** for proprietary or closed-source use/SaaS deployment (see [`COMMERCIAL-LICENSE.md`](COMMERCIAL-LICENSE.md), contact `holchan@ufmg.br`). External contributions require agreeing to [`CLA.md`](CLA.md).
