# ADR-0375. An explicit call request can name a previously confirmed recipient

- Status: Proposed. The owner authorized implementation on 2026-12-03.
- Amends [ADR-0213](0213-owner-requested-calls-without-confirmation.md) for immediate outbound calls in owner Chat.

The owner asked for a call to a family member. A call to that same person and
number already had a human-approved card. Chat asked for another approval
32 seconds after the new instruction because the message named the recipient
and its context included external material.

In an authenticated top-level Chat, an explicit instruction such as “Call my
mom and tell her I can talk after lunch” approves one immediate call. The
application checks the current message, call and approval-resolution scopes,
the deployed self-approval policy, ordinary message sensitivity checks and a
30-minute consent window. It
accepts a complete dial number addressed in the instruction or a name matched
to an owner-approved call within the 30-day retention period. For a name, use
the original owner message, its single call invocation, the number on the
resolved card and the retained dispatch and call records. Conflicting numbers
or insufficient evidence require an approval card. This creates no contact
directory or permanent grant. Erasing the historical call removes its evidence
from future authorizations. A separate owner instruction already authorized
from that evidence retains its single invocation and consent deadline. The
usual cancellation and supersession rules still apply. In PostgreSQL, a
deletion requires every run in every session belonging to that owner to have
reached a terminal state. A call awaiting its slot or another chat waiting for
approval returns an active-run conflict until those runs settle.

For this authorization the calling service supplies the current owner message
as the complete brief, with empty disclosed facts, a maximum of five minutes,
recording disabled and hangup on voicemail. External context can help locate
the proposed number. The application derives both authority and the outbound
content from owner evidence. An explicit voicemail request follows the ordinary
approval path. Reserve a single invocation under session admission, record its
arguments hash and audit the effective brief. Existing policy denials, the
operator switch and the dispatch reservation still apply. At dispatch, serialize
the request with session admission and check both queued follow-ups and the
latest owner message before claiming the owner-wide active call slot. For a
confirmed-recipient grant, recheck the consent deadline under the same lock.
It expires 30 minutes after the instruction or, for a name, when the last
matching owner-approved call reaches its 30-day cutoff, whichever comes first.
Both the approval and the call must be within that window. If historical
confirmation has expired, a new named request requires an approval card. A later
instruction admitted before the active reservation commits retires the call,
including during worker recovery. An instruction admitted after that commit
can arrive before the provider receives the call and does not cancel it.
The locked slot claim is the consent deadline boundary. A submission for a
committed claim may reach the provider after the deadline. A busy slot records
an unsent result for that invocation. Replaying it returns the same result.
Trying again after the slot frees requires a new invocation and its applicable
authorization.
For every outbound call, including one approved on a card, the executor
records an inactive dispatch alongside its effect watermark. Recovery can
retire it until the calling service has claimed the active reservation. If admission
is interrupted before provider submission, the service records that outcome.
Timeout handling and recovery use this record to report a retryable failure.
An unconfirmed provider submission remains uncertain. Write
international numbers with their explicit plus prefix. Scheduled calls
retain the ADR-0213 rules.
