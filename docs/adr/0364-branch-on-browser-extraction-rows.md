# ADR-0364: Branch on positive browser extraction rows

- Status: Accepted under the owner's browser work-package continuation
- Date: 2026-12-02
- Related: ADR-0164, ADR-0314, ADR-0334, ADR-0354
- Detailed design: `docs/plan/browser-automation.md`

## Decision

Extend reviewed extraction steps with optional `failure_row` and the existing
forward-only `branches` object. Both `expected_row` and `failure_row` are required
to branch; a failure row is valid only with branches. Each row uses the existing
bounded required typed fields and must match the extraction schema exactly.
The alternatives must have distinct values. Destinations retain ADR-0314's
strict forward indexes and may end the recipe. No loops, expressions or
page-authored destinations are admitted.

After the ordinary fresh extraction and schema/count/completeness checks,
evaluate both predicates against that extraction's own revision and pinned scope.
Exactly one success match and no failure match selects `satisfied`; exactly one
failure match and no success match selects `failed`. Missing alternatives stop
`insufficient_evidence`. Duplicates or evidence of both alternatives stop
`unverified`. A provider condition flag cannot select a branch. Invalid results,
origin changes, authentication interruptions and failed reads retain their
existing stops or suspension; no additional extraction or polling is added.

Use the existing persisted branch cursor and receipt. Count only executed steps,
checkpoint the choice before proceeding, and preserve current definition,
generation, cancellation and budget fences on resume. A terminal failure branch
reports `observed_failure`. A branch may lead to a fresh action proposal under
current policy and ordinary approval; it cannot reuse a target or approval.
Action verification and uncertain-effect reconciliation still cannot branch or
replay a write.

Omitted/null failure rows preserve legacy recipe digests and existing expected-row
behavior. Configured alternatives and destinations bind the recipe definition.
This checks retained visible rows, not website truth or whole-page uniqueness;
completeness remains a separate requirement. No public tool schema, provider
capability, deployed recipe, permission, dependency, milestone or gate changes.
No engineering-plan requirement is weakened.

## Verification

Start with red contract and execution regressions. Cover positive alternatives,
neither/both/duplicate rows, invalid and incomplete evidence, forged flags,
strict forward destinations, exact schemas and legacy identity. Real Chromium
must prove a ready row skips an unnecessary action, a closed row reaches normal
approval, changed/hidden/editable rows cannot authorize a branch, and response
loss never duplicates an effect. Preserve resume fences and preflight checks.
Run focused tests and broader browser verification in the local Linux sandbox,
plus lint, typing, architecture, lane, citation and strict documentation checks.
Construction evidence does not establish production or live-site acceptance.

Construction evidence in the local Linux ARM64 sandbox:

- Red: `make test-static
  PYTEST_ARGS=tests/unit/test_browser_workflow_row_branches.py` first failed
  18 cases because extraction branches/failure rows were not admitted. After
  admitting the closed contract, nine execution cases still failed to route or
  report the positive alternatives. Both stages now pass through local row
  evaluation and the existing persisted branch mechanism.
- The initial focused workflow suite passed 152 cases. It includes existing
  expected-row and observe-branch regressions and adds extraction-branch resume
  checks for generation/definition changes, cancellation, expiry and call caps.
  Further cases cover every extraction completeness bound, minimum row counts
  and pinned extraction/action capability preflight.
- `make test-browser-cases
  CASES=tests/unit/test_browser_workflow_row_branches_real_chromium.py` passed
  all twelve cases. Ready and open-shadow rows skip unnecessary actions; a closed
  row reaches ordinary approval. A branch can skip an intermediate action and
  retain its cursor through approval. Missing, hidden, editable, duplicate and
  conflicting rows cannot choose an action. A changed row is evaluated afresh.
  Lost action responses reconcile without a second effect, and failed action
  verification cannot branch. Each case performs exactly one extraction.
- Final lint and formatting passed, and typing checked 1,965 source files.
  `make test-static test-contract
  PYTEST_ARGS='tests/unit tests/contract tests/gates -k "browser or run_steering or pending_input or owner_request"'`
  passed 1,822 static tests and 171 selected contracts. Existing pytest/AnyIO
  deprecation warnings remain. Architecture checks passed with Reading Lane A
  declared and required by the changed paths.
- The complete registered real-browser partition passed all 483 cases with
  `make test-browser BROWSER_TEST_WORKERS=2` (659.30 seconds, five existing
  dependency deprecation warnings). Citation repair and strict documentation
  checks passed; no citation-ledger changes or milestone/gate moves were needed.
