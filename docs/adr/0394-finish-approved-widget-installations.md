# ADR-0394. Finish approved widget installations after publication

Status: Proposed. The owner requested the installation and loop repairs on
2026-12-26. This extends ADR-0270 using the evidence rules of ADR-0130 and
ADR-0136. No milestone or approval threshold changes.

## Context

The interactive worker can submit a collector or widget while only maintenance
can commit it. The chat could end between commits. Even a live widget could be
absent from every saved board. Checking the same board across a publication
could also consume the last tool turn before the assistant could arrange it.

## Decision

Before an approved installation writes components, record the foreground
invocation reference. Only its explicit retry result lets maintenance retry
that attempt. Each accepted publication records its own private continuation
in the transaction that enqueues its outbox entry. This supersedes the earlier
stage even if the interactive worker stops before reporting acceptance.
Store only owner, session, approval, invocation, preparation and
revision references, the component slug and stage. Reuse the existing outboxes and
component keys. Maintenance checks for unfinished events after publishing
collectors and again after publishing widgets. It waits for the referenced
revision to settle before rechecking the owner chat, approval, immutable
proposal, scopes and current constraints. Each settled stage gets a terminal
event. A crash before that event can repeat the idempotent work. Historical
approval receipts alone never enqueue work. The worker cannot start a new
model turn or collect data early.

The widget revision event records its collector dependency privately.
Maintenance serializes publication and import of both package branches
using a dedicated instance of the existing sweep guard. This closes the
gap between checking the collector and writing the widget without keeping
a transaction open during network calls. Recovery still checks the live
collector before activation. A stale dependency prevents placement and
creation of the first recurring schedule.

The approval describes dashboard placement. Once the approved revision is
live and any required refresh schedule is active, merge new tiles into
saved boards using their current revisions. The first refresh schedule,
placement decision and recovery receipt commit together. A later sweep can
acknowledge that receipt without repeating an already committed installation. Record
placement once with the changes, so later removals survive retries. Leave
implicit boards implicit. Keep refresh independent of missing space. Report
incomplete placement and expose the live widget's status per device class.

Use the existing bounded evidence resets for changed board, publication and
installation observations. Poll timing and retry counts give no extra turns.

## Verification

The scripted installation cases exercise both commit boundaries, layout
preservation, full boards, changed operator limits and the unchanged-call
breaker. The disposable PostgreSQL case restarts between approval and
maintenance and checks a second sweep for duplicate effects.
