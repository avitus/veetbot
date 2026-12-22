# ADR-0378. Recover individual excerpt reviews within the reel job

Status: Proposed, 2026-12-11.

[ADR-0359](0359-mac-final-cut-editing.md) ends an automatic reel when an excerpt
review leaves a gap. A range in a production reel succeeded on a later attempt
after the original job had already stopped. Restarting the entire reel made the
owner repeat work to recover one range.

Change the response to an individual review gap. The existing reel job retries
a timeout once with a fresh budget for that range and reports any remaining
gap before ranking the available evidence. The worker may screen additional
candidates within its existing limits. Selection still requires a successful
audiovisual review and containment in the eligible ranges. An exhausted pool
with no reviewed material ends with a failure reason. Folder changes, shutdown
and the existing duration and screening rules keep their current behavior.

The retry runs inside the queued job under its original folder grant. Each
foreground excerpt operation retains its own time limit. Activity records the
number of retried and skipped ranges so the owner can see what happened.
