# ADR-0402. Enforce scheduled deadlines and deliver one failure alert per device

Proposed on 2026-12-28. Extends ADRs 0059, 0062, 0143 and 0280.

## Context

During a release, a scheduled job waited in the queue past its deadline,
published a feed and then failed. Run finalization and schedule accounting
both alerted the same devices. Separately, a scheduled sign-in wait remained
active past the run deadline and blocked later occurrences.

## Decision

Keep the deadline fixed at materialization. Start the schedule service after
the async worker in the same restart transaction. Check the deadline before
starting a saved job and before each broker request. An operation already
sent may have taken effect. Never replay it to repair a timeout.

Use the existing bounded maintenance scan of waiting runs. Only a run linked
to a schedule occurrence can expire through this path. The executor checks
the run deadline again and guards the transition from `WAITING_FOR_USER`
to `FAILED`. Close the suspended invocation and record the terminal event,
checkpoint and failure notification in the same transaction. Normal run
cleanup accounts the failure once. A sign-in window ending before the run
deadline still allows manual continuation under ADR-0280.

Keep both notification records and each device's mute settings. For the
same owner, run and device, a recorded successful delivery of either failure
notice covers the other. An unsuccessful attempt cannot suppress delivery.
This preserves the existing at-least-once transport contract if a process
dies after sending and before recording delivery.

## Verification

The scheduled lifecycle PostgreSQL regression checks the wait before and
after the deadline, a second maintenance pass and the next occurrence. The
job tests cover late starts and expiry between requests. The outbox contract
and dispatcher tests cover separate devices, retries and owner boundaries.
