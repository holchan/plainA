# Select events and explicitly trigger a node

`plaina.events` selects raw change hints and offers one synchronous explicit
tick. Opening, editing, inspecting, projecting, matching and previewing submit
no work. A caller supplies both selected sources and exact authorized commands.
There is no polling loop, background process or automatic continuation.

## Run the example

Use Python 3.13+ with an installed wheel containing `plaina.events`, the pinned
core, Text and File modules. From the repository root:

```powershell
python examples/events.py ./scratch-events
python examples/events.py ./scratch-events --edit alpha
python examples/events.py ./scratch-events --tick p1
python examples/events.py ./scratch-events --tick p1
python examples/events.py ./scratch-events --edit beta
python examples/events.py ./scratch-events --tick p2
```

The first two commands create no `output.txt`. The next two leave exactly one
`alpha` line. Editing beta adds no line; the final explicit tick appends beta.
Each command starts a fresh process. A new occurrence requires a caller-chosen
identity and a matching current hint. A tick without one may only advance the
cursor. A receipt acknowledges submission; inspect the referenced execution and
read its saved output to establish the outcome.

The example creates ordinary Text, Output, Select, Match, Project, Inspector and
Tick instances through public commands. Opening their definitions shows the
actual Python entrypoints, retained source capture/digest, installed wheel hash,
ports, effect declaration and state schema. Output is a trusted native Python
local sink. Tick is a native library boundary exposed as an explicit leaf;
its dynamic root submissions are **not** declared composition child routes or
charged as runtime descendants. It does not claim graph scheduler acceptance.

## Selection and current truth

`match(event, selector)`, `project(event, fields)` and `select(batch, selector)`
are pure functions. A selector has unique exact `refs` and `kinds`, both nonempty.
There is no wildcard, executable predicate or implicit target discovery.
Projection accepts unique names from `ref`, `revision`, `kind`, `command_id` and
returns detached raw values. Recovery hints may have `command_id=null`.
Selection preserves raw hint order, duplicates, cursor and reset flag; it never
fabricates an occurrence or rewrites the input.

`event_definition(code, operation)` declares `select`, `match`, `project`,
`inspect` or `tick` using the ordinary `execute(context, inputs) -> outputs` ABI.
Inputs are tagged JSON Values in Observations. The three pure leaves return a
JSON Value on `value`. Inspector declares `read/local_read`, accepts `ref`, and
returns the public snapshot without evaluating the inspected producer. Tick
has an explicit `run` action and JSON `request` input. Its conservative effects
are `local_read`, `local_commit`, `inference`; only those closed runtime effect
kinds are supported. Installed event source must match the retained declaration
digest, and the runtime enforces its installed artifact binding.

The tick request is:

```python
request = {
    "selector": {"refs": [text_ref], "kinds": ["state"]},
    "authorizations": [{
        "source": text_ref,
        "command": {
            "id": "output-occurrence-1",
            "op": "execution.submit",
            "args": {
                "target": {"node": output_ref, "port": "run"},
                "expected_definition": output_definition_revision,
                "inputs": {}, "parent": None,
            },
        },
    }],
    "bounds": {"milliseconds": 30000},
}
```

The same implementation can be called directly as
`tick(runtime, owner_ref, selector, authorizations, bounds=...)`. The owner must
have `STATE_SCHEMA` and `initial_state()` in its ordinary declared state cell.
Use the Tick instance as its owner when executing through a node. No private
Runtime, FileStore, transport or persistent manager is created.

A tick first checks the exact interface pin and required command capabilities,
calls `changes(cursor, limit)` once, then reinspects selected refs. State
and graph hints compare against their corresponding cell revisions, rather than
the general object revision. Stale hints cannot authorize a submission. Before
each fresh submission, the adapter reinspects the source and target definition.
A source changed since inspection is ignored; a changed target definition
refuses with `conflict`. The runtime validates action ports and submission
inputs. These separate reads do not make source checking and target execution
an atomic transaction. Runtime input resolution still reads at consumption.

Reset reinspects **all** selected refs and records the returned cursor without
submitting anything, even if the reset response carries hints. Absent or
truncated hints never mean a known source, attempt or effect disappeared.
Observations merge into the owner cell; the adapter does not infer deletions,
historical replay obligations or durable wake delivery from the hint stream.

## State, dedupe and failure windows

The caller owns one version-1 cell containing `cursor`, bounded `observed`
reference/revision stamps and a `commands` map. A command record contains its
full-command SHA256 fingerprint, status and nullable receipt. IDs come from
the caller, never from event order, cursor or a guessed occurrence count.
Changing the contents of an existing identity gives `command_conflict`.

Each fresh attempt crosses these **separate commits**:

1. CAS the cursor and merged observations. This records inspection only.
2. CAS a `pending` command fingerprint before calling `invoke`.
3. Invoke the exact authorized `execution.submit` command once.
4. CAS its accepted/rejected receipt into the same cell.

A CAS conflict stops; there is no blind overwrite or internal retry. Accepted,
rejected and pending IDs all fence later tick submissions, including duplicate
or reordered hints. Accepted does not mean the target succeeded. Another owner
cell is another dedupe scope; this is not a global or remote exactly-once claim.
Callers must preserve the cell and identities across reopen. The ledger never
silently evicts entries. Do not clear it to retry an unknown effect.

Crash windows remain visible:

- After cursor commit but before pending: an opportunity may be lost. There is
  no durable schedule; inspect current truth and deliberately authorize any
  further occurrence. Cursor advancement never proves work was submitted.
- After pending but before/while invoking: the command may be unsubmitted,
  accepted, completed, or unknown. Reopen and later ticks do not retry it.
- After invoke but before receipt commit: the target may already have acted.
  `reconcile_required` leaves pending; inspect actual executions and the sink.
- After receipt commit: a later deadline/error can still interrupt the outer
  tick. The persisted command record and target execution remain authoritative.

To demonstrate the post-effect crash on a fresh scratch workspace:

```powershell
python examples/events.py ./scratch-events-crash --edit before-crash
python examples/events.py ./scratch-events-crash --tick c1 --crash
python examples/events.py ./scratch-events-crash
```

The crash command exits 23 after flushing one sink line. Reopening prints a
pending command and adds no line. The runtime marks unfinished executions
interrupted/unknown. Use `inspect`, bounded `changes`, and
`read(execution_output)` for succeeded executions to reconcile with independently
observed effects. Pending records intentionally do not contain a fabricated
execution ref when no acknowledgement was observed. There is no automatic
resume, atomic schedule/wake or safe automatic retry of an unknown consequence.

## Bounds and recursion

| Bound | Default | Ceiling |
| --- | ---: | ---: |
| Change hints per tick | 64 | 64 |
| Authorized commands per tick | 16 | 32 |
| Cumulative encoded JSON bytes | 262,144 | 1,048,576 |
| Admission deadline, milliseconds | 1,000 | 30,000 |
| Synchronous nested tick depth | 1 | 4 |

The example and filesystem tests explicitly choose 30 seconds for durable local
I/O. Tests of deadline refusal use an injected monotonic clock. Bounds must be
positive integers. Pure selection separately limits batches to 64 hints and
262,144 encoded bytes. The cell has at most 64 observed refs, 128 command records
and 65,536 encoded bytes; capacity exhaustion is an explicit refusal.

Byte accounting includes requests and boundary results; it cannot prevent an
untrusted boundary from allocating an oversized response before returning it.
Time checks stop new admission between synchronous calls. Already dispatched
Python, filesystem or inference work cannot be forcibly interrupted. There is
no hard wall-time, Python sandbox or descendant-wide budget claim.

Selected refs must exclude the owner, active ancestor owners and every authorized
target. A target may not be an active owner. Reentering the same owner refuses;
the foreground depth guard also bounds cross-owner synchronous recursion.
The guard is shared by the installed library and captured leaves. Future
explicit calls are separate occurrences; these protections are not a durable
cross-process cycle detector. Ordinary runtime action graphs retain their own
acyclic declaration checks.

## Verification and source bindings

Run against the installed assembled wheel, without sibling source imports:

```powershell
python -m pytest tests/test_events.py -q
```

The suite uses an independent fake world with **no effect idempotency** to count
actual target invokes, alongside real public-runtime/File/Text tests and a
fresh-process crash/reopen sink witness. Fake tests are unit evidence; the real
checks are installed disposable-assembly/native-library evidence. This slice
does not qualify a merged plainA/plainO pair, browser actions, live inference,
streams, external writes, Work/wake, interrupt/resume, multi-owner transactions
or cross-owner draft clearing.

This candidate starts from `64bf691c8fc12185176c16e43641b556878e6b0e`.
For a disposable source assembly, extract `src/`, `pyproject.toml` and `README.md`
from these exact commits, then overlay this candidate's `src/plaina/events.py`:

| Component | Commit |
| --- | --- |
| Core | `f95e102aa6d83034adb89fab0897ae4f52160c0a` |
| Package/Text | `81449a00b65ca14216f10a031326c178efa7358f` |
| File | `e5e23aca2c6faf4b20c64bd459bdb80119b1224a` |

Build/install that assembly in a task-local venv with setuptools 80.9.0 and
pytest 9.1.1, using `python -m pip wheel --no-build-isolation --no-deps` and
`python -m pip install --no-deps <wheel>`. Keep source pins, wheel SHA256 and
first failures in local evidence. This assembly is not a reviewed merged tree;
the original package and File pins have separate correction/review work pending. No package
metadata or exports are changed here; the package owner must include the new
module in the eventual qualified artifact. Import it as `plaina.events`.

The accepted ABI is `plaina.local/1`, interface SHA256
`e30c041e48703339a64c84fc817d5ed79d9ce14004eb0f98ff8e048f7c88dfa3`.
Engineering's minimal-public-contract `contract-delta.md`, `examples.json` and
`acceptance.json` distinguish the accepted bounded seam from unrun product
witnesses; the independent public-seam rereview is SHA256
`bfe57d72c52cdf44a36d34603f5b38dab0e69f63eb82699b989a6e880adf1ab3`.

Requirement provenance is Engineering's frozen `conversation.verbatim.json`
SHA256 `f99450d8e39045037c663fbc4c28cfe795cb7dbe70a7749aeb18ab4f62218146`:
M033/R028 explicitly asks for one node's observations to trigger another; M069
accepts available-versus-sent (R030) and requests selectable raw output (R050).
M069's rolling queues, clear-after-send and output storage/UI alternatives are
not implemented by this slice. The inherited requirement locator SHA256 is
`43b71937f78404434a1b220b759db541b707d0d7218925cca3b456dce7232f92`,
not wholesale accepted semantics. Those sources are provenance, never runtime
dependencies or packaged private conversation archives.
