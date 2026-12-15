# ADR-0382: Wait for readiness before reviewed browser extraction

- Status: Accepted under the owner's browser work-package continuation
- Date: 2026-12-12
- Related: ADR-0159, ADR-0328, ADR-0333, ADR-0365

## Decision

Reports can render an empty table before their rows arrive. A reviewed
extraction step can declare `wait_before_extract` using the existing bounded
browser condition. For example, a recipe can wait for a complete text line
such as “Report loaded” and declare “Report unavailable” as failure evidence.
This extends W4 readiness to W6 extractions. The existing `precondition` field
remains exclusive to actions.

Use the step's existing preliminary `browser.observe` call with `wait_for`.
Preflight validates these exact arguments against the pinned observe tool
before selecting the workflow. Only a successful, uninterrupted, same-origin
observation reporting `satisfied` supplies the revision for the separate
extraction call. Declared positive failure stops as `observed_failure`.
Missing, conflicting or unsuccessful evidence stops as `unverified`.
Authentication retains its ordinary suspension and verified resumption path.

A wait never completes the step or chooses an extraction branch. Even when
the condition checks a typed row, the runner requests the reviewed extraction
again at the wait's final revision. All count, coverage, distinct-key and row
checks apply to that fresh result. Readiness can change between captures.
Use extraction requirements for evidence that must hold in the result itself.

The initial read and any permitted stale recovery use the same wait. Each
wait retains the existing five-second and 21-read ceilings, including internal
row captures. There is no extra workflow call, retry allowance or action
authority. A failure to establish readiness cannot trigger an extraction retry.
Generation changes restart unfinished reading with the reviewed wait and
retain any spent recovery allowance. Earlier effects remain protected from
replay. Cancellation, steering, deadlines and normal run budgets still apply.

Omission or null preserves the plain preliminary call and existing recipe
digest. A configured condition binds the reviewed definition. The public
tool schemas, provider contract, deployed recipes, permissions, dependencies
and milestone gates stay unchanged.

## Verification

Local Linux ARM64 sandbox, 2026-12-12

- `make test-static PYTEST_ARGS=tests/unit/test_browser_workflow_extraction_readiness.py`
  initially failed 16 cases because the recipe rejected the field. After
  admitting the setting, 12 cases still failed because preflight and the
  preliminary reads ignored it. Six Chromium cases reproduced early
  extraction, false completion or missing readiness checks on recovery.
- The focused readiness, extraction, recovery and capability tests passed
  all 98 cases. They cover legacy identity, unsupported waits, absent or
  conflicting markers, positive failure, foreign origins, stale retry and
  verified sign-in. A generation change rechecks readiness while preserving
  the spent recovery allowance.
- `make test-browser-cases CASES=tests/unit/test_browser_workflow_extraction_real_chromium.py`
  passed all 17 cases. A delayed table returned the final value. A typed-row
  wait supplied its final revision to a separate extraction that saw a newer
  value. A failure marker on the recovery read prevented another extraction.
  An approved action with a lost response produced exactly one server effect
  while both the initial and recovery reads checked readiness.
- Broader verification passed 1,994 selected static tests, including architecture
  and reading-lane checks, and 171 contracts. The complete
  `make test-browser BROWSER_TEST_WORKERS=2` partition passed 631 cases
  with no skips in 542.46 seconds. Existing pytest deprecation warnings remain.
  Formatting, lint, type checking across 2,011 files, citations and strict
  documentation checks passed. Live-site and production acceptance remain
  separate from these local results.
