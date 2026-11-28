# ADR-0361: Manage skill packages from owner feedback

- Status: Proposed
- Date: 2026-11-28
- Extends ADR-0030, ADR-0052 and ADR-0360.

Store the configured owner's working packages in a persistent server directory,
one folder per skill. Clients connected to this deployment share the files.
The operator can back up the directory privately. Serving and changing a
skill require no Git credentials or application deployment.

With this directory configured, the installer creates a managed package.
The owner can also create, patch, replace or archive one through the existing
foreground skill authoring approval. Changes retain invocation provenance.
The managed source accepts manual imports and has external-untrusted content
trust. Existing operator and builtin identities keep their ownership.

Serialize changes across processes using a lock on the private directory.
Stage the validated package with a receipt for its database revision before
committing the transaction. The next library access completes any interrupted
directory swap whose receipt matches a committed revision, and discards a
rolled-back swap. A manual file edit is imported before an approved change
compares revisions. New general chats select the owner's enabled revisions.
Old sessions continue reading immutable archives. Background reviews retain
their existing authoring boundary.
