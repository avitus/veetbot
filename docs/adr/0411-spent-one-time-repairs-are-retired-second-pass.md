# ADR-0411: Spent one-time repairs are retired, second pass

- Status: Accepted (the owner asked on 2027-01-01 for one-time code that is
  no longer needed to be removed; production reads below)
- Date: 2027-01-01
- Related: ADR-0050, ADR-0155, ADR-0202, ADR-0241, ADR-0266, ADR-0342,
  ADR-0358
- Amends: ADR-0241 (the recovery command and its Delivery section); ADR-0342
  decision 14 (a script card stored with an offer "can still be resolved with
  `approve_for_request`"); ADR-0050 decision 1 (a title derived at read time
  for sessions that predate the stored title)
- Detailed design: `docs/plan/memory-reconsolidation.md`,
  `docs/plan/tool-system.md`, `docs/plan/policy-and-approvals.md`,
  `docs/plan/http-api-and-streaming.md`, `docs/plan/conversation-titles.md`

## Context

ADR-0266 retired five pieces of code that existed only to repair or bridge a
state production no longer had. The 2027-01-01 maintenance audit listed what
has become spent since. Four candidates were settled by read-only production
counts taken that day and by listing the off-host backup bucket. The oldest
retained backup is dated 2026-12-06, so every backup that can be restored
post-dates the October repairs, and the restore path in
`docs/plan/operational-hardening.md` replays no repair.

- **`agent memory reconsolidations recover-legacy` (ADR-0241).** The one
  owner row in `reconsolidation_owners` holds a cutover activated at
  2026-10-15T19:05:44Z with a recovery receipt of 2026-10-23T20:55:22Z. No
  row of `people_heads` lacks `memory_attribution`. No current write can
  produce one: both repositories store the footprint with every insert and
  update of a head, purging a payload keeps the head's key, and migration
  `ea3210a1b005` backfilled every head that still had a payload. The command
  acts only on an unrecovered cutover with unknown erased heads, a state that
  neither production, a fresh database, a new owner nor a retained backup can
  hold.
- **The "Allow for this request" offer on a stored script card (ADR-0342
  decision 14).** No pending approval carries a script offer. The last
  release that wrote one ended on 2026-12-22, and a card expires within 24
  hours (`approval_expiry_seconds` is at most 86,400), so a card restored
  from a backup of 2026-12-06 to 2026-12-22 is already past its expiry.
- **The read-time title recovery (ADR-0050 decision 1).** No session has a
  null title and a `user.message.created` event. Every path that writes a
  first top-level message stores the title in the same transaction
  (`RunService`, and the HTTP submission state machine that paired surfaces
  share). A session a feature creates for its own runs carries that feature's
  title (schedules, delegation, device triage, skill review, People import,
  email threads) or is operational email work, which takes no first-message
  title. The recovery ran one extra events query on each read of an untitled
  session, and the in-memory repository never had it.
- **`agent memory reconsolidations forward-only` (ADR-0202).** The cutover is
  established and recovered in production, and a repeat returns the stored
  boundary. A fresh database or a new owner does not need it: with no
  unknown head, dreaming is ready with no boundary and the whole bank is
  eligible.

The same reads kept two tolerances the audit also listed: 3,496
`email_records` assessments still carry a legacy registry revision (the
ninety-day window passes on 2027-01-19), and 426 approvals have no stored
`policy_reason_text`.

## Decision

1. `agent memory reconsolidations recover-legacy` is removed with its proof
   validator, `PublicReconsolidationService.recover_legacy_dreaming`,
   `PeopleStore.recover_legacy_attribution`,
   `ReconsolidationStore.restart_full_inventory` and
   `SessionDeletionRepository.deleted_at`, which only the recovery called.
   The stored cutover keeps `recovered_at` and `recovery_digest`. Both
   repositories still read a cutover that carries a receipt as history: no
   active cutoff, the whole bank eligible, and a head with unknown
   attribution still blocks the owner.
2. `agent memory reconsolidations forward-only` stays. It is the only writer
   of a cutover, and the cutover's read path stays as ADR-0202 specified it:
   source resolution, the inventory cursors, the digest recheck, the date on
   the review page and the migration's downgrade refusal. The shared
   repository case, the unit tests and the PostgreSQL lock and rollback tests
   of that read path reach their state through the command's service and
   store methods. Retiring the command alone would leave those methods
   reachable only from tests; retiring the cutover with its read path is a
   change to the forward-only design, not the removal of a spent repair. With
   the recovery command gone, no command lifts a cutover: it is permanent, as
   ADR-0202 first specified.
3. A script card's stored offer can no longer be accepted.
   `approve_for_request` whose `request_grant.tool_name` is
   `sandbox.run_code` answers 409 `request_grant_unavailable` before reading
   the approval, as it always has with code mode off. The card stays pending:
   it can be approved once, denied, or left to expire. The approval record
   and `ApprovalView` keep `script_request_grant_offer`, because resolved
   approvals carry it and MagicPath approvals use it (ADR-0358), and the
   request body still accepts the tool name. `ScriptRequestGrantResolution`
   and the constants for the offer text and the `script.request_grant.created`
   event are removed.
4. `PostgresSessionRepository` no longer derives a title from the first
   `user.message.created` event and no longer writes one during a read.
   `get`, `list` and `close` return the stored title, as the in-memory
   repository does. `set_title_if_missing` and the title pass are unchanged.

## Consequences

- No gate statement, route, event schema, view shape or migration changes.
- A retry of an `approve_for_request` that an earlier release applied to a
  script card answers 409 instead of replaying the stored view.
- A session restored without a stored title stays untitled, which the app
  shows as `New conversation`. So does an untitled operational session that
  receives an owner message after its first run; the plan never gave such a
  session a first-message title.
- Running `forward-only` for an owner whose attribution is complete would
  exclude that owner's existing evidence from dreaming for good. The runbook
  says when the command applies.
- The evidence for each removal is the production read recorded here. The CLI
  help names no retired command; the plan sections and ADR-0241, ADR-0342 and
  ADR-0050 record the retirement as history.
