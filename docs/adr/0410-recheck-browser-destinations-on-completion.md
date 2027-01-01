# ADR-0410. Recheck browser destinations on completion

- Status: Accepted under the owner's browser work-package continuation
- Date: 2027-01-01
- Related: ADR-0164, ADR-0350, ADR-0391, ADR-0405, ADR-0409

## Decision

Two accounts can lead to the same action. A recipe that already verifies
the selected account during navigation and target discovery can reuse that
condition when reading a receipt. Duplicating one account name as an action
precondition would exclude the other valid route.

Allow the strict boolean `recheck_destination_on_completion` on actions.
True binds the reviewed recipe. Omission and false preserve its definition
and existing behavior. Require one of two routes on every reachable path.

- With `recheck_destination`, the preceding conditioned navigation must
  be the action's only reachable predecessor. A branch cannot skip it.
- With `recheck_branch`, every incoming observation must itself require
  `recheck_destination`. Validate the checkpointed source, outcome and
  target against the recipe before using that source's navigation.

An action can change the state that selected it. For example, opening a
closed report can make it ready. Keep the full branch check during target
discovery. After dispatch, require the selected destination to hold in the
same bounded observation as the receipt, using ADR-0350's projection rules.
An independent completion precondition under ADR-0409 still has to hold.

Apply the check to direct results and existing read-only reconciliation.
If the route is inconsistent or the destination lacks positive evidence,
stop as `unverified` even if the page reports rejection. Preserve the
selected branch, prior progress and sent effect. Allow only reporting.
There is no new wait, read, retry, rerouting or authority to repeat a write.
No deployed recipe, public tool, permission or milestone gate changes.

## Verification

Before the runtime change, 42 static cases accepted success or rejection
without sufficient destination evidence. In local Chromium, eight cases
requested another approval and four attributed a rejection to the wrong
account. The fixtures exercise both routes and lost responses, check for
exactly one server write and allow a report to change state while its
account stays selected. This evidence covers the returned capture only.
Live-site acceptance remains separate.
