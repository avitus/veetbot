# ADR-0381: Require distinct keys in reviewed browser extractions

- Status: Accepted under the owner's browser work-package continuation
- Date: 2026-12-12
- Related: ADR-0334, ADR-0354, ADR-0364, ADR-0365, ADR-0380

## Decision

A reviewed workflow may need two different orders before proceeding.
Requiring exactly two rows still admits two copies of one order. An extraction
step can now declare `distinct_by: [order_id]` alongside its count requirements.
If order IDs are local to an account, use `distinct_by: [account, order_id]`
to compare the pair. The same order number can then appear in two accounts.

Only extraction steps admit this optional list of one to eight distinct
required field names. Match names exactly against the extraction schema.
Reject unknown, repeated, optional or ambiguous names. The configured list
binds the reviewed recipe definition. Omission and null preserve legacy
behavior and checkpoint identity.

Use the validated typed values in each row of the current extraction. Strings
compare exactly as extracted and numerically equal values compare equal.
Do not include row references or unselected fields in the key. This check
requires complete coverage even if `require_complete` is false. Omitted rows,
source or row scan limits, a byte limit or any duplicate key stop the step as
`insufficient_evidence` before matching expected rows or choosing a branch.
Missing or invalid required cells still stop as `unverified`. A complete empty
collection has no duplicates. Use `minimum_rows` to require positive evidence.

The same checks apply to a fresh result after stale-read recovery. No rows
are discarded, no key cache is retained and no retry or additional call is
introduced. A subsequent action still requires fresh discovery and normal
authorization. The guarantee covers one visible collection in its pinned
scope at capture time. Hidden records, other pages, semantic equivalence and
later site changes remain outside that guarantee. The public tool schemas,
provider contract, deployed recipes, permissions and milestone gates stay
unchanged.

## Verification

Local Linux ARM64 sandbox, 2026-12-12

- `make test-static PYTEST_ARGS=tests/unit/test_browser_workflow_distinct_rows.py`
  initially failed 18 cases because recipes rejected the field. After the
  validator admitted it, eight workflow cases and three Chromium cases still
  failed. Repeated keys and incomplete evidence could reach a later approval
  or select a branch after stale-read recovery.
- The final focused static run passed 158 cases covering key validation,
  recipe identity, typed and composite values, coverage limits, count rules,
  stale reads and branch selection. Numerically equal keys spelled `1`,
  `1.0` and `1e0` collide. Missing required values stop unverified.
- `make test-browser-cases CASES=tests/unit/test_browser_workflow_row_branches_real_chromium.py`
  passed all 17 cases. Repeated keys outside the matching row blocked a
  branch in document and open-shadow tables. The distinct collection reached
  ordinary approval and produced one server effect even after response loss.
- Broader verification passed 1,972 selected static checks, including
  architecture and reading lanes, and 171 contracts. The complete
  `make test-browser BROWSER_TEST_WORKERS=2` run passed all 624 cases with
  no skips in 541.06 seconds. Existing pytest deprecation warnings remain.
  Formatting, lint, typing across 2,010 files, citations and strict docs
  checks passed. Local verification does not establish live-site performance
  or production delivery.
