# ADR-0384: The Scale VP sign-in is renewed from Settings, and the owner is told before it ends

- Status: Proposed (drafted at the repository owner's request, 2026-12-14)
- Date: 2026-12-14
- Amended: 2026-12-17 (decision 7: an ended sign-in has its own failure code and marks
  the row; production showed `ready` for an ended ceremony grant, and the model
  was told nothing about renewing it)
- Related: ADR-0071, ADR-0124, ADR-0291
- Amends: ADR-0153 (the grant can be renewed without the terminal ceremony) and
  ADR-0255 (one operator row offers the sign-in routes; a refused refresh
  notifies the owner)
- Detailed design: `docs/plan/tool-system.md`

## Context

The owner asked that the Scale VP token be refreshed whenever it fails. It
already is. The bridge refreshes sixty seconds before expiry and again on a
`401` (ADR-0153), and an owner-added server refreshes near expiry and on a
refused call (ADR-0255). Production showed a different cause.

The service ends a sign-in thirty days after it was made, however often its
refresh token rotates. Three sign-ins ended that way:

| Sign-in | Made (Pacific) | Last good refresh | First refusal |
| --- | --- | --- | --- |
| `svp_read`, first | 2026-10-05, afternoon | 2026-11-03 or 2026-11-04 | 2026-11-04 16:00 |
| `svp_read`, second | 2026-11-06, 10:09 to 16:06 | 2026-12-05 16:00 | 2026-12-07 09:00 |
| `scalevp`, owner-added | 2026-11-03 10:21 | 2026-12-02 19:33 | 2026-12-03 19:39 |

ADR-0153 attributed the first ending to the service's move to public clients.
That move blocked the ceremony; the refresh had already been refused on
2026-11-04, on the thirtieth day. No refresh can extend a sign-in the service
has ended. Only a new browser sign-in can.

Two things made each ending expensive. Nothing told the owner: the bridge
failed every scheduled call for a week as `tool.server_error`, and the
owner-added server went quietly to `sign_in_required`. And the bridge's
recovery is the terminal ceremony on a machine with a browser, followed by
moving a file onto the host as root.

The owner chose, on 2026-12-14, to be warned before a sign-in ends and to
renew the bridge's sign-in from Settings.

## Decision

1. **The bridge's row offers the sign-in routes.** With both
   `AGENT_SVP_ENABLED` and `AGENT_MCP_SERVERS_ENABLED`, the `svp_read` row
   reports `authentication: sign_in` and stays `managed_by: operator`.
   `POST /v1/mcp-servers/svp_read/sign-in` and the existing callback renew it.
   Access, removal and sign-out stay `409`: the row is still the operator's.
   No route, scope or model-callable tool is added.

2. **The bridge exchanges the code, so the platform still holds no token.**
   The platform makes the single-use state and the PKCE verifier, keeps the
   state's hash and the sealed verifier in the row ADR-0255 already uses, and
   receives the authorization code at its callback. It hands the code and the
   verifier to the bridge package through a child process,
   `python -m svp_mcp renew start` and `renew complete`, as one JSON object on
   standard input. The child registers the public client, builds the
   authorization URL from its own constants, exchanges the code at its fixed
   token endpoint, proves the new grant against the API and replaces its state
   file under its lock. It answers with one JSON line or one stable code. No
   token, and no Scale VP endpoint, enters core; the import boundary of
   ADR-0153 is unchanged.

   Only the bridge completes this sign-in. The callback refuses an operator
   row's attempt when its process has no bridge for it, spending the state and
   exchanging nothing. The verifier is sealed under its own context, so the
   ordinary callback path cannot open it. That holds for a release from before
   this decision too: after a code-only rollback, an attempt still pending
   fails closed instead of putting a Scale VP grant into the platform's store.

3. **Renewal replaces a grant; it never makes the first one.** Both commands
   refuse unless the state file already exists and is valid. The ceremony
   remains the only way to enable the integration. A failed renewal leaves the
   file as it was. The replacement file is reserved before the code is spent,
   as it is before a refresh.

   **Every renewal is confirmed, as the ceremony is.** An existing grant shows
   that data use was confirmed once, not that the browser will sign in as the
   same account: a different one would change what every authorized chat and
   scheduled run reads. The platform cannot tell the accounts apart, since the
   tokens are the bridge's and say nothing it may rely on. So a renewal is the
   same explicit, confirmed operation as the ceremony, whichever account it
   ends with. The sign-in route refuses a bridge's row with `409` unless the
   request carries `data_use_confirmed: true`, before anything is registered
   or sent, and the app shows the data-use notice and sends that only when the
   owner continues. The notice says to use the same account unless a change is
   meant.

   **A renewal replaces the grant only on evidence that the new one reads.**
   `complete` fetches the API document with the new token and requires `200`.
   A refusal, an outage, a rate limit or a missing document all leave the
   grant in place as it was; the ceremony's allowance for a document in the
   wrong place does not apply, because here there is a working grant to lose.

   A running bridge stops using the old grant at once. It notes which file its
   cached token came from and checks that with one `stat` before each use, so
   a token that is still live is dropped when the file has been replaced.

4. **The row records when, not what.** A completed renewal stores
   `signed_in_at` and `signed_in_by` in `mcp_server_authorizations`, with the
   bridge's client id and the authorization server's description as the bridge
   reported it. The token columns stay null. That description carries one new
   optional member, `sign_in_lifetime_seconds`: the bridge reports thirty days
   from a package constant, and the platform does not assume one. A sign-in
   ends at `signed_in_at` plus that lifetime.

   The grant can be in place when the platform never read the bridge's answer:
   the child timed out after replacing the file, or the API stopped before its
   write. The platform names each attempt by its state's hash, and the bridge
   keeps a receipt beside the grant: that name, the time, and one digest of
   the grant's refresh and access tokens. Both tokens are in it because a
   service may hand back a refresh token it issued before, while a new sign-in
   always brings a new access token; a renewal that returns the very grant
   already in place is refused, since nothing was renewed. The receipt is
   written before the grant is renamed into place and keeps, beside the new
   entry, the entry of the grant still there; each token rotation adds the new
   digest before the rotated grant is in place.

   While the receipt can be written, it therefore describes the grant that is
   there or reports nothing. It cannot describe a grant that was never
   installed, a renewal that stops before installing its grant erases nothing,
   and a stop between the two writes loses no renewal. A renewal that cannot
   write its receipt installs nothing, so every grant a renewal put in place
   has one. The guarantee's limits, set out under Consequences, are about
   rotation: one whose receipt cannot be written, and one made by a release
   from before this decision. After either, `status` reports no renewal; if
   that renewal had not been recorded yet, the row keeps its earlier sign-in
   time and the owner is warned early, or, with no earlier time, is not
   warned at all.

   One renewal is exchanged at a time: while an attempt's exchange is in
   flight, another attempt's callback is refused before the bridge is asked
   for anything. Overlapping installs are therefore possible only beside an
   exchange abandoned for more than five minutes, and the rules that follow
   are for that case.

   The recorded sign-in only moves forward. The bridge's lock orders the
   grants, not the answers, so an older attempt's answer can reach the
   platform after a newer renewal was recorded; it then changes nothing and
   appends no event, and its callback reports `superseded`, not `signed_in`,
   which the app shows as another sign-in being the one in use. The callback
   also asks the bridge which renewal is in place before it records its own,
   so an attempt already replaced by one not yet recorded is `superseded` as
   well and leaves no record. `signed_in` is reported only for the attempt
   the bridge itself names as in place, and only if no other attempt's
   exchange is in flight when the row is written under its lock; when the
   bridge cannot be read or names none, or another exchange is in flight, the
   answer is treated like one never read, reports `failed`, and is left to
   the sweep. An answer for the renewal the sweep has already
   recorded is that same renewal and reports `signed_in`. "Later" is the bridge's order, not the wall clock's:
   a renewal is dated after the one it replaces and after the sign-in the
   platform last recorded, which the platform passes with the code, even if
   the host clock was set back between them, at the cost of a recorded time
   ahead of the clock by that step.

   `python -m svp_mcp renew status` reports the receipt's renewal when it
   names the grant in place, and the lifetime. Each sweep asks it, once any
   attempt has had five minutes from the start of its exchange to finish,
   and the row follows the bridge. A
   renewal whose time differs from the recorded one is recorded whichever
   attempt made it, since the bridge names the grant in use; so an installed
   renewal survives a later attempt that fails. A lifetime
   that differs is corrected, which restores one an earlier release dropped
   when it rewrote the row. An attempt still marked as exchanging is cleared.
   A renewal recovered this way is signed in by the owner who authorized
   that attempt: the callback records them in a process event named for the
   attempt when its exchange begins, apart from the row, whose pending owner a
   later attempt replaces. Without that record the row supplies someone to
   alert: the owner who last began a renewal, then the previous signer, then
   the principal the process serves. The description is the row's
   existing JSON document, so the schema revision does not move and a release
   without this change reads the same rows.

5. **The owner is warned three days ahead and told at the end.** An hourly
   maintenance sweep reads when each sign-in ends. Within three days
   of it the owner who signed in gets one alert, and at or after it one more;
   the bridge's row then reads `sign_in_required`. An owner-added server's
   lifetime is not known, so nothing is predicted for it: it alerts once, when
   its refresh is refused and the row signs out. That alert is queued after
   the sign-out has committed, so an outbox that cannot take it never undoes
   the sign-out. It is best-effort by decision: a process that stops between
   the two steps sends none, and no retry intent is kept, since that would tie
   the sign-out to the outbox again. Settings and the next call's failure
   still show the state. Each alert is deduplicated by
   the sign-in's own time, so a renewal is warned about afresh.

6. **The alert is an `ops_alert`.** Signal `mcp_sign_in`, reason
   `ops.mcp_sign_in.ending.<server_id>` or `ops.mcp_sign_in.ended.<server_id>`.
   The lock-screen text names the server and says where to renew it. It is
   conditional, "if you have not renewed it since", because an alert names one
   sign-in and can arrive after the owner has replaced it, and the notify role
   reads no MCP rows to withdraw it. No notification kind, database constraint
   or client enumeration changes.

7. **The model and Settings are told the truth about a refused grant.** When
   the service refuses the bridge's refresh, the bridge fails with a code of
   its own, `svp.sign_in_ended`. One request the service answers with `401` or
   `403` stays `svp.credential_rejected`: a refused request does not end the
   sign-in. `svp.sign_in_ended` reaches the model under the same code, and the
   platform's fixed message for that code says the sign-in has ended and that
   the owner renews it in Settings, on the `svp_read` row. The model reads the
   platform's message for a failure's code and never the failure's detail, so
   the instruction needs a code of its own. Where this deployment offers no
   Settings renewal for the row, as when owner-added servers are disabled,
   the code reaches the model as `svp.sign_in_ended_ceremony` instead, whose
   message says the operator's sign-in ceremony renews it.
   `svp.credential_rejected` reaches the model as `tool.server_unauthorized`.
   Both were `tool.server_error`.

   The runtime also records the refusal, as a content-free
   `settings.mcp_servers.sign_in_refused` process event written once for each
   recorded sign-in, and the row reads `sign_in_required` while the sign-in
   that event names is the one recorded. A renewal recorded later starts with
   no refusal against it. A refused call that began before a recorded renewal
   is not held against that renewal. The record is best-effort: a call that
   cannot write it fails the same way, and the next refused call writes it.

   The refusal is held against the grant the bridge used. With
   `svp.sign_in_ended` the bridge reports, as `signed_in_at` in the failure's
   structured content, the time its receipt records for the renewal that
   installed the refused grant: the same time Settings records as that
   sign-in's. It is a time, never the grant. The platform keys the refusal by
   that sign-in, whichever sign-in it has recorded so far, so a refusal of a
   renewal installed but not yet acknowledged shows once that renewal is
   recorded, and a refusal of the grant a renewal replaced never counts
   against the renewal. A grant no renewal made, the ceremony's, or one whose
   receipt could not be written, carries no time, and its refusal falls back
   to the recorded sign-in and the call-time rule above.

   A refresh is refused only when the token endpoint names a grant-ending
   error (RFC 6749 section 5.2): `invalid_grant`, an expired or revoked
   refresh token, or `invalid_client`, a client registration that is gone.
   Any other `400`, `401` or `403`, or one with no readable error code within
   4 KiB, is `svp.provider_rejected`: that request failed, the sign-in still
   stands, and Settings is not told to renew it.

8. **The Apple client offers one action on that row.** A built-in row whose
   authentication is `sign_in` shows "Sign in again", or "Sign in" once it has
   ended. Pressing it shows the data-use notice with Continue and Cancel; only
   Continue starts the sign-in. It never shows access, removal or sign-out.

## Alternatives

- **Retry the refresh harder.** The refresh is not failing; the grant is
  gone. More attempts change nothing.
- **Exchange the code in the platform and hand the grant to the bridge.**
  Less code, since the ADR-0255 gateway already exchanges codes. It would put
  the grant in the API process and copy the service's endpoints into core.
  ADR-0153's rule that the platform never holds the grant is a security
  property, and this request does not need it weakened.
- **Replace the bridge with the owner-added `scalevp` server.** That server
  reaches the hosted MCP endpoint and has one-tap sign-in already. Its tools
  differ from the REST reads the daily schedule names, and both of its calls
  in production failed as unreachable.
- **Learn an owner-added server's lifetime from its last ending.** A grant can
  also end because the owner revoked it at the provider, and a lifetime
  learned from that would warn at once after every sign-in.
- **A new notification kind.** It would widen two check constraints and three
  closed lists in two languages for an alert the health-check kind already
  carries.
- **A column for the sign-in's end.** A migration makes the release
  incompatible with a code-only rollback, and the catalog-preserving rollback
  in `docs/deployment.md` names the current revision pair. One optional JSON
  member costs neither.
- **Ask the service to stop ending sign-ins.** The right fix if its operator
  agrees, and compatible with this one: a sign-in that never ends is never
  warned about once the bridge stops reporting a lifetime.

## Consequences

The owner renews once every thirty days, from the app, with one Google
sign-in. A renewal made early simply starts the next thirty days. Running
bridge processes adopt the new grant at their next token read.

The receipt is a second file beside the grant, not a member of it. An earlier
release refuses a grant file with a member it does not know, so the grant's
shape is unchanged and a rollback still reads it. A renewal that cannot write
its receipt fails and leaves the grant in place alone; the owner signs in
again once the disk has room. Two limits remain, both about rotation, where
the grant matters more than its description. The first is a rotation whose
receipt could not be written, a full disk for one: it goes ahead, and `status`
then reports no renewal. The second is a release from before this decision,
which rotates the grant without touching the receipt. Either matters only for
a renewal that neither its callback nor a sweep had recorded before the
rotation, which leaves the row with its earlier sign-in time, or with none
after a first renewal.
Where the row already holds a sign-in time, the error is on the early side:
the row shows an older sign-in than the grant in place, so the warning and the
`sign_in_required` status come before the service ends the sign-in, never
after. Where it holds none, which is a first renewal from Settings whose
receipt and answer were both lost, there is nothing to count from: no warning
is sent, and the status stays `ready` until the service refuses a call. That
call marks the row `sign_in_required` and tells the model to have the sign-in
renewed (decision 7). The next renewal from Settings that is recorded corrects
the row in either case.

The grant in production today came from the ceremony and has no row, so it
shows no time until its first renewal from Settings, and `ready` until the
service refuses it. That renewal is also its recovery. The ceremony records
nothing in general: a file restored that way after a Settings renewal leaves
Settings counting from the earlier renewal, early, and one restored after a
refusal leaves the row reading `sign_in_required`, until the owner renews
there once more. The deployment guide says so.

The thirty-day figure is an observation, not a published contract. If the
service shortens it, the bridge still fails closed and the model now says why;
only the warning would be late. If it lengthens it, the owner is warned early.
Changing the constant takes effect at the next renewal, when the bridge
reports it again.

The API process now starts a child that reaches the service's authorization
server. Its units already allow writes to the grant's directory, and the child
inherits only the grant's path.

Offline tests cover the two commands, the child-process adapter, the routes,
the sweep, the alert text and the failure mapping. No renewal has run against
the real service; the first one in production is the live check.
