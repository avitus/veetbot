# ADR-0407. Refresh progress summaries during long tool loops

- Status: Proposed for the owner's requested implementation
- Date: 2026-12-31
- Related: ADR-0007, ADR-0020, ADR-0023, ADR-0324
- Design: [Context engine](../plan/context-engine.md#long-running-tool-loops)

## Decision

An autonomous run can fill its window before another user turn begins.
The runtime can replace completed exchanges in the model's view while
keeping the originals in the checkpoint. This lets approval checks, tool
receipts, recovery and steering see the same evidence after compaction.
A separate result event identifies the end of the compacted exchanges.
The history watermark never advances past the message that started the run.

Rebuild progress from the original results on every refresh. This keeps
summary depth at one across repeated refreshes. Keep the newest batch and
its provider continuation together. Pending batches remain ineligible.
The two writes per step and two levels of history summary still apply.

Use a private, tool-free completion on the pinned provider. The router
chooses the cheapest model in that profile for the bounded request. Charge
the run for the attempt and available usage, including failed responses.
Use a short extract when an attempt would spend the answer reserve or the
provider returns no usable handoff. Label all handoffs as untrusted data.
An auxiliary response cannot issue a tool call or establish owner consent.

## Consequences

A summary costs time and may omit details. Only a bounded selection of
trusted evidence reaches the summarizer. Working state, user instructions
in this run and the original event log remain available independently.
If those protected inputs and the latest exchange alone exceed the window,
the run can still fail. Run deadlines and spending limits still apply.

## Verification

The scripted cases in `tests/gates/test_autonomous_compaction.py` cover
25 tool exchanges with repeated compaction, a reserved final answer,
a truncated summary, partial usage on provider failure, follow-ups, trust
and checkpoint restoration. The compactor and router
contracts cover source references, history depth and provider selection.
Live model fidelity has not been measured.
