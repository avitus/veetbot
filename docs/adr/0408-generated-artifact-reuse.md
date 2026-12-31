# ADR-0408. Reuse generated files across turns

- Status: Proposed
- Date: 2026-12-31

The owner asked Chat to list, read, reuse and reattach previously generated
files. Several revisions can have the same name. A conversation summary can
omit the tool call that produced a file, and a failed generation can leave a
partial draft in history. The authoritative version is the retained object
identified by the original reply.

## Decision

Expose four deferred tools through `tool.call` and advertise them in the
agent instructions. [Sandbox isolation](../plan/sandbox-isolation.md#reusing-generated-files-adr-0408)
defines their bounds. The owner and conversation must match on every access.
Keep the existing capture reader, deletion policy and workspace protections.
A read returns untrusted data. Staging transfers verified bytes straight to
the workspace. Reattachment records the verified ID in a successful invocation.
Finalization rechecks eligibility and refers to the original, so deletion
covers every reference. No second copy, new retention period or migration
is required.

## Older chats

An older session pins an agent without these tools. A builder rotation
alone would restore that same roster. For a new owner turn in an eligible
general chat, pin a content-addressed derivative of the old agent on the
new run. This extends the session version rule in Section 29. The session
and previous runs keep their original identities. The derivative preserves
the model, skills, other tools, policy and limits. Only the four deferred
tools and their instructions are added. The changed prefix rotates through
the normal context planner. Resuming a run keeps its existing pins.

The deployed agent must offer the four tools. The original must be a
general chat or its owner skill or model variant with deferred tools,
export and workspace writing enabled. The principal needs artifact read
access. Scheduled, operational and device triage sessions are excluded
from this upgrade.

## Verification

`tests/unit/test_artifact_reuse.py` covers same-name revisions, older chats,
workspace copies, integrity, pagination and refusal cases.
`tests/integration/test_artifact_persistence_m6.py` exercises PostgreSQL
and the HTTP chat boundary with synthetic files and a scripted provider.
`tests/security/test_code_mode_runtime_adr0342.py` verifies binary staging
and path confinement in Docker. Live model selection of the tools remains unverified.
