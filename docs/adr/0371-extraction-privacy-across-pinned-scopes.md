# ADR-0371: Extraction privacy across pinned scopes

- Status: Accepted under the owner's browser work-package continuation
- Date: 2026-12-03
- Related: ADR-0161, ADR-0311, ADR-0369
- Detailed design: `docs/plan/browser-automation.md`

## Decision

Apply the existing composed-ancestor privacy exclusions to every deterministic
extraction read, including pinned document-only tools and article extraction.
Restricting text traversal to the document does not authorize reading light-DOM
content assigned to a hidden, transparent or editable slot in an open shadow
root. Visibility and traversal scope are separate checks.

Collection discovery, row discovery, table-cell discovery, cell summaries,
referenced/native form labels and article timestamp-link discovery check their
composed ancestors within the existing visit budgets. Exhaustion preserves the
existing scan-limit/truncation or missing-link behavior; it cannot supply an
unchecked label, value or permalink. Every form reader prunes editor descendants;
legacy readers retain their original roster of editor metadata rows.

Keep document-only content traversal and ID resolution, open-shadow traversal
only for its pinned versions, and exclusion of closed-root/frame contents.
Visible collection and cell indexes now omit previously misclassified private
slotted content; they remain positional evidence, not stable identity. No tool
schema, version, provider request, action authority, approval, recipe, dependency
or gate changes. Older deployed providers and retained observations are not
retroactively repaired. This enforces the existing privacy contract rather than
adding a new browsing capability or weakening an engineering-plan requirement.

## Verification

Start with real Chromium assertions reproducing private slotted content in
document-only extraction and editor descendants becoming extra form rows.
Pair excluded and visible slot fixtures across legacy/current scopes, including
collections, rows, cell ordering, summaries, controls, native/referenced labels,
article excerpts and timestamp links. Preserve existing scope, bound, transport,
projection and replay coverage. Run focused and complete browser verification,
relevant static/contracts, lint, typing, architecture, reading-lane, citations
and strict documentation checks in the local sandbox. Local construction does
not establish production or live-site acceptance.

Construction evidence in a dedicated local Linux ARM64 sandbox:

- Red: `make test-browser-cases
  CASES=tests/unit/test_browser_extraction_privacy_real_chromium.py` initially
  failed 16 of 48 cases, exposing private slot contents and editor descendants.
  A second run of the two added privacy-exclusion/bounds tests failed eight of
  eleven parameterized cases, exposing unchecked values and article links.
  These were behavioral assertions, not setup failures.
- Green: the privacy module and existing extraction, shadow-extraction, article
  and collection-label modules passed all 177 cases in 157.22 seconds. The 59
  new cases pair legacy/current and visible/excluded reads, retain editor row
  rosters and verify cell/link budget exhaustion. Existing tests retain pinned
  content scopes, closed-root exclusions, bounded values and revision behavior.
- Concurrent `dev` work at `2ab2c2c0` was preserved before broader verification;
  the browser implementation and tests were unchanged by that integration.
- Broader verification passed 1,969 static cases, including browser, steering,
  architecture/reading-lane and integrated MCP reliability checks, and 180
  selected contracts. Formatting, lint and typing across 1,978 source files
  passed, as did citation reconciliation and strict documentation checks.
  No citation-ledger changes were needed. Reading Lane A is declared and
  required by the changed paths. Existing pytest/AnyIO deprecation warnings
  remain.
- The complete `make test-browser BROWSER_TEST_WORKERS=2` partition passed
  all 611 cases with no skips in 543.47 seconds on the combined code. This
  completes local acceptance for extraction privacy across pinned scopes;
  production delivery and live-site acceptance remain separate.
