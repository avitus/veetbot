---
title: Architecture
---

# Architecture

The platform is an explicitly bounded modular monolith. The normative module
layout and dependency rules are defined by the
[engineering plan](plan/engineering-plan.md#4-repository-structure), expanded
by the [bootstrap specification](plan/bootstrap-and-composition.md), and
recorded by [ADR-0001](adr/0001-modular-monolith.md).

## Implemented through Milestone 3 (foundation)

Milestone 0 supplies the repository foundation, Milestone 1 adds the first
complete provider-neutral vertical slice, and Milestone 2 makes that slice
durable and separately executable. Milestone 3 adds real provider adapters,
pinned routing, exact accounting, and governed trajectory export:

- `agent_core.config` owns deployment settings and validates the three
  configuration layers before resource construction.
- `agent_core.observability` owns structured-log setup, correlation context,
  bounded content logging, and recursive secret redaction.
- `agent_core.domain` contains provider-neutral agent, session, run, message,
  model-event, capability, usage, pricing, provider-pin, trajectory, tool,
  policy-classification, and event-envelope types.
- `agent_core.ports` defines time, identity, unit-of-work, repository, model,
  trajectory-artifact, tool, context, queue, dispatch, cancellation, and budget
  contracts.
- `agent_core.adapters` supplies fixed/system determinism, the scripted fake
  model, OpenAI Responses, Anthropic Messages, OpenAI-compatible chat
  completions, recorded-stream and missing-credential model adapters, identity
  resolution, local content-addressed trajectory bytes, inline and PostgreSQL
  dispatch, the process-local tier, and the SQLAlchemy/PostgreSQL persistence
  tier. ORM rows and hand-written translations remain confined to
  `adapters/persistence/`.
- `agent_core.model` owns stream normalization, the strict provider-profile
  registry and router, immutable provider pins, and Decimal cost calculation.
  Provider SDK types never cross an adapter boundary.
- `agent_core.tools` owns registration, Draft 2020-12 validation, canonical
  arguments, the single execution pipeline, and the calculator and current-time
  builtins.
- `agent_core.context` assembles a stable three-item prefix and volatile user
  region with checked hashes.
- `agent_core.runtime` computes provider-neutral model/tool steps; its executor
  is the only terminal run-state writer. The durable worker claims with
  `FOR UPDATE SKIP LOCKED`, supervises an epoch-fenced lease, and resumes the
  latest checkpoint while the maintenance role reclaims expired leases.
  Injected checkpoint seeding uses the run's pinned event prefix both at
  creation and after total checkpoint loss. Model and tool external-I/O
  boundaries assert that the composed unit of work is closed. A first model
  call resolves and persists its provider pin; resume reconstructs the same
  provider, model, capability, price, and opaque continuation state.
- `agent_core.application` exposes session, run, and governed trajectory-export
  services used by the CLI. Export is operator-disabled by default, requires a
  prospective principal grant, structurally excludes private execution data,
  applies and verifies all secret-scanner families, and expires through the
  maintenance role.
- `agent_core.evals` loads authored fake-model scripts and runs twelve cases
  through the ordinary composition only when requested. Its trajectory
  converter consumes only already-redacted artifact bytes and cannot read the
  event log.
- `agent_core.cli` exposes the installed `agent` entry point, including
  `agent run`, model-policy selection, governed export and consent commands,
  `agent session create`, `agent worker`, and `agent eval run`.
- `agent_core.adapters.persistence` owns the pinned linear migration, async
  engine/session factory, short unit of work, repositories, event upcasters,
  session-history and trajectory projections, full/delta checkpoints, queue,
  leases, normalized model-call accounting and bounded provider-metadata
  columns, export consent and trajectory records, artifact metadata and expiry,
  and startup revision refusal.

The structural gate walks imports and signatures rather than source text. It
enforces the domain, port, runtime, application, entry-point, provider-SDK,
ORM, evaluation-package, composition-root, determinism, and database-resource
boundaries before those packages fill in.

The in-memory tier still claims no durability, recovery, or cross-repository
transaction. PostgreSQL supplies those guarantees for the normal CLI and worker
roles.

## Implemented in Milestones 4 through 11

The same boundaries hold as the package map filled in; each addition is owned
by the detailed-design document the routing table in `AGENTS.md` names.

- `agent_core.policy` owns deterministic policy loading and evaluation, the
  exact scope vocabulary, and the hardline rules; approvals pause a durable run
  and resume it through the single terminal writer (Milestone 4).
- `agent_core.api` is the FastAPI boundary: sessions, messages, runs, approvals,
  artifacts, the SSE stream with `Last-Event-ID` replay, session history and
  deletion, schedules, and the browser profile, authentication, and grant
  routes — every route behind an exact scope (Milestones 5 and 10–11).
- `agent_core.adapters.execution` and `agent_core.execution` supply the
  container-backed sandbox, resource limits, egress policy, the in-sandbox RPC
  bridge, and credential scrubbing; `agent_core.adapters.artifacts` owns the
  content-addressed artifact store (Milestone 6).
- `agent_core.context` grew budgeting, history selection, compaction with
  provenance, structured working state, and trust labelling over a byte-stable
  prefix (Milestone 7).
- `agent_core.skills` and `agent_core.mcp` own the static skill substrate,
  the version-pinned catalog, `skill.load`, and MCP as a boundary adapter with
  namespaced servers and untrusted output (Milestone 8); `skill.manage`
  authoring and its confined background-review child run are Milestone 10A.
- `agent_core.memory` and `agent_core.knowledge` own formation, consolidation,
  hybrid retrieval with recall traces, governed inspection and deletion,
  document ingestion, and passage retrieval; provider-assisted extraction is
  evidence-gated (Milestones 9 and 10).
  Milestone 32 adds bounded reconsolidation through the existing maintenance slot:
  original-only proposal/verification, lossless merges and erasable summaries or
  tentative connections with complete dependencies. Conflicts retain history without
  selecting a winner. Processing and derived recall require matching release evidence;
  default-off owner inspection exposes the Synthesis journal independently.
- `agent_core.adapters.web` and `agent_core.adapters.browser`, with
  `agent_core.browser_control_plane` as a separately deployed secret-bearing
  process, supply provider-neutral public-web search and fetch and
  authenticated browser automation, all external-untrusted (Milestone 10).
  Region focus and text/control continuation retain private stable handles and
  bounded model evidence. The runtime records separate recovery reads and uses
  ordinary user-input suspension for sign-in interruptions (ADR-0163). Verified
  service outcomes resolve bound waits atomically without a second user reply.
  Trusted site definitions verify protected state and account identity; finite
  reviewed workflows use fresh targets and the ordinary per-action authorization
  and effect ledger (ADR-0164).
- `agent_core.scheduling` owns recurrence, civil time, atomic occurrence
  materialization into ordinary runs, admission, and the least-privilege
  schedule worker role (Milestone 11). An explicitly bound website schedule
  pins its owned profile in each occurrence session; the run worker checks
  access before model work, retaining the schedule budget and ordinary action
  approvals ([ADR-0150](adr/0150-scheduled-browser-profile-binding.md)).

## Implemented in Milestone 12 and the later workstreams

- `agent_core.application` owns the principal-scoped device registry
  (`device_management`), the content-free notification outbox written in the
  same transaction as its triggering event (`notification_producer`), and the
  provider-partitioned claim-and-retry dispatcher (`notification_dispatcher`,
  `notification_worker`); `agent_core.adapters.apns` is the APNs HTTP/2
  transport, and the device and notification routes joined `agent_core.api`
  behind exact scopes (Milestone 12).
- `agent_core.application.delegations` owns the delegation ledger and the
  one-transaction child-run materializer behind the suspending
  `agent_core.tools.delegate_run` control tool; the runtime added child-run
  suspension, join, and the downward-only cancel cascade (Milestone 13). The maintenance role runs the same join for a delegation whose children all ended with no worker left to run it, such as a child the lease reaper failed.
- `agent_core.memory` grew Milestone 16's deterministic benchmark arm,
  established-fact admission, decay sweep, and usage feedback, and the
  read-only `/v1/memories` list and detail routes entered `agent_core.api`
  behind the exact `memory.read` scope and a default-off flag (Milestone 17,
  complete); ADR-0117 added the review and deletion routes under
  `memory.write`.
- `agent_core.tools.schedule_create` is the model-callable, approval-gated
  one-time creation bridge over the existing
  `agent_core.application.schedule_service` (Milestone 19);
  `agent_core.domain.recurrence` adds pure calendar recurrence (Milestone 20),
  and `agent_core.tools.schedule_lifecycle` the governed list, update, pause,
  resume, and cancel tools (Milestone 23).
- `agent_core.adapters.telegram` and `agent_core.adapters.whatsapp` are
  messaging transports behind the transactional pairing and inbound routing of
  `agent_core.application.surfaces`, run by the least-privilege surface worker
  role (Milestones 14 and 25). `agent_core.adapters.device_channel` and
  `agent_core.application.device_ingest` carry SMS through the owner's iPhone
  as one framed, untrusted triage turn per message (Milestone 24).
- `src/gmail_mcp`, `src/bland_mcp`, `src/svp_mcp` and `src/calendar_mcp` are
  first-party MCP server packages beside `agent_core`, which they never
  import; the platform reaches them only through its MCP process boundary
  (Milestones 18 and 27,
  [ADR-0153](adr/0153-scale-vp-api-bridge.md) for the default-off Scale VP
  read bridge, and [ADR-0305](adr/0305-read-only-google-calendar.md) for
  default-off read-only Google Calendar). Typed Email work runs
  on the ordinary run, tool, and model path in `agent_core.runtime.email_*`
  (Milestone 26), and `agent_core.adapters.unsubscribe` is the fixed one-click
  unsubscribe transport (Milestone 31). Calling adds the `call-worker` and
  `call-ingress` roles, whose dedicated ingress app never accepts owner runs
  (Milestone 27).
- `agent_core.memory` grew formation@9 adaptive distillation (Milestone 21)
  and People formation, and `agent_core.application.people*` owns the People
  directory, identity, duplicates, imports, and erasure behind the
  `/v1/people` routes and the `agent people` CLI (Milestone 28).
  `agent_core.domain.persona` holds the persona document and nomination types
  behind `agent persona` (Milestone 22).
- `agent_core.folders` groups chat threads into folders and proposals
  (Milestone 29). `agent_core.ports.judgment` is the typed-judgment port, with
  the TypeSafe and scripted adapters in `agent_core.adapters.judgment`
  (ADR-0110); its consumers are judgment-backed folder matching and the
  restrictive-only policy advisory layer in `agent_core.policy.advised` and
  `agent_core.policy.judgment_advisor` (Milestone 30).
- Owner-authorized extensions outside the milestone sequence keep the same
  boundaries: owner model settings (ADR-0119) and chat attachment upload
  (ADR-0120) are exact-scope `agent_core.api` routes; `tool.call` reaches
  deferred tools (ADR-0123); the browser control plane accepts device sign-in
  handoff (ADR-0128) and the API browser task grants (ADR-0129); and
  `agent_core.observability.latency` derives the content-free `agent run
  latency` report from the event log (ADR-0131).
- Image and video generation use the provider-neutral `MediaGenerationProvider`
  port. `image.generate` and `video.generate` initially use TensorScale and
  write external-untrusted PNG/MP4 streams through the existing run-bound
  artifact writer. The ordinary approval, scope, non-idempotent recovery and
  reply-file retention boundaries apply
  ([ADR-0140](adr/0140-tensorscale-media-generation.md)). `MediaInputResolver`
  releases checksum-verified, bounded PNG/JPEG/WebP images from the caller's
  own conversation after approval, under `artifact.read`. The provider adapter
  alone encodes input bytes; tool arguments carry IDs only. The sandbox command
  tool also renders static charts and diagrams as reply files (ADR-0243).
- `agent_core.titles` generates and revises conversation titles from the
  transcript (ADR-0155); `agent_core.application.browser_offers` records the
  offer an unconnected chat makes to connect a website the owner names
  (ADR-0251); `agent_core.tools.memory_learn` forms governed memories from a
  source the owner points at (ADR-0233); and `agent_core.tools.web_fetch_json`
  reads one field of a JSON response alongside the deferred tool definitions
  and recoverable truncation of ADR-0258.
- `agent_core.memory` grew the general recall path and the release-bound
  semantic index behind the `AGENT_MEMORY_SEMANTIC_INDEX_*` settings
  (Milestone 33, ADR-0178). In production it runs on the owner's standing
  admission, `agent_core.memory.standing_recall_admission` (ADR-0290): no
  expiry, no release census, hard-bound to the local encoder tuple, prepared
  by `agent memory standing-admission` and installed by root. Under it the
  run's query authority binds no reader, so a chat model or model list change
  leaves recall on (ADR-0343).
  `agent_core.knowledge.embedding` is the knowledge semantic arm behind
  `AGENT_KNOWLEDGE_SEMANTIC_ENABLED` (ADR-0289): chunks embedded in windows
  under the encoder's capacity (`knowledge-text@2`) into
  `knowledge_chunk_vectors`, the question embedded at search, the arms fused
  by the shared `agent_core.domain.retrieval_fusion`, and
  `agent_core.knowledge.backfill` giving earlier documents their vectors
  from the maintenance loop. `AGENT_KNOWLEDGE_SEMANTIC_PROVIDER` picks the
  memory index's provider or the arm's own OpenAI one (ADR-0290).
- `agent_core.application.records` and `agent_core.tools.records` are the
  owner's named numeric series behind `AGENT_RECORDS_ENABLED` (Milestone 34,
  ADR-0239). `agent_core.cockpit`, `agent_core.application.cockpit*` and the
  `/v1/cockpit` routes in `agent_core.api` are the Cockpit board, its
  agent-authored widgets and feeds behind `AGENT_COCKPIT_ENABLED`
  (Milestone 35, ADR-0240). `agent_core.application.mcp_servers` and the
  `/v1/mcp-servers` routes are owner-added MCP servers with in-app sign-in
  behind `AGENT_MCP_SERVERS_ENABLED` (ADR-0255).
- `agent_core.application.jobs`, `job_broker`, `job_execution` and `job_grants`,
  with `agent_core.tools.jobs` and the in-sandbox `agent_core.execution.job_sdk`,
  are the saved programs the agent writes and runs once or on a schedule behind
  `AGENT_JOBS_ENABLED` (ADR-0268); `agent_core.application.integration_secrets`
  is the owner's encrypted key store those jobs may bind
  (`AGENT_INTEGRATION_SECRETS_ENABLED`, ADR-0275). `agent_core.tools.run_inspect`
  and `agent_core.tools.code`, over `agent_core.application.code_drafts` and
  `code_proposals`, let the agent read a run and read, draft, test and propose
  changes to the release's own source (`AGENT_CODE_TOOLS_ENABLED`, ADR-0281).
- `agent_core.application.schedule_script_approvals` lets a schedule's own
  run start a script without a card once the owner approved the schedule's
  scripts at setup (ADR-0342 decision 13, `AGENT_SCHEDULE_SCRIPTS_ENABLED`).
- `agent_core.tools.sandbox_run_code` is code mode behind
  `AGENT_CODE_MODE_ENABLED` (ADR-0342): one model-written script runs in the
  run's sandbox under `agent_core.execution.code_runner`, and each tool call it
  makes through `agent_core.execution.tool_sdk` re-enters the ordinary tool
  pipeline over the sandbox bridge.
- One approval can cover a request: `agent_core.application.browser_request_grants`
  (ADR-0302) and `job_request_grants` (ADR-0344) each authorize later actions of
  one kind until the run ends or reads the owner's next message.
  `script_request_grants` starts a script in the owner's own turn without a card
  (ADR-0342 decision 14).
- `agent_core.domain.pending_inputs` and the runtime's step boundary let a
  follow-up message steer the run already working behind
  `AGENT_RUN_STEERING_ENABLED` (ADR-0324), and
  `agent_core.application.call_follow_ups` reports a finished call in the
  conversation that placed it (ADR-0325).
- Email memory grew `agent_core.domain.email_memory`, which keeps a thread's
  memories by its importance (ADR-0340, ADR-0341), and
  `agent_core.domain.email_signature` with `agent_core.memory.people_signatures`,
  which leave a sender's signature out of the reading text and record its
  title and phone number in People (ADR-0336).
- `agent_core.application.recall_questions` and the `/v1/recall-questions`
  routes keep the owner's recall question set in the database behind
  `AGENT_RECALL_QUESTIONS_ENABLED` (ADR-0339); `agent memory probe` runs it
  against a copy and `agent memory health` reads the per-trace recall summary
  (ADR-0338).

- `src/final_cut` is the editing Mac's worker and the operator-connected
  `final_cut` MCP server that reaches it over a private socket (ADR-0359), and
  `src/task_library` holds the reviewed task packages a release installs,
  identified by content digest (ADR-0368). `agent_core.tools.project_tables`
  keeps the owner's named project catalogs in PostgreSQL (ADR-0374).
  `agent_core.tools.device_tools` registers each folder the owner selects on a
  paired Mac with the access chosen for it (ADR-0356, ADR-0406).
  `agent_core.tools.artifact_reuse` lists, reads, stages and reattaches files a
  chat generated earlier (ADR-0408), and `agent_core.runtime.compaction` makes
  the private, metered summary request that compacts a long tool loop
  (ADR-0407).

## Operational diagnostics

The [reliability check](plan/operational-hardening.md#automatic-journal-investigations-adr-0366)
reads run outcomes and a bounded journal sample. It commits database alarms
before correlating journal entries. A journal failure leaves those alarms
intact and makes the check report failure. Incident investigation and repair
run separately. The publisher sends verified drafts to `dev-veetbot` for
owner review. Publishing a draft never promotes it to production.

This path depends on the application database. [Milestone 15](status/milestones.md#milestone-15-operational-hardening)
still requires an independent outage channel and a restore rehearsal.
