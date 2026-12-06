# ADR-0376. An explicit highlight reel request covers the private draft and preview

The owner authorized this change on 2026-12-05. It amends the approval rules in
ADRs 0359, 0363 and 0374. In the observed session, saving the cuts, saving the
draft and submitting the private preview each raised a separate approval card.

The authenticated owner's current instruction to make a highlight reel can
authorize new keys in the private `highlight_shots` and `highlight_reels`
tables after catalog reads. PostgreSQL checks revisions and preserves existing
drafts. The editing workflow uses the project tools directly to read, save
and verify the draft. The executor checks the full visible conversation before
granting the private draft write and requires a successful catalog read after
the current owner message. It admits owner text, project-table calls
and reads of captures produced by those catalog reads. Other sources and
compacted history require ordinary approval. Retained model messages and tool
calls carry the context trust of their originating request across steps and
replay. Older model output without this evidence requires ordinary approval. The owner delegates the choice
of draft keys and editorial fields to the agent.

For one preview, match the direct request to the exact `highlight_reel` method
on the configured Mac and its pinned catalog. Check the live catalog before
reserving the receipt and again on the transport that dispatches the job.
Hold the connection lease through receipt reservation. An unavailable or
changed catalog at admission leaves the receipt unused. After a failed
admission handshake, the owner's approved call can reconnect in the same
session once the previous transport finishes closing. Sibling sessions see
the retiring transport from the start of graceful close through completion. A new chat with no
reusable catalog waits up to the handshake timeout for cleanup. If the Mac
is still closing, retrying chat creation obtains a fresh catalog. Honor a duration or range in the request prefix. A durable receipt binds one invocation and its arguments to the
owner message. After reservation, a terminal failure or uncertain outcome requires fresh
authority for another invocation. This preserves the conservative watermark
in [ADR-0040](0040-milestone-4-policy-and-tool-seams.md).
A fresh folder selection still requires the native picker. Final Cut delivery,
revisions, reconciliation and general script execution keep their own policies.

The regression sends a multi-paragraph reel request through Chat and its durable
worker, saves both kinds of draft rows to disposable PostgreSQL and dispatches
one preview to a scripted Mac. It checks for zero approval events and reads the
rows back. Run `tests/integration/test_project_tables.py -k highlight_reel_saves`
with pytest in the database sandbox. No footage is needed.
