# ADR-0399. Recheck browser destinations during extraction

- Status: Accepted under the owner's browser work-package continuation
- Date: 2026-12-27
- Related: ADR-0347, ADR-0350, ADR-0365, ADR-0383, ADR-0398

## Decision

A navigation can verify the account while the report is loading. The page
can then switch accounts on the same origin and still show a ready table.
A recipe needs to verify the destination and report readiness independently.

Allow `recheck_destination: true` on a reachable extraction immediately
after a navigation with a postcondition. Require every path to enter the
extraction through that navigation. A branch may select the navigation, but
an edge that jumps directly to the extraction would bypass verification
and makes the recipe invalid. Existing action routing stays unchanged.

Apply the projected evidence rules of ADR-0350 to both the preliminary
observation and the capture containing the rows, including on a stale retry.
Require the configured text, region, location or control evidence in each.
Typed-row destinations would require another extraction on the preliminary
read and are ineligible. A readiness wait or returned condition flag cannot
establish the destination. All readiness and row checks still apply.

Stop before requesting or accepting rows if the current destination check
fails. A positive declared failure yields `observed_failure`. Inconclusive
or conflicting evidence yields `unverified`. Neither completes the step,
chooses a row branch, requests approval or triggers another retry.

The strict boolean defaults to false. Only true changes recipe identity.
The check adds no browser calls, permissions, dependencies or public tool
changes. It cannot guarantee the page stays unchanged after capture.
No deployed recipe or milestone gate changes.

## Verification

In the Linux ARM64 sandbox, the schema initially rejected the setting.
After admitting it, ten static cases incorrectly completed the workflow.
Four Chromium cases requested approval after the account marker changed
before the extraction or in its result, on the first attempt or a stale retry.

The 27 destination-specific cases, 307 focused workflow tests and 100
focused Chromium cases passed with the check in place. An account change
blocked the request or the outgoing row decision. Stable destinations
allowed a single approved server effect, including after response loss
and on recovery with a table in an open shadow root. Live-site acceptance
remains separate.
