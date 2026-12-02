# ADR-0365: Bounded stale workflow extraction recovery

- Status: Accepted under the owner's browser work-package continuation
- Date: 2026-12-02
- Related: ADR-0164, ADR-0334, ADR-0354, ADR-0364
- Detailed design: `docs/plan/browser-automation.md`

## Decision

A reviewed extraction step may opt into `retry_stale: true`, a strict boolean
defaulting to false. This extends ADR-0164's conservative extraction stop only
for a failed `browser.observe` extraction with `tool.browser.page_changed`.
It does not retry successful but insufficient, invalid or conflicting evidence,
timeouts, provider failures, authentication interruptions or uncertain outcomes.
Omitted/false settings preserve existing behavior and recipe identities; true
binds the definition. No public tool schema or deployed recipe changes.

One stale extraction may queue one ordinary fresh observation, then reissue
only the extraction using that observation's current revision. This replaces
the generic recovery read for this failure; it does not stack another recovery
chain. The step may recover once, and consumes the existing three-read run-wide
recovery allowance. Persist the used step before the recovery read is dispatched;
resume and profile generation changes cannot reset it. Both calls spend ordinary
workflow/run time, step and call budgets, and honor cancellation and owner steering.

The recovery observation must succeed without interruption on the recipe origin.
It cannot complete the step or provide historical evidence. A second stale
extraction stops unverified without another recovery read. All existing schema,
count, completeness, expected-row and positive-branch checks still apply to the
retried result. Subsequent actions require fresh targets and ordinary authority.
Earlier actions, action reconciliation and navigation are never retried by this
mechanism. Authentication retains the existing suspension path, not an automatic
credential or retry path. No permission, dependency, milestone or gate changes;
no engineering-plan requirement is weakened.

## Verification

Begin with red contract and composed execution tests. Cover the opt-in and legacy
identity, a single successful recovery, repeated stale reads, non-stale failures,
failed/foreign/interrupted recovery observations, shared recovery and workflow
bounds, persisted allowance across resume, and row requirements/branching after
recovery. Real Chromium must invalidate the initial revision, prove the fresh
retry succeeds, and count earlier approved effects exactly once, including after
response loss. Run focused and broader browser checks, lint, typing, architecture,
reading-lane, citations and strict docs checks in the local Linux sandbox.
Construction does not establish production or live-site acceptance.

Construction evidence in the local Linux ARM64 sandbox:

- Red: `make test-static
  PYTEST_ARGS=tests/unit/test_browser_workflow_extraction_recovery.py` initially
  failed 18 cases because the setting was not admitted. With schema support,
  eleven cases still failed because recovery did not re-extract or preserve the
  reviewed allowance. These were behavioral failures, not setup failures.
- The initial focused extraction/row-branch suite passed 73 cases. The final
  recovery module passed 30 cases, including strict opt-in identity, positive
  row branches and ordinary approval after recovery, repeated/non-stale failures,
  missing and invalid evidence, shared recovery and workflow bounds, and failed
  recovery reads. The allowance is checkpointed before dispatch. The verified-authentication
  continuation path advances the profile generation but retains the
  used allowance, so another stale extraction stops without another recovery.
  Cancelling the authentication wait performs no further work.
- `make test-browser-cases
  CASES=tests/unit/test_browser_workflow_extraction_real_chromium.py` passed all
  ten cases. Ordinary and open-shadow pages invalidate the first revision and
  return changed live rows on the retry. Repeated invalidation stops after two
  extraction attempts. Earlier approved writes occur once, including response
  loss followed by read-only reconciliation. Legacy extraction behavior remains
  covered in the same registered browser module.
- Broader verification caught an unnecessary catalog lookup on successful reads
  in the existing reclaimed-invocation accounting regression. Recovery ownership
  now consults the recipe only for an explicit stale-read failure; the existing
  regression remains unchanged.
- Final broader checks passed 1,852 browser/steering static tests and 171 selected
  contracts, plus lint, formatting and typing across 1,966 source files.
  Architecture checks passed; Reading Lane A is declared and required by the
  changed paths. Existing pytest/AnyIO deprecation warnings remain.
- After integrating advancing `dev` at `4c28565b`, 129 selected workflow,
  recovery, model-stream and runtime tests passed. The complete browser partition
  passed all 488 cases with no skips in 509.77 seconds using two workers in a
  dedicated local ARM64 VM. Shared-VM runs interrupted during resource contention
  are not counted as passing evidence. Citation reconciliation and strict
  documentation checks passed without local citation-ledger changes.
