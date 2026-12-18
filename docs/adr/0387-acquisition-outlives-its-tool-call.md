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

A lease whose acquisition answer never arrived, because it was lost or the
kept request was cancelled after the service published it, has no reference
on the provider's side. A later call of the same attempt still reattaches to
it (ADR-0177). Otherwise, once the attempt is over (its run is released or
ends, another attempt or run takes the provider, or the session switches
providers), the provider asks the service to release that run attempt:
`/v1/browser-sessions:release-attempt`, with the profile, owner, provider
reference, run and attempt number, and no lease reference. The service checks
that the caller owns the profile, closes the attempt's lease as `close` closes
one, and fences the attempt for the longest lease lifetime, so an acquisition
of it still in flight publishes no lease and a late repeat is refused. A
refusal the service answered published no lease, so it owes no release. A
release that fails is retried at the next cleanup, and the provider holds the
profile while one is owed.

Each lease has its own reference. The reference digests a random value with
the lease's scope, so a later lease of the same run attempt never shares it,
and a close retried after its acknowledgement was lost cannot close that
later lease. A repeat acquisition that joins the live lease gets that lease's
own reference.

Closing a healthy lease seals the browser's storage state into the profile
before the profile is free again. The seal is bounded: thirty seconds to
finish the lease's in-flight action and read the state, thirty more for the
browser to shut down. A close that cannot read the state in time closes the
lease unsealed, as for an expired one, and logs only the phase. The write of
state already read runs in a thread that no cancellation stops, so the
profile stays reserved until that write has finished, even when the close
itself was cancelled.

## Verification

Unit tests cancel a call during acquisition and require one request, the
lease on the next call, cancellation when the run ends or another attempt
arrives, closure of an unclaimed lease, refusal of another live run, and a
fresh start after a failed kept acquisition. Others require that a failed
acquisition refuses no other run, the bound's retryable failure, replacement
of a claimed lease that expired, closure after an interrupted cleanup, no
reservation by an expired unclaimed lease, closure of the lease a session
switch interrupted in cleanup left behind, no retirement of a provider
whose replacement failed to load, and release of a lease whose acquisition
answer was lost when its run is released, ends, or gives way to the next run.
Service contract tests require a hung storage read to be bounded and free
the profile, a started write to keep the profile until it lands, a retried
close to spare a later lease of the same attempt, and an attempt release to
close the lease, fence an acquisition still in flight, and refuse a caller
that does not own the profile. An HTTP contract test covers the release route
and its idempotency key. The policy tests require no
attempt after the deadline and no cut of a started one. A service test
requires the stage record. No production run has exercised this yet.
