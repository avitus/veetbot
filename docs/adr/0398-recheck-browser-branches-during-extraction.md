# ADR-0398. Recheck selected browser branches during extraction

- Status: Accepted under the owner's browser work-package continuation
- Date: 2026-12-27
- Related: ADR-0350, ADR-0365, ADR-0382, ADR-0383, ADR-0391

## Decision

A reviewed observation can select a report by account. A page can switch
accounts while the table stays ready and the rows still satisfy the recipe.
The workflow needs fresh evidence for the selected account before those
rows can advance it or trigger an approval request.

Allow an extraction to set `recheck_branch: true`. Apply ADR-0391's rules
for reachable incoming paths. Each must branch directly from an observation
whose alternatives can be evaluated in a single capture. A sequential step,
an extraction branch or a typed-row wait cannot supply that evidence.

Verify the recorded source, outcome and destination against the recipe.
Require the same positive outcome in the preliminary observation before
requesting rows and in the extraction observation before accepting rows.
Evaluate the bounded content under ADR-0350. A wait status or earlier
observation cannot prove the branch. A selected `failed` outcome needs its
own positive failure evidence even when both outcomes lead to the same step.

Missing, conflicting, changed or ambiguous evidence stops as `unverified`.
Keep the selected branch and completed-step count. Do not reroute, act or
request approval. If the branch holds, the ordinary readiness and row checks
still apply. Only then may a row branch replace the incoming decision.
Repeat the checks on the existing bounded stale retry. A branch mismatch
never starts a retry.

For this check or ADR-0399, the runner binds a private verification
flag to the queued extraction call, including on retry and resume. Only
these calls carry the flag to the hosted browser. Ordinary extractions
retain their existing behavior and tool arguments cannot set the flag.
On guarded extractions, Playwright verifies the bounded page
text, semantic regions, location and visible controls in the same synchronous
renderer evaluation that reads the rows. Keep Playwright's own disabled
state only if the document and enclosing shadow roots of the controls
had no attribute or child-list mutations during the control reads. This
can reject unrelated DOM changes on guarded pages. If the evidence no longer agrees
with the observation, discard the capture and invalidate its references
under the existing stale-page rules.

The strict boolean defaults to false. Only true changes recipe identity.
There are no new browser calls, permissions, tool schemas, dependencies,
deployed recipes or gate changes. The check covers the two observations
and cannot guarantee that the page stays unchanged after capture.

## Verification

In a Linux ARM64 sandbox the extraction initially rejected the setting.
After schema support, ten static cases incorrectly advanced the workflow.
Four Chromium cases requested approval after a real account marker changed
before extraction or in the result, on the first attempt or a stale retry.

With both checks in place, all 193 focused static and 63 Chromium cases
passed. A changed preliminary read blocked the extraction request. A changed
result preserved the original branch and blocked the next action. A stable
account allowed one approved effect, including after response loss and in
an open shadow table after stale recovery. Live-site verification remains
separate.
