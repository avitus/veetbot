# ADR-0400. Diagnose service failures and verify repairs at their callers

Proposed. The owner requested broader automatic diagnosis, tested repairs and
verification of publication on the GitHub review branch. This extends
ADRs 0366, 0372 and 0373. No milestone gate moves.

## Decision

Scan structured errors, including records without fingerprints. Keep the
journal budget, release check and owner join. Read fingerprinted run errors
first. Use the remaining time, record and byte allowance for other errors.
If this supplemental read fails, report the failure and keep the completed
run sample available for investigation. Even at the byte limit, check
diagnostics and exit status before reporting a truncated sample.
When a service has no run, count
only a fixed category and alert the configured operator once per release and
category. Discard the message, identifiers and frames. These observations cannot
authorize repair. A pool connection reclaimed during garbage collection merits
an error even when the driver emits no exception. Remove the connection
representation before rendering the record.

Use structured call paths to distinguish remote execution refusal, widget
preparation, projection deadlock during checkpoint load and checkpoint write
conflict. For unsupported locations, identify the enclosing released function
and operation when possible. Do not send unsupported code to the provider.
Keep both the diagnosis and the verification disposition in the owner receipt.

The tool probes run the real remote error decoder or builder verdict against
synthetic responses. The model supplies a behavioral regression within that
probe and, only after it fails at the recorded line, a typed failure return.
Validate both syntax trees against the expected behavior. Keep the operation
and its guard intact, preserve the error log and never retry a rejected script
or workspace read. Widget preparation may report a retryable builder outage.
A reconstructed response tests how Veetbot handles failure. It cannot prove
why the upstream service returned that response.

For a PostgreSQL deadlock while reading a leased run's checkpoint, exercise
the executor with two failed transactions. The reviewed edit retries the initial
load once in a new transaction before running tools. If the retry fails,
even with a different database error, lease recovery must handle the run.
Finalizing from an uninitialized version
would cause another conflict. A write conflict alone never authorizes a retry
or a change to version checks.

After updating the branch, maintenance reads the branch and verifies the
expected commit, case trailer and both blobs before reporting success. A
missing confirmation enters read-only reconciliation.

The existing branch publisher may record an equivalent repair without a write
when the source blob and mode and a regular incident regression match the
verified draft. A different case may own the regression. A collision at this
case's path takes precedence. Record the observed head, tell the owner that
no new commit was needed and preserve the lost-response rules. Human review
and promotion remain separate.

## Verification

The journal, incident repair, GitHub publisher and PostgreSQL investigation
suites cover these decisions. Release-specific offline replays verify failure
handling. Live delivery requires a production publication receipt and matching
GitHub commit. A sandbox rehearsal cannot establish that the production GitHub
App has completed a write.
