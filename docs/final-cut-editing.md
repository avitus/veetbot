# Edit a reel in Veetbot Mac chat

Open a new Veetbot chat on the Mac running Final Cut and send this request.

> Select my footage folder on this Mac and make a 60-second highlight reel. Open with the best moment, keep the natural sound, skip repeated takes, and show me the rough cut.

Your explicit request covers saving a new private draft and queuing one preview.
Ask to choose footage if you want to open a new folder. A request to use existing
footage uses its current grant. Chat asks for approval if it cannot match the full
instruction or if the proposed preview would open an unrequested picker.
For a new selection, choose the source directory in the **Veetbot footage folder** window on the editing Mac and
click **Use this folder**. For an existing selection, Chat can reuse its grant.
The Mac scans the footage, reviews the nominated excerpts, chooses shots and
renders the rough cut. Select the progress link in the reply to open **Activity**
in Chat’s right panel. The card shows the current stage and offers **Play
verified preview** when the render is ready. You can leave the chat
while it works. Neither folder confirmation nor completed review needs a
follow-up message.

To try the workflow quickly, select a folder containing just two short clips and ask,
**“Make a 2-second highlight reel from these clips. Save a new draft and render a private preview.”**
The Mac scans the selected folder, so the size of the source folder matters even for a short reel.

## A reusable footage catalog

With the catalog receiver paired, the same reel request fingerprints the
originals, records available camera timestamps and their source, saves whole-folder motion and audio measurements, and checks focus
and stability across each clip. Your chat can close as soon as you have the
progress link. To prepare footage without making a cut, ask **“Catalog this
footage folder.”** Reuse its selection for the next reel.

In the paired folder picker, **Include transcripts and descriptions in the
server catalog and chat** also catalogs a representative excerpt per clip.
If a previous selection saved sharing as off, ask Veetbot to open the folder
picker again after updating the Mac worker. Select the folder with this option
checked. Look for **Describing representative scenes** in Activity. A technical
catalog can finish with zero descriptions when sharing is off.
The worker records a positive face observation when the focus assessment
found a face. Other people-presence results remain unknown. A folder grant
from before pairing keeps scene notes local until you select it with this option.
If Vision or Final Cut cannot finish a check, the worker saves the local subject-detail
or camera-motion measurements on your server. A later reel restores those measurements
and retries the missing check. Vision may need to read the frames again to find faces.
The worker measures detail only for newly detected faces. Activity shows how many
ranges were restored, newly measured, and are still awaiting confirmation. A range
can be both restored and awaiting confirmation. Unreadable ranges are counted separately.
The server keeps partial readings in `footage_local_samples`. If its storage is full,
Activity reports the unsaved samples and the current reel can still use the readings.
If you correct a saved sample while the Mac is confirming it, the worker retries with
your correction. Once a confirmed result exists, make further corrections in
`footage_quality`. An unreadable saved sample is measured again from the source. The Mac also keeps up
to 256 recent focus reports per folder grant, keyed by the full range identity.
An older reel that discarded its local measurements needs to measure those ranges once.
The first full assessment can take much longer than rendering. Later cuts can
reuse assessments across folder selections and file renames. The receiver fills missing source and analysis rows and preserves owner corrections. A Mac can use a measurement already cached locally. On a cache miss it reads the paired catalog. A change in
original bytes, editing rate or analyzer revision requires fresh evidence.

The editor uses the brief to compare openings and endings and assembles the
chosen moments in playback order. Its saved handoff lets the same job resume
the selected sequence after a worker restart with unchanged sources. Once
the preview is verified, the server stores the actual edit and ordered shots. Published cut and edit rows carry `verified_by_paired_mac`.
Chat can read them and save corrections or notes in separate rows. The free-form brief stays in the chat and Mac job.
You can ask about `footage_sources`, `footage_motion`, `footage_quality`,
`footage_scenes`, `footage_cuts` and `footage_edits` in a later chat.

Before choosing automatic highlights, the Mac screens the actual moving image.
On Final Cut Pro 13, a local helper can enable Stabilization in a private
analysis project and read Excessive Shake tags from its XML export. The worker creates
a private library with Final Cut’s `fcptool`, opens its named project, selects the
timeline clip and switches to the video inspector. After confirming the private process exited, it reads
any saved shake tags. When analysis times out or the helper has to force the private
instance to close, the receipt identifies any saved tags as partial evidence.
A tag-free partial export leaves native analysis unconfirmed for that range.
The helper tries Final Cut again on the next range. A completed tag-free export
has its own receipt. The helper uses existing macOS Accessibility access
and the installed Swift command-line tools. If that control is unavailable, the job continues automatically with
local camera-motion measurements. The source and preview retain their original
camera movement and natural sound.

The editor removes unstable sections, leaves a settling margin around measured
jolts, and reviews the remaining excerpts. It can keep a steady ending after
a shaky opening. The job reports how it checked the footage and any duration
shortfall. Each job screens up to 128 nominated ranges and ranks up to 64
reviewed excerpts. A timed-out excerpt gets one more review with a fresh 270-second
budget. If a range still cannot be reviewed, the job records the gap and continues
with other candidates. Activity shows retry and skip counts. The job receipt includes
the skipped clip, frame interval and failure reason. Only reviewed excerpts can enter
the preview. If all candidates are excluded, the job reports insufficient usable
footage. Extending a screened cut checks newly included frames.

The initial folder scan also measures subject detail before nominating ranges. The
Mac checks nominated footage at higher resolution and uses Apple Vision face rectangles
when available. A sharp subject can have a soft background. Repeated soft samples trim
the affected portion of a take. Uncertain intervals are considered after sharper options.
The receipt reports source-frame counts for shake, softness and uncertain focus. Frames
are relative to each source. A sampling boundary approximates when focus changed.
The automatic edit drops focus fragments shorter than one second, while a whole stable
source range under one second can still qualify. The job reports frames removed for
softness and for fragment length separately.

To inspect one range, use `list_analyzers` and `analyze_range` under the existing folder
grant. The Mac reports the measurement method, frame intervals and screening revision.
The screening revision identifies the task package, worker code and shared video interface.
A release that changes them remeasures cached assessments before reusing them.
Standalone camera analysis can occupy the editing Mac’s media slot and open a private
Final Cut library for up to 15 seconds of selected footage. Revocation withholds the
result while the private helper finishes closing.
Untrackable movement is reported as uncertain and kept out of the automatic edit.
If the connection drops after dispatch, Veetbot reports an unknown outcome and stops
automatic retries because the private analysis may still be running.
Veetbot can author another package with its existing release-pinned code tools.
Use `code.read` on `src/task_library/README.md` for the package format and fixture command.

Leave **Share transcripts and descriptions with the chat model** unchecked
to keep those notes local. Source media, contact sheets, proxies and renders
stay on the Mac. Standalone scans and reviews can reuse the selection.
Requesting a specific revision or delivering the preview opens its own card.
If the worker cannot review a range or find enough usable footage for the
requested duration, the progress card reports the blocker.

To check coverage first, say **“Scan my selected folder across each clip’s duration
and show me the coverage report before choosing highlights.”** Inventory starts a
background scan on the Mac. Ask for coverage again to see its progress. The Mac
records decoded frames at the beginning, midpoint and end of each original,
with additional samples about every five seconds, up to 33 frames per clip.
For irregular timing it selects frames by their actual presentation times.
Very short clips can have fewer distinct frames.

Chat shows how many clips were sampled, pending, failed or unsupported. Its
loopback report links frame numbers and timestamps to local JPEG contact sheets.
Report and sheet links grant read access to that snapshot for one hour on the
Mac. Restarting the editing worker or changing folder permission invalidates
those links. Ask for coverage again to get a fresh link.
After the stills, the Mac divides every source into adjacent ranges of up to
eight seconds. It samples motion at 12 frames per second and measures sound
throughout each range. When an aligned audio track ends early, the Mac measures
the rest of the video interval as silence. A failed or incomplete decode within
the declared audio interval remains a gap. Chat reports analyzed clips and ranges, retry attempts,
unresolved gaps and clips without audio. Its local motion and audio report
includes exact source frame intervals. The Mac retries failed intervals twice
and preserves successful results. After correcting a persistent failure, ask
for inventory again after one minute. The limit is 65,536 ranges per snapshot.

The shortlist starts with the highest-scoring range from each of up to twelve
distinct clips. The score rewards picture change after compensating for camera
translation and sound above −40 dBFS. It discounts abrupt reversals of camera
direction and near-full-scale audio. A quiet reaction or movement between samples
can score low. Ask for additional excerpts when the brief calls for them.
Chat counts clips with a cached audiovisual excerpt separately and shows how
many current nominees have already been reviewed. The local editor assesses
every nominated excerpt with audio for action,
delivery and repeated takes. It rates each as strong, usable or a shot to skip.
It follows the local editor’s sequence positions, breaking ties with quality and whole-folder scores.
If the target length would leave a final shot shorter than one second, it shares
time between the final two shots when their reviewed ranges allow it.
When the reviewed material falls short, it returns more ranges for inspection.
A recommendation accepts up to 64 evidence IDs, including the initial nominees
and any additional reviewed ranges. For each proposed shot, chat can give its source
interval, the editorial reason and a supporting measurement. Private descriptions
and transcripts stay on the Mac with local-only analysis selected. The worker
requires complete coverage before recommending highlights or creating a rough cut. Revisions
that add a different source require coverage and current clip IDs for those
additions. Trimming, removing and moving shots from the parent
cut can proceed without another scan. Completed samples survive worker restarts.
The Mac retains the current coverage snapshot, with at most 1,024 sheets of
512 KiB each. When a different snapshot starts, the worker expires older
coverage reports and their playback links. A separate private Mac cache retains
the 1,024 most recently used still samples. After verifying the original’s SHA-256,
the worker reuses its frame positions, timestamps and JPEG under the current clip
handle, including after a rename, copy or new folder selection. The completed
sampling step counts reused clips. Changed content, missing samples and damaged
cache entries require a fresh decode. After an upgrade, the Mac keeps the last pre-upgrade snapshot privately.
Inventory expires its old links immediately. The background scanner can recover
an individual sheet when the current clip matches its saved source digest.
Legacy reports associate the clip handle with a JPEG in the worker’s private
directory. The worker checks the report, decodes the JPEG and verifies its
dimensions. Older releases recorded no checksum for the JPEG itself. Recovery
therefore trusts that private copy. A different, valid JPEG substituted there
before recovery could be reused. The new cache checks its stored checksum on
every read. You can revoke the selection while a sheet is being recovered.
If the cache is unavailable or reading a fresh fingerprint fails or exceeds its
30-second budget, the worker proceeds to the normal clip decode. Fingerprinting
also yields when the batch needs its remaining time for decoding. A stalled
drive read can occupy one optional reader until the drive responds. Other clips
can still use recorded catalog digests or proceed directly to sampling.
Saved cuts and excerpt evidence remain available
under their existing permissions. Long clips get a decode budget based on their
duration and frame count. Changing the selection cancels an active decode.
If a scan fails, restore the source or free local disk space. Ask for inventory
again after a minute to retry unfinished clips under the same folder grant.
A background batch runs for up to 15 minutes, extended when its first clip
needs a longer probe and decode budget. Checking inventory resumes unfinished
clips after this limit. If the current report is corrupt, the Mac keeps one
diagnostic copy and rebuilds its coverage before allowing highlight selection.
If the initial inventory takes several calls, the Mac saves completed timing
checks and chat can resume them. The scan starts after the inventory is
complete. Chat can read a long list of clip IDs and timings in sections using
its tool-output reader. The footage and contact sheets stay on the Mac.
On restart, the worker clears unpublished scratch files before resuming the
snapshot. While reading the decoder pipes it caps timestamp output at 32 MiB
and one million records per clip, and pixel output at the selected thumbnails’
combined byte count. The Mac also checks the filesystem change time before
reusing coverage. Replacing bytes in place while restoring the modification
time starts a fresh scan and assigns the changed clip a new handle and
working-movie path. Current highlights accept only current handles. Earlier
renders and working movies stay in their version directories. Keep originals
unchanged when revisiting a saved edit. The first inventory after this upgrade
also issues generation-bound handles for existing footage.

Each background decoder has a 24-hour maximum, including on unusually long
footage. A batch allowing its first clip the maximum probe and decode time
ends within 48 hours plus one minute. The next inventory resumes unfinished
work. Unsupported files require a change to the folder or selection.

### Review and render in the background

On the updated Mac app, ask “Review these excerpt ranges in the background
and show progress here.” Chat queues up to 128 ranges at once. Rough cuts
and revisions use the same local queue after their usual approval. The Mac
runs one queued job at a time. You can use another chat while it works.

On the editing Mac, the progress link opens the job in Chat’s Activity panel.
When a conversation has several editing jobs, use the task menu to switch between
them. While a reel is running, Activity shows the current file number and clips found during
discovery, the clip or range being analyzed, and how many excerpts and distinct
source clips are under review. Rendering and verification show how many shots
and source clips make up the preview. A catalog-only receipt shows the number
of clips cataloged.

**Completed steps** lists milestones after the worker saves them. Reopening
Activity shows the same history, including work saved before a failure. The
current stage and its counts come directly from the running worker. During
timed media work, they can advance before a milestone appears in the history.
If progress storage is busy, the worker retries at the next milestone and
includes outstanding steps when it saves the verified edit, final result, or
clean-stop checkpoint. A folder-selection wait retains the latest counts.
Retries update the same step. Restored range counts include each copy of
identical footage. **Published edit** appears once the job receipt records the
catalog’s acknowledgment. Older receipts show the history their worker recorded.
The card also shows any reported gaps.

The completed render has a **Play verified preview** link. Reopening the panel
reads the current state again. For a standalone excerpt review, say “Use the
completed review to choose the shots.” Chat can retrieve
the evidence IDs and exact failed intervals. The queue keeps the most recent
256 completed job receipts. Saved media has its usual version lifetime.

A standalone excerpt batch resumes at its last saved range. An automatic reel
restarts inventory and stability screening, and can reuse cached excerpts.
If a picker interrupts only the final receipt, the worker keeps the completed
render privately and verifies its digest before publishing it under the same
grant. A damaged render is rebuilt.
Existing jobs pause while a reel awaits a new folder. Canceling the selection
resumes those jobs under the previous grant. An excerpt or stability check
interrupted by selection retries the same source range. The Mac monitors the picker
independently of the rendering queue and expires an unanswered choice after
15 minutes. If the disk or grant lock is unavailable, the Mac retries releasing
the pending ticket. Media access resumes after it records the release.
A canceled or expired choice marks its reel receipt failed and releases its
queue slot even during another render. A confirmed choice stays reserved for
its requesting job across a worker restart.
A new reel leaves a completed standalone choice available to its
original caller. If the worker restarts
while that picker is open, the receipt explains how to start a new reel.
An automatic reel resets its interruption count when it saves a new source
digest, reusable assessment, scene description, or reviewed excerpt, or
successfully publishes a pending assessment. On restart the Mac checks which
local files this reel actually published before it counts the interruption. A
temporary hard link beside each new artifact identifies the reel that wrote it.
If a link cannot be inspected, the worker queues that reel and rechecks the
file while other jobs continue. It applies the interruption limit after the
evidence becomes readable. Before uploading pending assessments, the worker
saves the batch on the Mac. If acknowledgment is interrupted, it resends the
same rows to the paired catalog and checks the stored fields before recording
each matching row. If an owner corrected a range during upload, the reel uses
the stored correction for that range and continues with the other results. Three
worker exits during retries of the same batch end the job and release the queue.
The Mac saves a new scene
description with its checkpoint before uploading it. It can retry the upload
without analyzing the scene again. Display counts, cache reads, repeated uploads,
and analysis gaps preserve the reel’s interruption count.

A standalone excerpt batch checkpoints each reviewed range, including a range
saved as a gap. Advancing that checkpoint resets its interruption count.
After three interruptions without a new checkpoint, an unfinished job reports
failure. Check the Mac and resubmit the job. A retained preview or verified edit
awaiting catalog publication resumes acknowledgment separately from this limit.
Successful acknowledgment completes the receipt. An expired or canceled folder
choice can end a waiting job, and a rejected catalog publication leaves a
verified edit available for retry. Once shutdown begins, new submissions
receive a retry message. A graceful shutdown lets the active
range or preview finish before releasing the worker socket. A folder change
blocks publication for the old grant. An already running decoder can still
occupy the editor until it finishes or reaches the preview time limit.
Canceling or expiring a reel picker restores the prior grant before the worker
updates the queue receipt. Opening another picker keeps retained receipts readable. Replacing or revoking
the folder grant ends access to those receipts. If a job fails,
check its status and the selected source before submitting it again. Up to
16 jobs can wait or run at once, up to 2,048 ranges across full batches.
Catalog-dependent jobs can occupy 15 of those slots, keeping one available for local editing.
Foreground media operations can report that the editor is busy. Status requests
and new queue submissions remain available during an inventory scan.
The Activity panel uses the default local
playback port 59381. With another port use the progress link or ask for status.

Open the preview link in the Mac chat. Ask, “Hold the opening shot two
seconds longer and cut the last interview answer.” Each revision returns
a new preview. If a preview is damaged, ask to render the same edit again.
Review and approve the replacement version before delivery. Once satisfied, say, “Deliver this version and open its
project in Final Cut.” Veetbot returns the local movie and editable XML links.
The movie uses the approved preview's exact bytes. Delivery waits for Veetbot’s private
analysis instance to close before sending the project to Final Cut. Other media
operations can continue during this wait.
There is no Final Cut Share click. The version's new library links to the originals or their local
constant-rate working files. Keep both in place through import and reconciliation. Final Cut resolves links when it opens the project.

To confirm the import, select the project in Final Cut, choose **File >
Export XML**, and save it. Tell Veetbot “Verify this version against my
Final Cut export” and choose that file in the Mac picker. An unconfirmed
import stays unconfirmed across retries. If the project never appeared,
check the version's library first, then manually open its `timeline.fcpxml`
once. A playable movie can be delivered even if the import is unconfirmed.

## Connect the editing Mac

Upgrade the editing Mac worker before enabling the matching tool server on
the API and interactive worker. The earlier Mac worker cannot accept queued
requests or read their receipts. For a rollback, stop submitting edits and collect available results.
Follow the worker downgrade procedure below before switching either component.
The current hosted project-table writer enforces the verified edit marker.
Before an older hosted release serves the same database, stop the receiver
and drain or stop every process with write access to its edit and cut tables,
including API workers, queued runs and importers. Keep project writes on a
compatible release, or disable owner records on every older service and keep
incompatible writers disconnected. Use a separate database for an older
release that needs write access. Re-enable writes against the original
records only when all writers enforce the marker.
On the Apple silicon editing Mac, install Final Cut Pro, FFmpeg with H.264
and AAC encoders, and the locked project environment. Prepare the local
speech and audiovisual models once, before opening personal footage.

```sh
brew install ffmpeg openai-whisper
uv sync --frozen
uv tool install --python 3.13 mlx-vlm==0.8.1
"$(brew --prefix openai-whisper)/libexec/bin/python" -c 'import whisper; whisper.load_model("base", device="cpu")'
uvx --from huggingface_hub hf download mlx-community/gemma-3n-E2B-it-4bit
```

Start the worker while signed in to the Mac. Pass the local snapshot
directory printed by the download command.

```sh
uv run python -m final_cut.worker serve --model /absolute/path/to/model/snapshot
```

The default state directory is `~/Library/Application Support/Veetbot/Edit`.
Its mode is 0700. The command socket is `editor.sock` inside it. Playback
binds to 127.0.0.1 on port 59381. Keep the worker running while editing or
playing links. To revoke access immediately from another terminal, run
`uv run python -m final_cut.worker revoke`. Prior version files stay on disk.

For a core running on this Mac, set `AGENT_FINAL_CUT_SOCKET` on the API
and interactive worker to the absolute path of that socket. For a hosted
core, provision a private remote directory accessible only to the Veetbot
service account and connect the Mac through the operator's authenticated
SSH connection. For example, with an authorized host alias and remote
directory already provisioned, run the following on the Mac.

```sh
ssh -NT -o ExitOnForwardFailure=yes \
  -R "/run/veetbot-editor/editor.sock:$HOME/Library/Application Support/Veetbot/Edit/editor.sock" \
  veetbot-editor
```

Set `AGENT_FINAL_CUT_SOCKET=/run/veetbot-editor/editor.sock` for those
two services. Restart them and open a new chat to pin the tool catalog.
Access to either socket grants the caller the authority of this paired owner.
Limit the hosted socket and its parent directory to the Veetbot service account.
When changing Macs, revoke the old folder grant and disconnect its tunnel
before restarting both services with the replacement socket.
The Mac editing worker is installed independently of the hosted services.
Automatic highlight reels require the matching Mac worker and hosted connector.
After installing the worker from the matching release, verify the pairing
from the hosted connector environment with its configured socket:

```sh
python -m final_cut.server --check-worker "$AGENT_FINAL_CUT_SOCKET"
```

The check verifies the protocol version and the worker’s highlight reel, stability and subject-sharpness capabilities. It can run without a selected folder and does not
open a picker or submit an edit. If an older Mac already supports background
jobs, Chat can verify that support with a read-only job lookup under the
current grant. Looking up an existing job receipt goes directly to the Mac,
even across a protocol change. A Mac that predates the queue needs a worker update. Keep
the editor state directory when upgrading to preserve the grant, coverage
and saved cuts. A failed connection check calls for checking the worker and
tunnel. If a reel loses its reply, Chat receives the grant and job handles to check its status before resubmitting. Resubmitting a render after a lost receipt can create another job.

Chat can read a large clip inventory in sections through the capture reader.
The Mac connector accepts inventory replies up to 1 MiB and reports an
oversized reply as an error. Reading inventory can finish a pending folder
choice. If that reply is lost, check the existing selection with inventory
before opening the picker again. A slow stream of bytes shares the same deadline
as the initial connection and any read retry.

No raw media travels through this connection. The Mac worker reclaims its
own stale socket on restart. If the SSH tunnel leaves a stale socket at
the remote end, confirm it has no listener before removing it and reconnecting.

### Pair the footage catalog receiver

Install the matching release on the editing Mac and server. The existing
editing socket carries chat submissions. Configure a separate, dedicated
SSH key on the editing Mac for catalog exchanges. Its server-side authorized
key must run the fixed receiver command. For the standard release layout,
the authorized key options are:

```text
restrict,command="/opt/veetbot/current/.venv/bin/python -m final_cut.catalog_store --env-file /etc/veetbot/footage-catalog.env"
```

Append the Mac’s public key to that entry. Give the receiver account read
access to a private environment file containing only `DATABASE_URL`,
`AGENT_RECORDS_ENABLED=1`, `AUTH_TENANT_ID` and `AUTH_PRINCIPAL_ID` for the
existing project-table owner. Configure a Mac SSH host alias for this key
and pin the server host key. For example, with alias `veetbot-footage`,
start the existing worker with the additional option
`--catalog-host veetbot-footage`. A read-only pairing check from the Mac is:

```sh
echo '{"table":"footage_sources","lookup":["00000000000000000000000000000000"]}' | ssh -T -oBatchMode=yes veetbot-footage footage-catalog
```

An empty JSON object means the receiver accepted the lookup and the key
was absent. Keep the worker and tunnel running through the job. After three unsuccessful connection attempts the job releases the media slot.
It retries in five minutes, so later jobs can proceed. A refused batch requires
checking the receiver configuration and project-table limits. After rendering,
the receipt retains the verified preview and exact unpublished rows. A permanent
refusal releases the queue slot and leaves a repair message in Activity.
After correcting the receiver, run the following from the installed worker
environment on the editing Mac, using the grant and job from its progress URL:

```sh
python -m final_cut.worker retry-publication --grant "$grant" --job "$job"
```

This requeues the same retained edit under its active folder grant and original
pairing. Repeating the command after success returns the completed status.
The Mac keeps an active grant's repair records separately from the 256 most
recent terminal receipts. It reserves space for up to 256 outstanding catalog
publications per grant. Restoring a mistaken pairing makes the original
publication eligible for repair again. If an ordinary folder picker interrupts
a verified publication, cancel the picker and let the chat collect the
cancellation with an inventory request. This restores the original grant.

If the worker restarted before collecting that ordinary picker, its pending
ticket survives. The worker keeps the fence because an independent local
picker can still own a ticket. Pause new submissions, finish any active reel
picker and confirm the old manual choice should be abandoned. Stop the Mac
worker and keep its launch agent stopped during recovery so a new request
cannot open a competing picker. Run `python -m final_cut.worker select` on
the Mac with the worker's usual state directory. Click **Cancel** in the new panel. The command
replaces the old ticket and reports “Folder selection was cancelled” after it
releases the new one. Choosing a folder would create a new grant. Canceling
preserves the previously recorded grant and cannot undo a revocation. Restart
the current worker with its original pairing before resuming submissions.

Use `retry-publication` for the parked edit. A completed catalog-only job
acknowledges its saved result automatically when the original grant becomes
available. A later pairing change does not prevent that local acknowledgment.
The Mac checks the active folder grant at each SSH dispatch. Revoking the
folder stops later dispatches. The server can finish committing a batch that
the Mac already sent, including any scene notes in that batch.
Stopping the worker preserves committed batches. Changing the configured
destination fences previously queued jobs. Give each receiver and catalog owner
a distinct SSH alias and key. Retire the old key and select the folder again
when changing owners. Reassigning an existing alias would preserve old grants. With the option omitted the worker
uses the existing Mac-only reel workflow.

## Supported footage and timing

Select up to 1,024 progressive, square-pixel SDR MOV, MP4 or M4V originals
with one video track, up to one aligned audio track and up to one million
frames per clip. The Mac checks presentation timestamps and the final frame's
display duration. Excerpts and movies contain one video and one audio track.
The editable timeline carries the source timecodes. The most common nominal
rate in the folder sets the editing grid. A clip already on that grid links directly to the original. For irregular
timing or another nominal rate, the Mac samples the source by presentation time
and creates a private, constant-rate MOV. If the working master does not yet
exist, inspection encodes only the requested frames and matching audio on the
editing grid. The scratch movie uses an FFmpeg file-size limit of 256 MiB or
one quarter of available space, whichever is smaller. The worker discards
it after extracting the range. Each folder grant can retain up to 2,048
excerpt ranges and 8 GiB of review files. At capacity, existing ranges
remain playable and available for recommendations. A new range that would
exceed the limit is discarded. Rendering a timeline retains the working MOV. That working file keeps
the source dimensions and natural sound, and starts at zero. The preview and
Final Cut both use it. Keep the working files and originals available for
existing projects. A rescan retains earlier cut ranges while their originals
are present and unchanged. If preparing several working files exceeds the
preview time limit, retry the cut to reuse completed copies. Each excerpt has a 270-second processing budget. A queued preview has up to one hour.
For a new rough cut, rechecking inventory, verifying coverage, and rendering
all use that same deadline.

The reader writes generation-bound records to a separate version-three index.
It can read the prior two index formats and leaves them intact for older
readers. Older readers can reopen the cuts they created with their own index.
Cuts using generation-bound handles require the current reader. A native
render rechecks its open source after encoding and reopens the selected
originals immediately before publishing. For older records it checks device,
inode, size and modification time. New records also check change time. Before a Mac worker downgrade, finish or cancel any open catalog folder picker
and let the current worker reconcile its pending ticket. Stop submissions.
Let healthy jobs finish. If a receiver outage or another failure prevents
progress, stop the worker with the jobs still queued. With the worker stopped,
run the current release's `python -m final_cut.worker cleanup-analysis` against
its original state directory. Confirm that its detached native analyzer has
exited before starting either older component, including with a separate state
directory. Retry cleanup if it cannot confirm exit. Inspect the stopped queue:

```sh
sqlite3 -readonly "$HOME/Library/Application Support/Veetbot/Edit/jobs.sqlite3" <<'SQL'
  SELECT job, status, stage FROM jobs
  WHERE status IN ('running', 'queued')
     OR json_type(CASE WHEN json_valid(result) THEN result ELSE '{}' END,
                  '$._catalog_publication') = 'object'
     OR job IN (SELECT job FROM pending_reel_previews);
SQL
```

Use the worker's configured state directory if it differs. For an in-place
downgrade the query must succeed and return no rows. To recover pending work,
restart the current release with the
original pairing and grant, finish outstanding jobs and use `retry-publication`
for parked edits. Stop the worker and repeat native cleanup and the queue check. An older worker can
overwrite a queued publication or prune a parked one. If a revoked grant or
unavailable receiver prevents recovery, retain the entire stopped state directory
privately with its grant intact and use a separate empty state directory for the older worker. Configure
its socket and tunnel together and select footage afresh. The retained state
can be reopened only by a compatible worker under its normal grant checks.
Before an older Mac worker resumes paired jobs, check the **server catalog** even
if the Mac will use an empty state directory. Pause catalog writes for the paired
owner while checking and switching workers. Using that owner’s `records.read_table`,
list the tables. Read every page of `footage_local_samples` and `footage_quality`
that exists, passing each returned `next` cursor as `after` until it is null.
Export the row keys as JSON arrays called `samples.json` and `quality.json`.
Use an empty array for a table confirmed absent from the listing. An incomplete
read cannot establish that a downgrade is safe. Run this check with the current
release’s Python:

```python
import json
from pathlib import Path
from final_cut.catalog_store import key

samples = set(json.loads(Path("samples.json").read_text()))
confirmed = json.loads(Path("quality.json").read_text())
pending = samples.difference(key("local-samples-v1", identity) for identity in confirmed)
print(f"{len(pending)} saved samples still need confirmation.")
raise SystemExit(bool(pending))
```

Resume paired jobs on the older worker only at zero. If any remain, keep the
current worker paired, run the affected folders with Final Cut analysis available,
and repeat the check. A changed original or analyzer revision produces a different
key. If the matching original and compatible analyzer are unavailable, the old
sample remains outstanding and blocks the paired downgrade. Keep the current
worker paired for that owner and preserve the sample and its corrections.

For an in-place downgrade with the queue clear, run the current
release's `python -m final_cut.worker revoke` with its usual state directory.
After revocation and successful cleanup, select the folder again. Revocation also clears pending reel tickets and makes screened versions
under the prior grant inaccessible to legacy revision code. Finish any revisions
to a screened parent with the current release before downgrading. The current
connector requires focus and stability support for every revision because the parent
lives on the Mac. During a mixed-version upgrade it asks for the matching worker,
including when the parent was created before focus screening.
Retain the Mac state and use this reader or later for
plans that reference conformed media. An older worker can use its legacy
index for cuts it created. A worker predating sample reuse treats a newer coverage
report as invalid and rebuilds its contact sheets. Keep the selected originals
readable and allow time for a full still-frame scan after rollback.

A timeline takes its dimensions from the opening shot. Other shots fit inside
that frame with their aspect ratio preserved. A cut uses at most 64 shots and
runs up to ten minutes.
A source range uses a zero-based first frame and an exclusive end frame.
Media without an audio track contributes silence. Source timecode is
added when writing FCPXML. The worker validates version 1.10 against the
DTD bundled with Final Cut. Excerpts include up to 15 seconds of audio
and eight labeled frames. More excerpts can inspect a longer clip.

The repeatable timing fixture generates three synthetic 29.97 fps sources
with drop-frame timecode, visible frame codes and distinct timed audio
cues. Generate them in a new folder using `uv run python
scripts/final_cut_fixture.py generate "/absolute/new/folder"`. After editing
those sources, run `uv run python scripts/final_cut_fixture.py verify
"/absolute/version/directory/movie.mp4"` to check the encoded frame identities
and cue windows against the saved plan.

## Tested Mac workflow

In a native Veetbot Mac chat connected to an isolated development backend,
the assistant inspected audiovisual excerpts from all three synthetic originals.
Its rough cut used 599 frames at 30000/1001 fps. A second chat message asked
to shorten only the end of the opener by 15 frames and deliver the revision.
The earlier cut remained playable. The new cut had 584 frames. Final Cut Pro
13.0 opened the new library and displayed Take 3, Take 1 and Take 2 on the
timeline. Its own XML export resolved all three original files and matched
each source range, timeline offset and the total duration. Decoding the
delivered movie matched all 584 visible frame codes and 360 audio cue windows.
This verifies the editing and delivery path. These synthetic takes use similar
motion, so they do not establish the quality of creative ranking on real footage.
