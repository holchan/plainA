# Test and qualification standards

Scope: the standalone plainA workspace described in [architecture](../architecture.md). Legacy imported guidance is locally superseded; guidance-origin.json retains its original source hashes. Tests provide scoped evidence. They do not prove the whole product correct, and this file does not establish that any listed checks have already run.

## What to test

- **TEST-01 — Test an observable property.** State the behavior, trigger, oracle, and consequence of failure. Prefer accepted values, persisted state, actual effect count, process/browser behavior, or native validation to implementation spelling.
- **TEST-02 — Match assurance to consequence.** Persisted data, queues, effects, native processes, and resource limits require meaningful failure/recovery cases. Do not add tests for every label, constant, cosmetic change, or reversible edit merely to increase a count.
- **TEST-03 — Cover the requirement, not only a helper.** A unit test can establish a local invariant; a user-visible feature also needs the relevant integration or browser scenario. Do not substitute a pure helper test for actual autosave, wire-drop, native tool continuation, or process shutdown.
- **TEST-04 — Keep the oracle independent.** Assert canonical records, captured bytes, external observations, or independent expected results. Avoid computing expected output by calling the function under test, copying its algorithm, or trusting its own success flag.
- **TEST-05 — Include negative space.** Test that editing does not send, connecting a File does not inject it, shared providers do not merge contexts, direct chat does not require a workflow, and previews do not execute effects. Excess machinery can be a regression too.
- **TEST-06 — Exercise meaningful boundaries.** Include empty/large inputs, missing values, duplicates, invalid versions, Unicode/encodings, dynamic changes, partial output, and cancellation where they can affect the feature. A list of edge cases is not a demand to test irrelevant permutations.
- **TEST-07 — Make regression tests discriminate.** For a material bug, demonstrate the relevant test fails on the known broken behavior and passes after the fix when practical. Use a focused bad variant for critical recovery/oracle checks; do not require a full mutation framework for trivial changes.

## Realism, fakes, and independence

- **TEST-08 — Fake at external boundaries.** A deterministic provider/world/scheduler fake can model exact acceptance, effects, callbacks, and failures. Keep the real runtime/persistence behavior under test. Do not mock away the transaction, validator, or queue operation whose correctness is the question.
- **TEST-09 — Distinguish simulation from conformance.** A fake cannot establish a provider's actual steering, idempotency, native tool dialect, cancellation, or billing semantics. Qualify those with a small controlled real-protocol subset and report unsupported/unknown properties.
- **TEST-10 — Use real filesystem/process/browser evidence for those claims.** Temporary directories and real child processes test file replacement, locking, ownership, and cleanup. Real Firefox/Chromium input tests validate hit testing, focus, context menus, scroll, long-press, and geometry. Fake DOM state alone is insufficient.
- **TEST-11 — Do not manufacture native evidence.** A model answer, sample JSON, screenshot, mocked CAD adapter, or parsed console string cannot prove native CAD correctness or remote quiescence. Native claims require the native boundary and independent readback relevant to the property.
- **TEST-12 — Do not assert implementation trivia.** Avoid tests scanning source for strings, checking that a particular helper name exists, or requiring a specific internal call order without a real semantic reason. Public contracts, required causal order, and actual resource ownership are legitimate assertions.
- **TEST-13 — Keep fixtures representative and minimal.** Small examples should isolate a failure while preserving the actual property. Retain one representative larger workflow for interaction/integration. Never run expensive board/browser/provider suites just to produce a planning report.

## Determinism and concurrency

- **TEST-14 — Isolate state.** Each test owns its temporary workspace/database/process resources. No shared developer home, live credentials, product checkout, real user files, or fixed local port. Cadence/sample operations use scratch copies and the existing shared desktop slot.
- **TEST-15 — Control time and randomness.** Inject clocks, seeded randomness, and bounded timers where useful. Use synchronization barriers/events for races. Avoid arbitrary long sleeps and reliance on machine timing to make a race happen.
- **TEST-16 — Test concurrent interleavings deliberately.** Exercise claim/ack races, lease expiry, capacity changes, two sends, simultaneous edits, cancellation versus callback, and integration base movement. Assert the invariant under the relevant orderings, not just that threads did not throw.
- **TEST-17 — Test identities and exactly what is counted.** Distinguish logical jobs/effects/submissions from physical attempts. Verify dedupe and deliberate repeats separately. Count actual shared-key requests and external effects, not worker processes or client-generated IDs.
- **TEST-18 — Test boundedness.** Slow consumers, high event rates, full queues, retry storms, abandoned leases, and long transcripts should produce explicit backpressure or bounded behavior. Check cleanup after timeout/failure, not only steady-state throughput.
- **TEST-19 — Keep concurrent tests safe.** Mark global/native/desktop resources explicitly. Ordinary offline tests can overlap. Do not serialize every test or permit unrelated suites to compete for the same real desktop/session.

## Persistence, recovery, and effects

- **TEST-20 — Cross real durability boundaries.** Reopen the database/files or restart the process after acceptance; do not only read the same in-memory object back. Test migration/import against retained previous-format fixtures.
- **TEST-21 — Place crash points at meaningful windows.** Include input durable before dispatch; provider acceptance ambiguous; partial presentation; remote effect crossed; success before local settlement; commit before acknowledgement; cancellation fence before remote stop; Work before wake delivery. Label injected crashes and real process restarts honestly.
- **TEST-22 — Count external consequences independently.** An effect ledger can be wrong. A fake world or real external readback should establish effect cardinality and target state. Lost acknowledgements must not produce blind duplicate execution.
- **TEST-23 — Exercise stale and repeated observations.** Duplicate, late, reordered, and mismatched callbacks cannot corrupt the current operation or falsely complete replaced work. Unknown outcomes remain visible until evidence reconciles them.
- **TEST-24 — Test filesystem/database disagreement.** Missing source objects, interrupted folder moves, manifest publication, journal recovery, and stale external edits need explicit cases. Test Windows names, case collisions, open handles and path limits where relevant.
- **TEST-25 — Test cause before claim.** A Saved/Sent/Complete event cannot precede the durable/observed fact it claims. Lost UI delivery after a successful commit must not undo or duplicate the operation. Cancellation-requested is not final cancellation evidence.
- **TEST-26 — Exercise source/code revisions.** Run a changed node implementation, not merely an editor save. Validate that active work retains its captured revision, new work adopts the validated revision, invalid drafts persist, and compiled native adoption actually changes execution.

## User experience, secrecy, and performance

- **TEST-27 — Exercise the complete interaction.** Test picker search/favorites, actual wire-drop, source chooser, tab rename/overflow, contextual code, Play menu, clear-after-accept, nested navigation, and error recovery with actual user actions. Include keyboard/focus paths where they affect usability.
- **TEST-28 — Keep browser prerequisites visible.** A missing browser/driver is a missing prerequisite for browser qualification. An optional local skip may be reported, but required acceptance cannot be declared passed with that scenario skipped.
- **TEST-29 — Check sensitive value propagation.** Use recognizable fake secrets and inspect relevant logs, outputs, errors, snapshots, prompts and exports. Never use a real key as a test fixture or print secrets to debug redaction.
- **TEST-30 — Test adapter roles and actual capabilities.** Confirm instruction sources, tool-call identity/result routing, usage classification, unsupported actions and model/effort provenance where observable. Do not claim billed usage from a tokenizer estimate or steering from queue acceptance.
- **TEST-31 — Measure performance reproducibly.** Record machine, fixture, concurrency, warm/cold conditions, latency distribution, memory/CPU, queue growth and test scope. Targets in acceptance.md are unverified targets until measured. Avoid fragile one-run wall-clock assertions on ordinary unit tests.
- **TEST-32 — Include foreground ownership.** On Windows verify no visible helper bursts/focus theft and actual descendant exit on owner close/crash. Account for process identity reuse and remote operations that cannot be killed locally.

## Running, failures, and qualification

- **TEST-33 — Run focused checks first.** Use the smallest meaningful affected suite, then the required integration/browser/native checks. Once required checks pass, do not keep rerunning unrelated broad suites without changed code or a concrete unresolved concern.
- **TEST-34 — Discovery must execute tests.** Zero selected tests, a missing directory, a command that never ran, or an unobserved subprocess exit cannot count as a pass. Timeouts, exceptions, missing tools and missing required output fail the relevant qualification.
- **TEST-35 — Diagnose flakes.** Preserve the first failure and reproduction seed/trace. Fix nondeterminism or label a bounded quarantine with its scope and owner. Repeating until green, loosening assertions, or raising every timeout is not a repair.
- **TEST-36 — Treat baseline failures precisely.** Establish a claimed pre-existing failure on the exact comparison baseline with the same relevant environment. Never waive all failures by name or call a feature accepted while its own required scenario fails. Record the practical limitation.
- **TEST-37 — Never weaken proof to land a change.** Do not remove a required assertion, mock out a failing real boundary, update golden output blindly, bypass a verifier, or turn required checks into optional skips. If the intended contract changes, justify and review that contract change explicitly.
- **TEST-38 — Bind evidence to exact candidates.** Review/qualification identifies the code/source/tree tested, commands, environment, results and artifacts. Rebase, conflict resolution, new commits and different merged trees require affected requalification. Successful evidence survives restart.
- **TEST-39 — Test the integration guard itself.** Both HTTP and autonomous paths reject failed/throwing/timed-out/missing verifiers and mismatched candidates, including already-integrated shortcuts. Target HEAD/index/local files remain protected; successful proof is retained.
- **TEST-40 — Separate result levels.** Report passed, failed, skipped, missing-prerequisite, simulated, and real-conformance results accurately. A qualified slice, a provider response, and a satisfied user obligation are different claims.
- **TEST-41 — Keep test code maintainable.** Clear behavior-based names, small cohesive fixtures, explicit cleanup, useful failure messages, and minimal shared helpers. Avoid giant snapshot updates, deeply coupled private-state assertions, and duplicate tests that cannot catch a distinct failure.

## Qualification receipt

A receipt records the relevant requirement/scenario, candidate/base/merged-tree and source revisions, environment/tool versions, exact command, exit status, result counts, stdout/stderr/artifact locations, prerequisites, and independent reviewer/qualifier where required. Use one concise summary with links to the real evidence. A long narrative or a model's confidence cannot replace missing output.

Imported research is historical evidence, not an installed-package qualification suite. Verify generic workspace behavior through real persistence, process and browser boundaries where claimed. Do not claim that reconstructed tests are original source evidence or passed before execution.
