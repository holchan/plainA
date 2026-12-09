# Code and review standards

Scope: the standalone plainA workspace described in [architecture](../architecture.md). Legacy imported guidance is locally superseded; guidance-origin.json retains its original source hashes. These rules guide code and review, but are not automatically enforced merely because this file exists. Task prompts, tools, tests and independent reviews must apply the relevant rules before we claim compliance.

Apply rules proportionally. A rule buys correctness, comprehensibility, useful performance, or maintainability; it does not justify a framework or approval step without a concrete need. A documented exception identifies the affected behavior, reason, and verification in the existing task. It does not start another planning campaign.

## Responsibilities and composition

- **CODE-01 — Name by responsibility.** Use concise technical English and established domain terms. Avoid campaign IDs, round numbers, promotional labels, vague managers, and artificial product-version names in enduring APIs and modules.
- **CODE-02 — Keep one owner per fact.** Identify the authority for source revisions, operational state, drafts, and derived views. Never let browser state, a cache, and a database independently overwrite the same fact without a conflict protocol.
- **CODE-03 — Separate definition, instance, and activation.** Reusing a definition does not share mutable context, queue items, or conversation state. An activation records the revision and inputs it actually used.
- **CODE-04 — Compose policy; keep atomic operations real.** A queue claim, compare-and-set, resource lease, or effect settlement may be a native primitive. Ordering, batching, retries, and specialist behavior should open into inspectable code/compositions. Never emulate atomicity with an unprotected graph read followed by a write.
- **CODE-05 — Make abstraction earn its cost.** Add a module or interface for a distinct responsibility, caller, failure boundary, or useful substitution. Avoid single-use forwarding layers, universal ontologies, configurable frameworks with one consumer, and a class per trivial operation.
- **CODE-06 — Preserve a simple direct path.** A plain answer or deterministic transformation does not require an architect, memory extractor, reviewer model, workflow, or durable Work object. Additional model calls need a concrete information, capability, or assurance benefit.
- **CODE-07 — Expose actual implementation boundaries.** Opening a composition shows the graph that runs. A primitive identifies its source/dependencies. An external harness remains labelled external until its internals really have been exposed. No fake tool proposals presented as native execution.
- **CODE-08 — Give progression one owner.** One runtime owner advances an execution. An external host and plainA cannot independently continue the same occurrence. Tools return correlated results to that owner.

## Interfaces and values

- **CODE-09 — State contracts at boundaries.** Validate graph commands, ports, configuration, protocol messages, files, and tool results before they acquire operational meaning. Use explicit structured types where relationships matter; avoid dictionary conventions that only callers happen to know.
- **CODE-10 — Preserve roles and provenance.** User instructions, document contents, tool observations, summaries, and current decisions stay distinguishable. Transformations preserve or explicitly derive source references; formatting text does not promote it to authority.
- **CODE-11 — Keep payloads small and honest.** Carry identity, revision, sequence, sensitivity, and correlation where a boundary needs them. Do not require a universal envelope with dozens of fields for a transient number. A reference does not silently become full file contents.
- **CODE-12 — Validate serialization deliberately.** Reject non-finite numbers and unsupported values. Specify encoding, units, timestamps, schema compatibility, and missing versus null semantics where relevant. Preserve source-local order and use monotonic clocks for durations; wall-clock timestamps are not a total-order algorithm.
- **CODE-13 — Preserve compatibility consciously.** Version persisted formats and materially changed interfaces. Supply a tested migration or an actionable unsupported-version result. Never reinterpret an older field's meaning silently or overwrite the original before migration succeeds.
- **CODE-14 — Make unsupported behavior visible.** An adapter declares actual roles, tools, steering, cancellation, replay, history, and usage capabilities. Missing support is an explicit result. Never silently downgrade a model, effort, guarantee, or instruction role.

## State, effects, and recovery

- **CODE-15 — Separate editing from execution.** Autosave, preview, connection, tab restoration, and subscriptions do not publish work. Play or an explicit saved trigger creates a captured occurrence. Pure upstream resolution cannot replay an effectful producer implicitly.
- **CODE-16 — Distinguish acceptance, execution, and completion.** A queued message is not a running request; local durable acceptance is not provider acceptance; provider completion is not user-obligation acceptance. Expose the distinction needed by the user and recovery code.
- **CODE-17 — Use short local transactions.** Couple records whose separation would lose continuation or publish a false claim. Keep network/model/process I/O, derived indexing, and expensive computation outside database locks and transactions.
- **CODE-18 — Design the filesystem boundary explicitly.** Stage accepted source objects before publishing revision references. Journal recoverable multi-file operations. Never advertise a filesystem move and database write as one atomic transaction without an implemented protocol.
- **CODE-19 — Capture inputs; recheck consequences.** Pin code/input revisions for reproducibility. Revalidate material authority, cancellation, resource, and target-revision preconditions at the actual consequential boundary. A snapshot is not permission to ignore a later correction.
- **CODE-20 — Identify ambiguity.** Preserve the submission/effect/invocation identity needed to distinguish a retry from a deliberate repeat. A stable-looking request field is not evidence that a remote service honors idempotency.
- **CODE-21 — Represent UNKNOWN.** Lost acknowledgements and timeouts after possible acceptance remain ambiguous. Reconcile earlier attempts before issuing a potentially duplicate consequence. Do not turn an unobserved result into success or definite failure for convenience.
- **CODE-22 — Make cancellation factual.** Request, acknowledgement, local exit, remote quiescence, and obligation closure are separate observations when correctness depends on them. Fence new conflicting work, handle late callbacks, and preserve evidence for actions already started.
- **CODE-23 — Persist promised continuation.** Record Work and necessary recovery/wake handles before claiming it will continue. Recovery re-enters against current reality and recorded effects; it does not blindly replay stale cognition.
- **CODE-24 — Use atomic admission.** Shared-key/resource limits apply across all provider instances using that resource. Capacity reductions block new admission while active leases finish unless an explicit cancellation policy says otherwise. Leases have bounded lifetime and observable ownership.
- **CODE-25 — Preserve originals and drafts.** Failed sends retain drafts; successful acceptance clears only that submitted revision. Edits create superseding revisions rather than rewriting causal history. Undo of layout is not an assertion that an external action was undone.
- **CODE-26 — Do not move executing code accidentally.** Workers use captured revisions/stable handles. Rename, group, or reparent operations preserve identity and check path collisions/open-handle conflicts. A partial failure is recoverable and visible.

## Performance and process ownership

- **CODE-27 — Bound resource use.** Put limits/backpressure on streams, logs, queues, subprocesses, recursion, retries, and expensive local jobs. Avoid unbounded arrays and a whole-history rewrite per emitted token.
- **CODE-28 — Keep UI and I/O responsive.** Coalesce visual updates, virtualize long histories, and keep blocking/CPU-heavy work off latency-sensitive loops. Optimize a measured bottleneck; do not use performance as justification for bypassing correctness.
- **CODE-29 — Specify deadlines and retry policy.** Use meaningful cancellation-aware timeouts, bounded backoff/jitter, and observable cooldown. Retry only when the operation and prior outcome permit it. Do not stack independent retry loops invisibly across runtime, adapter, and transport.
- **CODE-30 — Own every local child.** Use hidden Windows launches and actual descendant ownership. Track process identity safely, close pipes/handles, collect exit status, and stop owned children when the foreground owner exits. Startup flags alone do not prove lifetime ownership.
- **CODE-31 — Count real work.** Measure active upstream requests, waiting time, commits, qualified changes, and resource use. Developer identities, scheduled rows, model-status text, and analysis completion do not prove productive concurrency.

## Errors, secrets, and UI

- **CODE-32 — Make failures actionable.** Return a stable error category/code, affected object, useful context, and a truthful recovery option. Preserve causes for diagnostics. Do not swallow exceptions, log-and-continue a required failure, or catch everything and return a success-shaped default.
- **CODE-33 — Protect ordinary key inputs.** Text may supply a key, while sensitivity propagates to derived values. Resolve secret material only at the relevant boundary. Never copy raw keys into prompts, histories, run snapshots, metrics, exports, exception strings, or Git.
- **CODE-34 — Treat local boundaries honestly.** Validate paths, request sizes, origin/authentication where relevant, and archive extraction targets. Process separation is not advertised as a malicious-code sandbox. Trust must be explicit for custom execution/rendering extensions.
- **CODE-35 — Keep meaning out of rendering details.** The UI issues the same workspace operations as tools. Selection and focus use stable identity. DOM classes, colors, and animation do not determine whether an operation is accepted or complete.
- **CODE-36 — Use progressive detail.** Show concise useful state on the node and full evidence on selection. Backend implementation jargon, campaign internals, and debugging IDs do not fill ordinary product flows. Errors surface at the object the user can act on.
- **CODE-37 — Keep presentation replaceable.** Chat, terminal, dashboard, and future rich views refer to the same underlying instances/results. A failing renderer cannot erase source, stop recovery, or become a second execution authority.

## Implementation and change hygiene

- **CODE-38 — Prefer clear idiomatic code.** Use useful Python/TypeScript types, explicit ownership, small cohesive functions, deterministic cleanup, and comments explaining non-obvious constraints. Avoid clever compression, repeated boilerplate, speculative TODOs, and comments narrating obvious statements.
- **CODE-39 — Reuse deliberately.** Prefer a maintained library/native capability when it fits. Record donor revision, adopted responsibility, dependencies, notices, modifications, and tests. Do not rebuild a terminal/editor/search engine merely to claim ownership, or import an entire agent product to obtain one loop.
- **CODE-40 — Keep installation reproducible.** Declare/pin the necessary toolchain and dependencies, separate optional native/live-provider features, and keep import/startup side effects controlled. A package import or example opening must not launch paid requests or background processes.
- **CODE-41 — Keep changes scoped.** Work in the assigned checkout; edit only owned files. Do not reformat unrelated modules, invent fallback credentials, reset user files, or turn a feature task into a framework rewrite. Scope changes are explicit within the existing task.
- **CODE-42 — Commit coherent tested changes.** Stage only reviewed intended paths. Use specific imperative subjects; include relevant tests/docs. Preserve task branch identity and exact candidate evidence. Do not silently amend another developer's branch or reuse review for changed bytes.
- **CODE-43 — Review behavior and maintenance.** Reviewers inspect actual code paths, failure cases, state ownership, tests, and user behavior. A green suite, a confident model, or compliance with naming rules is insufficient to approve incorrect or unusable behavior.

## Application to each change

The task identifies which rules materially apply, its accepted interfaces, required observable behavior, and evidence. Review findings cite a rule only with the concrete defect and consequence. Formatting preferences do not become blockers disguised as correctness. Relevant tests and docs follow their own standards below; trivial reversible edits do not need ceremonial tests or a second review panel.
