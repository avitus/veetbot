# ADR-0390: Recheck browser action preconditions during target discovery

- Status: Accepted under the owner's browser work-package continuation
- Date: 2026-12-22
- Related: ADR-0315, ADR-0327, ADR-0333, ADR-0350, ADR-0383

## Decision

A page can finish loading an account, then switch accounts while a workflow
looks for a button. The first readiness wait can succeed even though the
observation containing the button no longer shows the expected account.

A reviewed action can set `recheck_precondition: true` to require its existing
`precondition` in every target observation. After the ordinary bounded wait,
check the initial target read, region selection, focus and any advertised
control continuations before using their contents. A navigation destination
condition still applies independently and is checked first. The precondition
must hold even if the destination wait reported success.

Use the shared evaluator on the bounded content of each observation. A prior
capture or a returned condition flag cannot supply this evidence. Require a
unique match for a control and its requested state, a complete text line, a
complete region or an exact location under ADR-0350's projection safeguards.
If a marker is outside a focused region, that region cannot prove it. Reject
typed-row preconditions for this option because they require another capture.

Only satisfied evidence permits further discovery or an action proposal.
Declared failure alone stops as `observed_failure`. Missing, ambiguous or
conflicting evidence stops as `unverified`. Neither stop requests approval,
restarts discovery or sends an action. The check adds no browser calls or
polling and retains the four-window budget. It does not guarantee the page
will stay ready while approval is pending. Dispatch still checks the approved
target, revision, policy and grants. Response loss still permits only read-only
reconciliation.

The flag is a strict boolean specific to actions. Omission and false preserve
recipe identity and existing behavior. True changes the definition binding.
No public tool, deployed recipe, dependency, permission or milestone changes.

## Verification

Local Linux ARM64 sandbox, 2026-12-22

- `make test-static STATIC_TEST_WORKERS=0 PYTEST_ARGS=tests/unit/test_browser_workflow_readiness.py`
  initially failed seven cases on the unknown recipe field. With validation
  alone, 16 cases across the readiness and destination tests still requested
  approval without current evidence.
- Seven Chromium regressions reached approval after a change, conflicting
  evidence or a focus read that excluded the ready marker.
- All 227 focused static cases passed. They include combined navigation and
  action checks, the four-window limit, forged condition flags and refusal
  of potentially clipped URLs before requesting a continuation.
- All 72 focused Chromium cases passed. A declared failure stopped before
  focus, a missing marker stopped before approval, and an open shadow root
  with current evidence allowed the intended target. Replacing an approved
  control had no effect. A lost response produced exactly one server effect.
- The broader run passed 2,173 selected static tests and 192 contracts.
  The complete `make test-browser BROWSER_TEST_WORKERS=2` partition passed
  668 cases with no skips in 599.04 seconds. Existing pytest deprecation
  warnings remain. Formatting, lint, type checking across 2,025 files,
  citations and strict documentation checks passed. This is local evidence.
  Live-site and production acceptance remain separate.
