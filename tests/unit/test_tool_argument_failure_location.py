"""A refused call tells the operator which declared argument failed, and the model nothing new.

`docs/plan/tool-system.md` keeps the model-facing message a fixed string per
reason code. The location is therefore an operator log field, built from the
tool's own schema text: never an argument value and never a key the model wrote.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

from agent_core.bootstrap import build
from agent_core.domain.errors import ToolValidationError
from agent_core.domain.messages import FakeModelScript, ScriptedToolCall, ScriptedTurn, StopReason
from agent_core.domain.runs import RunStatus
from agent_core.tools.calculator import CALCULATOR_INPUT_SCHEMA
from agent_core.tools.messages import message_for
from agent_core.tools.validation import argument_failure_fields, validate_and_normalize
from tests.integration.m2_support import memory_settings

NESTED_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "rows": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"amount": {"type": "number", "minimum": 0}},
                "required": ["amount"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["rows"],
    "additionalProperties": False,
}


def _failure(arguments: dict[str, Any], schema: dict[str, Any]) -> ToolValidationError:
    with pytest.raises(ToolValidationError) as captured:
        validate_and_normalize(arguments, schema)
    return captured.value


def test_wrong_type_names_the_declared_argument() -> None:
    fields = argument_failure_fields(_failure({"expression": 5}, CALCULATOR_INPUT_SCHEMA))

    assert fields == {
        "schema_keyword": "type",
        "schema_path": "properties/expression/type",
    }


def test_missing_required_argument_is_named_from_the_schema() -> None:
    fields = argument_failure_fields(_failure({}, CALCULATOR_INPUT_SCHEMA))

    assert fields == {
        "schema_keyword": "required",
        "schema_path": "required",
        "missing_arguments": "expression",
    }


def test_nested_failure_names_the_schema_path_without_the_value() -> None:
    secret = -4815162342
    fields = argument_failure_fields(_failure({"rows": [{"amount": secret}]}, NESTED_SCHEMA))

    assert fields == {
        "schema_keyword": "minimum",
        "schema_path": "properties/rows/items/properties/amount/minimum",
    }
    assert str(secret) not in json.dumps(fields)


def test_an_undeclared_argument_is_reported_without_the_name_the_model_wrote() -> None:
    fields = argument_failure_fields(
        _failure({"expression": "1+1", "api_key_sk_live": "hunter2"}, CALCULATOR_INPUT_SCHEMA)
    )

    assert fields == {
        "schema_keyword": "additionalProperties",
        "schema_path": "additionalProperties",
    }
    rendered = json.dumps(fields)
    assert "api_key_sk_live" not in rendered
    assert "hunter2" not in rendered


def test_a_failure_with_no_schema_cause_has_no_location() -> None:
    assert argument_failure_fields(ToolValidationError("tool arguments must be an object")) == {}


def test_a_server_schema_cannot_write_an_unbounded_log_field() -> None:
    long_name = "n" * 2000
    schema = {
        "type": "object",
        "properties": {long_name: {"type": "string"}},
        "required": [long_name],
    }

    wrong_type = argument_failure_fields(_failure({long_name: 1}, schema))
    missing = argument_failure_fields(_failure({}, schema))

    assert len(wrong_type["schema_path"]) <= 256
    assert len(missing["missing_arguments"]) <= 256


async def test_refused_call_logs_the_location_and_keeps_the_model_message_fixed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    script = FakeModelScript(
        turns=[
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="math.calculate", arguments={"expression": 5}, call_id="wrong-type"
                    )
                ],
                stop_reason=StopReason.TOOL_USE,
            ),
            ScriptedTurn(text="The expression must be text."),
        ]
    )
    caplog.set_level(logging.INFO, logger="agent_core.tools.executor")
    async with build(settings=memory_settings(), script=script) as app:
        run_id = await app.runs.submit("What is five?")
        run = await app.runs.wait_terminal(run_id)
        assert run.status is RunStatus.COMPLETED, run.failure
        events = await app.runs.events(run_id)

    [record] = [entry for entry in caplog.records if entry.message == "tool_arguments_invalid"]
    assert record.levelno == logging.INFO
    assert record.__dict__["tool_name"] == "math.calculate"
    assert record.__dict__["run_id"] == str(run_id)
    assert record.__dict__["schema_keyword"] == "type"
    assert record.__dict__["schema_path"] == "properties/expression/type"

    [refusal] = [event for event in events if event.event_type == "tool.call.failed"]
    assert refusal.payload["reason_code"] == "tool.arguments_invalid"
    rendered = json.dumps(refusal.payload["result_item"])
    assert message_for("tool.arguments_invalid") in rendered
    assert "properties/expression" not in rendered
    assert "schema_path" not in rendered
