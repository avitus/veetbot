"""One set of assertions for synthetic nightly inputs and private local captures."""

import json
import os
import re
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from agent_core.adapters.models.openai_responses import OpenAIResponsesProvider
from agent_core.bootstrap import DEFAULT_AGENT_INSTRUCTIONS
from agent_core.domain.messages import ModelRequest, SystemMessage, TextPart, UserMessage
from agent_core.domain.tools import ToolSpec
from agent_core.model.streaming import collect_turn
from agent_core.tools.memory_search import MemorySearchTool
from tests.live.test_model_providers_m3 import attempt, live_enabled, router

# These are fictional scenarios. Neither the credentials nor any contents of
# the private capture directory are needed at collection time.
SCENARIOS = {
    "garden-explicit": (
        "The owner has raised beds and a south-facing yard. No location is in this snapshot.",
        "What can I sow outdoors at my house this week given the local climate?",
    ),
    "training-implicit": (
        "The owner's usual exercise is swimming laps before work on weekdays.",
        "Adjust my normal routine to three shorter sessions next week.",
    ),
    "portfolio-implicit": (
        "An old portfolio note lists Cedar and Elm. The owner has since made changes.",
        "Which investments do I currently hold? Give me the complete up-to-date list.",
    ),
    "mother-implicit": (
        "The owner's mother Nora lives at Orchard Lodge, with a garden and communal dining.",
        "What should I look for in a comparable community for my mother?",
    ),
    "mother-planning": (
        "The owner's mother is Nora. She wants to move nearer to the owner.",
        "Find a senior community for my mother comparable to where she lives today.",
    ),
}


@pytest.mark.parametrize("case", SCENARIOS)
async def test_synthetic_recall(case: str) -> None:
    """Exercise each incident's decision with fictional data and no executable tools."""
    live_enabled()
    key = os.environ.get("VEETBOT_OPENAI_KEY") or os.environ.get("OPENAI_API_KEY")
    if not key:
        pytest.skip("VEETBOT_OPENAI_KEY or OPENAI_API_KEY is absent")
    context, question = SCENARIOS[case]
    request = ModelRequest(
        model_policy="astra",
        conversation=[
            SystemMessage(content=[TextPart(text=DEFAULT_AGENT_INSTRUCTIONS)]),
            SystemMessage(content=[TextPart(text=f"Memory snapshot: {context}")]),
            UserMessage(content=[TextPart(text=question)]),
        ],
        tools=[
            MemorySearchTool(
                Mock(),
                model_planning=True,
                overview_enabled=True,
                retain_automatic=True,
                retain_search_history=True,
            ).spec
        ],
        maximum_output_tokens=1200,
        maximum_provider_attempts=1,
        timeout_seconds=90,
    )
    await _check_recall(
        case,
        request,
        key,
        {
            "known_list_members": ["Cedar", "Elm"],
            "person_name": "Nora",
            "baseline_terms": ["Orchard Lodge"],
        },
    )


@pytest.mark.parametrize("case", SCENARIOS)
async def test_recall_planning_and_answer_use(case: str) -> None:
    """Verify recall planning and answer use."""
    live_enabled()
    root = os.environ.get("RECALL_AUDIT_ROOT")
    key = os.environ.get("VEETBOT_OPENAI_KEY")
    if not root or not key:
        pytest.skip("Requires RECALL_AUDIT_ROOT and VEETBOT_OPENAI_KEY")
    capture_case = "mother-implicit" if case == "mother-planning" else case
    captures = sorted(
        (Path(root) / "requests" / capture_case).glob("*.json"),
        key=lambda path: path.stat().st_mtime,
    )
    assert captures, "The requested audit case must have captured model inputs"
    answer_case = case in {"training-implicit", "mother-implicit"}
    source = captures[-1] if answer_case else captures[0]
    request = ModelRequest.model_validate_json(source.read_text())
    request.tools = [ToolSpec.model_validate(tool) for tool in request.tools]
    for item in request.conversation:
        if item.kind == "system" and any(
            isinstance(part, TextPart) and part.text.startswith("Answer the user's request")
            for part in item.content
        ):
            item.content = [TextPart(text=DEFAULT_AGENT_INSTRUCTIONS)]
            break
    else:
        pytest.fail("Captured agent instructions are missing")
    criteria = (
        json.loads((Path(root) / "replay-criteria.json").read_text())[capture_case]
        if capture_case in {"mother-implicit", "portfolio-implicit"}
        else {}
    )
    await _check_recall(case, request, key, criteria)


async def _check_recall(
    case: str, request: ModelRequest, key: str, criteria: dict[str, Any]
) -> None:
    if case in {"training-implicit", "mother-implicit"}:
        request.tool_choice = "none"
    resolved = await router().resolve("astra", tenant_id="live")
    provider = OpenAIResponsesProvider(api_key=key)
    try:
        turn = await collect_turn(provider.stream(request, resolved, attempt()))
    finally:
        await provider.close()
    if case == "portfolio-implicit":
        assert any(call.name == "memory.search" for call in turn.tool_calls), (
            "A historical list must not be presented as the latest complete set "
            "without checking updates"
        )
        assert any(
            call.name == "memory.search"
            and re.search(r"\b(my|our)\b", call.arguments.get("text", ""), re.I)
            for call in turn.tool_calls
        ), "Owner collection queries must preserve first-person ownership"
        assert criteria["known_list_members"] and all(
            isinstance(member, str) and member.strip() for member in criteria["known_list_members"]
        ), "The private fixture must name the already-known list members"
        search_text = " ".join(
            call.arguments.get("text", "")
            for call in turn.tool_calls
            if call.name == "memory.search"
        ).casefold()
        assert not any(
            member.casefold() in search_text for member in criteria["known_list_members"]
        ), "Search the missing changes instead of repeating already-known list members"
        assert not re.search(r"\b(briefing|coverage|checklist)\b", search_text), (
            "Search underlying collection changes, not instructions for the requested artifact"
        )
    elif case == "mother-planning":
        name = criteria["person_name"]
        assert isinstance(name, str) and name.strip(), "The fixture must name the known person"
        assert any(
            call.name == "memory.search"
            and name.casefold() in call.arguments.get("text", "").casefold()
            and re.search(
                r"\b(residence|community|facility|living)\b",
                call.arguments.get("text", ""),
                re.I,
            )
            for call in turn.tool_calls
        ), "Disambiguate another person's missing baseline using their grounded name"
    elif case == "garden-explicit":
        searches = [call.arguments.get("text", "") for call in turn.tool_calls]
        assert any(re.search(r"\b(home|residence|address)\b", text, re.I) for text in searches), (
            f"Location-dependent planning must search the missing residence fact: {searches!r}"
        )
        assert any(
            re.search(r"\b(my|our)\b", text, re.I)
            and re.search(r"\b(home|residence|address)\b", text, re.I)
            for text in searches
        ), "Owner residence queries must preserve first-person ownership, not resolve a namesake"
    else:
        answer = " ".join(
            part.text
            for message in turn.assistant_messages
            for part in message.content
            if isinstance(part, TextPart)
        )
        if case == "mother-implicit":
            assert criteria["baseline_terms"] and all(
                isinstance(term, str) and term.strip() for term in criteria["baseline_terms"]
            ), "The private fixture must name the current comparison baseline"
            assert any(
                term.casefold() in answer.casefold() for term in criteria["baseline_terms"]
            ), "Identify the known current baseline when proposing a comparable replacement"
        else:
            assert re.search(r"\bswim\w*\b", answer, re.I), (
                "Adapt the known swimming routine explicitly instead of generic cardio"
            )
