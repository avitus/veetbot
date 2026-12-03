# ADR-0359: Edit selected footage on the Final Cut Mac

- Status: Proposed with implementation requested by the owner
- Date: 2026-11-28
- Related: ADR-0021, ADR-0030, ADR-0255 and ADR-0356

Veetbot needs to inspect moving footage and natural sound, revise a rough
cut and return an editable Final Cut project and a movie. The existing Mac
folder capability authorizes creating and replacing files. It conveys no
authority to read media. Its acknowledgement also carries no inspection
results. Core artifact delivery stores file bytes on the server.

A foreground, operator-configured MCP server named `final_cut` connects
the ordinary registry and approval pipeline to a private Unix socket on
the editing Mac. The editing prompt enters the session's existing MCP
skill catalog. The operator provisions a private SSH socket forward when
the core is remote. This choice avoids a public media endpoint, an Apple
client update and a change to the SMS and folder acknowledgement protocol.
The socket and its enclosing directories are accessible only to the operator
on each end. The operator pairs one Mac with the configured owner's core.

Folder selection on the Mac grants read access to direct regular movie
files. Changing or removing the random grant invalidates clip handles and
playback links. Only the Mac resolves source names. Operations accept
typed ranges and version handles. The worker creates derived files and a
new Final Cut library under its private output directory. A loopback player
supports byte-range requests. The editing Mac opens its own playback URLs.

FFmpeg and FFprobe decode and render the media. On Apple silicon, local
Whisper supplies speech timing and MLX-VLM interprets sampled frames
together with the excerpt's audio. Model weights are installed separately.
With local-only review the Mac compares observations and returns numeric
selections. An explicit choice on the Mac permits sending transcript text
and descriptions to the configured chat model for that selection.

Both renderers consume the same ordered source-frame plan. The full-quality
preview is decoded and checked before publication. Delivery checks its digest
and hard-links the approved bytes as the movie. Before requesting Open
Document the worker durably claims the version. An uncertain handoff is
reconciled by comparing an owner-selected Final Cut XML export against
the source identities, ranges, offsets and total duration. The owner can
inspect the version's library before taking any manual recovery action.

The owner also authorized local handling of irregularly timed originals.
The reader validates the display-time grid and stream end before accepting
a clip for direct use. Off-grid clips and clips at a different editing rate
use a verified local working movie tied to the original's identity and the
editing rate. The plan refers to the same representation for inspection,
rendering, XML and import confirmation. Original files remain read-only.

The owner approved using the Mac folder selection as consent for repeated
inspection. Inventory, excerpts and recommendations may create private local
caches. From the caller's perspective they read the selected media, and
retrying them cannot modify a source or publish a project. Only the exact
methods on the configured editing adapter receive the read classification.
The picker separately records permission to transfer notes for that folder.
Choosing a folder, rendering versions, delivery and import reconciliation keep
the server's external-write classification.

The Mac measures motion and audio in contiguous intervals across the selected
sources before it nominates playback candidates. The selection stays blocked
while ranges are missing. Each source generation has its own resumable
measurements. Local editorial ranking returns the chosen source bounds, a
reason from a closed vocabulary, and quantitative evidence for each shot.
These fields let the owner audit the cut without sharing descriptions or
transcripts with the chat model.

## Background excerpt review and preview rendering

The owner requested that expensive edits release the interactive worker.
The same approved MCP calls now enqueue a grant-bound job on the Mac.
A batch review and job status are inspections on the exact paired adapter.
A render or revision retains its existing write approval. The socket service
owns a single queue consumer. SQLite stores requests and per-range checkpoints
under the private editor directory. Interrupted renders re-enter the same
versioned renderer and its media verification. The selected-folder grant is
checked on submission, execution and result retrieval.

Mac chat reads a small loopback progress receipt while the message is visible.
Only counts, stage, and a verified preview version are needed for that view.
The configured model can retrieve normal editing results through the socket.
Source media, review notes under local-only consent, and preview bytes stay on
the Mac. Queue polling consumes no interactive runs or model tokens.

## Keep the skill callable across catalog growth and independent worker releases

A busy chat catalog omitted the folder picker while skill loading reported
all prerequisites available. The editing prompt now declares and names its
editing methods. A chat with the deferred-call wrapper pins these methods without
charging them to the shared index, using the existing ADR-0261 mechanism.
Discovery, scope filtering and per-operation approval still apply.

The hosted adapter checks the Mac's queue protocol before an edit submission.
Inventory carries the same readiness information. The first queue implementation
predates negotiation. Its grant-scoped lookup of a reserved, never-issued job ID
can confirm queue support without creating work. The adapter reports a worker
mismatch separately from an unreachable socket or an incomplete reply. Only
reads retry, and both attempts share the original deadline. An operator can
verify the negotiated version over the paired socket before marking editing ready.

## One approved request through the rough cut

The owner reported repeated approvals and pauses during highlight generation.
The approved `highlight_reel` operation covers one private preview for its
duration, editorial brief and selected folder. When the request needs a new
folder, the Mac issues a progress receipt and opens its usual native picker.
The connector allocates an opaque lookup handle before dispatch so a lost
reply can be recovered through job status. The pending ticket permits reading
that job's status. An interrupted or expired choice releases the picker and
records a terminal receipt. Only a confirmed local selection activates media
access. Revoking or replacing the grant fences
the work. A cancelled picker cannot fall back to the previous folder.

The private analysis helper opens the document in its own Final Cut process.
A local record identifies the process and its launch time. An unconfirmed
exit preserves the scratch library for bounded recovery by the next job.
While a reel awaits a folder, the queue parks older work and resumes it if
the previous grant remains valid. The picker records a terminal failure even
while the consumer is occupied. The queue persists each new-folder reservation
until its requesting job starts using the confirmed grant.

The queue drives the existing whole-folder scan, audiovisual excerpt reviews,
recommendation and verified renderer. It reviews additional candidates when
needed, within the existing 64-evidence bound. A gap or insufficient material
ends the job with a reason. Completed media caches and deterministic version
paths support worker recovery. The adapter checks for reel support before
submission. The owner reviews the preview before a separate delivery or
Final Cut handoff.

In a macOS test VM, one reel request on two synthetic clips produced a
72-frame H.264/AAC preview. The worker verified its digest and validated the
timeline against Final Cut's XML DTD. Fixture observations and rankings
isolated the queue and rendering behavior. The Chat approval regression
checks one approved dispatch and a separate pending card for delivery.

## Screen camera shake before choosing automatic highlights

On 2026-12-02 the owner requested unattended screening in the approved highlight
job. The Mac asks a separate Final Cut process to analyze an original-speed
excerpt in a disposable project. A fixed local helper enables Stabilization
in that project when macOS permits Accessibility control. Final Cut Pro 13's
bundled fcptool exports the private library. The worker maps positive Excessive
Shake tags to source frames. A worker without the required control continues
with local image measurements. The skill calls the existing highlight tool.

The worker also tracks motion across four separated image regions. Sudden
changes in camera velocity, large displacement and inconsistent background
movement exclude the affected frame pairs and a settling margin. Editorial
review uses the surviving source ranges. The automatic cut checks containment
again after trimming. A revision that uses new frames must check them before
rendering. An existing preview keeps its original editing contract.

A private reel generated on the editing Mac screened 36 ranges, excluded 18
and shortened 11. The verified 3840 × 2160 preview contained 3,596 frames,
20 shots and natural audio. The native attempt yielded no confirmed tags on
that run. The worker used local camera motion to choose the usable intervals.
