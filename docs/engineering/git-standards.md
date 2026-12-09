# Git commits, branches and integration

These rules apply to the standalone plainA repository and its Workbench tasks. Legacy imported guidance is locally superseded; original source hashes remain in guidance-origin.json. Git records authored changes; it does not rewind remote effects, restore processes or replace operational recovery records.

## Branch ownership

1. A normal implementation task owns an isolated Workbench checkout and its recorded branch. Use the existing branch generator and task identity; do not invent another scheduler or branch naming service.
2. Keep main as the reviewed integration target. The initial empty-repository seed is an explicitly recorded bootstrap action. Normal workers do not edit the shared root or commit directly to main.
3. Give each mutable file a coherent owner. Code plus its tests and directly related docs can belong to one task. Dependencies serialize shared interfaces. Do not send several agents into one module to inflate parallelism.
4. Record the starting base and current candidate. Make scope changes explicit before editing another owner's files. A cross-repository operation lists both repositories and its sequence; it is not a pretend atomic two-repository merge.
5. Never reset, clean, stash, overwrite, move or discard somebody else's changes to make integration convenient. Preserve dirty and untracked preimages. Do not force-push shared branches or rewrite another worker's history without explicit authorization.
6. A long-lived identity may own several sequential tasks, but task checkouts and candidate evidence remain work-scoped. A recovered process must not silently resume in another task's checkout.

## What belongs in a commit

7. Commit one coherent behavior, fix, experiment or documentation outcome, including the relevant tests/docs. Neither one-file-per-commit nor one-entire-campaign-per-commit is the goal.
8. Stage exact intended paths and inspect the staged diff. Do not use a blanket add merely because the task checkout appears disposable; generated files and unrelated edits can still be present.
9. Keep credentials, user conversations, live databases, provider traces, local environments, package caches, binaries and private artifacts out of product history. Use explicit sanitized fixtures and versioned dependency descriptions.
10. Separate a source-import baseline from a repair delta and from an integrated product change. Preserve donor provenance and notices. An initial guidance/scaffold commit does not prove a runtime exists.
11. Run the meaningful applicable checks before calling a candidate ready. Do not fabricate test counts or hide missing prerequisites. A useful incomplete checkpoint may be committed, but its limitations and readiness remain explicit in Workbench.
12. Avoid mixed reformatting, mass renames, speculative cleanup and feature changes. If mechanical changes are genuinely needed, isolate them so semantic review remains practical.

## Commit messages

13. Use a concise specific imperative subject, compatible with Workbench's current subject checks. Prefer responsibility and effect, such as `Preserve text drafts after rejected submission`.
14. Avoid `fix`, `update`, `misc`, `WIP`, `changes`, invented phase labels, marketing, conversational claims and assistant self-attribution. Do not put raw task IDs or large audit codes into every public subject.
15. Use a body when the problem, user-visible behavior, tradeoff, migration or validation needs explanation. A routine small change does not need a lengthy template.
16. State what actually changed and why. Distinguish executed checks from proposed checks. Never claim a fix is fully verified when a required scenario remains skipped or failed.
17. Use the configured legitimate author identity. Do not invent reviewer approval, sign-offs, coauthors, or attribution. Review and qualification identities are recorded by their actual actions.

## Review and qualification

18. Submit exact candidate commit/tree and source revision with changed files, relevant requirements, checks/results and evidence. A reviewer examines that candidate, not an earlier patch or a prose summary alone.
19. Reviewers return concrete findings and do not silently rewrite the author's branch. Corrections return to its owner, or ownership is explicitly transferred.
20. A rebase, conflict resolution, new commit or changed merge base invalidates affected proof. Construct and verify the actual merged candidate; never reuse approval for materially different bytes.
21. Required verification is not optional on HTTP, autonomous, already-integrated or recovered paths. Empty test discovery, missing command/output, exception, timeout and candidate mismatch are failures of the relevant gate.
22. Verify before publishing the shared target. Retain candidate/base/tested-tree, command output, result, environment, actor and transition evidence. Check the expected target base still matches at publication.
23. Resolve conflicts in the owning task checkout. Do not merge around a failed test, globally waive baseline failures, weaken a verifier or accept fake evidence to keep throughput high.
24. A report-only analysis has completed evidence, not a new product commit. An ancestry check has established ancestry, not behavior. Dashboard progress must distinguish those outcomes.

## Package boundaries and releases

25. plainA owns its standalone workspace/node capabilities as described in ../architecture.md. Avoid circular imports, copied kernels, dependency on an author's working directory and private API shortcuts.
26. Document compatibility for public interface changes and verify installed consumers against the intended package artifact. Keep the previous supported path where required; fail clearly when versions do not fit.
27. Declare actual dependency revisions/ranges and relevant contract tests. Verify a built wheel in isolation; do not resolve undeclared dependencies from adjacent mutable checkouts.
28. Retain task branches/evidence until integration and needed recovery are established. Cleanup is a deliberate owned action, not a global deletion of all unmerged work.
29. Local commits do not authorize remote publication, destructive history rewriting, credential changes or tags/releases. Those actions follow the actual user's authorization and recorded release process.

## Reviewer examples

- Good: scoped behavior/test/docs candidate, exact staged diff, real failure reproduction and actual merged-candidate verification.
- Bad: 40 unrelated files, `Update everything`, mocked persistence, ignored failed browser test and an integration receipt pointing at the old main commit.
- Good: a standalone package commit tested from its rebuilt installed wheel with declared dependencies.
- Bad: modifying both shared roots simultaneously and declaring them atomically integrated without a supported protocol.
