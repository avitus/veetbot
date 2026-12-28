# ADR-0401. Require values in every extracted browser row

- Status: Accepted under the owner's browser work-package continuation
- Date: 2026-12-27
- Related: ADR-0334, ADR-0354, ADR-0364, ADR-0365, ADR-0381, ADR-0399

## Decision

A report can show the expected account heading and a matching order while
also containing orders from another account. A reviewed extraction can
require a common value across the visible collection. For example, a recipe
extracting an order ID and account can declare

```yaml
all_rows_match:
  - {name: account, column: 1, type: string, value: "A"}
```

Use one to eight required typed fields from ADR-0354. Match definitions
by unique field name, including column, type and required status. A subset
in any order is valid. Reject duplicate names, optional or unknown fields,
a zero maximum and contradictory values in expected, failure or rechecked
readiness rows. Omission and null preserve the original definition digest.
The configured list binds the reviewed recipe.

After schema validation require at least one row and complete coverage
under ADR-0334. Check every specified value in every row of that extraction.
Compare strings exactly and numeric values by equality. Do not discard
nonmatching rows. Empty results, omitted rows, scan or byte limits and value
mismatches stop as `insufficient_evidence` before row decisions or further
actions. Invalid required cells still stop as `unverified`. Count, key and
individual row checks remain independent. Apply the same rules after stale
recovery without adding calls or replaying effects.

The check covers the selected visible collection within the pinned scope.
It cannot establish website truth, hidden rows or account ownership. The
collection label remains informational under ADR-0369. No public schema,
deployed recipe, permission, dependency or milestone gate changes.

## Verification

In the Linux ARM64 sandbox the recipe initially rejected the field. After
schema support, seven static cases still reached approval. Chromium reproduced
unwanted approvals for mixed accounts, an omitted row and an account change
on stale recovery.

All 333 focused static and 87 focused Chromium cases passed after the
change. The three affected reports stopped before a branch or approval.
Matching rows allowed a single approved effect, including after a lost
response and after a stale retry in an open shadow root. Live-site
acceptance remains separate.
