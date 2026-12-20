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
on the provider's side. So each acquisition carries a name: a random value
the provider makes and sends with it, as `acquisition_id`, that only it holds.
The service records the name on the lease that acquisition is answered with.
A repeat that joins a live lease is added to the names holding it, at most 32
names a lease, and the lease closes when the last of them is released; a joining request that carried
no name leaves no name holding it. A lease an unnamed request holds, whether it
started the lease or joined it, is kept by that caller's reference alone: a
name that joins it later only loses its hold when released, and the page stays
until that caller closes it. So a retired binding's release of an
earlier name spares the binding that joined, and a late request of a retired
worker's name joining after a replacement adopted the lease never takes the
page from it, though that worker never heard which lease to keep. Every name a
lease was answered to is kept with it for reporting, which an unnamed join
does not clear, so a failed save is reported to each, and a release of any of
them waits for a close already running on that lease; only a name still
holding the lease may begin one.
An acquisition's request may be read for sixty-five seconds, past the
client's ordinary thirty, so a browser start that takes its full minute is
still answered before the worker's own sixty-second ceiling ends it. The
production proxy in front of the service waits seventy-five seconds on that
route alone (`nginx/veetbot.conf`), so it never cuts off an acquisition the
worker is still reading; every other route keeps its forty-five. A later call of the same attempt still
reattaches to it (ADR-0177). Otherwise, once the attempt is over (its run is
released or ends, another attempt or run takes the provider, or the session
switches providers), the provider releases every name the attempt's
unanswered acquisitions were sent under:
`/v1/browser-sessions:release-acquisition`, with the name, the `issued_under`
token it was sent under when one was known, and `keep_lease_ref` only when the
attempt still uses a lease, as below. A call that
reattaches under a new name does not settle the earlier ones, since one may
still be on its way and publish later; they are released all the same, which
spares the lease the newest name holds. A release that names the lease the
attempt still uses, as `keep_lease_ref`, also only takes the name's hold away,
so cleaning up an earlier request never closes the page a retry adopted. The
worker keeps a release owed for two hours from its send, the lease's hour and
the hour after a stop, and the service keeps every outcome and name for two
hours, so none it is asked about has expired. One
still unanswered then is dropped and reported `profile_not_saved`, and a
session's binding that ended still owing any name, such a release or an
acquisition whose answer was lost, whether or not its run's state can be
read, is settled before it is forgotten, and kept if a call renewed it
meanwhile. Settling releases and reports only what it owes, checked under the
provider's own lock, so it never closes a lease or acquisition a renewal
made: ending the
retries confirms nothing, so no bound on how long a browser takes to stop is
needed for the report to be true. Each release
also names, as `issued_under`, the service instance its name was sent under:
the token in the `X-Veetbot-Browser-Instance` header of the last answer the
worker had read, kept name by name. No clock is compared. A name the answering
instance never saw is released only when it was sent under that instance's own
token; sent under another, or under none known, it is answered
`profile_not_saved`, since an earlier instance may have held a used lease by it
whose save nothing now can confirm. An instance keeps at most 4,096 names, each
for the two hours a worker may ask about it, and never forgets one sooner: a
new name past that bound is refused, retryably and before any effect, with
`provider_unavailable`, so a name never answers to a second lease while it may
still be asked about. Forgetting one once those hours are over changes its
token, so a forgotten name is never confirmed either. Only an owned acquisition the service admitted
is kept, so a refused request never moves the token another caller's release
is judged by. A released name is kept two hours from its first release, and its
release record an hour from that release; a retry extends neither, so the released names kept are only
those admitted in the hours before, which the 4,096-name bound limits. A close
by reference answered without an instance token, once the worker has heard
one, came from an image rolled back past this contract, whose `204` confirms
no save: the worker reports it as not saved, unless an image naming no
instance issued that lease itself, whose close is taken as it always was. A release answered `404`, by an image rolled back to before
named acquisitions, is taken as nothing held only when no `issued_under` was
known: a name sent under an instance token went to a service that took names,
and what that service owed is reported as unconfirmed. An acquisition that
ended in an answer the worker could not read, or a status it did not expect,
is no refusal, so its name is released too. Releasing a name whose browser is
still starting ends that start, and the release answers once that browser has
stopped, so a successor finds the profile free.

The name is the release's authority, as the reference is a close's: no holder
of the control-plane bearer can stop a browser whose acquisition it did not
send. Releasing closes only the lease that name holds, never a later lease of
the same attempt, and answers once that close has finished, so a retry whose
first answer was lost waits for the same close rather than answering early.
An acquisition of that name still in flight, whether it is reading the profile
or starting the browser, publishes no lease; its fence is kept until it
ends. A release is also remembered for a request of that name still on its
way, each for its hour and at most 256 of them, so the state any bearer holder
can make the service keep is fixed, and finding a name costs a look-up, not a
scan. A kept release is never dropped before its hour: once 256 are kept, a
release of any other name that has not arrived, that holds no lease, starts no
browser and has no close running, is refused as retryable before it has any
effect, while a name the service admitted (one it still keeps, one released
since, or one holding a lease, starting a browser or waiting on a close) is
always closed and stays fenced for its two hours however full either table,
and its retry hears that outcome. A name answers only to the lease it was
first answered with: once that lease has closed, by release or by reference, a
repeat of it is refused rather than starting or joining another, so a release
meant for it can never close a successor. Across a restart the same holds for a
caller that repeats a name: the repeat carries, as `issued_under`, the instance
token it last heard before it first sent the name, and an instance that never
saw the name refuses it unless that token is its own, since an earlier instance
may have bound it. The worker never repeats a name; the hosted-session client
keeps the token it heard before each of its last 256 names was first sent and
sends that one, never a later token, on a repeat. A repeat without the field is
taken as a first request;
and the worker keeps it owed, so no caller's releases can let another's
delayed request back in. An unknown name sent under the answering instance's token
is answered as released, so a profile removed since never leaves a release
owed; one whose token is missing or differs is answered `profile_not_saved`. The lease a release finds is closed
under the same hold of the service's lock, so no acquisition can join and take
it over in between. A close writes the profile only if some operation used
the lease: one that passed its own refusals and began to reach the page, which
it marks under the lease's lock, the lock the seal reads it under. Renewal and
refused calls do not count. So a lease no operation has used, such as one
whose browser finished starting after its tool call gave up or whose answer
was lost, has nothing to save, and no write under the store's lock, which every
profile shares, is begun for it. Once a later call joins that lease and uses the
page, its close saves it like any other, and so does a release of a lease its
name joined when an earlier holder used it. Expiry and revocation close without saving, as before, but
through the same tracked close, so a browser they stop counts against capacity,
and a release waits for it, until it has stopped; a profile invalidated meanwhile
keeps that close's reservation. A close or release whose save failed, or whose
state read missed its deadline, answers `409 tool.browser.profile_not_saved`
once its browser has stopped, and so does a retry of it for two hours counted
from that stop, as long as the service keeps the name, however many other saves fail meanwhile, for a worker that
says, with `X-Veetbot-Browser-Close-Outcome: 1`, that it reports it once (a
worker from before this decision has its retry answered as closed, as it
was, so its cleanup queue settles). Only a close on record as kept confirms
a save to that worker's close or retry, and a used browser that expiry or
revocation stopped unsaved is an intentional stop, never a kept save: a close the service has no record of, as one
retried after a restart, is answered `profile_not_saved` too, since the browser
is gone but its save cannot be confirmed; the worker reports it once and does not retry, since
the discarded state cannot be recovered, and the next acquisition's session
verification decides whether the saved material still signs in. A session
close closes every binding whatever one reports, and raises the first failure
after the pass. A lease no call was ever handed, such as one whose acquisition
finished after its tool call gave up, is released by its acquisition's name
when the service took that name, never closed by reference, since a later
binding that joins it would hold the same reference. A service that took no
name holds nothing by it, so such a lease is closed by its answered reference. Revocation and deletion also wait for a close already running
on the profile, so neither answers while its signed-in browser is up. A
failure worth retrying, such as a browser that never started, is answered
`503` rather than `409` in both response modes, so the worker retries it. Revocation and deletion also wait for a browser still starting on the
profile: it has loaded the session, so revocation ends that start at once,
and with its reservation gone it publishes no lease and stops. The service owns the end of each start, as it owns a close,
so a cancelled acquisition cannot cut that browser's shutdown short, and a
shutdown that raises is logged and still lets revocation pass. Before a binding acquires a profile, any retired binding of
that profile must land the close it owes, since that close is by reference and
the new binding would join the same lease; while it cannot, the bind is refused
as retryable, and an unconfirmed save it reports lands nothing while its close
by reference is still owed. A session close keeps every binding it has not finished closing,
including after a cancellation, for the next pass. A browser service from before names
refuses the field with `400`; the worker then asks that request again unnamed,
and treats a `404` for the release route as nothing held only for a name it
sent under no known instance token; for a name sent under one, the `404`
leaves the release unconfirmed and it is reported `profile_not_saved`. Every request asks
named first, so a restored image is named again with no restart, and an image
rolled back alone keeps serving, with leases whose answer was lost ending at
expiry as before. So does a lease such an image answered after the call that
asked for it stopped waiting: the image hands a resumed worker of the same
attempt that very reference, so closing it could stop a browser another worker
adopted, and it is left to expire. A provider a session retired, or left at
shutdown, stays reachable until it has both closed its lease and reported
every save it owes. A browser that has not started in
sixty seconds is stopped and the acquisition fails as retryable, so a hung
launch frees the profile and its capacity. A repeat of a name whose first request is still in flight is answered as
retryable, not refused, since that request may yet publish: the worker keeps
the name owed, and a retry once the first has answered joins its lease. A new
acquisition has a new name and is admitted, so a session that switches away
from a profile and back within the same attempt can use it again. A refusal
the service answered to the name's only request published no lease, so it
owes no release; a refused retry proves nothing about the earlier request
whose answer was lost, which another instance may have published, so the
name stays owed. A release
that fails is retried at the next cleanup, and the provider holds the profile
while one is owed, but never past the longest lease lifetime after the
acquisition began: no lease of it can still exist then. Another run never
triggers the release while the attempt's own run is live: a newcomer is
refused the profile, as it is refused a live run's lease or starting browser,
and the attempt names its run for the sweep that releases bindings of ended
runs.

Each lease has its own reference. The reference digests a random value with
the lease's scope, so a later lease of the same run attempt never shares it,
and a close retried after its acknowledgement was lost cannot close that
later lease. A repeat acquisition that joins the live lease gets that lease's
own reference.

Closing a healthy lease seals the browser's storage state into the profile
before the profile is free again. The close is the service's own task, not
the request's: a cancelled request leaves it running, and a retried close
waits for it before answering. Reading the state is bounded to thirty seconds,
covering the lease's in-flight action; a close that cannot read it in time
closes the lease unsealed, as for an expired one. Neither the write of state
already read nor the browser's shutdown is ever cut short, since cutting
either would leave a write racing a later lease or a browser running with no
handle to stop it. Each that outlasts thirty seconds is logged as stalled,
with only its phase. Until the browser has stopped, the profile stays reserved
and the browser counts against the service's capacity. A close, release or
revocation that has waited twenty-five seconds, inside the worker's own
thirty-second read, answers as retryable while the close runs on; a retry
waits for the same close, so each request ends in bounded time and none
confirms a stop that has not happened. Waiting for the service lock counts
against the same bound, and so does the expiry a cancelled sign-in runs first. A sign-in's browser stops the same way, as the
service's own task outside the lock, counted against capacity with its profile
reserved until it has stopped. Every teardown, expiry included, waits for an
operation already admitted on the lease, so work that reached the site is
answered rather than cut off; an operation still queued when the close begins
is refused. A write that never
returns holds the store's own lock, so no later lease of the profile could
load it anyway; restarting the service, which drops every lease and
reservation, recovers from it.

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
the profile, a started write to keep the profile until it lands, a slow
browser shutdown never to be cut short, a cancelled close still to finish and
a retried one to wait for it, a retried close to spare a later lease of the
same attempt, a failed seal still to stop the browser, and a release to close
the lease its acquisition was answered with or joined, fence that acquisition
in flight, spare a later lease of the attempt when retried, take an unknown
name without effect, and admit a new acquisition. Provider tests require
another run to be refused, not to release, a live run's unanswered attempt,
including one that failed with no call waiting, an attempt's later unanswered
acquisition to keep its earlier one and extend the release horizon to its own
start, and an owed release to end once no lease could outlive it. Further
service tests require a browser that never starts to be stopped, a joining
acquisition to take the lease over, a retried release to wait for its close,
and remembered releases to stay bounded while an in-flight fence is kept. An HTTP contract test covers the release route
and its idempotency key. The policy tests require no
attempt after the deadline and no cut of a started one. A service test
requires the stage record. No production run has exercised this yet.

Two state-machine property tests drive random interleavings of these rules.
One drives the service through named and unnamed acquisitions, lost answers,
starts that finish, fail or are cancelled, closes, releases (raced and
retried), failing profile writes, expiry and restarts, with the table bounds
shrunk so they fill. The other drives the hosted provider through the real
client and service app over a transport that loses answers. They require a
name to answer to one lease only and never to bind one after its release; no
release or close to end a lease another holder keeps; the last holder's
release to end its lease and any start of that name; no answer of success
for a save that did not happen; the bounds above; cleanup never to end the
lease an attempt adopted; no name to be released again after its final
answer; and, once every run has ended and cleanup has run, no lease left
held. In the service each name's state is one ledger, with the lifecycle
above as its steps, and in the worker the names it owes are another.
