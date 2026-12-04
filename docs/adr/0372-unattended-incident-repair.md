# ADR-0372. Prepare tested incident repairs for owner review

Accepted for implementation on 2026-12-03 at the owner's request. Extends
ADR-0281 (private code drafts), ADR-0366 (journal investigations) and ADR-0370
(release-specific offline checks).

## Decision

Let the reliability monitor record work at the first owner-correlated observation
of a new release and fingerprint. A separate, opt-in worker reads the installed
source and uses the configured model to write a regression. It sends only the
exception class, source location, released component and control examples.
The worker asks for a repair only after an offline check fails at that location
with that exception. The review draft contains the same regression that failed,
the tested implementation change and an independent passing suite. Each outcome
has an owner-scoped receipt and notification. Publication requires the existing
owner-directed proposal flow in this original milestone.
[ADR-0373](0373-github-repair-review.md) supersedes that handoff for new verified repairs.

A component needs released source and an offline control suite. The worker
recognizes registered components and discovers existing unit suites that import
a computation module in cockpit, context, folders, knowledge, scheduling or
titles. This discovery admits modules with restricted standard-library imports.
Ordinary unit tests exercise synthetic inputs. Unmapped components, missing
evidence, mismatched failures, incomplete checks and an intervening release
have explicit outcomes. The reviewed MCP transport replay remains available
under ADR-0370. Do not use a speculative change as an incident fix.

## Verification

In a disposable Linux release, one token-estimator exception caused Veetbot's
monitor to enqueue a case. A systemd timer invoked the actual model-backed
worker. Veetbot generated a regression, reproduced the divide-by-zero at the
recorded line, restored the divisor, and passed its regression and the six
existing estimator contract tests. The worker produced an open private draft,
an owner notification in the outbox, and an idle result on a subsequent tick.
The defect was introduced only in the disposable release.

A second disposable release exercised folder clustering. Its monitor and repair
commands both ran from systemd timers. A nonempty set union was called as a
function. From a single TypeError at that line, Veetbot authored a test of the
similarity of two overlapping sets and changed the denominator to the size of
their union. The unchanged regression and all ten existing clustering tests
passed. The owner review command returned the tested diff. PostgreSQL held one
ready notification for that case and the next worker tick returned idle.

| Sandbox case | Tested draft digest | Existing controls passed |
| --- | --- | ---: |
| Token estimation, `72ff3fdd-dc0f-4152-a41d-e457910ff5cf` | `e2400084441a823adde5c77132c6e165` | 6 |
| Folder clustering, `97bbd1ae-d9e1-4cb8-b3ce-b637165d3b66` | `afdc1cbdfdde0085a3b60486600824b7` | 10 |
