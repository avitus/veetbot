# Contract tests

Each port added under `agent_core.ports` must add its shared adapter contract
here. The Milestone 0 structural gate rejects a port without one. A port with
multiple shipped implementations must enumerate them in its contract module and
run the shared invariants against every subject. The memory-candidate extractor
contract is the reference pattern: its subject list comes from the authoritative
production-package census, not a second list maintained by the test.

A subject that needs PostgreSQL runs in the integration partition. Write the
invariants as functions that take the port, run the in-memory subject here, and
run the same functions against the PostgreSQL adapter from a module under
`tests/integration`. `tests/integration/test_repository_contracts_postgres.py`
holds the subjects that have no milestone module of their own. A port whose
only adapter needs PostgreSQL, such as the run queue, keeps its functions here
and runs them there.

Gate modules under `tests/gates` call some of these tests by name. Search the
repository before renaming or removing one.
