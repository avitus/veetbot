# ADR-0405. Recheck browser destinations at branch decisions

- Status: Accepted under the owner's browser work-package continuation
- Date: 2026-12-30
- Related: ADR-0314, ADR-0347, ADR-0350, ADR-0391, ADR-0398, ADR-0399

## Decision

A site can change accounts after navigation while the report still says
ready. A reviewed observe step can require the destination condition and
its own report condition to hold in the same observation.

Allow the strict boolean `recheck_destination` on observe steps, including
plain reads and waits without branches. When true, require a reachable
step entered only through the immediately preceding navigation. That
navigation must have a condition that can be evaluated in the observation
itself. Typed-row destinations would require separate extraction and are
ineligible. Omission and false preserve existing definitions and behavior.
True binds the reviewed recipe.

Before completing the observation or selecting either alternative, evaluate
the navigation condition using ADR-0350's projected evidence rules. Neither
the earlier verification nor the report's condition status proves that the
destination still holds. Positive destination failure stops as
`observed_failure`. Missing, clipped, ambiguous or conflicting evidence
stops as `unverified`. Neither outcome selects a branch.

When an action or extraction requests `recheck_branch`, verify both the
selected outcome and its source's opted-in destination on each existing
branch check. This includes later target windows, the preliminary read,
the capture returning rows and any allowed stale retry. Failure of either
check stops as `unverified` and preserves the checkpointed choice. It cannot
reroute, propose an action or replay a write.

The checks add no browser calls or polling and cannot guarantee an account
stays selected after capture. No deployed recipe, public tool, permission,
dependency or milestone gate changes.

## Verification

The original schema rejected the setting. After admitting it, static tests
still accepted switched accounts and missing or conflicting evidence.
Five Chromium cases requested approval after an account switch before
the branch decision, before extraction or in the returned rows, including
during stale recovery.

The focused checks passed across 384 static and 108 Chromium cases.
Changing the account stopped all five paths before approval or a server
effect. A stable account allowed one approved effect, including after a
lost response and after stale recovery in an open shadow root. Static
coverage includes clipped markers, bypassed navigation and account changes
in initial and continued target windows. Live-site acceptance remains separate.
