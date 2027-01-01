# ADR-0406. Choose access for each Mac folder

- Status: Proposed
- Date: 2026-12-31

The owner requested read, write and admin access for selected folders. This
extends [ADR-0356](0356-mac-folder-access.md). Existing bookmarks retain
their original top-level write-only permission until the owner changes it.

## Decision

Keep the bookmarks and absolute paths on the Mac. Register up to eight
independent folders per Mac, each identified by a random suffix shared by
its tools. The Mac shows the last eight digits beside the path. A root
listing returns the folder name so the agent can identify the right grant.
Changing a level replaces only that grant's identity. Account changes clear
the selections. The app checks the current grant before each operation.

Read exposes listing and file reads. Write adds atomic file creation and
replacement. Admin adds directory creation, moves without replacement and
nonrecursive deletion. The existing external-delete approval rule covers
every Admin operation. No level permits command execution, changes to
permissions, or changing the grants themselves.

Each path is relative to an open directory descriptor. The Mac rejects hidden
components, parent traversal and symbolic links. It refuses to read a regular
file with multiple hard links. The existing durable claim covers all changes,
including moves and deletes. A read needs no local journal of file contents.

The result endpoint accepts at most 65,536 UTF-8 bytes of output on a successful
read against a live grant. The first response is stored with the invocation
and reaches the requesting run as untrusted content. Acknowledgements and
notifications omit the data. The database migration extends registration and
adds a nullable output column. Downgrade requires compatible registrations and
refuses to discard stored read results.

## Verification

The Mac package tests exercise temporary directories, grants, links, nested
operations and replay. Device tool, API and PostgreSQL tests cover capability
routing, result validation, revocation and persistence. Live use remains
unverified.
