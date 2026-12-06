# Parallel engineering and review

Workbench is the live authority. These guidelines define how developers use it; they are not a Markdown work queue.

## Useful parallelism

- Create clear outcomes, exact owned files, accepted interfaces, code-start dependencies, integration dependencies, relevant source requirements and observable acceptance before dispatch.
- Parallelize independent code, source study, UI trials, documentation and tests. Do not release an implementation that depends on an undecided interface merely to keep a slot occupied.
- Keep requested and observed model/effort visible: Sol 6.1/max for architecture and independent design critique, high for implementation unless the user changes that policy. Native process count and actual upstream request count are different measurements.
- Respect the configured three keys at ten concurrent requests each. Thirty is configured capacity, not a speed guarantee. Keep local CPU/RAM, native desktop capacity, provider rate limits and interactive latency visible.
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

## Two-product coordination

Use two source repositories: C:/plainA and C:/plainO. plainA must remain useful without plainO; plainO is a normal consumer/composition package. Shared interface ownership is explicit and changes are serialized where needed. Test both independently and as a pinned compatible pair. Avoid duplicating a runtime or creating undocumented imports into another checkout.

Project-local guidance is a tracked snapshot with origin/version information. Proposed rule changes are reviewed and adopted explicitly; do not silently overwrite instructions while a worker is executing. Each task reads the actual applicable instructions and records the meaningful source bindings.
