# ADR-0360: Install a shared skill folder for general chats

- Status: Proposed
- Date: 2026-11-28
- Extends ADR-0030, ADR-0044 and the CLI contract in Section 17.

The owner wants to keep one procedure per folder in Git and choose when
Veetbot starts using an update. The operator CLI reads one local package,
requires the configured principal's `skill.write` scope, and installs it
under the tenant's operator identity. The existing validator and archive
store handle the full directory. Identical contents at the active head reuse
the revision under the repository lock.

The optional `--enable` records a floating reference for the owner in the
same transaction. On opening a general chat, the service combines these
references in activation order with the deployed agent's configured skills.
Configured pins take precedence. The resulting agent version includes that
selection and the chosen chat model. Sessions retain their exact revision and
archive hash. The usual catalog limits apply. Clients sharing the deployment
see the same selection. Each independent deployment imports its own copy.
