# ADR-0370: Reproduce MCP cleanup failures in the release sandbox

- Status: Accepted for implementation at the owner's request, 2026-12-03
- Extends ADR-0281 and ADR-0366

## Decision

For an owner-directed diagnosis, Veetbot reads the recorded investigation and
matching release source, writes a regression in an owner-scoped draft, and runs
it through the existing offline code checker. Keep the passing controls, failed
behavioral assertion and exact draft identity available for a later repair.

For unattended replays of this particular diagnosis, ship Veetbot's test as a
reviewed fixture with a pinned SHA-256. A separate opt-in service picks a pending
owner investigation and runs just that specimen in the release-specific code
image through the execution service. This gives the journal reader no execution
authority and gives the replay job no model, Git or publication credentials.
The test inputs are local synthetic HTTP responses. Each committed result links
to one investigation and is visible through the owner's incident inspection.

## Verification

On 2026-12-03 the local Linux sandbox ran the deployed code-check image for
release `20261203-181055-ca2ee5e` against a scoped investigation covering seven
completed runs. The image ID was
`sha256:8d439ccadc1b6ad1e065978a195286079a9b0c6b31b10649fd5d293af69d020c`.
Veetbot wrote the test in draft `mcp-cleanup-diagnosis`. Its verification run
`50aca294-419a-41a3-876b-1d5e2b685957` checked version 8. The package retains the exact draft bytes in
`src/agent_core/observability/fixtures/mcp_http_cleanup.py.fixture`. A
healthy second tool discovery and an HTTP 404 passed.
An HTTP read error during the second discovery caused an SDK child task to
fail. AnyIO's task-group completion callback cancelled the owner before release.
Ordinary release subsequently logged the secondary cleanup error. The assertion
that ordinary release emits no cleanup failure failed.

The test produced the incident fingerprint
`203c6931731eac965821d5ab61245aed27ea3219f5dae540d5ccd306d826812f`.
A local systemd timer invoked the companion without a model or owner prompt.
It replayed the same test through the execution socket, stored one
`reproduced` receipt, and returned `idle` on the following tick. Owner-scoped
`run.inspect` returned the verdict and the test SHA-256. The earlier
production logs show the cancelled owner and lack the original child exception.
Future logging counts observations where the task group also reported an HTTP
read error while unwinding. A sandbox match alone cannot attribute a particular
historical production cancellation to a peer read error.

## Owner-directed repair

On 2026-12-03 Veetbot run `57754ae6-c295-4a72-961a-e280138cdbd3` reproduced
the failure against dev revision `2ab2c2c0` before editing its own sandbox
draft. It observed the SDK reporting a closed connection to the request while
the connection owner's shutdown wait was cancelled. Its repair correlates those
observations within one HTTP connection and checks the unwound exception group
before treating ordinary release as successful.

Draft `mcp-cleanup-repair` at digest `95e5ec60c761522496a1fb9a18e34cef`
passed the original three cases, all 14 existing SDK lifecycle tests and both
new request-side tests. The latter verify that the tool caller still receives a
transport failure and an independent teardown error still reaches the closer.
The ordinary unit suite now collects the same archived test used by the offline
replay. This verification used local sandbox images.
