# ADR-0367. Report an outbound call in the chat that requested it

- Status: Accepted by the owner on 2026-12-02
- Date: 2026-12-02
- Amends [ADR-0325](0325-chat-reports-a-finished-call.md) and clarifies [ADR-0130](0130-browser-task-budget.md).

## Context

A completed outbound call generated a notification and had a stored summary.
The requesting conversation carried a browser profile. Under ADR-0325 that
alone caused maintenance to skip the report. The placing turn also repeatedly
checked the pending call before the post-call result arrived.

## Decision

Include an owner's open, top-level Chat with a browser profile in ADR-0325's
existing delivery path. On acceptance the placing turn should acknowledge
dispatch and finish without polling for the outcome. A completed call can then
produce one assistant message in the same chat, even after the placing turn ends.

The report run holds only the existing call-read scope. It reads the identified
call through the governed reader, treats the record as third-party content and
summarizes the outcome. A browser binding applies to the owner's ordinary
turns. It must confer no browser tools or profile access on this unattended run.
The owner's next turn uses its normal context plan.

Keep ADR-0325's eligibility checks for owner identity, open conversation,
schedules, child runs and active turns, its opt-out, its time limits and its
transactional duplicate suppression. Previously settled dispatches stay settled.

## Verification

Exercise the dispatch and completion paths in a browser-bound conversation.
Check that a pending call leaves the chat available, completion produces one
visible assistant summary in that session, the report can read its call, and
it cannot use browser tools or redial. Verify ordinary browser-enabled owner
turns around the report and that an already open client picks up the new message.
