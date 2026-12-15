# ADR-0380: Bound visible row counts in reviewed browser workflows

- Status: Accepted under the owner's browser work-package continuation
- Date: 2026-12-12
- Related: ADR-0334, ADR-0354, ADR-0364, ADR-0365

## Decision

A reviewed extraction can require an inclusive `maximum_rows`. For example,
when a report should have exactly one entry, set both `minimum_rows` and
`maximum_rows` to one. An additional unrelated entry then prevents the next
action even if the expected entry is present. The existing `row_limit` still
controls how much the browser reads. Reducing that limit cannot prove that
the collection contains no further rows.

The maximum is a strict integer between the minimum and the extraction's
row limit, inclusive. Zero requires a complete empty collection and is
incompatible with a required positive row or row branches. Omission and null
preserve the existing recipe digest and behavior. A configured maximum,
including zero, binds the reviewed definition. Only extraction steps admit it.

Every maximum requires complete coverage, even when `require_complete` is
false. After checking the extraction status and schema, stop with
`insufficient_evidence` for too many rows, omitted rows, either scan limit
or the byte limit. Apply this before evaluating typed rows or choosing a
branch, including after stale-read recovery. A missing collection or invalid
result still stops unverified. No extra calls, retries or replay of earlier
effects follow from a count mismatch. Ordinary approval still applies to
any later action.

The count covers visible rows in one selected collection and pinned scope
at capture time. It cannot establish site-wide uniqueness, hidden records,
or the state of a later page. No public tool, provider, recipe catalog,
permission, dependency, milestone or gate changes.

## Verification

Local Linux ARM64 sandbox, 2026-12-12

- `make test-static PYTEST_ARGS=tests/unit/test_browser_workflow_extraction_requirements.py`
  initially failed 19 cases because the recipe rejected the new field. Once
  the field was admitted, eight focused workflow cases and five Chromium
  cases failed because excess rows and incomplete scans could still advance.
- After enforcement, all 127 focused requirements, row-branch and stale-read
  recovery cases passed. The legacy digest is unchanged. The checks include
  malformed thresholds, zero, all four coverage limits and branch suppression
  when a matching row appears alongside an extra row.
- `make test-browser-cases CASES=tests/unit/test_browser_workflow_extraction_requirements_real_chromium.py`
  passed all 16 cases. They cover document and open-shadow tables, exact and
  empty counts, omitted rows, ordinary approval and a prior action whose
  response was lost. Each prior action reached the fixture server exactly once.
- Broader verification passed 1,941 selected static tests, including the
  architecture and reading-lane checks, and 171 contracts. Formatting, lint,
  type checking across 2,009 source files, citation reconciliation and strict
  documentation checks passed. The citation ledger had no changes.
- The full `make test-browser BROWSER_TEST_WORKERS=2` partition passed all
  619 cases with no skips in 540.03 seconds. Existing pytest deprecation
  warnings remain. This verifies local behavior. Live-site performance and
  production delivery remain separate.
