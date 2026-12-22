# ADR-0388. The account shown decides when a page never goes quiet

- Status: Accepted by the owner on 2026-12-22, first for lease checks, then for sign-ins.
- Amends ADRs 0128, 0147 and 0175 for sites with a site definition. No gate moves.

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

At a configured site, a lease check and the signed-in copy of a device or
remote sign-in wait at most three seconds from the document for the page's
requests, the wait for an idle network included. If they finish, nothing changes. If they do not, the configured account decides:

- The page is read every half second until it shows the exact ready evidence
  and the exact account, under ADR-0175's unchanged rules.
- After each reading the page is looked at again, and must still be at the
  configured origin and path; another origin the profile allows does not count. A sign-in or security
  challenge, another path or another origin refuses the session: a lease as
  `tool.browser.authentication_required`, a sign-in as `session_unconfirmed`.
- An account that has not appeared is not evidence of a signed-out session.
  The check goes on to its existing thirty-second limit and then fails as it
  does today, naming the `settle` stage.

The signed-out control still waits for every request, unless it has already
asked to sign in or left the page. Read too early, a control that has not drawn
the account would pass for one that never shows it. A site with no definition has
no account to look for, so both its copies keep the full wait.

## Consequences

A page can show the account while a request that would end the session is still
open. The lease then opens on a session the site is about to refuse, as already
happens when a site ends a session just after a check. Later page reads still
report a sign-in page, and origin limits, approvals and grants do not depend on
this check.

A sign-in can save its session while such a request is open. If that request
would have replaced a cookie, the older one is saved, and the next lease check
or page read may ask the owner to sign in again.

A configured site whose signed-out page stays on the same path, asks for nothing
and never goes quiet still cannot be signed in to.

A profile with no site definition is not affected.

## Verification

Service tests require a lease when the account shows on a busy page, a wait
when it is not drawn yet, no lease and no sign-in request when it never shows,
and refusal when the page asks to sign in or moves. For both kinds of sign-in
they require a save when the account shows, and none when it never does, when
the page asks to sign in, or when the control shows the account too; the control
must keep the full wait. A runtime test requires the
bounded wait to report an unfinished page. A real-Chromium test holds an
ordinary request open through a sign-in and a lease; before this change each
stopped at its limit in `settle`, as production's lease check did. No production run has exercised
this yet.
