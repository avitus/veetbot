# ADR-0388. A lease check decides on the account a page shows, not on network quiet

- Status: Proposed. On 2026-12-22 the owner reported the X briefing still failing.
- Amends ADR-0147 and ADR-0175 for lease checks only. ADR-0128's sign-in
  verification is unchanged. No gate moves.

## Context

A saved session at a configured site is checked before its lease opens: the
protected page loads, its application requests must all finish and stay quiet
for 500 ms, and then the page must show the configured account.

Production records for the scheduled X briefing on 2026-12-21 and 2026-12-22
show the page's hosts all contacted within about six seconds, then the check
ending at its thirty-second limit in the `settle` stage. The occurrences of
2026-12-17, 12-18 and 12-20 timed out in acquisition too, before that stage
was visible. ADR-0387 let a later call join a slow acquisition, but this one
never finishes, so the joining call failed as well.

Which request stays open is not recorded. ADR-0147 excused one kind, an
established event stream. A feed can hold others, such as a long poll or media
fetched in parts, and listing kinds would repeat this failure with the next one.

## Decision

A lease check waits at most three seconds for the page's requests. If they
finish, nothing changes. If they do not, the configured account decides:

- The page is read every half second until it shows the exact ready evidence
  and the exact account, under ADR-0175's unchanged rules.
- After each reading the page is looked at again. A sign-in or security
  challenge, another path or another origin refuses the session as
  `tool.browser.authentication_required`.
- An account that has not appeared is not evidence of a signed-out session.
  The check goes on to its existing thirty-second limit and then fails as it
  does today, naming the `settle` stage.

Device and remote sign-ins still wait for every request. They decide whether to
save a session, so they keep the stronger rule.

## Consequences

A page can show the account while a request that would end the session is still
open. The lease then opens on a session the site is about to refuse, as already
happens when a site ends a session just after a check. Later page reads still
report a sign-in page, and origin limits, approvals and grants do not depend on
this check. The session was fully verified when it was saved.

A profile with no site definition has no lease check and is not affected.

## Verification

Service tests require a lease when the account shows on a busy page, a wait
when it is not drawn yet, no lease and no sign-in request when it never shows,
and refusal when the page asks to sign in or moves. A runtime test requires the
bounded wait to report an unfinished page. A real-Chromium test holds an
ordinary request open; before this change it reproduced production's
`lease verification did not finish (settle)`. No production run has exercised
this yet.
