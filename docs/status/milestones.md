---
title: Milestones
---

# Milestones

This page is the human-readable summary of every milestone and the work still
open. It is a projection of the authoritative, machine-readable
[`project-state.yaml`](project-state.yaml): `make docs-check` fails when a
milestone appears here under the wrong group, under a stale title, or with a
checklist that disagrees with that file's `open_items`. Update the state file
first; this page follows it.

The **verified gate ceiling is Milestone 14** (290 gates in the current registry). The
parallel workstreams below advance their own gates independently but never
move that ceiling; it advances only when Milestone 15 completes. Which gate belongs to which milestone is the
[milestone map](../plan/milestone-map.md); the authoritative acceptance
criteria live in the [engineering plan](../plan/engineering-plan.md).

## At a glance

On December 22, 2026, the API, public site and documentation all served
`20261223-011135-4353278` from [PR 295](https://github.com/avitus/veetbot/pull/295).
Eight pull requests have reached `main` since, the latest being
[PR 303](https://github.com/avitus/veetbot/pull/303) on December 31. Each
passed hosted CI on its final head with every review thread resolved, and the
application, site and TestFlight delivery jobs succeeded on each merge. The
January 1, 2027 review read GitHub and the repository; it did not read the
served release identity, and it moved no milestone.
Across milestones 0 through 35, **22 are complete and 14 are in progress**.
The registry still has 91 placeholders across seven milestones. The table
counts checks with an implementation, including those that require a separate
release bundle or live acceptance. A check counts here even if it has yet to run.

| Milestone | State | Gates with checks | What remains | Who acts |
| --- | --- | --- | --- | --- |
| 15 Operational hardening | In progress | 0/16 | All sixteen host gates remain open. The application monitor is running | Engineering, then owner |
| 18 Email integration | In progress | 17/17 | Owner mailbox smoke and work-only draft smoke | Owner |
| 21 Memory distillation | In progress | 31/31 | Final-head review; evidence for formation@11, which production selects; Sol/Astra study | Engineering; owner |
| 24 SMS | In progress | 12/12 | Physical-iPhone verification | Owner |
| 25 WhatsApp | In progress | 12/12 | Meta ceremony, live smoke | Owner |
| 26 Email experience | In progress | 28/33 | Private evaluations, cost calibration, two-account acceptance | Owner with engineering |
| 27 Bland calling | In progress | 12/14 | Dashboard and live checks; final-head review | Owner; engineering |
| 28 People | In progress | 0/36 | All 36 gates unbound; verification, evaluations, review | Engineering; owner |
| 30 Advisory approval | In progress | 5/5 | Threshold calibration and enforce decision; final-head review | Owner; engineering |
| 31 Email unsubscribe | In progress | 22/23 | iPad detail layout, mailbox smoke; final-head review | Engineering; owner |
| 32 Memory reconsolidation | In progress | 2/24 | Measured quality failures, remaining integrated gates and release evidence | Engineering |
| 33 General memory recall | In progress | 12/12 | Production check of standing semantic recall; staged implementation and comparative activation evidence; reviewed release | Engineering; owner |
| 34 Owner records | In progress | 10/10 | Owner approval of the policy and renewed formation evidence | Owner |
| 35 Cockpit | In progress | 14/23 | Gate 3 binding, build steps 10 and 11, publication and approval evidence | Engineering; owner |

Of 642 gates, 551 have checks. The remaining 91 belong to milestones 15 (16),
26 (5), 27 (2), 28 (36), 31 (1), 32 (22) and 35 (9). See the
[test prerequisites](../plan/development-toolchain.md#tests-with-additional-prerequisites)
for cases that routine verification cannot exercise.

## Complete

- **Milestone 0 — Repository and engineering foundation**
- **Milestone 1 — In-memory vertical slice**
- **Milestone 2 — PostgreSQL persistence and durable worker**
- **Milestone 3 — Model adapters (OpenAI, Anthropic, OpenAI-compatible) and normalized streaming**
- **Milestone 4 — Policy, approvals, and complete tool lifecycle**
- **Milestone 5 — HTTP API and SSE**
- **Milestone 6 — Isolated execution and artifacts**
- **Milestone 7 — Context budgeting and structured working state**
- **Milestone 8 — Skills and MCP integration**
- **Milestone 9 — Long-term memory and knowledge retrieval**
- **Milestone 10 — Automatic memory, skills, public-web, and authenticated-browser tranches**
- **Milestone 11 — Scheduled runs**
- **Milestone 12 — Notifications and device identity** — completed with
  production APNs delivery owner-verified on a physical iPhone.
- **Milestone 13 — General-purpose subagents and delegation** — completed on
  2026-08-27, when pull request 72 passed hosted CI and a clean CodeRabbit
  review on its final head; the delegating arm scored above the failed
  single-agent baseline. Recorded on 2026-09-28, moving the verified ceiling
  to Milestone 13.
- **Milestone 14 — Inbound surfaces and pairing** — completed on 2026-10-07:
  the owner's production Telegram smoke passed on 2026-10-06, and pull request
  153 shipped its one finding with hosted CI and a clean CodeRabbit review.
  Recorded on 2026-10-09, moving the verified ceiling to Milestone 14.
- **Milestone 16 — Memory evaluation and lifecycle** — the first parallel
  workstream to complete; hosted review finished clean on 2026-08-23.
- **Milestone 17 — Memory read API and browser** — the second completed
  parallel workstream; hosted review finished clean on 2026-08-24, followed by
  supplemental end-to-end PostgreSQL and native navigation coverage.
- **Milestone 19 — Conversational schedule creation** — hosted CI and review
  finished clean on pull requests 64 and 66 (2026-08-25).
- **Milestone 20 — Calendar recurrence and conversational schedules** — hosted
  CI and review finished clean on pull request 74 (2026-08-28).
- **Milestone 22 — Persona surface and curated belief promotion** — hosted CI
  and review finished clean on pull request 82 (2026-09-01).
- **Milestone 23 — Conversational schedule lifecycle** — hosted CI and review
  finished clean on pull requests 89 and 98 (2026-09-03 and 2026-09-06).
- **Milestone 29 — Chat thread folders** — hosted CI and review finished clean
  on pull requests 118 and 127, including the ADR-0110 typed-judgment
  amendment, and the owner activated folders in production (2026-09-21).

Evidence for completed milestones lives in
[`verification-history.yaml`](verification-history.yaml). Milestones 13, 19,
20, 22, 23, and 29 met their completion rules weeks before this page caught
up; their status was recorded on 2026-09-28 from the pull requests' review and
hosted-CI records.

## In progress

### Milestone 15 — Operational hardening

The independent ADR-0205 repair adds safe failure references, worker backoff,
cleanup isolation and scoped reliability reporting. Focused failure-injection
and PostgreSQL regressions pass, and pull requests 171 (2026-10-17) and 158
(2026-10-18) delivered it to production with hosted CI and every review thread
resolved. The production timer is enabled. Its December 22 report at 11:10 pm
PST recorded 35 completions and no failures in the preceding hour. The journal
sample was available and untruncated. This application-level check depends on
the database and notification service. All sixteen host gates remain open, including
off-host backups, restore rehearsals, watchdogs and independent outage alerts.

- [ ] Complete all sixteen Milestone 15 gates and reviewed production delivery
- [ ] Implement encrypted off-host backups and verify restore rehearsals
- [ ] Complete host health probes and an independent outage alert channel
- [ ] Verify firewall, SSH, proxy, rollback and worker watchdog hardening
- [ ] Measure reliability over a sustained window and verify independent host alerts during an outage

### Milestone 25 — WhatsApp business surface

The optional WhatsApp Cloud API adapter now runs on the Milestone 14 surface
seam: its loopback webhook verifies the handshake and raw-body signature,
normalizes Meta message IDs into shared receipts, confines outbound calls to
the Meta Graph origin, and enforces template-only delivery outside the
twenty-four-hour window. All twelve `gate.whatsapp.*` entries resolve to live
checks and pass locally. It shipped in pull request 104 with Milestone 14 and
shares its review resolution and surface run budget. The
[WhatsApp integration runbook](../whatsapp-integration-runbook.md) owns the
remaining operator ceremony. Remaining:

- [ ] Complete the owner Meta ceremony and obtain approval for the content-free utility template
- [ ] Deploy and run the live-number webhook, pairing, reply, approval, window-boundary, and revocation smoke

### Milestone 18 — First-class email integration

A parallel workstream providing one isolated triplet of least-privilege Gmail
MCP servers per operator-managed account for read and triage, drafts and label
mutation, and approval-gated sending. All seventeen gates and the full local
repository check pass; ADR-0085 owns the four multi-account additions. The
final head of
[pull request 73](https://github.com/avitus/veetbot/pull/73) passed hosted CI,
GitGuardian, and CodeRabbit with every review thread resolved before merge
([Glen review](https://app.tryglen.com/avitus/veetbot/pull/73)). The
multi-account extension reached `main` in pull request 94, which merged with
one CodeRabbit finding unresolved: a root-level account label was not passed to
the bootstrap ceremony. The repair forwards the label from either CLI argument
position and refuses conflicting labels; it reached `main` in pull request 258
(2026-11-19) with hosted CI and the CodeRabbit check passing on its final head,
and both pull requests' review threads are resolved. The work account runs in
production: ADR-0204 and ADR-0244 record its owner-reviewed junk-filter pilot
there. Follow the
[Gmail integration runbook](../gmail-integration-runbook.md) for the remaining
owner-controlled work. Remaining:

- [ ] Owner real-mailbox smoke covering bootstrap consent, scheduled triage, phone approval, and one approved send
- [ ] Work-only draft smoke on the work account; ADR-0204 and ADR-0244 record that account running in production, and no smoke is recorded

### Milestone 21 — Adaptive memory distillation

A sixth parallel workstream making memory formation materially less timid.
Its thirty-one gates cover integrated episodes, the fixed three-call
prediction-error pipeline, direct and hypothesis recall, evidence-based
forgetting, persistence, comparative activation evidence, the honesty of
that evidence: a scorer that cannot be fooled, a seeded evaluation store, a
fallback that never fabricates, verified coverage dispositions, and bounded
segmentation, and the repaired provider-assisted `formation@10` control with
its explicit policy precedence (ADR-0086). ADR-0090 widens the existing
source-grounding gate so authenticated communication channels can form bounded,
attributed memories without upgrading correspondent content to owner speech.
The local implementation, static and contract suites, strict
documentation build, and Apple package tests pass locally; the fresh
PostgreSQL 16 integration lane passed in hosted CI on pull request 90
(CircleCI build 2668); and the 2026-09-03 three-arm live production-tuple
corpus under distillation-scorer@2 passed. The 2026-09-02 artifact was withdrawn
because its scorer, corpus, empty store, and build reference could not
support the numbers it carried; the replacement is bundled for immediate
exact-tuple activation. On 2026-09-03 the deployed artifact was found bound
to the pre-Milestone-24 policy version and was regenerated on the deployed
tree; the bundle test now refuses that mismatch, and the starved
`formation@8` artifact is withdrawn in favor of `formation@10`. On 2026-09-04
an independent review reproduced eight release-blocking defects; each is
fixed with a regression test (ADR-0087), the scorer advanced to
`distillation-scorer@5`, and the `formation@9` artifact evaluated under the
old scorer is withdrawn, so `formation@10` serves the production tuple until
`formation@9` is re-evaluated on the deploying tree. On 2026-09-09 the first
run over the development corpus and the frozen holdout failed on hypothesis
recall, precision, and paraphrase-bound direct recall; the defects it exposed
are fixed and the scorer is `distillation-scorer@6`. A bounded prompt round
on 2026-09-10 lifted holdout hypothesis recall to 0.800 and the development
corpus to full direct recall, but the holdout still failed on direct recall
and precision. The owner then set a recall-first bar (`distillation-scorer@7`,
a 0.75 holdout precision floor) and gating over three pooled repeats; the run
at `0e3ca2f` passed and its `formation@9` artifact is bundled. It reached
`main` in pull request 104 and was first deployed by the next merge; the
artifact stays bound to the unchanged shipped policy, and the 2026-10-09
policy-bound refresh reached `main` in pull request 156 (2026-10-10). Production
does not select it: with People enabled and no pin, startup selects `formation@11`
without reading evidence (ADR-0101), and the production selection audit read on
2026-11-20 names `formation@11` with reason `people_default` at the startups of
2026-11-04, 2026-11-11 and 2026-11-17.
`formation@11` has no quality evidence of its own. Remaining:

- [ ] Run hosted CI and the CodeRabbit review loop on the final head
- [ ] Supply quality evidence for the formation policy production runs: the 2026-11-20 selection audit names formation@11 (People default), not formation@9. The owner decided on 2026-11-20 to keep formation@11 for now and to revisit the choice by 2027-02-20; evaluating it on the distillation corpora, or pinning formation@9, stays open until then
- [ ] Memory formation temporarily remains on GPT-5.6 Sol under ADR-0093; audit scorer semantics and compare Sol/Astra under controlled reasoning settings before changing the memory tuple with new activation evidence.

### Milestone 24 — SMS through the owner's iPhone

A ninth parallel workstream. The `DeviceChannel` port with its push-wake
adapter, capability-derived `device.sms.send` registration, the three
device-authenticated routes, the SMS ingest path with its standing triage
session, and the expiry sweep are implemented, all twelve registered
gates pass locally, and the iOS client's SMS integration setting,
compose-sheet send flow, "Forward Message to Veetbot" App Intent, and ingest
forwarding are built with the owner capture ceremony documented
([deployment.md](../deployment.md#the-sms-capture-ceremony)). Remaining:

- [ ] Owner end-to-end verification on a physical iPhone

### Milestone 26 — Client modes and adaptive email experience

The owner approved the complete email experience and aggregate automatic-email
budgets on 2026-09-11 under ADR-0092. Twenty-eight of its thirty-three registered
gates now bind implemented backend and native acceptance checks; four private
quality gates and the integrated release gate remain pending. No private quality or owner-smoke
evidence is claimed. The milestone stays in progress and does not move the
verified ceiling. Remaining:

- [ ] Calibrate aggregate cost and performance with authorized representative mailbox work
- [ ] Execute frozen private importance, reply relevance and writing-style evaluations with the owner
- [ ] Pass private semantic precision, recall and usefulness evaluation before activating the exact policy tuple
- [ ] Pass all thirty-three Milestone 26 gates and relevant local, PostgreSQL, native and private quality evaluations
- [ ] Record authorized two-account real-mailbox acceptance and final-head hosted review and production delivery evidence

### Milestone 27 — Bland calling and public reception

Approved on 2026-09-11 under ADR-0097. Local implementation includes twelve
executable offline gate bindings, PostgreSQL contract evidence and 289 passing
Apple package tests. Calling has been active in production since 2026-09-17.
Live inbound calls and one owner-approved outbound call are retained, readable from
Chat and announced to every device. Reaching that point took two fixes: ADR-0105's
tool-definition budget and the missing `call_finished` lock-screen alert. Bland's
signed post-call webhook has been verified in production against the raw bytes.
Every pull request that carried calling to `main` passed hosted CI and a clean
review: pull request 173 (owner-requested calls, 2026-10-18), pull request 179
(call plans with retries and a follow-up, and the call-result intake repair,
2026-10-20), and most recently pull request 252 (a pinned provider agent version
and fifteen-minute calls, ADR-0319, 2026-11-13), pull request 254 (Chat reports
a finished call, ADR-0325, 2026-11-14) and pull request 259 (bounded
call-erasure memory, 2026-11-19). Four more followed, each with hosted CI
passing on its final head and every review thread resolved: pull
request 278 (the call report in the chat that requested it, ADR-0367,
2026-12-02), pull request 282 (an explicit call request naming a confirmed
recipient, ADR-0375, 2026-12-05), pull request 292 (security repairs,
2026-12-25) and pull request 300 (call history checked before dialing,
2026-12-26). Publishing and pinning the provider agent and a live call under
ADR-0319, ADR-0325, ADR-0367 and ADR-0375 are not recorded. The final-head review
waits for the two pending gates,
`gate.call.admission_bounds` and `gate.call.live_release`, to be bound.

- [ ] Verify provider-side admission controls and account-level memory or persona attachments in the Bland dashboard
- [ ] Live approval denial, no-answer, post-dispatch cancellation and owner deletion checks
- [ ] Exact-head hosted CI and explicitly authorized CodeRabbit review evidence

### Milestone 28 — People and relationship memory

Thirty-six gates; independent workstream under ADR-0100.

ADR-0101 makes the complete implemented Milestone 28 People experience available
by default. Quality measurements remain open evidence work, without gating runtime
functionality or release. None of the thirty-six `gate.people.*` registry
entries is bound to an executable check yet; every one still points at the
pending check. Production delivery still follows exact-head CI/review.

On December 23, two isolated PostgreSQL 16.16 load runs measured **158.4 ms
and 169.3 ms** of additional People recall latency at p95 against a 200 ms
target. Both used 10,000 people, 100,000 linked beliefs and one million
participant links. The earlier runs measured 1,265 ms with browser tests
sharing the VM and 1,193 ms alone. PostgreSQL
now narrows the possible belief IDs before it checks each assignment. Both
ranking paths still apply [the identity rule](../adr/0197-people-semantic-query-narrowing.md)
before candidate limits. Pull request 298 delivered the change on December 23
with hosted CI and every review thread resolved. These results cover the
synthetic workload only.

- [ ] Bind each of the thirty-six gate.people.* registry entries to an executable check; every one still points at the pending check
- [ ] Review complete temporal/source-erasure gate coverage and worst-case initial-fence latency
- [ ] Finish native accessibility, load/contention and signed restore verification
- [ ] Independently reviewed labels, version-bound quality and private owner evaluation evidence
- [ ] Private quality evaluation of the generated correspondence summaries that ADR-0126 activated ahead of it
- [ ] Exact-head hosted CI and explicitly authorized review and production delivery evidence

### Milestone 30 — Advisory approval layer

Five gates; independent workstream under ADR-0111, the restrictive-only half
of roadmap item B8. An optional advisor behind a port can only escalate an
allowed web search, page fetch or browser navigation to an approval; it never
denies, abstains on any failure, and is consulted once per invocation. The
port, the composite engine, the judgment-backed advisor and the pipeline's
recovery policy are implemented with all five gates bound to executable
checks, and reached `main` in pull request 127 with a clean review. Observing
is an environment flag that moves no policy version; enforcing is the profile
value and does, and the shipped profile keeps it disabled.

- [ ] Calibrate the advisor's thresholds while observing, then decide whether to enforce
- [ ] Exact-head hosted CI and explicitly authorized review and production delivery evidence

### Milestone 31 — Email unsubscribe assistance

Twenty-three gates; independent workstream under ADR-0112, extended by
ADR-0165. A header-derived census of bulk senders, the authenticated one-click
unsubscribe request to a server-derived destination through a dedicated
public-HTTPS transport, and Report spam, `mailto:` and sender-cleanup
fallbacks, each behind the owner's tap; and a suspected-spam flag that never
touches Gmail, with thread-level Report spam and Not spam. Twenty-two of the
twenty-three gates bind passing checks; only the release-evidence gate is
pending. The milestone reached `main` in pull
request 131 with a clean review, and its flag was switched on in production by
2026-09-21, ahead of the owner's real-mailbox smoke. The five native
Subscriptions journeys (pull request 142, 2026-09-28) and the two suspected-spam
journeys (pull request 154, 2026-10-08) run in the hosted Mac, iPhone and iPad
UI lanes on every `main` merge.

- [ ] Show the Subscriptions detail beside its list on regular-width iPad as email-unsubscribe.md requires; the iPad sheet is a 580-point compact-width form sheet, so the detail pushes as on iPhone
- [ ] Owner-authorized real-mailbox smoke on both accounts covering one-click, mailto, sender and thread spam each with Not spam, and cleanup
- [ ] Exact-head hosted CI and explicitly authorized review and production delivery evidence

### Milestone 32 — Memory reconsolidation (dreaming)

The [detailed design](../plan/memory-reconsolidation.md) declares twenty-four
registered gates. Both stores implement bounded inventory, leases/spend, merge,
summary, grounded connection and conflict operations, source invalidation/erasure,
owner controls and gated background composition. The Synthesis browser exposes
supporting originals, uncertainty, conflicts and previewed merge undo. Shared
contracts, PostgreSQL RLS/migration checks, Apple package tests and iPhone/iPad
journeys cover these components; the complete runtime/release gates remain pending.

Two answer-bearing original controls and full three-arm comparisons are retained
under `evals/observations/memory-reconsolidation/`. Both failed the unchanged quality
gate. The second run preserved every fact and had zero false merges, but its answer
lift was only 1/36 per split, merge answers regressed and no hypothesis matched the
scorer's exact reference wording. The owner approved ADR-0170 on 2026-10-08;
its offline equivalence-review contract is implemented. The third comparison bound
that contract before measurement. The owner judged all fifteen candidates: ten
equivalent and five not equivalent. Precision is 75% on development and 57.14% on
holdout, below the unchanged 80% floor; recall passes both splits. Every fact is
preserved with no false merges, but answer lift and development merge-answer
nonregression still fail. Review artifacts and the recomputed assessment are in
`evals/observations/memory-reconsolidation/20261008-owner-review-v2/`. Unattended processing stays off.

The ADR-0171 isolated owner-data experiment completed on 2026-10-09, and the
owner judged its accepted related-memory summary useful. This completes that
review; legacy bank replay and the comparative quality failures remain unresolved.

The October 9 diagnostic comparison records 14/18/14 development and 17/17/19
holdout answers out of 36 for original/merge/connections. Merge-answer
nonregression passes, but answer lift remains below ten percentage points.
Eleven new hypotheses remain unverified; earlier judgments and
failures remain unchanged. The design records the repairs and measured limits.

ADR-0174 owner-reviewed production mode is live on `d053d1d9`: daily proposals,
the private review page and individually approved application are enabled across
all eight application roles. macOS and iPhone/iPad journeys, final-code review,
hosted verification and application/docs/site/TestFlight delivery passed. The first
daily batch deferred without proposals or provider calls. This supervised path
requires no further blinded packet and does not satisfy unattended quality gates.

- [ ] Resolve precision and answer-lift failures without repeating completed owner reviews; new hypothesis quality remains unverified under ADR-0170, and release-tuple proof is still required
- [ ] Complete the once/dry-run operator controls and bind each remaining complete runtime gate to integrated evidence
- [ ] Publish matching upstream, comparative and exact-revision release evidence before unattended production activation

### Milestone 33 — General memory search and recall

ADR-0179 adds a version-bound local semantic index and experimental shared recall,
with correction/erasure fences and exact pgvector search. ADR-0180 adds bounded
provider admission, durable spending and resumable indexing slices. ADR-0181 adds
explicit query preparation and a bounded local cache sharing the indexing budget.
ADR-0182 binds shared preparation and recall to saved run/checkpoint state and
current query policy. ADR-0183 refreshes current evidence on every production
context assembly. ADR-0185 adds exact-version release-bundle validation and
recomputes quality/budget admission. Source indexing has default-off maintenance
composition and configuration bound to reviewed release dependencies (ADR-0187).
Offline model verification, restricted local query authority and shared run preparation
are implemented (ADR-0188), alongside governed source recovery (ADR-0189), durable
preparation budgets (ADR-0190) and a separately admitted relevance reranker (ADR-0191).
The runtime evaluator separates stored atoms from recovered source evidence
(ADR-0192), and its PostgreSQL mode exercises actual workers and reader authority.
The owner approved the 400-scenario corpus on 2026-10-13; difficult-failure review
remains required. Current People narrowing has shared
PostgreSQL coverage; a six-arm task-context comparison retains all 120 development
observations. Reader-planned search answers 16/20, with four failures caused by
guessed hard type filters. ADR-0198 replaces that model-facing argument with soft
relevance hints while preserving explicit legacy filters. Historical semantic
parity, confirmatory configuration binding and reviewed release evidence remain open.

Authorized on 2026-10-11 by [ADR-0178](../adr/0178-general-memory-recall.md),
with twelve gates in the [design](../plan/general-memory-recall.md).
The staged implementation is in progress; optional channels remain evidence-gated.
All twelve gate checks are reviewed-release cases that run only with a complete
release bundle (`VEETBOT_M33_GATE_INPUTS`); no passing run is recorded.

The bounded owner trials had expired by 2026-11-02. On 2026-11-03 the owner
directed that semantic recall be activated and stay on (ADR-0290), a standing
admission bound to the local encoder that moves no gate. A later release that
added a model turned it off in the owner's chats; the repair (ADR-0343) reached
`main` in pull request 262 on 2026-11-23. On December 22 the API, both workers
and maintenance had the semantic index and knowledge flags enabled. Verifying
the effective admission and retrieval path still requires runtime evidence. The recall health report and stage timings (ADR-0338) and the stored
owner question set (ADR-0339) reached `main` in pull request 260. That set is a
diagnostic, not gate evidence: on a production clone of 2026-11-23 it passes 99
of 114 questions under the ADR-0346 scoring rule (pull request 264), and 103
with ADR-0348 (pull request 265).

- [ ] Verify semantic recall in production under the standing admission (ADR-0290, kept on by ADR-0343 in pull request 262), including semantic role bindings, sparse fallback and jobs; this item first named the ADR-0274 trial release, whose trial expired on 2026-11-02
- [ ] Complete the staged implementation and comparative activation evidence
- [ ] Owner decision on 2026-11-20: memory text may be sent to an outside embedding provider for recall, to be revisited by 2027-05-20. No provider is configured; measuring a stronger encoder against the owner question set needs its own decision record, since the standing admission binds the local encoder (ADR-0290)
- [ ] Complete the authorized dev-to-main PR review, hosted CI and production delivery after plan completion

### Milestone 34 — Owner records

Authorized on 2026-10-22 by [ADR-0239](../adr/0239-owner-records-and-numeric-series.md),
with ten gates in the [design](../plan/owner-records.md): six `records.*`
tools over named numeric series, approval-gated series creation and deletion,
a refusal of appends in untrusted turns (the owner's chosen approval is pending
because a profile edit would unbind the formation release evidence), a
formation rule so that a reading never becomes a belief, and a body-region
catalog of the series in every request. The build sequence is implemented
behind `AGENT_RECORDS_ENABLED`, off by default, and every gate's check is its
test. It reached `main` with hosted CI and every review thread resolved in pull
requests 186 (2026-10-23), 193 (2026-10-25) and 202 (2026-10-26), and runs in
production. On December 22 the API, both workers and maintenance all had
`AGENT_RECORDS_ENABLED=1`. Policy approval remains open: the revisit that
ADR-0239 set for around 2026-12-22 is due, and no decision is recorded.

- [ ] Owner: review the records approval tool_rules entry and regenerate formation evidence on the accepted policy version

### Milestone 35 — Cockpit mode and agent-authored widgets

Authorized on 2026-10-22 by
[ADR-0240](../adr/0240-cockpit-mode-and-agent-authored-widgets.md), with
twenty-three gates in the [design](../plan/cockpit.md). The owner approved the
MagicPath kit and boards on 2026-10-22. The `cockpit/` workspace is
implemented: the ported kit, the builder, and the host and network-less realm,
proven against an adversarial corpus in headless Chromium and WebKit. The
domain, the five ports and their contract suites, the migration and both store
adapters are implemented, and gate 1 is bound to the PostgreSQL parity test.
The builder sandbox image, its own manager, the execution service's image
allowlist and the build reaper lease are implemented. Each release builds the
image and requires a runsc canary build before promotion. The publication path
is implemented: the GitHub App adapter, the commit outbox with reconciliation,
the branch importer, delete and restore, and the privacy screen's server
context. The routes, the scopes, the tenant channel and the resumable
stream are implemented behind the flag. The five deferred tools, the session
filter, the delegated-child forbid, the diff approval view, the kit catalogue
and the evaluation in which a chat request yields a committed widget are
implemented. The platform feed projector and feed publishing from scheduled
runs are implemented. The native Cockpit mode is implemented: the web view
sandbox and scheme handler, the stream held only while visible, the chrome,
the detail panel and sheet, the Arrange sheet, and the release's runtime
export. Gates 2, 4 through 9, 14 through 18 and 21 are bound. The Apple mode shell
runs over three modes (build step 9): the switch reads Cockpit · Chat · Email
at the top of each Mac left pane. On December 22 the API, both workers,
maintenance and scheduler had `AGENT_COCKPIT_ENABLED=1`. Pull requests 299 and
300 (December 25 and 26) delivered the widget preparation recovery and the
maintenance step that finishes an approved installation (ADR-0394); no
production installation is recorded. Publication and
device acceptance still need evidence. Nine gates remain unbound. Gate 3's production evidence exists: the release
script builds a reference widget under runsc before it promotes, and that
canary first passed in the release of pull request 188 (2026-10-24); the
registry entry still names the pending check.

- [ ] Bind gate 3 (gate.cockpit.builder_offline_under_runsc), which still names the pending check; its runsc builder canary first passed in the production release of pull request 188 and precedes every promotion since
- [ ] Build step 10 remainder: the discuss intent, gate 20 across all three modes, gate 22 on the oldest supported iPad, and gate 19's preflight rebuild of live widgets
- [ ] ADR-0273: Verify the fixture preview and a device failure report after releasing the production builder and Apple client.
- [ ] The widget write approval view's preview image: the design calls for it, and the card so far carries only the whole diff
- [ ] Verify the GitHub App, rulesets, credentials and seed widgets end to end. Bind gate 10 after owner approval of the cockpit.widget.write rule and regeneration of formation evidence.

## Outside a milestone

Open work that no active milestone owns: owner-only steps of non-milestone
ADRs, and specification-versus-code gaps found in completed milestones. It
mirrors `open_items_outside_milestones` in
[`project-state.yaml`](project-state.yaml).

- [ ] HTTP API: reconcile ADR-0050 decision 4 (invalid_state) with the conflict code returned by the active-session delete route and asserted in test_api_runtime_m5.py. Preserve HTTP 409, active_run_exists and the run identifier.
- [ ] Owner: install a macOS TestFlight build carrying ADR-0127 to ADR-0130 (merge a9b81420 or later) on every Mac
- [ ] Owner: confirm production AUTH_SCOPES contains browser.profile.read, browser.profile.write, browser.grant.read and browser.grant.write
- [ ] Owner: production acceptance of device sign-in (ADR-0128 V1, V3 and V4; V2 once the iOS build ships)
- [ ] Owner: confirm every device decodes approve_for_task and verify the enabled task grant against the intended lesson scope on the API and workers
- [ ] Owner: production acceptance of the task grant (ADR-0129 Validation): one approval runs a lesson while the banner counts actions and minutes; Stop brings the card back; an action outside the lesson, such as a payment or settings control, still asks and says why; activity rows the grant authorized show "Allowed by task permission" and what was clicked or typed. Then measure the budget of the first lesson in a new bound chat (ADR-0130)
- [ ] Owner: keep BROWSER_PROFILE_DEVICE_SIGN_IN_ENABLED unset or true in production; to turn device sign-in off, set it to false in /etc/veetbot/veetbot.env and recreate the browser-profile-service container with the block in docs/deployment.md (a restart keeps the old value)
- [ ] Tool system: the circuit-breaker section of tool-system.md specifies one counter keyed on name, arguments hash, outcome and reason, but runtime/loop.py keeps separate identical-denial and identical-call counters; change the code or propose an ADR that accepts two (found during ADR-0130)
- [ ] Command line: engineering-plan.md Section 17 and bootstrap-and-composition.md require `agent chat`, arriving at Milestone 3, but the CLI registers no chat command although Milestone 3 is complete; implement it or propose an ADR that removes it (found in the 2026-09-28 documentation audit)
- [ ] HTTP API: event-log-and-persistence.md and ADR-0032 decision 9 require `POST /v1/runs/{run_id}/export`, but no such route is mounted and only `agent run export` exists; mount it or propose an ADR that drops it (found in the 2026-09-28 documentation audit)
- [ ] Owner: accept or reject ADR-0104, ADR-0105, ADR-0106, ADR-0107, ADR-0114, ADR-0135, ADR-0137 and ADR-0138, which are still Proposed although their mechanisms are implemented, specified and on main
- [ ] Owner: accept or reject ADR-0146, which is Proposed and implemented: a hosted browser launch repeats the Playwright disabled-feature list, gives push messaging a check-in address it cannot fetch, and leaves one account request to accounts.google.com on
- [ ] Owner decision: the hardline protected_host_path rule blocks .git/config only at the workspace root, so sub/.git/config is not blocked, while .env and ~/.ssh already match at any depth; decide whether it should, knowing that a change to the matcher in policy/hardline.py leaves policy_version unchanged but an edit to hardline.yaml moves it and unbinds the memory-formation release evidence (found in the 2026-09-28 test audit)
- [ ] Startup: bootstrap-and-composition.md Phase 1 says the prefix classes of the configured context plan must sum to at most the prefix ceiling before anything is built, but no startup check exists; the ceiling is enforced only per plan in context/planner.py, and the sum only by the persona gate on the shipped file, so an operator overlay that raises a class cap alone is found at the first plan that uses it; add the Phase 1 refusal or propose an ADR that drops it (found during ADR-0262)

The earlier item asking the owner to confirm the ADR-0127 to ADR-0130 deploy
is closed: after the owner reran the workflow, deploy-app and deploy-nginx
succeeded on merge `a9b81420` (`outside_milestone_evidence` in the state file).

## Authorized

No authorized milestone remains unstarted. Milestone 15 has begun its independent
reliability repair; its remaining gates and backup tranche remain open.




## Deferred

Nothing on the engineering plan's
[roadmap beyond Milestone 15](../plan/engineering-plan.md#roadmap-beyond-milestone-15)
is authorized until the owner says so and a specification with gates exists
for it. That roadmap holds, among its items: tenant activation of
self-authored skills (B1), dynamic model routing and a second provider
adapter (B2), Slack and email inbound surfaces (B3), email and webhook
notification transports (B4), scheduling residue such as cron, interval
multipliers, and dependency graphs (B5), the memory residue after Milestone 33 — an external memory provider
and a learned memory policy (B6) — presence routing and
hand-off (the B7 residue after Milestone 24), standing approval grants (B8), the
trajectory-to-fine-tuning loop (B9), S3-compatible artifact storage (B10),
calendar integration and the other B11 surfaces beyond email, and
multi-tenant billing and quotas (B12), and the WhatsApp linked-device
bridge (B13). Owner records (B14) entered as Milestone 34 on 2026-10-22
under ADR-0239.

Work each milestone explicitly set aside is recorded as that milestone's
`deferred_scope` in [`project-state.yaml`](project-state.yaml); a deferred
item re-enters only through a new authorization and, where the change is
architectural, an ADR.
