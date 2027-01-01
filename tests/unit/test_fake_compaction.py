"""Private compaction calls never advance the scripted conversation."""

import pytest

from agent_core.adapters.determinism import FixedClock
from agent_core.adapters.models.fake import FakeModelProvider
from agent_core.domain.messages import (
    FakeModelScript,
    ModelCompletedEvent,
    ModelFailedEvent,
    ScriptedTurn,
    TextDeltaEvent,
)
from tests.contract.test_model_gateway_contract import ATTEMPT, NOW, request, resolved


async def _text(provider: FakeModelProvider, policy: str) -> str | None:
    call = request().model_copy(update={"model_policy": policy, "tools": []})
    events = [event async for event in provider.stream(call, resolved("fake"), ATTEMPT)]
    if isinstance(events[-1], ModelFailedEvent):
        return None
    assert isinstance(events[-1], ModelCompletedEvent)
    return "".join(event.text for event in events if isinstance(event, TextDeltaEvent))


@pytest.mark.parametrize("repeat", [False, True])
async def test_private_calls_do_not_consume_or_repeat_the_chat_script(repeat: bool) -> None:
    script = FakeModelScript(
        turns=[ScriptedTurn(text="Chat response")],
        on_exhausted="repeat_last" if repeat else "error",
    )
    provider = FakeModelProvider(script, FixedClock(NOW))
    assert await _text(provider, "compaction") is None
    assert await _text(provider, "balanced") == "Chat response"
    assert await _text(provider, "compaction") is None
    assert len(provider.attempts) == 3


async def test_summary_and_chat_scripts_exhaust_and_rewind_independently() -> None:
    script = FakeModelScript(
        turns=[ScriptedTurn(text="First"), ScriptedTurn(text="Second")],
        compaction_turns=[ScriptedTurn(text="Handoff")],
    )
    provider = FakeModelProvider(script, FixedClock(NOW))
    for _ in range(2):
        assert await _text(provider, "balanced") == "First"
        assert await _text(provider, "compaction") == "Handoff"
        assert await _text(provider, "compaction") is None
        assert await _text(provider, "balanced") == "Second"
        assert await _text(provider, "balanced") is None
        provider.rewind()
