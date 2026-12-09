# plainA engineering philosophy

These locally maintained principles guide implementation and review of the standalone node canvas and workspace. Product scope includes workspace persistence, files and archives, generic nodes and ports, triggers, concurrent execution and queue policies, browser UI, tabs and telemetry. See [architecture](../architecture.md) for implementation status. Legacy imported guidance is locally superseded; [guidance-origin.json](guidance-origin.json) retains its original source and hashes. Principles are not evidence that an implementation satisfies them. A reviewer cites a concrete behavior, tradeoff and consequence.

## Product and composition

1. **One compositional model.** Meaningful execution, data access, resources and presentation are available through nodes. Git, environments, library/catalogue, tabs, layout and model tools do not become privileged parallel products. A native leaf exposes the real boundary it implements.
2. **Easy first, deep when opened.** A user should be able to open a workspace and compose useful operations directly. Definitions, ports, files, execution and views remain inspectable and editable. Do not replace real internals with a decorative graph.
3. **Reuse the smallest useful vocabulary.** A specialist is normally an arrangement of general operations. Add a primitive for a real atomic boundary or missing capability, not a profession. Good: documentation helper built from search/read/select/request/reply. Bad: opaque DocumentationAgent with hidden queue and memory policy.
4. **Compositions are real programs.** The graph shown is the graph executed. Definition, placement, state, execution and presentation have explicit relationships. Nesting does not require an OS process, disk transaction or model call per box.
5. **Own the complete workspace boundary.** plainA supplies its own generic capabilities through public package interfaces and ordinary node definitions. Installed use must not depend on adjacent repositories or private external subsystems. Avoid hidden application-only capabilities and duplicated canonical state.

## Values, state and time

6. **Available is not sent.** Editing, connecting, previewing and autosaving do not submit work. Play or an explicit trigger captures and publishes an occurrence. Good: draft remains available while a worker runs. Bad: opening a saved page resends its last prompt.
7. **Current when used, preserved once used.** Each operation reads the appropriate current inputs at its consumption boundary. Preserve the exact inputs/revision used. Later edits apply to later reads; material current conditions are rechecked before a consequence.
8. **One owner per fact.** Tabs, bookmarks, property controls and nodes can observe the same object. They do not maintain competing authoritative names. A change notification does not replay a command or overwrite an independent unsent draft.
9. **References mean deliberate sharing.** Copy owned authored contents independently; retain explicit references as references. Sharing an environment installation is not sharing process globals; sharing a provider is not sharing conversational context.
10. **History is evidence, not automatically authority.** Distinguish original observations, accepted current decisions, editable drafts, and derived context/indexes. A brainstorm or repeated assistant statement does not become an accepted requirement through repetition.
11. **Addressable is not automatically active.** A large archive, tool catalogue or graph can remain accessible without entering every prompt. Scope memory by conversation/composition by default; cross-scope material is deliberately selected.

## Effects and continuity

12. **Make atomic operations actually atomic.** Use a native claim, lease or compare-and-set where correctness needs it. A sequence of unprotected graph reads/writes is not a transaction. Policy around that primitive can remain inspectable and composable.
13. **Unknown is a real result.** A lost acknowledgement is not proof of failure. Reconcile an earlier effect before potentially duplicating it. Do not claim exactly-once behavior from a client-generated ID alone.
14. **Acknowledge facts after they exist.** Saved means durable; sent means the relevant submission fact is established; complete means the obligation's evidence supports completion. Provider done, local accepted, remote effect settled and user outcome satisfied are different observations.
15. **Persist only the continuation that matters.** Work that must outlive active computation retains enough obligation/effect/recovery state to continue against current reality. Do not persist hidden reasoning as governing truth or impose a workflow on every simple answer.
16. **Cancellation has a boundary.** Requested interruption does not undo an external action or establish remote quiescence. Fence conflicting new work, observe outcomes, and preserve late/ambiguous results honestly.

## User experience and ownership

17. **Objects and views are distinct.** Closing a tab or deleting a reference does not silently delete the target. Another view of a conversation is the same conversation. Branching creates an independent continuation at an explicit point.
18. **Human-readable storage.** Owned files live in understandable workspace/page/node locations; stable identity survives renaming. External paths remain references. There is no mandatory copy wizard or UUID-filled normal interface.
19. **Useful detail at the point of action.** Show concise state, relevant errors and a clear next step. Deeper code, raw values, history and diagnosis are available on demand. Avoid permanent internal IDs, global provider banners and infrastructure jargon in ordinary chat.
20. **Customization remains recoverable.** The normal toolbar/sidebar/dashboard/layout is composable. A basic Root/editor route remains reachable when a custom view fails. Removing a toolbar is an ordinary undoable edit.

## Intelligence, cost and development

21. **Spend model work where it earns value.** Prefer deterministic operations for exact retrieval, bookkeeping, validation and routing. Additional planning/review/model boundaries need a concrete benefit. Preserve a direct high-quality conversational path.
22. **Measure the relevant bottleneck.** Network waiting, browser rendering, local computation, activation overhead and review delay require different remedies. Rust is not a blanket answer to provider latency; more agents are not proof of more accepted work.
23. **Reuse with evidence.** Donor projects are sources of mechanisms, not authorities over user intent. Record version, boundary, dependencies, notices and retained tests. Avoid wholesale import or rewrite based on reputation.
24. **Optimize accepted useful work.** Small coherent changes, independent verification and concise maintained documentation beat huge reports and concurrency theatre. Preserve failed experiments and change the owning design when evidence warrants it.
25. **No manufactured certainty.** Rule count, green unrelated tests, model confidence and completed analysis do not prove product acceptance. State proposals, executed observations, limitations and deferred work accurately.

## Review questions

- Can the relevant behavior be opened, understood, connected and changed through the same model?
- Did this change add an unnecessary state owner, product-specific primitive, protocol, dependency, model call or special UI?
- What happens on an external edit, duplicate event, partial stream, crash, changed instruction or cancellation?
- Does an ordinary user complete the intended action comfortably? Does an advanced user reach the actual implementation?
- What exact source supports the requirement, and what independent observation supports the claimed result?

An exception records the concrete need and tradeoff in the existing task/decision. Do not create a philosophical committee for routine local choices. Do not waive a real correctness property to make a task look complete.
