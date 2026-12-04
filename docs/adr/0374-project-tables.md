# ADR-0374. Store working project catalogs in PostgreSQL

- Status: Owner requested implementation
- Date: 2026-12-04

When a project needs a collection that the owner will query, correct or reuse,
the general chat agent can choose a named PostgreSQL table. An explicit request
to store clip metadata in the database should produce a committed write and a
read-back. Unknown source fields stay unknown. Footage and contact sheets keep
the Mac connector's existing sharing rules.

The first write creates an actual relation in a dedicated project-data schema.
The private table name combines a server-derived owner namespace and a short
catalog name. Rows have stable text keys, revisions and sparse JSONB fields.
A batch commits atomically. Repeating the same fields is harmless. Changing
existing data requires the observed row revision. Chat can list its own
tables and page or retrieve their rows across sessions. Database credentials,
SQL and application tables stay outside the tool interface.

These PostgreSQL tools extend the enabled owner-records installation. They
require the matching records scope and the configured owner's interactive
principal. Private writes follow the tool approval pipeline. A trusted owner
turn covers a routine write. A direct instruction such as “Store the clip metadata in the database”
covers new rows from outside sources. Other writes after outside content
enter the ordinary approval flow. Reads return untrusted data.
