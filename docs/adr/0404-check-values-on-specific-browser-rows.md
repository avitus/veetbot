# ADR-0404. Check values on specific browser rows

- Status: Accepted under the owner's browser work-package continuation
- Date: 2026-12-30
- Related: ADR-0164, ADR-0354, ADR-0364, ADR-0381, ADR-0401, ADR-0403

## Decision

A report can contain every expected order ID while showing a changed status
for one order. A reviewed extraction can now require specific records and
check their values together in one capture.

```yaml
distinct_by: [order_id]
required_rows:
  - {order_id: 17, status: Ready}
  - {order_id: 24, status: Closed}
```

Every mapping must include the full key. Additional fields must be required
extraction fields. Apply the same type and value bounds as ADR-0354. Allow
one to 50 distinct keys within the configured maximum and capture limit.
Reject conflicts with shared values, exact key membership, expected or
failure rows, and rechecked readiness rows. Omission and null preserve
the previous recipe digest. Configured requirements bind the recipe.

Use the complete visible collection and unique keys from ADR-0381. Other
records are allowed unless separate constraints exclude them. Match by
field name regardless of order. Each requested value must be present on
the row with that key. Strings compare exactly and equal numeric values
match. A missing record or different value stops as `insufficient_evidence`
before a branch or later action. Invalid rows remain `unverified`.

Repeat this check on the fresh result of an allowed stale retry. Never
combine evidence from different revisions. The check adds no calls or
permissions and cannot replay a write. It covers only visible records in
the pinned scope. No deployed recipe, public tool or milestone gate changes.

## Verification

Before enforcement, four static cases and two Chromium cases requested
approval despite missing or mismatched records. The Chromium cases changed
a value while preserving both keys on the initial read or a stale retry.

After enforcement, all 337 focused static and 69 focused Chromium cases
passed. Both mismatches stopped before branching, approval or a server
effect. Matching records allowed exactly one approved effect, including
after response loss and after a stale retry in an open shadow root.
Live-site acceptance remains separate.
