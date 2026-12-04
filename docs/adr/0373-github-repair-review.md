# ADR-0373. Review verified repairs on dev-veetbot

Accepted for implementation at the owner's request on 2026-12-03. Amends the
review destination in ADR-0372 and authorizes one exception to ADR-0281's
per-proposal approval and new-branch rules.

The owner gives standing authorization to publish each newly verified incident
repair to the literal GitHub branch `dev-veetbot`. The owner reviews commits
there. An ordinary chat-authored draft still uses the interactive PR workflow.
A failed reproduction or a regression without a verified fix stays private.

The repair transaction queues the tested draft in the existing proposal outbox.
The maintenance worker compares its files, digest, test SHA-256, owner, case,
release and passing controls to the durable repair receipt. It screens the
added lines and the commit message with the existing offline publication screen
before its first GitHub request. Before uploading the tree and commit, a
draft-version check atomically records permission to transfer the screened
content. Withdrawal before this check fences the transfer. Later withdrawal
records that screened objects might already be on GitHub or still in flight.
After preparing Git objects and obtaining the installation token, the publisher
reserves one ref request by comparing and advancing the durable draft version.
The existing proposal status records the version and prepared Git commit SHA so
that older releases can still decode a pending draft. The owner can recover the
prepared object on GitHub after the publisher stops mid-request.
A stale worker cannot reserve a request. After a reservation, successors only
inspect branch history unless GitHub explicitly rejected that specific request.
The rejection receipt names the reserved version, so a late response cannot
authorize another attempt after a different request. A surviving worker retains
an explicit denial until PostgreSQL commits the receipt. It retries that local
write on every outbox sweep, including an idle sweep, before granting any new
ref request. If the worker dies with no durable outcome, its successors have
only the reservation and follow the unconfirmed recovery procedure. Every new write requires a clean screen. Failures before dispatch retain a
write-capable retry after a six-hour backoff. One database session advisory lock
covers selecting the due proposals, publishing and saving their outcomes. A
second maintenance worker skips that sweep. No transaction spans GitHub I/O. If the worker has moved to a newer release,
it screens the complete outgoing files. Credentials stay with maintenance.

Create a missing branch from the tested release. On an existing branch, parent
the commit on its observed head and preserve all unrelated paths. Require the
source to have its released blob and mode and require a new regression path.
Advance the ref by fast-forward. A racing writer causes a retry against the new
head. A conflicting edit or a previously repurposed test path requires owner
attention. The case-specific test's commit history and a content-bound trailer
identify a successful write after a lost response. If either tested path has changed on the observed branch head, retain the
historical commit SHA and notify the owner of the later edits. The receipt identifies the
tested release; checks ran on that release with the repair applied.

The final publication receipt records the case’s draft slug, digest, outcome and
historical SHA alongside the owner notification in one transaction. Reopening
the draft preserves this audit record. A permanent refusal returns the draft to
the owner. After write retries run out, an unconfirmed alert is sent once and
maintenance checks only the branch history every six hours until it finds the published commit. An absent ref or unmatched history is an
unconfirmed observation while an earlier write might still land. This reconciliation
cannot write to the branch. The owner can explicitly close an unconfirmed case.
An unreserved repair can also be withdrawn before dispatch.
Closure releases the draft with a durable, owner-scoped disposition and the prepared
SHA. It does not claim that GitHub rejected an already authorized request. Promotion from this branch is a human decision.

## Verification

The PostgreSQL integration case exercises detection, verification receipt
matching, privacy refusal, outbox delivery and the final owner notification.
The GitHub adapter contract uses an installation-authenticated test remote to
cover branch creation, preservation of unrelated commits, a lost response after
a successful ref update, and refusal of an overlapping edit. The commit records
the tested base, regression digest, control suite and pass count for GitHub review.
