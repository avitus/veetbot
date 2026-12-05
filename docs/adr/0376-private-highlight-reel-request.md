# ADR-0376. An explicit highlight reel request covers the private draft and preview

The owner authorized this change on 2026-12-05. It amends the approval rules in
ADRs 0359, 0363 and 0374. In the observed session, saving the cuts, saving the
draft and submitting the private preview each raised a separate approval card.

The authenticated owner's current instruction to make a highlight reel can
authorize new keys in the private `highlight_shots` and `highlight_reels`
tables after catalog reads. PostgreSQL checks revisions and preserves existing
drafts. The editing workflow uses the project tools directly to read, save
and verify the draft.

For one preview, match the direct request to the exact `highlight_reel` method
on the configured Mac and its pinned catalog. Honor a duration or range in the
request prefix. A durable receipt binds one invocation and its arguments to the
owner message. A dispatch with an uncertain outcome consumes that permission.
A fresh folder selection still requires the native picker. Final Cut delivery,
revisions, reconciliation and general script execution keep their own policies.

The regression sends a multi-paragraph reel request through Chat and its durable
worker, saves both kinds of draft rows to disposable PostgreSQL and dispatches
one preview to a scripted Mac. It checks for zero approval events and reads the
rows back. Run `tests/integration/test_project_tables.py -k highlight_reel_saves`
with pytest in the database sandbox. No footage is needed.
