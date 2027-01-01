# Resilience tests

The tool crash-recovery decision table lives here; other crash, retry and
fencing tests live in `tests/integration`. Everything here carries the
`integration` marker and runs with the PostgreSQL integration partition.
