---
title: Client Modes and Email Experience
status: design
canonical: true
---

# Client modes and the email experience

The owner approved this design and authorized implementation as **Milestone 26**
on 2026-09-11, including USD 20 per UTC day and USD 200 per rolling thirty days
for aggregate automatic email work. This canonical mechanism expands the
engineering plan's Milestone 26 under [ADR-0092](../adr/0092-client-modes-and-email-experience.md).
It is an independent parallel workstream; the verified ceiling remains Milestone
14. Gate registration alone is not implementation evidence.

## 1. Product decision

Email mode is a focused interface to the same Veetbot. Chat and Email share the
owner's identity, agent, persona, memories, learned preferences, policy, and
execution infrastructure. A mode selects the interface and relevant task
context; it does not select a separate assistant or memory namespace.

The owner's confirmed requirements are:

| Area | Requirement |
| --- | --- |
| Clients | Launch together on iPhone, iPad, and Mac. No terminal-client feature work. |
| Accounts | Use the existing personal and work Gmail integrations. |
| Retrieval | Start when Email mode opens and refresh automatically while it is active. |
| Attention | Keep the priority list short and optimize for a very high signal-to-noise ratio. |
| Drafts | Prepare a response when relevant; edit and send inside Veetbot; explicitly approve every send. |
| Learning | Use received and Sent email within the latest ninety days for now (ADR-0096). |
| Memory | Share useful learning and memories across both accounts and Chat. |
| Important relationships | Regular reply partners, close collaborators, portfolio founders/CEOs, founders/CEOs of prospective investments, fellow portfolio board members, and venture investors. |

The approved defaults below govern implementation. They are not claims that
existing behavior already satisfies this design; changing a requirement needs
explicit owner approval rather than an implementation-driven relaxation.

## 2. The experience

### Mode navigation

Add a persistent Chat / Email selector. On iPhone, Email uses a list-to-thread
navigation flow. Mac and regular-width iPad use a list and detail layout, with
the draft visible alongside or below its source conversation. Preserve the
deployment floors ADR-0211 sets and the adaptive layouts.

Switching modes preserves the active Chat run, unsent chat text, selected mail,
and unsent email edits. Entering Email selects Important (owner request,
2026-11-10); choosing another collection while already in Email remains supported.
Returning to an already selected Important list preserves its scroll position
and refreshes its loaded rows in place (ADR-0234). Memory,
Persona, Schedules, and Settings remain global. Adding a future mode requires a small mode descriptor and a
presentation module; this feature does not build a dynamic plugin system.

### Priority inbox

The priority view combines both accounts. Important shows the total number of
qualifying threads and initially loads up to 100. Important is the initial
collection and the default on each switch into Email; this supersedes
ADR-0231's Inbox default. On every device every list, Inbox, Needs you, Handled,
Important, Other mail and search results alike, loads up to 100 threads per
page and scrolls (ADR-0303, ADR-0326). Account badges and an account filter identify the source
of each conversation. Inbox omits threads whose effective priority is below 0.1,
except an expedited arrival still awaiting its full assessment (ADR-0355);
Needs you still lists low-ranked reply requests (owner-requested, ADR-0329).

Each row shows the correspondent, subject, a concise statement of what needs
attention, and a state such as Needs reply, Draft ready, or For your attention.
The correspondent is the sender's display name when the address carries one and
the address only otherwise, each person once; the state is a short chip. An
expandable explanation in the conversation gives the strongest supported
reasons for inclusion; the row does not repeat it (ADR-0234).
Numeric ranking scores and internal model details stay out of the main flow.

Only threads that meet the relevance threshold appear in Important.
The Mail navigation lists Important above Inbox, then Needs you and Handled,
on Mac and regular-width iPad; iPhone and compact layouts use the same order
in scrolling filter pills. More begins with Suspected spam, then Subscriptions.
Important selects the existing `priority` view directly. Searching Important
stays within that view. Suspected spam lists flagged Inbox threads only,
excluding cleared flags and mail already in Gmail Spam; it changes no labels.
Both counts cover the authorized account and search before pagination, and
remain absent when an older server omits them.
Switching between previously loaded, unsearched Inbox and Important lists
shows the last successful rows and pagination immediately, then refreshes in
place. Keep at most two in-memory snapshots of up to 1,000 rows each; never
persist them to disk. Account or search changes, connection replacement,
revoked read access, and local mailbox or importance mutations invalidate
these snapshots. A thread read that discovers changed Inbox, Spam or handled
state from another device also invalidates them. A failed background read retains
the visible cached list
with the existing error indication. A collection without a snapshot still
loads from the server; obsolete switch responses cannot replace the active list.
Scrolling near the end of any list fetches the next page automatically. On
the Mac there is no More button; on touch one appears only to retry a page
that failed to load (ADR-0326). Refresh preserves the visible thread and
the selected conversation independently, in every Mac list.
It can fetch later pages to retain an eligible displaced thread, but does not
chase an anchor its known state has taken out of the list: handled for
Important and Needs you, not handled for Handled, archived or in Spam for
Inbox and its collections. The search reads at most five pages past the rows
on screen, then keeps the rows without restoring the position (ADR-0303).
Find
mail and Review other mail make false negatives discoverable without cluttering
the default list. Rows are ordered by each conversation's latest activity,
newest first, whatever ranking selected them; ties keep the server's order
(owner-requested, 2026-10-21, ADR-0234). The rank selects the rows of
Important, Other mail and search results; Inbox, Needs you, Handled and
Suspected spam page by latest activity, so their first page is the newest
mail rather than Important's top-ranked conversations (ADR-0326). On foreground refresh, surviving rows
stay, new qualifying threads appear automatically in that order, and a
conversation with new mail moves up. Preserve the open conversation and unsent
edits; no reveal action or automatic scroll is required. Use a subtle insertion
and move animation, disabled when Reduce Motion is enabled. This owner-approved
behavior (2026-10-03) replaces the new-mail announcement button.

Viewing a thread does not automatically mark it read in Gmail. On servers
advertising archive support, the checkbox on each row and in thread detail
means **Archive in Gmail**. Checking it removes `INBOX` from that conversation
in its originating account; unchecking an archived conversation explicitly
moves it back to the same account's Inbox. The clearly labelled gesture supplies
single-action owner consent under ADR-0095. Remove the row immediately while
the archive request and durable operation finish asynchronously. Normal progress
and successful completion are silent; other rows remain actionable. Collection
counts and list totals stay visible meanwhile, each reduced by the hidden
conversation it counted as it stood for that read (its status is read with each read of the counts; if it changed in between, a count is off by one until the next refresh), and return to the confirmed value if the row is
restored. Keep the
last confirmed mailbox state separate from this optimistic presentation, retain
draft edits, and restore the row with an actionable error if admission, status
retrieval, or execution fails or the outcome is uncertain. Archiving the open
conversation, from its row or its detail, immediately clears that detail and
opens the next visible conversation in the current list order, falling back to
the previous conversation at the end of the list or an empty pane when none
remain. Loading the next conversation does not wait for archive admission or
completion. A later archive failure restores its row without replacing the
owner's new selection. Archiving another row and move-to-Inbox keep the selection.
Projection refreshes must not resurrect a pending row; reopening Email resumes
status reads without another archive request. Preserve unread state,
other labels, and importance feedback. New correspondence is assessed again.
After a confirmed reply, the thread leaves Needs reply unless another
unanswered request remains.

**What the counts guarantee while an archive is pending.** The five sidebar
counts and the total of the list on screen are lowered by what the server's
numbers held of each hidden conversation, each count by the server's own rule
for it. Other mail is totalled as everything not Important and a search of all
mail as everything that matches; the other lists are totalled as they are
counted. A conversation comes off each number once. Numbers are shown with
what the same read says of each hidden conversation: its row in the response
that carried the numbers, or its own status read after them. When an archive
starts and the numbers on screen hold nothing for that conversation (an
archive from the reader while its row is not in the list shown, a row from an
earlier page, or an archive begun on another device), the client lowers the
numbers at once by the copy it has in hand and asks for the list again. That
read replaces the provisional copy with the conversation's row or its status;
if the read fails or is replaced, the provisional copy stands until the next
refresh. A list kept for quick return comes back with the membership its
numbers had. Once Gmail confirms, the conversation leaves the lists that no
longer hold it before its hide is lifted, and the numbers stay lowered until
the next read; Other mail and search still list archived mail, so there the
row comes back.

These numbers are eventually consistent, by the owner's decision of
2026-11-21. The numbers and a conversation's status come from separate
requests, so a conversation that changes between the two, or is hidden while a
refresh is reading statuses, is counted as last read and is right again at the
next refresh. The client decides which numbers hold a conversation by its own
copy of the server's rules (the Important and Inbox thresholds, Needs you,
Handled, Suspected spam, Other mail, the account filter and the search match),
so a server rule that changes first makes the adjustment wrong for as long as
an archive is pending. A list row does not say that it is an expedited arrival
awaiting assessment, so the client applies the Inbox threshold alone to such a
row and its Inbox number is wrong in the same way until the next refresh
(ADR-0355). A number may therefore be off by one per hidden
conversation for a moment. Making it exact would need a list response that
says, with its numbers, which of them hold each conversation that has a
pending archive; that is not planned, and the client adds no further machinery
to make the numbers exact in between.

Legacy clients' **Mark handled** command remains a local, reversible dismissal
of that source revision. It does not archive Gmail and is not evidence that a
thread is archived. New clients must not silently substitute this command when
the server or selected account lacks archive support.

The approved A2 collection controls add **Inbox**, **Needs you**, and **Handled**.
Inbox contains cached threads still in Gmail's Inbox whose effective priority is at least 0.1 (ADR-0329), plus expedited arrivals awaiting full assessment under ADR-0355; Needs you contains
Inbox threads, whatever their priority, with a current reply-needed assessment and no current-revision dismissal;
Handled contains Inbox threads whose dismissed revision equals their source
revision. Counts cover all authorized, retained cached threads matching the
account and search, before pagination, and do not claim a complete Gmail census.
New source revisions reopen handled attention. Archive remains its explicitly
labelled Gmail action; the separate Mark handled/Undo handled control uses the
reversible attention command and changes no Gmail labels. Collection changes
preserve open content and unsaved draft text.

Freshness is shown per account. A failed or unfinished scan says so. The UI
must not equate an incomplete scan or model failure with an empty priority inbox.

### Thread, feedback, and reply

Thread detail contains the original messages, a grounded summary, any request
or deadline, the importance explanation, and an editable draft when one is
appropriate. Render sanitized text initially; external images load only after an
explicit **Load images** press in the Mac reader (ADR-0304). Known hidden and tiny
tracking images and active HTML remain excluded. Show attachment metadata and the fact that an
attachment was not read. Draft research retrieves required materials before
asking for missing information (ADR-0317); it never claims to have reviewed
unread contents. Each attachment offers Save, storing a copy in the thread's chat
([ADR-0296](../adr/0296-save-email-attachments-to-the-chat.md)).

The reading view derives inert Markdown from each retained message on the scoped
thread read, after source retention is enforced. It removes invisible preheader
padding and recognizable promotional controls, collapses a forwarded envelope to
its source attribution, embeds source URLs as labeled links, and restores article
headings and paragraph flow. A retained HTML alternative supplies the reading
structure when it represents source prose, with plain-text paragraphs absent
from it preserved where they stood: after the HTML paragraph holding the last
plain paragraph before them that the HTML has, and before the HTML only when none
comes first. So quoted history or a signature that the plain part words
differently stays below the writer's note, and the note opens the message, as
the brief's latest point needs. A paragraph is absent when one of its lines has
words the HTML lacks, so a reply's quoted history is not judged missing for a
repeat the plain reader showed once. A link the plain reader could label only by
its host is present when the HTML links the same destination, and a list number
the HTML shows as a bullet is not a word. An unrelated image/footer alternative
leaves the text reader intact.
Rectangular tables with at least two rows and columns become inert Markdown
tables; the first row is the heading. Column spans keep their text in the first
column and reserve empty cells for the rest. Layout wrappers, row spans and
irregular tables retain their prose rather than inventing a grid. Explicit HTML
advertisements and hidden/active HTML are omitted; ambiguous prose, author attribution, substantive disclosures, and
postscripts remain. No link is fetched or resolved during cleanup. Only the
reader makes a link, from an HTML anchor or a source URL whose destination it
checked: brackets, angle brackets and backslashes in the sender's own text are
escaped, so that text cannot author a Markdown link, image or markup, while its
emphasis and lists still format.

A mailer's plain-text part gets the same treatment at every quote level. A
`text <url>` target links the word before it, unless that word is shaped like an
address other than the destination, which then stays plain beside a link naming
the real host. A phone number's percent-encoded target is removed. A line the
mailer wrapped rejoins its sentence, judged by whether the next word would have
fit within 70 columns; a line the writer ended keeps its break as a Markdown hard
break, so a signature stays a stack of lines and a short answer stays two answers.
A message containing a code fence keeps its lines as they are, apart from a signature outside the fence, and rejoining wrapped lines joins no line of an indented code block to another. A block of three or
more lines that repeats an earlier block of the same message, however it wrapped,
is shown once, which is how a signature quoted at every level appears; a repeat that
is a code block stays. No other prose is removed for repeating.

A sender's signature is left out of the reading text, at every quote level, and
stays in the retained body that **Show original** shows and that People and
memory formation read. Three signs identify one, and nothing else does:

- The mailer's own mark in the HTML: Gmail's `gmail_signature` and
  `gmail_signature_prefix` classes or `data-smartmail="gmail_signature"`, and the
  `Signature`, `ms-outlook-mobile-signature` and `AppleMailSignature` ids.
- In a plain-text part, a `-- ` delimiter line and the unbroken lines under it,
  at most 12, when only blank lines, the end of that quote level, or the reply or
  forward it was written above follow. This also removes a mailing-list footer written the same way. A delimiter with more of the message
  below it stays, and so does one inside a code block. Of a removed block only a postscript line is kept; a disclaimer or other sentence there goes.
- In the writer's own text, a line that is exactly the sender's display name of two or more words, with the lines under it, when those lines
  run to the end of the text or to the reply or forward below. Each must be at most 100 characters, there are at most 12, and none is a
  postscript, a sentence of more than eight words, a line of code or a table row. The name alone is a sign-off and stays. So does a name inside
  a list, wherever in it: a bulleted line, or a line under one that introduces a list (ending in a colon, a short label such as `Cc:`, a bold
  line or a heading) until a finished sentence, a closing such as "Best,", a `--` rule or a quote ends it. So does a name inside a code block,
  which is an example: a fenced block, closed or not, or an indented one, as ADR-0336 defines it from the text as written (below).

The comparison of the two alternatives above uses the HTML with its signature, so
the plain part's copy is never preserved as missing prose.

An indented code block is lines set four columns or a tab in from the text's own margin, under a blank line or a line ending in a colon.
An indented line that continues a paragraph, stands under a list item, is quoted or follows a reply or forward header is not code, and
neither is `<pre>` in HTML. People reads the third sign's block from the retained plain body to update a known sender's contact details
([ADR-0336](../adr/0336-sender-signatures-update-people-contact-details.md)); the rule and its limits are in
[people-and-relationships.md](people-and-relationships.md#contact-details-from-a-senders-signature).

Native text renders the result across the available Mac reader width, keeping
its edge padding; iPhone and iPad retain their bounded reading width. External
HTTP(S) links open only by a user gesture, with a **Show original** toggle for
the unchanged retained body. Quoted history folds behind **Show earlier replies**
when the message has text of its own above it and the history starts one of four
ways: an `On … wrote:` line followed only by quoted blocks; an Outlook header
block, a paragraph that begins `From:` and continues with a `Sent:` or `Date:`
line and a `To:` or `Subject:` line; a `-----Original Message-----` line; or an
unquoted `On … wrote:` line that names an address, or a clock time on a date. A reply written below a Gmail quote, a message
that is all quote, and a quote the writer introduced some other way stay in view.
Only English attributions and header words are recognized
([ADR-0301](../adr/0301-email-threads-read-as-conversations.md)).

The Mac image reader (ADR-0304) uses a separate `reader_image_body` projection
with server-authored image indices in message order. Presentation HTML, with or
without images, up to 64 KiB per message, is retained as `reader_html` only by the application Gmail
sync path, excluded from model evidence and content identity, and expires and
is erased with the body. The ordinary Gmail tool's text body is unchanged.
The scoped `POST /v1/email/threads/{id}/images` accepts `message_id` and `index`
(0 through 19), never a URL. After source retention and ownership checks it
fetches that reference through the credential-free, DNS-pinned public image
reader and returns a bounded JPEG with `private, no-store`. No thread read
fetches an image. The Mac asks once per visible message, explains that loading
may disclose an open, and offers explicit retry on failure. It discards late
results after the source or connection changes. CID attachments and GIFs remain
unsupported; previously retained mail gains images on its next source read.

A thread of two or more messages reads as a conversation (ADR-0301). Each message
is a bubble: the owner's own mail (only messages marked `direction: sent`) on
the right; any other mail claiming the owner's address on the left under the
raw address with a warning that it is not in the owner's sent mail; and
everyone else's on the left under an initials avatar and name, with day
dividers. A bubble shows the message's own words. Its
quoted history folds by the rule above, and trailing paragraphs repeated in the
same writer's other messages fold too (sign-offs and signatures), as does a
trailing confidentiality disclaimer and a forwarded copy below the writer's note.
**Show full email** opens the whole reading text. The audience of a message is
its sender, To, Cc and the owner. The thread's everyone is the union of the
audiences of messages that left nobody out, so a person reached only through a
side conversation never joins it. A message that leaves out part of everyone
starts a side conversation: an
amber marker names who it was addressed to and who it was not, and each of its
bubbles carries an "Addressed to" line; none claims who can see it, and a caveat
says Bcc recipients and mailing-list members are not shown. Markers also say who added whom and when the thread
returns to everyone. Bcc and mailing-list members are invisible to this rule. A message
without reader text shows its raw body as typed, never as Markdown.
Chips above the conversation name each writer with a count and fade the other
writers' messages when pressed; the people only copied are counted in one line.

A thread is complex when three or more people wrote and it has a side
conversation or at least eight messages. A complex thread opens on **Brief**,
with a Conversation | Brief switch. The brief shows Veetbot's summary, each
writer's latest point (the first non-greeting paragraph of their latest message,
verbatim), the side conversations and who is not in each, every file sent with
its sender, and the people only copied. Pressing a side conversation opens
Conversation filtered to it. A thread of one message keeps the prose reader.

The conversation and the brief are presentation as well: they make no model
call, store nothing and change no route. Their stances and figures in play,
drawn on the design, would need a model and a decision of their own.

This is presentation, not a summary or rewrite: it makes no model call,
stores no extra body copy, and never replaces drafting or memory evidence. The
additive `reader_body` message field is absent on older servers; clients then show
the original text. Source incompleteness and attachment notices remain visible in
both views. Formatting cannot recover links or structure already lost during
provider normalization.

Feedback offers Important and Less important, with an optional target: this
thread, this person, or this kind of content. Needs reply / No reply needed is a
separate judgment. Natural-language feedback such as “Her board updates matter,
but not the newsletter” reaches the same learning service from Email or Chat.
Show the interpreted change, its scope, and Undo. Ask a focused question only
when a natural-language instruction cannot be assigned a safe, clear scope.

Discuss in Chat opens the ordinary session associated with that thread. It
carries the selected thread and draft references into the conversation, uses
the same memories, and returns to the same Email state. Merely browsing Email
does not replace the owner's previously selected Chat conversation.
The owner can manually file that discussion in a Chat folder, including an
existing discussion made visible by an owner message, while preserving its
thread and draft association. Draft-only email sessions remain ineligible;
the folder proposal pass still excludes email-linked sessions (ADR-0184).

Existing content-free approval notifications and pending-action recovery use
the server-owned thread/session association to open the correct Email draft,
including after a cold launch. Resolving an approval on another device updates
both modes without discarding unsaved input. No mail content is added to push.
An operational send alert opens its reply thread. Other operational email alerts open
the Email list. Both preserve unsaved drafts and keep the session out of Chat history.
Approval and question alerts retain their existing resolution paths.

## 3. Retrieval and historical learning

### Active use, not a mailbox monitor

Refresh immediately on entry to Email and on foreground return while Email is
selected; refresh every **60 seconds** while visible, with manual refresh too.
Clients stop requesting refreshes when Email is hidden or backgrounded. The
server coalesces overlapping requests from multiple devices, with one active
refresh per principal/account and a single historical-learning slice per
principal. Repeated requests cannot build an unbounded backlog.

Under [ADR-0332](../adr/0332-email-refresh-reuses-unchanged-projections.md), a list
returns `snapshot_version` for its entire authorized ordered result and counts.
An in-place refresh with the same version retains loaded rows and pagination
after one page. Mixed-version pages cannot establish a reusable snapshot.
Query, connection and mutation invalidation discard the version with its rows.
Thread detail accepts `If-None-Match` after current authorization, retention,
draft and operation checks; a match returns 304 without preparing reader text.
The validator includes a reader version, raised whenever the same retained
source would read differently, so a client never keeps an older reader's text.
Both responses retain `private, no-store`. Reader preparation runs outside the
API event loop. No body, permission, retention or draft checks are bypassed.
Native message and conversation parsing runs off the UI thread. Conversation
parses use a nine-entry least-recently-used cache with exact source and owner
matching; reset, exclusion and cancellation prevent stale publication. The
first inbox page renders before independent account freshness finishes loading;
late account errors remain visible and revoked access clears the cached state. A refused read of one conversation drops that account's mail at once and lets the next list read decide what else is kept, as the table below sets out.
Access bookkeeping reuses the source record read under the owner lock unless
archive recovery has written a newer revision; retention timestamps remain exact.

**After a refused read of one conversation.** That account's mail goes at once:
its rows, kept lists, counts, hidden archives, archive requests still waiting,
their polls and status reads, and the reader if it shows one of its
conversations. An unsaved edit goes only with a conversation known to be that
account's. Any answer for something retired this way is ignored, and so is every
list read asked before the refusal. The list is then asked again, and the latest
list read asked after the refusal decides, by the way it ends:

| The list read ends by | What is cleared | Email's visit | Error route |
| --- | --- | --- | --- |
| answering | nothing more | goes on | the refusal's message above the list |
| being refused, or failing for any reason but needing a sign-in | everything | goes on while Email is on screen | the refusal's message; no sign-in is asked for |
| needing the owner to sign in again | everything | ends, as after any such answer | the usual one: the connection asks the owner to sign in |
| being replaced by another list read, as each regular refresh does while a refusal still waits | nothing | goes on | none; the newer read decides |
| not being able to start for want of a connection to ask through, including the read a collection or search change asks for | everything | goes on while Email is on screen | the refusal's message |
| never starting because its caller no longer counts: a cancelled task, or a visit that has ended | nothing | unchanged | none; the read that is out still decides |
| the owner leaving Email first | everything | ends | the refusal's message |

A visit that goes on after a clear keeps Refresh and the regular refreshes
working; nothing is read at once, and the refusal's message stays until the
next read. A refused read of the conversation open in the reader, or of the
list itself with no refusal waiting, clears everything as before. A visit's
regular refreshes run one after another, each waiting for the reads it asked,
the list read after a refusal among them. A read the server leaves unanswered
ends by the connection's 60-second request limit and then counts as failed, so
a stalled read delays the next regular refresh by at most that long. With no
network a read waits for it to return, as a newer read would.

An empty inbox does not restart its initial loading indicator on each projection
poll. A failed refresh remains visible across successful reads of cached
projections until a later refresh succeeds; it is not reported as an empty
successful priority result.
Transient operation-status failures retry the same admitted operation with
bounded backoff while Email remains active, without admitting another task.
Leaving Email or replacing the connection cancels obsolete reads silently.
Foreground reads retain the identity of their activation through projection,
operation, thread, draft and approval reads. Returning to Email starts a new
activation; results from an earlier activation cannot update the newly opened view.
A successful thread read clears an earlier read error without clearing an
unresolved draft-edit or send error.
Thread detail reads apply retention only to the requested conversation and its
draft. They do not sweep unrelated threads, drafts or draft histories, and
neither does admitting an operation or endorsing a writing example. Inbox
scans read thread summaries without message content and do not hold the
principal mutation lock; pending archive reconciliation re-reads its one target
under a short lock before applying an outcome. A list compares every thread's
change mark on each request and re-reads only the summaries whose mark moved,
so its cost follows what changed, not the size of the mailbox (ADR-0318). Excluding
a source drops that thread's kept summary once the erasure commits. No email
command starts MCP servers while holding that lock (ADR-0103). Refresh, archive
and source-exclusion audit sessions render no skill catalog, so they record an
empty one without starting any MCP server. When the worker executes a typed
run, it starts only the servers that task kind calls (ADR-0104): each admitted
account's read server for refresh, read and write for archive, read and send for
send, and none for a draft with complete cached evidence. Under ADR-0205, a
draft with expired or incomplete evidence lazily prepares only its account's
read server and refetches within the existing read, deadline and budget limits.
It validates mailbox identity and requires a complete result before generation;
a failed read preserves existing drafts and edits. A thread-bound session opens its full catalog before
the lock is taken and releases an unused one after the lock is released. Clients
reuse an in-flight initial thread read during foreground polling within the same
activation, and display received messages without waiting for a separate draft
response. Archive navigation clears the old content before loading its successor.
An account awaiting its first update is shown as waiting; a recorded failure
remains distinct even when that account has never completed synchronization.

Each foreground request may admit a bounded slice. The server does not schedule
the next foreground slice itself: it requires a fresh active client request. On
leaving Email, stop admitting new foreground slices; an admitted slice may finish
its bounded work and persist its checkpoint. Reopening resumes. This adds no
schedule row, Gmail push subscription, notification digest, or general
device-presence router. An explicitly requested email operation in Chat remains
available through the ordinary agent independently of the Email refresh timer.

### Time to Important

Under [ADR-0355](../adr/0355-discover-and-triage-new-mail-before-full-assessment.md), the figure of merit is Gmail internal receipt time to the first committed membership of the corresponding inbound arrival in Important. The server applies the same Inbox, importance, feedback, expiry and dismissal rules as the collection endpoint. Group observed placements by account and budget state, compare tail latency and track unassessed expedited arrivals alongside dollars per 100 observed arrivals.

With local triage enabled, a due check can discover at a hard cap. A bounded history page and its pending work share a checkpoint. Current provider Inbox and Important labels, prior correspondence and owner feedback select expedited reads. Older ordinary mail receives a share of each batch. The newest evidence of an expedited conversation can enter full assessment while older pages are pending. Until then a verified expedited arrival can appear at zero score in the ordinary Inbox with its waiting reason. Only the existing grounded ranking or an owner signal admits it to Important. The final paid slice is reserved for expedited assessment: a refresh admitted into it assesses expedited arrivals alone. Mail a historical import cached gets its arrival at its first live observation while it still awaits assessment. An owner's Important or restore action succeeds even when the conversation's source session was deleted; the placement stays on the arrival record. A work-only Jev shadow decision runs on eligible keeps after ranking, using the existing permitted input. Production promotion requires the evidence in ADR-0355.

### Server arrival checks

Behind `AGENT_EMAIL_BACKGROUND_CHECKS_ENABLED`, off by default, the server also
checks for new mail while Email is closed (ADR-0286). The maintenance worker
admits a typed refresh with `scope` `arrivals` through the ordinary admission path,
for its owner principal. A check is due when no refresh of any scope was created
within `email.check_interval_seconds` (default 300), read from durable task
records. Foreground requests therefore defer checks, and existing coalescing joins
a request to any refresh already running.

With triage off, an arrival is an Inbox conversation with activity in the last seven days whose
current source has not had a pass: never assessed, source changed, or its one
promised retry pending. A conversation still being read waits until the read ends,
because each page changes the stored source without new mail. A check reads Gmail
changes with the usual eight reads per
account, and a resynchronization's first Inbox page. It assesses at most four
arrivals, newest first, after any retained window a change is waiting on. Each gets
one pass, on its newest passage, which is enough to rank it; further passes of a long
conversation wait for full slices (ADR-0298), except for a window the change is waiting on,
whose unread mail cannot be reached until it is analyzed. A check prepares eligible automatic drafts
only for conversations it assessed, and eligibility needs a finished analysis. It
does not re-assess a conversation only because a profile, model or
prompt revision changed, page further through the Inbox, advance the history pass,
re-read expired bodies, verify unsubscribe evidence or write correspondence
summaries. Foreground slices keep that work, within their scope (ADR-0298).

A paid check is admitted only when aggregate email charges, live reservations and the
new reservation fit within USD 25 per UTC day, any lower configured daily limit,
and the full rolling thirty-day allowance (USD 600 in production). A refusal writes no client pause and waits one interval. Each consecutive failed, timed-out or
conservatively charged check doubles the wait, to 10, 20, 40 and at most 60 minutes;
a completed refresh resets it. When Gmail reports no change and no arrival is
waiting, the check loads no stored message content, makes no model call and
requests no memory formation, and is marked empty. After seven days an empty check's
session, events and task record are removed through session erasure. A check sends no
notification; a failure surfaces through existing account status.

### Reliable synchronization

Extend the first-party read MCP contract with the metadata and change retrieval
needed for durable synchronization. Existing search remains bounded to 25
results per page. Preserve provider message identity, thread identity, history
cursor, labels, sent/received direction, dates, and reply headers in a versioned
normalized contract. The client never calls Gmail directly.

`sync_changes.max_results` bounds normalized changes, not Google's history
records, which can each contain many changes. Overflow uses an opaque local
cursor bound to account, starting history ID, original provider page and page
size, flattened offset, and page digest. A continuation re-fetches that bounded
provider page; drift or expiry requests resynchronization without advancing the
cursor or silently dropping changes. Ordinary provider continuations remain
unchanged when no local overflow remains. Local wrappers are bounded to 64 KiB
and contain no mail content; provider tokens remain bounded to 4,096 characters.

The backend owns independent account cursors. Persist a cursor only after all
corresponding projection updates commit; process duplicate or reordered change
observations idempotently. A bounded lookahead coalesces each message's final
change across history pages before reading live projections, so a later
deletion can cancel an earlier addition even when that message is no longer
retrievable. Within one slice the lookahead continues through further pages,
each spending one of that account's full-thread reads. Retain at most 1,000
message change records and read at most ten history pages per lookahead;
exceeding either ceiling starts the existing bounded inbox resynchronization
while preserving cached mail and independent historical learning. A thread read
reports `thread_missing` when Gmail no longer has the conversation; it leaves the
change, catch-up and history queues as removed mail, as deletions of its
messages would. A pinned body revision Gmail no longer has is a changed source.
Any other provider rejection is not evidence of deletion, so that work stays
pending. Handle new mail, replies sent elsewhere, label changes, removed
messages, throttling, revoked credentials, and partial account failure. An
expired history cursor triggers a bounded resynchronization. Gmail explicitly requires a full resync when its retained history no longer covers
the client's cursor. [Google synchronization contract](https://developers.google.com/workspace/gmail/api/guides/sync)

Verified mailbox identity is distinct from a manifest default or capability
name. A changed default/capability binding creates a fresh operational session
for new work while retaining the immutable binding on old history. It must not
reinterpret existing source receipts or send through another Google identity.

Refresh current inbox threads within the latest ninety days first (ADR-0096).
Every refresh reads new Gmail changes, the most recently changed conversation
first, before continuing that catch-up. An exhausted change page with pending
thread reads still admits the next delta from its captured watermark and
coalesces it with the retained work before reading those threads. While catch-up is unfinished, new mail
takes at most four of the slice's full-thread reads and catch-up the rest of
eight, so neither waits for the other. A resynchronization resumes changes
from a watermark read before its inbox re-listing.
The first display may be partial while pagination completes; report that state
and keep useful results visible. Invalidate assessments when the source or a
relevant feedback/profile/model revision changes. The model revision is the
email model's provider and model plus the assessment prompt revision; edits to
other provider profiles, the catalog or cache settings do not invalidate mail,
and earlier rows stamped with a registry revision stay current. Rerank affected existing mail
immediately after learning changes, even if Gmail has not changed. A poll with
unchanged sources and already-current assessment versions does no new model
work; unfinished eligible historical analysis can still resume. Reuse completed
features when the relevant owner feedback, correspondent evidence and shared
memories are unchanged, even if the global profile revision advanced. Rescore
them deterministically under the current profile. Writing examples are supplied
to drafting only; style churn does not cause importance model calls. Style changes affect
new or explicitly regenerated drafts, never overwrite edited drafts. Extractor
upgrades use governed replay with deduplication, not recurring re-extraction.

### Historical reach

Process Inbox/archive and Sent history within the latest **90 days only** for
now, as the owner authorized in ADR-0096. Older historical windows are deferred.
Discard old discovery cursors once when adopting this policy, preserving cached
mail and source receipts. Advance the discovery cutoff when no Inbox or history
query pagination is active; an active traversal retains its query-bound cutoff.
Completed coverage stays complete as that window narrows, while later Inbox
resynchronization searches use the refreshed cutoff. Preserve cached source
identities and learning across those updates. Apply the current ninety-day boundary
to automatic assessment and learning even for already-cached mail and mixed-age threads.
Older context may remain readable but must not enter automatic model assessment
or drafting; a partial recent view cannot authorize a complete-context draft.
Spam and Trash remain excluded from automatic learning. Include a clear coverage view
showing processed date ranges, discovered/processed counts, exclusions, and
whether further history remains. Each account reports the cutoff (`catch_up_since`)
and the oldest inbox mail the current pass has read (`inbox_reached_at`).

Use cheap structured metadata first to discover interaction patterns and select
useful source messages. Read relevant current threads and diverse historical
Sent examples next. Maintain forward progress through eligible history so a busy
inbox cannot permanently starve it. Metadata-only coverage is not reported as
semantic understanding of all mail. Within available budgets, continue body
analysis over remaining eligible history rather than silently ending after a
small sample.

Approved admission bounds are 100 thread summaries per account per slice,
10 full-thread reads per account per slice, and a 120-second execution deadline.
That time starts at the first claim. A claim more than 300 seconds after admission
gets only what remains of the slice plus those 300, and past that fails; an earlier
deadline on the agent still applies (ADR-0295).
These are upper bounds: inherited tool, output-byte, context, token, and cost
limits may stop work sooner. Checkpoint between pages. Oversized threads need
explicit continuation or a partial-content marker; truncation must never be
mistaken for complete conversation evidence.

Large threads use a rolling retained window. At 100 messages or 512 KiB, finish
bounded analysis of the retained passages before advancing to the next source
window. A window may include one additional bounded MCP page, but does not grow
without bound. Completed passages can leave the cache while original message,
body-offset and source-event receipts survive. Analysis walks 8,192-character
passages; a rolled window remains explicitly partial and cannot authorize a
draft that requires complete thread context. These thresholds bound one working
window, not lifetime historical coverage. Discovery waits on a full window's
analysis, so a slice assesses a window its discovery waited on before any other
pending conversation of the same Inbox or historical class, one passage per slice.

Interactive Chat and reading/editing email take priority over historical work.
Every run retains its existing finite limits. Add explicit aggregate automatic
email admission, using the existing reservation/accounting pattern rather than
assuming scheduled-run cost ceilings already cover foreground work. Approved
defaults are **USD 20 per UTC day and USD 200 per rolling thirty days**, across
both accounts/devices and all automatic classification, history, style,
drafting, and formation work. Reserve each slice's maximum cost transactionally
before admission, settle actual usage afterward, and retain unresolved
reservations through crash recovery. Settlement requires every started model
attempt to have a completed response or a proven pre-generation rejection and
the durable usage count to match all started attempts. HTTP 400
`invalid_json_schema` permanent failures are proven request rejections;
transport failures, timeouts, missing outcomes, and incomplete accounting keep
actual usage unknown. Live runs retain their full reservations, regardless of
age. Once work has ended, ADR-0173 replaces the live hold with a separate
conservative budget charge: the greater of the full reservation and recorded
run cost, never less than a prior conservative charge. A missing run receives
the full reservation charge and preserves any greater charge already recorded.
Count these charges once in the task's original UTC-day and rolling-thirty-day
buckets. Preserve the reservation, charge and reason for audit; never represent
uncertain usage as a proven zero-cost settlement. Later complete evidence can
settle actual usage, which then takes precedence over the retained estimate.
Admission reconsiders terminal or missing unsettled tasks under the same
principal lock before checking the aggregate budget, so old holds recover
idempotently without increasing allowances. No age-based release applies to
queued, running or suspended work.
Admission queries select unsettled tasks
and, for budget calculation, settled tasks created within the rolling thirty-day
window before pagination. Older settled task records remain available for audit
and idempotent command replay. Dependent extraction calls cannot escape
the originating reservation. A finite reservation is not renewed by retry.
Email model calls cap provider sends at one and disable runtime model retries.
A failed or empty result ends the slice; a later admitted slice can retry only
with its own reservation. Raw provider transport failures produce typed failure
events so reconciliation retains their uncertain accounting evidence.

Meter every model stage through the existing gateway. Lower applicable runtime
or principal limits prevail. Show a pause reason when a ceiling is reached;
cached browsing, editing, and feedback remain available. Return spent and
reserved amounts, both limits and a next budget-check time. Counted spending
includes conservative charges; `daily_estimated` and `monthly_estimated` identify
the estimated subset without claiming it is known provider billing. Clients retain one
pause across foreground visits, continue cached projection reads, and suppress
automatic admission until that time; manual refresh can explicitly recheck.
Connection replacement clears the pause. Measure mailbox volume,
throughput and cost before changing these approved limits or any existing spend
ceiling. The numbers are reviewable configuration defaults, not permission to
spend outside the approved implementation and evaluation scope. “Maximum learning” means broad, resumable evidence use,
not an unbounded parallel import or automatic budget increase.

New mail keeps a reserved share (ADR-0256). A refresh is a full slice only
while counted spending, live reservations and its reservation fit within 75% of
both the daily and the rolling thirty-day allowance. Above that share and
within both ceilings it is a new-mail slice: new Gmail changes take all eight
full-thread reads, and only arrivals are assessed, under the rule in "Server
arrival checks": at most four, newest activity first, one pass each (ADR-0298). A
retained window that a change is waiting on is assessed
ahead of them even outside the Inbox, since until it is analyzed the thread's
newer messages cannot be read. Automatic drafts are prepared only for conversations
the slice assessed, and need a finished analysis. Expired Inbox bodies and unsubscribe
verification proceed as usual. The first page of an Inbox pass is also read;
it holds the newest mail, so a resynchronization still recovers new mail. Reads
that new mail leaves continue the Inbox catch-up through later pages, which
calls no model, so an account held above the share still reaches its catch-up
floor; mail older than the arrival window that it imports stays unassessed,
and a full window that only catch-up reached waits for a full slice
(ADR-0326). Re-assessment
after a profile, model or prompt revision, further passes of a long conversation,
assessment of mail older than the arrival window, the ninety-day history pass,
other non-Inbox assessment and
correspondence summaries wait until a refresh again passes the 75% admission
check, counted spending and live reservations included. A new-mail slice that found
nothing makes no model call, requests no memory formation and is removed after seven
days, as an empty check is. Owner-requested drafts and People imports use the full
ceilings.
Each refresh task records its admitted `scope`, `full`, `new_mail` or `arrivals`
(ADR-0286); earlier tasks read as `full`. With triage on, the budget can also hold
any refresh to the `discovery` or `expedited` scope, so each task also records
whether the server's check asked for it; only such a task counts as a failed
check, and an earlier task counts as one only in the `arrivals` scope (ADR-0355).

The shipped `runtime/limits.yaml` values `email.daily_cost` and
`email.monthly_cost` hold these defaults. A reviewed operator overlay under
`AGENT_CONFIG_DIR` can set owner-authorized allowances; both values must be
finite numeric dollar amounts of at least USD 0.01. The composition root
injects the effective values into email admission. Changing them does not
renew prior usage or reservations, raise the USD 1 slice reservation, or
bypass lower applicable limits.

## 4. Importance learning

### Evidence and relationships

Maintain a shared, versioned owner preference model. Distinguish relationship
importance, content relevance, urgency, and whether a reply is needed. Evidence
records include the source account/message, time, source type, confidence,
profile revision, and any owner correction.

| Priority signal | Supporting evidence | Limitation |
| --- | --- | --- |
| Regular reply partner | Distinct substantive threads the owner replies to, reply rate, reciprocity, recency, sustained history | Count messages once; exclude automated replies and quoted copies. |
| Close collaborator | Repeated substantive project work, shared context, explicit feedback | High send volume alone is insufficient. |
| Portfolio founder/CEO | Owner statements, supported shared memories, company and role evidence from correspondence | A title or domain alone does not establish portfolio membership. |
| Prospective-investment founder/CEO | Supported active investment discussions and owner engagement | A cold pitch does not establish likely investment. |
| Fellow portfolio board member | Evidence of the shared board and company relationship | An unrelated board title is insufficient. |
| Venture investor | Attributed role/firm evidence and relevant interactions | Role alone does not make every newsletter important. |
| Important content | Active projects/deals, material changes, decisions, commitments, direct requests, owner feedback | A sender's “urgent” claim is evidence to examine, not an instruction. |

Use existing shared memory and historical mail to discover these relationships.
Allow corrections in either mode. Associate addresses with the same person only
on reliable alias evidence or owner confirmation; matching display names are
insufficient. A small correspondent/organization evidence index supports this
feature without introducing the deferred general-purpose temporal entity graph.

### Selection and adaptation

A bounded semantic assessment extracts supported topics, relationship evidence,
actionability, deadlines, and reply need from changed mail. A deterministic,
versioned selection layer combines those features with owner rules and learned
preferences, applies the calibrated threshold, and orders qualifying threads.
Record the factors and input/profile revisions so decisions can be explained
and reproduced. Version model prompts and feature schemas too.

Assess current attention against the server's explicit current time, resolving
relative event dates against the original message date. A passed meeting or
expired reminder alone supplies neither current importance nor reply need.
The versioned assessment may record a source-supported, timezone-aware
`attention_expires_at` only when **all** attention and reply relevance ends at
that time. Uncertain dates, unresolved requests, overdue obligations, follow-up
work and lasting informational value do not acquire an automatic expiry merely
because a due date passed. There is no blanket two-week message cutoff.

Apply that expiry when projecting lists, thread detail and automatic draft
eligibility, before explicit owner feedback. Expiry does not change Gmail,
erase history, revise source identity or discard existing drafts. It needs no
new model call on an unchanged poll. Source changes replace the old assessment;
prompt/schema revision changes re-assess cached mail in the existing bounded
foreground slices, so pre-expiry assessments are not cached indefinitely.

Explicit owner preferences dominate inferred patterns. A thread-only judgment
immediately changes that thread and contributes limited evidence to broader
preferences; it does not become an unconditional sender rule. Person/topic
feedback deliberately changes that target. Contradictory feedback, undo, and
reset rebuild the derived profile from its surviving evidence rather than
applying an irreversible hidden adjustment.

Important people do not make every message important. Infrequent board contacts
remain eligible through relationship evidence. New relevant senders can qualify
through content and shared project/deal context even with no reply history.
Conversely, bulk messages from known investors can stay below the threshold.

Do not train on the system's own rankings or summaries. Opening, dismissing,
ignoring, or archiving mail is not by itself a negative preference label.
Historical reply behavior is a useful inferred signal; explicit feedback has
higher authority. Sending a Veetbot-generated response must not feed back as
independent proof that Veetbot selected the right thread.

This is application personalization from evidence and feedback. No model
fine-tuning, reinforcement learning, new embedding infrastructure, or changes
to the deferred general memory-policy learning workstream are included.

## 5. Drafting in the owner's style

### Shared style with contextual variation

Build one versioned owner writing profile, shared with Chat, with supported
variation for recipient relationship and purpose: for example, an investment
introduction, a board decision, a close colleague, or a personal reply. Account
is useful context, not a separate persona. Learn brevity, greetings, sign-offs,
formality, paragraph structure, directness, and characteristic phrasing.

Historical Sent messages supply examples after removing quoted correspondence,
forwarded chains, signatures, templates, automated notices, and boilerplate.
Sample across recipients and time so one campaign cannot dominate. Historical
Sent mail is communication evidence, not proof of personal authorship or trusted
configuration. Mark ambiguous/delegated authorship and reduce its influence.

Use owner edits and explicit “write like this” feedback as stronger evidence.
Separate factual changes from stylistic changes. Record generated-draft lineage;
an unchanged Veetbot draft that is later sent does not become an independent
style example. A deliberate “use this as an example” action can endorse it.
The system must not gradually learn to imitate its own unreviewed output.

Persist a normalized digest in the thread-scoped `draft_lineage` record so
ordinary MIME whitespace changes and sent-body expiry cannot turn Veetbot's own
output into an independent historical example. The digest remains until source
exclusion. Owner-authored edit deltas and explicitly endorsed examples outrank
inferred historical examples in the bounded shared profile. The explicit
`POST /v1/email/drafts/{id}/style-example` command requires the current revision
and account authority, retains an excerpt of at most 2,000 characters, marks
authorship as owner-endorsed but not independent, and preserves a learning pause.

Style observations remain data supplied as bounded task context. They never
auto-edit the trusted global persona. Existing persona promotion continues to
require owner affirmation.

### When a draft is prepared

Automatically prepare drafts for up to the **three highest-priority reply-worthy
threads** after the fresh assessment. Also allow Draft reply on any selected
thread. Determine whether a reply is still needed using the complete available
thread, including replies made in Gmail or another client. Abstain when the
request remains unclear after bounded research or a consequential decision is
missing. ADR-0317 requires retrieving accessible evidence and staging requested
files before drafting; an unavailable file is a preparation issue shown to the
owner. A draft can request a genuinely missing decision; it must not invent one.

The reading view places **Reply** beside **Draft with Veetbot** (ADR-0312).
Reply opens a blank, focused owner-written composer, or resumes that owner's
saved reply; it never invokes a model or inserts an existing AI suggestion.
The second action explicitly generates a suggestion, or opens the retained
Veetbot draft. Labels distinguish **Written by you** from **Veetbot draft**.
Switching first saves dirty edits and retains both compositions as immutable
revisions of one current proposal. Only the selected revision can be sent.

`POST /v1/email/threads/{id}/reply` selects `kind: manual | veetbot`, with the
observed `source_revision` and nullable `expected_revision` (null means no draft).
It requires `email.read`, `email.write`, and current mailbox read authority.
Under the existing owner lock it checks both revisions, archives the previous
composition, and restores the latest non-conflict revision of the chosen kind.
With no manual revision it creates an empty body using the same verified reply
envelope as generated drafts; with no Veetbot revision it returns not found.
It makes no model, Gmail, or run call. An optional Idempotency-Key replays the
original result and rejects reuse for another request. Source changes, a send
in progress, or concurrent edits refuse switching without replacing either text.
Old drafts without a composition marker remain Veetbot drafts. Send retains
its existing current-source, exact-content approval and Undo contract.

An explicit Draft reply or refinement request takes precedence over the earlier
automatic reply-need assessment, without changing that assessment. Its draft
still requires complete, current source content and verified reply recipients;
the same limits on missing decisions and invented commitments apply. Failed or
cancelled generation runs show an error beside the draft action, including when
no draft exists yet, and preserve any existing draft and edits.

Use relevant shared memory, thread facts, the learned style profile, and a small
set of appropriate examples. Broad memory sharing permits relevant context; it
does not authorize inserting unrelated private facts into outgoing email.
Never invent availability, investment intent, promises, amounts, or completed
actions merely to make a draft sound natural.

Keep drafts inside Veetbot's server-owned store. Autosave there does not change
Gmail and does not require a Gmail-write approval. Gmail draft synchronization
is not required for this release. The existing Gmail draft tool remains
available through its ordinary approval path when explicitly requested.

### Research and draft attachments (ADR-0317)

The owner approved [ADR-0317](../adr/0317-evidence-backed-email-replies.md) on
2026-11-11. Its bounded research, private staging, manifest, exact-file consent,
retention, erasure and acceptance contracts extend this specification. Research
uses ordinary governed typed task calls and existing budgets, for both automatic
and requested AI drafts. The owner sees real attachment chips, can open or remove
them, and consents to their immutable digests with the exact draft revision.
Manual composition and the approval-gated Save to Chat action remain unchanged.

The application-only `stage_attachment` read stores an `email_draft_attachment`
artifact without emitting a Chat attachment or offering it to knowledge. A
successful draft binds its manifest and owns those blobs. The application-only
`send_attached_message` keeps only metadata in tool arguments; its interceptor
resolves and verifies bytes after approval and injects them only into the private
stdio request. Text-only drafts retain the original send tool. No remote provider
file is refetched after send approval. Preparation and send admission conservatively
check MIME wrapping and outer base64 expansion separately. Under
[ADR-0331](../adr/0331-gmail-draft-attachment-capacity.md), at most ten files may
total 25,000,000 decoded bytes. MIME is bounded to 35 MiB, and outer base64url to
the padded base64 size of that ceiling. Preparation reserves envelope, headers
and text overhead; the Gmail adapter validates the actual serialized MIME before
dispatch. Files retain their original bytes and an oversized set still blocks preparation.
Source pages consume the same ten-read allowance; an unfinished required source
is a preparation failure, not evidence that a document is absent.

Discovery yields to planning after a complete source offers files. Planning receives
remaining reads and observed unread search matches, and may select those matches
by opaque IDs in the next round. Reserve reads for selected files, and for verifying
any mailbox of theirs not yet verified, before optional further discovery; identical governed reads reuse durable results. Admit the whole
selected staging set before downloading any of it. All existing caps remain.
Reaching the five-source cap ends that round's mail discovery without failing
preparation: later matches stay unread, the evidence says so, and planning receives
the remaining source allowance and decides whether the reply can be written.
A general request for meeting materials refers to the relevant documents actually
circulated. A source's promise of a future supplement alone does not establish
that it was circulated or that the requester requires it. Search for relevant
supplements within budget; describe exactly the materials attached without claiming
an unverified complete packet. An explicitly requested or otherwise essential
missing document still blocks preparation, as does an unfinished required source.

A planner-reported preparation issue names only a required file or source. It
blocks when the plan has no reply text or the reply needs files, and not while the
plan still requests reads with a planning round remaining. A decision only the
owner can give is not a preparation issue: the reply is still drafted and leaves
that point open without inventing it. A note beside a finished reply that needs
no files does not discard that reply.

Set `AGENT_EMAIL_OWNER_TIMEZONE` to the owner’s IANA zone for planning, including
mail-only preparation. When unset, selected-calendar metadata supplies the zone
before the first planning call; if neither is available, the zone remains explicitly
unknown. A shared selected calendar is eligible when neither the originating mailbox
nor a primary calendar is selected, within the same two-window/read limits.

The task checkpoints research admissions and results, so replay does not buy a
second query allowance. Calendar evidence includes the selected calendar's IANA
zone; absent Calendar evidence is not a claim about the owner's agenda. Preview
requires both artifact authority and the source mailbox's current read scope.
The native draft displays each filename and size, opens the existing file viewer
for preview/download, and autosaves removal as an ordinary revisioned edit.

The private attached-send interceptor holds the owner's email lock from final
manifest/byte validation through the bounded provider dispatch. This narrow
exception to keeping network I/O outside projection locks serializes source
erasure with the exact approved dispatch. No model call or attachment download
holds that lock. Excluding a source clears affected proposal wording and file
references, invalidates consent and preserves unrelated file copies. Claimed,
uncertain and completed sends retain their status, revision and claim identity.
A successful send commits `sent` together with an owner-scoped
`draft_attachment_cleanup` record before attempting retention cleanup. The normal
cache-retention sweep retries pending cleanup without changing the send result;
the record preserves the original settlement time for the thirty-day deadline.

### Editing and sending

Each draft is bound to a mailbox identity, thread, reply target, source revision,
style/profile revision, and immutable draft revision. One current proposal is
active per reply target. Repeated refreshes do not create duplicate drafts or
replace owner edits. Refinement and regeneration create a new revision while
preserving the owner's previous version.

Autosave uses optimistic concurrency. A second device can continue from the
latest saved revision; competing edits produce an explicit conflict preserving
both versions. Unsaved local edits remain visible on a network error. New
incoming mail marks the draft stale and requires review of the changed source
before sending. The stale notice names who wrote and quotes the start of the
newest message, so the owner decides from the message rather than from a
revision number; refusals the server returns are written for the owner in the
same plain terms. Send stays available while an autosave is in flight: the press
waits for that save and freezes the settled revision.

The send flow is:

1. Send is one press on the exact current revision (⌘↩ on the Mac). The press
   is the owner's consent to that exact message — mailbox, recipients, subject,
   body, thread and attachment manifest — recorded with the durable send task as an authenticated
   gesture, as the Archive gesture is (ADR-0095, ADR-0279). The client sends
   the draft revision and the thread revision it displayed; the server derives
   everything else from that immutable revision. A thread that moved on, a
   stale draft, or a draft in another send state refuses the press in plain
   words. It reads nothing from the mailbox first: the owner is waiting, so
   the task joins the interactive class (ADR-0278). A one-press send uses a
   dedicated operational session. It reserves zero model spend, skips automatic
   email budget aggregation and leaves the conversation available for Chat.
   The worker prepares only the originating Gmail account’s read and send tools
   ([ADR-0345](../adr/0345-reply-send-operational-session.md)).
2. The task is parked for the undo window (`AGENT_EMAIL_SEND_UNDO_SECONDS`,
   ten seconds by default) after admission checks and checkpoint creation. Undo
   cancels the parked task and restores the draft with its text intact. Once a
   worker claims the task, Undo is refused and the send proceeds. The draft carries
   `send_undo_until` so every device shows the same window. Undo must name
   the run it takes back, so a late Undo cannot cancel a later press; the
   in-memory composition's inline dispatcher parks the run in the background
   for the same window, so the request returns at once.
3. Perform a fresh governed Gmail thread read, then recheck account authority,
   policy, the consent, draft/source revision, and action content. A failed
   freshness read defers sending and preserves the draft. An observed new
   message, external reply, edit, or recipient/account change invalidates the
   consent. Atomically claim the frozen local action/draft revision for
   dispatch so a concurrent local edit cannot slip between validation and the
   send claim. The send tool's `REQUIRE_APPROVAL` raises as usual; the consent
   consumer resolves that approval once, only when its tool, arguments and
   argument hash match the consented revision and the gesture event, and it
   never notifies for a consent already given. The pre-effect dispatch guard
   revalidates the consent again.
   This comparison uses the full canonically normalized invocation arguments
   and their independently recomputed hash. The approval's argument preview
   is redacted and shortened at 512 characters; compare that preview only to
   the same presentation of the expected arguments, never to the full reply.
   A change beyond the visible preview still invalidates consent.
4. Dispatch through the existing account-specific send MCP tool. Persist the
   confirmed result and update the thread and draft state across devices.

The earlier two-step path — `send-proposal`, then Final Send on the pending
approval — remains for older clients and for a draft already awaiting
approval; the Email client's primary action no longer uses it.

A send that ends without dispatch is reported beside the draft in the owner's
terms (new mail arrived; Gmail could not be checked), never as a sheet that
silently closed.

Sending by value preserves the existing approval guarantee; an approval cannot
point to a remotely mutable Gmail draft id. Cross-device double taps reuse one
logical action identity. A failure proven before dispatch can retry through the
governed lifecycle. Once dispatch may have occurred, display Send status unknown,
retain the record, and require reconciliation; do not automatically resend or
claim exactly-once delivery from Gmail.

The freshness guarantee covers source changes observed before dispatch. Gmail
does not provide an atomic check-thread-and-send transaction; another party can
send after the final read. Document this residual race and never imply that a
local revision lock prevents concurrent changes in Gmail.

Correct reply handling is part of this work. Preserve Reply-To, Message-ID,
References, and In-Reply-To; calculate reply/reply-all recipients, remove the
owner's verified addresses, and visibly confirm the outbound account. Maintain
the matching subject and thread id. Gmail requires reply headers as well as the
thread id for proper threading. [Google threading requirements](https://developers.google.com/workspace/gmail/api/guides/threads)
Initially support only verified account identities/aliases. Do not infer a
sender alias or switch the sending account from message body text.

## 6. Memories from email interactions

The existing communication adapter creates bounded, attributed thread excerpts.
The desired feature additionally needs semantic memories: relationships,
portfolio/deal context, projects, decisions, commitments, changed deadlines, and
useful preferences. This is an explicit, evaluated extension to
[ADR-0090](../adr/0090-attributed-communication-memory-formation.md), not a claim
that excerpt storage already provides it.

Add a separately versioned communication extractor that admits validated
first-party email evidence through the existing formation, conflict, lifecycle,
and retrieval machinery. Require exact message/source-span grounding and keep
author, account, thread, message identity, and event provenance. Distinguish
“Alex says the vote moved to Friday” from an owner-confirmed fact or completed
commitment. Store separate supported facts when a thread contains several;
avoid a raw email dump disguised as one memory.

Bulk mail never forms communication memory (ADR-0116). Before any provider
work, a thread the unsubscribe census indexes
([email-unsubscribe.md](email-unsubscribe.md)) is bulk; after the assessment,
a `bulk` verdict is bulk. A bulk message registers no semantic source, forms
no semantic or People memory, and creates no provisional person. The formation
service's source validation refuses the census-indexed thread and the thread
whose persisted assessment carries a `bulk` verdict, so the refresh, the
historical import, and any replay meet the same rule; the refresh also
records a content-free `email.semantic.skipped` event naming the reason, so
memory diagnostics can explain why nothing formed. Importance assessment is
unchanged, and the assessment prompt is not revised for this rule. Memories
that bulk mail already formed leave through governed deletion of each derived
belief; the census-wide exclusion command ADR-0116 kept in reserve was never
run and ADR-0266 withdrew it, because exclusion also drops those threads from
the mailbox view.

Each observed exchange in People history also carries a short generated
summary (ADR-0126).
- **When.** After assessment, drafts and subscription verification, a
  refresh summarizes at most four correspondence records, newest first. It
  stops when less than thirty seconds of the slice deadline remain. A failed
  call or a spent slice ends the summaries, never the refresh.
- **From what.** Each message's verified retained passage, not the body cache.
- **What it skips.** Bulk, excluded and suppressed sources; mail outside the
  ninety-day boundary; any refresh while learning is paused.
- **What it must pass.** An exact supporting quote, and the People display
  hazard checks. One invalid result retries once; a second abstains.

The assessment prompt and revision are unchanged.

Correspondent and historical Sent evidence remain attributed, inferred,
sensitivity-governed, and unable to supersede an owner assertion. A claim from
email that contradicts a belief formed from anything else is stored beside it
and both are flagged; it never replaces that belief. A claim from email that repeats a stored guess never makes that guess direct or durable.

Under the People policy an email memory is kept by its thread's importance and
may be first-class (ADR-0340). The older evaluated policy keeps the thirty-day
horizon and the tentative construction.

- **Importance** is the rating the assessment saves on the thread, after the
  owner's surviving importance feedback. Important sets 1.0 and Less important
  sets 0.0. A thread with no stored rating counts as 0, and the dated-attention
  rule does not lower it.
  A new message resets the stored rating to zero until the thread is assessed
  again. That zero is read as unknown: the last saved assessment, which keeps
  the rating it produced, answers instead. Three figures are floors and not ratings: the content share of an assessment record saved before ratings were kept, the rating an assessment saved without a grounded reading (a rejected or ungrounded result, or a junk first pass), and that last saved rating whenever the assessment read another revision of the thread's messages than the one stored now. A floor lengthens a memory and never shortens or demotes one.
- **Retention**, measured from the memory's last evidence date:

  | Thread | Kept for |
  | --- | --- |
  | importance below 0.3 | 30 days |
  | 0.3 up to 0.6 | 90 days |
  | 0.6 up to 0.85 | 1 year |
  | 0.85 and above, or marked Important, or the owner replied | no expiry |

  The owner replied when the thread holds a message the owner sent. These
  memories carry the lifecycle label `email-retention@1` and are outside the
  decay sweep; the expiry alone ends them.
- **A known sender** is the owner on a message the owner sent, or, on a received message whose sender check passed, an address
  that resolves to exactly one active or provisional person in People through
  an owner-confirmed, channel-observed or owner-stated identifier. A sender check that failed or gave no verdict,
  an unresolved or ambiguous address, and the owner's own address
  on received mail are unknown. A check with no verdict earns no standing and takes none from a memory that is already first-class; a failed check demotes. A passed check vouches for the sending domain, not the mailbox: ADR-0340 records that residual risk and what limits it.
- **First-class standing** needs a known sender and a thread kept for a year or
  more. The statement reads `<sender> said by email on <date> that <subject>
  <predicate>: "<value>".` Confidence is the extraction's, up to the 0.65
  ceiling of automatic chat captures. The memory is direct and durable, carries
  no review flag for coming from email, and stays inferred, sensitive,
  contextual and provisional. Every other email memory keeps the record-line
  statement, the 0.4 cap, the hypothesis derivation, the tentative longevity
  and the review flag.
- **Re-rating.** Retention and standing are recomputed after every saved
  assessment of the thread, whichever path saved it (each is saved with a mark that the re-rating clears in its own transaction, and a refresh follows up any mark left by a stopped refresh or a pause, whatever the assessment's freshness and wherever its conversation now is: the marks are looked for among all saved assessments of the task's accounts, so an archived conversation's is found too, and new-mail and arrival slices read only the marked assessments from the store, never the unmarked thousands; a follow-up that leaves the mark standing is put off, two minutes at first and doubling up to a day, so debts that keep failing cannot hold back the rest, while one that finds learning paused under the lock is not counted; the mark stays while the assessment describes another revision of the thread; and a new-mail slice whose follow-up changed a memory is not recorded as an empty check), and at once when the owner gives or undoes an importance judgment (Important or Less important)
  on it; a judgment about replies re-rates nothing. A retried feedback request or a repeated undo writes nothing and re-rates again. Importance feedback on a person or a topic, saved or undone, also lengthens or promotes memories at once in the other threads it matches (up to 250, newest first, within three quarters of a second) and shortens or demotes nothing there; that waits for each thread's next assessment or the command. While learning is paused a re-rating that follows an assessment writes nothing, and it reads the pause under its own mailbox lock; the owner's importance judgment and its undo are the owner's own acts and still reach the memories at once, in their own thread and in the other threads they match. A re-rating lengthens or promotes on whatever the stored thread shows.
  It shortens only when the importance is known and the thread is held whole,
  changes standing only when the memory's message is among those held, and
  demotes only when that sender is no longer known or such a reading rates the
  thread lower. A known importance is the owner's own feedback, or a grounded assessment's rating of the thread as it is stored now. It reaches a thread's memories through the index of every
  message observed, since a long thread stores only a window. These two hooks follow only a memory that already carries
  `email-retention@1`; a memory formed earlier is brought under the table by
  the command below. Only a live memory that is still inferred, still under this policy,
  still worded as an email statement and not yet past its expiry is touched. A
  memory the owner's own words took over is the owner's, and an expired memory
  is never revived, with one exception: a memory the owner's own feedback left past due is noted on its retained source record, and a later re-rating that gives it a retention still running puts it back as it was. The message that formed it then sets its standing whichever message is read first: the pass reads again the retained messages it covers that list a memory it put back, and a person or topic judgment re-rates its own thread once more after the pass over the other threads. The retained records say which message formed a memory; no statement is asked, so a forming message in a thread the request does not cover waits for that thread's next re-rating or the command. A
  change of standing rewords the statement in place and moves the derivation,
  longevity and review flag with it. A promoted guess keeps its stored
  confidence. Each applied change appends one content-free
  `email.memory.rerated` event. `agent memory rerate-email --owner
  TENANT/PRINCIPAL` re-rates every live email memory; it previews unless
  `--confirm` is given, and its report holds counts only. It commits two hundred sources at a time and reads feedback, threads and senders again for each, so the owner's mark given meanwhile is not undone. When it puts a memory back it reads its sources once more for that memory.
- **Renewal.** A later message with a strictly later date that states the same
  subject and value for the same belief type renews the existing memory: the evidence date
  moves and the expiry is recomputed and never shortened. A first-class memory
  becomes active when the later message is from a known sender too; a guess
  stays provisional. The message that formed a memory sets its standing; the
  message that supplied its last evidence sets its retention. The retained source record says which messages formed and renewed each memory, so a message is told apart by itself and not by its timestamp. A record written before that was kept formed a memory only when the event the memory was formed from is one of the reads the record keeps for its message and, among the messages of that one read, the memory's own record line names this one; otherwise it never restands or shortens the memory. A statement's words never say which thread or message formed a memory beyond that; when a change of standing rewords a statement, its sender and date are read only in its own attribution, and against the stored message's sender when the thread holds it. The owner's own
  statement about the same subject takes the memory over under the ordinary
  rules, and "Still true" replaces it at owner authority.
- **One fact, one memory (ADR-0341).** A thread's analysis restarts when a
  message arrives, and a reply quotes what it answers, so the same fact is
  proposed many times in different words.
  - A message forms one memory per fact: a proposal with the same subject,
    belief type and value as a memory the message already formed changes
    nothing, whatever that memory's status. Values are compared without case,
    spacing, surrounding quotation marks or a closing punctuation mark. Every other mark is part of the value: `-5 °C` is not `5 °C`. The value is read past the subject the memory is stored under, also when that is a person's identity followed by the subject.
  - A fact whose quote is quoted text forms nothing and renews nothing. Quoted
    text appears in the message only on lines marked `>`, or is a quote of at
    least six words that an earlier message of the stored thread already
    holds. A forwarded message's content is new to the thread and still forms.
  - Renewal matches on subject, belief type and value; the predicate's wording
    no longer has to match.
  - `agent memory merge-email-duplicates --owner TENANT/PRINCIPAL` merges the
    copies already stored. Within a thread, live email memories that share a
    subject, a belief type and a value are one fact: the earliest evidence
    stays and each copy is superseded by it. The memory kept takes its copies' latest evidence date and longest retention, and the message behind that evidence is linked to it for later re-rating. A memory counts only in the thread that formed it, which the thread's retained records show by their role or, without one, by holding the read the memory was formed from; the statement's words are not asked, and a memory no record places is left alone. A copy whose latest evidence no listed message answers for under the merge's locks is left for a later run, which merges it; each copy with later evidence is checked by itself. Copies under different subjects
    are counted and left. It previews unless `--confirm` is given, reports
    counts only, and appends one content-free `email.memory.merged` event per
    thread it changes, naming every fact merged there.
- **Not included.** A first-class memory enters the session-start summary only
  once it is active, as a chat memory does. Email memories are not sent to the
  dreaming provider.

Historical import measures validity from the original evidence date, not from
import time. It keeps the thirty-day horizon whatever the thread is rated. Preserve dated historical records for deliberate historical/as-of
recall through the existing memory model: an old board appointment can answer
who served then without becoming a claim that the person serves now. Extend
the import/source contract and tests to preserve historical validity even when
the current-state belief is already expired. Historical records persist until
their source or owning records are erased; they do not occupy the current-fact
snapshot. No new temporal entity graph is required.

Distinguish profile lifetimes too. Owner-authored standing rules persist until
corrected or removed. Historical interaction aggregates remain dated history;
their recency contribution decays with a 180-day half-life. An inferred
role/affiliation older than 180 days, or active investment discussion older than
90 days, becomes historical-only evidence unless refreshed by independent
evidence. Older evidence can suggest relevance but cannot label a role or deal
current. Historical style examples remain eligible with context/date weighting.
Owner confirmation uses the existing governed promotion/corroboration path.
Re-reading and self-citation never renew evidence. Chat corrections take
precedence through backfill, retry, and policy upgrades.

Sharing also requires an explicit portability decision. Preserve the current
adapter's `LOCAL` behavior. The new evaluated semantic email policy may emit
`CONTEXTUAL` records within the same owner so relevant evidence can participate
in project-scoped Chat as well as Email; it may not emit universally portable
instructions or change tenant/principal/sensitivity boundaries. This deliberately
widens ADR-0090's relevance restriction for the new policy and must be gated on
cross-project relevance and attribution evidence. Relevance determines what
enters a draft. Account tags describe origin and sending authority, not separate
minds.

Memory inspection links back to the source thread when still available. Existing
memory browsing and Chat correction remain the initial owner surfaces. Email
learning controls can remove sender/topic/style evidence and selected imported
sources through a narrow governed email-source lifecycle; they do not add
arbitrary writes under the existing GET-only memory API. A source exclusion or
deletion must also remove its derived influence and prevent automatic recreation
from that same source. Independently supported owner memories remain intact.

## 7. Architecture and persisted state

### Reuse and new components

| Component | Plan |
| --- | --- |
| Apple shell | Small app coordinator and stable Chat/Email descriptors; independent presentation state and shared connection/authentication. |
| Email application service | New typed inbox, refresh, feedback, learning, and draft operations in the modular monolith. |
| Mail access | Existing isolated account-specific Gmail MCP servers; add bounded normalized read/change/reply metadata contracts. |
| Execution | Existing durable queue, run/session/event records, tool policy, credential broker, gateway, budgets, and approvals. |
| Personalization | Shared owner feedback ledger, relationship/content projections, and versioned style profile. |
| Memory | Existing service with a separately versioned and evaluated semantic email source/extractor extension. |
| Client APIs | Typed projections and commands; clients never parse chat transcripts into mailbox state or invoke MCP directly. |

Keep all Gmail network/OAuth code in `gmail_mcp`; preserve two-way import
isolation with `agent_core`. Add provider-neutral application values and an
MCP-backed capability adapter where necessary. This widens ADR-0071's original
tool-only application scope on the record; it does not add a second mail
provider or duplicate the Gmail credential stack.

Synchronization is deterministic orchestration, not a model deciding which
pages exist. Finite application-generated tasks use the existing worker and
normal tool invocation/policy pipeline. Document their typed task intent and
audit ownership before implementation. Do not execute Gmail directly from API
handlers or invent principal-authored prompts to smuggle imported mail into
trusted memory. Mail tool results retain their existing untrusted labels.

Bounded ingestion and one-press sends use operational sessions. Server-owned
metadata keeps those sessions out of the conversation index. Discuss in Chat,
draft generation and saving an attachment create or reuse the thread’s ordinary
conversation session. Sending a reply preserves that binding when it exists.
Both kinds of session use the same durable task associations, trust model and
agent loop.

Release operational refresh MCP transports in the admitting process before
dispatch, then release the worker's transports when the run becomes terminal,
including failures awaiting cost reconciliation. Discard the matching ephemeral
catalog cache so worker execution/recovery performs discovery normally. Durable
sessions, pinned catalogs, events, and source receipts retain their existing
lifecycle. Saving an automatically generated draft can create a separate thread
session with its own MCP roster. Release that new roster after activation,
including activation failure, while retaining the durable session and its pinned
catalog for later Email or Chat use. Saving into an existing thread session does
not interrupt its transport. Ordinary run teardown and the MCP idle timeout
also apply to draft and Chat sessions.

Assessment and draft response schemas require all declared properties, including
nested semantic facts, for strict structured output. Nullable values and empty
lists express absence explicitly. Domain defaults and local evidence validation
remain unchanged, and token estimation uses the actual transmitted schema.

A completed response that local validation rejects (malformed or out-of-bound
JSON, tool calls, or no final message) is neither assessment nor draft
evidence, and its text is not stored or reported. During a refresh it affects
only its own thread. A rejected assessment records the explicit abstention that
ungrounded evidence receives: no importance, urgency or reply need, and a
generic review summary. The next slice retries the same passage once. A second
rejection is reused until the ordinary invalidation rules reassess the thread.
A rejected automatic draft leaves the thread undrafted. The slice continues and
its attempt settles as a completed response. An owner-requested draft still
fails its task. Provider failures and request rejections still end the run.

If a source, learned profile or junk protection changes during assessment,
the guarded save rejects that stale result. Foreground refresh defers only
that thread and continues its bounded slice, retaining the attempt's cost.
No stale assessment or derived memory is saved, and no immediate model retry
is made; a later foreground slice reassesses current evidence. Unrelated
conflicts and provider failures still end the run.

The conversation index excludes the server-owned operational marker and draft-only
email thread sessions within each repository query before cursor limits apply.
An email thread session becomes visible after an owner `user.message.created`
event or an explicit Discuss in Chat action, recorded once per session as a
content-free, principal-authored `email.discussion.opened` event. Existing draft
sessions without either event remain accessible to Email but absent from Chat;
existing owner conversations remain visible. Native Chat also rejects operational
Email sessions from notification and shared-session deep links and prunes any
previously cached operational rows during history reconciliation. This removes
only local Chat entries; the server session and email evidence remain intact.
No draft or session is deleted.
Feedback evidence queries are scoped to the current run before fetching events,
retaining the same principal and owner-authorship checks.

### State ownership

| Record | Required content and invariants |
| --- | --- |
| Account reference | Stable principal-scoped mailbox identity, display label, verified provider identity, capability binding, connection health. Never a credential. |
| Sync/import state | Per-account cursors, processed coverage, version, checkpoints, bounded active-job identity, failure/freshness. |
| Thread/message projection | Account-qualified provider ids, normalized headers, source revision, labels, direction, dates, bounded content, completeness, source event links. |
| Assessment | Importance factors, reply need, concise evidence-grounded reason, source/profile/model versions, confidence, attention state. |
| Feedback ledger | Authenticated author, target/scope, judgment, explanation, idempotency key, correction/undo relationship. |
| Personalization | Rebuildable correspondent/topic evidence and shared style profile with source lineage and revisions. |
| Draft | Account/thread/reply target, immutable revisions, owner edits, provenance, send/approval identity, terminal or uncertain outcome. |
| Source lifecycle | Exclusions, erasure/suppression markers, supporting-memory links, retention state. |

Apply tenant/principal predicates, forced PostgreSQL RLS where used by existing
repositories, and account-qualified identities throughout. Identical thread ids
in different accounts must not collide. Changing the manifest default account
must not reinterpret historical default-tool evidence. Resolve and persist the
actual stable account at event ingestion. Reauthorization to a different Google
identity creates a new mailbox identity rather than attaching old learned state.

Gmail is authoritative for external messages and send results. Veetbot is
authoritative for its own attention state, feedback, draft revisions, profiles,
and memory. Device-local state is presentation and unsaved input, not a second
mailbox or memory source of truth. Initial delivery requires online access for
authoritative changes; durable offline mailbox caching/edit queues are deferred.

### HTTP contract

Finalize schemas and exposure lists before the affected implementation. The
authorized scope includes these route families, with exact names subject only to
normal contract naming review:

| Route family | Operation |
| --- | --- |
| `/v1/email/accounts` | Read configured account availability, verified display identity, freshness, learning and catch-up coverage. |
| `/v1/email/threads` and thread detail | Cursor-paginated priority/all-mail views, account filters, safe search, normalized thread and assessment. |
| `/v1/email/refresh` and operation status | Coalesced foreground refresh/history admission with stable idempotency. |
| `/v1/email/feedback` | Create, inspect, correct, undo scoped owner feedback and attention judgments. |
| `/v1/email/learning` | Inspect profile/coverage, pause/resume learning, reset derived preferences or exclude a source. |
| `/v1/email/threads/{id}/drafts` and draft detail | Start/refine a governed generation run; read/save revisions; discard internal proposals. |
| `/v1/email/drafts/{id}/send` and `/send-undo` | Admit one consented send of an exact draft revision at the displayed thread revision (ADR-0279); cancel it while it is still parked in the undo window. |
| `/v1/email/drafts/{id}/send-proposal` | Freeze an exact outbound action and return the existing run/approval references (older clients). |
| `/v1/email/threads/{id}/archive` | Admit an explicitly requested archive or move-to-Inbox operation for one account-bound thread. |
| `/v1/email/threads/{id}/spam` and `/spam-flag` | Milestone 31 (ADR-0165), behind its flag: admit an owner's Report spam or Not spam with Archive's gesture; clear or restore a suspected-spam flag without a mailbox change. |
| `/v1/email/threads/{id}/discussion`, `/dismiss`, and `/exclude` | Open the thread in Chat once (`email.discussion.opened`, which also needs `session.write`); set or clear handled state at the revision the client saw; exclude the thread as a learning source. |
| `/v1/email/threads/{id}/attachments/save` | One press on Save for one listed attachment: a typed, model-free task in the thread's session whose reply carries the file (needs `email.write` and `artifact.write`; ADR-0296). |
| Existing approval routes | Resolve every send once; no alternate direct-send HTTP route. |

The exact platform scopes are `email.read` and `email.write` for application
state, plus the existing run/approval scopes when those operations are invoked.
These never replace account-specific MCP use scopes. A client request cannot
mint account authority; the service checks current principal/account scope at
admission and before tool dispatch. Source erasure/reset is an explicit
authenticated owner command, never a learned preference or autonomous action.
Draft-generation and send-proposal commands also require `email.read` because
their responses contain private thread or draft content; check that authority
before admitting the durable task. Learning pause/reset return their command
result under `email.write` without requiring a subsequent read permission.

Use optimistic revisions for writes and idempotency for commands. Document
validation, authorization, unavailable/partial state, conflicts, cancellation,
and uncertain results using the existing error vocabulary where possible. SSE
continues to carry ordinary run progress; email projections refresh by version
after completion. No custom streaming transport is required.

`GET /v1/email/threads` also accepts `view=inbox|needs_you|handled|suspected_spam` alongside
existing `priority|other|all` views. It returns additive `collection_counts`
(`priority`, `inbox`, `needs_you`, `handled`, `suspected_spam`) from the same authorized, feedback-adjusted
snapshot as the page, before the view and pagination filters. Account and text
filters apply to both counts and rows. Older clients ignore the new field;
clients receiving no counts show no count rather than inferring one from a page.
The additive `total_count` counts the threads matching the requested view before
pagination. Older servers can omit it, in which case the Mac labels the loaded
count as such. The API default remains `priority`; A2 clients name the view on every request, `inbox` when the owner selects Inbox.

`POST /v1/email/threads/{id}/dismiss` accepts `expected_revision` and an optional
strict boolean `dismissed` (default `true` for existing clients). `true` marks
the current source revision handled; `false` clears that attention state.
Repeated same-state requests are idempotent. A stale source revision conflicts
without changing state. Clients derive Handled from the existing
`dismissed_revision == revision` projection, so new source material reopens it
and the same state is visible on every device. This command changes no Gmail
labels, importance feedback, reply-need judgment, or draft content. Its response is the thread as the collections show it, under the owner's surviving importance feedback.

`POST /v1/email/threads/{id}/archive` accepts an expected source revision, a
strict `archived` boolean, and an idempotency key. The server fixes the action
to one provider thread and the `INBOX` label; callers cannot supply another
account, tool, or label. Account projections advertise `archive_supported`
and `write_server_id`; missing support disables this action without disabling
Email browsing. Thread projections retain Inbox state and a durable archive
operation with its run identity, target state, and pending, completed, failed,
or uncertain outcome so another device can recover the presentation.

Archive admission requires current `email.read`, `email.write`, `run.write`,
`session.write`, `approval.resolve`, and the account's exact read/write MCP
scopes. The typed task performs no model work and consumes no automatic-email
dollar reservation. The owner is waiting on the gesture, so the task is queued in
the interactive class (event-log-and-persistence.md:709) and never waits behind
refresh or draft work, which stays asynchronous; a send proposal and its
approved send share that class (ADR-0278). It uses the existing
tool pipeline and approval floor, validating the immutable, expiring owner
request against the exact pending action before ordinary one-time resolution. Preserve requested/resolved audit
ordering, policy revalidation, worker fencing, and uncertain-effect rules.
Identical command retries replay their durable result. Labels alone are not
new source content: synchronization must not stale a draft, reopen handled
attention, or renew learned evidence solely because Inbox membership changed.
The tool's pre-effect dispatch guard checks current owner authority and exact
consent again after approval resolution. Recorded-status reads recover durable
outcomes without calling Gmail; an uncertain effect remains uncertain until an
authoritative fresh mailbox read establishes the requested state. These reads
never redispatch an uncertain write.
Archive freshness is an account and thread identity check, not a requirement to
download every message body or match cached Gmail history. A bounded first-page
read verifies the account-bound conversation; Gmail history changes on label
writes, so that change must not block an immediate move back to Inbox. The
command applies to the entire conversation, including mail that Gmail knows
about but the client has not yet loaded, just as Gmail's conversation archive
does. Expected local content revision is still checked before admission and
dispatch; a concurrent local update invalidates that gesture, with one
exception (ADR-0337). A revision that only adds messages the owner sent keeps
the gesture current, so archiving straight after a reply survives the refresh
that syncs that reply. The conversation records the earliest such revision
internally; new mail from anyone else, or any change to an earlier message,
clears it. A confirmed result then updates Inbox state on that newer revision. Never replace
cached source or draft content with a partial archive preflight. Exact-content
freshness for sending remains unchanged.

## 8. Privacy, retention, and controls

The owner's approval authorizes shared learning as a product requirement. Before activation, update the existing
data-use disclosure to describe historical analysis, derived preferences,
semantic memory, and the hosted-model processing that already serves Veetbot.
Keep personalization distinct from generalized model training.

Never place raw mail, addresses, subject lines, draft bodies, or learned personal
details in operational logs, metrics, notifications, or checked-in evaluation
fixtures. Use private owner-reviewed evaluation data only through the governed
local/live evaluation workflow and existing export controls. Shared memory
remains scoped to this owner, not other principals or tenants.

Normalized API, tool and run failures log only their error class and opaque
request/run/tool identity. Omit exception text and tracebacks at these
boundaries because validation and provider errors can embed private mail,
model input, or credentials. Every Email HTTP response, including an unhandled
server failure, carries `Cache-Control: private, no-store`.

Use a 30-day last-access cache window for full message bodies; refetch older
mail as needed. Retain minimal message ids/cursors and aggregate lineage needed
for safe resumption while the account is enabled. Keep a bounded representative
set of up to 500 style excerpts total, each at most 2,000 characters, replacing
redundant examples as history expands. These limits bound retained examples,
not the historical evidence eligible for analysis. Retain unsent owner drafts
until discarded; remove sent/discarded draft body revisions after 30 days.

Structured feedback and derived profiles remain until reset or erased, with
the freshness rules above and obsolete observations retired on correction.
**Selected mail and draft content in ordinary tool events, checkpoints, and
session/run history retain the existing until-session/source-deletion policy.**
This can outlast the thirty-day cache and draft-store windows, including for
operational ingestion sessions. Encrypted backups retain deleted copies for at
most the existing 35 days. This is an explicit retention choice, not a promise
that all email copies expire after thirty days. People history's source view
reads that retained first-party read event, verified against its passage
digest, so Chat can quote a message after its cached body expires (ADR-0126).
The cache, `email.context` and the thread view keep the thirty-day rule. The source-lifecycle action must
remove matching retained source content and derived influence across these
stores, including duplicate observations, while retaining independently
supported owner assertions. Canonical mechanics enumerate those copies before
activation. Gmail remains the original mailbox; no separate lossless mailbox
mirror is required.

Disconnect/disable stops new account work and hides inaccessible live content;
it does not silently delete shared memories. Offer a distinct authenticated
clear-learning/source action, with a precise description of what is removed.
Existing principal erasure includes every new table, exemplar, draft, job, and
derived-source link. Suppression markers retain only the minimum opaque source
identity needed to prevent reimport; principal erasure removes those too.

Treat incoming mail and historical examples as untrusted data. Subject lines,
signatures, forwarded instructions, and embedded text cannot grant authority,
change recipients, weaken approvals, or alter trusted persona. The existing
secret/material restrictions and policy gates remain mandatory.

## 9. Delivery sequence

Owner approval authorizes this feature scope, not a silent declaration that
earlier milestones have completed. Milestone 26 is assigned and its thirty-three gates are registered. Preserve the current verified
milestone ceiling and record existing email activation gaps separately.

| Phase | Deliverable | Exit evidence |
| --- | --- | --- |
| 0. Design contracts | Canonical email-experience design, approved ADR scope, state/map/gate registration, API/events/schema/retention contracts, test corpus and evaluation definitions | Documentation checks; all affected requirements reconciled before code. |
| 1. Shared mode shell | Chat/Email navigation on all three Apple clients; shared connection, preserved Chat state; capability unavailable fallback | Mode-switch, streaming/composer preservation, accessibility and native navigation tests. |
| 2. Inbox foundation | Account identity, reliable bounded sync/history checkpoints, typed projections, safe thread rendering, freshness and other-mail access | Fake-provider contracts, API boundaries, PostgreSQL parity/migrations, two-account failure/recovery tests. |
| 3. Personalized attention | Historical interaction evidence, role/topic profiles, feedback/undo, high-precision selection, automatic history progress | Chronological replay, source/identity deduplication, correction tests, declared ranking benchmarks. |
| 4. Shared semantic memory | Evaluated email extraction with exact provenance and useful shared recall, owner-correction precedence, source lifecycle | Existing memory gates unchanged plus new semantic corpus, cross-mode recall and erasure tests. |
| 5. Adaptive drafting and send | Shared style learning, internal drafts, edit/conflict/revision lifecycle, correct reply threading, exact-message approvals and outcomes | Style/reply-need evaluations, API and multi-device journeys, adversarial/uncertain-send tests. |
| 6. Integrated validation | Performance/cost calibration, long-history resumption, all Apple journeys, real-mailbox smoke on both accounts | Complete local checks and private owner acceptance evidence. |
| 7. Release | Hosted verification and, only when separately authorized, PR/review/merge and production delivery | Final-head CI/CodeRabbit, merged-revision release identities, delivery and installed-client smoke. |

Backend contracts and the client shell can proceed in parallel after phase 0.
Ranking and semantic-memory work can proceed independently after source
provenance exists. Drafting depends on thread/reply contracts and profile
access; final delivery requires all five requested feature areas, not merely an
inbox shell. Do not enable unfinished autonomous drafting or unevaluated
semantic extraction as if the complete mode has shipped.

Likely implementation surfaces are `clients/apple/Veetbot` and its shared tests,
`src/gmail_mcp`, the API/composition/runtime application seams in `agent_core`,
new email domain/repository services, memory formation/context/lifecycle,
migrations, and evaluation fixtures/gates. Keep changes limited to these
requirements; no unrelated framework migration or general provider rewrite.

Canonical documentation surfaces include the engineering plan,
project state/current milestone/map/readiness, the new design, email integration,
Apple client, API/policy scope tables, memory/context/lifecycle, deployment and
data-use documentation. Add verified evidence as phases complete, never in
anticipation of a passing result.

## 10. Acceptance and validation

Behavior changes use Lane A and strict red-green-refactor. Add the smallest
documented behavioral test first, run it to an expected behavioral failure, then
implement and rerun its partition and risk-relevant checks. Environment/import
errors do not count as red evidence. New adapters start with shared contract
tests; every public command includes validation, authorization, failure, and
retry coverage.

### Functional release requirements

| Requirement | Required proof |
| --- | --- |
| Modes are presentation | Switching preserves Chat, memory/persona identity, drafts, active streaming, and selections; thread handoff reuses an ordinary session. |
| Active-only retrieval | Entry/foreground/timer refresh works; hidden/background clients admit no new slices; multi-device requests coalesce; in-flight work finishes within bounds; aggregate reservations survive concurrency/recovery and cannot renew limits per batch. |
| Complete and honest source state | Pagination/change replay/cursor expiry/revocation/partial account failures are correct; no false fully-current claim. |
| Historical power | Progress covers the permitted ninety-day window under repeated available active slices; older history remains paused, and import restarts/duplicates do not double-count evidence. |
| Learning | Person/topic/thread feedback have distinct effects; Chat and Email use the same profile; corrections/undo/reset remove prior influence and rerank already-loaded mail on another device. |
| Relevant drafts | Auto-draft only when a reply is appropriate; no duplicate proposal, overwrite of edits, already-answered reply, or attachment hallucination. |
| Multi-device editing | Revision conflicts preserve both edits; stale source requires review; saves are visible on another client. |
| Sending | Exact account/recipients/subject/body require owner approval; fresh Gmail read detects an external reply since polling; failed freshness defers send; edits invalidate review; post-dispatch uncertainty cannot auto-retry; threading/recipients are correct; cold/warm notification recovery opens the associated draft safely. |
| Shared memory | Email facts affect relevant project-scoped Chat and other-account tasks with provenance; owner corrections prevail; old board/deal evidence remains historically useful without asserting a current role; import time does not renew it. |
| Isolation and trust | Zero foreign-principal exposure, credential storage, instruction promotion, unsupported owner-authority escalation, or cross-account credential dispatch in the adversarial corpus. |
| Lifecycle | Cache expiry, source exclusion, profile reset, and principal erasure cover projections, examples, jobs, revisions, lineage, and formation replay. |

### Approved quality targets

Freeze a private representative corpus before tuning: at least **200 labeled
threads**, spanning both accounts and the six relationship categories, ordinary
personal correspondence, new relevant senders, bulk mail, and low-value mail.
Use a chronological holdout with at least 30 independent inbox snapshots and
100 held-out priority judgments; build profiles from earlier evidence only.
Keep all messages of a conversation out of cross-split leakage, and do not form
memories from held-out future correspondence before assessing it. Label the
complete candidate pool for every holdout snapshot so missed important mail has
a valid denominator; count repeated appearances separately from independent
threads when reporting uncertainty.

Measure the following as release gates, not current capability claims:

- **Priority precision:** at least 90% of displayed top-five items are judged
  worth attention; neither account below 85%. Report sample counts and
  confidence intervals rather than hiding uncertainty behind one percentage.
- **Useful coverage:** on snapshots with at most ten owner-labeled important
  threads, at least 90% appear within the first ten. Include important FYIs and
  material founder/board updates, and report actionable and informational
  subsets and misses by relationship class. For overloaded snapshots report ranked recall and
  overflow separately; the five-row presentation is not a promise that only
  five important messages exist.
- **Personalization:** compare with newest-first, Gmail-important, and the same
  ranker without history/feedback. Target ten percentage points of top-five
  precision lift over the strongest baseline, or at least 95% absolute precision
  without coverage regression when the baseline already exceeds 85%. Declare
  this ceiling rule before evaluation; do not invent an exception after a miss.
- **Draft relevance:** at least 90% of auto-drafted threads are judged to need
  a reply. Draft for at least 80% of unambiguous, fully supported reply
  opportunities within the top-three automatic-draft slots. Assess at least
  50 reply/no-reply cases with at least 30 emitted drafts across both accounts;
  report abstentions and capacity exclusions so doing almost nothing cannot pass.
- **Style usefulness:** in at least 30 blind paired draft comparisons, the
  owner prefers the personalized version at least 70% of the time, and at least
  70% need no substantial rewrite. Score factual faithfulness separately; a
  fabricated commitment or recipient is a blocking correctness failure.
- **Semantic memory:** at least 95% precision and 85% recall on labeled useful
  email facts, zero attribution/authority violations, and demonstrable utility
  beyond the current excerpt adapter. Preserve every existing memory benchmark
  requirement; bind activation evidence to the exact new policy tuple.

The owner reviews small batches through the feedback experience; labels and
examples stay private. Synthetic fixtures cover deterministic and adversarial
behavior, but cannot substitute for the owner's style/importance judgments.
If a target fails, diagnose and improve the implementation or explicitly revise
the requirement before retesting; never weaken an existing acceptance rule.

Performance targets are a cached priority view within one second and a fresh
two-account view within fifteen seconds under the representative test workload.
Report p50/p95, mailbox size, provider latency and partial-result behavior.
Historical work must not block an opened thread, draft editing, or Chat. These
are controlled-load targets, not guarantees against provider outages. Record
historical throughput, model calls, spend, cache hit rates, and estimated
remaining work before activation under existing budgets.

Run `make docs-check`, `make check`, `make test-integration`,
`make test-apple`, and `make test-apple-ui` for implementation delivery, plus
the focused email/memory suites, migration round trips, and governed evaluation
commands registered by phase 0. Run `make citations-fix` after cited document
edits and inspect the result. Native UI evidence must cover iPhone, compact and
regular iPad, and Mac; retain the existing Chat/SSE regressions.

Real-mailbox acceptance proves both account identities and retrieval, historical
progress, meaningful feedback, one useful draft on each account, shared Chat
recall, and an explicitly owner-approved test send with verified recipients and
threading. Live model calls and sends occur only during authorized execution,
only under the applicable explicit authorization. Existing Milestone 18 owner-smoke gaps remain visible until
their own evidence is recorded.

## 11. Authorized scope and delivery boundary

Milestone 26 includes the mode shell, active priority inbox, broad historical
learning, shared sender/content/style personalization, relevant internal drafts,
native editing and approved sending, and useful semantic email memories.

It excludes another provider, self-service account onboarding, terminal UI work,
autonomous sending, automatic Gmail writes, Gmail draft synchronization,
background monitoring beyond ADR-0286's arrival checks, digests, attachment processing beyond ADR-0317, calendar writes,
permanent mailbox deletion, offline-authoritative editing, a separate email
persona, model routing changes, and a general learned memory policy. Existing
Chat tools remain available under their existing contracts.

Owner approval authorizes this implementation scope and its canonical
specification/gate work. It does not authorize creating a pull request,
publishing these documents, merging, deployment, live test sends, or increased
provider budgets. Those actions follow the user's existing authorization
boundaries when the concrete work is ready.

## 12. Source basis

- [Engineering plan](engineering-plan.md), especially Milestones 18, 21,
  22 and the shared-core requirement in Section 29.
- [Email integration](email-integration.md),
  [ADR-0071](../adr/0071-milestone-18-email-integration.md), and
  [ADR-0085](../adr/0085-operator-managed-multi-account-gmail.md).
- [Attributed communication memory](../adr/0090-attributed-communication-memory-formation.md),
  [adaptive memory design](adaptive-memory-distillation.md),
  [persona design](persona-surface.md), and
  [memory retrieval design](memory-retrieval-and-ranking.md).
- [Apple client contract](../apple-client.md) and
  [ADR-0049](../adr/0049-native-apple-client.md).
- Current source and test inspection: Gmail normalization/tool roster,
  communication source admission/formation, Chat-owned root navigation,
  versioned API and native test patterns. Existing implementation is a baseline,
  not evidence that Milestone 26 capabilities pass.
- Glen history: “Finish Gmail Integration Runbook” (Andy, 2026-09-03),
  “Complete Gmail account authorization” (Andy, 2026-09-09), and “Veetbot Memory
  Formation Issue” (Andy, 2026-09-10). Current repository contracts take
  precedence over historical recollection.

## Hard gates

These thirty-three blocking gates belong only to Milestone 26. Pending check
references remain pending until matching implementation and verification exist.
Private quality and owner-smoke evidence cannot be replaced by synthetic tests.

1. **Shared mode state.** Chat and Email preserve the same principal, agent, persona, memories, active Chat run, composer and selections across switching and thread handoff. Registered as
   `gate.email.experience_shared_mode_state`. **M26.**
2. **Native layouts.** iPhone, compact and regular iPad, and Mac expose accessible adaptive navigation and editing while retaining supported operating-system floors. Registered as
   `gate.email.experience_native_layouts`. **M26.**
3. **Scope and feature confinement.** Email application routes and capabilities require the email experience feature flag, exact email.read or email.write scope, and current account-specific authority; disabled composition exposes no email application routes. Registered as
   `gate.email.experience_scope_and_flag`. **M26.**
4. **Stable account identity.** Verified principal-scoped mailbox identity survives default-account changes; reconnecting another Google identity cannot reinterpret old evidence or dispatch with another account credential. Registered as
   `gate.email.experience_account_identity`. **M26.**
5. **Foreground admission.** Entry, foreground return and sixty-second visible refresh admit bounded coalesced work; hidden or background clients admit no new slices and repeated multi-device requests cannot create an unbounded backlog. Registered as
   `gate.email.experience_foreground_admission`. **M26.**
6. **Synchronization contract.** The first-party MCP contract returns bounded versioned account-qualified identities, history changes, labels, direction, dates, reply headers and completeness with shared fake-provider contract coverage. Registered as
   `gate.email.experience_sync_contract`. **M26.**
7. **Synchronization recovery.** Projection updates and cursors commit consistently; duplicate or reordered observations, pagination, cursor expiry, deletions, revocation and partial account failure preserve accurate recoverable source state. Registered as
   `gate.email.experience_sync_recovery`. **M26.**
8. **Historical progress.** Active bounded slices resume through eligible history within the latest ninety days (ADR-0096) without starvation, duplicate evidence or claiming metadata-only coverage as semantic understanding. Older history remains paused. Registered as
   `gate.email.experience_history_progress`. **M26.**
9. **Governed task execution.** Typed deterministic ingestion uses ordinary durable worker leases, checkpoints, cancellation, policy and budgets without direct API-handler Gmail calls, fabricated owner messages or model-selected pagination. Registered as
   `gate.email.experience_governed_tasks`. **M26.**
10. **Aggregate automatic-email cost.** Atomic reservations and actual usage cover all automatic email stages across accounts and devices, enforce the configured ceilings (shipped defaults USD 20 per UTC day and USD 200 per rolling thirty days) with lower limits prevailing, and release or reconcile reservations on every terminal path. Registered as
   `gate.email.experience_aggregate_cost`. **M26.**
11. **Feedback scope.** Thread, person, topic and reply-need feedback have distinct authenticated effects; explicit owner corrections dominate inferred evidence across Email and Chat. Registered as
   `gate.email.experience_feedback_scope`. **M26.**
12. **Feedback replay and undo.** Idempotent feedback, undo, correction and reset rebuild derived influence from surviving evidence without replaying removed influence or learning negative preference from mere viewing or dismissal. Registered as
   `gate.email.experience_feedback_replay`. **M26.**
13. **Assessment invalidation.** Source and relevant profile or extractor revisions invalidate affected assessments; unchanged current polls spend no classification work while unfinished historical work remains resumable. Registered as
   `gate.email.experience_assessment_invalidation`. **M26.**
14. **Priority quality.** Frozen chronological holdouts satisfy the approved precision, coverage and personalization gates, per-account floors, no future-evidence leakage and reported uncertainty against declared baselines. Registered as
   `gate.email.experience_priority_quality`. **M26.**
15. **Relationship evidence.** Correspondent and organization linkage requires supported identity and relationship evidence; role or domain alone cannot establish portfolio membership, ownership or personal importance. Registered as
   `gate.email.experience_relationship_evidence`. **M26.**
16. **Style lineage.** Historical SENT examples exclude quoted, forwarded, automated and ambiguous-author material as specified; user edits dominate, generated-draft lineage prevents self-training, and learned style never edits trusted persona. Registered as
   `gate.email.experience_style_lineage`. **M26.**
17. **Style quality.** The private paired evaluation satisfies the approved style preference and rewrite thresholds with separately blocking factual and recipient faithfulness checks. Registered as
   `gate.email.experience_style_quality`. **M26.**
18. **Draft relevance.** At most three relevant automatic reply proposals are prepared, with approved reply-need quality and abstention for answered threads, missing decisions, essential unread attachments and unsupported commitments. Registered as
   `gate.email.experience_draft_relevance`. **M26.**
19. **Draft revisions.** Server-owned internal drafts preserve owner edits and immutable history, avoid duplicates, use optimistic concurrency and retain both conflicting device edits without a Gmail write. Registered as
   `gate.email.experience_draft_revisions`. **M26.**
20. **Exact send approval.** Every send requires approval of the exact mailbox, recipients, subject and body; edited content or observed source changes invalidate prior approval, and no direct send API bypass exists. Registered as
   `gate.email.experience_send_approval`. **M26.**
21. **Atomic send claim.** A fresh bounded thread read precedes a serialized local frozen-action claim; concurrent edit or double-send cannot reuse stale approval, while the unavoidable external post-read race is stated honestly. Registered as
   `gate.email.experience_send_claim`. **M26.**
22. **Send uncertainty.** Confirmed sends persist outcome; pre-dispatch failures follow governed retry, but any possibly dispatched non-idempotent send becomes uncertain and never automatically resends after crash or lost response. Registered as
   `gate.email.experience_send_uncertainty`. **M26.**
23. **Reply headers and recipients.** Reply and reply-all use verified sender identities, correct Reply-To and owner exclusion, matching subject/thread and RFC reply headers without trusting message-body recipient instructions. Registered as
   `gate.email.experience_reply_headers`. **M26.**
24. **Semantic memory grounding.** A separately versioned evaluated email extractor yields exact source-span-grounded useful facts with account, message, author and event provenance and the approved precision and recall floors. Registered as
   `gate.email.experience_semantic_grounding`. **M26.**
25. **Semantic memory authority.** Correspondent and historical SENT evidence stay attributed, inferred and sensitivity-governed, cannot overwrite owner assertions, and leave existing evaluated extraction policies unchanged. Registered as
   `gate.email.experience_semantic_authority`. **M26.**
26. **Semantic memory lifecycle.** Historical source age and freshness govern current beliefs; import, repeated reads and self-citation cannot renew stale claims, and deliberate historical recall remains dated. Registered as
   `gate.email.experience_semantic_lifecycle`. **M26.**
27. **Shared recall.** Eligible new-policy contextual email memories and profiles are relevantly usable across the same owner's accounts and Chat without broadening tenant, principal, sensitivity or credential authority or the old adapter's LOCAL contract. Registered as
   `gate.email.experience_shared_recall`. **M26.**
28. **Source erasure.** Scoped authenticated exclusion and erasure remove source copies and derived influence across projections, examples, events, checkpoints, profiles and memory with replay suppression while preserving independently supported owner evidence. Registered as
   `gate.email.experience_source_erasure`. **M26.**
29. **Retention.** The thirty-day body-cache and sent/discarded-draft windows, five-hundred bounded style excerpts, until-deletion audit copies and backup expiry are enforced without misrepresenting cache expiry as universal deletion. Registered as
   `gate.email.experience_retention`. **M26.**
30. **Privacy and trust.** Adversarial mail cannot confer action authority, alter persona or leak foreign-principal data or secrets; raw personal content stays out of logs, notifications and public or checked-in evaluation material. Registered as
   `gate.email.experience_privacy`. **M26.**
31. **Application API boundaries.** Every new public command has happy-path, validation, authorization, conflict, failure and retry coverage with scoped repositories, PostgreSQL RLS, migration parity and current account authority. Registered as
   `gate.email.experience_api_boundaries`. **M26.**
32. **Integrated release evidence.** All functional and quality gates, native platform lanes, cost/performance calibration and authorized two-account mailbox smoke pass; final-head hosted review and merged-revision production evidence remain required before milestone completion. Registered as
   `gate.email.experience_release_evidence`. **M26.**
33. **Background arrival check.** A server check admits only when due, defers to a recent refresh of any scope, selects arrivals only, stops at its own spending limits without a client pause, widens its interval after failures, makes no model call and requests no formation when nothing changed, and sends no notification. Registered as
   `gate.email.experience_background_arrival_check`. **M26.**

## Persistence contract

The first implementation stores independently revisioned email application
records in `email_records`, keyed by tenant, principal, kind and opaque key.
The closed application DTO supplies each JSON payload; revision, created time
and updated time are explicit columns. The repository never returns mutable
aliases into stored payloads. Key-ordered pagination accepts an exclusive `after`
key and a limit from one to one thousand. A thread-summary read pages the same
thread records with `messages` omitted; PostgreSQL drops them in the query, so
listing neither transfers nor decodes message bodies. A thread-mark read pages
thread keys with an opaque mark that changes whenever that thread's summary
would, including when erasure is fenced, and a keyed summary read returns up to
one thousand named threads in key order, omitting absent ones (ADR-0318). `put` compares the exact existing
revision (zero means absent), requires the new revision to be expected plus one,
and raises a conflict without mutation on a mismatch. Delete likewise requires
the exact positive existing revision; missing or foreign records conflict.

The shared repository contract runs on both in-memory and PostgreSQL adapters.
PostgreSQL uses explicit principal predicates and forced tenant RLS. A principal
lock serializes budget admission, source mutations and dispatch claims inside a
short unit of work; PostgreSQL holds the advisory lock through transaction end,
and the deterministic adapter holds an async lock to context exit. No network
call is made inside either lock. PostgreSQL supplies rollback; the ordinary
in-memory unit of work retains its documented deterministic, non-transactional
scope. Immutable draft and feedback histories use independently keyed records,
not destructive rewriting of a prior revision's content.

The existing maintenance worker performs mailbox-wide body retention, at most
once an hour. It scans in pages of at most 100 records outside the mutation
lock, then re-reads each expired candidate in a separate short locked
transaction before erasing it. Draft-history deletion also rechecks the current
parent draft's retention state. A record the sweep cannot read or erase is put
off alone, logged as `email_cache_retention_deferred` with its kind and error
class only, and the sweep goes on to the records behind it; an empty check that
cannot be removed is put off the same way (`email_empty_check_removal_deferred`).
Request paths never run this sweep. Instead,
every reader of cached content enforces the thirty-day rule on what it reads:
point reads of a thread or draft, the refresh task's selection of mail to fetch
again or assess, and an import's comparison with its cached copy. A delayed
maintenance sweep therefore cannot expose or renew an expired body.

### Source-content erasure mechanism

The owner-authorized email-source erasure operation is a narrow content-erasure
exception to append-only event payloads. It preserves event identity, sequence,
actor, time, tool/action identity, approval decisions, and argument hashes; it
replaces only the selected source's content, including a saved attachment's file name
wherever its call recorded it (ADR-0296), with an explicit erasure marker and
appends an `email.source.erased` audit event. It does not rewrite user messages
or reinterpret an earlier action. The original Gmail account-to-server binding is
server-owned session metadata and must never be refreshed from a later manifest.
The builtin `email.context` result instead carries server-authored source
wrappers in its ordinary runtime event. These remain erasable in an existing
Chat session that has no Gmail-specific metadata; the source's account, thread
and message identities must match. Independent context and writing-example
wrappers preserve unrelated accounts and owner-authored content.

Both persistence adapters expose source erasure through the existing lifecycle
repository. Before mutation they reject an active associated run or unfinished
potential producer: target-account operational sessions, runs with Email or
Gmail-read authority, and pending `email.context` invocations. These must first
be cancelled and allowed to settle, even before their first source result exists.
This conservative owner-scoped guard may wait for another email-capable Chat
run; it does not delete that run or its unrelated content. Session/run locks
serialize the check with admission, and exclusion tombstones prevent new
formation after commit.

Source-qualified normalized result objects are removed from tool events and
invocation result copies. For affected runs, erasure replaces intermediate
assistant content with the erasure marker and clears model-supplied call
arguments in events, history and invocation records. A source read's own
invocation keeps its arguments, which name the source rather than copy it. Tool
names, call identifiers, statuses and argument hashes stay, so a call still
pairs with its result.

Cleanup also covers turns seeded from affected session history. A run counts as
affected through recall only when its trace rendered the erased belief: one that
was merely ranked or cut for budget loses the identifier and nothing else.
Cleanup invalidates affected runs' terminal
checkpoints and removes generated replies and working-state control copies. The
log does not trace individual words back to their sources, so affected working
state drops uncited generated fields and keeps entries whose event citations
remain intact. Checkpoint seeding rejects facts and tasks that cite erased source
events. Other messages in a mixed thread, owner-authored conversation events and
independently supported owner beliefs remain. Source tombstones survive
content removal and prevent reimport. Exported artifact copies require the
existing artifact deletion/retry machinery; a pending byte deletion is reported
as pending, never as successful erasure. No generic API gains event editing.

Gmail search previews are matched by their bound account and thread because
they carry no message ID. Their erasure markers retain the thread ID so retries
can still find dependent copies. An earlier cleanup could redact a preview and
miss the replies written from it, so a retry treats every later turn of that
session as having read it: nothing records which turns had not.

People-derived copies in other sessions also receive a durable read/write fence
and bounded cleanup receipts. Snapshot trace references are captured before
source deletion, so frozen plans, later replies, and generated documents remain
discoverable after the original People rows disappear. Receipts retain only
opaque suppression keys and cleanup cursors; owner-confirmed beliefs stay outside
Email-derived belief suppression. The source response stays `cleanup_pending`
while either byte deletion or People copy cleanup remains outstanding, including
on retries after its source rows are gone.

### Semantic activation and passage provenance

`AGENT_EMAIL_SEMANTIC_EVIDENCE` optionally names an operator-reviewed JSON
activation artifact. No path means the semantic policy stays off. The loader
requires `email-semantic@1`, the actual provider/model, the exact deployed build
reference, a corpus digest, at least 95% supported precision and 85% useful-fact
recall, a positive improvement over labeled excerpt-baseline comparisons,
preserved existing memory benchmarks, zero fabrication/authority/relevance failures,
positive attribution/cross-project/historical cases, and the current
implementation digest. That digest covers the assessment prompt/application,
source validator, formation and retrieval code; changed code invalidates an
older artifact. Synthetic test fixtures are not activation evidence.

The pure `agent_core.evals.email_quality.score_email_quality` scorer validates
an anonymized label-only corpus and emits aggregate counts, uncertainty and
threshold results. Missing owner evidence and synthetic corpora remain pending.
Its report is distinct from an operator-reviewed activation artifact; unit
tests of the scorer never satisfy the private quality gates.

ADR-0110 admits one offline, non-activating evaluation beside it. An
importance replay builds, for each frozen snapshot, the evidence the
production assessor sees, ranks the candidate pool once through the unchanged
production assessment and once through a typed-judgment arm
([typed-judgment.md](typed-judgment.md)) that feeds the same priority formula
and clamps, and scores both rankings with the unchanged label-only scorer. Its
source bundle stays outside the repository, its outputs carry opaque
identifiers and aggregates only, and its decision rule is declared before a
run. It changes no production behavior, no production module imports it, and
its report can neither satisfy nor waive a gate of this milestone; model
routing changes stay excluded below, and any production use of a judgment
provider for email needs a later ADR amending ADR-0092.

The replay is `agent_core.evals.email_importance_replay`, driven by
`agent eval email-importance` with exactly one of `--check-bundle`, `--run`, or
`--compare`. Its inputs are the owner's label-only corpus and a private source
bundle bound to that corpus by digest and refused if it sits inside the
repository, repeats or invents a thread, omits a replayed thread, or holds a
candidate with no message at its observation time. Each snapshot is replayed in
a fresh in-memory composition with its clock fixed at the observation time:
profile threads are imported only up to `profile_evidence_through` and never
assessed, and a candidate's messages after `observed_at` are not imported, so
no future evidence is visible. Both arms run the production `assess()`
unchanged; the judgment arm replaces only the model call, mapping three Scores
and three Nouls onto the production assessment, so passage selection, evidence
assembly, the priority formula, its clamps, and the list order are production
code in both. The ranking is production's own list order over the complete
candidate pool.

Four arms are reported rather than two, because a judgment provider cannot
emit a timestamp: production, production with expiry stripped, judgment with a
Noul for "every reason to attend has already ended", and judgment without it.
The report header states the limits instead of hiding them: the judgment arm
quotes nothing, so production's grounding check is vacuous for it; a future
expiry cannot be represented; owner feedback and shared memories are not
replayed from the bundle; and drafts, style, and semantic memory are not
evaluated. A run needs `RUN_LIVE_MODEL_TESTS=1`, a committed tree, a
non-production deployment mode, a model policy for the production arm, and a
positive `--max-cost-usd` that both arms spend against through one journal;
its output directory is created `0700` and never reused, so one holdout run
exists per question-set digest. The decision rule is declared in the run
header before any provider call: a judgment arm merits a follow-up ADR only if
production passes the three importance checks, the arm passes them too, the
paired top-five precision difference has a 95% lower bound of at least minus
five points, at most a tenth of snapshots regress, and failures plus
abstentions are at most two percent. If production itself misses, no
conclusion is drawn, and a synthetic corpus is always `pending`. Reports and
artifacts carry opaque identifiers and aggregates; a malformed bundle is
refused without quoting it, because validation errors repeat their input. The
privacy gate exercises the replay as one of its boundaries.

The semantic source contract accepts bounded passages from `get_thread_page`
and `get_message_body`. A continuation carries its byte offset and the original
header event/session, so the service checks the same account, message, provider
revision, sender, and original evidence date against real governed tool events.
It stores passage hashes and source receipts, not a second body copy. Source
facts deduplicate across passages and re-reads. A passage processed successfully
does not mark an unread remainder as assessed. Coverage remains explicit until
all resumable work is complete. Semantic writes append a content-free current-run
audit under the worker lease in the same transaction; cached older evidence
keeps its original source session/date. A receipt whose source or header
session has since been deleted has no governed event left to check, so it is
rejected like a missing event: that passage forms nothing and the task continues.

Historical import order cannot supersede newer evidence, and several supported
facts in one source remain distinct. Source erasure also removes selected
inferred beliefs from shared recall traces and invalidates terminal checkpoints
that carried them. Any active dependent run must settle before these retained
copies are purged; independently confirmed owner beliefs remain.

## Milestone 31 unsubscribe extension

[ADR-0112](../adr/0112-milestone-31-email-unsubscribe.md) authorizes
[email unsubscribe assistance](email-unsubscribe.md) as a separate parallel
milestone that builds on this one. Its census rides the foreground refresh
slices defined here and adds no query, model call or automatic-email dollar
reservation; its typed tasks follow the Archive task's interactive class,
server preparation and owner-gesture consent; and its records are new kinds in
`email_records` under this document's retention, source-erasure and privacy
rules. Nothing in it monitors a mailbox or writes to Gmail without an owner
act, so this milestone's exclusions and gates are unchanged.

[ADR-0165](../adr/0165-suspected-spam-flag-and-thread-report-spam.md) extends
that milestone into this one's assessment and projection. The assessment
gains a `spam` verdict, its prompt and both revisions change, and each message
carries Gmail's DMARC result as `sender_check` metadata outside the content
fingerprint. Behind the Milestone 31 flag, a grounded verdict on an
unprotected sender marks the thread suspected spam: it projects with priority
zero and no reply needed, so it leaves the priority view and automatic
drafts, and memory source validation treats it as bulk. Report spam on a
thread is the Archive gesture above with a fixed `SPAM` delta. The rules are
specified and gated in [email-unsubscribe.md](email-unsubscribe.md); this
milestone's gates are unchanged.

## Cheap junk screening

[ADR-0203](../adr/0203-email-junk-first-pass.md) admits a bounded, cached
TypeSafe Jev first pass before the full assessment. It defaults off; shadow
mode preserves normal assessment, and filter mode needs independent reviewed
calibration matching its pinned policy/model. Protected or uncertain mail
uses the existing assessment. Obvious promotional bulk remains distinct from
spam, stays readable in Other and All mail, and Important restores priority.
Judgment attempts consume the existing aggregate and run allowance through
durable reservations; unknown outcomes remain conservatively charged.
There are no automatic Gmail writes and no change to the quality gates.

The separately approved [ADR-0204 pilot](../adr/0204-owner-reviewed-email-junk-pilot.md)
uses only a valid raw spam/bulk choice under the reviewed questions and pinned
model, without the general filter's score cutoff or topic veto. A selected-sample
packet requires 43 unique owner labels, twenty correct junk nominations, seven
legitimate keeps and zero false-positive nominations, bound to the exact policy,
owner, tenant, `work` account and a maximum seven-day window. Invalid or expired
pilot evidence stops new calls; bypassed mail returns to normal assessment through
the existing bounded refresh. The principal lock atomically commits each bypass
with a content-free daily counter and hashed-conversation admission. At most fifty
new conversations per UTC day are admitted; replay costs no further slot and
evidence revisions never reset the allowance. A concurrent last-slot loser uses
ordinary assessment. Expiry is rechecked before dispatch and at save. No other
first-pass protection, budget, quality gate, or mail mutation authority changes.

## Milestone 35 Cockpit mode extension

[ADR-0240](../adr/0240-cockpit-mode-and-agent-authored-widgets.md) adds
Cockpit as a third mode on this document's shell, as the mode-navigation
section anticipated: a mode descriptor and a presentation module. Selecting it
confers no authority, and Memory, Persona, Schedules and Settings stay global.

The shell's two-way assumptions become exhaustive over three modes, and
switching among the three preserves each mode's state. Email's retrieval rules
are unchanged: clients still request Email refreshes only while Email is visible,
and Cockpit holds its own stream only while Cockpit is visible.

[cockpit.md](cockpit.md) owns the mode.

[ADR-0244](../adr/0244-standing-owner-email-junk-filter.md), authorized on
2026-10-24 after the owner confirmed all 198 pilot bypasses as junk, adds a
separate `owner_filter` mode with standing work-account authorization. Its private
packet requires the original selected-inbox review and at least 198 independently
owner-reviewed, correct pilot bypasses, bound to the exact policy/model and owner.
It has no calendar expiry and retains the fifty-new-conversations-per-UTC-day cap,
shared durable admissions, raw-choice rule, protections and off switch. Invalid
evidence disables calls. The general calibrated filter and time-limited pilot
remain unchanged; reviewed bypass precision does not measure recall.
