# Parallel engineering and review

Workbench is the live authority. These guidelines define how developers use it; they are not a Markdown work queue.

## Useful parallelism

- Create clear outcomes, exact owned files, accepted interfaces, code-start dependencies, integration dependencies, relevant source requirements and observable acceptance before dispatch.
- Parallelize independent code, source study, UI trials, documentation and tests. Do not release an implementation that depends on an undecided interface merely to keep a slot occupied.
- Keep requested and observed model/effort visible and separate. Use the assignment's configured execution policy. Native process count and actual upstream request count are different measurements.
- Respect configured concurrency and resource limits. Capacity is not a speed guarantee. Keep local CPU/RAM, native desktop capacity, provider rate limits and interactive latency visible.
- A standing reviewer is an available role that receives relevant candidate/change events. Do not buy repeated model calls asking whether anything changed. Batch cheap mechanical checks; escalate concrete semantic issues.

## Roles and responsibilities

- Implementation authors own coherent code/test/docs changes and return actual candidates.
- Code reviewers inspect correctness, maintainability, state/effect boundaries and regressions against the exact candidate.
- Test reviewers examine meaningful independent oracles, realism, recovery/races, missing prerequisites and whether the test would catch the defect. A green count alone is insufficient.
- Documentation reviewers follow representative commands and user journeys and remove misleading/obsolete instructions. They do not invent behavior the code lacks.
- Git reviewers inspect scope, intended staged content, author/branch hygiene, candidate/base compatibility and retained integration proof. They do not merely approve subject wording.
- Philosophy/alignment reviewers trace source intent to actual behavior, challenge opaque shortcuts and unnecessary machinery, and preserve unresolved user choices rather than pretending a personal preference is a requirement.
- Qualifiers execute the relevant real candidate checks independently; integrators publish only the corresponding qualified candidate through the guarded path.

These roles may be separate workers for substantial/risky slices. Do not require seven model approvals for a typo or let all reviewers write the same file simultaneously. Authors remain responsible for their own tests and docs even when specialists review them.

## Evidence and iteration

- Read the original relevant dialogue/research and current accepted contract. Historical assistant claims and copied benchmark comparisons remain evidence to check.
- Preserve proposals, failures, contradictions, concrete alternatives and observations. One bounded experiment answers a material question; a giant feature catalogue is not progress.
- A repeated unchanged blocker stays in its owning task with the necessary scope and next action. Do not create prerequisite campaigns to avoid a coherent finite repair.
- Findings identify severity, exact location, observable consequence, source/contract and a reasonable correction. Avoid taste-only blockers, vague warnings and rubber-stamp approvals.
- Results identify actual candidate/base/revisions, executed commands, results/artifacts and limitations. Do not copy whole source archives into every handoff or retain hidden reasoning as product authority.
- Complete means the relevant obligation's evidence supports completion. Analysis, candidate commit, qualification, integration and user acceptance remain distinct states.

## Standalone product ownership

plainA owns workspace persistence, files and archives, generic nodes and ports, triggers, concurrent execution and queue policies, browser UI, tabs and telemetry. Work in the assigned product checkout. Interfaces and dependencies must be declared and tested through the installed package; no adjacent repository is an implicit prerequisite. Serialize shared interface changes where needed and keep state ownership explicit.

Project-local guidance is maintained here. Legacy imported guidance is locally superseded, with original source/version hashes retained in guidance-origin.json as historical provenance. Product requirements and implementation status live in ../architecture.md. Proposed rule changes are adopted as explicit tracked changes; no source packet is a runtime dependency. Each task reads the actual applicable instructions and records meaningful source bindings.
