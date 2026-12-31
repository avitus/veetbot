# ADR-0403. Verify the expected set of browser extraction keys

- Status: Accepted under the owner's browser work-package continuation
- Date: 2026-12-30
- Related: ADR-0354, ADR-0364, ADR-0365, ADR-0380, ADR-0381, ADR-0401

## Decision

Two orders can have distinct IDs and belong to the right account while one
of them replaces an expected order. A reviewed extraction that needs both
records may add an exact set of keys to its existing field definitions.

```yaml
distinct_by: [account, order_id]
expected_keys:
  - {account: A, order_id: 17}
  - {account: A, order_id: 24}
```

Require one to 50 unique mappings. Every mapping must specify exactly the
required fields in `distinct_by` using the typed value bounds of ADR-0354.
The set size must satisfy the row limit, minimum and any maximum. Reject
keys that contradict shared field requirements and row predicates whose
keys fall outside the set. Omission and null preserve the previous definition
digest. The configured list binds the recipe.

Keep ADR-0381's complete coverage and uniqueness requirements. Compare
typed tuples by field name across the current extraction. Row order and
mapping order do not affect acceptance. Strings compare exactly and equal
numeric values match. A missing, extra, duplicate or substituted key stops
as `insufficient_evidence` before row branching or a later action. Invalid
rows still stop as `unverified`. Repeat the check on a stale retry without
combining results, polling or replaying an action.

This covers only the visible collection in the pinned scope. Keys cannot
authorize actions or establish website truth. No deployed recipe, public
tool, permission, dependency or milestone gate changes.

## Verification

The initial schema rejected the new setting. After schema support, five
static cases reached approval with the wrong set of records. Two Chromium
cases reproduced an unwanted approval after an account ID was replaced
on the first attempt or during stale recovery.

All 310 focused static and 64 focused Chromium cases passed after the
change. A substituted key stopped the workflow before approval. Reordered
keys allowed one approved server effect, including after response loss and
after recovery in an open shadow root. Live-site acceptance remains separate.
