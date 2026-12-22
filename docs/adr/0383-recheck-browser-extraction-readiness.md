# ADR-0383: Recheck readiness in reviewed browser extraction results

- Status: Accepted under the owner's browser work-package continuation
- Date: 2026-12-12
- Related: ADR-0350, ADR-0354, ADR-0365, ADR-0382

## Decision

A report can start refreshing between a successful wait and the read that
returns its rows. A recipe that needs the ready state to hold in both reads
can set `recheck_readiness: true` on an extraction with `wait_before_extract`.
For example, a report that changes from “Report loaded” to “Loading” stops
the workflow even if its old rows still match an action branch.

After validating the extraction and its rows, evaluate the reviewed condition
once against the same bounded observation that supplied the rows. Use the
shared projected evidence rules from ADR-0350. Ignore the extraction's
condition flag and all earlier observations. A single positive success lets
the normal count, coverage, key and row requirements proceed. A declared
failure alone stops as `observed_failure`. Missing, ambiguous or conflicting
evidence stops as `unverified`. Neither outcome selects a branch, advances
the step, requests an approval or starts another retry.

A typed-row condition must match the extraction's collection kind, index,
ordered field definitions and row limit. Reject a zero maximum for this case.
Each read keeps its own pinned scope. The recheck uses the extraction result's
validated scope, including open shadow roots where supported. A positional
match does not establish persistent collection identity. The observation is
bounded and cannot guarantee that the page stays ready after capture.

The same check runs on a successful stale retry. It adds no browser read,
polling time, replay permission or action authority. The flag is a strict
boolean. Omission and false preserve existing behavior and checkpoint
identity. True binds the reviewed definition. Public tool schemas, deployed
recipes, provider contracts, dependencies and milestone gates stay unchanged.

## Verification

Local Linux ARM64 sandbox, 2026-12-12

- `make test-static STATIC_TEST_WORKERS=0 PYTEST_ARGS=tests/unit/test_browser_workflow_extraction_recheck.py`
  initially failed 25 cases because the field was unknown. After validation
  was added, 11 cases exposed advancement despite changed or missing evidence.
- Five real Chromium cases reproduced the issue. A changed row still completed
  the workflow and four changed markers still led to approval requests.
- All 157 focused static cases passed, including recipe validation, digest
  compatibility, clipped evidence, control state, conflicting markers,
  stale recovery and misleading condition flags.
- All 42 focused Chromium cases passed. Changed markers stopped before
  approval and a changed row stopped before completion. An unchanged row in
  an open shadow root verified successfully. A ready report followed by
  an approved action produced one server effect even with a lost response.
- The broader run passed 2,031 selected static tests and 171 contracts.
  The full `make test-browser BROWSER_TEST_WORKERS=2` partition passed
  639 cases with no skips in 566.66 seconds. Existing pytest deprecation
  warnings remain. Formatting, lint, type checking across 2,012 files,
  citations and strict documentation checks passed. Live-site and production
  verification remain separate.
