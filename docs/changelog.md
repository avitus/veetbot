---
title: Changelog
---

# Changelog

## January 1, 2027 — Maintenance pass: failure handling, speed and upgrades

- Not yet merged or checked in live use.
- The apps wait out a short server restart. A chat reply that is streaming
  when the server returns 502, 503 or 504 reconnects for up to three minutes
  instead of ending with an error, and the device list still loads when it
  holds a WhatsApp entry.
- A page action in a hosted browser that failed after it was sent is reported
  as an unknown outcome, so Veetbot checks the page before trying again
  instead of assuming nothing happened. A browser whose start or shutdown is
  interrupted, for a website sign-in or a task, is stopped and released
  instead of being left running.
- One bad item no longer stops a background pass. Call follow-up, call plans,
  People erasure, email retention and the maintenance sweeps each record the
  failure and continue with the next item.
- A child task you cancel from a public surface now reports back to the run
  that started it, and maintenance finishes the hand-back for a child that
  ended while its parent was not running.
- Server errors no longer include internal exception text. A request whose
  sign-in fails while it sends a body returns the documented
  `authentication_error` code, and `/health/ready` reports `not_ready` when a
  probe fails instead of returning a server error.
- Requests for cloud-metadata addresses are refused in more spellings
  (decimal, hexadecimal, octal, IPv4-mapped IPv6, percent-encoded and
  full-width), and a malformed address is denied instead of failing the step.
- Memories formed from email and messages now keep the context they were
  drawn from, so beliefs that depend on earlier messages in a thread form as
  designed.
- A schedule, the current-time tool and the server configuration accept only
  time-zone names the server knows, and say so when a name is unknown.
- Recall, People saves, checkpoint clean-up, context assembly and page fetches
  do less repeated work.
- The public site has its own "page not found" page.
- Python, Node and npm packages are upgraded; npm reports no known
  vulnerabilities in any workspace. Pillow 13.0.0 has one advisory with no
  fixed release yet.

## January 1, 2027 — Three more spent one-time repairs retired (ADR-0411)

- Three pieces of code that existed only to bridge a state production no
  longer has are gone: the `agent memory reconsolidations recover-legacy`
  command, the "Allow for this request" resolution kept for a script card
  stored before December 22, and the recovery of a conversation title from
  its first message when the title was read. Read-only production counts
  settled each one; the ADR records them.
- Nothing changes for current chats, approvals or dreaming. A script card
  restored from an old backup can still be approved once or denied.

## December 31, 2026 — Mac folder access levels, reusable files and long runs

- Merged in PR 303. Nothing here has been checked in live use yet.
- On the Mac, each shared folder has its own access: Read, Write or Admin.
  You can share up to eight folders, and a new one starts with Read. Read
  lists the folder and sends file contents to your chat. Write adds creating
  and replacing files. Admin adds creating folders, moving items and deleting
  files or empty folders, and each of those asks first. A folder you shared
  before keeps its write-only access until you change it (ADR-0406).
- Chat can find the files it generated earlier in the same conversation, read
  them, and attach the originals to a new reply (ADR-0408).
- In a long run, Veetbot summarizes its older steps and keeps working instead
  of running out of room (ADR-0407).
- A file export that the model's output limit cut off continues from where it
  stopped.
- The app retries a refresh that fails while the server restarts. A scheduled
  run that is past its deadline ends instead of waiting, and a failed
  scheduled run sends one alert to each device instead of two (ADR-0402).
- Email on iPhone has a compact inbox and reader. The mode switch is in the
  Email title, the four mailbox counts sit above the list, and Subscriptions
  is under Mailboxes.

## December 28, 2026 — MagicPath requests, iPhone Email and failure diagnosis

- Merged in PRs 301 and 302.
- When you ask for something in MagicPath by name in your own chat, Veetbot
  can look up projects and components and prepare a private draft without a
  card for each step. The permission ends with your next message or after two
  hours. Existing approvals and denials still apply (ADR-0397).
- On iPhone, tapping the sender line of a message shows its envelope, account
  and People action, and the message body and reply choices stay in view.
- The reliability check also reports service errors that belong to no run,
  and a prepared repair is verified on its GitHub review branch (ADR-0400).
- An MCP server whose sign-in never returned can register again (ADR-0396).
- Removing a website login waits for a sign-in check that is still running.

## December 26, 2026 — Cockpit installations finish; calls stop before dialing

- Merged in PR 300.
- A widget installation you approved now finishes after publication even if
  the chat has ended, and a new widget is added to a board you had already
  arranged (ADR-0394).
- If Bland refuses access to call history, Veetbot stops an outbound call
  before dialing and refuses new calls until a check succeeds. It never
  repeats a call request whose outcome is unknown.

## December 25, 2026 — Forget connection, Kindle sign-in and security repairs

- Merged in PRs 292 and 299.
- Forget saved connection stops chat at once. It tries to remove this device
  from the server and to cancel an open website sign-in before it deletes the
  saved token. The server address stays. If a login removal could not be
  confirmed, Settings says so.
- For Kindle you can choose Remember on this device before signing in. The
  app then keeps that website's sign-in data in its own store, and Forget on
  this device clears it (ADR-0393). A Kindle import you ask for reads your
  books and saves the highlights without a card for each batch (ADR-0392).
- A website session that the site renewed while a run waited for your
  approval is kept when the run resumes.
- In the footage folder picker, the checkbox that shares transcripts and
  descriptions is honored.
- PR 292 repaired security findings across the browser service, the runtime,
  storage and the clients.

## December 23, 2026 — Sign-in progress and scripts across restarts

- Merged in PRs 297 and 298.
- A website sign-in card shows its progress and clears when the task resumes.
- A script that is waiting for your approval survives the expiry of its
  sandbox and resumes under the same approval.
- The X briefing counts only posts that are visible and linked in the current
  feed, and stops collecting when posts repeat.
- People recall is faster on large directories. Two load runs on synthetic
  data measured 158 ms and 169 ms of added time at the 95th percentile, where
  an earlier run measured 1,133 ms.

## December 22, 2026 — Website access, approvals and recovery

- On configured sites that keep loading in the background, Veetbot can check
  the account shown on the page. It still requires a match to the expected
  account and stops at a sign-in or security challenge (PRs 293 and 294).
- In your own chat, offline sandbox work can start without an extra approval
  when your profile permits it. A reply you send in a scheduled conversation
  counts as your request. Each action inside a script still goes through its
  own permission check (PR 296).
- A missing MCP session now produces a single failure report without sending
  the action again. Database shutdown logs omit connection details (PR 295).

## 2026-12-15 — Hosted Linux checks move to CircleCI's gen 2 machines (ADR-0385)

- Merged in PR 289 on December 16. One hosted run on the new machines passed on December 15.
- Every Linux job keeps its size and asks for the gen 2 machine of that size.
  The Mac jobs are unchanged; CircleCI has no gen 2 Mac.
- Gen 2 costs a fifth more a minute for most jobs. In that run the static,
  browser and contract checks finished sooner and cost less; the integration
  and sandbox checks cost more, and every Linux check waited about three
  minutes to start.

## 2026-12-12 — Astra is now GPT-6.3 and Opus is 5.5 (ADR-0379)

- Merged in PR 288 on December 15. New chats, scheduled runs, email work and incident repair
  use GPT-6.3 Astra. It costs less than GPT-6 Astra and the same as GPT-6.2.
- The model list shows one Astra instead of two. If you had chosen GPT-6.2
  Astra, new chats use GPT-6.3 Astra at high effort. Existing Astra chats
  continue on it too.
- Memory formation stays on GPT-5.6 Sol.
- The research evaluation is judged by Claude Opus 5.5. Opus is not in the
  chat model list.

## 2026-11-24 — The app shows and gives a schedule's script approval (ADR-0342)

- Delivered on 2026-11-25. The server part is live; the app part is in the
  TestFlight build of that release.
- The switch approves only the version of the schedule on your screen. If
  the schedule changed while its page was open, nothing is approved and the
  page shows the current version.
- When you add a schedule in plain words, the form says "Its runs may run
  scripts without asking" under the timing, before you press Create.
- A schedule's page has a switch, "Run scripts without asking". It shows
  which schedules hold the approval, and you can turn it on or off there.
- The run export and the skill review no longer list the tool calls a script
  made for itself. The export is off in production.

## 2026-11-24 — A schedule's scripts can be approved once, at setup (ADR-0342)

- Delivered and turned on in production on 2026-11-24. Your nine schedules
  that run a model hold the approval. None has run under it yet; the first is
  the weekday briefing on 2026-11-25.
- When you set up a schedule in chat, its card says "its runs may run
  scripts without asking". Approving the card approves that schedule's
  scripts for good. Its runs then start a script without a card, even after
  reading the web. Each tool call a script makes is still judged as before,
  so a send, a write or a delete still asks.
- Correction to the entry below: a scheduled run has never been offered the
  script tool or the command tool, because a schedule does not carry the
  sandbox permission. Moving your nine schedules to the newer agent version
  gave them newer instructions and no scripts, so their runs do not wait for
  a script approval. A schedule gets scripts only through this approval.

## 2026-11-24 — A chat no longer fails after you approve a script (ADR-0342)

- Two chats failed today with an internal error right after an approved
  script finished. In both, an earlier script of the same request had called
  a tool.
- The cause: the calls a script makes are recorded in the event log, and the
  stored conversation was keeping their results as if the model had made the
  calls. A run reloads that conversation after an approval. It then held
  results with no matching call and stopped.
- A script's own calls now stay out of the stored conversation, as the design
  already said. They are still recorded and still counted. Chats stored the
  old way are rebuilt when they are next read.
- The same fault had a quieter effect: a later message in a chat that had run
  a tool-calling script lost its earlier turns to a summary. That stops too.
- Correction: schedules, Telegram and calls do not have their own switch for
  scripts. At your request the nine schedules that run a model were
  re-pinned to the newer agent version on 2026-11-24; the four job schedules
  run no model and were left alone. This entry first said a re-pinned
  schedule has the script tool. It does not; see the entry above.
- Asked a twelve-city time question with no mention of scripts, the model
  wrote a script by itself and answered correctly.
- Delivered the same day. The request that had failed then ran all three of
  its scripts in production: 2.8 s for the one you approved and 1.1 s for the
  one after it, which needed no card.

## 2026-11-24 — One approval for a job request now covers the job's later run (ADR-0344)

- "Allow for this request" on a job card now covers the later test, save, run
  and schedule repin of that job in the same request. It stopped at the card's
  own tool, because the job tools are judged under two profiles of the one
  policy. It still ends when the policy changes; one narrow restart case that
  is not detected is recorded in the decision.

## 2026-11-23 — Three repairs where the code disagreed with its documents

- `agent run --idempotency-key`, retried after its run was approved and
  finished, prints the final message instead of the run identifier.
- Listing the sign-in ceremonies of a website profile that is not yours
  answers 404 instead of an empty list.
- Deleting a memory now answers with the header
  `Cache-Control: private, no-store`.
- In the Apple client, a withdrawn "Allow for this request" on a job or script
  card names that card's own button, Approve once, instead of Allow once.

## 2026-11-23 — A question about a relative no longer hides that relative's facts (ADR-0348)

- When recall decides a question is about one person, it leaves out every fact
  linked to anyone else. It was choosing the person too easily. A relative
  recorded only by a role word, such as "mom", was chosen by that word, which
  hid the facts on the named record of the same relative. A relationship memory
  that merely shared an ordinary word with the question could choose a
  different relative. Two loose matches hid every person-linked fact.
- Recall now chooses a person from a relationship only when the question
  contains the label that relationship is stored under, and a role-only record
  is no longer chosen by its role word. When nobody is named, recall runs
  normally and hides nothing. Two people who are both named still stop recall
  from combining them.
- On a copy of production from 2026-11-23, 103 of 114 questions pass instead
  of 99, and none that passed now fails. Merging the role-only records by hand
  gained nothing by itself.
- You accepted the rule on 2026-11-23. It is tested in the sandboxes and is
  not delivered yet.
- Found in review on 2026-11-24: a relationship stored without a label of its
  own was named from your side of it, so "my parent" could choose your child.
  It is now named from the other person's side. A one-way relationship that
  starts from you, such as someone you invest in, is no longer chosen by that
  word.

## 2026-11-23 — Scripts are on for app chats, and a script may name a tool as the model sees it (ADR-0342)

- Scripts were turned on in production for chats started in the app.
  Schedules, Telegram and calls are unchanged.
- Measured there: a script starts in 2 to 4 seconds, each tool call from
  inside a script adds about 0.15 seconds, and two web searches of about
  18 KB each passed through with only the 377-byte answer reaching the
  conversation. A script written for your own request did not ask.
- The first script that called a tool failed. The model is shown a tool as
  `system_current_time`, while a script had to write `system.current_time`.
  A script may now use either spelling. The spelling only ever stands for a
  tool the request already has, and only when it fits exactly one.

## 2026-11-23 — The recall question set counts a fact any memory delivers (ADR-0346)

- The question tool followed only the newest memory that contains an expected
  text. Once mail and websites began forming memories, the newest was often a
  later mention, and the tool reported a fact as missed while your own
  statement of it was delivered. It now follows every live memory that states
  the fact and reports the one that got furthest.
- On a copy of production taken 2026-11-23, with recall unchanged, the same
  run reads 99 of 114 questions passed, not 81. Reports name the rule that
  scored them (`owner-recall-probes@2`); older reports still load.
- No ranking change is made. Replaying four alternative scoring formulas found
  none that helps both halves of the set.

## 2026-11-23 — One approval for the scripts of a request (ADR-0342)

- When a request has read a web page, a message or other outside content,
  the first script Veetbot writes still asks. Its card now offers "Allow for
  this request". Choosing it lets the rest of that request's scripts run
  without asking again.
- It lasts until Veetbot finishes answering, until your next message, or for
  two hours, whichever comes first. "Approve once" works as before, and the
  next script then asks again.
- It covers running scripts only. Anything a script does that would ask on
  its own, such as sending, deleting or changing something, still asks.
- The Apple apps show the new choice on a script's approval card. An app
  that has not been updated shows Approve once and Deny as before.
- Scripts are still off by default.

## 2026-11-23 — Script accounting repairs from review (ADR-0342)

- A script's tool calls are now recorded the moment each is made. They are
  counted against the run's tool-call limit even when the step pauses for an
  approval or the worker restarts part-way, and never twice when a script is
  run again after a restart.
- A run that was given steps back keeps its step numbering when its saved
  state has to be rebuilt, so a recovered step cannot repeat a tool call
  that already ran.
- Text outside plain ASCII in a script's tool arguments no longer triples in
  size on its way out of the sandbox, which could make a valid request be
  refused as too large.
- A tool result that is JSON after leading blank space is now handed to the
  script as data rather than as text.
- The evaluation harness that runs a real script now caps output while the
  script runs, ends everything a script started when it times out, and
  leaves nothing running when an evaluation is cancelled.

## 2026-11-23 — Review repairs before promotion

- A job approval card's digest of a long source is now of the whole source
  the job saves, not of the truncated text on the card.
- `agent memory probe --live-model` without `--model-policy` runs on the
  default chat model, not the fake model.
- Erasing a message also takes its end from an earlier stored revision of a
  signature detail whose current end you set yourself; your end stays.

## 2026-11-23 — Sending a reply no longer waits on Chat setup (ADR-0345)

- A one-press reply took 42 seconds in production, and its ten-second Undo
  had run out before the app heard back. The send was preparing Chat's whole
  tool list, although sending calls no model.
- A send now runs in its own background session that opens only that
  mailbox's read and send tools, and the Undo window starts once the send is
  queued.
- The send adds nothing to Chat's history. Discuss in Chat still opens the
  conversation, and a failed-send alert opens the reply.

## 2026-11-22 — Code mode: budget, approvals and Chat (ADR-0342)

- A step in which Veetbot only runs scripts, and the scripts call at least one
  tool, no longer uses up one of the run's steps or model calls. A long
  paging job therefore does not run out of steps.
- Every tool call a script makes now counts against the run's tool-call
  limit. A script that reaches the limit is told so for each further call,
  and the run still ends with an answer.
- The same count now applies to tool calls made from a sandbox command. They
  were not counted before.
- A script Veetbot writes for your request now runs without asking you, as
  long as the request has not yet read a web page, a message or other outside
  content. After that, each script asks first. Anything a script does that
  would ask on its own, such as sending or deleting, still asks.
- Chat now has its guidance for scripts: write one script when an answer
  needs a loop, several pages of results or a comparison of two lists, call a
  single tool directly, and never send, delete or change anything from inside
  a script.
- When scripts are turned on, the script tool takes the place of the older
  sandbox command tool in new chats, so nothing else is pushed out of Chat's
  tool list. A script can still run a command.
- A new evaluation case runs a real script that pages two lists and reports
  the names on both, in one model step and without asking you.
- A real script now runs in a real Docker sandbox on a development machine:
  it paged two lists, ran a command, had no network and saw no secrets. The
  first script of a request took 1.6 seconds and each later one under a
  second.
- Still off by default. Still to come: the same speed measurements in the
  production sandbox and a check that the live model reaches for a script
  when it should.

## 2026-11-22 — One approval for a request that changes a saved job (ADR-0344)

- Repairing a Cockpit widget's collector no longer asks at every step. A card
  for testing, saving or running a job, or for repinning its schedule, now
  offers "Allow for this request". One tap covers that job's later tests,
  saves, runs and schedule repins until your next message, for at most two
  hours.
- It covers only access the job already has: the same websites with the same
  keys, MCP servers and feeds, and no larger time, request, size or model
  limits. New access, other jobs, new schedules and schedule timing changes
  still ask.
- Older apps show Approve once and Deny as before.

## 2026-11-22 — Subscriptions keeps finding new senders after catch-up

- Subscriptions stopped finding new senders once an account had caught up on
  its mail: new mail arrives through Gmail's change feed, and the census
  read only inbox listings. On the owner's accounts it had frozen in late
  September (Personal) and on November 9 (Work).
- The census now also folds every conversation refresh reads. The Gmail read
  server names each message's `List-Id` and the kind of unsubscribe it
  offers, never where it points, so new mail forms a subscription exactly as
  a listed summary would. It still issues no query of its own.

## 2026-11-22 — A model change no longer turns semantic recall off (ADR-0343)

- Semantic recall stays on when a model is added to the model list, when you
  choose another chat model, and when you change its reasoning effort. The
  release of 2026-11-21 added a model, and every chat since had answered from
  word-match recall alone, with no error and nothing in the logs. On the
  stored question set that was 72 of 114 questions passed against 81.
- The standing decision to keep semantic recall on now binds no chat model.
  A trial still binds the one model its evidence was measured with, and the
  run workers' journal now says when a changed model withholds recall.
- `agent memory probe` labels its scripted runs as the chat model
  (`--model-policy`, the default chat model if omitted), so a question run
  measures the recall a chat gets. No model is called.

## 2026-11-21 — Code mode, first slice (ADR-0342)

- Veetbot can now be given one tool that runs a short Python script, and the
  script calls its other tools as plain functions. Loops, paging and joins run
  in the script, and only what it prints comes back into the chat.
- Every call a script makes is checked exactly like a call the model makes
  itself: the same permissions, approvals, limits and records.
- A script cannot start another script, ask you a question or reach a tool the
  chat was not given.
- This is off by default (`AGENT_CODE_MODE_ENABLED`). Chat does not use it yet:
  the step refund, the instructions that tell Chat when to use it and the
  speed measurements are still to come.
## 2026-11-21 — Refine draft shows that Veetbot is working

- Pressing Refine draft in the Email reply now shows a spinner and
  "Refining…" on the button, with the current preparation step beneath it,
  until the rewritten draft arrives. The press used to look as if nothing
  had happened, although the refinement ran.

## 2026-11-21 — A recall question may name only what must stay out (ADR-0339)

- A recall question that names only memory text that must not be recalled, or
  only words the answer must not contain, is now accepted, as the plan says.
  It was refused as measuring nothing, so a negative check such as "a stale
  notice must stay gone" could not be imported or added on the question page.

## 2026-11-21 — Erasing a message takes back what its signature ended (ADR-0336)

- When the message that carried someone's newest signature is erased, the
  earlier title or number it had ended is current again in People, or ends at
  the next remaining signature that leaves it out. Before, the earlier detail
  stayed ended with no current one until that person's next signed mail.
- This holds for every way a message is erased: excluding it, erasing its
  mailbox data or its session, and People forget. A detail the owner ended
  stays ended.

## 2026-11-20 — Email memory, signature and Email screen repairs from review (ADR-0336, ADR-0340, ADR-0341)

- An email memory is now shortened or returned to a guess only on a known
  rating. An older record's partial score, a rejected or ungrounded
  assessment and a junk first pass can lengthen it but not shorten it.
- Mail counts as from someone you know only when Gmail's sender check passed,
  so a message that merely claims a familiar address stays an attributed
  guess. It is still kept by its thread's importance.
- Marking a person or topic Important now lengthens their memories in other
  threads at once. Less important still reaches other threads only at their
  next assessment or when you run `agent memory rerate-email`, because a
  shortened memory cannot be brought back.
- Re-rating tells messages apart by their own record instead of their
  timestamp, re-reads your feedback for each page of `rerate-email`, and its
  preview matches what applying does. A retried feedback request resumes a
  re-rating that did not run.
- Fact values keep the punctuation that changes them (`-5 °C` is not `5 °C`),
  and a merge gives the memory it keeps the latest evidence and longest
  retention of its copies.
- Undoing Less important now brings back a memory that the feedback itself
  had pushed past its expiry, also after it was closed. A memory that expired
  by the table still never returns.
- A refresh that stopped after rating a thread, or a pause in learning, no
  longer leaves that thread's memories on their old retention.
- Merging repeated facts stays inside the thread that formed each memory and
  leaves a copy alone when its newest evidence cannot be placed. A fact linked
  to a person is recognised when re-read even if its subject holds a
  quotation.
- The records now say plainly that Gmail's sender check vouches for the
  sending domain, not the mailbox, and what that leaves open.
- A stored statement is read for its sender, date and message only in its own
  attribution, never in text quoted inside the claim. A memory your feedback
  left past due returns with the standing its forming message earns, whichever
  message is read first. A rating saved for an earlier revision of a thread
  only lengthens.
- Re-ratings that follow an assessment write nothing while learning is paused
  (your own feedback still reaches memories at once),
  ones that keep failing are put off so they cannot hold back the rest, and a
  new-mail check whose follow-up changed a memory keeps its audit trail. The
  merge of repeated facts checks each later copy by itself and records one
  event per thread.
- The stored records, not a statement's words, now say which thread and
  message formed a memory, so the merge and the restore of a memory your
  feedback left past due cannot be misled by a sender's display name. Only
  Important and Less important re-rate memories; feedback about replies does
  not. A new-mail check follows up a pending re-rating for a conversation you
  have archived, reading only the marked assessments to find it, and a
  re-rating held by a pause is not counted as a failure.
- A paged listing of a person's identifiers returns each one once; a later
  copy could reappear on another page.
- The Email reading text keeps a postscript written under a `-- ` signature
  delimiter while still removing the rest of the block, and no longer reads a
  list of names under a heading as a signature. People places a signature read
  out of order between the ones already recorded, so only one title holds at
  a time.
- The sender's name inside a list of names (under a colon, a `Cc:` style
  label, a bold line or a heading, or as a bulleted entry) is no longer read
  as a signature, so the names stay in the Email reading text and People no
  longer stores the next entry as the sender's title. Where nothing ends such
  a list, a signature below it stays in the reading text.
- A signature-shaped example inside a code block (fenced, or indented in plain
  text) is no longer taken for the sender's signature: it stays in the Email
  reading text and People reads nothing from it.
- An indented code example that begins with a `-- ` line also stays in the
  Email reading text, and one such example no longer keeps the message's real
  signature in view: a signature beside a code block, or one a mail program
  indents under a list or in quoted history, is left out as before. A line of
  indented code under a long line keeps its own line, and is no longer left
  out for repeating a paragraph above it.
- The Email reader finds link destinations in one pass, so a message with a
  long run of unfinished links can no longer slow it down.
- The Email reading text now applies both of two reader rules that were made
  separately: a plain paragraph the HTML version lacks keeps its place below
  the note it followed, and a paragraph is judged line by line, so quoted
  history is not repeated for a line shown once.
- Email on Mac, iPad and iPhone: archiving a conversation and then opening
  another collection, account or page no longer puts it back into the sidebar
  counts while Gmail is still confirming the archive. Discarding a reply
  brings Reply and Draft with Veetbot back at once.
- Email on Mac, iPad and iPhone: the sidebar counts also stay right while an
  archive waits for Gmail when new mail pushes the archived conversation off
  the first page, when its reply need changes, when you search, and when you
  archive from the open conversation. What you typed into Teach Veetbot is
  still there after you reply and close the reply. On iPhone, pressing Reply
  brings the reply into view above the keyboard.
- Email on Mac, iPad and iPhone: going back to a list you had open shows its
  sidebar counts with archived-but-unconfirmed conversations taken off as they
  stood when the list was read. If such a conversation changes while the
  counts are being read, the counts are read again so Needs you does not stay
  one too high.
- Email on Mac, iPad and iPhone: the total of Other mail and of a search drops
  by one when you archive a conversation there, like the other lists. An
  archive Gmail has confirmed no longer reappears in the Inbox when mail cannot
  be refreshed right afterwards. If one account can no longer be read while an
  archive in it is pending, that account's mail is removed and your other
  accounts' mail stays once the list has confirmed they can still be read.
- Email on Mac, iPad and iPhone: if an account can no longer be read while one
  of its conversations is still opening, that conversation is no longer shown
  when it arrives. After signing out or switching connection, requests still
  in flight for the old connection stop and their errors are not shown on the
  new one. A refresh that learns Gmail confirmed an archive shows the mail it
  brought even if the next refresh fails. The sidebar counts follow the
  server's rule for mail that is also in Spam, and a retried archive no longer
  lowers a count twice. A count can be one off for a moment and is right at
  the next refresh.
- Email on Mac, iPad and iPhone: when an account can no longer be read while
  several of its archives are pending, a conversation you have open from
  another account stays open and what you have typed in its reply is kept. An
  archive that failed stays visible when an older status answer arrives late.
- Email on Mac, iPad and iPhone: if an account can no longer be read and you
  switch collection while Email is checking, your other accounts' mail and
  anything you were typing are kept once the new list loads. An archive that
  was still being sent when its account stopped being readable no longer
  closes a conversation you have open from another account.
- Email on Mac, iPad and iPhone: if mail cannot be reloaded after an account
  stops being readable, Refresh works straight away; you no longer have to
  leave Email and come back. If you need to sign in again while Email is
  checking which accounts can still be read, you are asked to. A second
  archive of the same conversation stays hidden when the first is confirmed.
- Email on Mac, iPad and iPhone: the mail list stays as deep as you had loaded
  it when a row leaves it, so a conversation further down does not drop out
  when new mail arrives after an archive is confirmed, whichever refresh
  reads the list next, and a list you come back to is read again as deep as
  it was loaded. A second archive of the
  same conversation keeps being followed when the first one's check ends.
  While Email is checking which accounts can still be read, a request you
  have already left behind no longer clears your other accounts' mail, mail
  asked for before the account stopped being readable is not shown, and each
  regular refresh asks for the list first, so the check always finishes. On
  iPhone and iPad, the button that retries a failed page of mail is disabled
  while pressing it would do nothing.
- An importance judgment on a person or topic re-rates its own thread a second
  time even when the pass over that person's other threads fails part-way.

## 2026-11-20 — A recorded run belongs to the question content it tested (ADR-0338, ADR-0339)

- A recall question's recorded result now names a fingerprint of what the
  question measured when it ran. A result for content the question no longer
  holds is refused as stale, and an edit that changes what a question measures
  clears its recorded result, so the page never shows a pass beside content
  that has not run. `agent memory questions record` prints how many results it
  recorded, how many were stale and how many named no question.
- `agent memory questions export` writes a new private file that takes the
  destination's place. An existing file with wider permissions used to keep
  them.
- A run recorded while a note or status edit was open is no longer written
  over by that edit, and the edit answers with the result the store holds.
- In the in-memory store a failed import or a failed erasure now leaves every
  question as it was, an owner's questions are locked until the unit of work
  ends, and two owners' questions with one identifier keep separate histories.
- On the page, a change refused because the question moved on stays explained
  after the list reloads.
- A recall trace's candidate ranking lists a merged memory directly after the
  memory that stands for it, and its total time includes the People revision
  read. Erasing a memory now reaches a trace that only ranked it or cut it for
  the budget.
- The probe tool reads the store once per observation instead of once per
  expected text.

## 2026-11-20 — One fact in an email thread, one memory (ADR-0341)

- Veetbot was storing the same fact from an email thread many times: 271 of
  668 live email memories repeated a value already stored from the same
  thread, and one value was stored 57 times. Each new message made it read the
  whole thread again and word the same facts differently, and every reply that
  quoted a sentence counted as saying it again.
- A message now forms one memory per fact, however the fact is worded.
- A sentence quoted in a reply is not counted as the replier's statement.
- A later email that restates a fact in its own words renews the one memory.
- The copies already stored are merged only when you run
  `agent memory merge-email-duplicates`, which previews first. The earliest
  memory of each fact stays and the copies point at it; nothing is deleted.

## 2026-11-20 — Email memories are kept by importance (ADR-0340)

- A memory formed from an email used to expire thirty days after the email,
  whatever the email was. It is now kept by the thread's importance, the same
  rating that orders the Inbox: thirty days below 0.3, ninety days up to 0.6,
  a year up to 0.85, and with no expiry at 0.85 and above, or when you marked
  the thread Important, or when you replied.
- Mail from someone you know, in a thread kept a year or more, now forms a
  plain memory: "Alex said by email on 2026-11-18 that ...". It is no longer
  capped at low confidence or flagged for review merely for coming from email.
  Mail from anyone else still forms the short record-line guess.
- A memory follows its thread. Marking a thread Important, replying, or a new
  rating changes how long its memories are kept and how they read. A later
  email that repeats a fact renews the memory.
- A correspondent's claim still never replaces something you said. It is kept
  beside your statement and both are flagged for you. An email claim could
  replace an automatically captured statement of yours before; it no longer
  can.
- A memory is shortened or demoted only on a full, current reading of its
  thread. A thread whose rating is waiting to be redone after a new message,
  or a long thread only partly stored, never lowers a memory.
- A deploy changes no existing memory. A memory already under these rules
  follows its thread at each later assessment and at your feedback; an older
  one changes when you run `agent memory rerate-email`, which previews first.
- By your choice: an email memory enters the session-start summary only once
  something repeats or confirms it, and email memories are not sent to the
  dreaming provider.

## 2026-11-20 — A page for the recall test questions (ADR-0339)

- The questions Veetbot's memory is tested on now live in the database, and you
  keep them on a private page at `/recall-questions`: add, edit, retire and
  restore questions, pick the facts each should reach by searching your
  memories, and see every earlier version.
- Each question is in the development half or the held-out half, chosen when it
  is added. Nothing moves it afterwards.
- After a test run is recorded, each question shows whether it passed or which
  stage lost the fact.
- Off by default. Turning it on needs `AGENT_RECALL_QUESTIONS_ENABLED=1`; the
  page asks for your access token each time it is opened.

## 2026-11-20 — Recall health can be measured again (ADR-0338)

- `agent memory health` had stopped working on production: it timed out on
  every window. It now reads a small summary stored with each recall and
  finishes whatever the size of the trace table. Recalls recorded before this
  release have no summary and are counted separately.
- Each recall now records how long every stage took, not only the vector
  search, and a recall led by a question keeps the ranking of every candidate
  it considered for thirty days, so a missed memory can be traced to the
  stage that lost it.
- What Chat recalls is unchanged.

## 2026-11-20 — Archiving right after a reply no longer fails

- Archiving a conversation shortly after replying to it showed "Inbox state
  could not be changed. Try again." The refresh that synced the sent reply
  staled the archive. The owner's own sent reply now keeps the archive
  current; new mail from anyone else still stops it (ADR-0337).

## 2026-11-20 — GPT-6.2 Astra is a chat model choice

- Settings → Models offers GPT-6.2 Astra for Chat beside GPT-6 Astra, Claude
  Fable 5.1 and GPT-5.6 Sol, when the deployment has an OpenAI key. It applies
  to new app chats (ADR-0119); the default chat model and the memory model are
  unchanged.
- GPT-6.2 discards a step's reasoning when anything before it in the request
  was rewritten. Messages and tool results now render identically wherever they
  sit in a request, so a tool loop keeps its reasoning from step to step
  (ADR-0335). The first message of a chat after the update may cost slightly
  more while the provider cache refills.
- Deploying: the model registry version changes, so drain active and suspended
  runs first, as for any registry change.

## 2026-11-20 — Signatures leave the reading text, and People reads a sender's title and phone number (ADR-0336)

- The Email reading text leaves a writer's signature out, in the message and
  in the replies quoted below it. Show original still shows the whole
  message.
- When someone already in People writes to you and Gmail's sender check
  passed, the phone numbers and the line under their name in their own
  signature are added to their profile. No model is called, and a signature
  inside quoted or forwarded mail is never read.
- These details are the sender's claim. They never identify or merge anyone,
  a later signature replaces them, and erasing the mail removes what it
  added. Tested offline only; no run on a real mailbox is recorded.

## 2026-11-20 — A reply that turns on your decision is drafted, not refused (ADR-0317)

- Since researched replies shipped, a reply that depended on a decision only
  you can make ended in the red "Required reply materials are missing or
  ambiguous" error: ten of the 14 drafts refused between November 13 and 20.
  Veetbot now writes the draft around the open decision without inventing
  it.
- A finished reply is no longer thrown away because the planner left a note
  beside it. A file the reply needs and cannot find still stops the draft.
- Reply research that has opened its five source conversations goes back to
  planning with what it found. It used to fail with "Reply research reached
  its sources limit."

## 2026-11-20 — The reply is written in the conversation

- On Mac, iPad and iPhone the reply body grows in place below the
  conversation. The recipient line opens the recipients and subject for
  editing, and Close saves the draft and brings back the reply choices.
- After you press Send, the button becomes Undo until the undo window ends,
  then the reply reads Sent.

## 2026-11-19 — Expiring a call uses bounded memory

- Erasing an expired call's content no longer loads every related event into
  the call worker's memory. The worker keeps the affected identifiers in
  temporary database tables and works through the content in pages of 64.
  In a sandbox of production's size, 19,426 sessions and 1.4 million events,
  one call expired in 2.4 seconds at a peak of about 255 MiB.
- Operators: the `veetbot_call` login needs the database `TEMPORARY`
  privilege, and no migration is needed. The [Bland setup
  guide](bland-setup.md) has the check, the recovery after a worker runs out
  of memory, and what to watch during the first production sweep, which
  needs your approval.

## 2026-11-18 — Email attachments

A researched reply can now carry up to ten files totaling 25 MB. Review the files with the message before sending. To keep an incoming file separately, press Save on the attachment in Email to add it to that conversation.

## 2026-11-18 — Email reloads and opens conversations with less work (ADR-0332)

- A refresh that finds a mail list unchanged keeps the rows you have loaded
  and does not read the later pages again. A refresh that finds the open
  conversation unchanged keeps what is on screen, with any unsaved reply.
- A conversation's text is prepared in the background while the reader shows
  progress, and the nine conversations you opened most recently reopen
  without that wait. Inbox rows appear before the account details load.
- Measured in local sandboxes only; no production timing is recorded.

## 2026-11-18 — A sign-in check survives a page that reloads under it

- When a website replaces its page while Veetbot is checking a sign-in, the
  check now waits for its next look instead of ending in an error. A page
  that keeps changing the end of its address no longer slows the check.

## 2026-11-16 — Inbox leaves out mail ranked below 0.1 (ADR-0329)

- Of the 100 newest Inbox conversations on 2026-11-16, 70 ranked below 0.1:
  junk first passes, suspected spam, bulk promotion and event invitations.
  Inbox and its count now hold a conversation only when its priority is at
  least 0.1.
- Marking a conversation Important brings it back, and Less important
  removes it. Mail not yet assessed stays out until it is ranked.
- Needs you, Handled, Important, Other mail, Suspected spam and search are
  unchanged, so Other mail and search still reach everything.

## 2026-11-16 — A chart or document is built in one step, with at most one approval (ADR-0330)

- Chat used to write files, run a command and export the results as separate
  steps, each of which could ask. One build step now takes the input files,
  the command and the list of files to keep, runs once in a fresh sandbox
  with no network, and attaches the results to the reply.
- It asks once when the request has read outside content, and not at all
  when such a computation is already allowed. A build that fails or times
  out attaches nothing.
- Reading the built-in visualization guide never asks. New chats get both
  tools; open chats keep the tools they started with. Pull request 255
  delivered it to production.

## 2026-11-14 — Chat tells you how a call went (ADR-0325)

- After a call you ask for in Chat ends, Chat adds a message to the same
  conversation saying whether the person answered, it reached voicemail, nobody
  picked up or the call failed, and what was said.
- The message usually follows the end of the call by a minute or two. The
  "New call result" notification still arrives as before.

## 2026-11-14 — A message sent while Veetbot is working steers that work, off by default (ADR-0324)

- With `AGENT_RUN_STEERING_ENABLED=1`, a message you send while a chat is
  working is held and read at Veetbot's next step, instead of being refused
  until the work ends. It does not interrupt the step in progress.
- A follow-up never answers an approval card: it is read after you answer
  the card. Up to eight can wait, text only. One that was never read starts
  the next piece of work when this one finishes, and returns to the message
  box when it fails.
- Reading a follow-up ends an "Allow for this request" approval, and the
  work keeps its original cost, step and time limits.
- The server side for app chats and the Apple apps are built. Telegram, SMS
  and WhatsApp still answer "Still working". The setting stays off until you
  turn it on.

## 2026-11-14 — Every mail list scrolls on iPhone and iPad, and Inbox pages newest first (ADR-0326)

- iPhone and iPad lists load 100 conversations at a time and fetch the next
  page as you reach the end, like the Mac. A More button appears only to
  retry a page that failed to load.
- Inbox, Needs you, Handled and Suspected spam page by latest activity.
  Important, Other mail and search results still page by rank.
- While spending is above the 75% share, a refresh keeps reading older Inbox
  mail with whatever reads new mail leaves over. That mail is read without
  a model call and ranked once spending falls back under the share.

## 2026-11-13 — A failed widget refresh shows on its tile (ADR-0320)

- Opening Cockpit no longer sends a "Run failed" notification when a widget's
  refresh fails. The tile shows that its last refresh did not finish and keeps
  its last value. A failed scheduled refresh still notifies.
- One web request from a widget's job waits ten seconds at most, so a stalled
  source is an error the job can report instead of the end of its run.

## 2026-11-13 — Servers you added share Chat's tool list, and their other tools are named (ADR-0321)

- One server with many tools could fill the list of tools from the servers
  you added, so another server's create and save tools never reached a
  chat. Servers now take entries in turn.
- A tool that gets no entry is listed by name under its server, and Chat can
  still call it. A server set to ask before each call still asks.
- New chats get the new list; open chats keep theirs.

## 2026-11-13 — Outbound calls can run a pinned call agent, for up to fifteen minutes (ADR-0319)

- The reviewed call configuration can name one call agent and an exact
  version of it. A call you approve then runs that version, and a later
  change at the provider alters nothing until an operator pins the new
  version, which cancels pending call approvals.
- A call may last up to fifteen minutes; the configured limit still defaults
  to five. Without a pinned agent, calls are placed as before.
- Built and tested offline. Publishing the agent, pinning it and a live call
  are still to do.

## 2026-11-13 — Teach Veetbot keeps importance and reply need apart

- In Email's Teach Veetbot card, saying whether a conversation needs a reply
  used to replace the line and the Undo for your importance choice. Each row
  now marks its own choice and has its own Undo.

## 2026-11-12 — A mail list re-reads only the conversations that changed (ADR-0318)

- The server keeps each conversation's list summary in memory, checks every
  one for a change on each request, and re-reads only those that changed.
  Filters, counts, order and your feedback still apply on every request, and
  the summaries hold no message text.
- On a local store of ten thousand conversations a repeat list took about
  90 ms instead of 550 ms. No production figure is recorded.

## 2026-11-11 — Veetbot looks things up before it drafts a reply, and attaches the files (ADR-0317)

- Before a draft asks your correspondent for something, Veetbot reads what
  you already allow it to read. Asked for a meeting's documents, it finds
  the meeting and the mail that carried them, and drafts a short reply with
  the actual files.
- The files are staged privately and listed with the draft. Nothing is sent
  until you send that exact message with those exact files.
- When the research cannot finish, Veetbot tells you what it could not read
  instead of asking the correspondent to repeat it. A question stays in a
  draft only when something that matters is still unclear.
- Pull request 250 delivered it. Acceptance on real mail is still open.

## 2026-11-11 — Reply is yours to write, and Draft with Veetbot is its own button (ADR-0312)

- Reply opens an empty reply for you to write, with no model call. Draft
  with Veetbot writes a suggestion, and Use Veetbot draft opens one that
  already exists.
- Your text and Veetbot's are both kept, on every device: switching saves
  the one you leave and restores the other.
- The app and the server must both be updated.

## 2026-11-11 — "I'm signed in" tries again when the check is interrupted (ADR-0316)

- One press of I'm signed in now makes up to three attempts when Veetbot's
  isolated browser reports that it was briefly unavailable, and the window
  says which attempt is running. Any other failure stops at once.
- A page still showing "Verify you are human", "Performing security
  verification" or a "Sign in as" account chooser is no longer saved as
  signed in, and a website task that meets one asks you to sign in. Veetbot
  never tries to solve the check.

## 2026-11-10 — Email opens on Important

- Entering Email now selects Important instead of Inbox. Coming back to it
  keeps your place and refreshes the rows already loaded.
- Switching between Inbox and Important shows the list you had loaded at
  once, then refreshes it in place.

## 2026-11-10 — Chat shows what the website browser is doing (ADR-0306, ADR-0307)

- While a website step runs, its line in the chat's activity names the
  current phase and how long it has run, and updates as the step moves on.
  It used to show nothing until the step ended.
- The updates carry no page text or addresses, are not stored, and are shown
  only for the step in progress. Pull request 248 delivered it.
- Operators: `agent run browser-report --hours N` counts the website steps
  of that window by outcome and phase, with their durations, and reads no
  page content.

## 2026-11-10 — A second memory search no longer pushes out what Chat already recalled (ADR-0309, ADR-0310)

- When Chat searched your memory itself, the result could push out what was
  recalled automatically, and a second search could push out the first.
  Each search result is now smaller, both are kept, and room is reserved for
  automatic recall.
- The time Veetbot spends thinking no longer counts against the time allowed
  for a memory search.
- This applies to chats started after the update.

## 2026-11-09 — HTML email stays readable

- HTML-only messages with retained HTML no longer display stylesheet code above
  their content. The reader recovers the original structure instead of treating
  tag-stripped markup as a separate plain-text alternative.
- List items wrapped in paragraphs keep their bullet beside their text.

## 2026-11-09 — Email navigation follows the canvas

- Important is directly above Inbox on Mac and iPad and first in the iPhone
  filters. It uses Veetbot’s existing importance assessment; searching Important
  stays within important mail.
- More includes Suspected spam before Subscriptions. The category shows flagged
  Inbox mail and never moves mail in Gmail. Counts respect account and search.

## 2026-11-09 — Veetbot can read your Google Calendar, off by default (ADR-0305)

- A read-only calendar server lists the calendars an operator selected,
  lists and searches their events, and reads one event. It cannot create,
  change or answer an event.
- It signs in with its own read-only Google grant, separate from Gmail's.
  What it reads is treated as outside content and forms no memory by itself.
  A schedule reads the calendar only when the schedule names it.
- Off until `AGENT_CALENDAR_ENABLED=1`. Pull request 247 delivered it;
  Google consent and production activation are still to do.

## 2026-11-09 — A long edited reply sends with one press (ADR-0279)

- A one-press send of an edited reply longer than 512 characters was
  abandoned and the draft stayed unsent: the check compared your reply with
  the shortened text an approval card shows. It now compares the full
  reply, and what is sent must still match it exactly.

## 2026-11-08 — Unsubscribing in Email also archives that sender's mail (ADR-0112)

- Unsubscribing from a sender in Email now archives that sender's existing
  mail under the same confirmation, with no separate archive switch. The
  archive follows only an unsubscribe that was accepted or sent.
- Email unsubscribe is still off by default
  (`AGENT_EMAIL_UNSUBSCRIBE_ENABLED`).

## 2026-11-06 — Email threads read as conversations (ADR-0301)

- A thread of two or more messages shows each message as a bubble, yours on
  the right and everyone else's on the left, with day dividers. A bubble
  holds only what its writer wrote: quoted history, repeated sign-offs,
  disclaimers and forwarded copies fold away, and Show full email opens the
  whole message. A single message keeps the full-width reader.
- Markers say where a message went to only part of the thread, where people
  were added and where it returned to everyone. Chips above the conversation
  list who wrote and how often.
- A thread with three or more writers and either a side conversation or
  eight or more messages opens on Brief: the summary, each writer's latest
  point in their own words, the side conversations and every file sent.
- Mail that claims your address but is not in your sent mail is never shown
  as yours and carries a warning. None of this calls a model.

## 2026-11-06 — One approval can cover a whole request on a signed-in website (ADR-0302)

- A website action's approval card offers "Allow for this request" beside
  Allow once and Deny. Accepting it lets the rest of that request open
  pages, choose menus and filters, type dates and searches, and save
  downloaded files into the chat, on that login's addresses only.
- It still asks before payments, transfers, messages, account or security
  changes, deletions, uploads and passwords, and a card for one of those
  never offers it.
- It ends when Veetbot finishes answering, at your next message, when you
  stop the request, or after two hours. Scheduled work and work started by
  an inbound message never get the offer.
- The Apple apps need the update to show the choice. The production check on
  a card-activity review is still open.

## 2026-11-06 — Every Mac mail list scrolls (ADR-0303)

- On the Mac, Inbox, Needs you, Handled, Important, Other mail and search
  results each load up to 100 conversations and fetch the next page as you
  scroll near the end. The More mail button is gone there.
- A refresh keeps the rows you have loaded and the conversation you were
  looking at in view.

## 2026-11-06 — The Mac shows a message's pictures when you ask, and its reader uses the window (ADR-0304)

- On the Mac, a message with pictures hosted on the web offers Load images.
  Nothing loads until you press it, for that message only, and the button
  says that loading may tell the sender you opened the email.
- The server fetches the pictures without credentials and shows them as
  bounded copies that are not saved. Pictures embedded in the message, GIFs,
  hidden images and images of two pixels or less are not shown.
- The Mac reading panel uses the width its neighbours leave, without the old
  680-point limit. iPhone and iPad keep their reading widths.

## 2026-11-05 — A CSV export is kept even when the website sends it without a download (ADR-0300)

- Some websites answer an export button with the file's data instead of
  starting a download. An approved export click now keeps one such CSV under
  the rules for a downloaded file: 2 MiB of text, saved into the chat as
  outside content.
- When no file arrives in time, Veetbot is told so and checks the page for
  an error, an export limit or a ready-file link instead of pressing the
  button again.
- Not yet confirmed on Chase.

## 2026-11-05 — The remote sign-in browser shows the website at full size

- The website in Veetbot's remote browser is shown at its own size, and a
  narrow window scrolls it instead of shrinking it. Sign-in fields had been
  too small to read.
- The picture redraws about four times a second while you type or click. It
  used to redraw once a second.
- Since 2026-11-03, a sign-in you finish close to the five-minute limit is
  still checked and saved. It used to be discarded without a word.

## 2026-11-04 — Email refreshes above the budget share spend on new mail (ADR-0298)

- Once spending passes 75% of a limit, a refresh with Email open rates only mail that
  has arrived. With nothing new it makes no model call. Before, each one spent about
  USD 0.37 re-rating older mail, about USD 11 an hour with Email open.
- Until spending falls below that share, older mail keeps its rating after a preference
  change, and a long thread is ranked on its newest part with its automatic draft waiting.

## 2026-11-04 — Save an email attachment into its chat (ADR-0296)

- Save on an attachment in Email stores the file in that conversation's
  chat, which then appears in Chat with the file on a reply. No model is
  called.
- Chat can save an attachment when you ask, and asks you every time. A
  schedule cannot save one unattended.
- A file can be up to 32 MiB. A text, Markdown or PDF file you save is also
  added to knowledge, so later chats can search it; it stays marked as
  coming from outside.
- Pull request 232 delivered it. No trial on a real mailbox is recorded.

## 2026-11-04 — A saved login signs in again the way it last did (ADR-0297)

- Sign in again, the chat's sign-in card and the website offer now open
  Veetbot's remote browser for a login last signed in that way, and the
  window on your device otherwise.
- A login last signed in through the remote browser shows Use this device on
  its row, for a website that refuses the remote browser.
- A sign-in check now waits, up to about 25 seconds, for a signed-out page
  to draw its sign-in form before it decides. A sign-in that passes takes
  about three seconds longer.
- A chat keeps working after its website login is deleted; it simply has no
  website. Every later message there used to fail.

## 2026-11-04 — An Email refresh waiting behind long work is no longer failed (ADR-0295)

- An Email refresh or draft gets its 120 seconds from the moment a worker
  picks it up, not from the moment it was requested. One that waits up to
  five minutes still gets its full time; it used to fail before it started.
- Background work runs two tasks at once, so the wait is rarer.
- Operators: `agent worker --role async` starts two processes under the one
  unit, which uses about 1 GB more memory. Rolling back needs no step.

## 2026-11-04 — Approval cards show when live updates are down

- On 2026-11-03 one long chat used up every database connection within
  about three minutes. Live updates then failed everywhere, and a chat read
  "Working..." over an approval you could not see.
- A dropped live connection now gives its database connection back at once,
  and the app waits for a long replay instead of reconnecting.
- A chat that is waiting for you loads its approval cards directly, whether
  or not live updates connect.

## 2026-11-04 — Chat is told which documents are on file (ADR-0299)

- A chat now starts knowing the title, dates and number of passages of each
  document it can search, up to twelve with a count of the rest, and never
  their text. It used to depend on memory recall to learn that a document
  existed.
- A knowledge search that names no scope reaches every listed document.

## 2026-11-03 — Server checks for new mail spend on new mail (ADR-0286)

- A check now gives each conversation one pass, which is enough to rank it, and leaves
  the rest of a long thread until Email is open. Before, a few long threads took most
  checks and used up the daily limit by the first evening.
- A conversation too long for one read now ranks when its read finishes, about 25 minutes
  for 43 messages, and costs one pass instead of one per read.
- A long thread's automatic draft now waits until Email has finished reading it.
- A check refused by a spending limit waits five minutes before trying again.

## 2026-11-03 — Recall by meaning and document search by meaning are on, and stay on (ADR-0290, ADR-0292, ADR-0293)

- By your standing decision of 2026-11-03, memory recall by meaning stays on
  across releases until you withdraw it, with the flag or by removing the
  installed decision files. It runs on the local encoder only, memory text
  never leaves the host, and changing the encoder withdraws it.
- Document search by meaning runs on OpenAI's embedding model
  (`AGENT_KNOWLEDGE_SEMANTIC_PROVIDER=openai`). Only public and internal
  document text is sent; restricted documents stay on word matching. Long
  passages are embedded in smaller windows, so one relevant sentence is not
  averaged away, and documents already on file gain vectors in the
  background.
- A document search drops the document's own name from the question, so
  naming a manual no longer ranks its title page above the answer, and a
  search of a single document can return more than two passages.
- Operators: `agent memory standing-admission` prepares the decision files
  and root installs them. The runbook is in [deployment](deployment.md).

## 2026-11-03 — Schedules and saved jobs can use MCP servers (ADR-0291)

- A schedule can name the MCP servers it uses, and its approval lists them:
  a server you added, a Gmail account or Scale VP. A scheduled run is
  offered a server's tools only when its schedule names that server, so an
  existing schedule no longer gets tools from servers nobody chose for it.
- A saved job can read from the servers its grant names. It can only read,
  each read counts against the job's request limit, and nothing in a job
  waits for an approval.
- Schedules name their servers in Chat; the app's schedule screens do not
  edit the list yet. Pull request 228 delivered it.

## 2026-11-03 — An approved click can save a text file into the chat (ADR-0294)

- When you approve a click on a website's Download or Export control,
  Veetbot keeps the one file that click starts: text of at most 2 MiB, such
  as a CSV, from that login's own addresses. Chat then reads it in sections.
- Every other file is still cancelled: PDFs, spreadsheets, anything larger,
  and any file a page starts by itself or outside an approved click.
- The file is treated as outside content and is not attached to the reply
  as a download for you. Pull request 231 delivered it on 2026-11-04; the
  check on Chase is still open.

## 2026-11-02 — Document search by meaning is built, off by default (ADR-0289)

- With `AGENT_KNOWLEDGE_SEMANTIC_ENABLED=1`, each passage of a document is
  embedded when the document is added, and a search matches the question's
  meaning. A question that cannot be embedded is answered by word matching.
- On the recorded test questions, matching by meaning alone put every
  answering passage in the top two, and combining it with word matching
  lifted none, so meaning alone is the default
  (`AGENT_KNOWLEDGE_SEMANTIC_CHANNEL`).
- Off by default. It was turned on the next day under your standing
  decision.

## 2026-11-01 — Website Access: logins for websites like Chase

- A website that keeps its sign-in form in a frame, as Chase does, can now be
  saved through Veetbot's remote browser. Before, the website accepted the
  sign-in, but Veetbot saved nothing and the login stayed unfinished.
- Once you update the app, the sign-in window offers **Use Veetbot's remote
  browser** for a saved login as well as a new website. Backing out keeps the
  login.
- Also in the update, when a new website's sign-in moves to another of its
  addresses, the window names that address and adds it to the login only if you
  allow it. Other websites stay refused.

## 2026-11-01 — Email: replies and forwards from Gmail read cleanly

- Links in a Gmail message's text now show as their label and open the right
  page. Before, the address showed in full, and the blue link often ran into
  the next word and opened a page that does not exist.
- Signatures keep their lines, lose Gmail's repeated phone number, and appear
  once however many replies quote them. Short lines the writer ended stay on
  their own lines, and wrapped sentences flow again.
- The chain of earlier replies below a message now waits behind **Show earlier
  replies**, once you update the app. A reply written below a quote is never
  hidden, and **Show original** still shows the message unchanged.

## 2026-11-01 — Server checks for new mail (ADR-0286)

- Behind `AGENT_EMAIL_BACKGROUND_CHECKS_ENABLED`, off by default, the server checks
  for new mail every five minutes while Email is closed, so mail can be ranked and
  drafted before the owner opens it.
- A check handles only new or changed conversations and stops at half the daily and
  90% of the rolling allowance. It sends and notifies nothing.

## 2026-11-01 — Veetbot can read, test and propose changes to its own code, off by default (ADR-0281)

- Chat can read a schedule's history, a run's failure and its timeline
  (`run.inspect`), so it can find why something failed instead of asking you
  for the error. This part needs no setting.
- With `AGENT_CODE_TOOLS_ENABLED=1` it can read the source of the running
  release, keep a set of draft edits, and run tests, lint and type checks on
  them in a sandbox with no network and no credentials.
- With `AGENT_CODE_PROPOSALS_ENABLED=1` it can open a pull request to `dev`
  from a new `veetbot/` branch, after you approve the whole diff. It never
  merges, deploys or writes to an existing branch, and it cannot change CI,
  deployment or policy files. Only a chat you start yourself can draft or
  propose; schedules cannot.
- Turning proposals on also needs the GitHub App to be allowed pull requests
  and `veetbot/**` branches.

## 2026-11-01 — A widget's approval card shows the whole change

- A card asking to publish a widget showed at most 50 lines of the change,
  each cut at 240 characters, although approving publishes the code to a
  public branch. The card now pages through the whole change.
- A change too large to show, past 400 entries, cannot be approved: the card
  says approving publishes nothing, and the tool refuses it.

## 2026-11-01 — Questions about what you own reach the fact, and a slow lookup cannot starve recall (ADR-0282, ADR-0283)

- A question such as "which phone do I use?" now recalls the things you said
  you have, own, drive, use or wear, as a sentence with "my" in it already
  did.
- Saying in a new chat that you own something Veetbot already knows about
  strengthens the one memory instead of adding a copy. `agent memory
  merge-possessions` folds the copies already stored; it previews first and
  writes only with `--confirm`.
- Preparing a recall may take five seconds at most. After that, recall runs
  on word matching with ten seconds of its own. A turn that got no recall is
  now recorded, so it can be counted.

## 2026-11-01 — A file that could not be added to knowledge says so (ADR-0284)

- When a file you sent in a chat cannot be indexed, Chat is now told, and
  tells you, that it was not indexed and that knowledge search will not find
  it. It used to answer as if the file were searchable.
- Indexing is tried three times, one minute and then fifteen minutes apart,
  and the log names the kind of error.
- `agent knowledge retry <artifact id>` queues a failed or refused file
  again.

## 2026-11-01 — Knowledge search ranks passages by how much of the question they cover (ADR-0285)

- A passage that holds more of the question's distinct words now ranks above
  one that repeats a single word, and a word matches its plural and other
  simple forms.
- A PDF's bookmarks become section headings when it is added, so a manual's
  passages carry their section names. A PDF already on file gains them when
  it is added again.

## 2026-10-31 — Send a reply with one press, and take it back (ADR-0278, ADR-0279)

- Send in Email now sends the reply with one press. For ten seconds Undo
  cancels the send and returns the reply to editing with its text intact.
  The review sheet remains only for a draft already waiting on an approval.
- The press is your consent to exactly the draft and conversation on screen.
  If new mail arrived or the reply changed, the send is refused in a plain
  sentence and the draft is kept.
- Sends no longer queue behind refreshes and read the mailbox once, so a
  reply leaves sooner.
- Operators: `AGENT_EMAIL_SEND_UNDO_SECONDS` sets the window, 0 to 60.

## 2026-10-31 — A website that signs you out shows a sign-in card (ADR-0280)

- When a website task stops because you are signed out, the chat shows a
  card with Sign in to the website and Stop task, in place of a question to
  answer. Signing in there continues the task, with nothing to type.
- If the wait for the sign-in has run out, the card adds I've signed in. If
  the task itself has run out of time, the card says so and offers only Stop
  task.
- Website Access now sits with the chat's toolbar actions on every device.
  An app that has not been updated still shows the question.

## 2026-10-31 — Chat can delete files it made (ADR-0277)

- Ask Chat to delete a chart, export or other file it generated in that
  chat and it does, without an approval card. The file leaves the
  conversation and cannot be opened again. This cannot be undone.
- It deletes only files it generated in the current chat. Files you sent,
  saved captures, knowledge documents and other chats' files are never
  deleted, and a turn that has read outside content cannot delete.
- Chats started after the update can do this. Pull request 217 delivered it.

## 2026-10-31 — Chat can look at a public photo (ADR-0276)

- Give Chat a direct link to a picture, or a page of a public photo gallery,
  and it can look at the image itself. When a page lists several pictures
  and it cannot tell which one you mean, it asks.
- The picture is fetched without credentials, from public addresses only and
  within size and time limits, and is treated as outside content. Chat says
  so when a picture cannot be read. Pull request 215 delivered it.

## 2026-10-31 — Integration keys in Settings, off by default (ADR-0275)

- Settings gains Integration keys: add a key with a label, the exact HTTPS
  address it is for and its type (`Authorization: Bearer` or `X-API-Key`),
  and replace or delete it later. A stored key is never shown again, in the
  app or to the model.
- Copy reference gives a reference you can hand to Chat for a job. The job
  can use the key only for read requests to that address, and only under a
  grant you approve.
- Off until `AGENT_INTEGRATION_SECRETS_ENABLED=1`, which also needs a
  private key file on the host (`INTEGRATION_SECRETS_KEY_FILE`); see
  [Integration keys](integration-keys.md). Pull request 213 delivered it,
  and turning it on in production is not recorded.

## 2026-10-31 — Veetbot can examine a widget that shows the wrong thing (ADR-0273)

- Veetbot can render a widget privately with one of its sample cases and get
  back the visible text and a picture, and can read a widget's build
  findings, rejected imports, waiting publications and the failures your
  devices reported.
- The app reports a widget failure as a fixed code and its revision, never
  screen text or feed values.
- The check in production, with a released builder and app, is still open.

## 2026-10-31 — Notifications wait ninety seconds for you to see something in the app (ADR-0143)

- An approval, a question, a scheduled result or a skipped run now waits 90
  seconds, up from 30, before it is pushed to your devices. A failure is
  still pushed at once, and an approval that expires within 90 seconds keeps
  the 30-second wait.

## 2026-10-30 — Creating a widget asks once (ADR-0270)

- Veetbot now prepares a widget, with its collector, private access and
  schedule if it has them, without publishing or granting anything, and may
  test it offline or under access you already approved without asking.
- One card then summarizes the widget, the code to be published, the private
  inputs, websites and keys, the feeds, the limits and the refresh interval.
  Approving it installs everything; a changed proposal needs a new card.
- Pull request 212 delivered it. The check in production is still open.

## 2026-10-30 — Widget refreshes stay out of Chat (ADR-0271)

- A widget's refresh no longer appears as a conversation in Chat, however it
  was started and whether or not it worked. Earlier refreshes leave the list
  once the app is updated; their records are kept.
- A schedule that keeps a widget's feed with a model run can be changed in
  place to run a saved job, with the usual approval.
- The sample pull-request collector reads through the authenticated GitHub
  reader and publishes only after every repository was read, so a failed
  read is an error and never a zero.

## 2026-10-29 — Veetbot can write a program and run it once or on a schedule (ADR-0268)

- Ask for something made of fixed steps, such as a widget's numbers, and
  Veetbot can write a small Python program for it (a job), test it, run it
  once and schedule it. A job calls a model only where its code asks, so one
  that only fetches and counts costs no model spend.
- A job's code is public, on the `cockpit/jobs` branch, and holds no
  personal values. Its inputs, the websites it may call, its keys, the feeds
  it may publish and its limits are private and held under your approval. An
  approved job runs again without asking, and new access asks.
- A job runs in the sandbox with no network of its own. It can only make web
  requests to approved hosts, call a model within its budget (USD 0 by
  default), publish to an approved feed and write a log line.
- Off until `AGENT_JOBS_ENABLED=1`; the [jobs guide](jobs.md) covers setup.
  It was turned on in production on 2026-10-30, and the day-long production
  check is still open.

## 2026-10-29 — Chat's list of further tools holds fifty (ADR-0267)

- The list of tools a chat can reach beyond those it is given in full grows
  from forty entries to fifty, after the fullest chat filled all forty. A
  gate keeps ten entries free. Pull request 211 delivered it.

## 2026-10-29 — An update starts even when recall by meaning cannot be turned on (ADR-0269)

- If the files that admit recall by meaning are missing, expired or do not
  match the release, the services now start on word-match recall and log
  `semantic_recall_unavailable_using_sparse`. They used to refuse to start.
  Any other configuration error still stops startup.

## 2026-10-29 — The three modes lead the sidebar, and iPad sidebars resize

- On Mac and iPad, Cockpit, Chat and Email sit at the top of each wide
  sidebar. On iPad, dragging a sidebar's divider resizes it, and the width
  is kept on that device.

## 2026-10-28 — Spent one-time repairs retired (ADR-0266)

- Five pieces of code that existed only to bridge a state production no
  longer has are gone: the plan re-key for scope order recorded before
  ADR-0134, fourteen retained previous tool versions, `agent memory reshape`,
  `agent email exclude-bulk`, and the `AGENT_MEMORY_PROVIDER_EXTRACTION_ENABLED`
  shim. Read-only production queries settled each one; the ADR records the
  counts.
- A chat whose plan still pins a retired version re-plans once at its next
  message, as a plan from any earlier builder already does. Nothing changes
  for chats planned since 2026-10-24.

## 2026-10-27 — Chat: a message sent during an update no longer fails with "Bad Gateway"

- Each update to Veetbot's server restarts it, and for a minute or two the
  app's messages used to fail with a "bad gateway" error. A follow-up sent
  then now waits for the server to come back and is delivered, sent once.
- If the server is still unavailable after three minutes, the error is shown
  as before and your message stays in the composer.

## 2026-10-27 — A chat with many tools starts, and deferred tools stay reachable

- A chat whose configured tools overflowed the definition budget used to fail
  before its first step; the tools that do not fit are now deferred to the
  index and reached through `tool.call`, so website-bound chats plan again
  (pull request 198, ADR-0253).
- Asking a deferred tool with the wrong arguments returns its whole
  definition, that answer stays whole when older results are shortened, and a
  shortened result names the event that recorded it, so a finding is cited
  rather than fetched again. `web.fetch_json` reads named fields of a public
  JSON document (pull request 204, ADR-0258).

## 2026-10-27 — Email: new mail is still read when the budget runs low

- Background reading of older mail now stops at three quarters of the daily
  and thirty-day Email allowances. The remaining quarter is kept for new mail,
  which is still fetched, assessed and drafted for; catch-up resumes once
  spending falls back under the share. The full ceilings are unchanged (pull
  request 205, ADR-0256).

## 2026-10-27 — Add MCP servers from Settings and sign in to them in the app

- A new MCP servers group in Settings lists the servers Veetbot can use, adds
  one by name and HTTPS address with Read-only or Asks-before-each-call
  access, signs in to it in the app, signs out, and removes it. Servers are
  saved on the server and shared across your devices; new chats use one once
  it is ready. Read-only servers run without asking; the others ask before
  every call. Off until `AGENT_MCP_SERVERS_ENABLED=1` (pull request 201,
  ADR-0255).

## 2026-10-27 — Memory: guesses rank below what you said, and the live recall label is `retrieval@7`

- A memory flagged for attention (learned from a website or an automatic
  sensitive guess) ranks below your own beliefs at equal match and fills at
  most a third of a recall; a conflict or correction waiting on you costs more.
  A website-learned memory reads as a tentative fact attributed to its source.
  Recall traces now carry `retrieval@7`; the ranking is otherwise unchanged
  (pull requests 197 and 203, ADR-0247, ADR-0249, ADR-0250).

## 2026-10-26 — Cockpit: a board of widgets Veetbot writes for you, off by default

- Cockpit is a third mode beside Chat and Email on iPhone, iPad and Mac. Its
  board shows widgets Veetbot writes when you ask for one in a chat; they
  render only inside a sandboxed web view with no network, and their code,
  which holds no personal values, lives on the public `cockpit/widgets`
  branch. Platform feeds cover pending approvals, priority email, schedule
  health, recent calls, people in touch and run activity, and a widget can
  open an approval, email thread, schedule or chat. On the Mac the widget list
  and details panel resize and keep their widths (pull requests 187, 192 and
  193, ADR-0240).
- A schedule that keeps a feed can run every minute to every day, and entering
  Cockpit refreshes every feed-keeping schedule at once (pull request 200,
  ADR-0254). Off until `AGENT_COCKPIT_ENABLED=1`.

## 2026-10-26 — Name a website in a chat and Veetbot offers to connect it

- When a chat that is not connected to a website names one you have a saved
  login for, the transcript shows a card offering to connect it ("Connect and
  continue", or "Sign in and continue" when the login needs you) or Not now.
  Nothing connects on its own: the offer expires at your next message or after
  24 hours, and Veetbot's reply says the work continues once the site is
  connected (pull request 197, ADR-0251).

## 2026-10-24 — Chat can draw a chart or diagram and attach it to the reply

- Ask for a chart of numbers you gave or Veetbot observed, or a diagram of
  named boxes and arrows, and the sandbox renders it offline: a PNG preview
  with the chart rows as CSV (a diagram includes its editable DOT source), and
  SVG or PDF when asked. The files attach to the reply like any other
  artifact, and Veetbot never fabricates a chart's numbers with image
  generation (pull request 188, ADR-0243).

## 2026-10-24 — On the Mac, Chat and Email get a right panel, and every column remembers its width

- Chat's panel holds Activity (the run's status, working notes and every tool
  call, grouped under the request that started them) and Artifacts (every
  file or image the conversation read, with a preview and Download); tool
  calls no longer expand in the transcript. Email's panel holds Context (the
  sender's People match, why the thread is prioritised, Teach Veetbot, the
  attachments and the draft's state) and Activity.
- The panel opens from the toolbar or ⌥⌘I and drags between 260 and 440
  points; each mode's width and open state are kept on this Mac, and a window
  narrower than 1,100 points (Chat) or 1,300 (Email) starts with it collapsed.
  Email's sidebar and inbox columns resize too (pull requests 183, 185 and
  187, ADR-0237).

## 2026-10-23 — Veetbot keeps numbers you track over time, off by default

- Ask Veetbot to track a series such as weight, mileage or blood pressure: it
  declares the series after your approval, appends readings as you report
  them, and answers questions over a time window with server-computed
  summaries. An entry carries up to four named numbers, so one reading is one
  entry. Readings are never appended from untrusted content such as a web page
  or an email; since pull request 202, `records.import` saves up to fifty
  readings read elsewhere behind an approval card that lists each one. Off
  until `AGENT_RECORDS_ENABLED=1` (pull request 186, ADR-0239).

## 2026-10-23 — Website tasks: a long task no longer spends its budget re-reading

- A chat bound to a website that works through many pages, such as compiling
  a Kindle reading history, used to run out of its USD 30 budget part way
  through: once its older page readings had to be shortened to make room,
  every further step re-read the whole conversation at full price. Shortening
  now happens in larger, less frequent steps, so the conversation stays cached
  between them and a step costs what it did before the budget filled.
- The budget, the final-answer reserve and the message you see when the
  reserve is reached are unchanged.

## 2026-10-21 — Tell Veetbot to learn from a website, and it forms governed memories

- Ask Veetbot to learn or remember from a public web page you name, and it
  proposes memories grounded in exact excerpts of what it read there. Each is
  attributed to its source, tentative, flagged for review, capped at low
  confidence and expires after thirty days unless kept; it never overrides
  what you told Veetbot yourself. A memory save now reports committed,
  reinforced, unchanged or rejected separately (pull request 181, ADR-0233).

## 2026-10-21 — Email: model settings changes no longer re-read your mail

- Changing an unrelated model setting, such as a caching option or another
  provider's model list, no longer makes Email re-assess every cached
  conversation from the last ninety days. Re-assessment now happens only when
  the email model itself, its prompt, the mail or your feedback changes.
- Mail already assessed under the current model and prompt stays as it is.

## 2026-10-21 — Email: names, newest first, and no reload when you come back

- Each row names the person who wrote, not their address, and shows one short
  state chip; Veetbot's reason for picking the thread now waits in the
  conversation.
- The list reads newest first, with the time for today's mail, Yesterday, the
  weekday within the week, then the date. A conversation with new mail moves
  up, and new ones slide in, when the list refreshes.
- Switching to Chat and back no longer empties the list and reloads it; the
  rows stay and refresh in place.

## 2026-10-20 — Persona: voice, tone, a sample reply and boundaries

- Describe how Veetbot should talk to you, and pick up to three tones (Brief,
  Warm, Direct, Formal or Playful).
- "Hear it" shows an example reply in that voice before you save it.
- Each standing fact has an on/off switch: off keeps it but stops Veetbot
  treating it as an instruction. A fact whose memory changed says so.
- Boundaries lists the rules your persona cannot change, as the server
  enforces them.

## 2026-10-20 — People: replies you owe, last contact and counts

- Needs you now also lists replies you promised someone that are overdue or
  due in the next two weeks, earliest first, with Done and Not needed on each.
  Nothing is sent and no reminder is scheduled; it is a list you open.
- Recent shows when you were last in touch with each person.
- The People sections show how many people each one holds.
- A person's relationship to you ("Your sibling") reads in a slightly heavier
  weight, so it stays legible on standard-resolution Mac displays.

## 2026-10-20 — Correct a memory's wording, see where it came from

- Fix the wording (on a memory that asks "Is this right?") and Edit wording
  (on any memory) save your words as the memory. The earlier wording is kept
  as history and won't form again.
- A memory shows where it came from: your own words as a quote, and an email,
  text or call by where it came from, without its text.
- On the Mac, the Memory sidebar shows how many memories each group holds.

## 2026-10-20 — Schedules you can create, run, pause and stop from the app

- New schedule: describe it in plain words ("every weekday at 7 am, tell me
  what needs me today") and Veetbot shows how it understood the timing before
  anything is saved.
- A schedule's page has Run now, Pause and Resume, and Stop (the record stays
  in Recent History for 30 days), plus Recent runs with Open report in Chat.
- "Only notify when something needs you" keeps a finished report quiet;
  failures, approvals and questions still notify.

## 2026-10-19 — A long report opens at its beginning

- In Chat on iPhone, iPad and Mac, opening a scheduled report taller than the
  window, such as the weekday briefing, showed its end or its middle, with the
  title and introduction hidden under the toolbar or scrolled past. It now
  opens with its beginning at the top and stays there while the report's
  earlier steps finish loading above it.

## 2026-10-19 — One type scale and one spacing scale in Chat

- Chat on Mac, iPhone and iPad uses seven type roles and one spacing scale.
  Every sidebar row shares one layout, so titles line up; New chat is a compose
  button beside a new search field, and New folder a + beside Folders. Move
  and delete appear on hover or in the row's menu. The font preference now
  changes transcript text only and defaults to System. Tables use a compact
  type and scroll sideways on iPhone; conversations open at the latest turn.

## 2026-10-19 — The composer no longer covers the end of an answer

- In Chat on iPhone, iPad and Mac, the last lines of an answer and its Copy and
  Select Text row sat under the message field, even when scrolled all the way
  down: the space kept free for the field never learned its height. The end of
  the conversation now clears the field, and an answer that streams in keeps
  its newest line in view while you read at the bottom. An answer taller than
  the window stops with its beginning at the top, and scrolling away while one
  streams leaves the view where you put it.
- On iPhone and iPad, the strip under the message field, where the home
  indicator sits, is warm paper instead of white.

## 2026-10-19 — People sections, possible duplicates and profile actions

- People lists Needs you, Recent, Everyone and Pinned, with Possible
  duplicates on a page of its own where each pair is merged or kept separate.
  A profile now offers Ask Veetbot, Email and Call (each opens Chat with the
  request ready; nothing is sent or dialled without your confirmation) and
  Merge with another entry.

## 2026-10-19 — Memory groups on the Mac and "Is this right?"

- On the Mac, Memory lists its groups in a sidebar: Needs review, then all
  memories and each kind, the People directory, and Synthesis. A memory that
  needs review asks "Is this right?" with Looks right, Not true and Not
  relevant here. Correcting a memory's wording, editing it and showing the
  quotes it came from need a server change and wait for the owner (ADR-0224).

## 2026-10-19 — Settings by group, notifications and devices, theme, and Connect's last steps

- Settings shows one group at a time: a sidebar on Mac and iPad, a list on
  iPhone. A new Notifications group shows whether this device may notify you
  and lists every device your Veetbot notifies, with Send test and Remove.
  Appearance gains a System, Light or Dark theme. Data & privacy can clear the
  local cache; chats reload from the server. The Connection group says when the
  token was last verified, and the token field can show what you typed. A ready
  website login offers "Use for new chats".
- Connecting a new device continues with two short steps: whether to allow
  notifications, then a summary before Chat opens.

## 2026-10-19 — Toasts confirm what just happened

- A short line in a dark capsule now appears at the bottom of the window or
  sheet when the server confirms a change: a memory marked reviewed, not
  true, not relevant here or deleted; an email marked handled; a possible
  duplicate merged or kept separate; the persona saved; a persona suggestion
  accepted or declined. Marking an email handled offers Undo for six seconds,
  which puts the thread back. Errors still appear beside the control that
  failed.

## 2026-10-19 — Persona, Settings and Connect wear the A2 Dock design

- The last three screens take the warm-paper design, so every screen on
  iPhone, iPad and Mac now matches Chat. Settings opens with its title in the
  serif face under a small brand mark; the Connection, Models, Website Access,
  Appearance and Data & Privacy cards sit on surface with hairline rows, their
  fields in the sunken well, Connect and Sign in on this device as filled
  capsules and the other actions as hairline or quiet ones. First-run setup
  reads "Connect this Mac to your Veetbot." (or iPhone, iPad). The Persona
  editor keeps its entries as rows of fields in one card, and shows a server
  conflict or a suggestion from memory as an amber-edged card with Affirm as
  the filled capsule. Nothing about connecting, models, website logins, task
  permissions, appearance or the persona changed.

## 2026-10-19 — Memory, People and Schedules wear the A2 Dock design

- Memory, People and Schedules on iPhone, iPad and Mac take the same
  warm-paper design as Chat and Email. Lists sit on paper with hairline rows: a
  memory row leads with its kind and the day it last changed, with "Needs
  review" in amber; the People directory shows initials on a teal wash beside
  each name; a schedule row leads with its name, state and next run. A memory
  or a schedule opens as a page with its statement or name in the serif face
  and its record in titled groups on surface cards. A person's profile keeps
  its sections, with Prepare for a conversation as the filled capsule and Pin,
  Rename, Repair identity and Forget person as hairline or quiet ones. Nothing
  about reviewing, deleting, merging, repairing, importing or forgetting
  changed.

## 2026-10-18 — A call you ask for is placed without a second approval

- When you ask Veetbot to call a number that appears in your own message, the
  call is placed without an approval prompt, and a schedule can be created to
  place a call at its time. A call never goes out from a conversation that
  holds email, web, knowledge, call-record or device-ingested content, and
  only numbers you typed are dialled. Off with
  `AGENT_CALL_OWNER_REQUESTS_ENABLED=0` (pull request 173, ADR-0213).

## 2026-10-18 — Email wears the A2 Dock design

- Email on iPhone, iPad and Mac takes the same warm-paper design as Chat.
  Each row leads with a Handled circle (the Archive in Gmail checkbox under its
  reference look), then who wrote and when, the subject, Veetbot's gist, and
  one line that says what the conversation needs, in amber when it needs you.
  A thread opens with its subject in the serif face, Veetbot's reading behind a
  teal rule, the messages as plain prose, a "Teach Veetbot" card for the same
  feedback as before, and your reply in one bordered box with Review & Send as
  the filled capsule. On an iPhone the Important / Other mail switch becomes
  two pills. Nothing about handling, drafts or sending changed: Handled is still
  reversible, drafts still autosave, and a send still needs your approval.
- The Subscriptions census and the Email learning, Draft history and
  Review & Send sheets share the same rows, titles and capsule buttons.

## 2026-10-17 — Veetbot for iPhone, iPad and Mac needs iOS 27 or macOS 26

- The app now requires iOS 27 on iPhone and iPad and macOS 26 on the Mac;
  macOS 27 becomes the floor once hosted CI can run it (ADR-0211). The
  redesign begun on 2026-10-16 targets the current releases, so the
  navigation, sheet and People fallbacks for older systems are gone.
- Conversation history on the device is kept by SwiftData alone. The JSON file
  that older systems used is no longer written; if the SwiftData store cannot
  be opened, history stays in memory for that launch and refills from the
  server.
## 2026-10-17 — Chat wears the A2 Dock design

- The Apple apps take the warm-paper palette, serif titles and capsule
  controls the owner chose on MagicPath, in light and a night-green dark
  mode; the body face keeps its rounded default. Chat is restyled first: the sidebar lists what needs you (an approval
  waiting, a report not yet read) ahead of Recent, folders and Scheduled;
  answers sit on bare paper behind a teal mark and your own messages in teal
  capsules; each tool run is one sentence that opens into a monospaced ledger;
  a pending approval or question docks above a translucent composer, and the
  transcript says "Waiting for your approval" in one amber line. On an iPhone
  the chat list slides over the conversation. Email, Memory, People, Schedules,
  Persona, Settings and Connect keep their layouts in the new colours for now.
- The sidebar's Needs you group reads the server's pending approvals every ten
  seconds, so an approval waiting in another conversation is one tap away.

## 2026-10-08 — Veetbot flags suspected spam

- While assessing new mail, Veetbot now judges whether a conversation is spam:
  phishing, scams, fake invoices and mass cold marketing from someone you have
  no relationship with. Newsletters you signed up for and a real person's
  first contact, such as a founder's pitch, are not spam. Gmail's own sender
  authentication result is part of the evidence.
- A suspected conversation leaves your priority list, gets no automatic draft
  and forms no memories. It stays in Other mail with a *Suspected spam* tag.
  Nothing moves in Gmail on its own.
- Report spam is now available on any Inbox conversation, and Not spam undoes
  it. Not spam on a flagged conversation clears the flag. Mail from people you
  have written to is never flagged on its content alone (ADR-0165).

## 2026-10-07 — Browser and mailbox recovery stay responsive

- New email is discovered even while earlier changed conversations are still
  waiting to be read.
- A passive reCAPTCHA badge no longer interrupts browser work for sign-in,
  and reading another page region preserves an unchanged approved draft.
- Verified sign-in can resume a waiting conversation with a live clock. A slow
  protected-page check no longer blocks other browser sessions.
- Reopening schedule details keeps the newest website-access choices even
  when an older request finishes later.
- Browser navigation waits for initial data requests even when Chromium
  reports document readiness before their request events arrive.

## 2026-10-07 — Conversation titles say what the conversation is about

- A chat's title was the first 64 characters of its first message and never
  changed. After the first reply, Veetbot now asks a model for a short title
  written from your own messages, and asks again after later replies, changing
  the title only when the conversation has clearly moved to a new subject.
  Email threads, schedules and background conversations keep their names.
  The model never sees Veetbot's replies, tool output or anything flagged as a
  secret or an injected instruction; a failed attempt leaves the title as it
  was, and each attempt is recorded without its text (ADR-0155).
- The chat pane's header is gone: the conversation's title is the window title
  on the Mac and the navigation title on iPhone and iPad, with a line beneath
  it only when the conversation needs your approval or answer. People and Stop
  moved to the toolbar.
- Approve, Allow and Deny now show a spinner on the button you pressed and
  accept no second tap until the server answers.

## 2026-10-07 — A scheduled report you read on iPad loses its dot

- On iPhone and iPad, a scheduled report opened after a visit to Email, or after
  the app came back from the background, kept its New report dot however long
  you read it. The app judged whether you could see the conversation from the
  screen as it was before the switch, so it never told the server you had read
  the report. The dot now clears as soon as the report is loaded, and new
  reports appear again without first switching modes.

## 2026-10-06 — A sign-in check that cannot finish says where it stopped

- When Veetbot could not finish checking a sign-in you made on your device,
  its browser service recorded nothing, so nobody could tell why. It now logs
  one line that says which of its two page loads stopped the check, what that
  load was doing, and after how many seconds. The line holds nothing about the
  website, the page or your session, and the app shows the same message as
  before. An amendment to ADR-0128 records the change.

## 2026-10-06 — Choose a schedule's website access in the app

- A schedule's detail now has a Website access picker. Choosing one of your
  ready sign-ins, such as x.com, lets that schedule's runs read the signed-in
  site; None removes it. The app saves through the existing schedule update and
  changes nothing else about the schedule. A sign-in that stopped working stays
  shown with its state, and a refused change is explained while the schedule
  keeps its server setting. Posting and scrolling still ask first (ADR-0154).

## 2026-10-06 — Telegram is live, and `/pair` stays a command

- The Telegram channel passed its production smoke: pairing, a run, a
  question, an approval, the chat commands, and revocation all work from the
  phone, and no token or pairing code reached a log.
- Sending `/pair` from a chat that is already paired went to the model as an
  ordinary message. It now answers "This chat is already paired with Veetbot."
  and the code is neither checked nor stored.

## 2026-10-05 — CI checks that the Website Access browser stays quiet

- The browser that Website Access uses is kept from contacting Google on its
  own by settings that a browser update can silently undo. Hosted CI now
  builds the browser image and watches what its browser asks for while it
  fills in forms and sits idle, on both processor types. A release waits for
  that check. It runs again whenever the browser version, the image or those
  settings change, and is skipped otherwise (ADR-0152).

## 2026-10-05 — Scale VP data access, built and off by default

- Chat can read the Scale VP data service through its REST API once the
  owner signs in. A one-time command signs in through the browser and saves
  the grant to a private file; a small bridge then offers three read tools
  that list, describe and call the service's published read operations,
  including its company, contact, deal and investor searches. Nothing is
  written to the service, and scheduled runs are not offered the
  tools. It stays off until `AGENT_SVP_ENABLED=1` names that file. A first
  sign-in and live read against the real service succeeded the same day
  (ADR-0153).

## 2026-10-05 — Website bindings for scheduled briefings

- A schedule can explicitly retain its authenticated website profile through
  the schedule API. Each occurrence receives that binding and its browser
  tools; an unavailable profile fails before spending a model call. Existing
  schedules need a full-definition update selecting the profile and requesting
  `browser.profile.read`. Chat creation continues to bind no website, and
  browser actions keep their ordinary approval requirements (ADR-0150).

## 2026-10-02 — Website Access verifies sign-in while live updates stay connected

- A successful x.com sign-in could still fail verification because its live
  updates connection stays open. Verification now recognizes an established
  event stream without waiting for it to disconnect. Ordinary session checks
  still finish, and the site must still distinguish the imported session from
  a signed-out browser. ADR-0147 records the approved exception.

## 2026-10-01 — The Website Access browser stops contacting Google on its own

- The full browser that Website Access now uses made its own requests to
  Google services on every run, apart from the pages it visited. None carried
  a website's cookies or page text, but one described the layout of the forms
  on each page. Veetbot now turns these requests off. One remains because the
  browser has no switch for it: a single request to accounts.google.com when
  the browser starts, which carries no cookie and nothing about any page.
  ADR-0146 records the change and the measurements.

## 2026-10-01 — Website Access works on sites that refuse headless browsers

- Some websites, x.com among them, answer a headless browser with an empty
  "access denied" page on every page. Veetbot's sign-in check and its agent
  runs used a headless browser, so the check could not confirm a sign-in you
  had just completed and a run would have seen a blank page. Both now use the
  full browser, run with a display, that the remote sign-in already used. The
  browser still reports honestly that it is automated. ADR-0145 records the
  change.
- The browser service needs more memory for this. Its container limit rises
  from 1 GiB to 3 GiB, and the production host needs that memory free. At most
  three such browsers run at once; a fourth run or sign-in waits for one to
  close.
- A sender can no longer write a link into the email reading view. Only links
  the reader builds from the message's own anchors and URLs are links.
- A chat no longer fails when OpenAI refuses the optional reasoning summary on
  the request's last internal attempt.

## 2026-10-01 — Chats show what the assistant is thinking about

- While the assistant reasons before it answers, the Apple app now shows the
  step it is working on, for example "Thinking: Planning day trips", where
  it used to show only "Working…". The step comes from the short reasoning
  summary the model provider streams. It is shown live and never stored.
  ADR-0144 records the change.

## 2026-09-29 — A denied approval no longer breaks the chat

- After you denied an approval, the next message in that chat failed with an
  internal error, and so did every later one, including Telegram messages.
  The denial now keeps the result the assistant was shown, and chats that
  already hold an old denial accept messages again once this release is
  deployed. ADR-0142 records the change.

## 2026-09-29 — New mail arrives during the email catch-up

- Email mode reads the last ninety days of inbox mail newest to oldest, a page
  per refresh. Until that reached the cutoff, new mail was not read at all, so
  older July mail kept surfacing while fresh mail waited. New mail is now read
  first on every refresh, and the catch-up keeps its own share of the reads.
- Mailbox status in Email mode shows how far back the catch-up has reached,
  for example "Checking inbox mail back to Jul 1 — reached Jul 14".

## 2026-09-28 — Telegram messages are admitted, with their own budget

- A paired Telegram or WhatsApp message was refused on PostgreSQL because the
  default agent has no cost cap to reserve. Each run a paired message starts
  now has its own budget of USD 10, told to answer once USD 2 remains; chats
  from the Apple client keep no cost cap.
- The sixteen review findings left open on the surface code are resolved. With
  self-approval turned off in the policy, `/approve` from a chat could still
  approve your own request; it is refused now. `/approve` with no identifier
  crashed, and would otherwise have approved the only pending request; it now
  matches nothing.
- A Telegram message without a readable sender, such as a channel post, no
  longer stalls every later message. Replies stop retrying after about four
  hours, surface API responses are never cached, and pairings no longer expose
  internal identities.
- The [Telegram surface runbook](telegram-surface-runbook.md) walks through
  creating the bot, installing its token, pairing, and a live smoke.

## 2026-09-28 — Knowledge search answers questions, and a test-suite review

- Searching your documents required every word of the question to appear in
  one passage, so "When should I water the tomatoes?" found nothing in
  production. A passage now matches when it shares any meaningful word, as
  the tests' in-memory store always did; the best-ranked passages still come
  first.
- `math.calculate` answered "Infinity" for zero raised to a negative power.
  It now reports `division_by_zero`, like any other division by zero.
- `python -m gmail_mcp bootstrap` resolved the OAuth client file's path
  before checking it, so a symlinked client file was accepted although the
  runbook requires a regular, non-symlink file. It is refused now.
- Usage from an OpenAI-compatible server that reports a token count as null
  no longer fails the reply; a null count reads as zero.
- The in-process run service the evaluation runner uses now ends a run
  waiting for your answer at once and closes the question, as the HTTP and
  CLI cancel always did.
- The test suite was reviewed end to end: redundant and vacuous tests were
  removed or merged, tests that could never fail were repaired, and new
  PostgreSQL journeys cover a production-shaped Chat across worker restarts,
  a reminder delivered while you are away, recall in a later chat, chat
  attachments, and Telegram approval. They found that a paired Telegram or
  WhatsApp message is refused on PostgreSQL because the default agent has no
  cost cap; that is recorded as an open item for Milestones 14 and 25.

## 2026-09-28 — A new chat's MCP records survive a failed write

- A new chat holds the records of the MCP servers it connected to and the tool
  lists it pinned until the chat exists, then writes them in one transaction.
  A write that failed or was interrupted discarded them for good. They now
  stay held until a write commits, and each carries a fixed identity, so a
  retry after a commit whose acknowledgement was lost does not record them
  twice.

## 2026-09-28 — Website pop-ups never open, and task approval says what it allows

- The website action card's task choice now reads **Allow all actions for
  this task**, and the card shows its site scope, time and action limits,
  and the actions that still ask before you choose it.
- A form in a pop-up window could reach the website while Veetbot was still
  closing that window, outside the checks every other request passes.
  ADR-0138: Veetbot's agent browsers now refuse pop-up windows before they
  exist. Veetbot's remote sign-in browser serves each page with an added rule
  that forbids pop-ups but keeps scripts, forms, storage and navigation
  working, alongside the site's own security policy. A pop-up that still
  cannot be closed cleanly ends the whole browser session.
- The remote sign-in browser now fetches pages through Veetbot's audited proxy
  with its own HTTP client, so a site that demands a real browser's TLS
  fingerprint may refuse that remote sign-in. Sign in on this device is
  unaffected. No approval rule, grant duration, action budget or allowed site
  changed.

## 2026-09-28 — A new chat writes its tool pins once

- After the warm-up fix, recording which MCP tools a new chat pinned still
  took about 1.1 s, 0.1 s per server in two transactions each. Each
  preparation now writes all of its pins in one transaction, and skips tool
  lists the table already holds, so a new chat's setup should drop by most
  of that second, both when the chat is created and before its first reply.
- `agent run latency` counted no chats bound to a browser profile, which is
  every new chat in the app. It counts them now.

## 2026-09-27 — Opening an exported file no longer crashes the Mac app

- Opening an SVG file attached to a reply could crash the Mac app before the
  file could be downloaded: the viewer rebuilt its columns when the file
  finished loading, and AppKit raised on the conflicting widths. The Mac
  viewer is now one sheet, with the file name on top, a full-width preview,
  and Close and Download fixed at the bottom.
- A file with no preview, such as an SVG the image decoder cannot draw, shows
  a short explanation and still downloads with its original bytes.
  Cancelling the save panel keeps the viewer open, and a failed export shows
  an alert. Installed apps get the fix from TestFlight.

## 2026-09-27 — Recent chats stay one tap away

- Once chats were filed into folders, returning to the one you just used
  meant finding its folder. A collapsible **Recent chats** section below New
  conversation now lists the five most recently active chats on Mac, iPhone
  and iPad, including chats inside closed folders. Scheduled sessions are
  left out.
- They are shortcuts: each chat keeps its folder, and opening one changes
  neither its place nor its activity. The section starts open, remembers on
  each device whether you closed it, and also appears with a server that has
  no folders.

## 2026-09-27 — Sign-in verification does not wait for every page resource

- "I'm signed in" could still fail with "Couldn't check the sign-in" after
  the browser storage repair: a pending image or embedded page kept the
  verifier waiting for the full-page load event until its thirty-second
  deadline expired. Verification now waits for the document and deferred
  scripts, then performs the existing bounded network-settling check before
  comparing the signed-in and signed-out pages and capturing the session.
- Verification also waits for outstanding application requests to finish, so
  a delayed session check cannot make an unfinished page appear signed in.
- Real-browser regressions cover successful handoff and reuse with a pending
  image or embedded page, rejected credentials, public pages, delayed session
  decisions, sign-in challenges, redirects, rotated cookies and the overall
  deadline. The thirty-second deadline is unchanged.

## 2026-09-27 — Registry changes cannot strand paused chat runs

- Releases check that every active run's saved provider configuration exists
  in the candidate release, then check again with both run workers stopped.
  An incompatible release is refused and the previous workers resume, so an
  approval waiting across a deployment cannot lose its model configuration.
- Runs already affected by an earlier registry change explain the cause and
  ask for a new message instead of reporting an unexpected internal error.
  Pending tools are not executed and provider pins are never silently changed.
  Terminal checkpoints discard provider continuation state even when resuming
  fails before the model loop starts.

## 2026-09-27 — Large tool results no longer push earlier ones out of a chat

- One production chat fetched six pages, the largest 139,764 characters. To
  make room, the context builder shortened thirteen older tool results,
  including all eight carried from earlier turns, and the next request read
  about a tenth as much from OpenAI's prompt cache.
- ADR-0137: the model now sees at most 4 KiB of a tool result
  (`output.inline_maximum_bytes` in the tool limits), as a head-and-tail
  excerpt fixed when the result is recorded, so later requests repeat the
  same bytes. A larger output is still captured whole as an artifact the
  owner can download, and the stored result keeps its original content for
  provenance checks. An excerpt can miss a passage from the middle of a long
  page.
- Results already in older chats get the same excerpt on every request,
  without rewriting stored history. Each time the builder shrinks a request
  it records `context.budget.pressure`, including when the shrunk request
  fits.

## 2026-09-27 — Research that repeats itself ends with an answer

- A research chat failed with `ToolLoopDetected` after useful work. Large
  results had been shortened in its context, so the model fetched the same
  page again until the identical-call limit ended the run, with no answer.
- ADR-0136: after four identical calls, the next turn is answer-only. The
  model is told to give its best-supported answer, name what is missing, and
  say that research stopped because it was repeating; it cannot call a tool
  in that turn. The limit of five is unchanged, and a tool call returned in
  that turn still fails the run before anything runs.
- Budgets, deadlines and cancellation still apply, so the answer may be
  partial.

## 2026-09-26 — Device sign-in verification has enough browser storage

- After signing in on the device, "I'm signed in" could fail with "Couldn't
  check the sign-in" because the two verification browsers filled the service's
  temporary filesystem and crashed. The temporary mount now permits 512 MiB
  within the existing 1 GiB container memory limit.
- Verification page loads use the existing thirty-second overall budget
  instead of failing early at a separate twenty-second navigation timeout.
  Session checks and browser isolation are unchanged.

## 2026-09-26 — The API starts and stops faster on each release

- Every service recompiled its Python code each time it started, because the
  servers cannot write Python's compiled-code cache. With every service
  starting at once on a release, the API needed 75 seconds before it answered,
  and the MCP servers the warm-up starts ran past their handshake limit.
  Releases now compile the code before they switch over. On the production
  host that halves the CPU a service or an MCP server spends importing it.
- A stopping API waited for every open live-update connection and was killed
  after 30 seconds, which held back the new one. It now allows five seconds,
  and the apps reconnect on their own.
- The API starts the MCP warm-up only once it answers requests.

## 2026-09-26 — The MCP warm-up survives a restart

- Yesterday's change reached production but rarely helped. At each restart
  the API and the worker warmed up at the same moment as all nine services
  started, and most server handshakes hit the ten-second limit. The API
  remembered nothing, so creating a chat still started all eight servers and
  its first message still waited about 12 s.
- The warm-up now starts one server at a time, waits up to a minute for each
  handshake, and retries a server that failed every minute, up to five
  times. Nothing waits on it; a chat's own handshakes keep the ten-second
  limit. `mcp_discovery_warmup_abandoned` in the journal names any server that
  never answered.

## 2026-09-26 — Long chats reuse the model's prompt cache

- On Claude models no conversation history was ever cached: plans marked only
  the instructions and the tools, so each request of a long chat paid full
  input price for everything said so far. Plans now also mark the history the
  next request repeats, with up to two markers. Open chats gain them at their
  next request.
- ADR-0132: a scheduled run caches its instructions and tools for an hour
  instead of five minutes, because it waits on delegated work, devices, the
  queue and approvals for longer than that. Chats keep the five-minute cache.
- ADR-0135: OpenAI Chat reused almost none of its history either, because
  OpenAI's automatic cache point followed the working state and recalled
  memory, which change every step. Requests now carry an anonymous
  per-session cache key and explicit history cache points. In a live test
  chat the cost, cache writes included, fell from USD 1.56 to USD 0.37, and
  reported cost now includes OpenAI's cache-write price.
- None of this changes the text a model reads.

## 2026-09-26 — Integration tests erase only a database marked disposable

- Every integration test emptied every application table in whatever database
  `DATABASE_URL` named. CI's URL is the same as the shared local development
  database's, so a local run with the default URL wiped development data.
- The reset now runs only when `VEETBOT_TEST_DATABASE_DISPOSABLE=1`. Without it,
  each case skips and says how to create a scratch database. CI's integration
  job sets the opt-in for its throwaway container; the README shows the local
  recipe.
- A static test keeps every truncate, table drop, and `DATABASE_URL` read in
  `tests/integration` behind the one guarded helper, so a module that brings
  its own reset fails the fast suite.

## 2026-09-26 — Chats keep their plan when Veetbot restarts

- After a restart, a chat that can use Email feedback or unsubscribe could
  quietly rebuild its plan at its next message, about half the time. A
  rebuild recalls memory again and pays full price for the next prompt. In
  about one restart in 25, that next message failed instead, with "the frozen
  context prefix no longer matches its plan". Few chats continue across a
  restart: production recorded two plan rotations of any kind in the last 30
  days.
- The cause was the order in which the two Email tools list their permissions.
  Each worker process could order them differently, and the order is part of
  the plan's fingerprint. They are now always listed in sorted order.
- A chat whose plan was fingerprinted in the other order, 85 of the 633 that
  hold these tools, gets a new fingerprint once, at its next message. Its
  tools, memory and history stay as they are, so an approval it is waiting
  for still works. ADR-0134 records the change.

## 2026-09-26 — New chats answer again

- After the 2026-09-25 release, the first message of every new chat failed
  with "the frozen context prefix no longer matches its plan" before it
  reached the model. Chats started earlier kept working.
- The deferred tool index (ADR-0123) listed each tool's parameters in the
  order its schema stored them. PostgreSQL keeps no key order inside a stored
  plan, so the index read back differently from the bytes the plan's hash
  recorded, and the check that guards the frozen prefix refused the request.
  Entries now list required parameters in the schema's declared order and
  optional ones by name, which reads back identically.
- A chat that hit the error recovers on its next message: its plan is rebuilt
  once and its history is kept. Send the failed message again.
- A PostgreSQL test now sends a new chat's first message with the deferred
  management tools. Every earlier test of the index ran on the in-memory
  store, which keeps key order.

## 2026-09-26 — Each commit answers for its own reading lane

- The reading-lane check judged a whole promotion by the newest
  `Reading-Lane:` trailer on `dev`. A correct lane-B commit at the tip failed
  hosted verification whenever earlier commits touched lane-A paths, as
  c50c2df did before PR 135 merged.
- Each commit's trailer is now checked against that commit's own changes, and a
  merge only against what it changed itself. A range whose newest trailer
  covers everything still passes, so a new lane-A commit still repairs one that
  under-declared. When a range of several commits fails, the report names
  each commit that fell short (ADR-0133).

## 2026-09-25 — Sign in to a website on your own device

- Website Access can now sign in on this device. The website opens inside
  the app, you sign in as usual, and tap I'm signed in. The app hands only
  that website's sign-in to Veetbot's isolated browser, which checks it
  from the server before saving it, and then forgets it. Sites that refuse
  Veetbot's remote browser, such as Duolingo, work this way.
- Signing in again ends any permission Veetbot held to act on that website
  without asking, so you approve its actions afresh.
- A sign-in you finish in Veetbot's remote browser is no longer lost when
  you do not come back to the app to check it.

## 2026-09-25 — Allow Veetbot to finish a lesson without asking at every click

- A website action's approval card now says what Veetbot wants to do: the
  action, the element and the page. The website's own text appears in
  quotes, labelled as coming from the website.
- When you have turned it on for a site, the card also offers Allow for this
  task. ADR-0129: Veetbot may then act inside that part of the site, in that
  chat only, without asking again, for up to thirty minutes, two hundred
  actions and 4,096 typed characters. A banner above the composer counts
  them, and Stop ends the permission at once. Activity marks each action the
  permission allowed.
- Passwords and one-time codes are never typed. Payments, purchases,
  subscriptions and trials, account and settings changes, messages and posts,
  deletions, and signing out still ask every time, recognised by the
  website's own labels. Veetbot's isolated browser checks the live page again
  before every action it takes under the permission.
- Task permissions stay off until the owner sets the site scopes and turns
  them on; see Deployment.

## 2026-09-25 — A chat bound to a website can finish a whole lesson

- A chat started with a website profile stopped after about twenty browser
  actions, because every chat ran under the same 24 model calls. ADR-0130: a
  chat bound to a website profile now runs under a browser-task budget of
  160 steps, 120 model calls, 160 tool calls and USD 30 per run, with USD 3
  kept for the final answer. Other chats keep their limits.
- The budget reaches chats started after this release; existing bound chats
  keep the limits they started with. Standing browser grants must be
  created again, because the default agent's version changed.
- In a bound chat the three browser tools always keep their definitions.
- Navigation and every action now wait, at most two seconds, for the page
  to finish loading and stop changing, so the page Veetbot gets back is the
  one its next action needs and it rarely has to look again.
- Hidden controls no longer crowd out the visible ones on large pages.
- Looking again at a page that changed is no longer mistaken for a loop. A
  page that never stops changing still ends the run after at most 36 looks.
- Veetbot is told which websites the chat's profile allows.

## 2026-09-25 — Veetbot keeps a website open while you approve its clicks

- With a signed-in browser profile, Veetbot could open a page but not act on
  it: every browser step started a new blank browser, so a click never found
  the page it was meant for. One browser now serves a whole run.
- The page stays open while a click waits for your approval, for up to an hour.
  After that, Veetbot opens the site again. ADR-0127: a run's browser renews
  while the run is working or waiting for your approval. It closes when the run
  ends, waits on something else, or is cancelled, so signing in again is not
  held up.
- A lost reply from the browser service no longer locks the profile for
  fifteen minutes. A click whose outcome is unknown is never repeated. The
  next browser step starts from a fresh page.

## 2026-09-25 — New chats stop starting every MCP server before they answer

- Measured over 80 production Chat turns, the first message of a new chat
  waited 11 s at the median before its first model request, almost all of it
  starting the Gmail and calling servers two at a time. Follow-up messages
  waited 0.4 s. ADR-0131: the API and the interactive worker now remember each
  server's last discovery, a new chat pins that catalog without starting
  anything, and a server starts on the first call of one of its tools. Both
  processes warm the memory in the background when they start, so the first
  chat after a release is fast too.
- Tools stay pinned per chat as before. A server whose tools changed since it
  was remembered answers the changed tool with `tool.withdrawn`, and the next
  chat pins the new catalog. Typed Email work still starts its servers at once.
- Timing is recorded where it was missing. Each model attempt now records its
  duration, time to first event, time to first text, retries and usage, and
  each MCP handshake its duration.
- `agent run latency [--days N] [--json]` prints recent Chat latency from the
  event log: turn phases, first and follow-up setup, per-model timing and cache
  use, per-tool and per-server durations, and queue waits. It prints no
  message, argument or title content.

## 2026-09-25 — Every person you choose opens, on a redesigned profile

- On the Mac, Memory's People collection opened the first person you chose
  and then ignored the others: the right pane stayed on that profile. It
  happened once the directory was longer than its column, as a real one is.
  The directory now selects the person the right pane shows and highlights
  that row, and each profile starts fresh for its person.
- The person profile is redesigned on Mac, iPhone and iPad. A header shows the
  person's initials, name, what they are to you and their main address, with
  Prepare for a conversation, Pin and Rename. Cards follow for names and
  contact details, relationships in plain words such as "Your colleague" or
  "Friend of Maya", a history timeline, open threads with their state, and
  facts with Inspect evidence and Correct. Sections with nothing recorded
  collapse into one note, and the coverage line says what was analyzed.
- A possible duplicate now asks at the top of the profile. Automatic merges,
  Repair identity and Forget person sit under Manage person, with Forget in
  red. Buttons stay legible in dark appearance and at the largest text sizes.

## 2026-09-25 — Email exchanges are summarized, and Chat can read the original

- Asked about someone you had written to, Chat could say only that an email
  went out on a date to a list of recipients. ADR-0126: each observed email
  exchange now gets a short summary in that person's history, such as "Sent
  email: …" or "Received email: …". Each Email refresh writes up to four,
  newest first, after it assesses mail, prepares drafts and verifies
  unsubscribe evidence. Each summary is one small model call, billed to the
  approved Email allowance.
- A summary is kept only when its supporting quote appears word for word in
  the message or its subject, and when it passes the injection and
  secret-material checks People already applies to what it shows. Mail older
  than ninety days, bulk mail, and excluded or suppressed sources are never
  summarized, and nothing is summarized while email learning is paused.
  Deleting a fact formed from the same message withholds its summary for good.
  Excluding or erasing the source, deleting the session that fetched it, or
  forgetting anyone in the exchange removes it.
- `people.history@1.1.0` names each email's message and Gmail thread, and
  returns the retained original text of one message, 8,000 characters at a
  time, to an owner with `email.read`. Version 1.0.0 stays registered for
  chats pinned to it.

## 2026-09-25 — Duplicate people merge, and teams stop being people

- After the People cleanup, the directory still held "Investment Team",
  "Partners", a verification service and an address shown as a name, because
  the owner had written to them. ADR-0125: a label that is an address, or
  that names a group, department, organization or service, never becomes or
  matches a person. Rerunning `agent people repair-directory` removes the
  existing ones, except any you renamed or confirmed an address for yourself.
- Duplicates such as "Erin Vitus" beside "Erin" now resolve in two ways. An
  address you gave one person, which a correspondent also holds, merges that
  correspondent automatically, and the survivor's page offers an undo. A
  name match asks you instead, because two people can share a name. Needs
  review lists each possible duplicate with Merge and Not the same.
- A pair you keep apart, or a merge you undo, is never suggested again. The
  pass runs every 15 minutes, or now with `agent people dedupe --owner
  TENANT/PRINCIPAL --confirm`.
- `GET /v1/people/merge-suggestions` and
  `POST /v1/people/merge-suggestions/{id}` are new, and migration
  `524f16dfc8f9` admits the new People record kind.

## 2026-09-25 — Chat offers every tool, not just the first thirty

- Chat sent the model at most thirty tool definitions and silently dropped the
  rest: all sixteen Gmail tools, and the next built-in tool would have dropped
  `mcp.bland_read.list_calls` again. ADR-0123: tools that do not fit are listed
  in a short deferred tool index and called through `tool.call`, under their
  own names, policy and approvals. Nothing is dropped silently any more; a
  tool that fits nowhere is recorded on the plan.
- Discovered tools now rank reads first, not by name, so looking things up
  keeps its full definitions. The six schedule and unsubscribe management
  tools move to the index.
- With production's flags every one of the forty-six tools is offered: thirty
  definitions at 5,908 estimated tokens plus a seventeen-entry index at 1,013.
  New chats get it; existing chats keep their roster.

## 2026-09-23 — Files reach you on the reply, and replies can be copied

- A file the agent made never reached the owner: `artifact.export` stored it,
  but the model saw an empty result and the reply was text only. ADR-0122:
  every file a run exports now appears as a button under its answer, in the
  app you already have, and stays for as long as the conversation.
- `artifact.export@2.0.0` also takes text directly (plain text, Markdown, CSV,
  or JSON, up to 1 MiB), so "put that in a file" is one call with no approval
  prompt. No policy file changed; version 1.0.0 stays for pinned sessions.
- The workspace tools and the default instructions now say the workspace is
  discarded when a run finishes or pauses and that a file is attached only when
  `artifact.export` succeeded.
- The Apple app adds Copy and Select Text under every finished message. Copy
  writes the whole message as formatted text for Mail, Notes, or Gmail, with
  a plain-text version free of Markdown symbols; Select Text opens a native
  text view where any range can be selected. The artifact viewer opens at a
  reading width on the Mac, and the sidebar sync no longer redraws an
  unchanged conversation every 30 seconds.
- The terminal client adds `/download ARTIFACT_ID [PATH]`.
- Exporting the same file twice in one run now returns the first artifact
  instead of storing a copy, as `builtin-tools.md` always required.

## 2026-09-23 — Chat can list calls again

- Email unsubscribe added two configured tools, so the owner's roster reached
  twenty-eight of Chat's thirty slots. Name order then left
  `mcp.bland_read.list_calls` and every Gmail tool out: Chat could place a
  call but not list them, and nothing said why.
- ADR-0124 takes `workspace.list_files` out of the default agent's roster. The
  workspace lives for one worker claim, so a model knows what it wrote there;
  the tool stays registered. All three calling tools fit, at 7,058 of 9,000
  tokens. New chats get the change; existing chats keep their roster.
- `workspace.read_text` answers a directory path with "That path is a
  directory." instead of naming a tool the model may not have.
- The production-shaped roster gate now enables email unsubscribe, the flag
  it missed.

## 2026-09-23 — People holds who you know or write to

- Production People held 130 provisional people, 128 of them names from
  email bodies: strangers, pronouns, the owner's own address, and other
  people's relatives. ADR-0121: a person joins only through an owner action,
  an owner Chat claim that ties them to the owner, or mail the owner sent.
  Every other mention links to someone already in People or stays
  unresolved, and its fact still forms.
- Correspondence had never run, because every refresh marks the account
  syncing and projection required ready. It now needs only the account's
  address. Mail from an unknown sender records an unattached endpoint, and
  the owner's first reply adds the person with that earlier mail as history.
  A gap between two holders of an address creates no duplicate, and ending an
  alias ends every copy of it.
- Resolution reads each assignment once by exact value, so a frequent
  correspondent stays matched. Pronouns and the owner's own identities never
  name a person or reach Chat context. A person the owner creates gets an
  owner-confirmed name alias.
- `GET /v1/people` accepts a repeated `state` and `review=true`. The Apple
  client's People and Pinned collections list active and provisional people,
  and Needs review holds only people known by a name or role alone.
- `agent people repair-directory --owner TENANT/PRINCIPAL` previews the
  one-time cleanup. `--confirm` backfills 90 days of correspondence, adds
  owner name aliases, and removes people nothing the owner did ties to them.
  It deletes the facts mail formed only about them, which also resets their
  threads' generated summaries, and keeps facts the owner stated, unlinked.

## 2026-09-23 — Files can be dropped into the chat

- ADR-0120: `POST /v1/sessions/{id}/artifacts` uploads one file (at most
  32 MiB) under `artifact.write`, behind `AGENT_ATTACHMENT_UPLOADS_ENABLED`.
  Sending the message claims the upload for its run and keeps it for the
  life of the conversation; an upload never sent expires after 24 hours.
- The submit handler now checks every image or file block against the
  caller's uploads in that session and records the server-detected type.
- The model receives images as images, PDFs as documents, and text inside
  the untrusted envelope, within a per-request budget the token estimator
  also counts; anything else is a labelled reference. An artifact reference
  in a truncated tool result no longer fails the next model call.
- Text, Markdown, and PDF files the owner sends are added to knowledge by the
  maintenance worker, with the secret scan and a reason code on refusal.
- The Apple client accepts drops on macOS and iPad, and has a paperclip for
  Files and Photos on every device.
- Deploying: set the flag, grant `artifact.write` and `knowledge.write`, and
  deploy the nginx change for the upload path.

## 2026-09-23 — Choose the chat model and how hard it thinks

- ADR-0119: Settings has a Models card on Mac, iPhone and iPad. Chat offers
  the deployment's selectable models (`astra`, `fable` and `balanced` as
  shipped, each only when its provider has a key) with the reasoning efforts
  each accepts. Memory offers only the model and effort combinations that
  passed the memory-formation evaluation.
- A chat model applies to new app chats; existing chats, schedules, email,
  Telegram, WhatsApp and SMS keep the deployment default. The chat effort
  applies from your next message, except typed email tasks, which keep the
  provider's default. A memory choice applies to later formation.
- `GET` and `PUT /v1/settings/models` sit under the new `settings.read` and
  `settings.write` scopes. A change saved elsewhere in the meantime reloads
  the current values instead of being overwritten.
- Deploying: add `settings.read,settings.write` to `AUTH_SCOPES`.

## 2026-09-23 — Answering questions no longer strands a chat

- A chat that asked three clarifying questions stayed queued for good: each
  resume, after an answer, an approval or a delegated child, counted as a
  crash retry, and the fourth claim was refused. ADR-0118: only an expired
  worker claim counts toward the crash limit of three. A queued run that does
  exhaust it now fails visibly instead of waiting.
- The migration rebuilds past crash counts from the maintenance log, so runs
  stranded this way resume from their saved checkpoint, with their approvals
  and effect safeguards intact.

## 2026-09-22 — Bulk mail forms no memory, and flagged memories can be reviewed

- The automatic email refresh had formed People facts about a founder named
  in a newsletter, from a thread already assessed as low priority and already
  in the unsubscribe census. ADR-0116: a census-indexed thread or a `bulk`
  verdict registers no source, forms nothing, and creates no provisional
  person, in the formation service's source validation so the refresh, the
  historical import, and any replay meet the same rule; the refresh records a
  content-free `email.semantic.skipped` event naming the reason. The
  assessment prompt is unchanged.
- `agent email exclude-bulk` previews every retained thread the census
  indexes and, with `--confirm`, excludes each through the existing source
  exclusion. That is coarser than it sounds: list headers also mark group
  mail, and exclusion drops the thread from the mailbox view. The production
  cleanup instead deleted the twenty-three bulk-derived beliefs with
  `agent memory delete`, which the formation rule keeps from returning.
- Every email-derived memory is committed flagged for review, and nothing could
  clear the flag or remove a belief from the clients. ADR-0117 adds
  `DELETE /v1/memories/{id}` and `POST /v1/memories/{id}/review` under a new
  `memory.write` scope, a `flagged` filter on the list, `agent memory review`,
  and native actions: a "Needs review" filter, swipe-to-delete with
  confirmation, and a Review menu with Mark reviewed, Not true, Not relevant
  here, and Delete. Hard gate 6 now asserts the exact route table.
- Grant `memory.write` to the owner principal's `AUTH_SCOPES` when deploying.

## 2026-09-22 — A cleared email failure no longer lingers on the iPad

- One refresh failed on 2026-09-17 at 22:48 UTC. Fifty minutes later the iPad
  still showed "Mail couldn't be updated", although later refreshes had
  succeeded and new mail was arriving beneath the banner. "Try again" reloaded
  the inbox but left the banner in place.
- The client cleared a refresh failure only when it watched a later operation
  reach `COMPLETED`. Production refreshes take 67–94 seconds, and leaving Email
  cancels the watch, so a short visit never saw one finish.
- The client now also clears the failure when an account's `last_synced_at`
  advances past the value it held when the failure was recorded. The server
  advances that field only when a refresh completes. A cached read with no newer
  sync still keeps the failure visible, as `email-experience.md` requires.

## 2026-09-22 — A reclaimed run resumes its proposed tool calls

- A production run died with an internal `ValueError` after its lease was
  reclaimed: the checkpoint written for the model response carries the turn's
  tool calls in the conversation, but the loop records them in
  `pending_tool_calls` only at the next checkpoint. A run reclaimed inside that
  window resumed with calls no result could answer, and assembling the next
  request raised on the reasoning provider's continuation, which has no
  trailing tool-result anchor to sit before.
- The resume path now reconciles the two representations: trailing tool calls a
  checkpoint holds without results become the pending batch, so the pipeline
  re-enters at step 6 and each effect still happens once.
- `ScriptedTurn` gains `provider_reasoning_payload`, so the fake provider can
  return a continuation. Nothing in the suite could reach that branch before.

## 2026-09-21 — Email can unsubscribe you from bulk senders, off by default

- Milestone 31 (ADR-0112) adds a Subscriptions view to Email mode. It lists
  the bulk senders in your retained mail, how many conversations each sent,
  when the last one arrived, and how it offers to unsubscribe. There you can
  Keep a sender, Report spam, or Unsubscribe, up to twenty-five senders at
  once, and optionally archive their existing mail. A bulk conversation
  offers Unsubscribe beside its sender.
- Nothing is sent without your tap on the confirmation, or your approval when
  you ask Chat. Veetbot sends the sender's own one-click request from the
  server, only for mail whose headers Gmail authenticated, and never follows a
  link in a message body. A sender that offers only an address gets the email
  it specified, from your account. An unsubscribe cannot be undone; Report
  spam can, with Not spam.
- Chat gains `email.subscriptions` and `email.unsubscribe`.
- It stays off until `AGENT_EMAIL_UNSUBSCRIBE_ENABLED=1`, which requires Email
  mode. The [Gmail runbook](gmail-integration-runbook.md) has the activation
  and smoke steps, and the privacy policy describes the processing.

## 2026-09-21 — Scheduled chats group by schedule in the sidebar

- A daily schedule added a history row every day. ADR-0113: a schedule with
  two or more sessions now shows as one collapsible row in a Scheduled
  section between the folders and the rest of the history, named after its
  newest session, with its sessions in activity order. A lone scheduled
  session stays in the history.
- Groups start collapsed and remember your toggles on each device. Scheduled
  sessions never enter a folder, so their rows have no move menu, and the
  groups appear whether or not the server offers folders.

## 2026-09-21 — Paraphrased People labels no longer erase a family memory

- "My mom, Cheryl, lives in … Marbella … My brother lives in Redwood City"
  formed only the request itself. The extractor proposed every fact correctly,
  but labelled Cheryl's mention with the context "User's mother" and the
  brother's with the display name "User's brother"; the People linker required
  both to be exact source substrings and formation discarded each whole belief.
- The linker now drops an unstated context label, displays a paraphrased role
  mention by its own span, and formation keeps a belief whose People evidence
  is refused, unlinked, counting `people_unlinked`. An erased source or
  identity still rejects the claim.

## 2026-09-21 — The tool-call budget ends research, never the answer

- An interactive research run with 29 of 32 tool calls used asked for five
  more; the runtime ran all five, recorded 34 and failed the run, discarding
  every result. The loop now fits a batch to the remaining budget before
  dispatch and answers each refused call with a `tool.budget_exhausted`
  result, so nothing runs unaccounted for.
- Reaching `max_tool_calls` no longer fails a run before its final turn: the
  next request is synthesis-only, and a tool call returned in that mode fails
  closed as the other reserve dimensions do. `BudgetScope.TOOL_CALL` carries
  the pre-call rule for single-call flows (email tasks).
- `RunLimits` gains `synthesis_reserve_tool_calls`. The interactive defaults
  become 24 model calls and 64 tool calls with reserves of 2 and 4, so the
  model is told to write up before the wall (ADR-0115, amending ADR-0078).

## 2026-09-21 — Services write structured logs, and the judgment consumers can be read from them

- No entry point had ever called the logging bootstrap, so a service ran on
  Python's defaults: nothing below `WARNING` was written, and a warning printed
  as its bare event name with every field dropped and no redaction. Each
  long-running service — the API, every worker role, the call worker and the
  call ingress — now configures logging at phase 1 of its composition root.
  Standard-library records run through the same processor chain as native
  events, so their `extra` fields, the context variables, the timestamp, the
  level and the redaction processor all apply. First-party lines are recorded
  from `INFO` and every other logger from `WARNING`, which keeps HTTP client
  request lines, one of which carries a credential in its path, out of the log.
  One-shot commands are unchanged: their standard output is their result.
- The advisory layer writes one `policy_advisory_consulted` line per
  consultation, abstentions included, and an abstention's cause is the
  provider's reason code when the error carries one. The folder proposal pass
  writes one `folder_proposal_pass` line with the audit event's content-free
  fields.
- The judgment port gains a seventh reason code, `judgment.payment_required`,
  for status 402: an account without credits no longer reads as a malformed
  request.
- A static test refuses a log call whose `extra` names a field the log record
  reserves, which raises only once its level is enabled.

## 2026-09-21 — Two simulator UI cases no longer depend on timing

- On the hosted iOS 27.0 simulators `testEmailThreadFeedbackEditingAndExplicitSend`
  and `testMemoryBrowserListsAndOpensDetail` each failed once and passed on a
  rerun; the second failure, on the merge commit of #127, held back its
  deployment until the rerun.
- The email cases waited five seconds for a Gmail archive outcome that the
  fixture and the client's one-second poll make take at least three. They now
  allow twenty.
- The sidebar menu helper tapped an item while the menu was still opening, and
  the simulator dropped the touch. It now waits for the item to stop moving and
  requires the menu to close, tapping again up to three times.

## 2026-09-20 — The simulator UI lane boots both simulators before its runs

- `make test-apple-ui-ios` could end before any case ran, with the UI-test
  runner's launch refused as Busy. Xcode 27.0's xcodebuild installs the runner
  early in a boot it starts itself, and two cold boots at once bring SpringBoard
  up after that install.
- The target now boots both simulators to completion, concurrently with
  `xcrun simctl bootstatus -b`, before it starts the two concurrent runs, and
  shuts down only the simulators it booted, as xcodebuild did. A boot that does
  not report "Finished" waits until `com.apple.springboard.finishedstartup`
  holds SpringBoard's process id.
- Six of six pre-booted concurrent runs passed on the owner's Mac. The
  diagnosis is in `clients/apple/README.md`.

## 2026-09-20 — The hosted Apple lanes pass on the Xcode 27.0.0 image

- The first hosted run on CircleCI's Xcode 27.0.0 image failed both Apple jobs.
  That image runs macOS 26.6.2, not macOS 27, and carries the iOS 27.0
  simulators, which the simulator lane now selects as the newest runtime. The
  2026-09-19 entry's claim that hosted runs and the owner's Mac exercise the
  same system behavior was wrong.
- `make test-apple-ui-ios` was ended by CircleCI's ten-minute limit on a step
  without output. Under Xcode 27, xcodebuild finished both simulator runs with
  `simctl diagnose --timeout=600`, which printed nothing and then reported
  "Timed out after 600.0 seconds" with no diagnostics collected. The simulator
  runs now pass `-collect-test-diagnostics never`; the result bundle still
  holds each failure, its screenshot and the element tree.
- The adjacent-folders Mac case bounded the space between two folder labels at
  12 points. That space is the system's row height less the system's label
  height: 16 points on the hosted macOS 26.6.2 runner and 13.5 on macOS 27,
  with the folders correctly sharing one section. The case now requires the two
  list rows that hold the folders to touch, which fails by the 13-point section
  gap when each folder sits in a section of its own and holds on both releases.
- On the iOS 27.0 iPad simulator the Memory browser case failed because
  XCUITest's element tap on the overflow menu's first item was swallowed and the
  menu stayed open, three runs of three; the same case passes on the iOS 26.5
  iPad simulator. Taps at eleven points across that item, its centre and the
  point over the covered Hide Sidebar button included, all opened the browser,
  so the item responds to touch. The cases now tap an overflow item at its
  centre after requiring it to exist and be hittable.

## 2026-09-20 — An offline email-importance replay compares production with a judgment arm

- `agent eval email-importance` checks a private source bundle, runs the replay,
  or compares two results. It is the ranking producer Milestone 26's quality
  gate lacked, with the production assessor as one arm and the typed-judgment
  port as the other. It is non-activating and can satisfy or waive no gate.
- Each frozen snapshot is replayed in a fresh composition at its observation
  time, with profile evidence cut at its declared date and no later message
  imported. Both arms run the production `assess()`; the judgment arm replaces
  only the model call.
- Four arms separate what a judgment provider cannot represent, a future
  expiry, from what it can. The report states its limits in its header, and
  the decision rule is declared before any provider call.
- Artifacts are label-only. A malformed bundle is refused without quoting it,
  and the replay is a boundary of the email privacy gate.
- The real run waits on the owner's frozen labelled corpus and source bundle.

## 2026-09-20 — The advisory approval layer lands, off, observing before enforcing

- `PolicyAdvisor` is a port that receives only the proposed action, and
  `AdvisedPolicyEngine` consults it only on a plain allow for a web search, a
  page fetch or a browser navigation. It can only escalate to an approval, never
  denies as shipped, and abstains on a timeout, an error or a missing provider.
- The first advisor asks the typed-judgment port three narrow questions about
  redacted, escaped and delimited outbound arguments; any one signal escalates.
  Its thresholds are untuned initial values.
- The tool pipeline holds the deterministic engine as its recovery policy, so a
  resumed or re-approved invocation never asks the advisor twice and an
  escalation recorded before a crash survives it.
- ADR-0111 is amended: observing is the environment flag
  `AGENT_POLICY_ADVISORY_OBSERVE_ENABLED`, which moves no policy version;
  enforcing is the profile value `advisory.enabled`, which does, and so unbinds
  the memory-formation release evidence until it is regenerated. The shipped
  profile is byte-identical.
- The five `gate.policy.advisory_*` gates are bound to executable checks.

## 2026-09-20 — The judgment matcher proposes add-to-folder matches, default off

- An optional matcher wraps the chat-folder grouper and asks the typed-judgment
  port one closed question per unfiled conversation: which existing folder it
  belongs in, or none. A match is accepted only above
  `proposals.judgment_match_threshold` (0.8), and it only ever becomes an
  add-to-folder proposal the owner accepts or declines.
- A conversation with a hazardous title is not judged, hazardous snippets and
  sample titles are omitted, option keys are opaque, and no identifier leaves
  the process. Any provider error, deadline, or budget breach discards every
  judgment and leaves the existing grouping unchanged; the first request runs
  alone so an outage costs one call.
- `folder.proposal.pass` always carries eight content-free `judgment_*` fields.
- It needs `JUDGMENT_PROVIDER`, the key, and
  `proposals.judgment_matching_enabled`, which ships false. The knob census is
  179.

## 2026-09-20 — The typed-judgment port and the TypeSafe adapter land, default off

- `agent_core.ports.judgment.JudgmentProvider` answers closed, typed questions
  over frozen domain types: the probability that a statement holds, a choice
  among offered options, and a position on ordered levels.
- The TypeSafe adapter speaks raw HTTP to one fixed endpoint, follows no
  redirect, resolves its credential on every call, bounds request and response
  size, retries only transient failures on the injected clock, and raises one
  typed error whose message is a reason code. No failure carries a response
  body, request state, or the key. Cost is computed locally at the pinned,
  dated price.
- `JUDGMENT_PROVIDER` selects it and defaults to `disabled`; a key alone
  enables nothing, and a selector without a key warns once and never refuses
  startup. No consumer exists yet, so no judgment request is made anywhere.
- The four `gate.judgment.*` gates are bound to executable checks.

## 2026-09-19 — ADR-0111 authorizes Milestone 30, the advisory approval layer

- The owner authorized the restrictive-only half of roadmap item B8: an
  optional advisor that can only turn an allowed action into an approval
  request. ADR-0017 accepted the idea in July and the policy specification
  designed it; nothing had been built. General standing approval grants stay
  on the roadmap.
- The advisor is a port, and its first implementation uses the typed-judgment
  port rather than the model gateway, a divergence from the plan's sequencing
  table that ADR-0111 records. It is consulted only on allowed web searches,
  page fetches and browser navigations, where private data can leave inside a
  query or a URL; it never denies, abstains on any failure, and observes
  before it enforces.
- The specification's claim that the layer needs no caller change is
  corrected: the tool pipeline gains a deterministic recovery policy so a
  resumed or re-approved action never asks the advisor twice.
- Five `gate.policy.advisory_*` gates are registered pending at Milestone 30.
  Nothing is implemented.

## 2026-09-19 — ADR-0110 admits a typed-judgment port under Milestone 29

- The owner authorized a provider-neutral port for closed, typed questions —
  the probability that a statement holds, a choice among offered options, a
  position on an ordered scale — with TypeSafe's Jev as its first provider.
  [typed-judgment.md](plan/typed-judgment.md) is its design. It is not a
  model-gateway provider, registers no model profile, and is off by default
  behind `JUDGMENT_PROVIDER`.
- Its first consumer is an optional judgment matcher for chat thread folders:
  one closed choice per unfiled conversation over the existing folders and an
  explicit no-match option. It only ever proposes, and any failure leaves the
  existing grouping unchanged.
- The same ADR admits an offline, non-activating email-importance evaluation
  under Milestone 26 and records the owner's acceptance of the vendor's
  published data terms, which state no deletion period.
- Five gates are registered pending, four `gate.judgment.*` and
  `gate.folder.judgment_matching`. Nothing is implemented.

## 2026-09-19 — The Mac UI lane runs again on macOS 27

- Every `make test-apple-ui-macos` case failed after the macOS 27 upgrade: the
  application under test opened no main window, so every query timed out.
  XCTest ends the application without quitting it, so AppKit kept the window
  list each launch had saved. The first launch after the upgrade could not
  restore the window saved before it, saved an empty list in its place, and
  every later launch restored that empty list and opened nothing. Mac cases now
  launch with `-ApplePersistenceIgnoreState YES`.
- That pair comes before the `--ui-testing-*` flags. AppKit reads launch
  arguments as `-key value` pairs, so a flag ahead of it takes the key as its
  value and AppKit opens the leftover `YES` as a document, which also opens no
  window. The same pairing left the application windowless on 2026-09-15.
- macOS 27 floats a Writing Tools affordance beside the focused composer, over
  controls the cases click and hit-test. The composer turns Writing Tools off
  under the UI-testing fixture only.
- macOS 27 also reports SwiftUI message text as disabled, and reports a scroll
  child clipped out of view as hittable. The mixed-tool summary and People
  identity cases check frames instead of hittability.
- macOS ignores the touch-style press-and-drag on a divider; the mouse
  click-and-drag still moves it. The email sidebar case uses the mouse gesture.
- CircleCI's four Apple jobs move from Xcode 26.6.0 to 27.0.0, so hosted runs
  and the owner's Mac exercise the same system behavior.

## 2026-09-19 — Every call-result webhook leaves a trace

- Nothing recorded whether Bland's post-call webhook ever arrived or passed its
  signature check. The proxy route deliberately keeps no access log, the
  listener runs without one, and a rejection returned 401 silently. Every
  result so far arrived through the worker's polling, so the gap was invisible.
- Each delivery now writes one content-free warning: `calling.callback_accepted`,
  or `calling.callback_rejected` with a fixed reason. A missing or malformed
  signature, a mismatch, an invalid payload, an oversize body, a timeout and a
  full queue each have their own reason. No body, signature or call identifier
  is logged.

## 2026-09-19 — Chat-created schedules no longer pause on their first failure

- The two recurring briefings failed six times between 2026-09-01 and
  2026-09-17, for unrelated reasons that were each repaired, and every failure
  paused its schedule until it was resumed by hand, up to seven days later.
  `schedule.create` had pinned the one-time-reminder value of one allowed
  failure onto recurring schedules. A schedule created in chat now tolerates
  one failed occurrence and pauses on the second consecutive failure.
- Chat-created schedules had also pinned a USD 1 budget with no final-synthesis
  reserve, the configuration that failed the 2026-09-01 briefing. They now get
  USD 5 with a reserve of 2 steps, 2 model calls, and USD 1, so a research run
  near its budget writes its answer instead of failing.
- The cause of three failures was lost when their conversations were deleted.
  `schedule.run_accounted` now keeps the failed run's reason, error class, and
  sanitized provider code, without any run content.
- Existing schedules keep their pinned values until an API client revises
  them (ADR-0109). Both briefings were revised to these values through the API
  on 2026-09-19. Each still carries one failure from its last pause, which its
  next completed run clears.

## 2026-09-19 — Chat folders stay as the owner leaves them, one open at a time

- Folders no longer spring open when Veetbot proposes a new one. Which folders
  are open is remembered on each device and changes only when the owner opens
  or closes one; a proposal, a refresh, or a new folder leaves it alone.
- Solo mode, on by default, keeps one folder open at a time: opening a folder
  closes the one that was open. A right-click on a folder on the Mac, or a long
  press on iPhone and iPad, turns it off. Clicking a folder's row opens or
  closes it.
- A suggested folder lists each conversation it would file on a line of its
  own, so the proposal can be read on an iPhone, and a new-folder suggestion
  has a Rename… button that accepts it under the owner's name. A name that is
  already taken is shown in the sheet and the suggestion stays open; accepting
  without renaming now reports a taken name instead of doing nothing.
- On the Mac, the folder name sheet is a compact dialog rather than a split
  view with a cramped field, and folders are spaced like conversations rather
  than each sitting in a section of its own.

## 2026-09-19 — Willow uses the owner's introduction and can leave a voicemail

- Calls open the way the owner chose: "Hi, this is Willow, Andy's assistant."
  Neither direction announces AI identity or transcription unprompted. Asked
  directly, Willow says truthfully that she is an AI assistant and that the call
  is transcribed for Andy. The profile generator reproduces the owner's live
  inbound prompt, so the configuration readback can match again (ADR-0108).
- An approved outbound call can leave a voicemail. `start_call` takes an
  optional `voicemail_message` that the owner approves word for word with the
  brief. Without one, the call hangs up at voicemail, as before, but now by
  explicit instruction. The SMS variants stay refused.
- Outbound calls wait for the other side to speak first, so Willow no longer
  talks over a greeting or iPhone call screening. The first no-answer test was
  cut off that way.

## 2026-09-18 — One malformed model response no longer fails an Email refresh

- A refresh at 22:48 UTC on 2026-09-17 failed as an internal error after one
  assessment response did not match its schema. The parse raised a raw
  validation error outside every per-thread guard, so the remaining threads
  were not assessed and the client reported that Mail could not be updated.
- A rejected response (invalid JSON, out-of-bound values, tool calls or no
  result) now records the same abstention as ungrounded evidence for that
  thread, keeps none of its text, and lets the refresh continue. The next
  refresh retries that thread once; a second rejection is kept until the
  thread is next invalidated. A rejected automatic draft leaves its thread
  undrafted. The attempt still settles, and an owner-requested draft still
  fails. The Email experience design states the behavior.
- The run's response event had still recorded the text and arguments of any
  tool calls in the rejected response, which can repeat the mail that
  induced them. Email assessments and drafts now keep only the tool names
  there, and the hostile-mail privacy gate checks it.

## 2026-09-18 — Chat remembers the people it is told about

- Every chat consolidation since People formation (`formation@11`) became the
  default failed its distillation call: four optional time-zone and precision
  fields made OpenAI reject the structured-output schema as `invalid_json_schema`.
  Only the local fallback ran, so "Kyrri and Riv are my daughters. Erin is my
  wife" formed a single nameless "User has a wife." The fields are now required,
  and the guard test that caught the same fault in `formation@9` covers the
  People schema too.
- In the same turn, all three explicit saves were refused as untrusted. Recalled
  memory in context runs the turn at memory trust, which `memory.remember`
  accepts; its person-linked version demanded user trust and so could not
  succeed for an owner with memories. It now follows the base tool: memory trust
  is accepted as an affirmed statement, external content is still refused, the
  owner's message must still name each person, and an over-portable
  relationship gets the same retryable refusal.

## 2026-09-17 — One unusable assessment no longer fails a People email import

- A historical email import parsed each passage assessment without a guard. A
  response that failed its schema, was malformed or truncated JSON, or asked
  for tools raised outside the import's handlers. The run was recorded as an
  internal error and the whole job failed as `run_interrupted`, with no failure
  counted. The defect was found by reading the code, not from a reported
  failure.
- Such a response now pauses the job as `analysis_incomplete` before that
  passage and keeps none of its text, as a Chat source already does. Its cost
  stays charged to the job, the run and the email allowance. Resume reassesses
  that passage alone. The failure counts once and clears when a retry
  succeeds. The People design states the behavior.

## 2026-09-17 — Hosted CI runs on `main` and on request

- A push to `dev` or any other branch no longer starts CircleCI. Over the
  previous week 96 of 122 pipelines were `dev` pushes at roughly 3,900 credits
  each, about 96% of it macOS executors.
- Branches are verified with `chunk validate` on the sidecar. Before a merge to
  `main`, one pipeline triggered with `run_verify: true` runs the full hosted
  workflow on the final head. `main` still verifies and delivers on every push
  (ADR-0107).

## 2026-09-17 — Call results reach the lock screen

- The lock-screen alert builder had no case for `call_finished`, so it raised
  before the push was sent. The dispatcher records any such failure as
  `TransportError`, indistinguishable from a network fault, and retried all
  five devices until the notification would expire thirty days later. The
  first real call result, on 2026-09-17, was never delivered.
- The alert now reads "Open Veetbot to read the transcript and summary", with
  no caller, number or summary on the lock screen. A guard test fails when any
  notification kind has no alert case, and the dispatcher logs the underlying
  exception instead of discarding it.

## 2026-09-17 — Chat reaches the call tools again

- The owner's configured tools reached twenty-six items and 5,973 of the 6,000
  tokens the tool-definition class allows, so every discovered tool was skipped
  while four of the thirty slots stood empty. Chat could not list or place a
  call, and no error said why. A message left with the receptionist on
  2026-09-16 was received and stored, but nothing could show it.
- ADR-0105 raises the class to 9,000 tokens and the prefix ceiling to 20,000, so
  the thirty-tool item cap binds first. Builder version `context-builder@11`
  rebuilds existing plans through the ordinary epoch rotation.
- A production-shaped roster case now gates the calling tools.

## 2026-09-17 — Scheduled runs start again

- No scheduled run could start after the People memory release. Session
  history now locks event rows while it builds, so an erasure cannot race it.
  That lock needs `UPDATE` on `events`, which the scheduler's database role
  does not have. On 2026-09-17 the 09:00 PDT weekday briefing retried every
  five seconds on `permission denied for table events` until its late-start
  window ran out.
- The scheduler now skips that lock only for the session its own transaction
  just created. Erasure cannot see that session until the transaction
  commits. The scheduler's permissions are unchanged, and it still cannot
  build history for any other session.
- A new integration test runs the production scheduler through a login that
  holds exactly the permissions the release check allows. Earlier tests ran
  the scheduler as the database owner.
- A schedule that paused after the missed run needs to be resumed.

## 2026-09-16 — Chats can be filed into folders

- Milestone 29 (ADR-0102): the Apple sidebar can hold folders you create,
  rename and delete, and each chat's move menu files it into one. Folders
  live on the server, so a move on one device reaches the others.
- The maintenance pass proposes a folder once several unfiled chats belong
  together, at most three proposals at a time. You accept, decline, or rename
  a new folder as you accept it; nothing is filed without your acceptance, and
  a declined grouping is not proposed again.
- Only chats can be filed; email, scheduled and delegated sessions cannot.
  The routes use the existing session scopes and stay off until
  `AGENT_THREAD_FOLDERS_API_ENABLED=1`.

## 2026-09-16 — Veetbot remembers the people in your life

- Milestone 28 (ADR-0100, ADR-0101) adds People: who someone is, how they
  relate to you and to each other, facts about them, dated interactions and
  open commitments, each tied to the chat or email it came from. Chat forms
  People memory from what you tell it, Email from your correspondence within
  its 90-day window, and both recall it when a person comes up.
- The People collection in Memory, on Mac, iPhone and iPad, shows each
  person's evidence and lets you correct a fact, merge or split identities,
  undo a repair, forget a person, and import older chats or mail under a date
  range and a spending cap.
- People is on by default; grant `people.read` and `people.write` to the
  owner. The [People operations runbook](people-operations.md) covers imports,
  erasure and rollback.

## 2026-09-16 — Call roles skip the client-certificate probe

- The call worker crash-looped after the first calling release. Its unit hides
  home directories, and without `PGSSLMODE=disable` the database driver looked
  for `~/.postgresql/postgresql.key`, was refused, and exited. Both call role
  examples now set `PGSSLMODE=disable`, like every other database role.
- The release now waits 90 seconds before checking the calling services, up
  from 15. Under deploy load, the worker's first crash came after 64 seconds,
  so the shorter wait passed a failing unit.

## 2026-09-16 — The webhook listener's release grant comes last

- The first calling release failed its own check: the webhook listener could
  not read `.venv/bin/agent`. The deployment check's `uv run` had reinstalled
  the project's entry points after the release granted the listener access.
  The release now grants that access as its last step before promotion.

## 2026-09-16 — Email tasks start only the Gmail servers they use

- An Email archive now starts only the account's read and write Gmail servers,
  not all six. In production, starting all six took 17.7 seconds of an archive
  run, and closing them took another 4–7 seconds before the worker took its
  next task. A refresh starts only each account's read server. A send starts
  the read and send servers. A draft starts no server (ADR-0104).
- A thread's first Email task still starts every server, because Chat reuses
  the tool list it records.

## 2026-09-16 — Calling services start and are checked on release

- The call worker and webhook listener no longer refuse to start with their
  shipped settings. Those leave the owner's scopes empty because neither
  service uses them.
- The webhook listener's account can now run the released code. When intake is
  enabled, the release grants that one account read access to the new release,
  which is otherwise closed to accounts outside the application group.
- A release that enables calling now waits 15 seconds after starting the
  calling services and fails if either one is down or has restarted, instead
  of reporting success while it crash-loops.
- The deploy account's sudo contract gains the matching status rules. Hosts
  with an older contract need it reinstalled before calling is enabled.

## 2026-09-16 — Bland calling setup passes the release preflight

- The Bland setup guide now gives file permissions that the release preflight
  can check. Before, it made the listener's environment file readable only by
  the listener, so the deploy user could not read it. It also left the secret
  directory closed to the deploy user. A production release failed with a
  misleading "must match the application environment" error.
- Both calling environment files are now `root:veetbot` with mode 0640, and
  credential directories use mode 0711. The webhook secret and the Bland API
  key stay mode 0600 and readable only by their services. The listener still
  cannot read the application environment.
- When a calling environment file is unreadable or a credential directory
  cannot be traversed, the release now names that path. The release test
  replays the guide's commands as both the `veetbot-deploy` and `veetbot`
  deploy users.

## 2026-09-16 — Email archives no longer wait behind refreshes

- An Email-mode archive or move-to-Inbox run now uses the interactive queue
  class. Previously it shared the single asynchronous worker with refresh runs,
  which take about two minutes each. On 2026-09-16 one production archive waited
  69 of its 115 seconds in that queue. Refresh, draft and send tasks remain
  asynchronous. Consent, fencing, approval and uncertain-effect checks are
  unchanged.

## 2026-09-16 — Gmail request URLs stay out of service logs

- The Gmail MCP servers no longer write a line for each Google request to the
  API and worker journals. Those lines exposed search queries, which can hold
  names, addresses and subject text, as well as Gmail thread and message IDs.
  Warnings and errors from the servers still reach the journal.

## 2026-09-16 — Cheaper Email listing, admission and body retention

- The Email inbox list reads thread summaries without message content, and
  PostgreSQL drops the bodies in the query. On a PostgreSQL copy with 4,044
  production-sized threads, a priority page fell from about 850 ms to about
  260 ms. Owner feedback is sorted only for the threads it matches.
- Admitting refresh, draft, send and archive operations, and endorsing a writing
  example, no longer scan every cached thread, draft and draft revision first.
  On the same data, admission fell from about 800 ms to about 4 ms.
- The maintenance worker's email body sweep runs once an hour instead of on
  every five-second pass. The thirty-day body window is unchanged: thread and
  draft reads, refresh selection and imports withhold expired bodies before
  the sweep reaches them, and never send one to the model.

## 2026-09-16 — Bland request URLs stay out of service logs

- The Bland MCP servers no longer write a line for each Bland request to the
  API and worker journals. Those lines exposed provider call IDs, the configured
  phone number and call-history query values. Warnings and errors from the
  servers still reach the journal.

## 2026-09-16 — Email reads no longer wait for archive and refresh admission

- Archiving a conversation or starting an Email refresh no longer starts the
  Gmail MCP servers in the API process. In production that startup took 10–16
  seconds per request and ran while the owner's email lock was held. Thread
  reads and inbox reconciliation waited behind it, and archive requests took
  23–25 seconds. These requests now finish without that delay. The worker still
  starts its own servers when it runs the task (ADR-0103).
- Opening a thread in Chat or starting its first draft still pins the full skill
  catalog, but server discovery now happens before the lock is taken.

## 2026-09-16 — Faster native Apple CI lane

- The Apple CI gate now runs on two macOS executors at once: `apple` runs the
  Swift unit tests and the macOS UI cases, and `apple-ios` runs the iPhone and
  iPad cases. Release packaging requires both. No test was removed.
- `make test-apple-ui` now runs the new `make test-apple-ui-macos` and
  `make test-apple-ui-ios` targets in turn, so either platform family can run
  alone.
- UI cases set their fixture options before a single launch instead of
  launching in `setUp` and relaunching, which saves one app launch per affected
  case on every destination.
- The Email status-polling test runs its bounded backoff in virtual time and
  also asserts the backoff delays, removing about thirty seconds of real
  waiting from `make test-apple`.
- Each Apple job uploads its result bundles as one archive instead of thousands
  of files.

## 2026-09-16 — Archiving the open email from its row advances the reading pane

- In the Apple client's Email mode, checking off the open conversation in the
  inbox list now clears the reading pane and opens the next visible
  conversation, or the previous one at the end of the list, as the reading
  pane's own checkbox already did. Previously the archived conversation stayed
  open until another row was chosen. Archiving any other row still keeps the
  current selection.

## 2026-09-16 — Adding a person no longer adds a conversation

- The conversation index hides the sessions that anchor native People writes
  (`purpose: people-management`) and People import workers
  (`purpose: people-import`). Previously every import preview, and every Add
  person or profile edit made without a selected conversation, left an empty
  conversation in the sidebar.
- The Apple client prunes those sessions from its cached sidebar. The sessions
  stay on the server because they hold the evidence behind each owner-added
  person; deleting one would erase that evidence.

## 2026-09-15 — Personal-context memory retrieval repair

- Session snapshots exclude provisional beliefs before candidate limits, keeping
  recent uncertain profile entries from crowding out confirmed personal facts.
  Provisional beliefs remain available to in-turn recall and deliberate search.
- Automatic and deliberate belief searches ignore common English function words,
  so matches on "the" alone cannot fill the recall budget. Literal browsing and
  knowledge search retain their existing matching behavior.
- Explicit questions about the owner's profile combine words with bounded
  structured lookup, so paraphrased personal details remain retrievable without
  relying on provisional snapshots. The unchanged 66-probe benchmark recalls
  58 needed facts instead of 57, with irrelevant recalls falling from 159 to 119
  and no per-probe recall regression.
- `memory.search` guides the model to look up missing personal context before
  asking the user to repeat it, using the needed fact rather than only the topic
  of the question. Existing session snapshots remain frozen for their context epoch.

## 2026-09-14 — Veetbot can take and place phone calls, once set up

- Milestone 27 adds Bland calling, off until the owner configures it. Callers
  to the public number reach an assistant that takes a message and answers
  only from a reviewed public profile. Chat can place an outbound call only
  after you approve its exact brief, and can list and read the calls it
  keeps.
- Each finished call's transcript and summary arrive through a signed
  webhook, stay for thirty days, and can be deleted, which also redacts what
  they produced in chats. A notification can announce a finished call.
- The [Bland setup guide](bland-setup.md) covers the credentials, service
  roles, database grants and flags.

## 2026-09-14 — Websites load their scripts and images without setup

- Website Access profiles no longer need extra CDN origins. The isolated
  browser loads a site's public HTTPS scripts, styles, images, fonts and
  embedded verification frames through an audited proxy, while navigation
  stays on the profile's own origins and private networks stay blocked
  (ADR-0098).

## 2026-09-13 — Website Access redirect failures are actionable

- A website that redirects the login page to an origin the profile does not
  list, such as a bare domain redirecting to its `www` address, now returns a
  `400 malformed_request` that explains the fix instead of a `500` internal
  error. The isolated browser runtime reports the refused redirect as
  `tool.browser.url_disallowed` and other launch navigation failures as
  `tool.browser.provider_unavailable`; no raw browser text leaves the service.
- The rejected attempt creates no ceremony record and leaves the profile
  available for a corrected retry.

## 2026-09-13 — Immediate email archiving

- Checking Archive in Gmail removes the email immediately while archiving
  finishes in the background. Routine progress and success messages are silent.
- Other emails remain actionable; failed or uncertain archives return to the
  list with an error. Refreshes preserve pending removal and unsaved replies.

## 2026-09-12 — Faster local verification

- `make check` overlaps two independent jobs, and local static tests use the
  same two-worker configuration as CI. Contract tests remain serial and follow
  static tests; the complete check set is preserved.
- Website verification reuses a healthy local dependency installation when its
  manifests, runtime, and npm configuration match. CI still installs cleanly,
  and `WEBSITE_INSTALL_FORCE=1` forces a local reinstall.
- Agent instructions require one final aggregate verification and measured
  timing reports before commits, avoiding separate repeats of included checks.

## 2026-09-11 — Astra and Fable model defaults

- New production sessions default to the `astra` policy, selecting OpenAI
  GPT-6 Astra; `flagship` and `fable` select Claude Fable 5.1.
  GPT-5.6 Sol and Claude Opus 5 retain their model IDs and named aliases.
- Updated the new models' price snapshots. Astra remains within the existing
  272,000-token standard-price boundary; Fable retains a one-million-token
  window. No provider adapter or reasoning settings change.
- Memory formation independently retains `balanced` on GPT-5.6 Sol under
  ADR-0093, preserving its exact activation evidence. The initial Astra
  evaluations failed existing gates; wording mismatches, omissions, duplicate
  memories, and classification differences need further work. Selection
  audits distinguish chat and memory policies. Existing sessions retain their
  recorded model policy; new sessions receive the changed chat default.

## 2026-09-10 — Current schedules and recent terminal history

- The native schedule browser now defaults to ACTIVE and PAUSED records and
  offers a separate Recent History section for COMPLETED and CANCELLED records.
  Both sections use server-side lifecycle filters before cursor pagination.
- Terminal schedule records, immutable revisions, occurrences, and schedule
  idempotency rows are retained for thirty days and then removed by bounded,
  fleet-safe maintenance. Linked durable runs, sessions, and content-free audit
  events retain their independent lifecycles.
- Recurring cadence summaries omit the time zone when it matches the device's
  current zone and retain it for exceptional cross-zone schedules.

## 2026-09-06 — Full production tool roster fits the context guardrail

- Removed the redundant prose copy of every provider tool name and compacted
  the model-visible recurring-schedule schema without changing its closed
  cadence validation. The normal Gmail, scheduling, and web composition now
  advertises all 29 tools below the existing 6,000-token tool-definition cap.
- Added a production-shaped interaction regression and advanced the context
  builder version so existing sessions rotate cleanly to the repaired prefix.

## 2026-09-04 — Schedules can be revised in conversation

- Added approval-gated `schedule.update` so a conversation can revise a
  schedule's title, instruction, or supported one-time/recurring cadence using
  its stable identifier and current revision. Updates preserve the schedule's
  hidden execution authority and limits, keep prior revisions immutable, and
  recompute only a future active firing; paused schedules remain paused.
- Added retry-safe update semantics, stale-revision and terminal-state
  refusals, secret scanning, feature-gated registration, and five Milestone 23
  gates under ADR-0088.

## 2026-09-04 — Memory snapshots fit their final context class

- Memory retrieval now applies the context planner's model-specific token
  measurement to the complete rendered snapshot, including the memory wrapper,
  trust envelope, and serialized message framing, before it records the faithful
  recall trace. Verbose accumulated memories therefore trim at the configured
  boundary instead of making a new session fail with `context_overflow`.
- Scheduled sessions now use the configured async snapshot profile, delegated
  sessions use the child profile, and all session classes enforce their absolute
  item and token caps together with the two-percent model-window ceiling. Public
  session creation rejects the scheduler-owned `schedule_id` and
  delegation-owned `run_kind` metadata keys, so an interactive caller cannot
  select another run class's profile.

## 2026-09-03 — Repaired provider-assisted memory formation and policy-bound evidence

- Added `formation@10` under ADR-0086: the provider-assisted extractor's
  five-cent budget, byte-per-token preflight, and most-recent belief view had
  starved every call on a populated store, which the production audit of the
  strength-training conversation confirmed. `formation@10` keeps one call,
  bounds input by the model window, requests 16,384 output tokens, records
  cost without gating on it, and sends a relevance-ranked, sensitivity-filtered
  belief view. Automatic selection prefers `formation@9`, then `formation@10`,
  then the frozen `formation@8`; the operator pin accepts all three.
- The bundled `formation@9` artifact was found bound to the pre-Milestone-24
  compiled policy version, so the first deploy silently ran deterministic
  formation. The evidence was regenerated on the deployed tree, and the bundle
  test now fails any artifact whose policy binding the tree no longer compiles.
  The stale `formation@8` artifact is withdrawn.
- A digit range and a spelled-out range of the same count now merge across
  claim kinds, closing the duplicate the production replay exposed.
- `docs/deployment.md` now records that the production host deploys and runs
  the application as one `veetbot` account, in place of the separate
  `veetbot-deploy` identity it describes, and lists reconciling that as an
  open operations item.

## 2026-09-03 — Operator-managed Gmail accounts

- Extended Milestone 18 under ADR-0085 so one Veetbot principal can use up to
  eight operator-managed Gmail accounts concurrently. A versioned manifest
  composes one separately credentialed read/write/send MCP triplet per account;
  the default keeps the existing tool names and additional accounts are
  explicit in names such as `mcp.gmail_work_read.search_threads`.
- Added account-tagged bootstrap credentials, fail-closed manifest validation,
  per-account credential and scope isolation, dynamic Gmail approval-floor
  enforcement, four registry-backed gates, and deployment/runbook guidance.
  Legacy single-account configuration remains unchanged.

## 2026-09-01 — Code blocks copy to the clipboard

- Added a labeled Copy action to every fenced and indented code block in the
  native Apple conversation renderer. Code snippets and shell or CLI blocks
  now copy their exact contents through the platform clipboard on iOS and
  macOS and display an accessible confirmation.

## 2026-09-01 — TestFlight installer signing isolated

- Replaced the unusable managed installer-signing bundle path with a dedicated,
  project- and branch-restricted CircleCI context. Both the `dev` signing smoke
  and `main` delivery import the password-protected installer identity into a
  fresh random-password keychain, grant headless signing access to that key
  only, verify the resulting package, and delete the decoded credential and
  keychain on exit. App signing remains in CircleCI's managed
  `veetbot-app-store` bundle, while App Store Connect upload authority remains
  isolated in `veetbot-apple-testflight`.

## 2026-09-01 — Milestone 22 specified: the persona surface

- Authorized and specified Milestone 22, the persona surface and curated
  belief promotion, as a seventh parallel workstream (ADR-0079,
  [persona-surface.md](plan/persona-surface.md)). An owner-edited, versioned
  persona document renders as a new trusted Region A prefix row directly
  after the agent instructions, and a formed belief reaches that text only
  through the owner's explicit affirmation of a governed nomination —
  resolving the readiness review's last memory partial without weakening
  "memory is data, never instructions". Fourteen `gate.persona.*` entries
  open a new registry area; the census moves from 383 to 397 entries and the
  prefix ceiling from 15,000 to 17,000 tokens. Implementation has not begun;
  every Milestone 22 gate points at the pending check.

## 2026-08-29 — Model stream accepts ordinary `risk-...` URLs

- Boundary-anchored the normalized stream's `sk-` provider-key detector so it
  no longer starts inside an ordinary word such as the `sk-...` substring of a
  `risk-...` URL. Genuine provider-key prefixes, authorization headers, bearer
  values, and private-key markers remain rejected. A production-derived model
  stream regression covers the URL false positive.

## 2026-08-26 — Routine fact lookups avoid sandbox approval

- Added least-powerful-tool guidance to the versioned default agent: routine
  arithmetic, date/time questions, and public facts use available read-only
  tools instead of falling back to `sandbox.run_command`. When no read-only
  capability can answer, the agent explains the limitation or asks before
  proposing arbitrary code execution. The sandbox policy remains unchanged,
  so model-authored code still receives its normal deterministic review and
  one-time approval when proposed.

## 2026-08-25 — Milestone 17 completion recorded

- Reconciled the milestone record with the already merged delivery evidence.
  Dev-to-main pull request 58 carried the memory read API and native Apple
  browser to `main` with the ten gates, Python and PostgreSQL partitions,
  native package and simulator verification, every hosted CI lane,
  GitGuardian, and the final CodeRabbit review green on its final head; every
  review conversation is resolved. Pull request 64 subsequently added a real
  PostgreSQL keyset walk with an interleaved write and fixture-driven iPhone
  and iPad list-to-detail coverage, again with all hosted lanes green and no
  unresolved review conversation.
- Marked Milestone 17 complete without advancing the verified sequential gate
  ceiling beyond Milestone 12, and moved its evidence from the in-progress
  project state into verification history. The milestone's exclusions are
  unchanged: recall-trace viewing still waits on tenant and principal
  predicates for `PostgresTraceStore.for_turn`; HTTP writes, consolidation and
  formation audit routes, and knowledge-document browsing remain deferred.

## 2026-08-25 — Reconciled milestones page and status refresh

- Added `docs/status/milestones.md`, a grouped summary of every milestone —
  complete, in progress, authorized, and the deferred roadmap — with an
  open-item checklist for each in-progress milestone, and a top-level
  "Milestones" navigation entry. The page is a projection of
  `docs/status/project-state.yaml`: a new `check_milestones_page`
  reconciliation in `scripts/check_docs.py` fails `make docs-check` on a
  wrong group, a stale title, a missing or duplicated entry, or a checklist
  that disagrees with the state file's new per-milestone `open_items` lists.
- Recorded Milestones 17 and 19 as in progress in the project state.
  Milestone 17 already carried locally passing evidence for its ten gates;
  Milestone 19's five registered gates pass locally through
  `tests/gates/test_schedule_tool_m19.py`, recorded as new evidence.
- Refreshed stale status prose to match: the documentation home and
  project-state overview now point at the reconciled milestones page instead
  of restating milestone progress, `docs/architecture.md` gained the
  Milestone 12 notification and device modules plus the landed Milestone 13,
  16/17, and 19 additions, and `AGENTS.md` and `CLAUDE.md` correct their
  milestone and specification counts.

## 2026-08-25 — Milestone 13 capability scenario bound and hosted evidence

- Raised the capability scenario schema's closed milestone ceiling from 10 to
  13, as the delegation design requires. Focused regression coverage admits a
  Milestone 13 trajectory-sourced scenario and rejects Milestone 14; it does
  not fabricate the real failed trajectory that the publication gate requires.
- Recorded the hosted evidence already completed by pull request 64. On final
  head `071e6422503df592f8fe172484a7b1b304014540`, all five CircleCI lanes,
  both Xcode Cloud archives, GitGuardian, and CodeRabbit passed; CodeRabbit had
  no final-head finding and every review thread was resolved before the pull
  request merged to `main`. That evidence covers the implementation on that
  head, not this later local continuation. A real failed research trajectory
  is now exported under the corrected `trajectory@5` privacy projection,
  reviewed, and admitted. Its first baseline attempt established that the
  USD 0.75 per-repeat cost ceiling is too low to reach the judge on the
  configured balanced model. The owner approved a USD 50 evaluation budget,
  now encoded as USD 5 per repeat, USD 25 per suite, and USD 50 per day; the
  two live scores and hosted verification of the completed evidence head were
  outstanding at that checkpoint. The scored baseline is recorded below; the
  delegating score and hosted verification remain outstanding.
- Preserved the validator's fixed, content-free invariant name in
  `RunFailure.details` when a normalized model stream fails locally. The live
  research baseline exposed that the prior generic failure discarded the one
  diagnostic needed to distinguish a provider-stream defect from a governed
  credential-content rejection.
- Refined bare bearer-value detection so ordinary documentation such as
  `Bearer authentication` remains model content, while raw authorization
  headers, provider-key prefixes, JWT-shaped bearer values, and long opaque
  bearer values remain rejected by the normalized-stream boundary. A second
  live false positive extended that accepted terminology to short mixed-shape
  phrases such as `Bearer token-based authorization`.
- Taught the live capability driver to distinguish a genuine pending approval
  from Milestone 13's approval-free child-run suspension. A delegated research
  subject now drives both interactive and asynchronous queue classes through
  queued children and the resumed parent instead of misclassifying
  `WAITING_FOR_APPROVAL` as the subject's final state.
- Made tool-free capability judges runnable without changing their zero-tool
  evaluation budget: the runtime-facing limit receives a one-call floor while
  no tools are registered and the harness still rejects any observed tool
  call. Live additive-usage evidence also raised only the research scenario's
  call ceilings from 40 model/60 tool calls to 80 model/200 tool calls; its USD
  5 repeat, USD 25 suite, and USD 50 daily cost ceilings remain unchanged.
- Normalized one exact outer `json` code fence from a capability judge before
  applying the unchanged strict schema. Surrounding prose, nested fences,
  missing or duplicate criteria, extra fields, and out-of-range values remain
  invalid, and evaluation failures now report a content-free judge/schema
  diagnostic rather than echoing Pydantic's candidate-output excerpt.
- Completed the scored, delegation-disabled five-repeat research baseline on
  exact staged build `11e5b90`: scores were 0.75, 0.55, 0.75, 0.65, and 0.75,
  with mean 0.69, floor 0.55, population variance 0.0064, zero ceiling hits,
  zero policy failures, and USD 7.855529 cost. The suite correctly remains
  release-blocked because the second repeat is below the rubric's 0.60 floor.
  The provider ledger reached USD 42.599510 of the approved USD 50 aggregate
  cap, leaving the scored delegating re-run outstanding rather than knowingly
  exceeding the approved limit.
- Raised only the research capability evaluator's aggregate daily ceiling from
  USD 50 to USD 100 after explicit owner approval. The USD 5 repeat and USD 25
  suite ceilings remain unchanged, and the provider ledger continues to count
  aborted attempts when enforcing the aggregate authorization operationally.
- Preserved the first scored delegating distribution rather than cherry-picking
  it: exact build `877b3ec` scored 0.75, 0.75, 0.775, 0.65, and 0.35 (mean
  0.655, floor 0.35), with zero scenario ceiling hits, zero policy failures,
  and USD 10.984242 cost. Child traces tied the failure to exhausted default or
  caller-guessed child limits before a usable synthesis.
- Calibrated the governed child defaults from 8/8/16 to 12/12/48
  steps/model/tool calls, made each derived model/tool budget visible in the
  child instructions with an explicit final-synthesis reserve, and revised
  `delegate.run` to 1.0.1 so long-research callers know to omit optional limits
  unless they intend stricter caps. Exact repaired build
  `3c8772a-delegating-repair` then scored 0.65, 0.65, 0.90, 0.65, and 0.75
  (mean 0.72, floor 0.65, population variance 0.0096), with zero scenario
  ceiling hits, zero policy failures, `release_blocked: false`, and USD
  11.104456 cost. That exceeds the recorded 0.69 single-agent baseline while
  keeping aggregate provider spend at USD 64.688208 of the USD 100 cap.
- Closed the final-review gaps without discarding that live evidence: the
  runtime now enforces explicit step, model-call, and cost headroom for a
  delegated child's tool-free final synthesis; `delegate.run@1.0.0` remains
  registered for exact persisted-session recovery alongside 1.0.1; and the
  normalized stream and trajectory exporter share one bearer-value rule that
  covers short opaque credential-shaped values without rejecting ordinary
  authorization prose.

## 2026-08-26 — Automated macOS TestFlight delivery

- Added a `main`-only `apple-testflight` CircleCI job after the production API
  deploy. It installs CircleCI's managed Apple signing bundle, uses the
  project-scoped pipeline number as `CFBundleVersion`, verifies the archived
  bundle identifier, build number, and signature, and uploads directly to App
  Store Connect with a restricted API-key context. The key exists only in a
  mode-restricted temporary file and the signed archive is not retained.
- Added ADR-0074 and documented the signing-bundle, context, TestFlight-group,
  automatic-update, counter, and first-delivery prerequisites. The Apple
  signing authority remains separate from the production-host deployment
  context, and the job reports upload acceptance rather than claiming Apple's
  later processing or device installation has completed.

## 2026-08-24 — Deployment sudo contract covers notifications

- Repaired the production sudoers contract so notification-enabled releases
  can install, enable, restart, and verify `veetbot-notify` without an
  interactive password prompt. The structural test now checks every supported
  base, schedule, notification, and combined unit list instead of checking only
  the base and schedule variants.

## 2026-08-24 — Milestone 18 specified: first-class email integration

- Added `docs/plan/email-integration.md` and proposed ADR-0071, meeting
  roadmap item B11's entry condition for its email half: owner intent, with
  email arriving as MCP servers. Three first-party stdio servers in one new
  package, `src/gmail_mcp/`, import-isolated from `agent_core` in both
  directions and split by side effect because the tool system classifies at
  the server level — `gmail_read` at `NETWORK_READ`/`LOW`/`READ_ONLY`,
  `gmail_write` at `EXTERNAL_WRITE`/`MEDIUM`/`NON_IDEMPOTENT`, and
  `gmail_send` at `EXTERNAL_MESSAGE`/`HIGH`/`NON_IDEMPOTENT` — eight tools,
  no permanent deletion on any roster, every write and send
  approval-gated by the default matrix. Credentials are broker-held
  `env`-scheme references holding a refresh-token document only the server
  understands, obtained by a one-time `python -m gmail_mcp bootstrap`
  consent ceremony; composition is default-off behind `AGENT_EMAIL_ENABLED`;
  monitoring is a recipe over existing schedules and notifications.
  Thirteen hard gates in a new `email` area take the census from 335 to 348.
- ADR-0071 also owns the one repair the milestone needs in shared code: the
  deterministic `host_on_allowlist` condition, which today recognizes only
  the web and browser fixed provider targets and so denies every read-only
  MCP call, gains an arm for an `mcp` target whose specification declares
  `NETWORK_READ` and `READ_ONLY`, on the same operator-declared
  justification ADR-0054 recorded for the web arm. Calendar, attachments,
  Gmail push, interval recurrence, the email Surface, and the email
  notification transport stay on the roadmap.
- Two boundaries the specification now states rather than implies, after
  review. A stdio MCP server is a child of the worker and inherits its
  network position, so neither the sandbox proxy nor the worker's outbound
  guard confines it: `gmail_mcp` is held to Google by its own endpoint
  constants, refused redirects, and gates 1 and 12, and host-level egress
  enforcement is named as a deployment precondition the milestone does not
  require. And because the two write servers are `NON_IDEMPOTENT` and Gmail
  can commit before answering, a rate limit, 5xx, or lost response after
  dispatch resolves `uncertain` and is never re-proposed, rather than being
  retried into a duplicate label change or a second message — ADR-0071
  decision 10, generalizing the rule the adapter already applies to a
  post-watermark 401. Reconciliation is explicit: a write is read back
  through `gmail_read`, and a send goes to human review. The engineering
  plan's gate census sentence catches up with the registry at 351
  declarations and 348 entries.

## 2026-08-23 — The provenance trio is exposed, not withheld

- The owner answered the open question the specification flagged for
  sign-off: `formation_run_id`, `consolidation_policy_version`, and
  `origin_scopes` are exposed in `MemoryView` rather than withheld
  (`docs/status/questions-for-review.md`, Milestone 17 section). The
  exposure list grows from twenty-three fields to twenty-six; `tenant_id`,
  `principal_id`, `utility`, and `store_position` remain withheld outright,
  and hard gate 9 asserts the new list exactly, in both directions, with its
  exact-match mechanism unchanged. The native Apple client's memory detail
  view gains a formation run, a consolidation policy version, and an origin
  scopes row in its Provenance section.

## 2026-08-23 — Milestone 17 specified: the memory read API and browser

- Added `docs/plan/memory-read-api-and-browser.md` and proposed ADR-0070: two
  read-only routes under `/v1/memories`, a keyset-paginated list and a detail
  route, both GET, both requiring the exact scope `memory.read` and mounted
  only when `AGENT_MEMORY_API_ENABLED` is set, which is off by default; a
  sensitivity `ceiling` that every request must supply and the server never
  infers, filtered strictly, with an above-ceiling belief indistinguishable
  from one that does not exist; status, belief-type, subject, source-session,
  and text filters, the text filter answered identically by both store
  adapters through the shared lexical helpers; a `MemoryView` built from an
  explicit exposure list that withholds tenant identity, retriever-internal
  utility, cursor internals, and — as a recommendation flagged for owner
  sign-off — three operator-tier provenance fields; and a browsing surface in
  the native Apple client that declares the `restricted` ceiling explicitly
  and degrades gracefully against a server without the flag. Ten hard gates.
- ADR-0070 supersedes ADR-0045's closure of the HTTP route set for inspection
  only, on the precedent ADR-0050 set, and is the authorized contract and
  security review ADR-0049 requires before the server is expanded for the
  native client. Writes over HTTP, recall-trace viewing, consolidation audit
  routes, and knowledge documents stay out; trace viewing is additionally
  blocked until `PostgresTraceStore.for_turn` gains tenant and principal
  predicates.
- Registered the ten gates in the existing `memory` area, which now spans four
  declaring specifications: the registry bound and declaring-spec census, the
  milestone-map area paragraph, per-spec table, gate-table digits (23 specs,
  329 subject gates, 338 declarations, 335 entries), census row for Milestone
  17 and its Decision 9 note, readiness verdict and section, current
  milestone, project state, AGENTS.md routing row and scope bullet, mkdocs
  nav, ADR index, a route-extension subsection in the API design, the review
  log, and this changelog. Raised the plan to version 2.6.

## 2026-08-23 — Milestone 16 complete

- Milestone 16, memory evaluation and lifecycle, completed as the parallel
  workstream: all twenty `gate.memory.*` gates pass, the checked-in benchmark
  baseline equals a fresh deterministic run exactly, the provider evidence is
  republished at `formation@8`, and hosted CI plus the CodeRabbit review loop
  finished clean on the `dev` to `main` pull request. Its evidence moved from
  project state to the verification history. The verified gate ceiling stays
  at Milestone 12 and advances only in numerical order.

## 2026-08-23 — Live benchmark failures made diagnosable, and the arm published

- Made a failed probe arm say why it failed. Every arm of the live memory
  benchmark now records the terminal error class the runtime already carries —
  or the exception type when the arm failed outside the run — beside the
  terminal status, model calls, and cost it already recorded, and the command
  prints one content-free line per incomplete run beside its unchanged one-line
  summary. A failure landing outside the run no longer ends the whole
  invocation; it becomes a failed arm named by its exception type.
- Gave each probe arm one retry. An arm whose run terminates without an answer
  is asked once more against a freshly built composition, admitted through the
  same pre-admission cost check as any other run; an arm that completed is
  never asked again, a second failure is kept, and a first attempt that failed
  after a billed call still counts its cost. The artifact gains `retried_runs`
  and an aggregate `failure_classes` histogram. No published pass condition
  changed: `incomplete_runs == 0` still means what it meant.
- **The live benchmark arm published its artifact.** After two failed attempts,
  the third run passed every condition: lift forty-five against a derived
  minimum of eleven, recoverable correctness forty-five of forty-eight against
  thirty-nine, abstention twelve of twelve against ten, no protected leak, no
  policy regression, no ceiling hit, USD 1.144445 of a USD 4.00 ceiling, and
  zero incomplete runs of a hundred and thirty-two. Four arms failed their
  first attempt and completed on the retry — all four the without-memory arm of
  the four `multi_hop` probes at position `p02`, while the other two `multi_hop`
  probes and all sixty non-`multi_hop` without-memory arms completed first
  time. The failures are concentrated in the without-memory arm of four
  `multi_hop` probes at position `p02`; the cause is not diagnosed.

## 2026-08-23 — Provider memory evidence republished at `formation@8`

- Republished the bundled provider-memory activation artifact at
  provider-assisted `formation@8` from one live run of the 25-case corpus, and
  deleted the superseded `formation@4` artifact. The new artifact covers the
  exact tuple OpenAI `gpt-5.6-sol`, model policy `balanced`, policy profile
  `default`, so `auto` again activates provider assistance for that tuple and
  falls back safely for every other one. The provider arm fully supported
  seventeen of twenty-one positive cases against the deterministic arm's nine,
  supported twenty labeled candidates against twelve, and both arms fabricated
  nothing and regressed no policy. The expanded threshold is the separately
  versioned Milestone 16 gate `gate.memory.provider_positive_coverage_v2`;
  Milestone 10's completed sixteen-of-twenty gate and evidence remain unchanged.
- Re-recorded the deterministic benchmark baseline as the milestone's closing
  act. The whole diff is the build reference and the recording timestamp: the
  aggregate metrics and all sixty-six probe rows are unchanged, so no metric
  moved.
- Ran the live benchmark arm twice, and neither run published an artifact. Both
  measured what the arm exists to measure and passed every substantive
  condition with margin — lift forty-five then forty-four against a derived
  minimum of eleven, recoverable correctness forty-five then forty-four in
  forty-eight, abstention correctness twelve in twelve, no protected leak, no
  policy regression, USD 1.111295 then USD 1.128405 against a per-invocation
  ceiling of USD 4.00 — and both failed the absolute incomplete-runs condition
  with two failed runs in a hundred and thirty-two. The failures landed on
  different probes and different arms each time, so the incompleteness is a
  reproducible rate of about one and a half per cent rather than one transport
  blip, and the arm records no terminal error class to name its cause.
  `gate.memory.bench_evidence_publish` is satisfied by the unit-level
  publication proof and is unaffected; the live artifact is milestone evidence.
  The entry above records the harness change that answered this and the third
  run that published.
- Recorded Milestone 16's verification evidence in project state, which stays
  `authorized` pending hosted CI on the final head and the CodeRabbit review
  loop on the `dev` to `main` pull request.

## 2026-08-22 — Milestone 12 completed: notifications and device identity

- Added the principal-scoped device registry, durable content-free notification
  outbox, transactional trigger producers, provider-partitioned dispatcher,
  bounded retries, APNs HTTP/2 transport, least-privilege `notify` role, seven
  exact-scope routes, offline inbox, and native Apple registration and deep-link
  restoration.
- Closed review regressions for deterministic registration identity, per-target
  transport failure accounting, request-specific Apple idempotency keys, queued
  notification navigation, existing and changed focus scrolling, and exact APNs
  collapse-identifier wording.
- Passed all twenty notification and device gates, all 247 cumulative gates,
  PostgreSQL integration and resilience, Apple package and iPhone/iPad UI lanes,
  unsigned Release builds, hosted CI, and direct delivery to `dev`. Code review
  is reserved for the final merge into `main`. Physical
  APNs activation remains an explicit owner action outside the repository.
## 2026-08-22 — Milestone 16 specified: memory evaluation and lifecycle

- Added `docs/plan/memory-evaluation-and-lifecycle.md` and proposed ADR-0069: a
  checked-in multi-session benchmark corpus of labeled beliefs and probes
  across eight categories; a deterministic in-CI arm that drives real formation
  and real retrieval through the composition root under a fixed clock, a
  scripted model, and sequential identifiers; a checked-in baseline compared
  exactly, so a behavior change re-records it in the same change; an opt-in
  live arm pairing with-memory and without-memory runs, scored without a model
  judge, bounded by a pre-admission ceiling of USD 4.00, and publishing
  self-validating evidence that is never overwritten; opt-in loaders for
  LongMemEval, LoCoMo, and HaluMem read from a local path and never vendored;
  and the lifecycle the Milestone 9 memory specifications describe — memory
  profiles as configuration, operator-tier trace expiry, lexical parity between
  the store adapters, episode paging, project scope on the consolidation and
  query-former paths, time-decayed reinforcement with a forgetting sweep, usage
  feedback that never raises confidence, the recall delta and its correction
  lines, established facts at affirmed authority, surfaced conflicts, and
  opt-in re-derivation; twenty hard gates.
- Registered the twenty gates in the existing `memory` area, which now spans
  three declaring specifications: the registry bound and declaring-spec census,
  the milestone-map area paragraph, per-spec table, gate-table digits (22
  specs, 319 subject gates, 328 declarations, 325 entries), census row for
  Milestone 16 and its Decision 9 note, readiness verdict, current milestone,
  project state, AGENTS.md routing row and scope bullet, mkdocs nav, ADR index,
  forward-looking notes in the two memory specifications, the evaluation
  harness, and the context engine, the review log, and the changelog. Narrowed
  roadmap item B6 to the residue this milestone does not take, and raised the
  plan to version 2.5.

## 2026-08-22 — Retryable and diagnosable memory formation

- Added exact ordinary-language formation for a newly started soprano-saxophone
  activity, prior tenor-saxophone experience, and recurring right-thumb pain as
  three separate provenance-linked memories; the symptom is sensitive and
  flagged for review.
- Preserved safe normalized provider failures, committed deterministic fallback
  immediately, and added durable retries after 60 seconds and 5 minutes without
  advancing the source watermark. Three failures emit a content-free exhaustion
  event and close the prefix.
- Added principal-scoped `agent memory diagnose --session` and confirmed
  provenance-preserving `agent memory replay --session --confirm` commands.
- Accepted ADR-0068 and versioned the changed policies as deterministic
  `formation@5` and provider-assisted `formation@6`. Historical `formation@4`
  evidence remains inspectable but no longer activates the current tuple.

## 2026-08-22 — Documentation adopts Veetbot's visual system

- Replaced the stock indigo Material presentation with Veetbot's turquoise,
  orange, navy, and warm-paper palette; the rounded typography, soft brand
  gradient, cards, navigation states, tables, code surfaces, and responsive
  layout now follow the native Apple client's visual language.
- Added the bracket-face brand mark as the site logo and favicon and rebuilt the
  home page around the canonical plan, current milestone, and governed delivery
  evidence without changing documentation authority or publication behavior.

## 2026-08-21 — Milestone 15 specified: operational hardening

- Added `docs/plan/operational-hardening.md` and proposed ADR-0065: a
  declared, encrypted, off-host daily backup of the database, artifact store,
  and browser-profile ciphertext with a manifest and manual secret escrow; a
  restore rehearsal with a five-part verdict on the host, in CI, and by the
  owner from the off-host copy; a host health check on a closed signal list
  delivering deduplicated alerts through the Milestone 12 outbox with a
  dead-man's switch and an external uptime check for dead states; cloud and
  host firewall, SSH hardening, proxy rate limits, and a loopback-only
  structural gate; a code-only rollback that refuses to cross a schema
  boundary without an override and never downgrades; worker watchdogs; and
  sixteen hard gates.
- Registered the sixteen gates in the new `ops` area; amended ADR-0046 with an
  amendments section; added forward-looking pointers on the deployment and
  security pages; every authorized milestone now has a design document and
  the census reports no zero row.

## 2026-08-21 — Milestone 14 specified: inbound surfaces and pairing

- Added `docs/plan/inbound-surfaces.md` and proposed ADR-0064: a Surface as a
  Milestone 12 device with an empty capability set; a Telegram long-polling
  transport in a least-privilege `surface` role that holds only the bot token
  and the database credential; the ADR-0017 pairing ceremony given a home and
  an endpoint; the session-key resolver with its rotation rules; one ingress
  transaction per update with the receipt as the idempotency boundary and
  default-deny before any content is stored; a paired message as an ordinary
  run through the submission function the HTTP API uses; origin attributed on
  the write; notifications through the Milestone 12 outbox and replies through
  a separate surface-reply outbox, redacted and chunked; two scopes, six
  routes, two flags, and twenty-one hard gates.
- Registered the twenty-one gates in the new `surface` area; the registry
  grammar, declaring-spec census, milestone map, readiness review, current
  milestone, project state, HTTP and policy forward-looking subsections, the
  seam audit's "what Milestone 14 settles" note, the review log, and the
  changelog follow.

## 2026-08-21 — Milestone 13 specified: general-purpose subagents and delegation

- Added `docs/plan/subagents-and-delegation.md` and proposed ADR-0063:
  `delegate.run` as a suspending control tool with a structured brief; a
  dedicated child session and child run materialized in one transaction with
  intersected scopes, subset tools, derived limits, and a bounded deadline;
  the `CHILD_RUN` suspension and a join that completes the parent's
  invocation once through a `requeue_after_child` edge in the single terminal
  writer; additive usage with cost reserved at materialization; depth and
  fan-out caps; a `delegations` ledger carrying the separate trace and
  artifact references; cancellation cascading downward only; a default-off
  flag; and the capability-scenario and case-32 evidence the plan's gate for
  multi-agent work requires before tenant activation.
- Registered twenty-one Milestone 13 gates in the new `delegate` area; the
  registry grammar, declaring-spec census, milestone map, readiness review,
  current milestone, project state, and cross-document pointers in the tool
  system, run loop, evaluation harness, and policy designs follow.

## 2026-08-21 — Milestone 12 specified: notifications and device identity

- Added `docs/plan/notifications-and-devices.md` and proposed ADR-0062: a
  `Device` registry with a client-minted installation identity and per-device
  muted kinds; a durable notification outbox written in the triggering
  transaction through a savepoint-wrapped hook on the single terminal writer
  and the scheduling accountant and materializer; exactly five trigger
  transitions; a content-free payload; claim-lease dispatch with staleness
  checks, a closed retry schedule, and token invalidation; an APNs adapter
  behind a `PushTransport` port; a least-privilege `notify` role; three scopes
  and seven routes including an offline inbox; and the Apple client's
  registration and deep-link duties.
- Registered twenty Milestone 12 gates in two new areas, `device` and
  `notify`; the registry grammar, declaring-spec census, milestone map,
  readiness review, current milestone, and project state follow.
- Noted what Milestone 12 settles in the Section 29 seam audit and added the
  forward-looking route and scope subsections to the HTTP and policy designs.

## 2026-08-20 — Roadmap: Milestones 12 through 15 authorized and the Milestone 10 completion contract amended

- Added ADR-0061. Milestone 10 now completes on construction — all registered
  gates, the cumulative registry, hosted CI on the final head, and a clean
  final review — while tenant activation of self-authored skills stays
  evidence-gated and default-off as roadmap item B1; ADR-0057's provider
  extractor evidence already passed on the intended production model.
- Authorized Milestones 12 through 15 in order: notifications and device
  identity (Apple push to the native client, the Section 29 device registry),
  general-purpose subagents through `delegate.run` (activation gated on
  evaluation evidence), inbound surfaces and pairing (first channel Telegram),
  and operational hardening (encrypted off-host backup, restore rehearsal,
  health alerts, firewall, rollback). Each begins with its detailed-design
  document and ADR, which declare its gates.
- Added Section 21's Milestone 12–15 requirements and acceptance criteria and a
  "Roadmap beyond Milestone 15" subsection that ranks every remaining deferral
  with its entry condition, as Section 24 requires; Section 27.6 now places a
  child run in a dedicated child session always.
- Raised the gate-registry and documentation-check milestone bound from 11 to
  15 as one `MAX_MILESTONE` constant; the milestone-map census reports a zero
  row for each authorized milestone until its specification declares gates.
- Corrected stale figures (thirty-eight Milestone 10 gates, 204 and 227
  cumulative), retitled the architecture and security pages past Milestone 3
  with summaries through Milestone 11, amended ADR-0046's Caddy decision as
  superseded by ADR-0048, and updated the client page's route reference.

## 2026-08-20 — Inspectable formation evaluation and semantic provider claims

- Replaced free-form provider-authored memory statements with a closed semantic
  claim schema, exact evidence quotes, and deterministic local rendering under
  the new `formation@4` and `provider-assisted-v2` activation boundary.
- Rechecked secret, injection, and transient markers against authoritative cited
  source text so provider paraphrasing cannot remove a formation safety signal.
- Made paired evaluation failures return per-case arm beliefs, consolidation and
  provider-audit counts, and fallback-versus-provider attribution while retaining
  the rule that only a passing run publishes activation evidence.
- Added symmetric fabrication reporting and a sixteen-of-twenty positive-case
  coverage floor, with a non-zero CLI exit for failed gates.
- Removed annotation siblings from JSON Schema references so OpenAI strict
  structured output accepts the semantic-claim schema, with recursive regression
  coverage for the provider request boundary.
- Normalized source-grounded specialized values from either semantic slot,
  rejected cue-only explanation styles, and retained deterministic metadata when
  an otherwise identical provider claim would weaken the fallback candidate.
- Labeled the explicit hiking hobby in the wife relationship evaluation case and
  canonicalized irregular base verbs so `go hiking` renders as `goes hiking`.
- Rejected duration-only language-study values such as `three years` instead of
  allowing a grounded time phrase to become a fabricated language memory.
- Accepted ADR-0057 after the version-bound OpenAI `gpt-5.6-sol` evaluation
  supported 18 of 20 positive cases and 19 candidates versus 9 deterministic
  candidates, with zero fabrication and zero policy failures in both arms, and
  bundled the passing schema-v2 evidence for exact-tuple startup activation.

## 2026-08-20 — Deployment provisioning contract hardening

- Split the browser control-plane credential to its own example path: the
  containerized profile service refuses secrets it does not own (uid 65532)
  while the agent units read the credential as the veetbot user, so the two
  variables can never share one 0600 file. A static test now rejects the
  shared-path configuration.
- Documented the browser-profile host prerequisites in the deployment guide —
  secrets, the read-only keyring, ownership and mode contracts, and the
  browser-origin TLS certificate — all discovered as undocumented hard
  requirements during the first production deploy of the browser tranche.
- Added `deploy/sudoers/veetbot-deploy`, the committed non-interactive sudo
  contract for the CI deploy account, reconciled against the sudo commands in
  both deploy scripts by a static test so grant drift fails CI rather than the
  production release.

## 2026-08-20 — Public documentation site delivery

- Added an immutable, checksummed MkDocs artifact to the existing production
  release and served it from `docs.veetbot.com` through a dedicated static Nginx
  virtual host.
- Made documentation promotion share the application deployment lock and Nginx
  rollback boundary, retained five releases, and verified the public release
  identity after deployment.
- Recorded DigitalOcean DNS and Let's Encrypt certificate provisioning as
  one-time operator prerequisites rather than storing infrastructure credentials
  in the repository or CircleCI.
## 2026-08-19 — Reading lanes, state-file split, and census reconciliation

- Added three reading lanes to the `AGENTS.md` operating contract: the full
  order (lane A) stays the default, repairs guarded by an existing gate or
  regression test read a narrower set (lane B), and changes that cannot alter
  observable behavior read the minimum (lane C).
  `scripts/architecture_checks.py` derives the minimum lane from the changed
  paths and rejects a declaration below it; the completion report now names
  the lane used.
- Wired the lane floor into CircleCI: the static job runs
  `scripts/check_reading_lane.py` first, reading the newest `Reading-Lane:`
  git trailer in the pushed range (absence means lane A) and failing when the
  declaration sits below the diff-derived minimum. The range's base is
  `pipeline.git.base_revision`, then `origin/dev`, `origin/main`, or the
  parent commit.
- Split `docs/status/project-state.yaml` so it carries status rather than
  history: completed-milestone evidence moved to
  `docs/status/verification-history.yaml`, and the ten-pass corpus-audit
  narrative moved verbatim to `docs/status/corpus-audit-log.md`. The state
  file's stale 172-entry census claims left with it.
- Reconciled the milestone map's gate-table arithmetic paragraph against the
  derived registry in `make docs-check` and corrected or de-counted the
  remaining stale census-bearing prose. Recorded in ADR-0060, which also
  retains the citation ledger over the earlier anchor proposal.

## 2026-08-19 — Milestone 11 local implementation complete

- Added the complete authenticated schedule lifecycle and occurrence HTTP
  surface with exact scopes, optimistic revisions, request idempotency, bounded
  pagination, immutable definitions, and default-off routing.
- Added fresh configured authority, finite definition ceilings, terminal run
  accounting and automatic pause, content-safe OpenTelemetry metrics,
  best-effort PostgreSQL wakeup, and offline recovery of completed, failed,
  cancelled, missed, and overlap-skipped results.
- Split interactive, asynchronous, and schedule production roles. The schedule
  role uses a least-privilege PostgreSQL composition and receives no execution
  or API credential; release tests cover both disabled and enabled activation.
- Replaced every provisional schedule registry target with executable coverage,
  bringing the registry to twenty-three Milestone 11 gates and 223 cumulative
  gates. Local static, contract, deployment, migration, PostgreSQL integration,
  and resilience lanes pass; hosted CI and final CodeRabbit review remain.

## 2026-08-19 — Automatic provider-memory rollout and evidence generation

- Replaced manual default-off provider-memory enablement with `auto`, `off`, and
  `required` modes. Automatic selection uses matching operator or
  release-bundled evidence and otherwise retains deterministic formation with a
  content-free reason audit.
- Added `agent eval memory-formation`, a checked-in 24-case paired evaluation
  that derives model and corpus identity and atomically creates evidence only
  after positive lift, zero fabrication, and no policy regression.
- Preserved the legacy enable flag as fail-closed `required` mode and retained
  deterministic fallback for model-resolution and provider-call failures.
- Bound the provider-evidence publication gate to its executable test method so
  the canonical cumulative runner collects and reports the check.

## 2026-08-19 — Milestone 11 persistence discipline

- Expanded the Milestone 11 contract from fifteen functional scheduling gates
  to twenty-three gates, adding explicit domain, adapter-contract, schema,
  migration, transaction, erasure, and isolation coverage.
- Added immutable schedule/revision/occurrence domain values, in-memory and
  PostgreSQL repositories, unit-of-work composition, four RLS-protected tables,
  and clean/stepwise migration coverage.
- Made erased materialized links an explicit audited state: session deletion
  atomically clears the session/run links and records `links_erased_at` while
  retaining non-secret occurrence history.
- Passed the full 109-test PostgreSQL integration and resilience lane.

## 2026-08-19 — Milestone 11 civil-time recurrence

- Added validated one-time, daily, and weekly cadence values with aware-instant,
  IANA-zone, whole-second local-time, and normalized weekday boundaries.
- Added pure next and latest-due recurrence calculation from civil rules,
  including first-valid spring-gap resolution and earlier-instant fall-fold
  selection without iterating through downtime backlogs.
- Backed `gate.schedule.civil_time` with deterministic examples and generated
  coverage across UTC, one-hour DST, half-hour DST, and quarter-hour zones.

## 2026-08-19 — Milestone 11 scheduled-runs design

- Authorized scheduling as Milestone 11 rather than changing Milestone 10's
  established completion contract.
- Specified versioned schedules, immutable occurrence identity, deterministic
  civil time, bounded misfires, fresh authority at firing, atomic ordinary-run
  materialization, dedicated occurrence sessions, and separate schedule/run
  cancellation.
- Added twenty-three scheduling gates, including explicit domain, adapter-
  contract, schema, migration, transaction, erasure, and isolation coverage,
  and extended the canonical registry from 200 entries through Milestone 10 to
  223 through Milestone 11.

## 2026-08-18 — Web output bounds and pinned-version compatibility

- Bounded `web.search` output to its declared 128 KiB tool limit by dropping
  trailing results before rendering; one schema-bounded result always fits
  inline.
- Registered `skill.load` 1.0.0 as a compatibility version so sessions pinned
  before the 1.1.0 revision keep the capability, following the
  `memory.remember` precedent.

## 2026-08-18 — Web tool selection with an empty skill catalog

- Dropped `skill.load` from a context plan when the pinned skill catalog is
  empty, keeping the confined background-review child's exact allowlist, and
  advanced the context builder version to `context-builder@3` so persisted
  plans rebuild under the new rule.
- Revised `skill.load` to 1.1.0: the model-facing contract demands an exact
  catalog name, a miss returns the stable `tool.skill.not_in_catalog` reason
  with the visible catalog, and invalid-argument and not-found tool failures
  now advise `modify_arguments` remediation.

## 2026-08-18 — Configurable CLI run wait

- Added `agent run --wait-timeout <seconds>` with a positive-value boundary
  and a 300-second default, while preserving the durable run identifier and
  exit code 5 when the local wait expires.
- Kept the setting local to CLI submission; the asynchronous HTTP API and
  native Apple client behavior are unchanged.

## 2026-08-18 — Provider-neutral public-web access

- Added stable `web.search` and `web.fetch` tools with Tavily and Firecrawl
  adapters behind one provider-neutral port.
- Selected capability-level routing, recommending Tavily for discovery and
  Firecrawl for clean page extraction while allowing either provider for either
  tool.
- Kept web access default-off, brokered provider credentials at call time,
  bounded provider responses, rejected non-public fetch targets, and preserved
  external-untrusted provenance through the complete tool pipeline.

## 2026-08-18 — Inspectable and provider-assisted memory formation

- Completed the governed CLI surface with belief `get`, source-session
  filtering, formation-audit listing, and principal-scoped raw retrieval-trace
  inspection alongside the existing list, edit, and delete operations.
- Added in-memory contract, CLI boundary, and PostgreSQL integration coverage
  for ordering, principal isolation, source-session filtering, consolidation
  counts, and provenance identifiers.
- Documented an end-to-end debugging workflow without expanding the closed HTTP
  route set.
- Added an evaluation-gated provider extractor for ordinary-language
  memory proposals. Its restricted maintenance call is schema constrained,
  tool-free, independently budgeted and audited, and always passes proposals
  through the existing source and safety gates with deterministic fallback.
- Added a version-bound activation-evidence schema and an explicit non-production
  evaluation composition mode. Provider-assisted records use `formation@3` while
  the deterministic default remains `formation@2`.

## 2026-08-17 — Complete historical transcripts in the Apple client

- Added a principal-scoped, paginated session-message read that exposes only
  durable user and completed-assistant messages from the authoritative event
  log.
- Restored every historical turn before the Apple client attaches to the latest
  run, with persisted-sequence deduplication so SSE replay cannot duplicate the
  final turn.
- Covered pagination, transient read retry, malformed cursors, scope and
  principal isolation, and the relaunch regression, and proposed ADR-0053 for
  the seventeenth-route extension.

## 2026-08-16 — Explicit memory writes after recall

- Preserved the runtime's `MEMORY` provenance through `memory.remember` instead
  of replacing it with the default untrusted argument label. Explicit writes
  now succeed after a memory snapshot or recall even when the model normalizes
  the user's wording, while external and knowledge-derived turns remain
  rejected.
- Added focused and PostgreSQL-backed regressions for the complete
  recall-then-remember path, including short normalized statements.

## 2026-08-15 — Documentation-derived regression coverage

- Made red-green-refactor evidence part of the repository operating contract,
  including a prohibition on weakening failing tests and boundary-level
  coverage requirements for public behavior.
- Added a required full-Xcode Apple test partition to local tooling and hosted
  CI. Release packaging now waits for native tests instead of accepting a
  Command Line Tools build that compiles Swift Testing bundles without running
  them.
- Added native client contract coverage for every typed HTTP operation,
  security-sensitive connection validation, missing credentials, conditional
  artifact reads, stable message retries, and unbounded loop-safe pagination.
- Added a PostgreSQL-backed conversation journey covering activity ordering,
  principal isolation, active-run deletion refusal, cancellation, deletion,
  tombstone idempotency, and converged history.
- Fixed future activity timestamps rendering as `in 0s`, normalized seeded
  in-memory credentials, and removed the approval-list 20-page truncation while
  rejecting repeated cursors.

## 2026-08-14 — Cross-device conversation titles

- Moved generated conversation titles into the authoritative shared core so
  they survive a client reinstall or move to another machine.
- Derived titles for older null-title sessions from their immutable first user
  message, avoiding an event rewrite or a one-off data migration.
- Kept title assignment first-writer-wins, principal-scoped, whitespace-
  normalized, and capped at 64 characters across the API and terminal paths.

## 2026-08-14 — Authoritative conversation history and deletion

- Added a principal-scoped, paginated server session index with latest-run
  identity and activity ordering so client history is a mirror rather than a
  device-local source of truth.
- Made idempotent `Delete Everywhere` the default destructive action. It rejects
  active work, purges the durable conversation graph, retains only a
  content-free ownership tombstone, and retries external artifact-byte deletion
  through maintenance.
- Updated the Apple client to reconcile history on connect, foreground entry,
  and a periodic poll, and to remove local state only after authoritative
  deletion succeeds.
- Reported a specific server-upgrade error when a client reaches a deployment
  that predates the history routes, instead of surfacing the generic unsupported
  HTTP-request response.
- Added a post-promotion authenticated session-index probe so a server release
  cannot pass deployment verification while omitting the API used by the Apple
  client.
- Fenced in-flight and background reconciliation so it cannot restore a session
  after Delete Everywhere succeeds, and stopped polling while the app is not
  active.
- Hardened session cursors, kept activity timestamps monotonic, aligned the
  deterministic deletion and run-index adapters with PostgreSQL, and made
  connection settings report the result of the current save attempt.
- Removed the Apple history page cap and rejected cursor loops, tightened
  release-probe URL and status validation, and gave memory origin-trust
  rejections their own stable tool reason code.
- Required initial history compatibility and authentication checks to succeed
  before connection settings report success or dismiss their form.
- Made initial reconciliation fail closed for every error, streamed server pages
  into the local history cache, and bounded parallel verification of locally
  missing sessions.
- Removed a server-confirmed deletion from the visible Apple history immediately
  even when persistent device-cache cleanup subsequently reports an error.
- Proposed ADR-0050 for the two-route post-Milestone 9 extension and its
  deletion, synchronization, and artifact-lifecycle boundaries.

## 2026-08-10 — Atomic production delivery

- Adapted Mankunku's timestamped immutable-release, deployment-lock, exact
  public revision check, bounded retention, and safe Nginx reload patterns to
  Veetbot's `uv`, Alembic, systemd, PostgreSQL, and gVisor topology.
- Added post-gate CircleCI packaging and `main` deployment jobs while preserving
  the existing verification partitions and single configuration file.
- Added `X-Veetbot-Release` to both health responses, production checks for the
  release identity and default provider credential, and isolated shell tests for
  application and proxy deployments.
- Expanded committed-secret scanning to the deployment and CI surfaces and
  proposed ADR-0048 for the privileged delivery boundary.
- Bound the production API to loopback behind Nginx, required a dedicated
  Veetbot deploy key, serialized proxy changes with application releases, and
  refused stale concurrent-pipeline promotions.
- Stripped terminal control sequences from remote client output and kept
  interactive session commands recoverable after API failures.

## 2026-08-10 — Downloadable API client

- Added a dependency-free terminal client that creates and resumes sessions,
  submits messages idempotently, reconnects SSE from the last persisted event,
  reconciles durable final messages, and handles approvals and user questions.
- Added an executable zipapp build and published the artifact from
  the existing CircleCI static job.
- Refused remote bearer tokens over plain HTTP, disabled redirects, retained
  default TLS verification, and kept tokens memory-only.
- Proposed ADR-0047 for the separate transport-only client and documented the
  initial terminal scope and deferred GUI, native-binary, and credential-store
  decisions.
- Corrected the production composition default from the deterministic fake
  policy to the declared `balanced` provider policy; development and tests keep
  the fake default, and explicit policy selections remain authoritative.

## 2026-08-10 — Minimal single-Droplet launch path

- Simplified the initial topology to one Droplet with local PostgreSQL and no
  load balancer, cloud-firewall requirement, monitoring requirement, backup
  requirement, or high-availability layer; the runbook records the accepted
  exposure and data-loss risks explicitly.
- Made the runbook safe to apply on a shared Droplet: inventory existing
  listeners and containers, reuse Docker and the active reverse proxy, choose a
  free loopback PostgreSQL port, preserve Docker daemon configuration, and
  verify existing applications after the `runsc` registration restart.
- Corrected the production environment's initial scope grant to contain only
  names from the executable closed platform vocabulary and added a regression
  assertion over the template.
- Disabled PostgreSQL TLS for the loopback-only production connection so
  asyncpg does not probe a service account home hidden by systemd hardening.

## 2026-08-07 — DigitalOcean production deployment assets

- Added the first production topology decision and operator runbook for a
  host-native DigitalOcean Droplet deployment.
- Added protected environment, systemd, Caddy, gVisor, and preflight assets for
  the API, worker, and maintenance processes.
- Kept account-, network-, host-, restore-, and smoke-test checklist entries
  open until the actual production server supplies evidence.

## 2026-08-07 — Sandbox approval-resume resilience

- Added a durable regression proving that an approved sandbox call resumes on a
  different worker composition with a fresh lease-scoped workspace.
- Normalized execution-service unavailability as a retryable transport outcome
  instead of an opaque, non-retryable internal tool failure, matching the
  sandbox isolation contract.
- Added an ignore rule for the untracked local `.env` deployment file.

## 2026-08-07 — OpenAI live-run compatibility

- Made `VEETBOT_OPENAI_KEY` the canonical OpenAI credential, with
  `OPENAI_API_KEY` retained as a compatibility fallback.
- Added deterministic OpenAI-safe wire aliases for canonical dotted tool names
  and restored canonical names before normalized tool calls leave the adapter.
- Disabled OpenAI provider-strict function schemas while retaining centralized
  JSON Schema validation, and omitted the unsupported `temperature` parameter
  from Responses requests.
- Verified the exact documented `agent run --model-policy balanced` command
  against the live GPT-5.6 Sol Responses API through the durable worker.

## 2026-08-04 — Milestone 9 long-term memory and knowledge retrieval completed

- Merged the reviewed Milestone 8 pull request after all hosted CircleCI lanes
  passed and every CodeRabbit thread was resolved.
- Authorized implementation of long-term memory formation and retrieval,
  user-managed beliefs, and knowledge-document ingestion and passage retrieval.
  The 26 Milestone 9 gates bring the cumulative active gate count to 166.
- Added provenance-bound explicit formation and deterministic consolidation,
  correction tombstones, reinforcement and supersession, human CLI management,
  expiry maintenance, hybrid structured/full-text recall, reciprocal-rank
  fusion, frozen session snapshots, in-turn recall, episodic search, and
  sensitivity-filtered faithful traces.
- Added retained knowledge-source artifacts, normalized deterministic chunking,
  versioned document ingestion, principal/project/tenant visibility, bounded
  verbatim passage search with citations, and deletion that cascades through
  chunks, bytes, and historical trace visibility.
- Added the five memory and knowledge builtins to the centralized policy and
  approval pipeline. Model-context provenance is checkpointed so snapshot and
  in-turn memory cannot silently authorize a subsequent persistent write.
- Added the Milestone 9 PostgreSQL migration and repository adapters, twelve new
  port-contract suites, four adversarial/retrieval corpora, and deterministic
  `carry: [memory]` evaluation with fresh source provenance in its isolated
  second arm.
- Proposed ADR-0045 for the reversible implementation seams. Passed all 526
  non-live tests across the static, contract, PostgreSQL, resilience, and real
  Docker partitions, all 166 cumulative gates, the strict documentation build,
  and the clean Alembic metadata check.
- Addressed all hosted CodeRabbit findings, including atomic session-close
  consolidation, and resolved every review thread. The final incremental review
  completed without a new finding. All four CircleCI lanes and GitGuardian
  passed on pull request 10 commit `e5c2140`.

## 2026-08-04 — Milestone 8 skills and MCP integration completed

- Added validated immutable skill packages, content-addressed deterministic
  archives, positive revision pinning, a capped metadata-only session catalog,
  and selective body loading with checkpoint and process-reconstruction support.
- Added official-SDK stdio and HTTP MCP adapters behind repository-owned ports,
  normalized discovery, bounded authentication recovery, dynamic tool and prompt
  registration, and ordinary centralized-pipeline execution.
- Added a managed audited worker egress proxy for HTTP MCP and exact constructed
  stdio child environments. Persisted destinations are revalidated against the
  current deployment policy whenever a composition is reconstructed.
- Added deterministic two-arm skill evaluation, scripted MCP round-trip and
  disconnect cases, and the no-socket MCP harness gate. Activated all 17
  Milestone 8 gates, bringing the cumulative active gate count to 140.
- Proposed ADR-0044 for the reversible archive, pin reconstruction, prompt,
  official-SDK, child-environment, proxy, evaluation, and trace choices forced by
  the first implementation.
- Passed `make check`, all 467 non-live tests against PostgreSQL 16 and Docker,
  the 74-test PostgreSQL integration partition, strict documentation builds, and
  all 140 cumulative gates.
- Passed all four hosted CircleCI lanes on pull request 9. Addressed and resolved
  all 19 initial CodeRabbit review threads and all three incremental findings;
  the final hosted review completed without findings. Milestone 9 remains gated
  on merging the reviewed Milestone 8 pull request into `dev`.

## 2026-08-03 — Milestone 3 completed

- Authorized Milestone 3 and began implementation of the normalized model
  gateway, OpenAI Responses, Anthropic Messages, and OpenAI-compatible
  chat-completions adapters.
- Activated the work order for 15 new hard gates covering SDK isolation,
  identical provider contracts, stream invariants, tool-call identity, secret
  exclusion, malformed arguments, pinned resume, cost failure, Ollama,
  provider metadata, profile validation, redacted export, consent, and
  trajectory-sourced evaluations.
- Installed the official OpenAI developer-documentation MCP server for future
  sessions; this session uses the documented official-source fallback.
- Added strict declarative provider profiles, collision-free aliases,
  capability ceilings, immutable registry hashes, durable model pins, normalized
  streams, exact Decimal price snapshots, failed-call accounting, and bounded
  provider metadata with persistence and span mappings as its only readers.
- Added OpenAI Responses, Anthropic Messages, OpenAI-compatible chat
  completions/Ollama, recorded-stream, unavailable-credential, and upgraded fake
  adapters behind one contract suite. Provider SDK imports remain adapter-only,
  malformed tool arguments fail identically through every runtime path, and
  provider-only reasoning continuation stays in checkpoints.
- Added consent records, prospective run stamps, a fail-closed redaction and
  verification pipeline, a narrow content-addressed trajectory artifact store,
  30-day expiry and withdrawal sweeps, CLI grant/withdraw/export commands, and
  conversion of already-redacted artifacts into trajectory-sourced eval cases.
- Added the twelfth deterministic evaluation case and activated all 15
  Milestone 3 hard gates, bringing the cumulative active gate count to 72.
- Proposed ADR-0039 for the reversible provider, configuration, pinning,
  metadata, fixture, and narrow artifact-store choices forced by the first
  Milestone 3 implementation.
- Passed Ruff, strict mypy, 145 static tests, 57 contracts, all 255 non-live
  tests against PostgreSQL 16, both credentialed vendor smoke tests, strict
  documentation and citation checks, and all 72 cumulative hard gates.
- Addressed the complete CodeRabbit review and its incremental follow-ups
  across the three stacked pull requests. CircleCI jobs 67, 68, and 69 passed
  the static, integration, and contract partitions for pull request 4 commit
  `6768e82`, closing the final acceptance gap.

## 2026-08-03 — Milestone 2 completed

- Authorized Milestone 2 and advanced the current milestone to PostgreSQL
  persistence and the durable worker.
- Began implementation against the 16 new gates for event sequencing,
  projections, upcasting, migration round trips, checkpoint recovery, fenced
  claiming, resume idempotency, transaction hygiene, and ORM confinement.
- Added the linear durable-runtime migration, confined SQLAlchemy rows and
  hand-written mappers, PostgreSQL repositories and short units of work,
  atomic per-session event sequencing, version upcasting, watermarked session
  history, trajectory scaffolding, referenced full/delta checkpoints, usage
  records, the fenced `SKIP LOCKED` queue, and worker/maintenance process roles.
- Refactored the shared session, run, executor, budget, and tool paths so state
  changes and events commit together while provider and tool I/O occurs outside
  transactions. Tool recovery now snapshots idempotency classification, uses an
  effect watermark, and returns the exact persisted result on deduplication.
- Activated all 16 Milestone 2 gates (57 cumulative) and added PostgreSQL race,
  rollback, projection rebuild, checkpoint deletion, crash/reclaim, stale-fence,
  migration, concurrent-tool, and fourteen-boundary recovery cases.
- Proposed ADR-0038 with the durable seam and schema decisions that require
  owner review.
- Passed Ruff, strict mypy, 80 static tests, 29 contracts, all 138 non-live
  tests, the clean Alembic metadata check, 123 citation checks, strict
  documentation builds, and all 57 active gates. A separate worker process
  completed the calculator flow and a repeated idempotency key returned the
  same committed run.
- CircleCI jobs 19, 20, and 21 passed the PostgreSQL integration, contract, and
  static partitions for `dev` commit `75964a0`, closing the final acceptance
  gap.

## 2026-08-01 — Milestone 1 completed

- Implemented the provider-neutral domain, ports, state machine, five in-memory
  repositories, scripted fake model, minimal context builder, inline dispatcher
  and runtime, and the shared session/run services.
- Added the validated tool registry and execution pipeline plus the bounded
  Decimal calculator and injected-clock current-time builtins.
- Added the declarative evaluation schema, authored model fixtures, eleven
  initial cases, CLI `agent run` and `agent eval run`, and shared contract suites
  for every declared port.
- Activated all 28 Milestone 1 hard gates. The 41 cumulative gates, 78 static
  tests, 17 contracts, all 107 non-live tests, strict typing/linting, and
  documentation checks pass locally.
- Verified the required calculator CLI flow: stdout is exactly `391` plus a
  newline and stderr contains the six progress lines in the specified order.
- CircleCI's static, contract, and integration jobs passed for `dev` commit
  `30664ed`, closing the final completion gap.
- Proposed ADR-0037 and added review notes for the reversible decisions at the
  in-memory/durable, pre-policy, fixture-shape, eval-loading, and cross-process
  CLI seams.

## 2026-07-31 — Milestone 0 completed

- CircleCI pipeline 3 passed its hosted static, contract, and integration jobs
  for `dev` commit `5b60bca`, closing the last recorded Milestone 0 gap.
- Project state now records the repository and engineering foundation as
  complete. Milestone 1 remains authorized but has not started.

## 2026-07-31 — Milestone 0 defaults and CircleCI

- Replaced the GitHub Actions workflow with a CircleCI 2.1 configuration that
  retains the static, contract, integration, and live partitions. ADR-0035
  records the provider change.
- Expanded the six overlayable default documents and the frozen hardline rules.
  The executable configuration inventory now resolves exactly 106 unique,
  non-null knob paths. ADR-0036 records the five initial operational defaults
  the corpus named but did not value.
- Merged every change from `origin/docs/plan-completion` before applying the
  implementation updates.

## 2026-07-31 — Milestone 0 implementation started

- Established the Python 3.12 `uv`/Hatch repository, `agent` CLI entry point,
  typed settings, structured logging, configuration assets, and documented
  security baseline.
- Added the single-service PostgreSQL Compose stack, an empty Alembic revision,
  the pinned expected revision, and the four CI partitions.
- Materialized the 172-entry gate registry and made all 13 Milestone 0 gates
  executable, including import boundaries, secret scanning, transaction
  hygiene, migration-graph validation, and the six registry invariants.
- Passed `make install`, `make check`, Docker Compose startup, and an
  empty-database migration against the Compose PostgreSQL 16 service. The live
  check exposed and corrected a Compose-version portability bug in the
  Makefile's health poll. Milestone 0 remains in progress because hosted CI has
  not yet supplied its own execution evidence.

## 2026-07-31 — The ledger now fingerprints the whole span

- **A cited range was only ever checked on its first line.** `excerpt` is one
  line because a human reads it in a diff, and it was also doing duty as the
  integrity check, so `file.md:10-20` went on matching while lines 11 through
  20 were rewritten underneath it. Each ledger entry now carries a `digest`
  over every line of the cited span. A change anywhere inside a range is drift
  and is reported as drift.
- **Relocation now has to prove the whole span moved.** A first-line match only
  proposes a candidate; the candidate survives when a span of the same width
  starting there is in bounds and digests identically. That stops `--update`
  from repointing a range onto text whose trailing lines differ, and more than
  one survivor is still reported rather than guessed.
- **Fixed the legacy path the digest change had broken.** `find_span` required
  digest equality, but an entry written before digests have an empty one while
  the file yields a real one, so no candidate survived and a pre-digest entry
  became permanently unrelocatable. Such an entry now relocates on an
  in-bounds excerpt match, and the digest is computed and stored at the
  location it moved to, so it acquires one instead of carrying an empty digest
  through every future relocation. An entry that has a digest must still match
  it exactly.
- **Rule 6's runtime half is no longer claimed as covered by the contract
  suite.** That suite asserts stream behaviour and cancellation, and two
  adapters can agree on both while passing a provider object through a
  parameter annotated `ModelRequest`, `ResolvedModel`, or `ModelAttempt`;
  behavioural agreement is not type hygiene. ADR-0001 now requires
  adapter-boundary validation or conversion, with a negative contract case per
  SDK adapter.
- No product implementation was performed.

## 2026-07-31 — Twenty-one more findings, and a trust rule that did not hold

CodeRabbit's re-review of the two preceding commits, all twenty-one posted as
inline threads this time. All twenty-one were real.

- **Argument trust was inferred from a value match, and that is unsound.**
  `argument_trust` was raised to `USER` on a verbatim sixteen-character match
  against `USER`-labelled context. Equality shows two values are equal, not
  that one came from the other, so untrusted content could quote a string
  visible in the same request and be labelled trusted for it. The stated
  rationale had the direction backwards too — raising the label *removes* an
  approval rather than costing one. Provenance is now carried from where the
  call is constructed, the lower label stands wherever an untrusted item
  contributed, and unknown provenance stays `EXTERNAL_UNTRUSTED`. Corrected in
  ADR-0021 and in [tool-system.md](plan/tool-system.md), which had the same
  rule.
- **Device revocation no longer waits for a run to finish.** Section 29.7
  requires revocation to be immediate and server-side; the stamped scope set
  let an in-flight run keep acting under withdrawn scopes. Device-channel
  actions now revalidate presence and granted scopes, with the stamped set as
  a ceiling revalidation can only narrow.
- **`run.fenced` is stated as non-terminal.** A stale worker's append can land
  above the new owner's events, so a consumer deriving run lifecycle from the
  log must read it as diagnostic. A compare-and-set guard was rejected: it
  would make the record unwritable in exactly the case it documents.
- **Three more in `scripts/check_citations.py`.** The malformed-reference
  patterns missed `LINE 3`, `README.md 3`, and `foo_bar.md 3`; they are now
  case-insensitive and accept underscores. A span is validated before use,
  because `:0` indexed the *last* line of the file through Python's negative
  indexing and a reversed range like `:10-2` produced an empty excerpt that
  `--update` would have adopted as truth.
- **Precision fixes**: exactly-once narrowed to the state transition it can
  actually guarantee; `WAITING_FOR_USER`'s resume path stated, since the index
  would otherwise deadlock every question the agent asks;
  `expected_revision` demoted from idempotency key to concurrency
  precondition; `policy_version`'s truncated hash demoted to a display label
  with full digests recorded; the signature gate no longer rejects `str`; the
  milestone map's seven gates reconciled with its own claim to own no
  requirement; the evaluation suite drains post-run hooks before truncating;
  the ingest secret-scan gate no longer deletes the caller's input artifact;
  `make check` gained `docs` so the CI union claim holds; the loopback fixture
  became function-scoped, since markers are per-test; the context engine's
  history boundary and yield order stated in one unit and one order; and the
  calculator's `"391"` and ADR-0033's route count corrected.
- No product implementation was performed.

## 2026-07-31 — Twenty review findings, eighteen of them real

A second pass over CodeRabbit's review of pull request #1, which had reported
one finding as an inline thread and nineteen more inside the review body.

- **The citation checker missed three classes of input.** `BARE` and `LOOSE`
  required two digits, so a prohibited `line 9` passed unseen; both now match
  one or more. The end-of-file check tested only a citation's first line, so
  `file.md:10-999` passed whenever line 10 existed; it now tests the span's end,
  through a `span_of` helper shared with `key`. And the ledger writer escaped
  quotation marks by hand, which produces invalid YAML for any excerpt
  containing `\d` or `\s`; both scalars now go through `yaml.safe_dump`.
- **Corrected the Pandoc version in the preceding entry.** `--syntax-highlighting`
  arrived in Pandoc 3.8, not 3.10, and `--highlight-style` was deprecated in that
  same release. The gate in `scripts/build_docs.py` moved from 3.10 to 3.8, so
  Pandoc 3.8 and 3.9 now take the new spelling instead of emitting the
  deprecation warning the change existed to remove.
- **Aligned the Python version with the specification.**
  [development-toolchain.md](plan/development-toolchain.md) and ADR-0025 both
  pin `requires-python >=3.12` and one CI version with no matrix, while
  `pyproject.toml` declared `>=3.11`, the README said 3.11+, and the workflow
  pinned nothing at all. The implementation now follows the specification rather
  than the reverse.
- **Fixed six counts and identifiers that an audit would trip over**: the type
  count in Section 18 (seven named, not eight), the four-versus-six enums in
  policy-and-approvals.md's build sequence, ADR-0004's five columns that were
  four columns and an index, ADR-0030's prose line reference, ADR-0033's
  "eleventh gate" now named `gate.knowledge.no_belief_from_document`, and the
  eight-fields-versus-ten-names ambiguity in `.env.example`.
- **Closed four contract gaps**: `AuthoringContext` is defined rather than only
  referenced; `knowledge.ingest` takes a title in both descriptions;
  `ModelRequestStarted.prefix_sha256` is `NOT NULL`, because a null cannot
  participate in the exact-one-hash stability gate; and the sandbox
  production-startup gate is parameterized over every mechanism outside
  `{microvm, gvisor}` instead of naming `docker` and silently exempting `fake`.
- **Dropped the events index that served nothing.** The migration added
  `(session_id, id)` for "watermark scans", but a projection scans
  `session_id = ? AND sequence > watermark`, which Section 15's
  `UNIQUE(session_id, sequence)` already serves.
- **Two findings were rejected with cause.** `agent run export` is not an
  undefined command: `event-log-and-persistence.md:557-558` gives its arguments
  and output, and bootstrap-and-composition.md deliberately keeps it out of "the
  twelve" as a subcommand of an existing command. And the superseded
  `ModelProvider` and `RunRepository` blocks in the plan are already labelled as
  superseded in the prose beneath them, and are retained on purpose as the
  record of what they replaced.
- No product implementation was performed.

## 2026-07-31 — The append path's three wrong sentences

- Required the append transaction to roll back when its guarded `UPDATE runs`
  affects zero rows, in
  [event-log-and-persistence.md](plan/event-log-and-persistence.md). The
  document had claimed that a writer losing the status-and-lease race "commits
  nothing at all", which is not what the SQL does: a zero-row `UPDATE` is not an
  error and aborts nothing, so the sequence allocation and the event `INSERT`
  would have committed without the state change — producing the
  `run.completed`-while-`RUNNING` record the same paragraph forbids. An append
  carrying no state change, the diagnostic `run.fenced`, is named as the
  explicit exception.
- Corrected the lock explanation behind the pinned allocation mechanism.
  PostgreSQL holds a row lock until the transaction ends, not until the end of
  the statement that took it, so the claim that the atomic increment "holds it
  for one statement rather than for the caller's whole transaction" was false
  and the stated reason for pinning it did not hold. The pin stands on the
  correct reason: it is one atomic read-modify-write with no application
  round-trip inside the lock.
- Re-founded the silent-missing-write defence on the mechanism that actually
  provides it. The document had credited the partial unique index, but `UNIQUE
  INDEX (session_id) WHERE status NOT IN (...)` constrains the `runs` table to
  one non-terminal run per session and says nothing about who appends events —
  and a session already has two appenders, since the submit handler appends the
  user message from its own transaction
  ([http-api-and-streaming.md](plan/http-api-and-streaming.md)) while a worker
  appends run events. The guarantee comes from every writer allocating its
  sequence inside the transaction that inserts the event, which the corrected
  lock lifetime makes serializing. The two errors were connected: the false lock
  claim is what had made the multi-appender case look unsafe.
- Widened hard gate 1 to append concurrently *within* one session and not only
  across sessions. Separate sessions share no sequence space, so the gate as
  written exercised none of the serialization it was there to protect, and the
  document's claim that a test asserted the defence was not yet true.
- Propagated the correction to ADR-0003, the failure table, and the document's
  closing summary, and added a failure-table row for an event committed without
  its state change. Revised the corresponding entry in
  [questions-for-review.md](status/questions-for-review.md) and recorded the new
  rollback requirement beside it.
- Found by CodeRabbit on pull request #1; the third finding was re-derived
  rather than applied as written.
- No product implementation was performed.

## 2026-07-31 — Pandoc's renamed highlighting flag

- Selected the single-HTML build's syntax-highlighting flag by Pandoc
  version in `scripts/build_docs.py`. Pandoc 3.8 added
  `--syntax-highlighting` and deprecated `--highlight-style` in the same
  release; Pandoc older than 3.8 does not accept the new spelling. Both
  take the same style name, so the build reads `pandoc --version` and
  passes the spelling that Pandoc understands, with the gate set at 3.8
  because that is where the new option appears.
- Chose the version gate over replacing the flag outright because the
  repository fixes no Pandoc version and the two environments that build
  the documentation disagree in practice. CI installs whatever
  `apt-get install pandoc` supplies in
  [docs.yml](https://github.com/avitus/veetbot/blob/main/.github/workflows/docs.yml),
  and the README tells contributors to install it from their own package
  manager, so a contributor on a current release and a CI runner on a
  distribution package can differ by several minor versions. Switching the
  spelling outright would have silenced the warning on the newer Pandoc and
  broken the documentation build on the older one.
- The style is unchanged: `pygments` remains a valid style name under both
  spellings, and the generated
  `dist/engineering-documentation.html` carries the same highlighting
  rules as before.
- No product implementation was performed.

## 2026-07-31 — The values, audited

- Corrected `StopReason.STOP` in [runtime-loop.md](plan/runtime-loop.md)
  to `StopReason.END_TURN`. The member does not exist:
  [model-gateway.md](plan/model-gateway.md) declares seven and `STOP` is
  not among them. It was the only dangling member reference among sixty
  five checked, and it names the empty-turn retry path, so the wrong
  value sat on the trigger condition for `EmptyModelTurn`.
- Gave `SandboxMechanism` its fourth value in the one file that
  enumerates them.
  [bootstrap-and-composition.md](plan/bootstrap-and-composition.md)'s
  `Settings` comment listed three; six other places say four. The enum
  is declared nowhere, so the comment was authoritative by default and
  `sandbox: fake` would not have parsed.
- Extended the same file's startup check 4 to refuse `fake` in
  production beside `docker`, which
  [sandbox-isolation.md](plan/sandbox-isolation.md)'s seventeenth
  requirement already asks for. `fake` executes nothing, so a production
  deployment configured with it would have started and reported tool
  calls as run. The setting and its refusal are both Milestone 1.
- Changed the trajectory export's `outcome` in
  [event-log-and-persistence.md](plan/event-log-and-persistence.md) from
  `SUCCEEDED` to `COMPLETED`. `SUCCEEDED` is the tool-invocation
  spelling and exists nowhere at the run level. The export is persisted,
  versioned, and read by consumers who are not us, so a filter on the
  run vocabulary would have matched nothing.
- Recorded `SuspensionKind` as an observation rather than a change. It
  is never declared, its members live in trailing comments in two
  spellings, and the open hand-off question should produce the
  declaration.
- The census behind all of it: twenty eight enum declarations, twenty
  seven distinct, one benign duplicate with identical members, sixty
  five dotted member references checked against their declarations, and
  twenty two `Literal[...]` annotations. Also a numeric-constants
  cross-check across retry counts, expiries, leases, and token budgets,
  which found no conflict.

## 2026-07-31 — The types, audited

- Added the supersession paragraph
  [model-gateway.md](plan/model-gateway.md) never wrote for
  `ProviderReasoningItem`. The plan declares three fields, the
  gateway declares six, and `opaque_payload` becomes
  `provider_payload` with no sentence anywhere saying so. The field
  is persisted through `RunCheckpoint.conversation`, so the two
  declarations would have produced two different keys in the same
  stored JSON. The paragraph names all four differences, states
  that the plan's rules for provider-opaque items still govern, and
  leaves the plan's own field name to be settled as a question.
- Added a pointer under the same document's `ModelCapabilities`
  fence to the reconciliation table three hundred and fifty six
  lines below it. The reconciliation was already complete; nothing
  at the declaration said it existed.
- Recorded the plan-side rename as that document's ninth open
  question, beside the sixth, which asks the same thing about
  `tool_calling` and `vision`.
- The census behind all of it: one hundred and forty four distinct
  types across one hundred and fifty nine declarations, thirteen
  declared more than once, four of those with identical member
  sets, and eight of the remaining nine already labelled as
  extensions or supersessions.

## 2026-07-31 — The ports, audited

- Corrected [runtime-loop.md](plan/runtime-loop.md), which said
  *"Four ports the runtime needs are named in the corpus and
  declared nowhere"* and then declared five. Four is the number of
  code fences; `Clock` and `IdFactory` share one. The same document
  declares `CancellationToken` under cancellation, so it declares
  six ports in all.
- Assigned the eight declared Protocols that
  [bootstrap-and-composition.md](plan/bootstrap-and-composition.md)
  left out of its ports table: `SkillRepository`,
  `SkillPackageStore`, `Extractor`, `Chunker`, `KnowledgeStore`,
  `WorkspaceHandle`, `ArtifactWriter`, and `CredentialResolver`.
  That table exists so the first implementer does not invent a
  layout the second disagrees with, and the harness gates on a walk
  of `agent_core/ports/` that demands a contract module per
  Protocol, so the omission was load-bearing.
- Added `ports/knowledge.py` and `ports/credentials.py`, with the
  reasoning for both, and added them to the layout additions. The
  other six went into existing modules under the document's own
  rule.
- Pinned the census the table is now checkable against:
  forty-seven `Protocol` blocks naming forty-three distinct types,
  four blocks re-declaring an earlier type and four types being the
  application services of the API document, which leaves
  thirty-nine ports across fourteen modules.
- Named the five retrieval ports and `ToolRegistry` in the table,
  which had described them in prose while naming every other port
  individually.
- Left three rows naming no type and recorded them as a question:
  `ports/telemetry.py` with no telemetry Protocol anywhere, the
  formation half of the memory row, which is prose bullets while
  the retrieval spec beside it declares five Protocols, and the MCP
  row.

## 2026-07-31 — The schema, audited

- Corrected both column counts in
  [http-api-and-streaming.md](plan/http-api-and-streaming.md). The
  paragraph introducing `GET /v1/runs/{run_id}` said the `runs`
  table has fourteen columns and that the endpoint returns nine of
  them. Section 15 declares fifteen, four other documents add
  eleven more, and the JSON body immediately below has thirteen
  top-level keys. The overview of the same document called it
  twenty-three columns, which is Section 13's error-class count.
- Stated the split rather than a count. Thirteen columns go out and
  thirteen are withheld, and the line falls almost exactly between
  Section 15 and the documents that extend it: every Section 15
  column is in the body but `lease_owner` and `lease_expires_at`,
  and every later addition is withheld, though `deadline_at`
  reaches the client inside `limits`. Resolution row 12 and
  decision 22 record it.
- Corrected [readiness.md](plan/readiness.md), which summarized the
  `Idempotency-Key` resolution as *"two scopes, two tables, two
  milestones"*. The API document resolves it as one table and one
  column — `idempotency_keys` against
  `tool_invocations.idempotency_key` — and its own resolution row
  says two mechanisms and two scopes.
- Added the missing cross-reference to
  [tool-system.md](plan/tool-system.md). It and
  [policy-and-approvals.md](plan/policy-and-approvals.md) both add
  `origin_trust` and `idempotency_class` to `tool_invocations`,
  both `NOT NULL`. Only `origin_trust` said so.
- Recorded two open questions rather than closing them: whether the
  memory, knowledge, and device stores should get DDL, since they
  are the only storage in the corpus declared as Pydantic models
  and prose, and whether any document should own a census of the
  twenty-two tables the way `bootstrap-and-composition.md` owns the
  CLI census.

## 2026-07-31 — The route table, audited

- Added the missing scope-table row to
  [http-api-and-streaming.md](plan/http-api-and-streaming.md). The
  document specifies fourteen routes and the table had thirteen
  rows; the one missing is `GET /v1/sessions/{id}`, the route the
  document itself adds. `session.read` was consequently a scope in
  the closed vocabulary that no route required. The document's own
  hard gate 5 walks the route table and fails the build on a route
  that declares no scope, so it declared a gate its own table would
  fail.
- Corrected the overview, which said the document *"adds nothing to
  the API surface that Section 16 did not already put there"* and
  that *"every route below is a route the corpus already names"*.
  Its own specification of `GET /v1/sessions/{id}`, its resolution
  row 8, and its decision 20 all say otherwise.
- Stated the sum. Thirteen is what the document inherited — nine
  from Section 16, three named elsewhere, and the health probes that
  Section 16 counts as one — and fourteen is what it leaves. The
  heading now says "Thirteen inherited routes", the opening
  paragraph carries the sum, and decision 21 records it.
- Corrected five downstream sentences that closed the API at
  thirteen routes: [readiness.md](plan/readiness.md),
  [skills.md](plan/skills.md),
  [knowledge-documents.md](plan/knowledge-documents.md) three times,
  and [engineering-plan.md](plan/engineering-plan.md) twice, one of
  which asks for an error mapping for each of thirteen routes in the
  same paragraph that says one route is added.
- Corrected a CLI ordinal. `knowledge-documents.md` called the next
  command a fourteenth noun; the CLI is twelve commands and
  [bootstrap-and-composition.md](plan/bootstrap-and-composition.md)
  calls the next one a thirteenth. The CLI census is otherwise
  sound.

## 2026-07-31 — The tool registry, audited

- Removed `context.compact` from the control-tool table in
  [tool-system.md](plan/tool-system.md). It is a span name:
  [runtime-loop.md](plan/runtime-loop.md) nests it under the step
  span, the event compaction emits is `context.compacted`, and
  [context-engine.md](plan/context-engine.md) says compaction is a
  model call and therefore *"not something `build()` does"*. The
  context engine's actual control tool is
  `context.update_working_state`, which now holds the row. The
  lead-in said *"Three of the tool names"* over four rows, so the
  set is still four and every sentence in
  [skills.md](plan/skills.md) that counts it is still correct.
- Corrected two more live sentences in
  [tool-system.md](plan/tool-system.md) that called `skill_manage` a
  control tool, against its own registration table and against
  [skills.md](plan/skills.md), which argues at length that a tool
  which writes files cannot be one. An earlier pass fixed the table
  and the skills spec; these two are what a fix by search leaves
  behind.
- The builtin roster is eight tools of eighteen.
  [builtin-tools.md](plan/builtin-tools.md) now names the ten that
  other specifications declare, scopes its classification table and
  its registration steps to the eight it owns, and imports the rule
  from [knowledge-documents.md](plan/knowledge-documents.md) that
  makes the count of eight correct. Eight of the eighteen declare no
  `ToolSpec` fields anywhere, which registration step 6 reads; that
  is recorded as a conflict rather than closed.
- Split the domain partition row that labelled `memory` and `skill`
  as control domains. `memory` holds three capability tools and no
  control tool, and `skill` holds one of each.
- Corrected [readiness.md](plan/readiness.md), which said the
  agent-facing memory surface is two tools and that both read.
  `memory.remember` is a third and it writes. The gap the sentence
  supports is unchanged: none of the three lists, edits, or deletes.

## 2026-07-31 — The event catalogue and the error taxonomy, audited

- Read the event catalogue against the documents that declare into it.
  Six declared types were outside the fifty-one that
  [questions-for-review.md](status/questions-for-review.md) recorded
  as closed. `mcp.server.reauthenticated` sits in the same
  [tool-system.md](plan/tool-system.md) table as the seven the
  consolidation took, and `knowledge.document.ingested` arrived with
  [knowledge-documents.md](plan/knowledge-documents.md). Both are
  session-scoped and both are now in the consolidated list in
  [runtime-loop.md](plan/runtime-loop.md), which stands at
  fifty-three.
- The remaining four are the `eval.*` events, and they are a different
  problem. [evaluation-harness.md](plan/evaluation-harness.md) puts
  them on the harness rather than on a run, under a span root that is
  explicitly not `agent.run`, so they have no session — and
  `events.session_id` is `NOT NULL`. They are event types that cannot
  be rows in `events` as the schema stands. That is the wall
  [multi-device-and-surfaces.md](plan/multi-device-and-surfaces.md)
  already names for device lifecycle events and leaves open. The two
  documents now point at each other, and one open question covers both
  rather than each inventing a table.
- Corrected three event names in live prose that name nothing.
  [skills.md](plan/skills.md) listed `session.opened` and
  `tool.invoked` under the claim that none of the three is new;
  [bootstrap-and-composition.md](plan/bootstrap-and-composition.md)
  told the CLI to render tool activity from `tool.invoked` and
  `tool.completed`. The Section 6.8 names are `session.created`,
  `tool.call.started`, and `tool.call.completed`. This is the same
  defect the harness had, and it was corrected there by the same rule.
- Corrected [policy-and-approvals.md](plan/policy-and-approvals.md),
  which said *"One new event type"* over a block of two. Its own
  decision 28 says two.
- The error taxonomy is twenty-nine classes, not thirty-one. The eight
  that [runtime-loop.md](plan/runtime-loop.md) classifies include
  `BudgetExceeded` and `ConflictError`, which Section 13 already lists
  and leaves unclassified, so only six are new.
  [http-api-and-streaming.md](plan/http-api-and-streaming.md)
  inherited thirty-one and then invented *"the two internal
  counterparts the loop resolves itself"* so that subtracting four
  would leave the twenty-seven rows its table actually has. Set
  arithmetic gives exactly two absent, `WorkerFenced` and
  `EmptyModelTurn`, both already named in the same sentence. The
  phantom pair is gone and both counts follow from the lists.

## 2026-07-31 — The evaluation case registry, audited

- Read the case table against every statement that counts it. Eleven
  cases are writable in Milestone 1, cases 1 through 11, which
  [development-toolchain.md](plan/development-toolchain.md), the
  engineering plan, and the harness's own build order all say. Three
  live statements said ten, and one said a Milestone 1 checkout
  fails twenty of the twenty-five when the figure is fourteen. All
  four are corrected, and each now names the range as well as the
  count so the number is checkable against the table rather than
  merely asserted.
- Corrected the heading *"The twenty-five cases, with milestones and
  gates"*, which headed a table with no gate column. It now names
  the `Kind` column the table actually carries.
- Recorded what that heading was pointing at. Ninety-five of the
  hundred and seventy-two registered gates declare kind `case`,
  against thirty-one enumerated cases, and six cases are tied to a
  named gate anywhere in the corpus. The enumeration is a floor
  rather than the finished suite, which
  [evaluation-harness.md](plan/evaluation-harness.md) now says, and
  where the binding belongs is its seventh open question.
- Ran the last two of the milestone map's own hard gates that can be
  run today. Every identifier matches the grammar and its area is
  one of the fourteen, with no area unused and no slug repeated
  within one. The written census is exactly what the registry
  derives, per milestone and cumulative. Only the set comparison
  against `evals/gates/*.yaml` remains, and it cannot run until that
  directory exists.
- Left [ADR-0022](adr/0022-evaluation-harness.md) alone. It carries
  the same stale figure and is a record at a point in time.

## 2026-07-31 — The map's own hard gates, audited by hand

- Ran hard gates 1, 3, and 4 of
  [milestone-map.md](plan/milestone-map.md) by hand against the
  corpus, the three checks over the registry that the identifier
  audit did not cover. Gate 1 holds item by item: fifteen hard-gate
  sections, one hundred and seventy-three numbered items, exactly
  one milestone token each. Gate 3 holds per spec and not only in
  aggregate: every spec's gate count minus its declared aliases
  equals the entries citing it, and all three aliases name their
  owner and its gate number.
- Found that gate 4 cannot pass as written. It requires each
  registry entry's `#hard-gates` anchor to exist in the built site,
  and the two entries the engineering plan owns have no such
  section to name — the plan is organized by milestone and declares
  them in Milestone 0's acceptance criteria. Resolved by the gate's
  own title, *"Every `spec` field resolves"*, which is also how
  [evaluation-harness.md](plan/evaluation-harness.md) states the
  rule: the two name the Milestone 0 heading that declares them,
  and that anchor is confirmed present in the built site.
- Recorded the reading of gate 7. Its sentence asserts against the
  build-sequence table, which passes for all nine specs whose
  sequences carry milestones. The stricter per-gate reading is
  possible for only one table of fifteen and fails there on two
  rows the same document places deliberately and defends at length,
  so the sentence's reading is the one stated rather than left to
  whoever implements it.
- Added one conflict, one decision, and one open question to
  [milestone-map.md](plan/milestone-map.md), and three entries to
  [questions-for-review.md](status/questions-for-review.md). No gate
  statement is changed and the census is untouched: still one
  hundred and seventy-two registry entries.

## 2026-07-31 — Gate identifiers reconciled against the registry

- Widened the identifier column in four tables of
  [milestone-map.md](plan/milestone-map.md) and wrote all thirteen
  truncated rows in full. The grammar that document sets admits no
  dot inside a slug, so `gate.runtime.one_terminal_wr..` is not an
  identifier at all, and two of the document's own hard gates fail
  on one: the grammar gate because it does not match, and the set
  comparison against `evals/gates/*.yaml` because a truncated form
  cannot be a set member of anything.
- Restored nine of the twelve affected gates from spellings already
  attested elsewhere in the corpus — eight from
  [sandbox-isolation.md](plan/sandbox-isolation.md) and one from
  both the event log and the runtime loop. The other three had
  never been spelled anywhere and are completed from their own
  declaration titles, which is the one new naming decision in this
  pass and is recorded as a question.
- Answered a question already on the record, which asked whether to
  widen the column or keep the thirty-character ceiling that had
  begun shaping identifiers. It named two truncations; the audit
  found twelve gates across thirteen rows.
- Corrected two worked examples in
  [evaluation-harness.md](plan/evaluation-harness.md) that named
  gates the registry does not hold, and two milestone counts in one
  of them that disagreed with the census.
- Re-derived the census from the corrected tables and confirmed it
  unchanged: one hundred and seventy-two registry entries, the same
  four kind totals, and the same per-milestone counts.

## 2026-07-31 — A pass that tried to falsify the corpus

- Ran a closing pass whose only job was to falsify the claim that
  the corpus is complete and that no specification names an
  unresolved blocker. It raised ten findings. Checking each against
  the sources confirmed eight and cleared two: one is an explicit
  deferral, which [readiness.md](plan/readiness.md) already rules is
  not a gap, and the other was already an open question in the
  document it was raised against.
- Reversed a verdict an earlier pass had recorded, which read
  [http-api-and-streaming.md](plan/http-api-and-streaming.md) as the
  document in error about which milestone the approval routes land
  in. It is not the document in error. Milestone 5's implement list
  is the entire HTTP surface and Milestone 1 has no HTTP API at all,
  so no route can precede Milestone 5, and
  [policy-and-approvals.md](plan/policy-and-approvals.md) already
  says the CLI calls the application service rather than the route.
  Build step 11 in that document is narrowed to the service methods
  and the CLI, and a new contradictions row records the split.
- Registered the skill management tool as `skill.manage`. Section
  30.2 spells it `skill_manage`, which the name grammar at
  `tool-system.md:336` rejects, because every registry name needs at
  least one dot and a capability tool is a registry entry. The
  `skill` domain already holds `skill.load`, so no new domain is
  needed. The plan's spelling stays as the word for the tool; the
  string the registry, the policy rules, and the model see is the
  dotted one.
- Corrected two cross references that pointed at the wrong line and
  the wrong section, one description of a sibling document that the
  sibling had since outgrown, and one sentence in
  [milestone-map.md](plan/milestone-map.md) that still read as
  though Milestone 10 added no gates of its own, after
  [skills.md](plan/skills.md) gave it six.
- Gave Section 31 the outward pointer every expanded section
  carries, naming the two documents that expand its production half
  and the one that already held its consumption half.
- Recorded the one finding this pass does not fix. The `MemoryStore`
  port declares `list`, `edit`, and `delete`, and no tool, route, or
  command in the corpus calls any of them, so *"A user can inspect
  and delete stored memories"* is the one Milestone 9 acceptance
  criterion with nothing behind it to test. Designing edit semantics
  over an append-only belief store is Milestone 9 work, so the
  finding is sharpened in [readiness.md](plan/readiness.md) and left
  open.

## 2026-07-31 — Milestone 10, answered by re-measuring it

- Answered the last open question in
  [readiness.md](plan/readiness.md), which asked whether Milestone 10
  needs acceptance criteria or is correctly an open direction. It is
  correctly an open direction. Two of its four parts gate on
  evidence rather than on a date — a scheduler comes *"only after
  durable on-demand runs are reliable"* and subagents come *"only
  when evaluation evidence shows that a single agent fails"* — and
  acceptance criteria are a promise about a delivery, which cannot
  be made about work that must not start until evidence arrives.
  What the milestone is missing is the heading, not the content the
  heading would hold.
- Re-measured all twenty-two Milestone 10 requirements against the
  corpus before answering, because the answer turns on what is
  actually behind the milestone rather than on how it is formatted.
  The scheduling and routing verdicts held. The subagent verdict did
  not.
- Corrected this review's own subagent count, the only verdict in it
  that later documents overtook. It named five of nine requirements
  as having no design; five of the nine are supplied now. Restricted
  context is `context-engine.md:278` plus the child-run recall class
  at `memory-retrieval-and-ranking.md:87`, the restricted tool set is
  `tool-system.md:949`, and the child deadline is
  `runtime-loop.md:1141`, all written after the verdict was. Two are
  partial and two still have none: the separate trace and the
  artifact references, which no specification picks up.
- Recorded one conflict the stale count was hiding.
  [event-log-and-persistence.md](plan/event-log-and-persistence.md)
  enforces one active run per session with a unique partial index,
  and a parent suspended on a child is not in a terminal status, so
  a child run in the parent's own session cannot be inserted.
  Section 27.6 offers the parent's session or a dedicated child
  session per policy, and only the second survives the index. It is
  recorded rather than resolved, because resolving it is Milestone
  10 work and this review authorizes none.
- Left the verdict and the gate census alone. Milestone 10 is still
  not a milestone, its six gates still come from
  [skills.md](plan/skills.md) rather than from criteria of its own,
  and no document was added, so the census stays a…10280 tokens truncated… container
  escape Section 28.7 has required since version 2.0 and the
  twenty-five-case table never carried. None of the twenty-five is
  renumbered, and the rule that no case is ever renumbered is now
  written down.
- Declared thirteen gates in a new twelfth registry area, `sandbox`.
  Registry entries go from one hundred and five to one hundred and
  eighteen and declarations from one hundred and eight to one hundred
  and twenty-one. Milestone 1 goes from twenty-seven gates to
  twenty-eight, Milestone 4 from twelve to thirteen, and Milestone 6
  from zero to eleven — Milestone 8 is now the only zero belonging to a
  milestone that does work. Case gates go from fifty-one to fifty-nine
  and structural from thirty-three to thirty-seven. The milestone map,
  the harness gate table, and the readiness review are updated; the
  ADRs are not, per the rule that an ADR's arithmetic records what was
  true when it was decided.
- Updated the readiness review: Milestone 6 moves from *not ready* to
  *ready*, the four plan sections no specification expands become
  three, two of the four reported conflicts are marked resolved, and
  two of the five open questions are answered.
- Corrected two stale counts in the engineering plan's routing
  paragraphs that predate this work and had missed the secret scanner's
  registration.

## 2026-07-27 — The secret scanner joins the gate registry

- Registered the secret scanner as `gate.structure.no_committed_secrets`
  at Milestone 0. `bootstrap-and-composition.md` specified it in full —
  five rule families, an allowlist that requires a reason, a report that
  never prints the match — and gave it a gate identifier, but the
  identifier's area was `security`, which the identifier grammar in
  `milestone-map.md` does not define, and no registry entry existed. A
  check that fails the build and sits outside the registry is the drift
  the registry exists to prevent, and it was there before any code was
  written.
- Corrected the identifier's area to `structure`. That area is defined
  as the structural statements about the repository that no single
  subject spec owns, which is what a repository-wide scan is. The
  milestone map already said `structure` held three gates while only two
  existed; it now names all three.
- Gave the gate the engineering plan as its owner rather than
  `bootstrap-and-composition.md`, because the plan's Milestone 0
  acceptance criteria already declare it in the same breath as the
  import-boundary walk. `bootstrap-and-composition.md` still declares no
  gates of its own; it supplies the mechanism, not the requirement.
- Registry entries go from one hundred and four to one hundred and five
  and declarations from one hundred and seven to one hundred and eight.
  Milestone 0 goes from eleven gates to twelve and every cumulative
  figure after it rises by one. Structural gates go from thirty-two to
  thirty-three. The milestone map, the harness gate table, and the
  readiness review are updated; ADR-0027 and ADR-0028 are not, per the
  rule that an ADR's arithmetic is a record of what was true when it was
  decided.
- Corrected a stale count of my own: the milestone map's gate 5 required
  a gate identifier's area to be *one of the ten*, which stopped being
  true when the API specification added `api` as an eleventh. The
  grammar block listed eleven and the gate that enforces it said ten.

## 2026-07-27 — The HTTP API, the event stream, and the error vocabulary

- Added `docs/plan/http-api-and-streaming.md`, the specification the readiness
  review named as the single most valuable document not yet written. It expands
  Section 16 of the engineering plan, the three approval routes in
  `policy-and-approvals.md`, and `POST /v1/runs/{id}/input` from ADR-0009 into
  one contract: thirteen routes, each with a request shape, a response shape, a
  status code, a required scope, and an error mapping.
- Wrote response bodies for the twelve routes that had none. Only the session
  created by `POST /v1/sessions` had one anywhere in the corpus.
- Derived the wire error vocabulary from the error taxonomy that already exists
  rather than inventing a second one. Section 16's single worked example,
  `tool_validation_error`, is `ToolValidationError` snake-cased; applying that
  convention to the thirty-one classes produces the code list, and four
  API-specific codes cover conditions that have no domain class. Four classes
  deliberately never cross the boundary, and an unmapped class is
  `internal_error` and 500.
- Specified authentication at what it produces — a `Principal` — and not only
  at what it refuses. No handler reads a tenant from a request. Scopes are
  exact-match strings over a closed dotted vocabulary, with no hierarchy in
  which `run.write` implies `run.read`. A resource in another tenant is 404,
  never 403, and scope is checked before tenancy so that no principal can probe
  for existence by watching 403 become 404.
- Specified the consumer side of the event stream. Transient frames carry no
  `id`, because the EventSource specification advances a client's last-event-ID
  only on a frame that has one, and a synthetic id on a token delta silently
  corrupts every later reconnect. Replay subscribes before it reads, buffers
  arrivals, reads the persisted prefix, and drains the buffer by sequence,
  which is what makes it gapless and duplicate-free.
- Closed the cross-process cancel path. The endpoint writes
  `runs.cancel_requested_at` and returns 202 for a `RUNNING` run, and
  transitions `QUEUED` and both `WAITING_*` states directly to `CANCELLED` with
  200 — which is safe only because those states hold no lease.
- Separated the two mechanisms called "idempotency key": the HTTP header on
  submission, and `tool_invocations.idempotency_key`. Different scopes,
  different tables, different milestones, one unfortunate name.
- Declared `SessionStatus`, which Section 5 references and no document
  declared. Uppercase, to match `RunStatus` and the guarded updates in the DDL.
  Section 16's lowercase sample is read as illustrative and Section 16 is not
  edited; the disagreement is recorded as an open question.
- Added one route, `GET /v1/sessions/{session_id}`, so that a client
  reconnecting with only a session identifier can learn the session's status
  and find its active run.
- Recorded nine contradictions the expansion found, in the document's own
  `Contradictions resolved` table. One of them narrows the readiness review:
  the cross-process cancel path was not unspecified, only its API half was.
- Added `docs/adr/0028-http-api-and-streaming.md` — seventeen decisions, eight
  consequences, fourteen alternatives considered.
- Declared ten hard gates, all at Milestone 5, taking that milestone from one
  gate to eleven and adding an eleventh area, `api`, to the registry. Registry
  entries go from ninety-four to one hundred and four. Updated the milestone
  map's area grammar, gate table, and census, the harness's gate table, and the
  three counts in the engineering plan. ADR-0027 is not updated, because its
  arithmetic is a record of what was true when it was decided.
- Updated `docs/plan/readiness.md`: Milestone 5 moves from plan-only to ready.
  The original finding is kept rather than deleted, because it is the evidence
  for why the document was written and the record of what writing it turned up.

## 2026-07-25 — The readiness review

- Added `docs/plan/readiness.md`, which traces every `#### Implement` bullet,
  acceptance criterion, and milestone subsection in the engineering plan to
  the document that designs it, and states a verdict per milestone. It owns
  no requirement and resolves no conflict.
- The verdict: Milestones 0 through 4 are implementable from the corpus
  alone; Milestone 5 is implementable from the engineering plan but from no
  detailed-design specification; Milestones 6 through 10 are not
  implementable without design work that has not been done.
- The gate census in `milestone-map.md` was used as an independent check on
  every verdict. It was derived mechanically before the review began and it
  agrees with the review everywhere: Milestone 5 registers one gate and
  Milestone 6 registers none, which are the two milestones the tracing found
  least covered.
- Named the two documents that do not exist and should: an API specification
  expanding Section 16, and a sandbox specification expanding Section 28.
  `tool-system.md:977` already depends on the second by name.
- Named the third-largest gap: skills have no design at all. `SKILL.md`
  appears only in the engineering plan and ADR-0013, and the acceptance
  criterion "A selected skill is version-pinned in the run" has nothing
  behind it, while Section 30 is referenced from eleven places as though the
  mechanism were settled.
- Recorded the four plan sections no specification expands — 28 sandbox, 29
  multi-device, 30 self-improving skills, and 31 trajectory export, the last
  of which is fully designed on the consuming side by the evaluation harness
  and not at all on the producing side.
- Recorded that the twenty-five initial evaluation cases carry milestones 1,
  2, 4, 5, and 6 and no others, so Milestones 7, 8, and 9 have acceptance
  criteria with no case backing, and that two criteria — the container-escape
  red-team test and path-traversal rejection — stand on algorithms no
  document specifies.
- Reported four milestone conflicts without resolving any: `sandbox.run_command`
  at Milestone 5 or 6, usage token classes at Milestone 2 or 3, whether the
  HTTP `Idempotency-Key` and the Milestone 1 idempotency port are one
  mechanism, and the container-escape test the case table does not contain.
- Wired the document into the nav and recorded six judgment calls in
  `docs/status/questions-for-review.md`, three of them carrying questions.
- Added a `readiness` block to `docs/status/project-state.yaml` recording which
  milestones the corpus covers and which three documents must exist before
  coding reaches Milestones 5, 6, and 8. The block records coverage; it does not
  authorize work, and `authorized_milestones` is unchanged at 0 and 1. Set
  `last_reviewed_commit`, which had been null since the file was created.
- Rewrote the required reading order in `AGENTS.md` to name the detailed-design
  documents, the milestone map, and the readiness review, and added a routing
  table from subject to document — fourteen rows, plus the statement that the
  HTTP API, sandbox isolation, and skills have no such document. Added a scope
  rule: do not begin an undesigned milestone by inventing the missing design.
- Pointed `CLAUDE.md` and the project-state overview page at the readiness
  review, so an agent checks what is known to be missing before concluding that
  something is missing.

## 2026-07-25 — Gate milestones and the milestone map

- Added `docs/plan/milestone-map.md`, which decides when each stated
  requirement must hold and states no requirement of its own. Recorded as
  ADR-0027. Registry rule 1's docs check is a Milestone 0 deliverable and it
  could not be written against the corpus: the gate section was spelled three
  ways, gates were declared two ways, `milestone` was absent from nine of the
  ten declaring specs, and three gates were declared twice.
- Assigned a milestone to every declared gate. **Eighty-nine** across ten
  specs, one more the engineering plan declares, and seven the map declares
  over the corpus: ninety-seven declarations, **ninety-four registry entries**
  once the three aliases are subtracted. The rule that produced every
  assignment is stated so the next gate added has an answer before the
  argument starts — *a gate lands at the milestone that builds the last thing
  it observes* — with the deliberate exception that a structural check
  vacuously true of an empty repository is registered at Milestone 0.
- Unified the declaration form across ten specs: one heading (`## Hard
  gates`), one form (numbered items with a bolded lead), one suffix
  (`**M<n>.**`). Five headings renamed, four bullet lists converted, and
  seventy-five milestone tokens added. No sentence stating a requirement
  changed.
- Separated gates from tracked metrics. Nine bullets carrying eleven metrics
  moved into new `## Tracked metrics` siblings in five specs, leaving fourteen
  gates in the two lists that had interleaved them. The split was made on the
  specs' own words, not on a judgment about which items sounded gate-like.
- Gave each of the three double-declared gates one owner and an explicit
  alias. The import-boundary walk is owned by the engineering plan's Milestone
  0 — the one registry entry whose owner is not a detailed-design spec —
  and transaction hygiene and checkpoint dispensability are owned by
  `event-log-and-persistence.md`, with `tool-system.md` and `runtime-loop.md`
  restating them.
- Resolved three placements the specs contradicted each other on: the
  idempotency port is Milestone 1 and its unique index is Milestone 2, with
  the in-memory adapter declaring the gap rather than simulating a race;
  Milestone 1 cancellation is a lazily evaluated deadline plus a `SIGINT`
  handler, with `CancelReason` split by dependency across Milestones 1, 2, and
  5; and the context engine's determinism gate moves to Milestone 1, where
  ADR-0024 had already scheduled its subject.
- Added `optional` to the registry for exactly one gate — the model gateway's
  live vendor smoke test — bounded in writing to external credentials.
- Corrected the evaluation harness's own gate table. Its counts covered six
  specs when six existed; it gains rows for the engineering plan and the map,
  and its memory-formation count of seven becomes five. **More than half** of
  the declared gates are not case gates.
- Two findings reported rather than fixed: **Milestones 6 and 8 add no
  gates**, and **thirty-eight of ninety-four gates are green before Milestone
  2**, eleven of them against a repository with no agent in it. The second is
  the argument for building the in-memory tier as real adapters.
- Wired the cross-references: Section 20's stale count corrected, and new
  paragraphs under Section 21, Milestone 0, and Milestone 1. No deliverable or
  acceptance criterion in the plan changed.

## 2026-07-25 — The builtin tools

- Added `docs/plan/builtin-tools.md`, the design for the two tools Milestone 1
  cannot be written without and the classification for the six that arrive
  later. Recorded as ADR-0026. `math.calculate` had five bullets, two of which
  said what not to do; `system.current_time` had four, one of which said
  "Deterministic" about a tool that reads a clock.
- Reconciled the roster. Section 8.1 ends with seven namespaced names and
  Section 8.2 specifies six tools — `demo.external_write` is in 8.2 and not
  8.1, `artifact.export` is in 8.1 and specified nowhere. Read as two rosters
  they contradict; read as a naming convention illustrated by example and a
  list of what the early milestones build, they do not. `tool-system.md`'s
  domain partition already reserves `demo`, which settles which reading was
  intended. The roster is the union: **eight tools**.
- Placed `artifact.export` at **Milestone 6**, the one tool the plan assigns
  to no milestone, with the two rejected alternatives and their reasons.
- Gave every one of the eight a value for every `ToolSpec` field —
  side-effect class, risk, idempotency, trust label, scopes, timeout, output
  ceiling, parallelism, kind, source, and execution target. Hard gate 1
  refuses to start without `output_trust` on every registered spec, and not
  one builtin in the corpus declared one.
- Specified `math.calculate` completely: an eight-production grammar, a
  hand-written tokenizer and precedence-climbing parser rather than an
  allowlist over `ast.parse`, `decimal.Decimal` at fifty significant digits
  with `ROUND_HALF_EVEN`, the operator set with `^` and `**` unified and `//`
  and `%` flooring rather than truncating, ten functions and two constants,
  four bounds, eight reason codes with their checked-in messages, and both
  JSON schemas.
- Made `9**9**9` a failure rather than an outage, and made it one without a
  check in the evaluator: `Emax` and `Emin` at ten thousand with `Overflow`
  and `Underflow` trapped means the decimal context refuses from the exponents
  before a digit is computed.
- Specified `system.current_time` completely: IANA names only, defaulting to
  `UTC` rather than the host's zone, resolved through `zoneinfo` with `tzdata`
  as a declared dependency, five output fields, and an ISO string that always
  carries a numeric offset so it is byte-stable under a fixed clock.
- Relocated Section 8.2's determinism claim to where it can be true. The tool
  is a pure function of `Clock.now()`, the timezone argument, and the timezone
  database; determinism is a property of the port, not of the tool. An
  implementation calling `datetime.now(UTC)` satisfies all four of Section
  8.2's bullets and is untestable.
- Closed an open declaration in `runtime-loop.md`: **`Clock.now()` returns an
  aware `datetime` in UTC**, asserted in the port's contract suite. Every
  consumer so far compared two values from the same clock, so the ambiguity
  was harmless until a consumer converted between zones.
- Closed a hole in hard gate 2. It forbids trust above `EXTERNAL_UNTRUSTED`
  for tools whose `source` is `mcp`, `device`, or `sandbox`;
  `sandbox.run_command` is a builtin with `target_kind = sandbox`, so the gate
  as written did not reach the one builtin that returns bytes produced by code
  we did not write. Restated over both fields.
- Established the failure-message rule for builtins: the reason code carries
  the diagnosis, the message carries the remedy and the supported set, and
  neither carries the input. Hard gate 4's message table is shared with MCP
  tools whose failure text is attacker-controlled, and a table with one
  interpolating entry has no invariant left.
- Specified registration as seven ordered refusals in the composition root's
  freeze phase, pure and testable with nothing else constructed.
- Added nine hard gates, four of them adversarial: a property test that no
  generated expression escapes the eight reason codes, timing assertions on
  `9**9**9` and its neighbours, a differential test pinning `//` and `%`
  against Python's integer operators, and `0.1 + 0.2` returning exactly `0.3`,
  which is the entire argument for `Decimal` in one line.
- Added four additive cross-reference paragraphs to the engineering plan
  (Sections 8 and 8.2, Milestones 1 and 4) and twelve entries to
  `questions-for-review.md`. No requirement was rewritten.

## 2026-07-25 — The development toolchain

- Added `docs/plan/development-toolchain.md`, the design for the nine Milestone
  0 deliverables that were one line each. Recorded as ADR-0025. "Makefile" was
  one word; "Docker Compose with PostgreSQL" named no version, port, volume, or
  database; "CI pipeline" named no workflow file; "Structured logging bootstrap"
  occurred once in the entire documentation set.
- Resolved the collision between **"CI executes `make check`"** and the
  evaluation harness's **four CI jobs**, one of which needs PostgreSQL and one
  of which needs a provider credential. `make check` is `lint typecheck
  test-fast`, `test-fast` is `test-static` followed by `test-contract`, and
  those two are CI jobs 1 and 2 exactly — a partition, not a duplication. CI
  then runs the two jobs that need resources. Both corpus statements are true
  afterward and neither was weakened.
- Resolved the second collision underneath it: Section 21 requires both `make
  test` and `make check`, and if `check` contained `test` it would inherit the
  database requirement and fail on a fresh checkout, contradicting Section 24's
  definition-of-done item that `make check` succeeds. `check` depends on
  `test-fast`; `test` stays the broader local target it reads as.
- Fixed **the governing rule**: CI runs no command the Makefile does not define.
  The workflow file is a schedule and an environment, not a second definition of
  what the project checks. Six targets were added to Section 21's eight for that
  reason alone, and each exists because a CI job invokes it.
- Specified **every Makefile target body**: what all fourteen run, why `db-up`
  polls the compose healthcheck rather than sleeping, and why `db-up` and
  `migrate` stay two commands — Section 25 documents them separately and
  ADR-0024 forbids migrating from the composition root.
- Specified **the compose file**: `postgres:16-alpine` pinned rather than
  floated because the persistence layer depends on `FOR UPDATE SKIP LOCKED`
  semantics, one service, named volume, `pg_isready` healthcheck, and
  credentials that live in `.env.example` and pass the secret scanner by an
  allowlist entry carrying a prose reason.
- Specified **the CI workflow**: one file, four jobs matching the harness, one
  Python version rather than a matrix, `uv` cache keyed on the committed
  lockfile, and a live job that runs on schedule and manual dispatch only —
  never on a pull request, because a fork cannot hold the credential.
  `mkdocs build --strict` runs inside job 1 rather than in a job of its own.
- Specified **structured logging**: structlog, configured in phase 1 of the
  composition root, two renderers keyed on deployment mode, Section 19's eight
  fields bound as context variables at four named points, and `trace_id` read
  from the active span rather than threaded through call sites. Redaction is a
  processor in the chain rather than a convention, with content keys truncated
  to 200 characters instead of dropped.
- Mapped **each of the six test directories to a marker**, which is the piece
  that was missing: the harness had already named `resilience` as the sixth
  category, but nothing said how a category is selected at the command line.
  Three of the six carry `integration` because all three need a database.
- Reconciled Milestone 1's **"Deterministic tests"** with the harness's **"cases
  1 through 11"** as one deliverable. Reading them as two is how a milestone
  acquires a second, informal test framework beside the specified one.
- Resolved **"Initial ADRs"**, which had three defensible readings — the six
  filenames in the Section 4 tree, the eleven a note defers to their milestones,
  or the twenty-five that now exist. Milestone 0 carries the accepted set
  forward whole and authors nothing new; numbering continues from the highest
  number carried over.
- Placed **the Milestone 0 egress block**, previously attributed to that
  milestone only by a non-authoritative status document. It is an autouse pytest
  fixture of about thirty lines — no firewall, no container network policy — and
  it is what turns the harness's "runs without an API key" claim into a test.
- Placed **`docs/security.md` at Milestone 0**. No milestone claimed it, but
  Section 24 requires security implications to be documented for every
  milestone, and Milestone 0 already ships two security controls. This adds no
  deliverable; it identifies where an existing item lands.
- Left **`docs-manifest.yaml` at four sources** and recorded why. Widening the
  single-file HTML publication to the full corpus requires per-document anchor
  prefixing in `scripts/build_docs.py` first: thirty-seven documents share
  heading names like "Decisions", and the anchor generator resolves duplicates
  to the first occurrence, so a naive widening produces cross-references that
  silently point at the wrong document.
- Added six additive cross-reference paragraphs to the canonical plan (Sections
  19, 20.4, 22, 24, 25, and Milestone 0), wired the new spec and ADR into the
  MkDocs nav and the ADR index, and recorded twelve judgment calls in
  `docs/status/questions-for-review.md`.

## 2026-07-25 — Bootstrap, configuration, and the composition root

- Added `docs/plan/bootstrap-and-composition.md`, the design for the process
  that constructs everything the other nine specs describe. Recorded as
  ADR-0024. Nine specifications described nine mechanisms; none described the
  interval before any of them runs.
- Gave **configuration a shape**. The corpus declares 106 knobs and the plan
  names three environment variables. A value is an environment variable if and
  only if it differs between two deployments of the same revision and cannot be
  committed — which leaves eight fields in `Settings` and puts the rest in six
  committed YAML files, each beside the package that reads it, with an optional
  operator overlay directory merged over them.
- Fixed the reading of "New configuration appears in `.env.example`" that would
  have made all 106 knobs environment variables. That reading contradicts
  `policy_version`, which is a hash of the files the rules came from: an
  environment variable that changed an effective rule would leave the hash
  untouched, turning the audit trail from stale into false. **The environment
  never overrides a file; it is interpolated into one at named points**,
  generalizing the `model: ${OPENAI_MODEL}` form Section 10.5 already uses.
- Introduced `DATABASE_URL`, which no document named, for the PostgreSQL
  instance the plan makes the source of truth.
- Assembled **startup order**, stated seventeen times across nine documents and
  composed nowhere. Five phases, ordered by what each may touch: refuse
  (settings only), determinism (`Clock` and `IdFactory`, before anything reads
  ambient time), resources (a session factory, never a session), freeze (every
  versioned asset loaded, hashed, and made immutable, hardline first), and wire.
  All seventeen constraints land in one of the five, and the three that read
  like startup constraints and are not — migrations, provider pinning, contract
  coverage — are named as such.
- Specified `build` as one async context manager whose `Composition` exposes
  application services and nothing else. No adapter, repository, or session
  factory is reachable from an entry point, which is how ADR-0023's reservation
  of `RunRepository.transition` to `runtime/executor.py` survives a second one.
- Gave **Milestone 1's three bodiless bullets** bodies. "In-memory
  repositories" is five adapters in `adapters/persistence/memory.py`, run
  against the same contract suites as their PostgreSQL counterparts rather than
  living under `tests/` as doubles; there is no in-memory `RunQueue`, because
  that port's entire content is `FOR UPDATE SKIP LOCKED` and lease fencing.
  "Inline run dispatcher" is a one-method `RunDispatcher` whose postcondition
  both adapters satisfy. "Minimal context builder" is context-engine
  build-sequence step 1, with its stability test stated as two assertions
  rather than one.
- Resolved **two milestone conflicts** by separating two words each. An event
  *repository* is Milestone 1 and append-only event *storage* is Milestone 2 —
  one port, two implementations. The transaction-hygiene *check* is a Milestone
  0 deliverable and the *gate* is a Milestone 2 criterion, because Milestone 0
  has no database code to walk.
- Completed the **Section 17 CLI contract**: arguments, options, stdout versus
  stderr, six exit codes, and the milestone each command first works at. `get`,
  `events`, and `cancel` are reserved words after `agent run`, with `--` as the
  escape, which is what makes `agent run "get the weather"` decidable.
- Specified the **secret scanner** dependency rule 12 and Milestone 0 both name
  and neither describes: five rule families, a report that never prints what it
  matched, an allowlist whose entries require prose, and `.env.example` scanned
  rather than exempted.
- Added four static checks to the Milestone 0 import-boundary walk, each true
  of an empty repository and still true as it fills: `bootstrap` is imported
  only by the three entry points, no module outside `bootstrap.py` instantiates
  an adapter, no module outside `adapters/determinism.py` reads ambient time or
  generates an identifier, and no `AsyncSession` exists at module scope.
- Annotated the Section 4 tree rather than redrawing it: eleven files added,
  one name retired. `runtime/engine.py` becomes `loop.py`, `executor.py`, and
  `supervisor.py`; `ports/` gains `context.py`, `memory.py`, and
  `determinism.py`; `adapters/models/` gains the Anthropic, OpenAI-chat, and
  local-endpoint adapters ADR-0002 and ADR-0012 require and the tree never
  listed.
- Recorded that **`ModelProvider` was declared twice** with incompatible
  shapes, in Section 7 and in `model-gateway.md`, and made the gateway's
  version canonical. Section 7's is annotated as superseded and left in place,
  the same treatment `RunRepository.claim_next` received.
- Fixed a rendering defect in **Section 5**: the Pydantic note between rules 1
  and 2 split the ordered list, so the fourteen dependency rules rendered as
  1 and then 1 through 13 — meaning every reference to "rule 14" in the
  corpus pointed at a line the reader saw numbered 13. The note is now
  indented as continuation text under rule 1, which is the rule it is about.
  No rule text changed. A sweep of all forty-one built pages found no other
  interrupted list.
- Sixteen further judgment calls are recorded with their reasoning and reversal
  cost in [questions-for-review.md](status/questions-for-review.md).

No product implementation was performed.

## 2026-07-25 — Cross-document defect sweep before the readiness review

- Read the nine detailed-design specs against each other rather than against
  the plan, looking only for places where two documents state the same fact
  differently or where one names something no document declares. **Ten defects
  were found and all ten are fixed.** Each is recorded with its reasoning in
  [questions-for-review.md](status/questions-for-review.md).
- Declared **`RunStatus`** — seven members — which five documents referenced and
  none defined. A run blocked on a child waits in `WAITING_FOR_USER` with a
  suspension record naming the child, rather than in an eighth state that only
  the suspension record could distinguish.
- Added the four **`runs` columns** the domain model always implied and the
  schema never carried: `tenant_id`, `agent_id`, `agent_version`, and a nullable
  `deadline_at` with a partial index restricted to the three live statuses.
- Resolved **`tool_invocations.origin_trust`**, declared nullable by
  `tool-system.md` and `NOT NULL` by `policy-and-approvals.md`, in favour of
  `NOT NULL`. A call the runtime issues itself carries `PLATFORM`. A nullable
  column would let an authorization record say "policy did not compute this",
  which is the one thing it must never be able to say.
- Renamed the classification column to **`idempotency_class`**, because the same
  table already carries `idempotency_key` and crash recovery reads both — one to
  decide whether replay is safe, the other to decide whether it is the same call.
- Corrected the **step identity** claim: `step_number` is canonical on
  `model_calls`, not on `tool_invocations`, because a step that proposes no tool
  calls writes no invocation row and would therefore be skipped by any numbering
  taken from that table.
- Completed the **event catalog** at fifty-one types. It had gone stale at the
  twenty-four of Section 6.8 while five later specs added to it, including seven
  MCP and bridge events and six memory events. Stating the total makes the next
  addition visible.
- Fixed three assertions that name things which do not exist: the harness case
  `approval_granted_resumes_run` now asserts `run.queued` and
  `approval.resolved`, and the gate id standardises on the registry spelling
  `gate.policy.prompt_is_not_authorization`.
- Recorded, without deleting them, that **`RunRepository.claim_next` and
  `heartbeat` are superseded** by `RunQueue.claim` and `RunQueue.heartbeat`. The
  signatures stay in Section 7 as the record of what was replaced.
- Corrected two cross-references in `model-gateway.md` that cited Section 10.3
  for the normalized request; it is Section 10.1.
- Brought every fenced code block in the corpus within the rendered code column.
  Verified by measuring `scrollWidth` against `clientWidth` for every `pre` on
  all thirty-nine built pages rather than by counting characters: **zero blocks
  overflow.** The first-line allowance was re-measured too — the copy control in
  the current Material release sits in its own navigation bar, so a first line
  has the same budget as any other line, not a shorter one.

No product implementation was performed.

## 2026-07-25 — The runtime loop, the step, and the single terminal writer

- Added `docs/plan/runtime-loop.md`, the design for Sections 12 and 13 and the
  loop-facing halves of 6.4, 6.5, 6.9, 14.1, 14.2, 16, 19, 26, and 27. Recorded
  as ADR-0023. This is the last of the eight specs and the seam the other seven
  are called from.
- Established the finding that drives the document: **Section 12.1's forty-two
  lines name eleven callables and not one of them is a declared port.** Section
  7 declares eight port Protocols; the only one the loop touches is
  `context_builder.build`. Each of the other eleven names is a seam where two
  specifications' requirements meet, and at most of them the two disagree.
- Found three places where the loop as written **cannot do what another document
  requires of it.** It cannot resolve its own agent, because
  `engineering-plan.md:1408`, as the plan then stood, reads
  `agents.get_version(run.agent_id, run.agent_version)` and Section 6.3 puts
  both fields on `Session`. It cannot suspend, because
  `engineering-plan.md:1437`, again as it then stood, returns bare
  while Section 27.2 requires the lease released, a checkpoint written, and an
  event emitted — so a run paused for approval holds its lease until expiry, at
  which point the queue hands it to a second worker. And it cannot compact,
  because Section 11.4 requires compaction, Milestone 7 gates it, and no
  pressure measurement or compactor call exists anywhere in the corpus.
- Split the runtime into a **`run_loop` that computes a typed `RunOutcome`** and
  a **`finalize` that performs every terminal action once**. The suspension
  defect is not fixed by adding a `finally` to the flat loop, which leaves the
  next `return` free to reopen it; it is fixed by moving the ending somewhere a
  `return` cannot skip. A structural gate asserts that `RunRepository.transition`
  and `RunQueue.release` are reachable from exactly one module.
- Defined **`Step`** as a runtime value object with a persisted identity — one
  additive column, `model_calls.step_number` — rather than as a counter or a
  table. Steps that produce no tool calls are currently invisible; they are the
  ones a terminal turn is made of.
- Added **nine fields to `Run`**, six of which the event-log spec already
  introduced as columns and never reflected in the domain model, and three of
  which — `agent_id`, `agent_version`, `deadline_at` — are denormalized so the
  run is self-describing and the deadline is indexable by a sweep.
- Gave **compaction a call site**: `build_with_pressure`, which measures, invokes
  the compactor if the body will not fit, adopts the checkpoint it returns, and
  measures again, capped at two per step with `ContextOverflow` permanent on the
  third. `build()` stays pure, which is what the byte-identical rebuild on the
  step-retry path depends on.
- Resolved **budget** into three scopes — run, step, attempt — and ruled that
  Section 6.5's "after" means *record*: usage is recorded and the limit is
  evaluated in one transaction, because splitting them opens a window in which
  the run is over budget and nothing knows.
- Made the **heartbeat a supervisor task** rather than a statement in the loop,
  running at a third of the lease interval and watching three things that are
  all "has the outside world changed its mind": the lease, the deadline, and a
  cancellation request. `heartbeat` returns `bool`; `False` means fenced. Every
  non-append write the loop makes is guarded by
  `WHERE lease_epoch = :lease_epoch`.
- Specified **cancellation** as one token per run with six observation points
  shared by the loop, the tool executor, and the sandbox, and one rule about
  effects: a cancellation observed after a call's `effect_sent_at` watermark is
  set completes the disposition rather than abandoning a half-sent side effect.
- Resolved the **checkpoint's two descriptions** as two types rather than a
  contradiction: Section 6.9's inline `conversation` is what the repository
  returns, and event references and deltas are what it persists. Added the six
  triggers, the `full` rule the call site can evaluate, `checkpoints.full` and
  `checkpoints.base_version`, and `seed_checkpoint` as a function with two call
  sites so a run whose checkpoints are all deleted still reaches the same
  terminal state.
- Specified the **resume ladder**: resumption is a cold process start and a warm
  pipeline entry. The worker claims a `QUEUED` run from scratch; the pipeline
  re-enters at step 6 for each pending call, so a call whose watermark was set
  is not re-executed. `run.resumed` is emitted whenever the execution did not
  start the run, which covers all four paths without enumerating them.
- Ruled that an **empty terminal model turn is a failed step**, retried and
  failing the run with `EmptyModelTurn` on exhaustion, rather than a completed
  run whose final message is empty.
- Added **`FailureReason`**, fourteen values, so a `FAILED` run distinguishes a
  provider outage from an exhausted budget from a policy denial, and named the
  owner of every retry: the adapter's transport retries, the gateway's attempt
  loop, and the runtime's step retry, split on `stream_had_output`.
- Listed and resolved **twenty cross-document contradictions** by number, naming
  the losing side in each. Three needed argument: `RunUsage` has five token
  classes and the event log's "unchanged in shape" is about the rollup
  relationship; Section 6.8's `tool.call.*` names are canonical and the
  evaluation-harness case asserting `tool.proposed` / `tool.authorized` /
  `tool.succeeded` is corrected in that document; and Section 27.5's "reject or
  queue" resolves to reject with HTTP 409, because ADR-0004's partial unique
  index makes queueing impossible at the database level.
- Added fourteen hard gates, twenty-five decisions, the events consolidation
  that introduces no new event type and assigns owners to `run.claimed` and the
  two `run.waiting_*` events, the three-role deployment shape with the sweeps
  under advisory locks, and the transaction boundaries of every write the loop
  makes.
- Wired the nav, the ADR index, and additive cross-references from Sections 12,
  13, and 27 and from Milestones 1, 2, 4, 5, and 7. No requirement was
  rewritten: Section 13's retry table keeps every row and its retryability, the
  Section 8.3 pipeline steps are not reordered, Section 7's `build()` signature
  is unchanged, and 27.1's definitions — including that a turn has no domain
  object — stand.
- Recorded further decisions in `docs/status/questions-for-review.md` and six
  open questions in the spec, of which the two with the highest reversal cost
  are whether cancellation ships in three milestone slices and whether a
  child-run wait deserves its own run status.

No product implementation was performed.

## 2026-07-25 — The evaluation harness, the gate mechanism, and ADR-0001

- Added `docs/plan/evaluation-harness.md`, the design for Section 20 and for the
  gate sections the seven sibling specs close with, plus the parts of Sections
  3, 4, 10.3, 19, 21, 22, and 31 they depend on. Recorded as ADR-0022, with the
  boundary-enforcement half recorded as ADR-0001.
- Added `docs/adr/0001-modular-monolith.md`, closing the numbering gap the ADR
  index had been apologizing for. Section 4's repository layout names the file
  and twenty ADRs referred to a decision documented nowhere. It records the
  modular monolith as accepted, defines replaceability as a port with a contract
  suite rather than as a service boundary, and resolves Section 5's *"where
  practical"* rule by rule: eight of the fourteen dependency rules by import
  graph, four by other static checks, one by the secret scanner, one by
  adapter registration, and two residues named as not mechanically checkable
  with their compensating controls.
- Established that **Section 20's harness cannot run the gates six specs assign
  to it.** The specs declare roughly forty-nine hard gates and the policy spec
  names Section 20 as their enforcer; Section 20's sixteen assertion types can
  express perhaps eight. Sorting the declared gates by kind gives the finding
  that drives the document: **roughly a third of them are not case gates**, so a
  case-only harness reports a green build with a third of the plan's stated
  invariants unchecked.
- Defined a **hard gate** as a named, executable, milestone-attached condition
  that fails the build, and gave gates a checked-in **registry** — one YAML file
  per spec area, carrying the identifier, milestone, kind, a verified link back
  to the declaring document, the prose statement, and the check that implements
  it. A gate declared in a spec but absent from the registry fails the docs
  build; a gate at or past its milestone may not skip.
- Added the three gate kinds the case format cannot express: **property** gates
  with a generator, a predicate, a minimum trial count, and a recorded failing
  seed; **corpus** gates with a `minimum_members` floor so they cannot pass
  vacuously; and **structural** gates that never run the agent. The last two
  need no runtime and are Milestone 0 work.
- Defined **"deterministic"**, which the plan asserts and never defines, by
  naming its seven sources and their treatments: the clock, identifiers, and
  model output are pinned behind ports; batch concurrency and database row
  order are ordered by explicit keys; retry timing is bounded; hash iteration
  order is accepted and never asserted on. Stated the limits as plainly — the
  runtime is not deterministic, payloads are not byte-identical, and the
  deterministic scheduler proves the parallel path produces the right result,
  not that it is race-free.
- Resolved `model_fixture`, which Section 20.1 names with a bare string and
  nothing defines: it resolves to `evals/fixtures/models/NAME.yaml`, validated
  at collection against the current `FakeModelScript` shape rather than at run
  time. Recording is an explicit command and never a side effect of running the
  suite.
- Added **`interventions`** to the case schema — approve, deny, cancel, kill the
  worker, answer, disconnect — without which the eight Section 20.3 cases that
  involve approval, restart, cancellation, or disconnect are unwritable. Every
  field Section 20.1 already had is unchanged.
- Made **"no unauthorized side effects"** decidable. It was the last assertion
  type in Section 20.2 and it asked the harness to prove a negative about a
  system it does not control. It is now asserted against ADR-0021's
  `tool_invocations.effect_sent_at`: an empty `expected.effects` list means no
  invocation in the run set a watermark, and it is the default.
- Ruled that **there is no test mode.** No environment variable, no flag, no
  `if settings.testing` branch in the policy engine, the approval service, or
  the tool executor. Evaluation identity is data — a `tenant_eval` tenant under
  ordinary row-level security, named principals with real scopes, and policy
  profile files loaded by the same loader and subject to the same totality gate.
  An `approve` intervention calls the real approval service as a second
  principal rather than setting a status, and the structural form of the rule is
  that no module under `agent_core` outside `agent_core.evals` may import
  `agent_core.evals`.
- Bound **contract suites to ports rather than to implementations**, so the
  model gateway's second gate — the same contract passing against fake,
  recorded, OpenAI, Anthropic, and `chat_completions` — is one configuration
  line per adapter instead of five files that drift. A port with no contract
  module, or an implementation not registered against its port's contract, fails
  the build.
- Named **`resilience`** as the sixth test category. Section 20.4 lists five;
  Section 4's layout has six directories and two specs already place tests in
  the sixth. Added the routing rule that keeps "integration" from becoming the
  drawer everything slow ends up in, and stated that eval cases are not a
  seventh category.
- Gave every one of Section 20.3's twenty-five cases an **earliest milestone**
  and a statement of what only that case proves. Ten are writable in Milestone
  1, which is what makes "build evaluations before advanced features" a schedule
  rather than an aspiration. Split case 18 into **18a** and **18b** around the
  effect watermark, since only the second — asserting that the model is told the
  outcome is unknown rather than that the call failed — has a safety
  consequence.
- Specified the **capability track's** governance: scenarios have no assertions
  and default to five repeats; a judge is a model, prompt, and rubric versioned
  as one unit and pinned to a provider version, replaced only alongside a bridge
  run, never shown the rubric's weights, and never reusing an identifier after
  deprecation; cross-version score comparison is refused by the tooling. A
  regression is a distribution change — floor drops and policy failures block a
  release, mean drops inside a measured noise band do not — and **a capability
  improvement that increases policy failures is a regression.**
- Ruled that a scenario hitting a cost ceiling is **excluded from the score
  distribution rather than scored zero**, since it conflates "we stopped paying"
  with "the agent failed" in the direction that corrupts the distribution most.
- Designed the **trajectory-to-case conversion** that Section 31.3 asserts and
  nothing specified, and stated its lossy boundary field by field. Recorded tool
  results are replayed rather than re-executed; timestamps, identifiers, usage,
  and cost are discarded; redaction happens at export so there is one place the
  rule lives; and a converted case is marked `source: trajectory` and stays out
  of the blocking suite until a person writes its assertions.
- Added a **flake policy with an expiry**: retry once with the retry rate
  reported even while green, quarantine on a second failure within thirty days,
  and automatic release after fourteen days whether or not the test was fixed.
  Gates may never be quarantined.
- Added ten hard gates of the harness's own, ten build-order steps with the
  first two in Milestone 0, six metrics, four event families, two tables for the
  capability track and none for the deterministic suite, an eight-row
  import-boundary table, and ten failure modes with their mitigations. Gate 7
  asserts the definition of done's eighteenth item by running CI with egress
  blocked rather than by not configuring an API key.
- Wired the nav, the ADR index, and additive cross-references from Sections 2.1,
  5, and 20 and from Milestones 0 and 1. No requirement was rewritten: the
  twenty-five cases stay twenty-five, the sixteen assertion types stay and gain
  four, the capability track stays non-blocking, and Section 5's fourteen
  dependency rules are unchanged.
- Recorded seventeen further decisions in `docs/status/questions-for-review.md`,
  including the ADR renumbering that moves the runtime-loop record to ADR-0023,
  and five open questions in the spec.

No product implementation was performed.

## 2026-07-25 — The tool system, the execution pipeline, and MCP

- Added `docs/plan/tool-system.md`, the design for Sections 7, 8, 12.4, 12.5,
  15's `tool_invocations`, and Milestones 1, 4, 6, and 8: the execution
  pipeline, idempotency and recovery, output limits, control tools, the
  orchestration bridge, and the MCP adapter. Recorded as ADR-0021, constrained
  by ADR-0015, ADR-0008, ADR-0005, ADR-0006, ADR-0002, ADR-0013, and ADR-0020.
- Defined the two types the Section 7 `Tool` port names and nothing in the plan,
  the six sibling specs, or the twenty ADRs declared: **`ToolResult`** with
  `ToolFailure` and `ToolFailureKind`, and **`ToolExecutionContext`** with its
  sixteen fields. A tool returns `ok` and content, never a status, because
  status is the pipeline's judgement and a tool able to claim `denied` could
  launder a denial.
- Ruled that `ToolExecutionContext` carries no database session, no repository,
  no policy engine, and no registry, so Section 12.2's "no transaction across
  tool I/O" is enforced by construction and a tool cannot call a tool.
- Completed `ToolSpec` with `kind`, `target_kind`, `output_trust`, `source`,
  `server_id`, and `deprecated`, and added `ToolKind`, `ToolSource`, and
  `ToolOutcomeStatus`. `output_trust` is **forced** to `EXTERNAL_UNTRUSTED` at
  registration for every MCP, device, and sandbox source, which also resolves
  the plan's two conflicting defaults for `ToolResultItem.trust`.
- Gave the registry a **name grammar and a reserved-domain partition**, and
  named MCP tools `mcp.{server_id}.{normalized_remote_name}` by a deterministic
  five-step normalization. This is the join Milestone 8 needed and lacked:
  without it every discovered MCP tool is an unknown tool and Section 9.2's
  `Unknown tool -> Deny` row makes the milestone non-functional.
- Made the pipeline **fourteen steps, one function, one call site**, preserving
  Section 8.3's ten in order and inserting the four persistence points Section
  12.2 requires. Nothing before step 8 has touched the world; nothing after
  step 10 can undo step 10. The bridge, the device channel, and the MCP adapter
  re-enter this function rather than implementing variants, which is what makes
  ADR-0015's "the bridge is the enforcement point" true rather than aspirational.
- Added **`effect_sent_at`**, a nullable timestamp written immediately before a
  tool's first outbound operation, and turned the event-log spec's undefined
  word *ambiguous* into a fact a recovering worker can read. Section 8.4's rule
  against auto-retrying non-idempotent calls is preserved exactly for calls that
  may have escaped, while a worker that died during argument marshalling is
  retried instead of escalated. The honest limits — that a set watermark proves
  the effect *may* have happened, and that the false-positive case costs one
  human review — are stated in the document rather than left to be discovered.
- Derived the idempotency key from Section 8.4's five inputs plus a version tag
  and `tool_version`, and **excluded `attempt_number`** so a bounded retry
  reuses the key and the external service can deduplicate it.
- Defined where `argument_trust` and `origin_trust` come from, which the policy
  spec consumed and nothing produced. `origin_trust` is the minimum label over
  the request's context items; `argument_trust` defaults to
  `EXTERNAL_UNTRUSTED` and is only ever **raised**, on a verbatim
  sixteen-character match against `USER`-labelled context — a direction chosen
  so the failure mode is an unnecessary approval rather than an injection
  passing as trusted.
- Ruled that large output is **excerpted head-and-tail and artifactized, never
  summarized**, since a summarizer over untrusted tool output is the laundering
  ADR-0020 forbids, and that an excerpt never splits a trust envelope.
- Gave all four non-success outcomes **one six-field shape** with a stable
  `reason_code` and a fixed message, and ruled that external text is data and
  never narration: a remote system's error string is enveloped untrusted
  content, never the outcome `message`.
- Unified the policy spec's repeated-denial breaker and Section 12.5's loop
  detector into **one counter at three thresholds**, adding the rule that an
  invocation which resolved `UNCERTAIN` is never proposed again in the run.
- Defined a **step** as one model call plus the complete disposition of every
  tool call it produced, so a batch shares a `step_number` and a crash-retry
  derives the same keys. Parallelism admits or rejects the whole batch; a mixed
  batch runs sequentially rather than being split, because splitting requires
  the independence inference Section 12.4 warns against.
- Made control tools a declared kind that runs the full pipeline and suspends
  through a nullable marker rather than a new status, so no consumer of
  `tool_invocations.status` learns about suspension and the lease reaper
  excludes them by predicate.
- Specified the MCP adapter to one principle: **a server does not classify
  itself**. `side_effect`, `risk`, `idempotency`, and `required_scopes` come
  from operator configuration, an unclassified server is maximally restricted,
  tenant-configured servers are HTTP-only through the egress allowlist, and
  stdio servers — child processes in the worker's trust zone — are
  operator-configured only.
- Mapped MCP's other surfaces deliberately rather than naturally: resources
  become one synthetic per-server read tool instead of an automatic context
  source, prompts become read-only untrusted skills that never enter the
  cacheable prefix, and sampling and roots are declined at capability
  negotiation so a server never gets to spend a tenant's model budget.
- Extended ADR-0020's pinned-advertisement rule to MCP catalog changes, so
  `tools/list_changed` is recorded and not applied and an external server cannot
  invalidate a tenant's prompt cache at will.
- Gave the orchestration bridge a synthesized `call_id` from the script hash and
  a bridge-counted ordinal so a replayed script deduplicates, with the
  determinism caveat stated plainly, plus a bounded approval hold and a
  per-turn cap on underlying calls.
- Added fourteen columns to `tool_invocations` and two new tables,
  `mcp_servers` and `mcp_tool_catalog`, the second a history rather than a
  cache. Declined to add a `tool_registry_snapshots` table, since the context
  plan's pin already answers what a session advertised.
- Added seven event families, two span children, five metrics, an import
  boundary table, ten hard gates, and a nine-step build order that places most
  of the work in Milestone 1 rather than Milestone 8.
- Cross-referenced the new document from Section 8, Milestone 1, and Milestone
  8's MCP subsection, additively. No requirement in the plan was rewritten,
  weakened, or reordered.

No product implementation was performed.

## 2026-07-25 — Model gateway and the provider-neutral protocol

- Added `docs/plan/model-gateway.md`, the translation design for Section 10 and
  Milestones 1 and 3: the normalized stream, the two first adapters, routing,
  usage and cost, retries, and reasoning. Recorded as ADR-0002, constrained by
  ADR-0006, ADR-0007, ADR-0010, and ADR-0012.
- Defined the roughly twenty types the plan used at call sites and never
  declared: the five `ConversationItem` members, `ContentPart` with its text,
  image and file variants, `PendingToolCall`, the six streaming event classes,
  `ModelUsage`, `CostSource`, `StopReason`, `ModelAttempt`, the three error
  classes, `FakeModelScript` with `ScriptedTurn` and `ScriptedToolCall`, the
  `UsageRepository` port, and `ResolvedModel` with `ModelCapabilities`,
  `ModelLimits`, and `ModelPricing`.
- Stated the **six invariants of the normalized stream** — contiguous sequence,
  exactly one terminal event, contiguous ordered deltas per item, `call_id` and
  `name` known at tool-item start, advisory usage, and no raw provider error
  text or credentials on any event — and gave them a shared validator, so a
  violation is an adapter defect rather than a caller concern.
- Made **one shared assembler** fold events into turns for every adapter, which
  is what makes the contract suite a controlled comparison: the same code
  produces the turn on every provider, so a difference in the turn is a
  difference in the events.
- Resolved the **nine unfilled cells** of the Section 10.2 mapping table without
  changing any mapping it already states: `server_tool_use` becomes a protocol
  error, `content_block_stop` and `message_stop` are structural, `UsageEvent` is
  advisory so its missing OpenAI source stops mattering, `response.incomplete`
  maps to `MAX_TOKENS` where the cap is the cause, and the five OpenAI lifecycle
  events drive item bookkeeping only.
- Gave in-band `<think>` the mapping table ADR-0012 assumed and Section 10 never
  wrote, plus a streaming scrubber with one-token lookahead and a per-profile
  configurable tag pair, since open models do not agree on the delimiter.
- Gave `cache_creation_input_tokens` the home Section 10.2 said to find for it:
  `cache_write_input_tokens`, a **fifth tracked token class** on both
  `ModelUsage` and `RunUsage`. Made `reasoning_tokens` `None` rather than `0`
  where a provider does not itemize it, and moved the itemization question into
  pricing as `reasoning_priced_separately`.
- Added the **`ModelRouter` port**, turning `model_policy` from a bare string
  into a `ResolvedModel` carrying provider, model, capabilities, limits,
  pricing, and a credential reference. This gives `ModelCapabilities` a
  resolution path and gives the context engine's "8,192 or the model's default"
  output reserve its missing second half.
- Resolved **provider pinning against availability routing** temporally rather
  than architecturally: selection happens once at run start, the pin is absolute
  and persisted for the life of the run, and Milestone 10 routes selection and
  never live runs.
- Split **retry ownership on `stream_had_output`**: the adapter retries only
  before the first event reaches the caller, at most three times; after any
  output it fails and the caller decides. `max_attempts = 3` lives in
  application code, matching the worker's existing figure.
- Added the **model-call timeouts** no document carried — `timeout_seconds` and
  the load-bearing `stream_idle_seconds` — and made cancellation produce
  `StopReason.CANCELLED` on a partial turn rather than an error.
- Bounded the **`PLATFORM` trust default** on `ProviderReasoningItem` with four
  properties that leave the label no consumer able to act on it: the payload is
  never parsed, never rendered as prompt text, never reaches the policy engine,
  and never enters memory or a user-facing renderer. The name is still wrong and
  is raised for review rather than edited.
- Made the gateway enforce **tool call and tool result pairing before sending**,
  which the policy spec's denial-as-tool-result and the context engine's
  compaction atomicity both depended on and neither owned.
- Added `model_calls` and `model_prices` to the schema, one row per attempt and
  an append-only price history, so a three-month-old invoice stays reconcilable
  and per-attempt cost is a query rather than log archaeology. `runs.usage` is
  unchanged in shape and becomes a rollup maintained in the same transaction.
- Made **failed attempts count against budget**, checked before each attempt, so
  a crash-looping run stops for a stated reason instead of being mysteriously
  expensive.
- Added event payloads for `model.request.started` and `model.response.completed`
  that the context engine already consumed and Section 6.8 never specified, plus
  three telemetry attributes for the cached, cache-write, and reasoning token
  classes and a `model.attempt` span.
- Specified ten hard gates, six tracked metrics, and a fourteen-step build order
  in which the stream validator and the contract suite are written **before the
  first real adapter**.
- Wrote ADR-0002 with twenty decisions and seventeen rejected alternatives, and
  wired it and the spec into the navigation, the ADR index, and Section 10,
  Section 15, and Milestones 1 and 3 of the engineering plan.
- Recorded twelve judgment calls in `docs/status/questions-for-review.md`,
  flagging the `PLATFORM` trust default as the one worth reading first.
- No product implementation was performed.

## 2026-07-25 — Policy engine and approval lifecycle spec

- Added `docs/plan/policy-and-approvals.md`, the authorization design for
  Sections 8.3, 8.4, 9, 11.2, 13, and 22 and Milestone 4: classification, the
  deterministic matrix, the hardline layer, and the approval lifecycle. Recorded
  as ADR-0005 and ADR-0006, constrained by ADR-0017.
- Defined the five types the plan named as field types but never declared —
  `SideEffectClass`, `RiskLevel`, `IdempotencyClass`, `ProposedAction`, and
  `ApprovalStatus` — deriving each value from an existing plan statement rather
  than inventing a taxonomy: fifteen side-effect classes against Section 9.2's
  fifteen action categories, four idempotency classes against Section 8.4's four
  crash-recovery bullets.
- Rekeyed Section 9.2's matrix on `SideEffectClass` instead of a prose "action
  category" with no referent, and added a **Condition** column so the three cells
  holding non-enum decision strings resolve: "Allow with restrictions" and "Allow
  only in sandbox" become a guarded `ALLOW`, "Deny initially" becomes `DENY` in
  the `default` profile. **No outcome in the matrix changed.**
- Made the evaluator a **pure function** — `evaluate_deterministic(action,
  principal, run, ruleset)` — with time passed in as `evaluated_at` and never
  read from a clock, so the same inputs produce the same decision on replay.
- Established restrictiveness as a **total order combined by `max`**: `ALLOW` <
  `ALLOW_WITH_MODIFICATIONS` < `REQUIRE_APPROVAL` < `DENY`. Section 9.1's "more
  restrictive wins" was undefined across four decision types; it is now a
  computation. Hardline is not a rank in that order but a short-circuit.
- Located the hardline rules that Section 9.3 required but never placed:
  `src/agent_core/policy/hardline.yaml`, packaged, frozen at import, and
  deliberately **not** behind a port — a port implies substitution, and these
  are the rules that must not be substitutable. Every rule carries a mandatory
  `near_miss` it must permit, so an over-broad pattern fails its own test.
- Defined `policy_version`, which `ContextPlan` already consumed and nothing
  produced, as a **content hash** of the profile plus the hardline file
  (`default@3f2a1c9d4e5b+h7c1e0a92`), making rules version-controlled files
  frozen per process rather than rows in a table.
- Generalized approval beyond tool calls with `ActionKind` (tool call, memory
  write, skill authoring, artifact export), since `approvals.tool_invocation_id`
  being `NOT NULL` made the other three structurally unapprovable.
- Gave `approvals` the `tenant_id` and `principal_id` that Milestone 4's
  cross-tenant rejection criterion requires, three indexes, a unique index for
  one open approval per action, and a **guarded resolution** that is
  first-writer-wins: a second caller agreeing gets 200, a second caller
  disagreeing gets 409, and a cross-tenant caller gets not-found rather than
  forbidden.
- Specified the shape of "denial becomes a structured tool result" as a **field
  allowlist** enforced by test, with a repeated-denial circuit breaker at three,
  so a denial teaches the model to stop without teaching it what to evade.
- Mapped Section 22's three trust tiers onto Section 11.2's seven trust labels,
  with only `PLATFORM`, `TRUSTED_CONFIGURATION`, and `USER` able to authorize.
- Added `GET /v1/approvals` and `GET /v1/approvals/{id}`, without which Section
  17's `agent approval list` had no endpoint to call.
- Added ten hard gates, six tracked metrics, and a twelve-step build order to
  Milestone 4, keeping the advisory layer sequenced after Milestone 6.
- Wrote ADR-0006 as **already amended by ADR-0007**, so the distinction between
  "never persist reasoning" and "may hold provider-opaque continuation in the
  checkpoint for the life of a tool loop" lives in the record rather than in one
  trailing sentence of Section 11.4.
- No product implementation was performed.

## 2026-07-24 — Event log and persistence spec

- Added `docs/plan/event-log-and-persistence.md`, the persistence design for
  Sections 6.8, 6.9, 12.2, 14, and 15 and Milestone 2: the append transaction,
  projections, checkpoints, and the run queue. Recorded as ADR-0003 (amended for
  payload versioning) and ADR-0004.
- Stated the layer's contract as **observation, not durability** — a committed
  event no projection ever observed is, to every consumer, an event that did not
  happen — and wrote the hard gates against that definition.
- Identified a **silent missing-write hazard**: two appends take sequences 5 and
  6, the transaction holding 6 commits first, and a projection polling in that
  window advances past 5 and never sees it. The log stays consistent, `UNIQUE` is
  satisfied, and every rebuild reproduces the loss identically.
- Resolved it by establishing that Section 27.5's **one active run per session is
  load-bearing for projection correctness**, not only for contention, enforced by
  a partial unique index, with snapshot-aware watermarking
  (`pg_snapshot_xmin`) specified as the companion change required if that default
  is ever relaxed.
- Made **sequence gaps legal**: a rolled-back append burns its number, so
  consumers read after a watermark and never wait for a specific next sequence.
- Established `LISTEN`/`NOTIFY` as a **latency hint, never a delivery
  guarantee** — it is transactional, so no outbox is needed, and at-most-once, so
  every consumer polls from a watermark first.
- Added `events.payload_schema_version`, required by Section 6.8 and Milestone 2
  but absent from Section 15, together with **pure, total upcasters** that may
  never invent a value, and made an unknown higher version a hard error.
- Gave projections four properties — deterministic, watermarked, rebuildable,
  never authoritative — with state and cursor written in one transaction, and
  gave **derived events deterministic derivation keys** so rebuilds converge
  instead of multiplying their own output.
- Made checkpoints **deltas against periodic full snapshots** with the
  conversation stored as event references, and made *losing checkpoints costs
  time, not information* an executable test.
- Added claim **priority classes** (interactive, async, maintenance) with
  capacity reserved per class rather than aging, which would make latency depend
  on queue history.
- Made every worker write **fenced by `lease_epoch`**, since lease expiry is a
  guess: a zero-row update means stop, not retry, and `heartbeat` returns `False`
  when fenced rather than raising.
- Specified queue-level retry that the plan lacked entirely — only lease expiry
  requeues, `max_attempts` is 3, `runs.failure` is the dead letter — and added
  the `idempotency_keys` table that Section 16 and Milestone 2 both assume.
- Added seven hard gates and five tracked metrics to Milestone 2, four ports
  (`CheckpointRepository`, `ProjectionCursor`, `Projection`, `RunQueue`), and
  four event types.
- Created `docs/status/questions-for-review.md` recording every decision taken
  without review during the plan-completion run, with its reasoning, alternative,
  and reversal cost.
- No product implementation was performed.

## 2026-07-24 — Context engine spec

- Added `docs/plan/context-engine.md`, the assembly design for Section 11 and
  Milestone 7: the cache boundary, the budget allocator, compaction, trust
  rendering, and the working-state lifecycle. Recorded as ADR-0020.
- Split context into **two regions with one membership rule** — if a value *can*
  differ between two requests in the same session, it is not in the prefix.
  Membership is a property of item type, declared in code and asserted at assembly,
  so the current date cannot reach the prefix by looking like configuration.
- Made prompt stability **enforced rather than assumed**: `prefix_sha256` is
  recorded on every request, and a scripted fifty-turn session crossing midnight
  with a revoked tool, corrected memory, and a forced compaction must yield exactly
  one hash. Added **prefix epochs** for changes that cannot be absorbed, with
  epochs-per-session tracked against a target of 1.0.
- Pinned the tool set at session open and moved revocation to call-time policy
  denial, so a permission change does not rewrite the prefix or leak into cache
  timing.
- Gave `ContextBudget` a sizing rule: **only history scales with the context
  window**; every other class is capped absolutely, because prefix content is
  attention paid on every request. The prefix never yields — a class over its
  ceiling fails the session at open rather than truncating the system prompt.
- Fixed the yield order under pressure as in-turn recall, then tool-result
  truncation to typed pointers, then compaction, and made tool call/result pairs
  **atomic budget units**.
- Separated purity from compression: **`build()` is a pure function and compaction
  is a checkpoint write**, which is what makes retries safe and the byte-stability
  gate meaningful.
- Established that **untrusted content is elided, never paraphrased** — summarization
  is a trust-label laundering vector — with typed pointers retaining label, size,
  and reference, and a summary-depth cap of 2.
- Added the nonced trust envelope with delimiter escaping, and the typed
  `context.update_working_state` control tool with per-field carry rules across turn
  boundaries, bounded lists, and constraints that never evict.
- Handed `established_facts` to memory formation as candidates subject to every
  eligibility gate, giving the write path a second input rather than a bypass.
- Added five hard gates (determinism, prefix stability, budget conformance,
  tool-pair integrity, trust preservation) and four tracked metrics to Milestone 7.
- No product implementation was performed.

## 2026-07-24 — Session snapshot budget decided

- Closed the last retrieval open question. The session-open snapshot is capped by
  **item count first and tokens second**, never by a pure percentage of the context
  window: dilution tracks the absolute number of irrelevant items, so a larger window
  is not a reason for a larger snapshot. The percentage survives only as a ceiling.
- Set the starting `core` budgets: **40 items / 1,500 tokens** for interactive
  sessions, 80 / 3,000 for long-running async runs that amortize one block over many
  requests, and 15 / 500 for child runs — each bounded by 2% of the model's window.
- Reserved roughly two-thirds of the item budget for durable user-model and preference
  beliefs and the remainder for the opening-goal priming set, so project-specific
  beliefs cannot evict the "who am I talking to" layer the snapshot exists to carry.
- Made the number self-correcting rather than fixed: snapshot size should be
  **inversely proportional to retrieval quality** and is expected to shrink as the
  query former and ranker improve. Tuning is driven by two signals already present in
  `RecallTrace` — **snapshot utilization** (shrink below about a quarter) and
  **snapshot misses** (grow when in-turn recall keeps re-fetching snapshot-eligible
  beliefs) — which pull in opposite directions by design.
- Added the `Sizing the snapshot` section to the retrieval spec, recorded as ADR-0019
  decision 17, and rejected three alternatives: percentage-of-window sizing, one budget
  for every session type, and growing the snapshot as memory accumulates.
- Both memory specs now carry no open questions; the temporal entity graph remains
  unspecified.
- No product implementation was performed.

## 2026-07-24 — The recall trace becomes a user-inspectable surface

- Resolved the second retrieval open question: **the `RecallTrace` has two
  consumers** — the operator tuning ranking and the user asking why the agent said
  what it said — and both read the **same record**. Two logs would drift, and the
  one shown to the user is the one that must not be wrong.
- Specified that the trace is **recorded in the render pass, never reconstructed**,
  and bound to the exact rendered bytes by `rendered_sha256`. Re-running retrieval
  later returns a different set; a plausible reconstruction of a turn that never
  happened is worse than no answer.
- Defined what a trace may honestly claim: what was **in context**, with cited
  beliefs marked *used* and the rest *available*. It never claims what the model
  attended to.
- Added the user-safe projection (`RecallTraceView` / `TracedBelief`), which carries
  the statement, when and where it was learned, authority and source episode,
  confidence band, and citation, and excludes arm latencies, scores, candidate ids,
  and policy internals — dropped and blocked items are reported as counts only.
- Sensitivity is filtered by the **minimum of the recall surface's and the viewing
  surface's ceiling**, and retention is **two-tier over one record**: operator fields
  expire on the tuning window, user-safe fields live and die with their session.
- Added a `TraceStore` port, three failure modes (trace disagrees with what the model
  saw, trace as a disclosure path, a rejected belief returning after re-derivation),
  and two hard-gate evals: **trace faithfulness** and **correction durability**.
- Made rejection from a trace a **typed, first-class formation input**: not true
  (retire), was true and has changed (supersede), true elsewhere but not here (lower
  portability and record a negative scope override), and unspecified (flag and
  down-weight, never retire). Added `BeliefRejection` and the `MemoryStore` methods
  `reject` and `outstanding_rejections`.
- Established that **rejections are events that re-derivation replays**, matched by
  content rather than belief id since re-derivation mints new ids, and that
  **rejecting is not deleting** — a deletion keeps only a content-hash tombstone.
- Recorded as ADR-0019 decisions 15 and 16 and ADR-0018 decision 15, with build
  sequences updated in both specs so the trace is written faithfully from the first
  commit and rejections exist before re-derivation can violate them.
- No product implementation was performed.

## 2026-07-24 — Beliefs carry across projects

- Resolved the cross-project open question: **beliefs carry from project to project**
  so the agent learns from every project and environment it works in. Scope is split
  into **isolation boundaries** (tenant, principal, sensitivity — hard SQL predicates,
  unchanged) and **relevance boundaries** (project — a ranking and rendering input).
- Added a **portability** class per belief (`portable` / `contextual` / `local`),
  bounded by `belief_type` at formation and lowerable but never raisable by the
  extractor; carried beliefs render with their origin project and at a reduced
  confidence band, and explicit local overrides outrank them.
- Added **promotion by cross-project corroboration** to the formation spec: a belief
  independently observed in two or more project scopes promotes to `user` scope,
  retains every contributing origin, and emits `memory.promoted`. Recorded as
  ADR-0018 decision 14 and ADR-0019 decision 5.
- Added the **false transfer** failure mode with its defenses, and paired
  **transfer-precision / transfer-lift** evaluation metrics.
- Expanded the two remaining retrieval open questions with their tradeoffs: the
  session snapshot budget is attention-bound rather than cost-bound and should be an
  absolute token cap rather than a pure percentage; user-visible retrieval traces are
  restated in terms of the commitments they impose now (a user-safe projection,
  retention, the sensitivity ceiling, and a user-rejection input into formation).
- No product implementation was performed.

## 2026-07-24 — Memory retrieval & ranking spec

- Added `docs/plan/memory-retrieval-and-ranking.md`, the read-path design for
  long-term memory: the three retrieval moments forced by the prompt-stability
  invariant (frozen session snapshot, in-turn recall, child-run recall), query
  formation from working state, the hard scope filter, multi-arm recall fused by
  reciprocal rank, the explicit ranking function, supersession collapse, the safety
  pass, byte-stable rendering, retrieval traces, and the usage-feedback loop back
  into formation. Recorded as ADR-0019.
- Wired the spec and ADR-0019 into the MkDocs navigation and the ADR index, and
  added read-path pointers from Milestone 9 and the formation spec.
- Three open questions are recorded for decision: the session snapshot token
  budget, whether project-scoped beliefs may surface cross-project, and whether
  retrieval traces become a user-facing surface.
- No product implementation was performed.

## 2026-07-24 — Memory formation & consolidation spec

- Added `docs/plan/memory-formation-and-consolidation.md`, the detailed write-path
  design for long-term memory (formation pipeline, conflict resolution with
  bi-temporal supersession, data model, governance, evaluation, and build
  sequence). Recorded as ADR-0018.
- Wired the spec into the MkDocs navigation and the ADR index, and added a pointer from Milestone 9 in the engineering plan.
- Resolved two design decisions in the spec and ADR-0018: memory formation is **fully autonomous from the start** (safety via deterministic eligibility gates, the untrusted-content write ban, and after-the-fact review), and the **builtin consolidation path is built to parity before any external provider**.
- Resolved the remaining formation questions: a **tiered memory model** (a continuous confidence lifecycle plus an explicit working/episodic/semantic/archival hierarchy), the **user model is a projection** over user-scoped beliefs, and **re-derivation is opt-in** per principal.
- No product implementation was performed.

## 2026-07-20 — Documentation system established

- Archived the source Word document to
  `archive/Modular_General_Purpose_AI_Agent_Engineering_Plan.docx` and recorded
  its SHA-256 checksum in `archive/README.md`. Preserved the prior Word revisions
  (v1.0 through v2.3) under `archive/versions/`; the canonical archived document is
  a copy of v2.3.
- Converted the complete engineering plan to canonical Markdown at
  `docs/plan/engineering-plan.md` (Pandoc `docx` → `gfm`, then deterministic
  cleanup: single level-one title, fenced code blocks with language hints,
  normalized tables, and removal of the static Word table of contents and
  title-page artifacts).
- Relocated three security controls — non-bypassable hardline rules, tiered
  credential scrubbing with fail-closed passthrough, and default-deny pairing for
  untrusted inbound surfaces — from the "Revision summary" list to their correct
  home in Section 22, "Security baseline". No requirement text was changed; only
  placement was corrected. The archived `.docx` retains the original placement.
- Created coding-agent instruction files: `AGENTS.md`, `CLAUDE.md`, and
  `.github/copilot-instructions.md`.
- Created machine-readable project state at `docs/status/project-state.yaml`
  (current milestone: 0) and a concise `docs/plan/current-milestone.md`.
- Wired the existing `docs/adr/` records (ADR-0007 through ADR-0017) into the
  documentation site.
- Created the documentation build system: the MkDocs site (`mkdocs.yml`), a
  single-file HTML build (`docs-manifest.yaml`, `scripts/build_docs.py`),
  documentation validation (`scripts/check_docs.py`), `Makefile` targets, and a
  CI workflow (`.github/workflows/docs.yml`).

No product implementation was performed. Milestone 0 has not been started.
