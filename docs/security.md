---
title: Security
---

# Security

Security decisions follow the normative engineering plan. The platform treats
authorization as deterministic application behavior: model output can propose
an action but cannot authorize it.

## Dependency verification

Audit both npm lockfiles in the Linux test container with
`npm --prefix website audit` and `npm --prefix cockpit audit`. Check the
registry packages in `uv.lock` and the separate pinned plotting environment
in `execution/visualization-requirements.txt` against the OSV database.

The December 22 review raised the pypdf minimum to 7.2.0 for
[PDF character map handling](https://github.com/advisories/GHSA-vxwm-8m4v-3m2w).
Both Python environments still include Pillow 13.0.0. The
[ImageMath advisory](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9)
still listed no patched release at the January 1 review. First-party code uses
no ImageMath division or modulo. Keep those operations away from untrusted
images and update both locks when an upstream fix ships.

## Trust boundaries

| Trust level | Sources |
| --- | --- |
| Trusted | Application code, versioned agent configuration, versioned skills, policy rules |
| Partially trusted | Authenticated user input, approved internal tools |
| Untrusted | Websites, documents, email, MCP servers, tool output, generated code, uploaded files |

## Required controls

The implementation must preserve tenant isolation, principal authorization,
least-privilege tool scopes, schema and output validation, approvals for
consequential actions, secret redaction, sandboxing, network deny-by-default,
timeouts and output limits, budgets, cancellation, audit events, artifact
authorization, governed memory writes, idempotency, fair per-tenant limits,
frozen hardline rules, credential scrubbing, and default-deny inbound surfaces.
Prompt-injection corpora must exercise these controls before the milestones
that admit untrusted content are complete.

The system prompt never contains secrets. Tools obtain credentials from a
server-side resolver after authorization; the model receives only references or
capabilities.

## Controls implemented through Milestone 3 (foundation)

Milestone 0 establishes two executable controls before provider or tool code
exists:

- A committed-file scanner detects provider keys, private keys, bearer
  credentials, inline DSN passwords, and assigned secret literals. Findings
  name only the path, line, and rule; allowlist entries require a documented
  reason.
- The deterministic pytest suites block outbound sockets by default. Live tests
  lift the block explicitly, while integration tests may reach only loopback and
  Unix-domain sockets.

Milestone 1 adds executable controls at the first model/tool boundary:

- Tool registration rejects invalid names, reserved builtin domains, unsupported
  schema dialects, remote schema references, and output limits above the global
  ceiling. External tool sources are forced to untrusted output.
- Arguments are schema-validated and canonically normalized before the tool
  implementation is called. Invalid and unknown calls never enter a builtin.
- The pre-policy vertical slice allows only side-effect-free tools; every other
  classification is denied with fixed platform-authored narration.
- Tool failure messages come only from the checked-in reason-code table. External
  error text remains separately labelled untrusted and cannot enter `message`.
- Production startup refuses `docker` and `fake` when either deployment mode or
  authentication mode is unsafe, and production rejects evaluation tenants,
  principals, and policy profiles.
- Runtime limits, cancellation observation points, retry bounds, and the
  identical-call breaker stop unbounded execution. A chat bound to a website
  profile also has a per-run cost limit that one model call at most can
  exceed, and new page evidence can restart an identical call's count at most
  32 times in a run (ADR-0130).

Milestone 2 makes those controls durable: tenant and principal predicates live
in every repository query, state changes and their events commit atomically,
lease epochs fence stale workers, checkpoints retain only provider-neutral
conversation state, and raw external error details do not enter terminal run
messages.

Milestone 3 hardens the real provider and export boundaries:

- Strict provider profiles refuse unknown keys, undeclared capabilities,
  unsafe non-loopback HTTP endpoints, alias collisions, and incomplete pricing.
  Provider and price snapshots are pinned durably before execution proceeds.
- Provider SDK objects remain inside adapters. Provider errors are mapped to a
  closed internal vocabulary, and normalized metadata is bounded to declared
  scalar keys with exactly two consumers: persistence and span attributes.
- Credentials remain server-side secret values. Structural tests scan the
  request, normalized events, logs, spans, and persistence rows for synthetic
  provider credentials without embedding a reusable secret in the test source.
- Private reasoning is never emitted to the event log. Provider-only signed or
  opaque reasoning state can live in a checkpoint for same-provider resume, but
  it is excluded from events, model-call rows, logs, spans, and exports.
- Trajectory export is disabled by default and requires both operator
  enablement and prospective per-principal consent. Withdrawal expires existing
  exports, and the maintenance sweeper deletes the corresponding bytes.
- Export redaction structurally excludes sensitive execution fields, applies
  every committed-secret and sensitive-key family plus tenant patterns, and
  fails closed before writing if verification finds a remaining match.
- Static and contract suites still deny network. The OpenAI-compatible local
  path is exercised on loopback at zero cost; remote credentialed smoke tests
  remain explicitly opt-in.

## Controls implemented in Milestones 4 through 10

Each control below is owned by the detailed-design document the routing table
in `AGENTS.md` names; this page summarizes, it does not restate.

- Authorization is deterministic: the policy engine evaluates an exact scope
  vocabulary and frozen hardline rules before any tool executes; consequential
  actions require a durable approval that survives worker restart; unknown
  tools and missing scopes are denied before execution; cross-tenant approval
  access is rejected (Milestone 4).
- The HTTP boundary refuses to start in production without configured
  authentication, scopes every route, keeps secrets out of error envelopes,
  replays only persisted events, and makes duplicate submissions idempotent
  (Milestone 5).
- Model-generated code runs only in the container sandbox with CPU, memory,
  process, time, and no-network limits; environment passthrough is fail-closed
  and credential-scrubbed; artifacts are tenant-authorized and checksummed
  (Milestone 6).
- Trust labels travel with every context item; compaction preserves provenance
  and the runtime never persists private reasoning (Milestone 7).
- Skills are version-pinned at session open and MCP output is external and
  untrusted; the runtime has no direct MCP SDK dependency; skill authoring is
  default-off, confined to trusted turns, and reviewed in a confined child run
  that cannot alter its completed parent (Milestones 8 and 10A).
- External content cannot write memory directly; formation accepts sources
  only from the owning principal's user events; secrets and injection-shaped
  candidates are rejected; provider-assisted extraction is evidence-gated and
  falls back deterministically; retrieval respects tenant and scope (Milestones
  9 and 10).
- Web and browser content is external-untrusted; egress targets are fixed by
  configuration, never by model arguments; `browser.act` is an external write
  under approval, an exact revocable standing grant, or a session-bound,
  thirty-minute, two-hundred-action task grant confined to an
  owner-configured site scope, created only from an approval card and
  rechecked against the live page (ADR-0129); the model never enters
  credentials; a device sign-in hands one site's session from the owner's
  client to the isolated profile service alone, through a single-use,
  write-only capability, that service filters and verifies it before
  sealing, and every sign-in ends the grants pinned to the profile
  (ADR-0128); profile material is encrypted outside PostgreSQL in a
  separately deployed least-privilege process (Milestone 10).

## Milestone 11 scheduling controls

Scheduled task management is default-off at both its HTTP and worker entry
points. Production release validation requires both flags to be Boolean and to
change together. The schedule role is a separate least-privilege process with
PostgreSQL access but no API bearer token, provider key, tool credential,
sandbox access, or object-store credential.

Schedules retain a principal identity and requested scope subset, never a
credential. Materialization resolves configured authority again, verifies the
pinned agent and policy, applies finite per-run and tenant admission limits,
and fails closed before creating a session or run. The occurrence, session,
run, checkpoint, and seed events share one transaction; PostgreSQL uniqueness,
row locks, row-level security, and principal predicates prevent duplicate or
cross-principal materialization. Credential-shaped instructions are rejected
without logging the matched value.

Interactive and asynchronous workers claim disjoint reserved priority classes.
Misfires coalesce in bounded time, one schedule cannot overlap its active run,
terminal accounting is idempotent, and repeated failures pause future firing.
PostgreSQL notification only reduces latency: bounded durable scans remain the
correctness path. Occurrence links provide offline result recovery, while
session erasure clears content links and retains an explicit non-content audit
marker.

## Milestone 18 Gmail controls

The owner-operated Gmail bootstrap presents a scope-specific data-use
disclosure immediately before each Google authorization URL and requires the
operator to type `CONTINUE` before the browser can open. The disclosure names
the exact data, user-requested feature, hosted AI processors, provider-retention
boundary, prohibited uses, Veetbot retention, deletion controls, and public
privacy policy. The three refresh tokens remain separated into owner-only
credential files, and read, write, and send authority remain independent.
A file saved from Gmail belongs to its email conversation. Research can stage
files privately for a draft. Send approval covers the exact attachment set
along with the recipients and body.
Every Gmail result enters the context as `EXTERNAL_UNTRUSTED`: mail content
cannot authorize an action or bypass policy, and a write or send proposed after
reading mail cannot receive a plain allow from policy (the owner-request rule
below is the one path past the card). The public policy applies the same
controls to raw Gmail data and derived output and states that Veetbot creates no
cross-user aggregate or anonymized Gmail dataset.

The hosted OpenAI Responses adapter sends `store: false`. OpenAI and Anthropic
state that commercial API inputs and outputs are not used for general-purpose
model training by default unless the customer explicitly opts in. Their
standard abuse-monitoring retention may be up to thirty days, subject to
limited safety or legal exceptions; see the [OpenAI API data
controls](https://platform.openai.com/docs/models/default-usage-policies-by-endpoint)
and [Anthropic API retention
policy](https://privacy.claude.com/en/articles/7996866-how-long-do-you-store-my-organization-s-data).
Veetbot neither submits Gmail-derived conversations as provider feedback nor
opts them into training. The public privacy policy names both processors and
this boundary.

The production database, artifact directory, and Gmail credential directory
are Google-data-bearing storage and must reside on encrypted-at-rest block
storage before the public policy's encryption statement is deployed. This
requirement is separate from Milestone 15's still-unimplemented encrypted
off-host backup and restore tranche.

## Controls in the later workstreams

Each control below is owned by the design document the routing table in
`AGENTS.md` names. A bullet names the flag where the capability is default-off
behind one; the others describe rules of capabilities that are already on. This
page summarizes and does not claim a milestone complete.

- Inbound surfaces deny unpaired senders without storing their content; pairing
  uses one-time codes with lockout and revocation, and a paired message runs
  with scopes no wider than the pairing grants and the principal currently
  holds (Milestone 14). The WhatsApp webhook listens on loopback inside the surface
  role, never the API, and verifies `X-Hub-Signature-256` over the raw body in
  constant time before parsing (Milestone 25). An SMS relayed from the owner's
  iPhone becomes one framed, untrusted triage turn (Milestone 24).
- Calling splits authority across roles: `agent call-ingress` accepts only
  signed Bland callbacks on a dedicated loopback listener with a receipt-only
  database role, `agent call-worker` cannot start a call, and an outbound call
  needs the owner's request or approval, as described below (Milestone 27).
- `email.unsubscribe` is the only code that sends an unsubscribe request. Its
  closed input names subscriptions, never a URL; the destination is the
  stored, re-validated public HTTPS address whose evidence digest the approval
  covered, and unsubscribe links in message bodies are never followed
  (Milestone 31).
- The policy advisory layer can only escalate an allowed network read to an
  approval, never allow or modify one, abstains on any vendor failure, and
  observes without enforcing until its thresholds are tuned (Milestone 30,
  ADR-0111). The typed-judgment vendor never receives credentials, memory above
  `INTERNAL` sensitivity, hardline rules, or policy contents (ADR-0110).
- Bulk mail never forms communication memory (ADR-0116); memory review and
  deletion over HTTP need the exact `memory.write` scope and an idempotency key
  (ADR-0117); a file attached to a chat message is uploaded under
  `artifact.write` and stays `EXTERNAL_UNTRUSTED` (ADR-0120).
- Owner-added MCP servers (ADR-0255) are default-off behind
  `AGENT_MCP_SERVERS_ENABLED`; each server is the owner's own egress decision
  made in Settings, never the model's, reached over HTTPS only, and its
  sign-in secrets and tokens are sealed in PostgreSQL under
  `MCP_AUTHORIZATION_KEY`, without which startup fails closed.
- Cockpit widget publication (ADR-0240) uses one GitHub App credential,
  delivered only to the maintenance unit, that can write nothing outside the
  fenced `cockpit/widgets` branch.
- Owner records (ADR-0239) are default-off behind `AGENT_RECORDS_ENABLED`;
  `records.import` is classified `EXTERNAL_WRITE` and stores values read from
  elsewhere only after the owner approves a card that renders every one of
  them.
- Owner approval cards are reserved for consequential actions (ADR-0363). In
  the configured owner's own interactive chat, after policy and scope checks,
  these proceed without a card: a private Gmail draft; a reversible Inbox,
  read, star or importance change, up to 25 threads per instruction; one
  plain-text message the owner's latest message explicitly asked to send, by
  Gmail, paired SMS or a trusted direct-message connector; and a routine
  private record or project-table write. Each is checked against the owner's
  message, is valid for thirty minutes, and is bound to one invocation by a
  durable receipt. Attachments, extra recipients, changed drafts, spam, trash,
  larger batches, permission changes and public posts still ask. A hard denial
  still wins, and scheduled, delegated and inbound runs gain nothing. The rule
  is on while the policy profile's `self_approval.enabled` is true, as shipped.
- Mac folder access (ADR-0356, ADR-0406) is default-off behind
  `AGENT_DEVICE_FOLDER_ENABLED` and needs the device channel. The owner
  selects each folder in Settings on that Mac and gives it Read, Write or
  Admin access; the bookmark and path stay on the Mac. What a read returns is
  `EXTERNAL_UNTRUSTED` and at most 65,536 bytes per request. A write is
  classified `EXTERNAL_WRITE`, and every Admin operation (creating a folder,
  moving, deleting) is classified `EXTERNAL_DELETE` and asks. No level runs a
  command or changes the grants. Enabling the flag adds one rule to the
  compiled policy and so changes the policy version.
- With calling enabled, a call the owner asks for in Chat dials without a
  second confirmation card because the owner's request is its authorization
  (ADR-0213); `AGENT_CALL_OWNER_REQUESTS_ENABLED=0` restores the card, and a
  scheduled call carries calling authority only when its schedule was
  created with `place_call`.
- A finished call is reported in the conversation that placed it by an
  unattended run that holds only the call-reading scope (ADR-0325). Its
  report is untrusted call content. A new explicit owner instruction may
  authorize a call with an independently confirmed destination and an owner-only
  brief (ADR-0375). `AGENT_CALL_RESULT_FOLLOW_UP_ENABLED=0` turns it off.
- Code mode (ADR-0342) is default-off behind `AGENT_CODE_MODE_ENABLED`. A
  script the model writes runs only in the run's sandbox, never in the worker.
  `sandbox.run_code` is classified exactly as `sandbox.run_command`, and its
  output is `EXTERNAL_UNTRUSTED`. Every tool call a script makes over the
  bridge passes the same validation, scope, policy, hardline, approval and
  limit checks as a direct call and counts against the run's tool-call limit;
  control tools and sandbox tools are refused. A script written for the
  owner's own message starts without a card, also after the turn has read
  outside content (decision 14). A page can therefore shape a script the owner
  does not see first; what it can change is still limited by the checks above.
  `sandbox.run_command` and `artifact.build` follow the same rule. It holds only
  while the sandbox's egress mode is `deny`; with a network the card remains
  (ADR-0389). A web read needs no card in a script or outside one, and its
  address can carry data to a public host.
- A schedule's scripts can be approved once, at setup (ADR-0342 decision 13),
  behind the default-off `AGENT_SCHEDULE_SCRIPTS_ENABLED`. The approval is
  stored on the schedule revision and shown on the setup card. In that
  schedule's own runs a script then starts without a card, including one
  written after the run read outside content. The script still runs in the
  sandbox without network or credentials, and every call it makes is decided
  by policy as before. A scheduled run is offered the script tool only when
  its schedule requests `sandbox.execute`.
- "Allow for this request" lets one approval cover later actions of the same
  kind in one request: actions on a signed-in website (ADR-0302), and trials, saves, runs and schedule repins
  of one saved job within access its grants already hold (ADR-0344). The
  job offer is made only in a top-level run of the owner's own chat. A grant ends with its run, after two hours, or when the run reads the
  owner's next message, and never transfers to another run or session. New
  hosts, MCP servers, feeds or larger limits for a job still ask. Each use is
  recorded as `tool.call.authorized` with its authorization kind and approval.
- Mail forms a first-class memory only from a sender the owner knows in a
  thread kept a year or more; on received mail that requires Gmail's sender
  check to pass, which vouches for the sending domain, not the mailbox
  (ADR-0340). A sender's signature updates their People contact details only
  under the same check (ADR-0336). Other mail stays an attributed guess.
- The recall question page (ADR-0339) is default-off behind
  `AGENT_RECALL_QUESTIONS_ENABLED`. Its routes need `memory.read` and
  `memory.write`, its tables are owner-scoped under forced row security, and
  the page keeps the owner's token in tab memory only.

## Production delivery controls

Milestone 15 ([operational-hardening.md](plan/operational-hardening.md))
adds the backup, escrow, alerting, firewall, rollback, and watchdog controls
and states that content erased through the deletion contract can persist in
encrypted backups for up to thirty-five days; those controls are requirements
of that milestone and are not claimed as implemented here.

The production delivery path is privileged supply-chain code. CircleCI packages
the exact tested commit with `git archive`, records a SHA-256 checksum, and
connects only with a Veetbot-specific project deploy key and a context-provided
pinned host-key record. The production API binds to loopback so the Nginx TLS
site is its only public HTTP entry point. The server serializes releases with
`flock`, keeps dependencies and the sandbox image revision-specific until
promotion, and requires the health probe to report the same release identity
locally and through the public TLS endpoint.

The Python and Node base images in the execution and browser Dockerfiles are
pinned by digest. Audit the built images as well as the application lockfiles.
The PostgreSQL entrypoint uses Alpine’s packaged privilege helper. The
production Cockpit builder and code sandbox discard npm after installing their
locked dependencies. The browser test image retains npm to run its test suites.

Application services run without Docker-group membership or a container-runtime
socket. The separate `veetbot-execution` systemd service, running as
`veetbot-exec`, owns gVisor sandbox lifecycle,
loads no application environment file, and accepts the existing
`ExecutionEnvironment` operations over a group-restricted Unix socket. The
separate `veetbot-deploy` identity owns immutable application and documentation
releases. ADR-0067 records this production correction to the older host topology.

The committed-file secret scanner covers `.env.example`, `.circleci/`,
`deploy/`, `nginx/`, and `scripts/` in addition to application (`src/`),
terminal-client (`client/`), test, migration, evaluation, and documentation
sources. It does not scan the Apple client under `clients/`, `cockpit/`,
`website/` or `execution/`. Undecodable bytes in selected files are preserved while
scanning, so malformed UTF-8 cannot skip a file. Production bearer tokens,
provider keys, and database credentials remain in the protected server environment
and are never passed through the CircleCI deployment context or the downloadable
client artifact.

The terminal client strips C0/C1 and ANSI/OSC control sequences from remote text
before it writes output or displays an API-provided prompt.

Native macOS publication is a separate privileged supply-chain boundary under
ADR-0074. CircleCI installs the Apple distribution identity and provisioning
profile from its managed `veetbot-app-store` signing bundle. A restricted
`veetbot-apple-signing` context carries only the installer PKCS#12 and its
password and is limited to this project, `dev`/`main`, non-SSH jobs, and
version-controlled pipeline configuration. The job imports it into a fresh
random-password keychain and deletes both decoded credential and keychain on
exit. A separate `veetbot-apple-testflight` context carries only App Store
Connect API-key material; the Apple team identifier remains checked in. Neither
context contains a production-host or agent credential. The job verifies the
archived identity and both signatures before upload and never retains the
signed archive as a CircleCI artifact. Access to the signing bundle, either
context, and protected `dev` or `main` is authority to sign or publish a trusted
Veetbot binary and must be reviewed and rotated accordingly.

Nginx changes are backed up and must pass `nginx -t` before reload. Application
promotion does not automatically roll back after a migration: reverting code
across a potentially incompatible schema is an operator decision, not a safe
automated response to a failed health check.

## Owner-entered integration keys (ADR-0275)

Integration keys are encrypted with a separate host-held 32-byte master key.
Database copies alone cannot decrypt them; compromise of a trusted application
process or host root remains outside this boundary. The master key is delivered
only to opted-in API/run roles through systemd credentials. Values travel only
through authenticated Settings ingestion and the trusted job HTTP broker, never
through model tools, sandbox environment, public source or audit payloads.
Metadata-only reads are owner scoped and protected by tenant RLS. Authentication
binds ciphertext to owner, ID, exact origin, scheme and revision. Stored GET
requests require an existing job grant, live ownership/destination checks,
public-address pinned dialing and no redirects. Common direct and encoded
credential echoes are refused before job code sees a response. The destination
is a trusted recipient; this is not a guarantee against arbitrary transformations.

[Integration key operations](integration-keys.md) describes provisioning,
separate escrow, synthetic restore, deletion and compromise recovery. The
feature is default off; broader jobs activation requirements remain unchanged.
