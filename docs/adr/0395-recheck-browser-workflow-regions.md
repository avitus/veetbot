# ADR-0395: Recheck the focused region before browser actions

- Status: Accepted under the owner's browser work-package continuation
- Date: 2026-12-26
- Related: ADR-0308, ADR-0315, ADR-0327, ADR-0390, ADR-0391

## Decision

A page can reuse a form for a different account while keeping the same
button. The initial region match and a valid handle alone cannot establish
that the account is still the one the recipe selected.

A reviewed action with `target_region` may set `recheck_region: true`.
Require exactly one complete match of the reviewed kind and normalized
text in each focused observation, including later control windows.
Its reference must equal that observation's `focus.region_ref`. Check
before selecting controls or following a continuation. Missing, clipped,
changed or ambiguous evidence stops the workflow as `unverified` without
requesting approval or dispatching the action.

The browser compares the root node with the retained nodes in the same
bounded capture, after priority sorting. A retained root shares its current
reference with focus. If omitted, the root keeps a focus reference for
ordinary continuations but cannot prove this guard. A matching descendant
cannot substitute for it. Providers returning separate references also
fail closed for guarded actions. No selector, handle or node index crosses
the provider boundary.

The strict boolean defaults to false. Omission and false preserve legacy
recipe identity. True changes the definition digest. Keep ADR-0327's initial
selection failures, four-window limit and ordinary approval and reconciliation
rules. This adds no calls and makes no guarantee about changes after discovery
while approval is pending. No deployed recipe, public schema, permission or
milestone gate changes.

## Verification

In the Linux ARM64 sandbox, the focused static tests first rejected the
setting. After schema support, seven cases still requested approval with
insufficient evidence, including a change on a later control window. Two
real Chromium cases reproduced approval after an account change or a
matching form nested inside the changed root.

All 156 focused workflow and Playwright unit cases and ten Chromium workflow
cases passed after implementation. Both changed forms stopped without approval
or effect. An open shadow form with a higher-priority child succeeded.
Replacing the approved button produced no effect. A lost response produced
one server effect. Live-site and production acceptance remain separate.
