# ADR-0409. Recheck browser preconditions on completion

- Status: Accepted under the owner's browser work-package continuation
- Date: 2027-01-01
- Related: ADR-0164, ADR-0333, ADR-0350, ADR-0390, ADR-0405

## Decision

A page can switch accounts after an approved click and still display a
plausible receipt. Some readiness conditions, such as the presence of a
submit button, naturally expire on submission. Let the recipe author opt
in only for evidence expected to persist, such as the selected account.

An action may set the strict boolean `recheck_precondition_on_completion`
to true when `recheck_precondition` is already true. This binds the recipe
definition and inherits the target check's restrictions on evidence.
Omission and false preserve existing identities and behavior.

Evaluate the precondition against the projected observation that supplies
the postcondition result. This applies equally to a direct result and the
existing read after an inconclusive or lost response. Require positive,
unambiguous evidence under ADR-0350 before accepting success or a declared
rejection. A failed precondition after dispatch cannot establish what
happened to the write. Stop as `unverified`, preserve the sent effect and
completed steps, and allow only reporting. Never repeat the action.

The check adds no calls, waits or retries. It establishes evidence at
capture time only. No deployed recipe, public tool, permission or milestone
gate changes.

## Verification

Before the runner change, 21 static cases accepted outcomes without sufficient
account evidence. In six local Chromium cases, changed or missing account
evidence allowed a second approval request or an attributed rejection.
The regression tests cover immediate and recovered receipts, preserve
success and declared rejection for the intended account, and check for
exactly one server write. Live-site acceptance remains separate.
