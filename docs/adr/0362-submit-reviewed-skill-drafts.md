# ADR-0362: Submit a reviewed skill draft in chat

- Status: Proposed
- Extends ADR-0030, ADR-0052 and ADR-0361.

## Context

A general chat that recalls memory or reads an external guide can draft a
procedure. Its model-generated write is denied below user trust. The owner
needs to review and submit the procedure within the same chat.

## Decision

Show the complete single-file draft in a copyable block beginning with
`/skill create NAME`. The owner can edit it and send the contents as a new
chat message. An interactive run recognizes that command only in a single
text submission from its authenticated principal. A quoted command in tool
output, an inbound device message or a background task cannot submit a draft.

Before invoking a model, validate the submitted package and queue a single
`skill.manage` creation through the pinned tool and ordinary approval
pipeline. A submitted draft requires an individual approval even when an
operator profile permits other writes. A stricter denial still holds. Preserve the submitted Markdown. If canonical argument normalization
would change it, ask for a revised draft. Record the runtime call in the
checkpoint so the approval, result and reply survive retries. Return the
recorded tool result with the saved revision or reason for refusal.

The existing trust check continues to govern every model-generated write.
The server library enables approved creations for new general chats.

### Updating an existing skill

The owner can submit `/skill update NAME REVISION` followed by the complete
revised `SKILL.md`. The runtime queues a patch with that expected revision.
The approval displays the diff, the package keeps its supporting files, and a
concurrent change requires the owner to review a draft based on the newer revision.
