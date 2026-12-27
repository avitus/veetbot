# ADR-0392. A requested Kindle import covers each new batch

Status: Proposed. The owner requested uninterrupted imports on 2026-12-24.
This amends ADR-0342 decision 10, ADR-0374 and ADR-0386.

## Context

The browser treated an edition description as a permission change. The private
table rule recognized clip metadata but missed the owner's request to import
highlights. Waiting until the end also left the only assembled copy in a
temporary workspace. Repeating the reads used up the run's tool budget.

## Decision

On the exact Kindle Notebook page, the navigation check reads “Authorized
Edition” and “Authorised Edition” as title metadata on an inert link with
a byline. The worker and isolated browser still check the remaining text,
other labels, dialog and target under ADR-0386.

For imports after outside reads, apply ADR-0374 to an affirmative request to
save Kindle highlights, including a restated task with an instruction to
finish it. A direct follow-up asking to save them can refer to the immediately
preceding owner message in that chat if it specified the import. Neither
the assistant's description nor a page can supply that instruction.
This covers only new rows with nonempty book and quote text in the owner's
`kindle_highlights` table. Check each batch under the existing policy, scope,
owner and revision rules. There is no session grant.

When the agent has both scripts and private tables, tell it to save requested
imports in small batches in the collecting script. Each call still invokes
the ordinary tool pipeline. Stable keys make replay safe. A conflicting row
still requires a read and explicit revision. Existing chats retain their
pinned instructions. Reverting this change preserves committed rows.

## Verification

The browser classification and hostile page tests cover title context and
Chromium dispatch. The PostgreSQL project table tests cover direct and
follow-up requests, six bridged batches totaling 461 rows, requests outside
scope and revision checks. Sign-in and the run limits are unchanged.
