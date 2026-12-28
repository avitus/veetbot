# ADR-0397. An explicit MagicPath request covers discovery and private drafts

- Status: Proposed following the owner's direction on 2026-12-27.
- Amends ADR-0358 and ADR-0363 under engineering plan section 9.3.

An owner who asked for a redesign had to approve two component searches and
a page of project results separately. MagicPath classifies the entire
connection as capable of writes. The prior read rule covered only project
discovery without arguments and a canvas read by ID.

Use the authenticated owner's current, direct instruction naming MagicPath
as authority for the following calls in that interactive run. Require the
official signed-in endpoint, the owner's login predating the request, the
exact remote method and pinned catalog, and the ordinary owner authorization
checks. The new authority ends with the next owner message or after two hours.
Bind each new call to the admitting message, its deadline, the sign-in
and the catalog through dispatch, including after reconnect or
authentication recovery. Order each handoff against session admission.
A queued owner follow-up also withdraws the call. Lock the sign-in
against Settings withdrawal while the client accepts the connection and
a copy of the arguments. Then check expiry again and start transport
I/O after commit. A replacement sign-in
cannot authorize a call through the previous account's client.

- Allow project pagination, selection, project, component, image and canvas
  lookups with bounded arguments. Search terms must come from the request.
  Keep project discovery available. Limit targeted reads to the requested
  project and the draft binding when present. Match the full project name
  against an unfiltered project listing. This includes a name used directly
  in an instruction such as "Redesign Apollo in MagicPath." A partial page,
  multiple matches or an unresolved name requires approval. Require a
  matching total or an explicit end of pagination even at the default limit.
  A literal candidate seen on any partial page or in a project lookup
  blocks the generic fallback. A complete listing must confirm the same
  name and ID. Disappearing names and reassigned names require approval.
  Consider the literal name as well as the name without an article or
  trailing "project". If those identify different projects, ask for approval.
  Preserve words inside a name such as "Project Management" and check
  both readings of a name ending in a phrase such as "in MagicPath".
  Check literal matches before treating a phrase as generic or as an
  object reference. Include both "Me Apollo" and "Apollo" for "Show me
  Apollo". Preserve both readings even when "please" precedes or follows
  the service name, including punctuation at either boundary. The
  exclamation point in "Ship It!, please" can belong to the name. For new
  reads and drafts these endings require a complete catalog even when
  the shorter wording appears generic. A qualifier such as "a layout for Apollo" specifies
  a destination. When the owner already identified the PR panel, a
  layout "for pull requests" can describe its contents. Check catalog
  matches first. Do not generalize this to arbitrary matching initials.
  An explicit project ID alone or with numeric object IDs needs no name
  lookup. For an ID embedded in prose, require a complete listing to rule out a
  competing literal name. An unresolved or conflicting project reference
  requires approval. A direct search can precede discovery
  but cannot bypass a discovered project scope.
  A generic reference such as "my project" or "my canvas" specifies no target. Without
  a specified project, new project reads need a project discovered in this
  run. Preserve the earlier basic canvas read when no target was specified,
  including questions about the owner's project activity log, timeline
  or who made changes to an unnamed project, including a time limit on
  the activity. Check possible literal names against catalog evidence
  before treating a phrase such as "in Yesterday" as a time limit.
  This includes passive questions such as "When was my project last
  updated by a collaborator?" Keep the original destination and each
  possible name before removing a time, actor or activity. Conflicting
  readings require approval.
  A possessive such as "my project's" separates the unnamed project
  from its details. A role qualifier such as "permissions for collaborators"
  describes the audience. An additional project reference still needs resolution.
  Recognize detail nouns and their modifiers. An unknown phrase after
  "my project" can name a project even in lowercase and requires resolution.
  An unscoped search or selection cannot establish a scoped result.
  Require component and image IDs from matching successful listings or
  searches in this run, with the requested revision on the same component.
  Once scoped, require discovery calls themselves to specify that project.
  Check image and component identifiers independently in combined requests.
- For a design instruction, allow new shapes and new component sessions in
  one project. A successful project lookup in this run must show a personal
  project with sharing, public listing and library status all off. Bind the
  project on the first draft operation. Check the latest available project
  evidence again at submission, including listings wrapped in a projects
  object. MagicPath can change sharing between calls.
- A new component's inline files must target a session returned by a successful
  creation in this run. Build checks must match a returned job. Keep the
  normal content checks and require ordinary approval for unrecognized
  arguments, other destinations, existing component edits or file deletions.
  Check the tools used in the turn and run. Allow these MagicPath methods,
  Cockpit reads and sandbox scripts. Compaction, attachments and untrusted
  content from earlier turns require review for draft writes. A project
  lookup in the current turn can still establish the private destination.
- Each draft write consumes an owner request receipt under session admission,
  with the existing 25-operation limit. Keep denials, explicit review flags,
  the ordinary approval path and the original four-method card unchanged.

The instruction and disclosure checks are conservative heuristics. A
qualifier or a search term supplied by a tool can still require review.
The scripted provider in `tests/gates/test_magicpath_owner_request.py`
checks both dispatch counts and authorization evidence. No existing
approval is resolved by this change.
