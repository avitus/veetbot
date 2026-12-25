# ADR-0393. Remember Kindle sign-in on this device

Status: Proposed. On 2026-12-24 the owner explicitly authorized an opt-in
exception to ADR-0128 for Kindle. This also amends ADR-0127 and ADR-0387
for live lease renewal. No gate moves.

## Context

One Kindle login passed device verification three times in a day. A later
notebook visit met a challenge both after a normal close and after an
approval wait that outlasted the browser. A successful close saves storage
state. Expiry discards it, including any session updates since the last save.
The records do not tell us what Amazon changed or why it challenged the user.

## Decision

Offer **Remember on this device** in the Apple sign-in window for an existing
login whose origins are exactly `https://read.amazon.com` with optional
`https://www.amazon.com`. The default stays private. Choosing Remember starts
a fresh window with a dedicated, randomly identified WebKit store. The user
chooses this before entering credentials. WebKit keeps the session and other
website data on this device, including data the site writes before the user
cancels. Anyone with access to the unlocked app could see that account.

Bind the store to the server, credential, profile and exact origins. Keep
only binding metadata and the store identifier in preferences. Never open
Safari's store or use a shared default store. **Forget on this device** drops
the binding before clearing the store. Changing connections or credentials,
forgetting credentials, removing the login, or observing a revoked, missing
or changed profile also clears the local copy. A remote removal takes effect
locally when the app learns of it. Forget leaves the hosted login alone.

The owner still confirms the account before each handoff. Only the existing
filtered session goes to the isolated service. The verification comparison,
challenge checks, expiry, grants and revocation stay unchanged. Amazon may
reject either copy or request another sign-in.

For all hosted profiles, an extension of a live lease can also save its
session after a successful page operation. Skip an unused, busy or failed
page. Serialize capture and encrypted write with page operations and close.
Check expiry and closure again after capture. The service owns a started
write even if the worker disconnects. Renewal waits up to two seconds for it.
A failed checkpoint leaves the lease usable. A healthy close still saves
the latest state, and an expired lease still closes unsaved.

## Verification

The service contract covers recovery after expiry, failed operations, failed
capture and cancellation during a write. A synthetic Chromium site rotates
its session on each notebook visit, including across a nine-hour approval
wait and a fresh task. Apple tests cover consent, isolation and removal.
These checks do not establish live Amazon acceptance.
