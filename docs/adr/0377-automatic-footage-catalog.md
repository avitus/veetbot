# ADR-0377. Catalog the selected footage before assembling the highlight reel

The owner requested implementation on 2026-12-05. This extends the Mac job in
[ADR-0359](0359-mac-final-cut-editing.md), the project tables in
[ADR-0374](0374-project-tables.md) and the single preview request in
[ADR-0376](0376-private-highlight-reel-request.md).

The paired Mac owns one durable job from folder confirmation to verified
preview. The editing skill submits the brief and returns the progress link.
A standalone catalog request ends after metadata is saved. The same catalog
stage inside a reel continues into local editorial review and rendering.

An operator pairs a restricted SSH receiver with one server-side owner. The
Mac can read exact content keys and insert rows in six required footage tables.
The optional `footage_local_samples` table holds the same owner’s provisional focus and
stability evidence under its own row limit. While this table exists, every new project table must leave room for any of
the six required footage tables still missing. For every new confirmation, the receiver checks for a saved sample under the same owner transaction lock as a correction. When a sample exists, the submission must carry its matching digest. An older worker can still confirm a range with no saved sample or replay an existing confirmation. A stale confirmation is rebuilt from the current sample. The worker commits confirmed assessments first and can render with
its measured ranges when the receiver declines optional storage.
The receiver uses the project store's owner namespace, row policies, validation,
quotas and atomic writes. It obtains its identity and database credentials from
the server installation. The Mac holds the folder grant through SSH dispatch.
An admitted batch can commit after revocation. Each later dispatch checks the
current grant. The receiver acknowledges a batch after commit.
Connection loss can replay a batch. Persistent outages release the Mac media
slot between retries. A permanent rejection surfaces in the job. After rendering,
the worker retains the verified preview and exact edit rows in the job transaction
and replays publication without repeating the editorial decisions. Temporary
outages retry automatically. A permanent refusal parks the receipt until the
operator repairs the receiver and explicitly readmits the saved publication.
Pruning ordinary receipts preserves these rows under their active grant. A
pairing change parks an already verified edit for the original receiver. Each SSH alias
and restricted key represents one fixed server and project owner. The shared queue
reserves one slot for local work. A completed catalog awaiting folder confirmation
uses the same private receipt handoff as a completed preview. The startup interruption
limit applies to unfinished analysis. Retained results resume acknowledgement.

Original-file SHA-256, editing rate, source-frame bounds and measurement
revision identify reusable range evidence. As in ADR-0374, the owner can correct
project rows through an authorized write. Reuse trusts the paired owner's
catalog, including those corrections. A content key identifies the original
and the analysis settings. It does not certify which authorized writer last
edited the measurements. The receiver fills missing source and analysis rows under the owner transaction lock, preserving existing rows when the Mac replays a measurement. The receiver marks verified cuts and edit headers in the same transaction that
inserts them. Project-table writes cannot set that marker or change a marked
row. Receiver retries require exact field equality. An authenticated replay of an identical legacy row adds its verification marker at the original revision. The owner can annotate
a verified edit in a separate row. A separate source index maps the
current worker handles to those originals. A grant records the destination for
shared scene notes when the owner selects a folder. A paired folder with this
option enabled permits saving representative scene descriptions and timed
transcripts on the server. Footage, contact sheets and previews stay on the Mac.

An editorial procedure compares scene evidence across the folder and reviews
the precise ranges admitted to the cut. The local model proposes playback
order. The worker enforces source bounds, quality exclusions and duration,
and reserves time for the selected ending. Its grant-local handoff saves the
validated sequence before rendering. The job saves its actual verified cuts
and publishes the server edit record after every cut row commits.

The integration regression in `tests/integration/test_footage_catalog.py`
runs a catalog job followed by a reel on two synthetic originals, with a
disposable PostgreSQL server and fixture editorial judgments. The user can
close chat after dispatch and retrieve the verified result from a new client.
