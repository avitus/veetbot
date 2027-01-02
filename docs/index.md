---
title: Home
---

<section class="veetbot-hero">
  <div class="veetbot-hero__identity">
    <img
      src="assets/images/veetbot-icon.svg"
      alt="Veetbot bracket-face mark"
      width="88"
      height="88"
    >
    <div>
      <p class="veetbot-hero__eyebrow">Veetbot / Engineering documentation</p>
      <p class="veetbot-hero__motto">Governed by design. Inspectable by default.</p>
    </div>
  </div>
  <h1>A governed agent platform, designed in the open.</h1>
  <p class="veetbot-hero__lede">
    The canonical plan, runtime contracts, architecture decisions, and delivery
    evidence for Veetbot's modular general-purpose agent platform.
  </p>
  <div class="veetbot-hero__actions">
    <a class="md-button md-button--primary" href="plan/engineering-plan/">
      Read the engineering plan
    </a>
    <a class="md-button" href="plan/current-milestone/">
      See the current milestone
    </a>
  </div>
  <div class="veetbot-hero__signals" aria-label="Veetbot documentation qualities">
    <span><strong>Canonical</strong> Markdown and YAML</span>
    <span><strong>Governed</strong> gates and decisions</span>
    <span><strong>Traceable</strong> delivery evidence</span>
  </div>
</section>

This repository is building the platform defined by the
[engineering plan](plan/engineering-plan.md). The production delivery path
publishes this complete site at
[`docs.veetbot.com`](https://docs.veetbot.com/) from the same tested revision as
the Veetbot API.

## Using Veetbot

- [Apple client](apple-client.md) covers sign-in, approvals, conversation history and deletion.
- [Working with footage](final-cut-editing.md) explains how to give a paired Mac access to clips and review a preview.
- [Deployment](deployment.md#application-reliability-diagnostics-and-optional-alerts-adr-0205) explains how to trace a failed task without copying conversation content.
- [Test prerequisites](plan/development-toolchain.md#tests-with-additional-prerequisites) lists checks that need devices, services or reviewed evidence.

## Authoritative sources

Markdown and YAML are canonical. HTML under `site/` and `dist/` is **generated**
and must never be edited by hand.

- [Engineering plan](plan/engineering-plan.md) — the canonical, normative plan.
- [Milestones](status/milestones.md) — every milestone grouped by state, with
  open work itemized; reconciled against the project state on every build.
- [Current milestone](plan/current-milestone.md) — the work currently authorized.
- [Project state](status/index.md) — machine-readable execution state.
- [Architecture decisions](adr/index.md) — decisions and proposals with their current status.
- [Changelog](changelog.md) — notable product and documentation changes, newest
  first.

Archive provenance: the plan was converted from an archived Word document at
`archive/Modular_General_Purpose_AI_Agent_Engineering_Plan.docx`, retained only
as an archival record.

## Guides

- [Apple client](apple-client.md) — the Mac, iPhone, and iPad app: the
  Cockpit, Chat, and Email modes, attachments, Website Access, Memory, People,
  Schedules, Persona, and settings, including the Mac's shared folders.
- [Downloadable client](client.md) — the terminal client's build, connection,
  and security guidance.
- [Agent-written jobs](jobs.md) — saved Python programs, approved access,
  one-time runs, schedules and the MVP activation procedure.
- [Production deployment](deployment.md) — host preparation, release,
  feature flags and owner scopes, verification, and rollback.
- [Security](security.md) — trust boundaries and the controls in each
  workstream.
- [Gmail integration runbook](gmail-integration-runbook.md) — connecting
  Gmail, Email mode, and unsubscribe assistance.
- [Google Calendar setup](calendar-setup.md) — connecting read-only calendar
  access.
- [Integration keys](integration-keys.md) — the in-app store for the keys
  agent-written jobs use.
- [People memory operations](people-operations.md) — imports, directory
  repair, duplicates, erasure, and rollback.
- [Telegram surface runbook](telegram-surface-runbook.md),
  [WhatsApp integration runbook](whatsapp-integration-runbook.md), and
  [Bland calling setup](bland-setup.md) — the optional messaging and calling
  channels.
- [Recall production trial](recall-production-trial.md) — reviewing recall
  in real conversations during a bounded trial; not the current deployment.

## Current status

The [milestones page](status/milestones.md) is the grouped summary of every
milestone and the work still open; it is reconciled against the authoritative
[project state](status/index.md) on every documentation build, so what it says
is what the state file says. The [current milestone](plan/current-milestone.md)
page points into the plan for the work currently authorized, and recorded
evidence lives with the project state.

## For coding agents

Start with `AGENTS.md` in the repository root — it is the operating contract.
Then read, in order: the project state, the current-milestone page, and the
relevant sections of the engineering plan.

## For humans

Use the navigation and search here to read the plan. A single self-contained HTML
version of the plan-of-record bundle (the nine documents listed in
`docs-manifest.yaml`) is produced by `make docs` and written to
`dist/engineering-documentation.html`; it opens locally without any other file.

## How the documentation is organized

- `docs/plan/` — the canonical engineering plan, its detailed designs, and the
  current-milestone pointer.
- `docs/*.md` — the user and operator guides listed above.
- `docs/architecture.md` — the implemented module boundaries and their canonical sources.
- `docs/events.md` — the implementation status of the event surface.
- `docs/status/` — machine-readable project state.
- `docs/adr/` — architecture decision records.
- `archive/` — the original Word document (archival only).
- `site/`, `dist/` — generated outputs; do not edit.
