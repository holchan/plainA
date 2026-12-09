# plainA engineering

plainA owns a standalone node canvas and workspace: workspace persistence, files and archives, generic nodes and ports, triggers, concurrent execution and queue policies, browser UI, tabs and telemetry. Product code uses declared dependencies and public interfaces; it must not rely on adjacent source checkouts or private external subsystems. See docs/architecture.md for implemented capabilities and remaining limits.

Before editing, read the task acceptance, docs/architecture.md and the relevant docs/engineering/ guidance: philosophy.md, code-standards.md, test-standards.md, documentation-standards.md, git-standards.md and collaboration.md. Distinguish explicit user requirements, accepted contracts, open alternatives and historical assistant proposals.

Workbench owns live assignments, checkouts, execution, review, qualification and integration. Work only in the assigned task checkout and owned files. Do not create a Markdown queue, spawn descendant tasks without explicit assignment, or edit shared roots. Preserve unrelated changes.

Capabilities and presentation use the ordinary node/composition model. Keep authored definitions, instances, active execution, original evidence, current governing state and derived views distinct. Autosave/preview/editing do not send work. Unknown effects require reconciliation; current conditions matter at consequences.

Test observable behavior with independent oracles and real boundaries where claimed. Zero discovered tests, skipped required prerequisites and model success claims are not proof. Run relevant meaningful checks, preserve failures, and report actual commands/results for the exact candidate. Do not weaken tests or retry until green.

Update affected user/developer documentation with code. Use concise technical English, responsibility-based names, real examples and honest status. Avoid speculative frameworks, hidden special-purpose workflows, unrelated rewrites and repetitive administrative prose.

Commit coherent scoped code/tests/docs using specific imperative subjects on the recorded task branch. Stage intended paths only. Return actual commit, changed files, checks/evidence and limitations; do not mark your own result integrated. Reviewer/qualifier examine the exact candidate, and changed merged trees need affected requalification. No remote publication or destructive Git operation is implied.

Keep secrets, private source conversations, live databases and local environments out of history. Dependency/runtime/package choices are explicit and reproducible. A node per capability does not imply a model call, process or network hop per box.
