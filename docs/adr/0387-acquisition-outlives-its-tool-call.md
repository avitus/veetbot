# ADR-0387. A started browser acquisition outlives the tool call that began it

- Status: Proposed. The owner authorized implementation on 2026-12-17.
- Amends ADR-0177. ADRs 0127, 0128, 0147 and 0175 keep their rules: no
  verification, admission, lease, tool or policy rule changes. No gate moves.

## Context

A lease belongs to the run attempt, never to one tool call. Its acquisition
did not: the first browser call's thirty-second timeout also covered the
browser launch and the isolated service's account check, and ADR-0177 cut a
started attempt at that deadline. The page load then had whatever was left.

Production records for the scheduled X briefing show the first call taking
about 8 seconds in early October, 16 after the account check arrived, 20 in
November and 24 to 29 in early December. It timed out on 2026-11-12, 11-13
and 12-03 with the acquisition complete and the page load starved. On
2026-12-17 the acquisition alone outlasted the call three times. Each repeat
closed the starting browser and began again under the same limit, so the
bounded repeats of a timed-out home navigation could not succeed.

## Decision

The hosted provider owns one acquisition per run attempt. A call that ends
while it is in flight, as a timeout ends it, leaves it running. The same
attempt's next call waits for that request and sends no second one. The
request is unchanged, so the service sees one acquire and one browser.

The provider ends the kept acquisition when the run ends, when another
attempt or an ended run's successor needs the profile, when it closes, and
at 60 seconds from its start: a launch and the service's thirty-second
check, twice over. Ending it cancels the request, and the service then
closes the browser as it does today. A lease that arrives unclaimed is
closed with the run. While a live run's browser is starting, another run is
refused as `tool.browser.profile_unavailable`, as for a live lease. A kept
acquisition that failed is discarded and the next call starts a new one; it
holds nothing, and neither does a won lease that expired unclaimed, so no
other run is refused on their account. A session that switches profiles
keeps the provider it left reachable by upkeep, run release and close until
that provider's lease is closed, so an interrupted switch strands nothing. Reaching the
60-second bound fails the waiting call as retryable
`tool.browser.provider_unavailable`. A claimed lease that would expire
within the claiming call is closed and replaced, as a held lease is. A
cleanup interrupted while it ends the acquisition keeps the record until
any lease it won is queued for closing.

ADR-0177's policy still starts at most three attempts, none after the call
or run deadline, with the same backoff and cancellation checks. It no longer
cuts a started attempt at the call deadline; the provider's bounds above do.
The call that timed out still reports `tool.timeout`. No tool timeout,
version, budget or model-visible result changes.

A lease check that its budget or caller ends logs the stage it reached and
its seconds, the vocabulary ADR-0128 allows a device verification.

## Consequences

The account check can use its own thirty seconds instead of what the first
page load leaves it, and a repeat spends its time on the page. A page that
never passes the check within the service's budget still fails; the stage
record says where. The slowdown itself is not explained by this change: the
browser launch more than doubled across every site over the same weeks,
which points at the host and is investigated separately.

The provider can close only a lease whose reference it received. If the
service publishes a lease and its answer is then lost, or the kept request is
cancelled after publication, a later call of the same attempt reattaches to
it (ADR-0177), but run release, another attempt and a sign-in cannot: the
lease holds the profile until the service expires it, at most fifteen
minutes. The window existed before; keeping a started acquisition lets more
of them reach it. Closing it needs the service to release a run attempt's
lease by its scope, which this decision does not add.

## Verification

Unit tests cancel a call during acquisition and require one request, the
lease on the next call, cancellation when the run ends or another attempt
arrives, closure of an unclaimed lease, refusal of another live run, and a
fresh start after a failed kept acquisition. Others require that a failed
acquisition refuses no other run, the bound's retryable failure, replacement
of a claimed lease that expired, closure after an interrupted cleanup, no
reservation by an expired unclaimed lease, closure of the lease a session
switch interrupted in cleanup left behind, and no retirement of a provider
whose replacement failed to load. The policy tests require no
attempt after the deadline and no cut of a started one. A service test
requires the stage record. No production run has exercised this yet.
