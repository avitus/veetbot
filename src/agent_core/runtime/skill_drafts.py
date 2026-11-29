"""Submit the owner's reviewed single-file skill through ordinary tool approval."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping

from agent_core.domain.canonical import canonical_value
from agent_core.domain.errors import ConflictError, SkillValidationError
from agent_core.domain.events import NewEvent
from agent_core.domain.messages import AssistantMessage, TextPart, ToolCallItem, ToolResultItem
from agent_core.domain.runs import BudgetScope, OutcomeKind, RunOutcome
from agent_core.domain.skills import (
    SkillPackage,
    SkillPackageMember,
    ValidatedSkillPackage,
    skill_draft_call_id,
)
from agent_core.domain.tools import ToolOutcome
from agent_core.runtime.loop import RunContext, checkpoint

type ValidateSkillPackage = Callable[[SkillPackage], ValidatedSkillPackage]


def submitted_draft(payload: Mapping[str, object]) -> str | None:
    """Only the literal, single text of an authenticated chat message is a submission."""
    if "origin" in payload or payload.get("trust", "user") != "user":
        return None
    content = payload.get("content")
    if isinstance(content, list) and len(content) == 1:
        part = content[0]
        if isinstance(part, dict) and part.get("kind") == "text":
            content = part.get("text")
    if isinstance(content, str) and content.split(maxsplit=2)[:2] == ["/skill", "create"]:
        return content
    return None


async def submit_skill_draft(
    context: RunContext,
    text: str,
    validate: ValidateSkillPackage,
    resume: Callable[[RunContext], Awaitable[RunOutcome | None]],
) -> RunOutcome:
    """Queue one owner-supplied creation. Replay uses the same call, step and bytes."""
    state = context.checkpoint

    async def reply(message: str) -> RunOutcome:
        final = AssistantMessage(content=[TextPart(text=message)])
        async with context.uow_factory() as uow:
            event = await uow.events.append(
                NewEvent(
                    session_id=context.run.session_id,
                    run_id=context.run.id,
                    event_type="assistant.message.completed",
                    actor_type="runtime",
                    payload={"message": final.model_dump(mode="json")},
                    derivation_key=f"skill-draft-reply:{context.run.id}",
                ),
                lease=context.lease,
            )
        final = AssistantMessage.model_validate(event.payload["message"])
        return RunOutcome(kind=OutcomeKind.COMPLETED, final_message=final)

    header, newline, markdown = text.partition("\n")
    words = header.split()
    if len(words) != 3 or words[:2] != ["/skill", "create"] or not newline:
        return await reply("Send /skill create NAME on its own line followed by the full SKILL.md.")
    name = words[2]
    call_id = skill_draft_call_id(context.run.id)
    if not any(
        isinstance(item, ToolCallItem) and item.call_id == call_id for item in state.conversation
    ):
        if (
            "skill.manage" not in state.pinned_tool_names
            or "skill.write" not in context.principal.scopes
        ):
            return await reply(
                "Skill creation is unavailable in this chat. It requires skill.write "
                "and the skill.manage tool."
            )
        if canonical_value(markdown) != markdown:
            return await reply(
                "This draft uses decomposed Unicode characters. Ask for the draft in NFC text "
                "and review it again before submitting."
            )
        try:
            validate(
                SkillPackage(
                    directory_name=name,
                    members=(SkillPackageMember(path="SKILL.md", data=markdown.encode()),),
                )
            )
        except SkillValidationError as exc:
            return await reply(f"Please revise the draft and submit it again. {exc}")
        context.token.raise_if_cancelled()
        if context.run.step_count == 0:
            context.budgets.check(context.run, BudgetScope.STEP)
            context.run.step_count = 1
            context.run.updated_at = context.clock.now()
            async with context.uow_factory() as uow:
                await uow.runs.update_counters(context.run, lease=context.lease)
        arguments = {"operation": "create", "name": name, "skill_markdown": markdown}
        call = ToolCallItem(
            call_id=call_id,
            item_index=0,
            name="skill.manage",
            arguments=arguments,
            raw_arguments=json.dumps(arguments),
        )
        state.conversation.append(call)
        state.pending_tool_calls = [call.model_dump(mode="json")]
        await checkpoint(context, "skill_draft")
    outcome = await resume(context)
    if outcome is not None:
        return outcome
    for item in reversed(state.conversation):
        if isinstance(item, ToolResultItem) and item.call_id == call_id and item.content:
            part = item.content[0]
            if isinstance(part, TextPart):
                if item.is_error:
                    failure = ToolOutcome.model_validate_json(part.text)
                    return await reply(
                        f"Skill {name} was not saved. {failure.message} ({failure.reason_code})"
                    )
                return await reply(part.text)
    raise ConflictError("the skill submission has no durable result")
