# ADR-0366: Investigate recurring service errors in the reliability monitor

- Status: Accepted for implementation at the owner's request, 2026-12-02
- Extends ADR-0205 and ADR-0281

## Decision

The opt-in host timer can investigate structured service errors even when the
associated runs complete. Give the monitor process journal read access and only
its database, release, owner and alarm configuration. Keep journal access out of
model-callable tools. A deterministic investigation groups repeated fingerprints
within a release, reads the owner-scoped terminal or current run statuses and
records the observed impact with first-party locations and safe exception classes.
This works without a model provider during a provider outage.

Two observations in the configured journal window open one incident per owner,
release and fingerprint. The monitor stores the initial investigation and enqueues
the owner's notification atomically. Later observations can be inspected with a
fresh read-only report. The chat reads recent investigations through a scoped
operation of `run.inspect`. The monitor has no code-writing authority.

The first acceptance case uses recurring MCP connection-close exceptions. A run
can finish despite a cleanup error. The investigation must establish how many
distinct linked runs finished or failed and preserve the distinction between a
failed run and the cause of its failure. Unexpected recall preparation errors
also emit safe diagnostics as the run continues with sparse recall.

## Limits

A journal failure makes the check incomplete. Database alarms still run. Cases
without a release, fingerprint and verifiable owner-scoped run cannot enter the
feed. Outage monitoring still needs the independent channel in Milestone 15.
Activation follows reviewed delivery and the operator procedure.

## Verification on December 2, 2026

A local Linux systemd timer read a journal replay from the 24 hours ending at
18:16 UTC. The replay preserved the deployed release's error metadata and run
outcomes, with replacement run identifiers. Across repeated timer ticks, the
monitor recorded one incident and enqueued one alert. It grouped 49 MCP cleanup
exceptions from 49 completed runs on release `20261201-063647-140c296`. The
first-party stack led from connection release to the SDK shutdown wait. The
reported cause chain was `MCPTransportError` wrapping `CancelledError`.
Individual answer quality and the source of cancellation remain unknown.
Production activation and delivery to a physical phone require the combined release.
