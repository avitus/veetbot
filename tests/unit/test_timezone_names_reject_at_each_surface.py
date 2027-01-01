"""A name that is no IANA zone is each surface's typed rejection, never a fault.

``ZoneInfo`` raises ``OSError`` for a region directory of the zone database
(``America``) and for a name too long to be a file name, so a surface that
catches only ``ZoneInfoNotFoundError`` and ``ValueError`` lets those names out
as an internal error. Each surface documents its own rejection:

- builtin-tools.md, "Timezones": "An unresolvable name is `INVALID_ARGUMENTS`",
  reason `unknown_timezone`, "the only failure the tool has".
- scheduling.md, `POST /v1/schedules/drafts`: "an unknown zone is refused
  before any model call (`schedule_validation_error`)".
- email-experience.md: `AGENT_EMAIL_OWNER_TIMEZONE` is "the owner's IANA zone";
  a setting that is not one is a configuration error naming the setting.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from agent_core.adapters.determinism import FixedClock
from agent_core.config import ConfigurationError, load_settings
from agent_core.domain.errors import ScheduleValidationError
from agent_core.domain.tools import ToolFailureKind
from agent_core.scheduling.drafts import ScheduleDrafter
from agent_core.tools.current_time import CurrentTimeTool
from tests.contract.support import principal, tool_context

NOW = datetime(2026, 10, 19, 15, 0, tzinfo=UTC)
# Region directories of the zone database, and names no file system can hold.
NOT_ZONES = ("America", "America/Argentina", "Etc", "x" * 300, "America/" + "x" * 300)
# The clock tool refuses a name without a region before it consults the database.
REGIONAL_NOT_ZONES = ("America/Argentina", "America/Indiana", "America/" + "x" * 300)


@pytest.mark.parametrize("name", REGIONAL_NOT_ZONES)
async def test_the_clock_tool_answers_unknown_timezone(name: str) -> None:
    result = await CurrentTimeTool(FixedClock(NOW)).execute({"timezone": name}, tool_context())

    assert result.ok is False
    assert result.failure is not None
    assert result.failure.kind is ToolFailureKind.INVALID_ARGUMENTS
    assert result.failure.reason_code == "tool.invalid_arguments.unknown_timezone"
    assert result.failure.retryable is False


async def test_the_clock_tool_still_converts_a_known_zone() -> None:
    result = await CurrentTimeTool(FixedClock(NOW)).execute(
        {"timezone": "America/Argentina/Buenos_Aires"}, tool_context()
    )

    assert result.ok is True
    assert result.structured is not None
    assert result.structured["utc_offset"] == "-03:00"


@pytest.mark.parametrize("name", NOT_ZONES)
async def test_a_schedule_draft_refuses_the_zone_before_any_model_call(name: str) -> None:
    interpreter = SimpleNamespace(available=True, read=AsyncMock())
    drafter = ScheduleDrafter(
        uow_factory=cast(Any, None),
        clock=FixedClock(NOW),
        ids=cast(Any, None),
        agent=cast(Any, None),
        limits=cast(Any, None),
        interpreter=cast(Any, interpreter),
    )

    with pytest.raises(ScheduleValidationError) as refused:
        await drafter.draft(principal(), text="Every weekday at 7 am, brief me.", timezone=name)

    assert refused.value.reason == "schedule.timezone_invalid"
    interpreter.read.assert_not_awaited()


def _environment(**extra: str) -> dict[str, str]:
    return {
        "DATABASE_URL": "postgresql+asyncpg://" + "agent:agent@localhost:5432/agent",
        "DEPLOYMENT_MODE": "development",
        "AUTH_MODE": "dev",
        "SANDBOX_MECHANISM": "docker",
        "OPENAI_MODEL": "",
        **extra,
    }


@pytest.mark.parametrize("name", NOT_ZONES)
def test_the_owner_timezone_setting_is_a_configuration_error_naming_it(name: str) -> None:
    with pytest.raises(ConfigurationError, match="AGENT_EMAIL_OWNER_TIMEZONE"):
        load_settings(_environment(AGENT_EMAIL_OWNER_TIMEZONE=name))


def test_the_owner_timezone_setting_still_accepts_a_zone() -> None:
    settings = load_settings(_environment(AGENT_EMAIL_OWNER_TIMEZONE="Europe/London"))

    assert settings.email_owner_timezone == "Europe/London"
