---
title: HTTP API and Streaming
status: design
canonical: true
---

# The HTTP API, the event stream, and what a client can rely on

## The fourteen-route Milestone 5 baseline

Section 16 designs nine endpoints. Three more are named elsewhere —
`GET /v1/approvals` and `GET /v1/approvals/{id}` in
[policy-and-approvals.md](policy-and-approvals.md), and
`POST /v1/runs/{id}/input` in ADR-0009 — and one, the two health probes,
is really two. Thirteen routes, and the corpus writes a response body for
exactly one of them: the session created by `POST /v1/sessions`. This
document writes the other twelve and adds one route of its own, which
leaves a surface of fourteen.

That is the gap this document exists to close, and it is worth being
precise about its shape, because "the API is undocumented" is not true and
is not the problem. Section 16 fixes the method, the path, the request
body where there is one, the SSE frame format, the `Last-Event-ID` replay
rule, the error envelope, and the authentication posture. It is a real
design. What it does not do is say what comes back. An implementer holding
Section 16 knows that `GET /v1/runs/{run_id}` exists and cannot write it,
because nothing in the corpus states which of the run record's
twenty-six columns are public, what a status of `WAITING_FOR_APPROVAL`
tells a client to do next, or whether the failure that ended a run is
visible at all.

Six more questions sit inside Section 16 rather than outside it, and
[readiness.md](readiness.md) names them: the error envelope has one worked
example and no code list; request identifiers are an implement bullet;
`Idempotency-Key` is named twice and specified nowhere; the SSE consumer
side is one sentence; authentication is designed only at its refusal; and
nothing turns an HTTP cancel into an observation by a worker in a
different process.

This document answers all seven — the six and the response bodies — and
adds exactly one route, `GET /v1/sessions/{session_id}`, argued for
where it is specified. Every other route below is a route the corpus
already names, and what this document adds to those is shapes, codes,
orders, and rules.

ADR-0050 later authorizes two post-Milestone 9 additions:
`GET /v1/sessions` and `DELETE /v1/sessions/{session_id}`. They make the
public surface sixteen routes without rewriting the completed Milestone 5
baseline or its gate census. ADR-0053 adds the principal-scoped session-message
read needed to restore a complete historical transcript, bringing the current
surface to seventeen. The sections labelled as the Milestone 5 baseline remain
historical requirements; the authoritative-history section below specifies the
current extensions.

## What this document does not change

Section 16 remains the statement of what the API is for. This document is
subordinate to it in the same way [runtime-loop.md](runtime-loop.md) is
subordinate to Section 12: where they overlap, Section 16's sentence is
the requirement and this document's is the mechanism.

Specifically unchanged: the method and path of every endpoint; the
request bodies Section 16 writes; `202 Accepted` for message submission;
the SSE frame format; the rule that a repeated idempotency key returns the
original run; the rule that readiness must not call a model provider on
every probe; the rule that authorization is checked before artifact
metadata or content; and the rule that tracebacks are never exposed.

Also unchanged, and from other documents: cancellation is cooperative and
its mechanism belongs to [runtime-loop.md](runtime-loop.md); the event log
is the durable path and `NOTIFY` is a latency optimization, per ADR-0010
and [event-log-and-persistence.md](event-log-and-persistence.md); a
tenant identifier is never read from the client, per
[policy-and-approvals.md](policy-and-approvals.md); and at most one
non-terminal run exists per session, per ADR-0009.

## Every response has the same two shapes

There are two envelopes and no third. A successful response is the
resource, unwrapped. A failure is Section 16's error object, unchanged:

```json
{
  "error": {
    "code": "tool_validation_error",
    "message": "Tool arguments did not match the schema.",
    "details": {},
    "request_id": "uuid"
  }
}
```

Not wrapping success is a deliberate asymmetry. A client that reads
`response.json()["id"]` is doing the common thing, and an envelope that
exists only to be unwrapped taxes every call site to buy a symmetry
nobody consumes. The failure case earns its wrapper because it carries
four fields that are not the resource.

Three rules govern the envelope.

1. **`code` is a closed vocabulary**, enumerated below. A client may
   switch on it. A code is never removed and never changes meaning; a new
   code is a minor version change and clients must treat an unrecognized
   code as equivalent to the HTTP status class.
2. **`message` is for a human reading a log**, is in English, and is not
   a localization surface. It never contains a provider's raw text, a
   traceback, a SQL statement, or a value the client did not send.
3. **`details` is typed per code** or is `{}`. Where it carries anything,
   the shape is given with the code. It is never a free-form dump.

### The code list is the error taxonomy under one rule

Section 13 declares twenty-three error classes and
[runtime-loop.md](runtime-loop.md) classifies eight, six of them new, for
twenty-nine in the union. Section 16 gives one worked example,
`tool_validation_error`, which is `ToolValidationError` in snake case.
That single example fixes the convention, so the wire vocabulary is not
invented here — it is the taxonomy the corpus already has, snake-cased,
minus the classes that never cross the boundary.

```text
class                     code                       HTTP
------------------------  -------------------------  ----
AuthenticationError       authentication_error       401
AuthorizationError        authorization_error        403
NotFoundError             not_found                  404
ConflictError             conflict                   409
InvalidStateTransition    invalid_state_transition   409
ToolNotFoundError         tool_not_found             404
ToolValidationError       tool_validation_error      422
ToolPolicyDenied          tool_policy_denied         403
ApprovalRequired          approval_required          409
ApprovalDenied            approval_denied            409
ApprovalExpired           approval_expired           409
BudgetExceeded            budget_exceeded            402
DeadlineExceeded          deadline_exceeded          504
RunDeadlineExceeded       run_deadline_exceeded      504
RunCancelled              run_cancelled              409
ContextOverflow           context_overflow           422
ToolLoopDetected          tool_loop_detected         409
ModelTransientError       model_transient_error      503
ModelPermanentError       model_permanent_error      502
ModelProtocolError        model_protocol_error       502
ToolTimeoutError          tool_timeout               504
ToolExecutionError        tool_execution_error       502
ToolResultValidationError tool_result_invalid        502
SandboxProvisionError     sandbox_provision_error    503
SandboxExecutionError     sandbox_execution_error    502
ArtifactStorageError      artifact_storage_error     503
ConcurrencyConflict       concurrency_conflict       409
```

Two of the twenty-nine never reach a client and are deliberately absent
from the table: `WorkerFenced`, which is not a run failure at all, and
`EmptyModelTurn`, which is retried a step below. The other twenty-seven
are the table. Anything raised that is not in it is reported as
`internal_error` with HTTP `500`, an empty `details`, and the request
identifier — which is the only handle support has, and is why the
identifier is mandatory rather than best-effort.

Four codes are added here because the API raises conditions the taxonomy
does not name:

```text
code                       HTTP  raised when
-------------------------  ----  ----------------------------------
malformed_request           400  body is not valid JSON, or a
                                 required field is absent
unsupported_media_type      415  Content-Type is not
                                 application/json where required
payload_too_large           413  request body exceeds the cap
rate_limited                429  reserved; see "Limits" below
```

`rate_limited` is declared and never returned by version 0.1. Fixing its
shape now is free; discovering after release that clients cannot
distinguish it from `conflict` is not. Later bounded owner actions do return
it, with `details.reason` naming the allowance that ran out: schedule drafts
and Run now ([scheduling.md](scheduling.md)), persona previews
([persona-surface.md](persona-surface.md)), and Cockpit reverts and restores ([cockpit.md](cockpit.md#rate-limits)).

Four later codes each carry `{"reason": ...}` and nothing else:
`schedule_validation_error` with HTTP `422`, for a schedule definition that
fails a boundary rule ([scheduling.md](scheduling.md));
`device_validation_error` with HTTP `422`, for a device registration that
fails one; `device_channel_unavailable` with HTTP `503`, for a device-scoped
call that cannot reach its device; and `device_ingest_error` (Milestone 24 below).

ADR-0255 adds `mcp_server_unavailable` with HTTP `502`, for an owner-added MCP
server or its authorization server that could not be used, and
`mcp_sign_in_unsupported` with HTTP `422`, for a server whose sign-in the
platform cannot perform. Both carry empty `details` and no upstream text, as do ADR-0275's `integration_key_unavailable` (`503`) and ADR-0304's `email_image_unavailable` (`502`), specified with their routes below.

Milestone 32 adds `validation_error` with HTTP `400` and empty `details` for
invalid requests to `/v1/memory-reconsolidations` and its detail/undo routes
(ADR-0169). It covers route/body validation and the application-level
`ReconsolidationValidationError`, including bad cursor bindings. Existing
resources retain their current validation codes. The operation schemas and
default-off activation flags are owned by
[memory-reconsolidation.md](memory-reconsolidation.md).

### Three codes carry `details`, and the rest carry nothing

```json
{
  "error": {
    "code": "conflict",
    "message": "The session already has an active run.",
    "details": {
      "reason": "active_run_exists",
      "run_id": "0192f3c1-...",
      "run_status": "RUNNING"
    },
    "request_id": "0192f3c2-..."
  }
}
```

`conflict` carries a `reason` discriminator because it covers unrelated
situations — among them an active run already exists, an idempotency key
was reused with a different body, an approval was resolved twice with
different decisions, and, since ADR-0129, a task-grant approval whose offer
is no longer available or whose repeated offer differs, and since ADR-0302
the same two cases for a request approval — and a client that
must tell them apart should not be parsing English.

```text
code       reason                        details also carries
---------  ----------------------------  ------------------------
conflict   active_run_exists             run_id, run_status
conflict   idempotency_key_reused        (nothing)
conflict   approval_already_resolved     approval_id, decision
conflict   task_grant_unavailable        approval_id
conflict   task_grant_offer_mismatch     approval_id
conflict   request_grant_unavailable     approval_id
conflict   request_grant_offer_mismatch  approval_id
```

`tool_validation_error` carries `{"tool_name": ..., "errors": [...]}`
where `errors` is the validator's path-and-message list. `conflict`,
`tool_validation_error` and the automatic-email `budget_exceeded` case below
are the only codes whose `details` carry more than a `reason`; adding another
is a minor version change.
`rate_limited`, `schedule_validation_error`, `device_validation_error`,
`device_ingest_error` and `device_channel_unavailable` carry
`{"reason": ...}` alone.

Milestone 26 adds typed automatic-email budget details under ADR-0096:
`budget_exceeded` with `reason: email_aggregate_cost` carries decimal-string
`daily_spent`, `daily_reserved`, `daily_limit`, `monthly_spent`,
`monthly_reserved`, `monthly_limit`, and `next_reservation`, plus an ISO-8601 `retry_at` for the next
admission check. It is not a promise of replenishment: new spending or unresolved
provider accounting may keep admission closed. Other budget failures retain
their existing empty details. These responses remain private and non-cacheable.

## Request identifiers, and their relationship to traces

Every request gets an identifier. It is a UUIDv7, generated by the
request middleware [development-toolchain.md](development-toolchain.md)
already places there, and it is bound as a context variable for the
lifetime of the request so every log line inside it carries the same
value without being passed one.

Four rules, and the third is the one that matters.

1. **The response always carries it**, in the `X-Request-Id` header on
   success and in `error.request_id` on failure. A client that logs the
   header can hand support a single string that finds every server-side
   line for that call.
2. **A client may supply `X-Request-Id`** and the server echoes it.
3. **A supplied identifier is never trusted with anything.** It is not a
   deduplication key, not a lookup key, not an authorization input, and
   not written to the event log. It is a correlation label. Idempotency
   has its own header and its own mechanism, and conflating them is how a
   client's retry logic silently becomes the server's dedup logic. A
   supplied value longer than 128 characters or containing anything
   outside `[A-Za-z0-9._-]` is replaced rather than rejected, because
   failing a request over a log label is a worse outcome than ignoring
   the label.
4. **`request_id` and `trace_id` are different things and both exist.**
   `trace_id` is the OpenTelemetry trace, read from the active span, and
   it spans processes — the API's handler and the worker's execution of
   the run it created share one. `request_id` identifies one HTTP call
   and never leaves the API process. Section 19's log-field list carries
   both for that reason. `events.trace_id` is the trace, not the request:
   the event log is written by the worker, which has a trace and does not
   have an HTTP request.

The submit handler propagates its `trace_id` onto the run it creates, so
that the worker's spans join the client's trace rather than starting a
new one. This is the only place an API-side identifier reaches durable
storage.

## Authentication, and the principal it produces

Section 16 designs authentication at its refusal: two modes, and a
startup that fails in production without one. It does not say what
authentication produces. It produces a `Principal`, and the
`Principal` is the only thing the rest of the request is allowed to
consult.

`Principal` is already declared in Section 5 with four fields —
`tenant_id`, `principal_id`, `roles`, and `scopes`. Authentication's
whole job is to turn a credential into one of those, or to fail. Nothing
downstream re-reads the credential, and no handler takes a `tenant_id`
from a path, a query string, a body, or a header.

The two modes fill it differently.

1. **`AUTH_MODE=dev`** binds a fixed principal without consulting a
   credential: a development tenant, a development principal, and the
   full scope set. It is bound to loopback — a request arriving on a
   non-loopback interface is rejected with `authentication_error` even in dev
   mode, so that a developer who exposes the port does not
   accidentally expose an unauthenticated agent. This is the same
   posture ADR-0008 takes when it refuses the development sandbox
   fallback outside dev mode.
2. **`AUTH_MODE=token`** reads `Authorization: Bearer <token>` and
   compares it against the configured `auth_token` in constant time. A
   match binds the single configured principal. There is one token and
   one principal in 0.1; multi-tenancy is designed for and not yet
   populated, which is exactly the state ADR-0011 describes for the
   shared core.

A missing, malformed, or non-matching credential is `authentication_error` with
status 401 and the `WWW-Authenticate: Bearer` header. The response body
is the standard error envelope, and the message never distinguishes
"no token" from "wrong token".

Three consequences worth stating, because each one is a decision an
implementer would otherwise have to make alone.

**The health endpoints are unauthenticated.** A liveness probe that
needs a credential is a liveness probe that fails when the credential
rotates. `GET /health/live` and `GET /health/ready` are unauthenticated routes, and the shape of what they return is chosen so
that being unauthenticated is safe — see the health section below.

**Token comparison is constant time and the token is never logged.**
`Settings.auth_token` is a `SecretStr` for that reason, and the
redaction rules in [development-toolchain.md](development-toolchain.md)
already cover it. An `Authorization` header is stripped from any
structured log line and from any error the request produces.

**There is no token rotation without a restart in 0.1.** One configured
token means the only rotation procedure is to restart with a new one,
which drops in-flight requests. Accepting a set of tokens rather than
one would fix that, and it changes a declared `Settings` field, so it is
recorded as an open question rather than decided here.

## Authorization: scopes, tenancy, and why cross-tenant is a 404

Authorization asks two questions in a fixed order, and both are answered
before a handler touches a repository.

**First, does the principal hold the scope this route requires?** If
not, the response is `authorization_error` with status 403.

**Second, does the resource belong to the principal's tenant?** If not,
the response is `not_found` with status 404 —
[policy-and-approvals.md](policy-and-approvals.md) already fixes this
for approvals, and the rule generalizes to every resource. A 403 for a
resource in another tenant confirms the resource exists, which turns
every identifier into an oracle. A tenant boundary must be silent to be
a boundary.

The order matters: scope first, tenant second. Reversing them means a
principal with no scope at all can still probe for the existence of
identifiers by watching 403 turn into 404.

### The scope vocabulary is closed and matched exactly

Scopes are dotted `resource.action` strings, and the set is enumerated:

```text
session.read      session.write
run.read          run.write        run.cancel         run.delegate
approval.read     approval.resolve
artifact.read     artifact.write
media.generate
skill.write
workspace.read    workspace.write    sandbox.execute
demo.write        knowledge.write
jobs.write        jobs.run
code.read         code.write
browser.profile.read   browser.profile.write
browser.grant.read     browser.grant.write
schedule.read     schedule.write     schedule.cancel
device.read       device.write       notification.read    notification.write
memory.read       memory.write
records.read      records.write
cockpit.read      cockpit.write
schedule.run
surface.read      surface.write
persona.read      persona.write
email.read        email.write
call.read         call.cancel        call.delete
people.read       people.write
settings.read     settings.write
```

`records.read` and `records.write` gate no route; they are the
`required_scopes` of the `records.*` tools in
[owner-records.md](owner-records.md), six for series and since ADR-0374 two for
project tables, enumerated here because the vocabulary is one closed list. `run.delegate`, the `workspace`, `sandbox`, `demo`,
`knowledge`, `jobs` and `code` scopes likewise gate no route and are required
only by tools. `approval.resolve` is the one the corpus already names; the rest follow
its form. Membership is exact string equality against the principal's
scope set. There is no wildcard, no prefix rule, and no hierarchy in
which `run.write` implies `run.read`.

That last point is deliberate and slightly inconvenient, so it is worth
the sentence. A hierarchy needs a grammar, the grammar needs an
evaluation order, and the evaluation order is a thing that can be subtly
wrong in a way that grants access nobody intended. Exact match is the
version that cannot be subtly wrong. If a caller needs to submit and
read, it holds two scopes. This is the same argument
[policy-and-approvals.md](policy-and-approvals.md) makes for a rule
engine with no arithmetic in it.

Roles are bundles. Authentication resolves a role to a scope set and
puts the scopes on the `Principal`; the API never checks a role. Keeping
`roles` on the `Principal` is useful for audit and for logging, and it
is not an authorization input.

### The scope each route requires

| Route | Scope |
| --- | --- |
| `POST /v1/sessions` | `session.write` |
| `GET /v1/sessions` | `session.read` |
| `GET /v1/sessions/{id}` | `session.read` |
| `GET /v1/sessions/{id}/messages` | `session.read` |
| `DELETE /v1/sessions/{id}` | `session.write` |
| `POST /v1/sessions/{id}/messages` | `run.write` |
| `GET /v1/runs/{id}` | `run.read` |
| `GET /v1/runs/{id}/events` | `run.read` |
| `POST /v1/runs/{id}/cancel` | `run.cancel` |
| `POST /v1/runs/{id}/input` | `run.write` |
| `GET /v1/approvals` | `approval.read` |
| `GET /v1/approvals/{id}` | `approval.read` |
| `POST /v1/approvals/{id}/resolve` | `approval.resolve` |
| `GET /v1/artifacts/{id}` | `artifact.read` |
| `GET /v1/artifacts/{id}/content` | `artifact.read` |
| `POST /v1/email/threads/{id}/attachments/save` | `email.write`, and `artifact.write` in the service (ADR-0296) |
| `POST /v1/browser-profiles` | `browser.profile.write` |
| `GET /v1/browser-profiles` | `browser.profile.read` |
| `GET /v1/browser-profiles/{id}` | `browser.profile.read` |
| `POST /v1/browser-profiles/{id}/revoke` | `browser.profile.write` |
| `DELETE /v1/browser-profiles/{id}` | `browser.profile.write` |
| `POST /v1/browser-profiles/{id}/authentication-ceremonies` | `browser.profile.write` |
| `GET /v1/browser-profiles/{id}/authentication-ceremonies` | `browser.profile.read` |
| `GET /v1/browser-authentication-ceremonies/{id}` | `browser.profile.read` |
| `POST /v1/browser-authentication-ceremonies/{id}/cancel` | `browser.profile.write` |
| `POST /v1/browser-grants` | `browser.grant.write` |
| `GET /v1/browser-grants` | `browser.grant.read` |
| `GET /v1/browser-grants/{id}` | `browser.grant.read` |
| `POST /v1/browser-grants/{id}/revoke` | `browser.grant.write` |
| `DELETE /v1/browser-grants/{id}` | `browser.grant.write` |
| `GET /health/live` | none |
| `GET /health/ready` | none |

### The Milestone 11 schedule extension

[scheduling.md](scheduling.md) adds eight routes after the completed Milestone
5 surface. They use the same authentication middleware, principal-first
application signatures, request-id header, error envelope, cross-principal
not-found rule, opaque pagination, and OpenAPI scope assertion as every route
above:

```text
POST   /v1/schedules                              schedule.write
GET    /v1/schedules                              schedule.read
GET    /v1/schedules/{schedule_id}                schedule.read
PATCH  /v1/schedules/{schedule_id}                schedule.write
POST   /v1/schedules/{schedule_id}/pause          schedule.write
POST   /v1/schedules/{schedule_id}/resume         schedule.write
DELETE /v1/schedules/{schedule_id}                schedule.cancel
GET    /v1/schedules/{schedule_id}/occurrences    schedule.read
```

The schedule specification owns their request and response schemas,
idempotency, revision preconditions, and fifteen gates. This document's
Milestone 5 route census remains historical and is not rewritten. ADR-0225
later adds `POST /v1/schedules/drafts` (`schedule.write`) and
`POST /v1/schedules/{schedule_id}/run` (`schedule.run`), specified in the
same document.

Submitting a message requires `run.write` rather than `session.write`
because submitting is what creates a run; `session.write` gates creating
the session itself. `run.cancel` is separate from `run.write` because a
surface that may stop work is not necessarily a surface that may start
it — an operator console is the obvious case.

`session.read` gates reading one session and listing the principal's sessions.
`session.write` gates both creation and authoritative deletion. Hard gate 5 is
what keeps the rows honest — it walks the route table and fails the build on a
route that declares no scope — so a route added here without a row does not ship
open.

`skill.write` is in the vocabulary and in no row of the table, because it
is checked by the policy engine on a tool call rather than by the API on a
route. It is enumerated here because the vocabulary is closed and a scope
the policy engine checks against a string this document does not contain
is a scope that gets misspelled. [skills.md](skills.md) owns what it
governs. There is no `skill.read`: nothing reads skills over the API in
0.1, and an uncheckable scope is worse than a missing one.

`skill.write` is not the only such scope, and the rest arrive a milestone
earlier than this document does.
[policy-and-approvals.md](policy-and-approvals.md) enumerates the whole
closed vocabulary — these fifteen plus the seven that
`ToolSpec.required_scopes` carries — states the grammar that lets an MCP
server's operator-configured scopes exist outside a closed list, and
specifies the subset test the pipeline runs. Nothing there changes what a
route requires; the table above is the API's half of one namespace.

### The Milestone 12 device and notification extension

[notifications-and-devices.md](notifications-and-devices.md) adds seven
application routes and three exact scopes in the same form. The three scopes
extend the executable closed vocabulary to twenty-five strings unconditionally;
the exact-match and no-wildcard rules are unchanged. The router is mounted only
when `AGENT_NOTIFICATION_API_ENABLED` is set, so the routes are absent from the
OpenAPI document while the feature is disabled even though the scope vocabulary
remains available for configuration validation.

```text
POST   /v1/devices                                  device.write
GET    /v1/devices                                  device.read
GET    /v1/devices/{device_id}                      device.read
POST   /v1/devices/{device_id}/revoke               device.write
DELETE /v1/devices/{device_id}                      device.write
POST   /v1/devices/{device_id}/test-notification    device.write
GET    /v1/notifications                            notification.read
POST   /v1/notifications/sync                       notification.write
```

Device views never carry a push token; the notification inbox is the durable
offline record of every enqueued notification and its delivery outcomes. The
last row, `POST /v1/notifications/sync` under `notification.write`, is the
eighth route and fourth scope, added by ADR-0143.

### The Milestone 14 surface extension

[inbound-surfaces.md](inbound-surfaces.md) adds six pairing and surface routes
and two exact scopes, `surface.read` and `surface.write`, mounted only when
`AGENT_SURFACE_API_ENABLED` is set; a paired message itself enters through the
same submission function `POST /v1/sessions/{id}/messages` uses, not through a
new route. Every surface response is `Cache-Control: private, no-store`; a
pairing is an allow-listed view without tenant, principal, or revoker
identity; and a repeated pairing-code `Idempotency-Key` is a non-retryable
`409` naming the issued code's identifier and expiry, never the code.

```text
GET    /v1/surfaces                                  surface.read
GET    /v1/surfaces/{surface_id}                     surface.read
POST   /v1/surfaces/{surface_id}/pairing-codes       surface.write
GET    /v1/surfaces/{surface_id}/pairings            surface.read
POST   /v1/surfaces/pairings/{pairing_id}/revoke     surface.write
DELETE /v1/surfaces/pairings/{pairing_id}            surface.write
```

### The Milestone 17 memory read extension

[memory-read-api-and-browser.md](memory-read-api-and-browser.md) adds two
read routes with the exact scope `memory.read` (four since ADR-0224 added
evidence and counts) and, since ADR-0117, two writes with the exact scope
`memory.write`, all mounted only when
`AGENT_MEMORY_API_ENABLED` is set. The writes require a bounded
`Idempotency-Key`; a gate walks the router to keep the table exactly this.

```text
GET    /v1/memories                                  memory.read
GET    /v1/memories/counts                           memory.read
GET    /v1/memories/{memory_id}                      memory.read
GET    /v1/memories/{memory_id}/evidence             memory.read
DELETE /v1/memories/{memory_id}                      memory.write
POST   /v1/memories/{memory_id}/review               memory.write
```

The memory design owns their query parameters, the `MemoryView` projection and
its exposure list, the required sensitivity `ceiling` parameter, the keyset
cursor over `(store_position DESC, id ASC)`, and ten gates. The routes use this
document's error envelope and its closed code vocabulary unchanged, and the
cross-principal not-found rule extends to the ceiling: a belief above it is
indistinguishable from one that does not exist.

### The Milestone 22 persona extension

[persona-surface.md](persona-surface.md) adds eight routes (six in Milestone 22,
two more in ADR-0226) and one exact scope
pair, `persona.read` and `persona.write`, mounted only when
`AGENT_PERSONA_API_ENABLED` is set. The persona document and its nominations
are a distinct resource: nothing persona-shaped is added under
`/v1/memories`, whose table is exactly the one the memory design documents
(four reads, two of them since ADR-0224, and since ADR-0117 two writes) and
which Milestone 17's route walk still proves.

```text
GET    /v1/persona                                   persona.read
PUT    /v1/persona                                   persona.write
GET    /v1/persona/history                           persona.read
GET    /v1/persona/nominations                       persona.read
POST   /v1/persona/nominations/{nomination_id}/affirm    persona.write
POST   /v1/persona/nominations/{nomination_id}/decline   persona.write
POST   /v1/persona/preview                           persona.write
GET    /v1/persona/boundaries                        persona.read
```

The persona design owns the request and view schemas, the `expected_version`
precondition on every write — a stale version is this document's existing
`conflict` code, with no partial write — the content-refusal rules, and
fourteen gates. The routes use this document's error envelope and closed code
vocabulary unchanged; the scope vocabulary block above carries the pair,
as it does the Milestone 14 scopes.

### The Milestone 24 device-channel extension

[device-channel-and-sms.md](device-channel-and-sms.md) adds three routes and no
scopes: the phone fetches and answers its own invocations under the existing
`device.read` and `device.write`, and posts captured messages under
`device.write`. The router is mounted only when `AGENT_DEVICE_CHANNEL_ENABLED`
is set, and configuration refuses a deployment that sets exactly one of the two
device flags.

```text
GET    /v1/devices/{device_id}/invocations                          device.read
POST   /v1/devices/{device_id}/invocations/{invocation_id}/result   device.write
POST   /v1/devices/{device_id}/messages                             device.write
```

Every one of the three revalidates the device before it reads or writes
anything: unknown or another principal's device is `404`, a revoked one is
`409` with reason `device_revoked`. The invocation store resolves a row by
identifier alone, so ownership is checked here rather than inferred there. A
posted result is first-wins — a replay or a disagreeing second post returns the
recorded row — and an invocation the server already expired refuses every post
with `409` and reason `device_invocation_expired`.

Ingest adds one code to the taxonomy, `device_ingest_error`, whose closed
reason decides its status: `ingest_daily_cap` is `429`, `channel_disabled` is
`409`, and the remaining validation reasons are `422`. Its `details` carry the
reason and nothing else — never the message. The response to an accepted
message is `202` with the routing (`duplicate`, `session_id`, `run_id`); the
body the device captured appears in no response, no error, and no log line.

### The ADR-0129 browser task-grant extension

[browser-automation.md](browser-automation.md) adds three routes and no
scopes: the owner lists, reads, and revokes browser task grants under the
existing `browser.grant.read` and `browser.grant.write`. The router is mounted
only when `BROWSER_TASK_GRANTS_ENABLED` is set, so the routes are absent while
the feature is off and the Milestone 5 census above is unchanged. There is no
create route: a task grant is created only by resolving a `browser.act`
approval with `approve_for_task`.

```text
GET    /v1/browser-task-grants                        browser.grant.read
GET    /v1/browser-task-grants/{grant_id}             browser.grant.read
POST   /v1/browser-task-grants/{grant_id}/revoke      browser.grant.write
```

The list takes `session_id`, `status` (`active` or `all`), `limit` (1 to 200),
and an opaque cursor, and orders by creation, newest first; an unowned
`session_id` is `404`, and a bad `status` or cursor is `400
malformed_request`. A cross-principal grant is `404`. Revoke ends an active
grant and returns its view; revoking an ended grant returns it unchanged with
`200`, so a retry is safe. Views never carry a page URL beyond the configured
origin and path prefix. `approve_for_task` on
`POST /v1/approvals/{approval_id}/resolve` also requires
`browser.grant.write`, checked by the application service before any read;
the route's declared scope stays `approval.resolve`.

### Tenancy is a repository argument, never a filter applied afterwards

Every repository method that reads a tenant-scoped resource takes the
`tenant_id` as an argument and includes it in the `WHERE` clause. It is
not applied as a post-filter in the service layer, because a post-filter
is a correct-looking piece of code that leaks on the day somebody adds a
`LIMIT` above it. The `sessions` and `artifacts` tables carry
`tenant_id` directly; `runs`, `events`, `approvals`, and
`tool_invocations` reach it through `session_id`, and the repository
joins rather than trusting the caller.

## Sessions

```http
POST /v1/sessions
```

Section 16 fixes the request and the response. This document adds five
things: the status vocabulary, the `agent_version` resolution rule, the
metadata bound, the optional trusted browser-profile binding, and the read
route the corpus never named.

### `SessionStatus`

```python
class SessionStatus(StrEnum):
    ACTIVE = "ACTIVE"
    CLOSED = "CLOSED"
```

`SessionStatus` is referenced in Section 5 and declared nowhere. It is
declared here, uppercase, matching `RunStatus` and matching the values
the DDL's guarded updates would compare against. Section 16's example
response shows `"active"` in lowercase; that sample is read as
illustrative rather than as a contract, and Section 16 is not edited.
The mismatch is recorded as an open question, because the alternative —
lowercase session status beside uppercase run status on the same wire —
is the kind of inconsistency a client library encodes as two enums and
a comment.

Two values, not more. A session is open or it is finished. There is no
`ARCHIVED` because nothing in the corpus archives one, and no `DELETED`
because deletion hard-removes the live session row. Its content-free tombstone
is an idempotency record, not a third session state.

### The title belongs to the shared core

`SessionView.title` is server-owned conversation-history state, not a title a
client may keep only in its local cache. On the first top-level user message,
the application collapses whitespace in the first non-empty text block and
stores its first 64 characters with the session. A message containing no
non-empty text leaves the nullable field unset. That first-message title is a
placeholder: after the first completed reply, and again whenever the subject
clearly moves, a model-generated title replaces it in the same field
([conversation-titles.md](conversation-titles.md), ADR-0155). Titles that
other features set when they create a session are never replaced.

Sessions created before this rule had a null stored title even though their
event log contained conversation history. Reads derived the same title from
the earliest `user.message.created` event and stored it, until no such row
remained and ADR-0411 retired the derivation. The list and point-read routes
return the stored title, the same on a newly installed client as on the client
that started the conversation.

### `agent_version` is resolved at creation and frozen

The request names an `agent_id` and never a version. The server resolves
the current version of that agent at creation, writes it to
`sessions.agent_version`, and every run in the session uses it. An agent
upgraded mid-session would otherwise change behaviour underneath a
conversation that already has history, which is the failure
[context-engine.md](context-engine.md) is built to avoid.

A new version therefore requires a new session. This is the same
decision ADR-0013 makes for skill version pinning, applied to the agent
as a whole.

An unknown `agent_id` is `not_found` with status 404, not a validation
error, because the identifier names a resource that does not exist.

### Metadata is opaque, bounded, and never read by the agent

`metadata` is a client-owned JSON object. Except for reserved platform keys,
the server stores it, returns it, and does not interpret it. It must be a JSON
object at the top level, and its serialized form must not exceed 8 KiB. A
client-supplied reserved key or either bound violation is `malformed_request`.
The scheduler-owned `schedule_id` and delegation-owned `run_kind` keys are
reserved provenance: public session creation rejects both, and only their
trusted internal materializers write them.

The important rule is the third one and it is a security rule.
**Session metadata is never placed in a model prompt.** It is client
input, which makes it untrusted under
[tool-system.md](tool-system.md)'s rule that no external text reaches
the model unlabelled, and a metadata field is exactly the shape an
injection takes when somebody decides it would be convenient to show
the model the client's `"user_note"`. If a value must reach the model it
travels as message content, where the trust label
[context-engine.md](context-engine.md) requires can be attached to it.

Milestone 10 adds an optional top-level `browser_profile_id` to the creation
request. It is not ordinary metadata: supplying it requires
`browser.profile.read`, and the application re-reads that UUID under the
authenticated tenant/principal and requires a `READY` profile before creating
the session. The server then stores only the UUID under the reserved
`browser_profile_id` metadata key. Clients cannot set that key through
`metadata`, and neither form reaches the model. This is the trusted profile pin
used by hosted browser composition when there is no deployment-wide profile.
Runs in a session created with it use the browser-task limits of
[runtime-loop.md](runtime-loop.md) (ADR-0130), so their run body shows
`limits.max_cost_usd`.

### Reading a session

```http
GET /v1/sessions/{session_id}
```

This route is not in Section 16 and is added here, because a client
that reconnects with only a session identifier has no way to learn the
session's status or find its runs. It is the one route this document
adds, and it adds no capability: everything it returns is already
readable by a client that kept its own records.

```json
{
  "id": "uuid",
  "status": "ACTIVE",
  "agent_id": "general",
  "agent_version": "1",
  "title": null,
  "metadata": {},
  "created_at": "2026-01-01T00:00:00Z",
  "updated_at": "2026-01-01T00:00:00Z",
  "active_run_id": null,
  "last_run_id": null
}
```

`active_run_id` is the run in this session whose status is not terminal,
or null. It is derived from the partial index
[event-log-and-persistence.md](event-log-and-persistence.md) already
declares — `WHERE status NOT IN ('COMPLETED','FAILED','CANCELLED')` —
and it is what a reconnecting client needs to decide whether to open a
stream or submit a message.

`last_run_id` is the most recently created run in the session, whether active
or terminal, or null if the session has no runs. It lets a history client reopen
the latest transcript without maintaining an authoritative device-local run
index.

`next_event_sequence` is not returned. It is an internal allocation
counter, and a client that reads it will treat it as a stream position,
which it is not.

### Authoritative history index and deletion

ADR-0050 adds two principal-scoped routes after the completed Milestone 5
surface:

```http
GET /v1/sessions?limit=50&cursor=<opaque>
DELETE /v1/sessions/{session_id}
```

The list response uses the standard page shape:

```json
{
  "items": [
    {
      "id": "uuid",
      "status": "ACTIVE",
      "agent_id": "general",
      "agent_version": "1",
      "title": null,
      "metadata": {},
      "created_at": "2026-01-01T00:00:00Z",
      "updated_at": "2026-01-01T00:00:00Z",
      "active_run_id": null,
      "last_run_id": "uuid"
    }
  ],
  "next_cursor": null
}
```

It is ordered by `updated_at DESC, id DESC` and paginated by that keyset.
Appending a persisted event advances the session's `updated_at`, so the order
reflects server-observed conversation activity. The repository applies tenant
and principal ownership before ordering and limiting; the client cannot supply
either identifier.

Delete returns `204 No Content` only after the durable session graph is removed.
A non-terminal run makes deletion unsafe and returns `409 invalid_state` with
`details.reason = "active_run_exists"` and `details.run_id`; the caller must
cancel and observe termination first. A missing, cross-tenant, or differently
owned live session returns `404`. A repeat by the principal who already deleted
the session returns `204`, based on a content-free ownership tombstone.
A delayed message submission to that deleted session returns `404`, even
with the original `Idempotency-Key`. It cannot enqueue another run.

The database transaction removes runs, events, checkpoints, projections,
approvals, invocations, artifact metadata, session recall traces, session-bound
memory and consolidation records, and knowledge documents sourced from the
session's artifacts. Published skill revisions survive as separately managed
resources, with an authoring-run reference detached if necessary. Artifact
references enter a durable deletion queue in the transaction; the request tries
to delete external bytes immediately and maintenance retries failures until the
queue is empty. The permanent tombstone retains only session, tenant, principal,
and deletion-time identifiers and contains no conversation content.

### Durable session transcript

ADR-0053 adds the read counterpart to the existing message-submission path:

```http
GET /v1/sessions/{session_id}/messages?limit=100&cursor=<opaque>
```

It requires `session.read` and returns the standard page shape:

```json
{
  "items": [
    {
      "sequence": 12,
      "role": "user",
      "content": [{"type": "text", "text": "What changed?"}]
    },
    {
      "sequence": 18,
      "role": "assistant",
      "content": [{"type": "text", "text": "The durable answer."}]
    }
  ],
  "next_cursor": null
}
```

Items are ordered by ascending immutable session sequence. The default page size
is 100 and the server clamps it to 200. The cursor is opaque and identifies the
last sequence counted toward the page, which is a reply left empty by a deletion
when one ends the page; a client continues with `next_cursor` even when `items`
is empty. An invalid cursor is `malformed_request`. As on
the point read, a missing, cross-tenant, or differently owned session is 404.

The route is a transcript projection rather than an event-log export. Ordinary
`user.message.created` and `assistant.message.completed` events produce items,
and the response converts their content to the public content-block vocabulary.
An assistant item carries a `file` block for each file its run exported
(ADR-0122), after the text; the block names an artifact the owner reads through
`GET /v1/artifacts/{artifact_id}/content`. An assistant item omits a file or image
block whose artifact is expired or gone, as after `artifact.delete` (ADR-0277).
The event keeps the reference. A reply left with no block still counts toward the
page and moves the cursor, so a page can hold fewer items than its limit.
The `calling`-authored `user.message.created` event that seeds a call report
(ADR-0325) is context-only and produces no transcript item.
The scheduler-authored `user.message.created` event that seeds a scheduled run
is context-only and does not produce a transcript item; its complete
instruction remains available through the authorized schedule point read. Tool
lifecycle events, system events, provider continuation data, private reasoning,
and transient stream deltas are excluded. Persistence applies those filters and
the page's `limit + 1` bound before hydrating events, so hidden or unrelated
internal events cannot shrink a page or expand one transcript request into an
unbounded scan. A client restores every page before attaching to `active_run_id`
or `last_run_id` and records the returned sequences in the same persisted-event
deduplication set used by SSE replay. Replaying the latest run therefore fills
current run state without duplicating its durable messages.

## Submitting a message, and the two mechanisms that share the name

```http
POST /v1/sessions/{session_id}/messages
Idempotency-Key: <client-generated-key>
```

Section 16 fixes the request body, the `202 Accepted`, the response
`{"run_id", "status"}`, and the rule that a repeated key returns the
original run. What follows is the order of operations, the conflict
behaviour, and the disambiguation of a word the corpus uses for two
unrelated things.

### Connecting an existing conversation (ADR-0172)

`POST /v1/sessions/{session_id}/messages` accepts an optional top-level
`browser_profile_id` UUID. Selection requires `session.write` and
`browser.profile.read` in addition to `run.write`, and participates in the
message's idempotency hash. Raw metadata cannot forge this binding.

`PUT /v1/sessions/{session_id}/website` accepts the closed body
`{"browser_profile_id": "uuid"}` and returns `200 {"run_id": null}` for an
idle selection, or the resumed original run UUID for a missing-access wait.
It requires `session.write` and `browser.profile.read`; resumption also requires
`run.write`. Both session and profile are tenant/principal scoped (404 for an
unowned resource). Malformed input returns 400, missing scope 403, and closed
sessions, unavailable profiles or conflicting active work 409. READY,
AUTHENTICATION_REQUIRED and NEEDS_USER profiles may be selected for idle work;
resuming a missing-access wait requires READY access to its requested origin.
The session admission lock serializes selection and run creation. The same
selection is idempotent; changing an active run's account is rejected.

A verified connection resolves only the pending preflight question and emits
`browser.connection.resumed`, never a fabricated owner message. Replaying the
same connection cannot create another run or another action. Cancelled, expired
or nonwaiting requests cannot resume. The native Website Access entry connects
the originating chat and watches the resumed run after successful sign-in.

### Offering a website the owner named (ADR-0251)

In a composition that resolves profiles per session, admitting an owner
message through `POST /v1/sessions/{session_id}/messages` that starts a new run
matches the owner's typed text against their own Ready, Authentication
required and Needs user profiles. Inbound surfaces, schedules, delegated runs,
input to a waiting run and an exact X follow command are never matched. A match
appends `session.browser.offered` (offer ID, source message sequence, matched
profile IDs and origins, the origin the chat already uses) and never connects
the chat or holds the run. The event carries the source run's ID, so that
run's event stream delivers it; clients read the offer only after seeing it.

`GET /v1/sessions/{session_id}/website-offer` declares `browser.profile.read`
and also requires `session.read`. It returns `200 {"offer": null}` or
`200 {"offer": {"offer_id", "source_sequence", "connected_origin", "websites":
[{"profile_id", "origins", "status"}], "expires_at"}}`. An offer is open until
the next `user.message.created` in the chat, any `session.browser.connected`,
24 hours after the offer, or the loss of every offered profile; an unowned
session is 404 and a missing scope 403.

`PUT /v1/sessions/{session_id}/website` accepts an optional `offer_id`. With
one, it also requires `run.write`. Under the admission lock, an open offer that
names the profile and a chat without an active run connect the chat under the
rules above and admit one continuation run, returned as `{"run_id": "uuid"}`.
Its seed is `user.message.created` with the principal actor, the fixed text
"I connected <host> to this chat. Please continue my earlier request." and an
`origin` of kind `browser_offer` naming the offer and source sequence, with
derivation key `browser_offer:<offer_id>`. The owner's tap admits it, so it has
interactive authority. When the chat's active run is the offer's source run,
waiting for the owner's answer to a question with nothing else pending, the
same text is delivered instead as the owner's answer to that question, in that
run: `user.message.created` with the principal actor, the `question_id`, the
`browser_offer` origin and the same derivation key, and the response names
that run. The connection starts a new capability epoch as the browser-access
wait does: tool pins are planned again, the provider continuation is dropped,
the run's offer row is cleared, and the run takes the browser-task limits.
A replay returns the same run; an expired, superseded,
consumed or foreign offer, or a profile it does not name, is `409 conflict`
with reason `browser_offer_not_open`, and any other active run is `409` with
reason `active_run_exists`. Without `offer_id` the endpoint is unchanged.

### The handler's order of operations

1. Authenticate, producing the `Principal`.
2. Check `run.write`.
3. Load the session in the principal's tenant, or 404.
4. Reject a `CLOSED` session with `invalid_state_transition` and status 409.
5. Validate the content blocks. Since ADR-0120 an `image` or `file` block
   must name an upload of the caller in this session that has not expired,
   or it is `not_found`; the stored parts take the upload's recorded type,
   name, size, and page count, and the upload is claimed by the run once it
   is enqueued.
6. Resolve the idempotency key, which either returns an existing run or
   reserves the key.
7. Decide routing: new run, input delivery, or conflict.
8. In one transaction, insert the run, append the user message to the
   session's event log, and commit.
9. `NOTIFY` the worker channel, outside the transaction's critical path
   but after commit, per ADR-0010.
10. Return `202` with the run identifier and status.

Step 8 is one transaction on purpose. A run that exists without its
triggering message is a run the worker claims and cannot execute, and
a message without a run is a message nothing will ever answer.
[event-log-and-persistence.md](event-log-and-persistence.md)'s sequence
allocation applies unchanged: the append increments
`sessions.next_event_sequence` atomically and `UNIQUE(session_id,
sequence)` is the backstop.

Step 9 is after commit because ADR-0010 makes `NOTIFY` transactional and
a hint. If the process dies between commit and notify, the run is still
claimed on the queue's next poll. Nothing is lost; a small amount of
latency is.

### Routing: new run, resumed run, or 409

The session has at most one non-terminal run, enforced by the partial
unique index ADR-0004 declares. What happens when a message arrives for
a session that already has one is decided by that run's status, and it
is decided by the API from stored state, never by the model.

| Active run status | Result |
| --- | --- |
| none | new run, `202` |
| `WAITING_FOR_USER` | routed to input delivery, `202` |
| `QUEUED`, `RUNNING`, `WAITING_FOR_APPROVAL` | `conflict`, `409` |

The middle row is the only case in the system where a `ConflictError`
becomes a `202`, and [runtime-loop.md](runtime-loop.md) says so
explicitly. The 409 body carries
`details.reason = "active_run_exists"` and `details.run_id`, so a client
can stream the run that is already in flight rather than guess.

Section 27.3 permits one configured policy — route the text, or reject
it with guidance — and requires that the server not silently do both.
The configured default is to route, because a user answering a question
the agent asked expects the answer to land, and the alternative asks
every client to implement the routing rule the server already has the
state to apply. The setting exists so a deployment that wants strictly
explicit input delivery can have it.

### Follow-ups to a working run (ADR-0324)

With `AGENT_RUN_STEERING_ENABLED` set, the third row of the table splits.
The run is steerable when it is a top-level interactive run, the caller is
its principal, and the principal's own message seeded it. A run the platform
seeded, such as the call report (ADR-0325), is not steerable: it holds only
the scopes its note needs.

| Active run | Result |
| --- | --- |
| steerable; `QUEUED`, `RUNNING`, `WAITING_FOR_APPROVAL` | held as a follow-up, `202` |
| steerable, eight follow-ups already pending | `conflict`, `409`, `pending_input_limit` |
| child, scheduled, delegated or platform-seeded run, or another principal | `conflict`, `409`, `active_run_exists` |

A follow-up is text. An `image` or `file` block is `malformed_request`, and
the client keeps staged attachments for the next initiating message. The
response is the message route's body with one more field:

```json
{"run_id": "uuid", "status": "RUNNING", "pending_input_id": "uuid"}
```

`run_id` and `status` are the active run's, and a new run's body is unchanged:
it has no `pending_input_id`. With an `Idempotency-Key` the id is derived from
the principal and the key, and the request's fingerprint is kept
on the inbox row and on the event that reads, carries over or drops it. A
repeat with the same body therefore returns the same `pending_input_id` with
`200` in every one of those states, and the same key with another body is
`409` `idempotency_key_reused` in every one, as is the same key in another
chat. These receipts do not expire. The lookup runs even with the
setting off, so turning it off cannot turn an accepted follow-up into a new
run. The handler
holds the session's admission lock, as for any message. It inserts the row
and appends nothing: it must not touch the run's row, which the run's worker
locks before the session's. A run that ended first is routed as a session
with no active run. There is no `NOTIFY`, because the worker reads the inbox
at its next step.

The run view gains `pending_inputs`, a list of `{"id", "content",
"created_at"}` in arrival order, so a second device can show what is
waiting. The stream carries `run.input.dropped` with `pending_input_id` only,
and a read follow-up arrives as an ordinary `user.message.created` that
repeats the id. `POST /v1/runs/{run_id}/input`
is unchanged and still requires `WAITING_FOR_USER`. A follow-up never
resolves an approval. The loop and the terminal rule are in
[runtime-loop.md](runtime-loop.md#follow-ups-to-a-working-run-adr-0324).

### Two idempotency mechanisms, two scopes, one word

This is the disambiguation, and it is load-bearing because the corpus
uses "idempotency key" for both.

**The HTTP mechanism** is the `Idempotency-Key` header on this endpoint.
It is scoped to a client request. Its record is the `idempotency_keys`
table [event-log-and-persistence.md](event-log-and-persistence.md)
declares at Milestone 2, keyed on the client-supplied string, carrying
`tenant_id`, `principal_id`, `request_hash`, `run_id`, `created_at`, and
`expires_at`. Its purpose is that a client retrying a submission after a
timeout does not start a second turn.

**The tool mechanism** is `tool_invocations.idempotency_key`, owned by
the `ToolInvocationRepository` port that
[milestone-map.md](milestone-map.md) schedules at Milestone 1. It is
scoped to a tool call inside a run, and its purpose is that a step
retried after a crash does not execute the same side effect twice. No
HTTP client ever sees it.

They share a name, a column name, and nothing else. An implementer who
reads them as one mechanism will put the HTTP table at Milestone 1,
where its DDL does not exist, or will try to satisfy the tool port with
a header nobody sends.

### How the HTTP key behaves

1. **The header is optional.** Without it, every submission creates a
   run. Section 16 shows the header on the request and does not require
   it, and requiring it would break the simplest possible client for a
   guarantee it did not ask for.
2. **The key is scoped to `(tenant_id, principal_id, key)`.** Two
   tenants using the string `1` do not collide. The table's primary key
   is the client string; the scoping columns are part of the lookup
   predicate.
3. **A repeat with a matching `request_hash` returns the original
   run**, with `200` rather than `202`, because nothing was accepted.
   The body is identical otherwise. This is Section 16's rule, and the
   status distinction is what tells a client its retry was a retry.
4. **A repeat with a different `request_hash` is `conflict` with status
   409** and `details.reason = "idempotency_key_reused"`. This is the
   `ConflictError` case [runtime-loop.md](runtime-loop.md) names. The
   hash exists precisely so that a client bug — reusing a key across
   different messages — surfaces as an error rather than as a silent
   return of an unrelated run.
5. **`request_hash` is over the canonicalized request body**, not the
   headers and not the path. Canonicalization is the same JSON
   canonicalization the tool system uses for
   `normalized_arguments_hash`, so there is one such function in the
   codebase.
6. **A key expires after 24 hours** and expired rows are deleted by the
   same maintenance path that prunes other bounded tables. After
   expiry the key is reusable, which is safe because a client retrying
   a day-old submission is not retrying, it is submitting.
7. **A concurrent repeat waits rather than racing.** The insert of the
   key row happens in the same transaction as the run insert, so the
   second request blocks on the primary key and then reads the
   committed row. This is the property the in-memory adapter cannot
   honestly provide, which is why the concurrent-dedup gate is
   Milestone 2 — the same reasoning ADR-0027 decision 10 applies to
   the tool port.
8. **A key whose run creation failed is not retained.** The row is
   written in the failed transaction and rolls back with it, so a
   retry after a server error creates the run rather than returning a
   conflict about a run that does not exist.

A key longer than 255 characters is `malformed_request`. There is no
format requirement beyond that; a UUID is the obvious choice and the
server does not care.

## Runs: the response body the corpus never wrote

```http
GET /v1/runs/{run_id}
```

Section 15 gives `runs` fifteen columns and four other documents add
eleven more, so the table is twenty-six columns by the time the corpus
is built. This returns thirteen of them, reshaped, and withholds
thirteen, and the split is almost exactly the seam between the two.
Every Section 15 column is in the body except `lease_owner` and
`lease_expires_at`; every column added afterwards is withheld. Of the
thirteen withheld, one value still reaches the client: `deadline_at`
arrives inside `limits`, where it was a domain field before
[runtime-loop.md](runtime-loop.md) gave it a column.

`lease_owner`, `lease_expires_at`, `lease_epoch`, and `attempts` are
queue internals and stay internal — a client that can see the lease
will build something on top of it, and the lease is the worker's
business. `tenant_id` and `principal_scopes` belong to the
authorization record and are not a client's to read back.

```json
{
  "id": "uuid",
  "session_id": "uuid",
  "parent_run_id": null,
  "status": "RUNNING",
  "step_count": 3,
  "model_call_count": 3,
  "tool_call_count": 2,
  "usage": {
    "input_tokens": 4120,
    "output_tokens": 388,
    "cost_usd": "0.0214"
  },
  "limits": {
    "max_steps": 40,
    "deadline_at": "2026-01-01T00:15:00Z",
    "max_cost_usd": "1.00"
  },
  "failure": null,
  "cancel_requested_at": null,
  "created_at": "2026-01-01T00:00:00Z",
  "updated_at": "2026-01-01T00:00:12Z"
}
```

Six rules govern that body.

1. **`status` is the `RunStatus` value verbatim**, uppercase, one of the
   seven [runtime-loop.md](runtime-loop.md) declares. It is the client's
   entire state machine: `QUEUED` and `RUNNING` mean wait,
   `WAITING_FOR_APPROVAL` means a human must act,
   `WAITING_FOR_USER` means this client must answer, and the three
   terminal values mean stop polling.
2. **`failure` is null unless `status` is `FAILED`**, and when present
   it is the `RunFailure` shape with `reason`, `message`,
   `step_number`, `attempt_number`, and `occurred_at`. Its
   `error_class` and `details` are not exposed: the class is an
   internal type name and the details may carry tool output. `reason`
   is the `FailureReason` enum, which is a closed vocabulary a client
   can branch on, and that is what a client actually needs.
3. **Monetary values are strings**, always, in both `usage` and
   `limits`. A cost serialized as a JSON number is a cost rounded by
   whatever parsed it, and a budget comparison performed on a rounded
   number is a budget that can be exceeded by rounding. This is the
   same reason the corpus uses `Decimal` internally.
4. **`usage` accumulates and is readable mid-run.** A client polling a
   `RUNNING` run sees the cost so far, which is the point.
5. **`cancel_requested_at` is exposed** because it is the only way a
   client can distinguish a run that will stop shortly from one that is
   still working. A run may be `RUNNING` with a cancel request pending
   for up to one heartbeat interval plus the time to the next
   observation point.
6. **`parent_run_id` is exposed and child runs are not enumerated.**
   The field already exists on the table; a `GET /v1/runs?parent=` list
   is not designed and is not needed for 0.1, where the only client of
   child runs is the runtime itself.

`agent_id` and `agent_version` are not on the run, because they are on
the session and a run cannot change them.

## Cancellation across a process boundary

```http
POST /v1/runs/{run_id}/cancel
```

This is [readiness.md](readiness.md)'s sixth gap, and it is half-closed
already: [runtime-loop.md](runtime-loop.md) specifies the worker's half
completely — a poller in the same supervisor task as the heartbeat reads
`runs.cancel_requested_at` in the same query that refreshes the lease,
at the heartbeat interval, and the token it refreshes is observed at six
points. What was missing is the sentence that says the endpoint is what
writes that column. It writes that column.

The endpoint's behaviour depends on the run's status, and the split is
the one Section 6.4 already draws between a run a worker holds and a run
nobody holds.

| Status | Effect | Response |
| --- | --- | --- |
| `QUEUED` | transition directly to `CANCELLED` | `200` |
| `WAITING_FOR_APPROVAL` | transition directly to `CANCELLED` | `200` |
| `WAITING_FOR_USER` | transition directly to `CANCELLED` | `200` |
| `RUNNING` | set `cancel_requested_at`, `NOTIFY` | `202` |
| terminal | no effect | `200` |

The direct transitions are safe because no worker holds the lease: a
`QUEUED` run has not been claimed, and both `WAITING_*` states released
the lease on suspension, which
[runtime-loop.md](runtime-loop.md) makes one mechanism with three kinds.
The transition is a guarded `UPDATE` with the expected status in the
`WHERE` clause, so a run claimed between the read and the write updates
zero rows and the handler falls through to the `RUNNING` path.

The `RUNNING` path is a write and a hint. The write is
`cancel_requested_at`; the hint is a `NOTIFY` on the run's channel that
lets the supervisor poll immediately instead of at its next heartbeat.
ADR-0010's rule holds without amendment: **the notification is a
latency optimization and no consumer may depend on receiving it.** With
the notification, cancellation is observed in milliseconds. Without it,
it is observed within one heartbeat interval. Both are correct; only one
is fast.

`202` rather than `200` for the `RUNNING` case is deliberate and
[runtime-loop.md](runtime-loop.md) already gives the reason: a
cancellation observed at points 5 or 6, after `effect_sent_at` is
stamped, does not abandon the tool call in flight. The request was
accepted; the work has not necessarily stopped. A `200` would claim
otherwise.

Cancelling an already-terminal run is `200` and does nothing. It is not
a `409`, because the client's intent — that this run not be running —
is satisfied, and returning an error for a satisfied intent makes
correct retry logic harder to write than it needs to be. Cancellation
is the one operation in this API that is idempotent by nature, and the
response reflects that.

`cancel_requested_at` is set once. A second cancel on a run that already
has one is `202` and leaves the original timestamp, so that the audit
record shows when cancellation was first requested rather than when it
was last retried.

## Delivering an answer to a waiting run

```http
POST /v1/runs/{run_id}/input
```

ADR-0009 names this route and Section 27.3 designs its behaviour: the
service validates the run is `WAITING_FOR_USER`, appends the answer as
the resolution of the outstanding question, re-enqueues the run, and
the loop continues from its checkpoint. Three things this document
adds.

**The request carries content blocks and optionally the question
identifier.**

```json
{
  "content": [{"type": "text", "text": "Use the EU region."}],
  "question_id": "uuid"
}
```

**Idempotency is on `(run_id, question_id)`**, which is Section 27.3's
own rule. `question_id` is the identifier of the outstanding
`conversation.ask_user` invocation, and it is carried on the
`run.waiting_for_user` event so a client that streams the run has it
without a second request. When omitted, the server uses the run's
current outstanding question, which is unambiguous because there is at
most one. Supplying a stale `question_id` — one already resolved — is
`conflict` with status 409 rather than a silent second resume, and that
is the entire reason the field exists.

The runtime's own sign-in pause adds `sign_in` to that event's
`suspension`: `browser_profile_id`, `origin` and `expires_at` when the run waits
for a verified sign-in, otherwise none of them. A client shows a sign-in card
for it. With a waiting website the card takes no answer until `expires_at`, when
the run stops resuming by itself and a reply continues it. Without one there is
no expiry to wait for: the owner signs in and replies at any time. A run with a
deadline adds `run_deadline_at` in both cases, past which the card offers only
stopping the run (ADR-0280).

**A run not in `WAITING_FOR_USER` is `invalid_state_transition` with status 409.**
Not 404: the run exists, and telling a client its answer arrived too
late is more useful than telling it the run is gone. A waiting run whose own
deadline has passed gets the same answer and stays waiting, because only
stopping it remains (ADR-0280). A message sent to its session instead still
ends it with `deadline_exceeded`, which frees the chat on surfaces that cannot
stop a run.

The response is `202` with the same body as message submission, so a
client that answered a question and a client that started a turn hold
the same shape and can share a code path.

## The event stream

```http
GET /v1/runs/{run_id}/events
Accept: text/event-stream
Last-Event-ID: 41
```

Section 16 fixes the frame format and one sentence of consumer
behaviour: *"On reconnect, replay persisted events after
`Last-Event-ID`, then continue streaming new events."* ADR-0010 fixes
the transport underneath it — `LISTEN`/`NOTIFY` for wakeup and live
delivery, persisted events as the replayable source of truth, the SSE
`id` as the per-session sequence, and transient events never replayed.
This section is what sits between those two: the framing rules, the
handoff that makes replay gapless, and the four things a client must
not infer.

### Frame shapes

Two kinds of frame travel on this stream and they are distinguished by
one field.

A **persisted** frame carries an `id`, and its `id` is the event's
`sequence` — the per-session number
[event-log-and-persistence.md](event-log-and-persistence.md) allocates
by atomic increment.

```text
id: 42
event: tool.call.completed
data: {"run_id":"...","tool_name":"math.calculate",
       "status":"succeeded"}
```

A **transient** frame carries no `id` at all.

```text
event: message.delta
data: {"run_id":"...","text":"twelve times nine is "}
```

That absence is a specification, not an omission, and it is the single
most load-bearing rule in this section. The EventSource specification
advances a client's last-event-ID only when a frame carries an `id`
field. A transient token delta has no sequence, because it was never
persisted and ADR-0010 rejected persisting it. An implementation that
stamps a synthetic `id` on a delta — a counter, the previous sequence,
a timestamp — corrupts every subsequent reconnect: the browser sends
that value as `Last-Event-ID`, the server replays persisted events
after it, and events the client never received are skipped. Omitting
`id` on transient frames is what keeps `Last-Event-ID` meaning exactly
"the last persisted event I hold".

The `data` payload is a single line of compact JSON. A payload
containing a newline would terminate the frame early, so serialization
uses no pretty-printing and escapes newlines inside strings, which
compact JSON does by construction.

`tool.call.progress` is an additional transient event for builtin browser calls
(ADR-0306). Its trusted envelope contains `run_id`, `call_id`, `name` and a
`browser_progress` record with version, phase, placement and elapsed milliseconds.
It has no event id, is not replayed, and does not change tool or run status.
Clients ignore invalid records and progress received after the call completes.
The ordinary terminal tool event remains authoritative.

### The ids are per-session and the endpoint is per-run

A run's stream shows the sequences belonging to that run's events, and
those sequences come from a counter shared with every other run in the
session. A stream that shows 41, 42, then 57 is a correct stream: 43
through 56 belong to a different run, or to session-level events this
endpoint does not carry.

The scheduler-authored user event that seeds a scheduled run is also omitted
from this public stream. The server still advances its internal replay
watermark across that durable sequence, so it appears only as another legal
gap; the completed assistant message remains public and replayable.

**A client must never infer a gap from non-contiguous ids.** This is
the first of the four non-inferences, and it is the one a client author
gets wrong by default, because a monotonically increasing integer
labelled `id` looks like a sequence number for the thing being
streamed. It is a sequence number for the session.

The alternative — a per-run counter — was considered and rejected here
because ADR-0010 already fixed the id as the session sequence, and
because a per-run counter would require a second allocation column and
a second uniqueness constraint to protect it, doubling the machinery
[event-log-and-persistence.md](event-log-and-persistence.md) built once
and carefully.

### Replay, and the handoff that makes it gapless

The naive implementation reads the persisted events after
`Last-Event-ID`, writes them, then subscribes to the notification
channel. It drops every event that is committed between the read and
the subscribe. The window is small and it is not empty, and a stream
that silently omits `tool.call.completed` is worse than one that dies.

The correct order inverts those steps and adds a buffer.

1. **Subscribe first.** Issue `LISTEN` on the session's channel before
   any read. Arrivals are buffered in memory, not written.
2. **Read the persisted prefix.** Select the events for this run with
   `sequence > Last-Event-ID`, ordered by sequence, and write each one.
   Note the highest sequence written as `w`. With no `Last-Event-ID`,
   the prefix starts at the beginning of the run.
3. **Drain the buffer, discarding anything at or below `w`.** Those
   are the events the read already returned. What remains is exactly
   what committed during the read.
4. **Go live.** Subsequent notifications are written as they arrive.

Subscribing before reading is what makes it gapless. Discarding by
sequence is what makes it duplicate-free. Neither works without the
other, and the buffer is what lets both hold at once.

Two details make step 4 safe.
[event-log-and-persistence.md](event-log-and-persistence.md)'s rule
that *"a reader asks for events after a watermark; it never waits for a
specific next sequence"* applies here unchanged: gaps in the sequence
are normal, and a stream that blocked waiting for sequence `w+1` to
appear would block forever the first time a concurrent run took that
number. And ADR-0010's rule that *"notification is a hint, never a
delivery"* means the live path cannot be the only path — a stream that
has seen no notification for its poll interval re-reads from `w`, which
costs an indexed query on `(run_id, id)` and removes any dependence on
a notification arriving.

**A client must never assume replay includes transient events.** This
is the second non-inference and ADR-0010 states it: transient events
are never replayed. A client that reconnects mid-answer will not
receive the token deltas it missed. It receives
`assistant.message.completed` with the finished text, which is the
durable record of what the deltas were building. A UI that renders
deltas and never reconciles against the completed message will show a
truncated answer after a reconnect, and the fix is to reconcile, not
to persist deltas. The completed message also carries the reply's `file`
parts, and `run.completed` repeats that same message as `final_message`
(ADR-0122), so a client that reconciles against either sees one reply.

Once a stream has delivered `assistant.message.completed`, the saved answer
supersedes buffered transient output for that run. The server discards those
remaining fragments while continuing durable delivery through `run.completed`.
On reconnect, an answer for the same run at or before `Last-Event-ID` also
suppresses fragments; the replay cursor must not erase that durable completion
state. Completion lookup filters by the requested run before selecting the latest
typed event below the exclusive cursor boundary. Earlier or later runs' saved
answers neither suppress the current run's output nor hide its own saved answer.
The two events commit separately; draining an older text fragment between them
can otherwise open a second message that completion fills with the same answer.

### Heartbeats

The server writes an SSE comment every fifteen seconds when nothing
else has been written.

```text
: heartbeat
```

A comment frame carries no `id`, no `event`, and no `data`, so it
cannot affect `Last-Event-ID` and cannot be mistaken for an event. It
exists because a run can sit in `WAITING_FOR_APPROVAL` for four hours
under [policy-and-approvals.md](policy-and-approvals.md)'s expiry
schedule, and an idle TCP connection through a proxy does not survive
four hours. Fifteen seconds is comfortably under the shortest default
idle timeout in common proxies.

### When the stream ends, and when it does not

The stream closes after writing the run's terminal event —
`run.completed`, `run.failed`, or `run.cancelled` — and the server
closes it rather than waiting for the client. A client that reconnects
to a terminal run receives the persisted events after its
`Last-Event-ID` and then an immediate close, which is what makes a
reconnect-after-completion return the tail of the run rather than
hanging.

The stream does **not** close when a run enters `WAITING_FOR_APPROVAL`
or `WAITING_FOR_USER`. Those are not terminal, the run resumes on the
same identifier, and a client watching a run through an approval should
not have to re-establish anything. This is the third non-inference: **a
client must not treat a suspension event as an end of stream.**

A stream opened on a run identifier that does not exist in the
principal's tenant is `not_found` with status 404, delivered as a
normal JSON error response before any SSE framing begins. Once framing
has begun the status is already `200` and cannot be revised, so every
check that can fail — authentication, scope, tenancy, existence —
happens before the first byte of the stream. A `Last-Event-ID` that is not a non-negative integer within the 64-bit range of an event sequence is `malformed_request` for the same reason.

A client can also leave at any moment, and the stream gives back what it
holds when it does. Each stream owns one dedicated PostgreSQL `LISTEN`
connection, and a dropped client cancels the request's scope, which is
delivered again at every later await. So `EventStreamResponse` closes the
stream shielded from that scope rather than leaving it to garbage collection,
and the broadcaster ends the connection without awaiting. On 2026-11-03, one
long chat reconnecting used up PostgreSQL's 100 connections in about three
minutes because neither held.

### Overflow

A client that reads slower than the run produces will eventually fill
the server's send buffer. The server does not buffer without bound, and
it does not drop events silently.

When a stream's buffer exceeds its limit, the server writes a final
frame and closes:

```text
event: stream.overflow
data: {"last_sequence": 812}
```

`stream.overflow` is a transport frame, not a persisted event type, and
it carries no `id` for the same reason transient frames do not. The
client's recovery is to reconnect with `Last-Event-ID: 812`, which
replays from the durable log at whatever rate the client can manage.
This is the fourth non-inference and the reason it is safe to state so
briefly: **a client must not treat the stream as the source of truth.**
The event log is. The stream is a fast path to it, and every failure
mode of the fast path resolves to reading the log.

The same holds on the client. Its read waits while the consumer is behind,
so a long replay is slowed by TCP rather than torn down and reconnected, and a
run waiting on the owner loads its approvals from `GET /v1/approvals` whether
or not its stream connects.

### What the payloads may not contain

Three rules constrain every frame on this stream, and all three come
from documents that already state them.

**No raw reasoning text, ever.** ADR-0006 forbids persisting it and
ADR-0007 keeps the provider-opaque continuation in the run checkpoint.
Reasoning deltas may be streamed as transient frames carrying text the
provider marked as reasoning, and they are never persisted and never
replayed; what persists is that reasoning occurred and its token count.

**No tracebacks.** Section 16's rule applies to the stream as much as
to a response body. A `tool.call.failed` payload carries the failure
class and message that the error taxonomy above defines, not the
exception that produced it.

**Tool results are subject to the same trust labelling as everywhere
else.** [tool-system.md](tool-system.md)'s rule that external text
reaches the model only under a label does not bind the API, which is
not the model — but a client rendering a tool result is rendering
untrusted text, and the payload therefore carries the same
`trust` label the context engine uses so that a UI can mark it.

The native Apple presentation does not rewrite that durable outcome when a
retryable argument-validation call is rejected. It renders a failed outcome
whose `reason_code` is in the `tool.invalid_arguments.*` family (or is
`tool.arguments_invalid`), whose `retryable` flag is true, and whose remediation
is `modify_arguments` as **Needs correction**. When the immediately following
invocation of the same tool completes, that earlier card becomes **Corrected and
retried**. The original `tool.call.failed` event and its result remain intact;
an intervening activity or a non-argument failure is never presented as
recovered. Presentation preserves that same durable record while using its
more specific outcome vocabulary: `unavailable` renders as **Unavailable**, and
`tool.web.provider_rejected` renders as **Rejected** even though the executed
invocation remains a failed invocation under the tool-system contract. The
downloadable terminal client applies the same labels to its activity line.

## Approvals

[policy-and-approvals.md](policy-and-approvals.md) owns this surface
and writes the two read routes verbatim. This document adds only the
response bodies and the resolve semantics that the API layer must
implement.

```http
GET /v1/approvals?status=pending&run_id=&session_id=&limit=&cursor=
GET /v1/approvals/{approval_id}
POST /v1/approvals/{approval_id}/resolve
```

The list is tenant-scoped from the authenticated principal. **Tenancy
is never a query parameter**, which is the spec's own rule and worth
repeating here because a list endpoint is where somebody adds one.

An approval reads as:

```json
{
  "id": "uuid",
  "run_id": "uuid",
  "session_id": "uuid",
  "status": "PENDING",
  "tool_name": "shell.exec",
  "action_summary": "Delete 3 files under /tmp/build",
  "arguments": {"command": "rm -rf /tmp/build/*"},
  "risk": "HIGH",
  "policy_reason": "Destructive filesystem operation",
  "expires_at": "2026-01-01T04:00:00Z",
  "created_at": "2026-01-01T00:00:00Z",
  "resolved_at": null,
  "resolved_by": null,
  "decision": null
}
```

The view also carries `argument_digests`, an object holding the SHA-256 of each
top-level argument truncated for length and empty otherwise
([policy-and-approvals.md](policy-and-approvals.md)), and the grant-offer
fields described below, each null where it does not apply.

`policy_reason` is a human-readable statement of why approval was
required: one sentence from a closed table, never a reason code or model
text (ADR-0260). **The rule that fired is not exposed**, which is
[policy-and-approvals.md](policy-and-approvals.md)'s decision: a rule
identifier on the wire becomes a rule identifier in a client's
conditional, and the rule set is meant to be editable without breaking
clients.

Resolution takes the decision vocabulary and nothing else.
`approve_for_task` (ADR-0129) is valid only for a `browser.act` approval that
carries a task-grant offer, and its body repeats the offered origin and path
prefix. `approve_for_request` (ADR-0302) is valid only for a `browser.act`
approval that carries a `request_grant_offer`, and its body repeats the
offered profile id. An approval view carries `request_grant_offer` beside
`task_grant_offer`: the profile id and generation, the login's origins,
`duration_seconds` (7200) and a server-authored `summary`. A client that does
not know the field or the decision shows the card without it. Since ADR-0344
`approve_for_request` is also valid for a `job.manage`, `job.run` or
`schedule.update` approval carrying `job_request_grant_offer` (the job `slug`,
its access `ceilings`, `duration_seconds` 7200 and a `summary`); its
`request_grant` repeats `job_slug` instead of `profile_id`, and it requires
`jobs.run` instead of `browser.grant.write`. ADR-0342 decision 11 put
`script_request_grant_offer` (the `tool_name`, `duration_seconds` 7200 and a
`summary`) on a `sandbox.run_code` approval; its `request_grant` repeats
`tool_name`, and it requires no scope beyond `approval.resolve`. A
`request_grant` names exactly one of `profile_id`, `job_slug` and `tool_name`.

Since ADR-0342 decision 14 (2026-12-22) a new `sandbox.run_code` approval
carries no `script_request_grant_offer`. The field and its resolution stay for
MagicPath approvals; a script approval stored before then keeps the field, and
accepting its offer answers `request_grant_unavailable` (ADR-0411).

```json
{"decision": "approve_once"}
{"decision": "approve_for_task", "task_grant": {"origin": "https://www.example.com", "path_prefix": "/lesson"}}
{"decision": "approve_for_request", "request_grant": {"profile_id": "6f1c…"}}
{"decision": "approve_for_request", "request_grant": {"job_slug": "emerging-market-radar"}}
{"decision": "approve_for_request", "request_grant": {"tool_name": "mcp.magicpath.get_canvas_context"}}
{"decision": "deny", "reason": "Do not perform this action."}
```

Five behaviours the API layer owns:

1. **`approval.resolve` is required**, and it is the one scope the
   corpus already names.
2. **Resubmitting the same decision is `200`.** Resubmitting a
   different one is `conflict` with status 409 and
   `details.reason = "approval_already_resolved"`. This is the spec's
   rule, and it makes a client's retry safe without making a client's
   change of mind silent.
3. **Resolving an expired or cancelled approval is `409`**, carrying
   the current status in `details`. An expired approval has already
   failed its run with `APPROVAL_EXPIRED`, and the 409 is what tells a
   human why their click did nothing.
4. **Cross-tenant is `404`.** Never `403`.
5. **`approve_for_task` needs more than `approval.resolve`.** It also
   requires `browser.grant.write`, checked before any read. A body without
   `task_grant`, or with it on another decision, is `400
   malformed_request`. An offer that is no longer available is `conflict`
   with `reason = "task_grant_unavailable"`, and a repeated offer that
   differs is `reason = "task_grant_offer_mismatch"`; both leave the
   approval pending. `approve_for_request` follows the same rules with
   `request_grant`, `reason = "request_grant_unavailable"` and
   `reason = "request_grant_offer_mismatch"`.

Resolution writes the decision and then `NOTIFY`s, on the same terms as
every other notification in this document: the run resumes from its
checkpoint whether or not the notification arrives.

## Artifacts

```http
GET /v1/artifacts/{artifact_id}
GET /v1/artifacts/{artifact_id}/content
```

Section 16's rule — check authorization before returning either
metadata or content — is unchanged and is why both routes require
`artifact.read` and both apply the tenant check before touching
storage.

Metadata is the `artifacts` row minus its storage location. `run_id` is
null only for an ADR-0120 upload that no sent message has claimed yet:

```json
{
  "id": "uuid",
  "session_id": "uuid",
  "run_id": "uuid",
  "name": "report.csv",
  "media_type": "text/csv",
  "sha256": "e3b0c44298fc1c14...",
  "size_bytes": 41200,
  "metadata": {},
  "created_at": "2026-01-01T00:00:00Z"
}
```

`storage_uri` is not returned. It names a bucket and a key in the
deployment's object store, it is the one field that would let a client
attempt to address storage directly, and a client has no use for it
that the content route does not serve.

Content is served as the bytes with three headers, and the third is a
security control rather than a convenience.

```text
Content-Type: <media_type>
Content-Length: <size_bytes>
Content-Disposition: attachment; filename="report.csv"
```

**`Content-Disposition` is always `attachment`, never `inline`, for
every media type.** An artifact is bytes an agent produced, frequently
from a tool that processed untrusted input. Serving one inline from the
API's origin means an artifact whose media type is `text/html`
executes as script in the API's origin with the user's session — which
is stored cross-site scripting with extra steps. The filename is
sanitized and quoted, and a name containing a quote, a newline, or a
path separator is rejected at creation rather than escaped at read.

`ETag` is the `sha256`, which makes conditional requests free: the hash
is already stored and an artifact is immutable once written. A
`If-None-Match` that matches returns `304`.

Range requests are not supported in 0.1. A `Range` header is ignored
and the full body is returned with `200`, which is the behaviour the
HTTP specification permits for a server that does not implement ranges.

## Browser profiles, authentication, and grants

Milestone 10 adds the fourteen scoped browser routes enumerated in the scope
table, bringing the public route surface at that milestone to thirty-one without
changing the completed fourteen-route Milestone 5 baseline. The canonical request,
response, tenancy, secret-exclusion, lifecycle, and idempotency contracts are in
[browser-automation.md](browser-automation.md#profile-api-contract). Public
views never include provider references, key versions, lease references,
launch capabilities after ceremony creation, cookies, storage state, or
provider diagnostics. Cross-principal identifiers remain `404`, and every
mutation uses the ordinary HTTP idempotency boundary. Ceremony begin takes an
optional `mode`, `remote` by default or `device` (ADR-0128), and its `201`
response is `Cache-Control: private, no-store`. A device ceremony's launch URL
is its handoff address on the isolated service, and the session it carries
never passes through this API. Device mode adds no route.

The profile routes create and authenticate the secret-bearing provider state;
the optional `browser_profile_id` on `POST /v1/sessions` selects only its
secret-free opaque identifier for that conversation. The existing
`session.write` route scope remains the boundary declaration, while the
application additionally requires `browser.profile.read` when that optional
field is present.

## Health

```http
GET /health/live
GET /health/ready
```

Both are unauthenticated, and their bodies are designed so that being
unauthenticated is safe: neither reveals a version, a hostname, a
dependency address, a queue depth, or a count of anything.

`GET /health/live` returns `200` with `{"status": "ok"}` if the process
is running. It checks nothing else. A liveness probe that checks a
dependency restarts a healthy process when a dependency blinks, which
converts a partial outage into a full one.

`GET /health/ready` returns `200` with `{"status": "ready"}` or `503`
with `{"status": "not_ready"}`. It verifies two things: a database
round-trip on a pooled connection, and that configuration validation
passed at startup. Section 16's rule that it must not call a model
provider on every probe is unchanged and is the reason readiness does
not verify provider reachability at all — a probe that costs a provider
call is a probe that costs money proportional to its frequency, and a
readiness signal that flaps with a third party's availability takes the
service out of rotation for something the service cannot fix.

Neither endpoint returns a reason for failure. A readiness probe is
read by a load balancer, and the operator's diagnostic path is the
structured log, which carries the reason with full detail and is not
public.

## Pagination

The Milestone 5 baseline has one paginated route, `GET /v1/approvals`.
ADR-0050 applies the same rule to the later `GET /v1/sessions` route.
The rule is written here rather than in
[policy-and-approvals.md](policy-and-approvals.md) because both list routes
share it.

```json
{
  "items": [],
  "next_cursor": "eyJrIjoiMjAyNi0wMS0wMVQwMDowMDowMFoiLCJpIjoi..."
}
```

Four rules.

1. **The cursor is keyset, never offset.** It encodes the last item's
   `(sort_key, id)` pair. An offset paginator over a table that is
   still being written skips rows and repeats rows, and an approvals
   list is exactly such a table.
2. **The cursor is opaque.** base64url over compact JSON, and a client
   that decodes it is relying on something that will change. It is not
   signed, because it carries no authorization — the tenant check is
   applied to the query it seeds, so a forged cursor can only reach
   rows the principal could already reach.
3. **`limit` defaults to 50 and caps at 200.** A larger value is
   clamped rather than rejected, because a client asking for more than
   the server will give is not making an error, it is making a request
   the server can partially honour.
4. **`next_cursor` is null on the last page.** A client stops when it
   is null, not when `items` is empty, because the final page can be
   both full and last.

Approvals use `created_at DESC, id DESC`; sessions use
`updated_at DESC, id DESC`. In both, `id` is the tiebreaker that makes the key
total. A cursor from a different sort or a different filter is not detected and
produces a wrong-looking page, which is acceptable because the client that
constructs one is the client that took the cursor apart.

## Limits

Two limits have shapes here and mechanisms later, which is a deliberate
split: fixing the response shape now means a client written against 0.1
already handles the day the mechanism arrives, and inventing the
mechanism now would be inventing it without the operational data that
should set its numbers.

**Request bodies are bounded at 1 MiB.** A larger body is
`payload_too_large` with status 413, checked from `Content-Length`
before the body is read and enforced again while reading it, because a
chunked request has no `Content-Length` to check. The bound is on the
request, not on message content, and it is generous for a JSON body of
text blocks — an artifact is not uploaded through this API in 0.1.
ADR-0120's attachment upload is the one exception: its route alone accepts
32 MiB, is exempt from the pre-read buffer, and keeps the same `413` shape.

**Rate limiting is declared and not implemented.** `rate_limited` with
status 429 is in the code table, and no handler returns it in 0.1.
Section 22 names per-tenant rate limits as a baseline security item,
which is where the mechanism belongs. What is fixed now is the response
shape a client must handle:

```text
HTTP/1.1 429 Too Many Requests
Retry-After: 30
```

with the standard error envelope as the body. A client that implements
`Retry-After` handling against 0.1 will find nothing to handle and will
be correct when something does.

The stream has no explicit connection limit in 0.1. Concurrency is
bounded by the connection pool and by the per-stream buffer that
produces `stream.overflow`, and a real limit needs a real number that
0.1 has no basis for choosing.

## The four application services

[bootstrap-and-composition.md](bootstrap-and-composition.md) declares
`ApplicationServices` with four fields and no method on any of them.
Section 17 says the CLI calls the same application service the API
calls, which makes these signatures a shared contract rather than an
API implementation detail, and that is why they are written here: this
is the document where every one of them is exercised.

```python
class SessionService(Protocol):
    async def create(
        self, principal: Principal, agent_id: str,
        metadata: dict[str, Any],
    ) -> SessionView: ...

    async def get(
        self, principal: Principal, session_id: UUID,
    ) -> SessionView: ...

    async def list(
        self, principal: Principal, limit: int,
        cursor: str | None,
    ) -> Page[SessionView]: ...

    async def messages(
        self, principal: Principal, session_id: UUID,
        limit: int, cursor: str | None,
    ) -> Page[SessionMessageView]: ...

    async def delete(
        self, principal: Principal, session_id: UUID,
    ) -> None: ...

    async def close(
        self, principal: Principal, session_id: UUID,
    ) -> SessionView: ...
```

```python
class RunService(Protocol):
    async def submit(
        self, principal: Principal, session_id: UUID,
        content: list[ContentBlock],
        idempotency_key: str | None,
        trace_id: str | None,
    ) -> SubmitResult: ...

    async def get(
        self, principal: Principal, run_id: UUID,
    ) -> RunView: ...

    async def cancel(
        self, principal: Principal, run_id: UUID,
    ) -> CancelResult: ...

    async def deliver_input(
        self, principal: Principal, run_id: UUID,
        content: list[ContentBlock],
        question_id: UUID | None,
    ) -> SubmitResult: ...

    async def stream(
        self, principal: Principal, run_id: UUID,
        after_sequence: int | None,
    ) -> AsyncIterator[StreamFrame]: ...
```

```python
class ApprovalService(Protocol):
    async def list(
        self, principal: Principal, filters: ApprovalFilters,
        limit: int, cursor: str | None,
    ) -> Page[ApprovalView]: ...

    async def get(
        self, principal: Principal, approval_id: UUID,
    ) -> ApprovalView: ...

    async def resolve(
        self, principal: Principal, approval_id: UUID,
        decision: ApprovalDecision, reason: str | None,
    ) -> ApprovalView: ...
```

```python
class ArtifactService(Protocol):
    async def get(
        self, principal: Principal, artifact_id: UUID,
    ) -> ArtifactView: ...

    async def open_content(
        self, principal: Principal, artifact_id: UUID,
    ) -> ArtifactContent: ...
```

ADR-0120 adds `upload(principal, session_id, *, content, filename,
declared_media_type, idempotency_key)`, returning the view and whether it was
a replay.

Five properties hold across all of them, and each one is a rule an
implementer would otherwise decide per method.

1. **`Principal` is the first argument of every method.** Not a context
   variable, not a thread local, not ambient. Authorization is
   therefore visible in the signature, and a method that forgets it
   cannot be called.
2. **The return types are views, not rows.** `SessionView`, `RunView`,
   `ApprovalView`, and `ArtifactView` are the shapes this document
   specifies, and the exclusions above — `storage_uri`, `lease_owner`,
   `next_event_sequence`, `error_class` — are enforced by the view
   existing rather than by each caller remembering.
3. **Services raise the taxonomy's exceptions and never HTTP.** The API
   layer maps an exception to a status through the one table above,
   and the CLI maps the same exception to an exit code. A service that
   raised an HTTP error would make the CLI import a web framework.
4. **No service method takes a `tenant_id`.** It is on the
   `Principal`, and a second source for it is a second thing that can
   disagree.
5. **`stream` returns frames, not events.** A `StreamFrame` is either
   persisted-with-a-sequence or transient-without-one, which is what
   makes the "no `id` on transient frames" rule a type property rather
   than a convention the SSE writer has to remember.

`open_content` returns a handle rather than bytes so that a large
artifact streams from object storage without being buffered in the API
process.

## Milestones

The fourteen-route baseline in this document is Milestone 5 work, which is what
Section 21 already says. The two ADR-0050 routes and ADR-0053 transcript route
are separately authorized post-Milestone 9 work and do not change a completed
milestone's acceptance criteria or gate count. The table exists because several
things this document specifies are not routes or do not land with the baseline.

```text
# capability                                milestone
Principal, scope set, exact-match check     M5
AUTH_MODE dev and token, startup refusal    M5
error envelope, code table, status map      M5
request identifiers and trace propagation   M5
sessions create, read, close                M5
sessions list and delete                    post-M9 explicit assignment
session durable message transcript          post-M9 explicit assignment
submit, HTTP idempotency, routing table     M5
run read, RunView                           M5
cancel endpoint, cancel_requested_at        M5
input delivery, question_id idempotency     M5
SSE framing, replay, gapless handoff        M5
approvals list, read, resolve               M5
artifacts metadata and content              M5
health live and ready                       M5
keyset pagination                           M5
request size limit and 413                  M5
the four application services               M5
idempotency_keys table and its DDL          M2
rate limiting and 429                       deferred
```

The `idempotency_keys` table is Milestone 2 because
[event-log-and-persistence.md](event-log-and-persistence.md) already
schedules it there with the rest of the schema. Nothing reads it until
Milestone 5. This is the same shape as the tool idempotency port —
port and semantics early, index late — and it is stated here so that
an implementer does not move the DDL forward or the endpoint back.

## Contradictions resolved

```text
# conflict                          resolution
1  session status case              uppercase; §16 sample illustrative
2  "idempotency key" names two      two mechanisms, two scopes
3  cancel unspecified end to end    §16 endpoint writes the column
4  second message in a session      409, except WAITING_FOR_USER -> 202
5  cancel status code               200 when no lease, 202 when RUNNING
6  SSE ids non-contiguous per run   correct; ids are per session
7  one error code, no vocabulary    the taxonomy, snake-cased
8  no route reads a session         GET /v1/sessions/{id} added
9  five vs six observation points   already reconciled by the loop spec
10 approval routes at M4 or M5      M5; the service and CLI are M4
11 added M5 route has no scope row  session.read; M5 surface is 14
12 two run column counts, neither   fifteen in §15, twenty-six live
13 current history routes           session.read/write; ADR-0053 makes surface 17
```

Row 3 is the one worth expanding, because the readiness review stated
it one clause too widely — as the whole cross-process cancel path
being unspecified rather than half of it. The worker half is
specified: [runtime-loop.md](runtime-loop.md) gives the poller, its
cadence, its query, and the six observation points. Only the API half
was missing, and it was one sentence — the endpoint writes
`runs.cancel_requested_at`. The review's verdict was right either way,
and [readiness.md](readiness.md) has since been narrowed to match.

Row 9 is listed because a reader who finds Section 16's five
observation points and the loop's six will look for a reconciliation,
and it exists: the loop's own text maps points 1 through 5 onto the
phases and identifies point 6 as Section 16's "during long-running
sandbox execution where possible". This document introduces nothing
there.

Row 10 is a milestone reading rather than a design conflict.
[policy-and-approvals.md](policy-and-approvals.md) added
`GET /v1/approvals` and `GET /v1/approvals/{id}` so that
`agent approval list` had something to call, and made them step 11 of
its Milestone 4 build order. What `agent approval list` calls is the
application service, not the route — that document says so in the same
paragraph, and decision 3 above is why: a service that raised an HTTP
error would make the CLI import a web framework. So the dependency is
Milestone 4 and the route is not. Section 21 agrees: "Approval API and
CLI" is a Milestone 4 implement item, and Milestone 5's implement list,
which is the entire HTTP surface down to the error envelope and the
health endpoints, names no approval work. The build order has been
narrowed to the service methods, and all three approval routes land
here at Milestone 5 with every other route.

## Hard gates

Failing one of these blocks the milestone. They are registered in the
gate registry with identifiers, like every other gate. All ten are new
and all ten are Milestone 5, which is the milestone that had one.

1. **Every returned code is in the vocabulary.** A test walks the
   registered routes, exercises each error path, and asserts every
   `error.code` appears in the code table. A code not in the table
   fails the build. **M5.**
2. **Every error maps to exactly one status.** The class-to-code-to-
   status table is a single mapping in code; a test asserts it is
   total over the error taxonomy and that no class appears twice.
   An unmapped class resolves to `internal_error` and 500, and the
   test asserts that fallback is reached only by classes deliberately
   absent from the table. **M5.**
3. **No handler reads a tenant from a request.** An AST walk over the
   API package asserts that no handler binds `tenant_id` from a path
   parameter, query parameter, header, or request body. The only
   source is the `Principal`. **M5.**
4. **Cross-tenant reads are not found.** For every tenant-scoped
   route, a request carrying a resource identifier belonging to
   another tenant returns 404. A 403 from any of them fails. **M5.**
5. **Health is the only unauthenticated surface.** A walk over the
   route table asserts every route except `/health/live` and
   `/health/ready` declares a required scope, and that the two health
   routes declare none. A new route with no scope declaration fails
   the build rather than shipping open. **M5.**
6. **Transient frames carry no id.** Every frame the SSE writer emits
   without a persisted sequence has no `id:` line. Asserted over a
   captured stream containing token deltas, heartbeats, and a
   `stream.overflow`. **M5.**
7. **Replay is gapless and duplicate-free.** A stream disconnected
   mid-run and reconnected with `Last-Event-ID` yields each persisted
   sequence for that run exactly once across both connections, with
   none missing. Run under concurrent writes to the same session so
   the sequence gaps are real. **M5.**
8. **Cancellation reaches a running worker.** A run cancelled through
   the endpoint while `RUNNING` in a separate process reaches
   `CANCELLED`, and it does so with the notification suppressed —
   proving the poller is sufficient and the notification is an
   optimization. **M5.**
9. **Submission is idempotent and a reused key is a conflict.** The
   same key with the same body returns the same `run_id` with 200 and
   creates exactly one run under concurrent submission; the same key
   with a different body returns 409. **M5.**
10. **Artifact content is never inline.** Every response from the
    content route carries `Content-Disposition: attachment`,
    including for `text/html` and `image/svg+xml`. **M5.**

## Tracked metrics

Not gates. Watched, and a regression is an argument rather than a
build failure.

- **Time to first frame** on a stream opened against a `RUNNING` run,
  which is the number a user experiences as responsiveness.
- **Replay depth on reconnect**, the count of persisted events written
  before live streaming resumes. A number that climbs means clients
  are disconnecting more often than they should.
- **Cancellation latency**, from the endpoint's write to the run
  reaching `CANCELLED`, reported separately with and without the
  notification so the optimization's value stays measurable.
- **`stream.overflow` rate.** A non-zero rate is not a bug; a rising
  one means the buffer is sized wrong or a client is pathological.
- **Idempotent-replay rate**, the share of submissions returning 200
  rather than 202. A rise usually means clients are timing out on a
  server that got slower.

## Decisions

1. **The wire error vocabulary is the existing taxonomy under one
   rule.** Section 16's single example, `tool_validation_error`, is
   `ToolValidationError` snake-cased. That is the whole convention, it
   was already chosen, and applying it mechanically produces a code
   list nobody had to invent.
2. **Four classes never cross the boundary.** `WorkerFenced` is not a
   run failure, `EmptyModelTurn` is retried internally, and two
   remaining internal classes have no client-actionable meaning. They
   are absent from the table deliberately rather than by oversight.
3. **A supplied `X-Request-Id` is echoed and trusted with nothing.**
   Correlation and deduplication are different problems and a client's
   retry logic must not silently become the server's dedup logic.
4. **Scopes are exact-match strings over a closed vocabulary.** No
   wildcard, no hierarchy, no implication. A hierarchy needs a grammar
   and a grammar can be subtly wrong in the direction of granting
   access.
5. **Cross-tenant is 404, never 403.** A 403 confirms existence, which
   turns every identifier into an oracle.
6. **`SessionStatus` is uppercase.** Section 16's lowercase sample is
   read as illustrative and Section 16 is not edited. Recorded as an
   open question.
7. **The HTTP idempotency key and the tool idempotency key are two
   mechanisms.** Different scope, different table, different
   milestone, one unfortunate name.
8. **A reused key with a different body is a 409.** `request_hash`
   exists to make a client bug loud instead of returning an unrelated
   run.
9. **A second message to a busy session is 409, except when the run is
   `WAITING_FOR_USER`, where it is routed and returns 202.** This is
   Section 27.3's deterministic routing rule, with "route" as the
   configured default.
10. **The cancel endpoint writes `cancel_requested_at` and returns
    202 for a `RUNNING` run, 200 otherwise.** The direct transitions
    are safe only because both `WAITING_*` states released the lease.
11. **Cancelling a terminal run is 200 and does nothing.** The intent
    is satisfied; an error for a satisfied intent makes correct retry
    logic harder to write.
12. **Transient SSE frames carry no `id`.** This is what keeps
    `Last-Event-ID` meaning "the last persisted event I hold", and a
    synthetic id would silently corrupt every subsequent reconnect.
13. **Replay subscribes before it reads.** Subscribe, read, drain the
    buffer discarding at or below the high-water mark, then go live.
    Any other order has a window.
14. **The stream survives suspension and closes on a terminal event.**
    A run resuming after an approval keeps its stream.
15. **Overflow closes the stream with a resumable marker.** The client
    reconnects against the durable log, which is the source of truth
    the stream was only ever a fast path to.
16. **Artifact content is always an attachment.** An inline artifact
    is stored cross-site scripting.
17. **Pagination is an opaque keyset cursor.** Offset pagination over
    a table still being written both skips and repeats.
18. **413 and 429 have shapes now and mechanisms later.** A client
    written against 0.1 handles the day the mechanism arrives.
19. **`Principal` is the first argument of every application service
    method.** Authorization visible in the signature is authorization
    that cannot be forgotten.
20. **The Milestone 5 baseline adds only
    `GET /v1/sessions/{id}`.** It is the one route a reconnecting client
    could not do without at that milestone, and it exposes no capability a
    client with its own records lacked.
21. **The completed Milestone 5 surface is fourteen routes.** Thirteen
    inherited and one added. ADR-0050 later adds two separately authorized
    routes; it does not rewrite this historical route census.
22. **`runs` is twenty-six columns and this returns thirteen.**
    Section 15 declares fifteen and four other documents add eleven.
    A body that withholds half a table should say which half, so that
    the next document to add a column knows it is adding a private
    one unless it says otherwise.
23. **The current history index is server-authoritative.** Clients may cache
    `GET /v1/sessions`, but they reconcile and prune from the complete server
    page set rather than treating local history as a second source of truth.
24. **Deletion is hard, idempotent, and asynchronous only at the external-byte
    boundary.** The database graph is gone before `204`; a content-free
    tombstone makes retries stable; queued artifact references let maintenance
    finish byte deletion without retaining conversation content.
25. **The durable transcript is a closed message projection.** Historical
    clients read only durable user and completed-assistant messages, never the
    open internal event vocabulary, and reconcile their sequences with replay.

## Open questions for review

1. Should `auth_token` become a list so a token can be rotated without
   restarting? One token means the only rotation procedure drops
   in-flight requests. It changes a declared `Settings` field, which
   is why it is asked rather than decided.
2. Is uppercase `SessionStatus` right, given Section 16's sample shows
   `"active"`? The alternative is lowercase session status beside
   uppercase run status on one wire, which a client library encodes as
   two enums and a comment. Editing Section 16's sample would settle
   it and this assignment does not edit Section 16.
3. Should a second message to a session with a `WAITING_FOR_USER` run
   route to that run by default, as decided, or reject with guidance?
   Section 27.3 permits either and requires one. Routing matches what
   a user answering a question expects; rejecting makes every client
   implement the rule the server already has the state to apply.
4. Should `GET /v1/runs` exist — a list of runs in a session? ADR-0053 shows
   that a complete conversation transcript does not need one: the session
   message projection restores conversational history while `active_run_id` and
   `last_run_id` remain sufficient for current execution state. A run browser
   would therefore need a separate use case.
5. Is fifteen seconds the right heartbeat interval? It is chosen to
   sit under common proxy idle timeouts and is otherwise arbitrary.
6. Should the event stream be available per session as well as per
   run? The ids are already per session, so a session-scoped stream
   route is nearly free, and no client in 0.1 wants it.
7. Should the API expose the policy rule that fired on an approval,
   behind an operator scope? The policy spec withholds it from clients
   for good reason, and an operator debugging a denial currently has
   only the structured log.
8. Is there an event retention policy? The corpus bounds checkpoints,
   memory, and artifacts, and never bounds `events`. Replay depends
   on the log being complete for a session's life, so any retention
   rule interacts directly with the reconnect guarantee this document
   makes.

## Milestone 26 email routes

The approved [email-experience.md](email-experience.md) defines the account,
thread, refresh, feedback, learning, draft, send-proposal and one-press send
(`/send`, `/send-undo`; ADR-0279) route families. The owner-composition
`POST /v1/email/threads/{id}/reply` route (ADR-0312) selects a retained
manual or Veetbot draft revision without admitting a run; it requires both
email scopes and current mailbox read authority.
Application scopes `email.read` and `email.write` intersect current mailbox MCP
authority; send-proposal returns ordinary run/approval references and existing
approval routes authorize dispatch; `/send` admits a governed task whose
`REQUIRE_APPROVAL` the owner's own press resolves once (ADR-0279). There is no
direct-send route or arbitrary write extension to the memory API. Every command requires validation,
authorization, failure, conflict and retry coverage under the existing error
vocabulary; ordinary run SSE remains the progress transport.

The families resolve to twenty-six routes, mounted only when
`AGENT_EMAIL_MODE_ENABLED` is set. Each declares one scope; the service
checks the further authority named above:

```text
GET    /v1/email/accounts                               email.read
GET    /v1/email/threads                                email.read
GET    /v1/email/threads/{thread_id}                    email.read
POST   /v1/email/threads/{thread_id}/images             email.read
POST   /v1/email/threads/{thread_id}/reply              email.write
POST   /v1/email/threads/{thread_id}/drafts             email.write
POST   /v1/email/threads/{thread_id}/archive            email.write
POST   /v1/email/threads/{thread_id}/attachments/save   email.write
POST   /v1/email/threads/{thread_id}/discussion         email.write
POST   /v1/email/threads/{thread_id}/dismiss            email.write
POST   /v1/email/threads/{thread_id}/exclude            email.write
GET    /v1/email/drafts/{draft_id}                      email.read
PUT    /v1/email/drafts/{draft_id}                      email.write
DELETE /v1/email/drafts/{draft_id}                      email.write
GET    /v1/email/drafts/{draft_id}/revisions            email.read
POST   /v1/email/drafts/{draft_id}/send-proposal        email.write
POST   /v1/email/drafts/{draft_id}/send                 email.write
POST   /v1/email/drafts/{draft_id}/send-undo            email.write
POST   /v1/email/drafts/{draft_id}/style-example        email.write
POST   /v1/email/feedback                               email.write
DELETE /v1/email/feedback/{feedback_id}                 email.write
POST   /v1/email/refresh                                email.write
GET    /v1/email/operations/{operation_id}              email.read
GET    /v1/email/learning                               email.read
PUT    /v1/email/learning                               email.write
POST   /v1/email/learning/reset                         email.write
```

The thread list takes `view`, `account_id`, `text`, `cursor` and `limit` (1 to
100, default 5). The thread read returns a weak `ETag` and answers a matching
`If-None-Match` with `304`. `DELETE /v1/email/drafts/{draft_id}` takes
`expected_revision` as a required query parameter. Archive, Send and Save carry
`idempotency_key` in the body; on Archive and Send an `Idempotency-Key` header
that differs from it is `400`. Feedback, draft edit, refresh, reply selection,
draft creation and send-proposal read the optional header, at most 200
characters. `PUT /v1/email/learning` takes `{paused}` and
`POST /v1/email/learning/reset` takes `{scope}`, one of `preferences`, `style`
or `all`. Request bodies are closed: an unknown member is `malformed_request`.

ADR-0317 adds `attachments` to draft reads, defaulting to an empty list for
retained older drafts. Each entry carries `artifact_id`, `account_id`,
`source_thread_id`, `message_id`, `attachment_index`, `filename`, `media_type`,
`size_bytes` and `sha256`. Draft edits accept optional `attachment_ids`, a unique
subset of that revision's existing files; they cannot introduce arbitrary files.
Omitting the field preserves the files for older clients. An edit creates a new
revision and invalidates pending send consent. The existing artifact metadata and
content routes provide preview/download, additionally requiring the source
mailbox's current read authority for draft-owned files. Thread point reads expose
`preparation_stage` while that thread's requested draft is being prepared, and
`preparation_issue` for a content-free failure beside the preserved draft. A
successful replacement or a new source revision clears that issue.
The existing send routes bind the complete manifest through the draft revision.
One-press Send additionally accepts `reviewed_attachment_ids` (at most ten UUIDs):
its ordered list must match the displayed revision's files. Omission is accepted
only for text-only drafts, so an older client cannot consent to hidden files.
A mismatch returns conflict before task admission; clients supply no bytes or
paths to Send. The server still derives every file property from the revision.

`POST /v1/email/drafts/{id}/style-example` explicitly endorses the current
revision as a bounded shared style example. It requires `email.write`, current
mailbox authority and `expected_revision`; it returns the shared learning state,
does not send or edit the draft, and does not unpause learning.


## Milestone 27 call routes

All owner call routes are absent unless calling is enabled and require the
configured owner tenant/principal, exact scopes and `Cache-Control: private,
no-store`. Public callers have no access to this API.

| Method and route | Scope | Response |
| --- | --- | --- |
| `GET /v1/calls` | `call.read` | Local retained summaries; `limit` 1–25, default 10; UUID cursor in stable ID order |
| `GET /v1/calls/{call_id}` | `call.read` | Attributed result and transcript, completeness flags, or erasure tombstone |
| `POST /v1/calls/{call_id}/stop` | `call.cancel` | Owner-bound provider termination attempt, `confirmed` or `uncertain` |
| `DELETE /v1/calls/{call_id}` | `call.delete` | Local erasure; `provider_deleted: false`; active call or run returns conflict |

Malformed IDs or limits use the existing 400 validation envelope. Unknown and
foreign calls return 404. There is no direct outbound-dispatch HTTP route:
ordinary tool proposals and approvals bind the call brief. The separate signed
`POST /webhooks/bland` listener returns 202 for accepted/deduplicated receipts,
401 for invalid authentication or payload, 413 for an oversized body, 408 for a
body timeout and 429 with `Retry-After: 60` for a full queue. It stores only a
provider call ID before private reconciliation. See [bland-calling.md](bland-calling.md).


## Milestone 28 People routes

[people-and-relationships.md](people-and-relationships.md#http-routes) owns the
twenty People routes and their closed request/response contracts. ADR-0125
added the two merge-suggestion routes. `AGENT_PEOPLE_ENABLED` defaults on; they
are absent only when it is set to `0`. Reads require `people.read`; writes
require `people.write`, a bounded `Idempotency-Key`, and the documented exact
revision or preview. Source reads additionally require `session.read` or
`email.read`. All responses carry `Cache-Control: private, no-store`.

The public directory binds relationship/state/pin filters, sort, ceiling, time,
and both People and belief watermarks into its cursor. `state` may repeat and
binds as a sorted set; `review=true` selects Needs review (ADR-0121). An
unknown state is a `400` request validation error. Import discovery uses
its own owner-bound cursor and restores an existing job without widening its
source scope. Static import and operation routes precede dynamic person IDs.
The `/v1/memories` table is unchanged by People: its four reads and the two
ADR-0117 writes.

## Milestone 29 thread folder routes

[thread-folders.md](thread-folders.md#the-routes) owns the nine folder routes
and their request and response contracts: folder create, list, read, rename
and delete under `/v1/folders`, proposal list, accept and decline under
`/v1/folders/proposals`, and `PUT /v1/sessions/{session_id}/folder`. They are
absent unless `AGENT_THREAD_FOLDERS_API_ENABLED=1` and require the existing
`session.read` or `session.write` scope; no new scope enters the vocabulary.
`SessionView` gains an additive nullable `folder_id` on every route that
returns it. All folder responses carry `Cache-Control: private, no-store`,
and a foreign or unknown folder, proposal or session is an indistinguishable
404.

## Milestone 31 email unsubscribe routes

[email-unsubscribe.md](email-unsubscribe.md#the-routes) owns six routes and
their request and response contracts: `GET /v1/email/subscriptions`,
`POST /v1/email/subscriptions/unsubscribe`,
`POST /v1/email/subscriptions/{id}/spam`,
`POST /v1/email/subscriptions/{id}/keep`, and, under ADR-0165,
`POST /v1/email/threads/{id}/spam` and `POST /v1/email/threads/{id}/spam-flag`.
They are absent unless `AGENT_EMAIL_UNSUBSCRIBE_ENABLED=1` and require the
existing `email.read` or `email.write` scope, with the run, session,
approval-resolution and exact account MCP scopes on the three commands that
admit a task; no new scope enters the vocabulary. Operation status reuses
`GET /v1/email/operations/{operation_id}`. The account projection gains
additive `unsubscribe_supported` and `spam_supported` fields; the thread
projection gains an additive nullable `subscription` block and additive
`suspected_spam`, `spam_cleared`, and `in_spam` fields, and its
`archive_operation` an additive `target_spam`. Every response carries
`Cache-Control: private, no-store`, never includes an unsubscribe address, and
answers a foreign or unknown subscription or thread with an indistinguishable
404.

## ADR-0119 model settings routes

ADR-0119 adds two routes and one scope pair, `settings.read` and
`settings.write`, mounted in every composition:

```text
GET  /v1/settings/models   settings.read
PUT  /v1/settings/models   settings.write
```

Both return the same view: `version` (0 before the first save), the `chat`
and `memory` choices in effect, each a `model_policy` and a nullable
`reasoning_effort`, and the choices on offer. Each `chat_options` entry names
a policy, its display name, provider and model, the efforts it accepts, and
the `default_reasoning_effort` a client selects when the owner picks that
model. Each `memory_options` entry is one evaluated tuple, so one model may
appear once per evaluated effort. A null effort sends none and keeps the
provider default.

The `PUT` body is `expected_version`, `chat`, and `memory`, with no other
field. A choice not on offer is `malformed_request`, a stale version is
`conflict`, and saving the stored values again returns them without a new
version, so a retried save is safe. A saved chat model applies to app chats
created afterward; the chat effort applies to later agent runs except typed
email tasks, which retain provider-default effort. The memory choice applies
to the next formation. Responses carry
`Cache-Control: private, no-store`, and each save appends a content-free
`settings.models.updated` process event.

## ADR-0120 chat attachment upload

One route, mounted only when `AGENT_ATTACHMENT_UPLOADS_ENABLED=1`, under the
existing `artifact.write`; no new scope enters the vocabulary.

```text
POST   /v1/sessions/{session_id}/artifacts           artifact.write
```

The body is the file itself, at most 32 MiB, with its media type as
`Content-Type`, its percent-encoded UTF-8 name as `X-Filename`, and a required
`Idempotency-Key` of at most 255 characters. A name that is empty, longer than
255 bytes, or contains a quote, a path separator, or a control character is
`malformed_request`, as the artifact rules above require at creation.
Authentication and the size check run before the body is read. An unknown or
foreign session is `404`, and a closed one is `409` as a message to it would be. A new
upload is `201` with the `ArtifactView` (`run_id` null, `metadata.attachment`
holding the detected kind, and for a PDF the page count); a replay of the same
key and bytes is `200` with the same view; the same key with a different body
is `409` with `idempotency_key_reused`. Responses carry
`Cache-Control: private, no-store`. The receipt that makes replay exact is a
content-free session event, `artifact.uploaded`, keyed by the idempotency key.
An unclaimed upload expires after 24 hours; sending it in a message claims it
for that run and keeps it for the life of the conversation, as step 5 of the
submit handler describes.

### Task approval website settings (ADR-0141)

When `BROWSER_TASK_GRANTS_ENABLED` is enabled, `GET /v1/browser-task-scopes`
under `browser.grant.read` returns `{ "revision": 0, "scopes": [] }` for an
unconfigured principal. `PUT /v1/browser-task-scopes` under
`browser.grant.write` requires both fields and returns the saved revision
and canonical list. Each scope contains only `origin` and `path_prefix`.
No tenant or principal field is accepted; the authenticated owner selects
the record. No model tool exposes these operations.

The maximum is sixteen unique exact public HTTPS origins with one safe path
segment each. Unknown fields, malformed scopes and absent fields receive
`400 malformed_request`. Stale edits receive `409 conflict` and leave the
list unchanged. An identical immediate replay returns the already-saved
revision; an unchanged list does not advance its revision. Disabled routes
return 404. The server stores even an empty list, and removing scopes ends
their unended task grants in the same transaction. See
[browser-automation.md](browser-automation.md) for the retained task limits.

### Owner-added MCP servers (ADR-0255)

Mounted only with `AGENT_MCP_SERVERS_ENABLED=1`, under the existing
`settings.read` and `settings.write`; no scope enters the vocabulary and no
model tool exposes these operations. The mechanism is in
[tool-system.md](tool-system.md).

```text
GET    /v1/mcp-servers                       settings.read
POST   /v1/mcp-servers                       settings.write
PATCH  /v1/mcp-servers/{server_id}           settings.write
DELETE /v1/mcp-servers/{server_id}           settings.write
POST   /v1/mcp-servers/{server_id}/sign-in   settings.write
DELETE /v1/mcp-servers/{server_id}/sign-in   settings.write
GET    /v1/mcp-oauth/callback                no bearer; the state is the authority
```

A server view has `server_id`, `url` (null for an operator row),
`managed_by` (`owner` or `operator`), `access` (`read_only`, `changes` or `direct_messages`),
`authentication` (`none`, `sign_in` or `operator`), `status` (`ready` or
`sign_in_required`), `sign_in_host` and `signed_in_at`. The list is
`{"servers": [...]}`, every enabled row included.

`POST /v1/mcp-servers` takes exactly `server_id`, `url` and `access` (default
`changes`). The name matches `^[a-z][a-z0-9_]{0,31}$`; the URL is public HTTPS on
port 443 without credentials or a fragment; either failing is
`400 malformed_request` before any network request. A name beginning `gmail_`,
`bland_` or `svp_`, an operator row's name, a taken name with a different URL or
access, and a seventeenth server are `409 conflict`. The server is probed next:
unreachable, or answering with untrusted metadata, is
`502 mcp_server_unavailable`; a sign-in the platform cannot perform is
`422 mcp_sign_in_unsupported`. A new server is `201`; an identical replay is `200`
with the stored view and does not probe again. `PATCH` takes exactly `access`.
`DELETE` is `204` whether or not the server existed, so a retry is safe. Every
write to an operator row is `409`, and an unknown server is `404` for `PATCH` and
the sign-in routes.

`POST .../sign-in` returns `authorization_url`, `callback_scheme` (`veetbot`) and
`expires_at`, ten minutes ahead; a server that needs no sign-in is `409`. One
operator row is the exception to the rule above: with `AGENT_SVP_ENABLED` the
`svp_read` row reports `authentication: sign_in`, and this route and the
callback renew its sign-in (ADR-0384). The route takes an optional body with
exactly `data_use_confirmed` (a boolean, default false); any other member or
type is `400 malformed_request`. For that row the value must be true or the
answer is `409 conflict`, and nothing is sent to the service. An owner-added
server ignores it. Its other writes stay `409`, and its
`status` is `sign_in_required` once its recorded sign-in has ended, or once
the service has refused its grant and no renewal has been recorded since.
`DELETE .../sign-in` is `204`, forgets the tokens, and withdraws a sign-in in
progress, so a callback still exchanging its code stores nothing. The callback answers
`303` to `veetbot://mcp-sign-in?server_id=…&outcome=signed_in|failed|expired|superseded`,
or to `veetbot://mcp-sign-in?outcome=expired` for an unknown state, with a
fixed HTML body; it reflects nothing from the request. `superseded` is a
bridge renewal that installed its grant after a later renewal had already
replaced it (ADR-0384): the sign-in worked and is not the one in use. Every response carries
`Cache-Control: private, no-store`. Each add, access change, removal, sign-in
and sign-out, and each bridge renewal whose exchange begins, appends a
content-free `settings.mcp_servers.*` process event
naming the server.


## Owner-reviewed dreaming web surface (ADR-0174)

When `AGENT_MEMORY_DREAMING_REVIEW_ENABLED`, `AGENT_MEMORY_API_ENABLED` and
`AGENT_MEMORY_RECONSOLIDATION_API_ENABLED` are enabled, `/dreaming` serves a
content-free public HTML shell and its two same-origin CSS/JavaScript assets.
All memory content requires the existing owner bearer token: the page retains
it only in tab memory, never cookies or browser storage. Remote use requires
HTTPS. The shell uses a restrictive CSP and renders untrusted prose as text.

`GET /v1/dreaming` requires `memory.read` and returns the durable schedule and
latest fifty content-free run outcomes. `POST /v1/dreaming/schedule` requires
`memory.write` and a strict `{paused, expected_revision}` body. Repeating the
same change at the immediately previous revision is safe. Daily runs occur
at most once per 24 hours through maintenance, with no missed-day catch-up.

`POST /v1/dreaming/{operation_id}/decision?ceiling=...` requires both memory
scopes, a bounded `Idempotency-Key`, and a strict body containing
`expected_revision` and `decision` (`approved` or `rejected`). It revalidates
sources and binds the exact stored revision under the owner/People transaction.
It accepts no replacement text. Same-decision retries replay safely; competing
or stale decisions return 409. Foreign IDs return 404. Responses use
`Cache-Control: private, no-store`. The existing operation list/get and merge
undo routes provide inspection, pagination and reversal. Disabling the review
flag removes the new routes and reviewed recall; the existing inspection and
undo API remains independently configurable.

`GET /v1/dreaming/{operation_id}/sources/{belief_id}/conversation?ceiling=...`
declares `session.read` and also requires `memory.read`. For a supporting memory
the operation currently shows, it returns `{session, source_event_ids, messages}`:
the owned session's view, the cited event sequences, and the ordinary message
page under `limit` (1 to 100, default 50) and `cursor`. An omitted, hidden or
erased source, or one with no session, is `404`; a bad cursor is
`malformed_request`. The mechanism is in
[memory-reconsolidation.md](memory-reconsolidation.md).

### Dreaming review cookie extension (ADR-0186)

The owner-requested persistent review page may exchange bearer authentication at
`POST /v1/dreaming/session` for a thirty-day Secure/HttpOnly/SameSite=Strict cookie.
`DELETE /v1/dreaming/session` clears it. Both require `memory.read`. The purpose-bound
cookie authenticates only the dreaming and reconsolidation review routes listed in
ADR-0186, with the configured principal's memory scopes and exact same-origin write
checks. No cookie authenticates general API access or renews its own lifetime.
The original bearer flow and development loopback restrictions remain unchanged.

## Owner recall question page (ADR-0339)

When `AGENT_RECALL_QUESTIONS_ENABLED` is set, `/recall-questions` serves a
content-free public HTML shell and its two same-origin CSS and JavaScript
assets under the same restrictive CSP as the dreaming shell. All question
content requires the owner bearer token, which the page holds in tab memory
only: never a cookie or browser storage, so a reload asks for it again. The
dreaming review cookie does not authenticate these routes. Owner text is
rendered as text. With the flag unset none of these routes exists.

`GET /v1/recall-questions` requires `memory.read` and returns every question,
optionally filtered by `split` (`development`, `holdout`) and `status`
(`active`, `retired`), each with its revision, its latest recorded run result
and whether that run passed. A result is shown only for the content it tested:
an edit that changes what a question measures clears it. `GET /v1/recall-questions/{id}/history` requires
`memory.read` and returns every state the question has held, oldest first.

`POST /v1/recall-questions` requires `memory.write` and a strict
`{key, split, content}` body, and returns 201. `PUT /v1/recall-questions/{id}`
requires `memory.write` and `{expected_revision, content}`.
`POST /v1/recall-questions/{id}/status` requires `memory.write` and
`{expected_revision, status}`. No body accepts a new half for an existing
question: an unknown field is `malformed_request`, and creating a key that
exists with different content or in the other half is `conflict`. A write
against a changed question is `conflict`; repeating a write that already took
effect returns the stored question. Another owner's identifier is `not_found`.
Responses use `Cache-Control: private, no-store`.

## Failure support references (ADR-0205)

A run failure view has an optional `diagnostic_id` UUID, projected from the
platform's durable failure record. Missing or malformed historical references
project as null; stack locations and other internal details remain private. The
native client accepts this field on a snapshot and its nested `details` form on
a durable `run.failed` event, and shows the reference beside the failure. The
additive `dependency_unavailable` reason carries fixed recovery guidance for an
email draft whose source could not be refreshed; it never implies the draft was
sent or that an external write may be replayed.

## Milestone 35 Cockpit routes

[cockpit.md](cockpit.md#the-routes-and-the-stream) owns eleven routes under
`/v1/cockpit`, and their contracts. They are:

- the snapshot;
- a server-sent event stream;
- immutable assets by content hash;
- widget detail;
- owner writes for settings, layouts, revert, delete and restore;
- a device's failure report for a widget (ADR-0273);
- a refresh of every assistant feed (ADR-0254).

They are absent unless `AGENT_COCKPIT_ENABLED=1`. They require the new
`cockpit.read` or `cockpit.write` scope, which joins the closed vocabulary.

The stream follows the run stream's conventions: every check before the first
byte, a fifteen-second heartbeat, `Last-Event-ID` resume, and disabled proxy
buffering. It reads a durable per-tenant `cockpit_events` table, and its
NOTIFY payload carries only kind and sequence. It adds `stream.reset` for a
resume point past retention, and a bounded lifetime so a revoked token takes
effect on reconnect.

Every response except an asset carries `Cache-Control: private, no-store`. A
foreign or unknown widget, revision or feed is an indistinguishable 404.
Cockpit adds no error code. A write that does not fit its live widget is
`malformed_request`, and a build that reached no verdict is
`sandbox_execution_error`.

## Integration keys (ADR-0275)

When enabled, `GET /v1/integration-secrets` requires `settings.read` and returns
`{secrets: [...]}` with only caller-owned active metadata: `id`, `reference`,
`label`, `origin`, `auth_scheme`, `revision`, `created_at`, `updated_at`.
`PUT /v1/integration-secrets/{id}` requires `settings.write` and accepts immutable
`label`, `origin` and `auth_scheme` fields plus secret `value` and integer
`expected_revision` (0 creates); it returns the saved metadata. Identical
lost-response retries return that metadata without another mutation.
`DELETE /v1/integration-secrets/{id}` requires `settings.write`, an integer
`If-Match` revision and returns 204; owned tombstone retries also return 204.
Wrong-owner and unknown existing IDs are 404, malformed writes 400, missing
scopes 403, stale revisions/binding changes/tombstone recreation 409, bodies over
8 KiB 413, and a key that cannot be opened `503 integration_key_unavailable` with
empty details. All responses use private, no-store caching, including failures. Parse secret bodies manually under the
cap; never reflect body fields, values, unknown field names or parser details
in errors. There is no GET-by-ID, reveal or export route. See
[the owner and operator guide](../integration-keys.md).

### Email image rendering (ADR-0304)

`POST /v1/email/threads/{thread_id}/images` requires `email.read` and Email mode.
The closed JSON body contains `message_id` (1–256 characters) and integer `index`
(0–19). The URL is derived solely from that owner's retained message. The
response is a bounded `image/jpeg` with `Cache-Control: private, no-store`.
Malformed or unavailable references return 400, missing scope 403, an unowned
thread 404, and upstream network or decode failure `email_image_unavailable` (502). No automatic retry is
performed. Thread reads expose `reader_image_body`, never raw `reader_html`,
and fetch no external images. The native owner gesture is **Load images**.
