# Documentation and source standards

Scope: the standalone plainA workspace described in [architecture](../architecture.md). Legacy imported guidance is locally superseded; guidance-origin.json retains its original source hashes. Documentation should let a person or agent use, change, verify and recover the system without reconstructing the whole conversation. Detail belongs where it answers a real question; volume is not evidence of correctness.

## Authority and purpose

- **DOC-01 — Distinguish authority.** Label user requirements, accepted decisions, assistant proposals, open questions, current implementation, observations, and historical behavior. A brainstorm, copied answer, or reviewer preference does not become an accepted requirement merely through repetition.
- **DOC-02 — Preserve primary sources.** Store exact dialogue/research snapshots with provenance and hashes. Summaries and requirements link to original passages. Do not silently edit the archive to agree with the current plan.
- **DOC-03 — Include new decisions deliberately.** A source package has an explicit conversation cutoff. Later clarifications append a pinned supplement and update affected requirements/tasks. A snapshot does not subscribe automatically to future chat messages.
- **DOC-04 — Give each document one job.** Separate user guidance, accepted architecture, node/API reference, decisions, development policy, historical research, and run evidence. Workbench owns live task state; Markdown is not a parallel mutable scheduler.
- **DOC-05 — Make status factual.** Mark proposed, implemented, independently reviewed, verified, unsupported, or unknown as appropriate. A written acceptance scenario is not a passed test. A registered task is not running work; an analysis result is not a code merge.
- **DOC-06 — Keep a clear entry point.** The README/index explains the product, startup, main user actions, and links to deeper material. Readers should not have to open twenty reports before finding the current instructions.

## Writing and examples

- **DOC-07 — Write concise technical English.** Use responsibility-based names and concrete verbs. Avoid slogans, claims of perfection, conversational apologies/history in code docs, invented administrative acronyms, and repeated paragraphs that do not add information.
- **DOC-08 — Explain the user action and result.** Start with what the person wants to do, then inputs/prerequisites, steps, expected visible output, and how to verify it. Keep implementation details in reference/developer material unless they help the user decide.
- **DOC-09 — Document commands that actually exist.** Execute important startup/build/test examples against the documented revision and environment. A proposed command is labelled proposed. Include working directory, platform, optional dependencies and exit semantics where necessary.
- **DOC-10 — Make examples small and representative.** Use ordinary Text/File/composition workflows and focused examples. Do not force a PCB workflow into generic product docs, require a ZIP-download detour for normal usage, or substitute a toy greeting for harness capability proof.
- **DOC-11 — Keep values safe and portable.** Use fake credentials, relative/example paths where appropriate, and explicit placeholders. Never put real secrets, personal session contents, machine-specific runtime data, or live database files in examples or product Git history.
- **DOC-12 — Show expected failure behavior.** Include actionable error/recovery guidance for missing source, failed save, invalid code, unavailable provider, unknown effect, disconnected UI, interrupted process, and format incompatibility where relevant. Avoid a success-only manual.
- **DOC-13 — Keep product language simple.** Internal task IDs, provider implementation names, database jargon and debugging counters do not replace useful interface descriptions. Expose them in developer/evidence views when they help diagnosis.
- **DOC-14 — Use diagrams for relationships.** A composition or ownership diagram must correspond to actual contracts and distinguish current from proposed behavior. Decorative architecture boxes do not establish implemented decomposition.

## Contracts, decisions, and reference material

- **DOC-15 — Document semantics, not every line.** Explain activation versus available value, instance state, role mapping, currentness, cancellation, queues, ownership and recovery. Avoid prose that only paraphrases function bodies or reprints a full schema in several places.
- **DOC-16 — Define persistence boundaries.** State what is canonical, draft, derived, cached and recoverable; what Saved/Accepted/Complete means; what archive/import includes; and which actions can remain unknown after a crash.
- **DOC-17 — Explain a decision proportionally.** Record the problem, real alternatives, selected default, consequence/tradeoff, status, and conditions that would reopen it. Small routine choices need a concise note, not a formal committee or a new document for every helper.
- **DOC-18 — Keep provider claims scoped.** Identify adapter/source/protocol versions and verified capabilities. Do not generalize one provider's replay, steering, cancellation, tool, pricing, or context behavior to all others. Estimates remain estimates.
- **DOC-19 — Separate research from proof.** Cite original source and scope for external claims. Copied benchmark numbers and a model-generated comparison are leads, not our own conformance evidence. Record contradictions, unavailable sources, and important uncertainty.
- **DOC-20 — Record reuse precisely.** Named reference studies identify official source/documentation, inspected version, particular mechanism, fit/mismatch, dependency cost, and disposition. Keep license/notice provenance for actual imports. Do not copy whole products by reputation.
- **DOC-21 — Generate repetitive reference where useful.** Derive node/port/API reference from the same declarations the runtime uses. Hand-write conceptual guidance and examples. Do not build a documentation framework merely to avoid maintaining a small accurate table.
- **DOC-22 — Explain customization and boundaries.** Node authoring shows code/graph/view interface, state lifetime, dependencies, resources, cancellation, sensitive inputs and error outputs. Native/external leaves identify what cannot yet be edited or decomposed through the UI.

## Maintenance and review

- **DOC-23 — Update relevant docs with code.** The implementing task includes changes to affected behavior, commands, examples, formats and migration guidance. Do not defer necessary updates indefinitely to a separate documentation campaign.
- **DOC-24 — Keep one accepted contract.** Engineering intake remains historical/proposal evidence; accepted product contracts live with the product once seeded. Link between them. Do not leave two equally authoritative editable versions of the same design.
- **DOC-25 — Preserve traceability without dumping.** Requirements link to original quotes, decisions, implementation tasks and relevant evidence. A focused report links to a source instead of embedding the entire source/ledger in every result. Keep essential evidence immutable when another result binds its hash.
- **DOC-26 — Keep links and examples current.** Check changed local references, schema names, commands and terminology. Material code changes invalidate relevant old examples/evidence. Date observations that can go stale; avoid unsupported claims of present compatibility.
- **DOC-27 — Review for usability.** A reader unfamiliar with the conversation should be able to perform the stated task and understand its limits. Reviewers test representative examples and identify misleading wording, obsolete steps and unnecessary implementation clutter.
- **DOC-28 — Avoid fake certainty and unnecessary bureaucracy.** Do not promise infinite memory, guaranteed speedups, perfect alignment or complete correctness. Do not add CI/CD, publishing, governance, warning banners or approval rituals unrelated to the local user's work.
- **DOC-29 — Make exceptions and deferred scope visible.** Keep unresolved design choices and later slices in their appropriate decision/requirements record. Neither mark them implemented nor hide them as context when they contain an explicit user requirement.
- **DOC-30 — Separate the rulebook from enforcement.** Explain which rules are in task instructions, checked mechanically, inspected by reviewers, or still proposed. Passing a link checker does not establish semantic completeness, and writing Must does not make a guard exist.

## Documentation acceptance

For a materially changed workflow, an independent reader should follow the documented steps on the exact candidate, observe the expected result and relevant failure, and locate recovery information. Verify necessary examples and links. Formatting-only edits do not need an invented test suite. Record what was actually exercised and what remains proposed.
