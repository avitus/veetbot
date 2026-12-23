# ADR-0391: Recheck selected browser branches before action proposals

- Status: Accepted under the owner's browser work-package continuation
- Date: 2026-12-22
- Related: ADR-0314, ADR-0315, ADR-0350, ADR-0390

## Decision

A reviewed observation can skip an action when a report is ready and select
the action when the report is closed. Between that decision and finding the
button, the report can become ready while the button stays visible.

An action may declare `recheck_branch: true` to require the selected outcome
in every observation used to find its target. Require at least one reachable
incoming path. Every such path must lead directly from an observe branch.
An ordinary sequential step has no selected alternative to prove. Extraction
branches and typed-row waits depend on evidence outside a target window and
cannot supply the guard. An unreachable step skipped by a jump introduces
no path.

Use the checkpointed source, outcome and destination to identify the reviewed
condition. Check the source and edge against the recipe. Evaluate both
alternatives against the bounded content of each target window using ADR-0350's
projection rules, before selecting a region, following a continuation or
proposing an action. An action precondition remains independently required.
Earlier content and returned condition flags cannot prove the branch.

The result must match the exact selected alternative, even when both alternatives
lead to the same action. A positive `failed` result can therefore confirm a
branch that requires opening a closed report. A changed, missing, ambiguous
or conflicting result stops as `unverified`, as does a missing or inconsistent
branch record. Preserve the original branch and completed-step count. Do not
reroute, infer completion, ask for approval or dispatch the action.

The strict boolean defaults to false. Omission and false preserve existing
behavior and definition digests. True binds the recipe. The check adds no
browser call or polling and preserves the four-window limit. It applies
only during target discovery. It cannot guarantee the page stays unchanged
while approval is pending. Approval, live target and revision checks, policy,
grants and read-only reconciliation after dispatch remain in force. No public
tool, deployed recipe, dependency, permission or gate changes.

## Verification

Local Linux ARM64 sandbox, 2026-12-22

- `make test-static STATIC_TEST_WORKERS=0 PYTEST_ARGS=tests/unit/test_browser_workflow_branch_recheck.py`
  initially rejected the setting. After admitting it, ten cases still
  reached approval without positive evidence for the selected branch.
- Nine real Chromium cases reproduced the unwanted approval requests,
  including changed initial observations, region focus and later control
  windows.
- All 266 focused static cases passed. Coverage includes multiple incoming
  branches, a shared destination, inconsistent checkpoints, missing or
  clipped markers, definition identity and approval resumption.
- All 47 focused Chromium cases passed. Changed evidence blocked approval
  for both outcomes, including after a jump over a skipped action. A current
  marker in a focused open shadow root allowed the intended action. Replacing
  an approved control had no effect and a lost response produced one server
  effect.
- Broader verification passed 2,214 selected static cases and 192 contracts.
  The full `make test-browser BROWSER_TEST_WORKERS=2` run passed 686 cases
  with no skips in 728.71 seconds. Existing pytest deprecation warnings remain.
  Formatting, lint, type checking across 2,026 files, citations and strict
  documentation checks passed. Live-site and production verification remain
  separate.
