"""A token cutoff must not force a second generation of the entire file."""

import hashlib
import json
from pathlib import Path

import pytest

from agent_core.bootstrap import build
from agent_core.domain.artifacts import ArtifactOrigin
from agent_core.domain.messages import FakeModelScript, ScriptedToolCall, ScriptedTurn, StopReason
from agent_core.domain.runs import RunStatus
from tests.unit.test_reply_attachments import _files, _payload, _settings

NAME = {"filename": "notes.md", "media_type": "text/markdown"}


def _cutoff(content: str, call_id: str = "cut", **fields: str) -> ScriptedTurn:
    raw = json.dumps({**NAME, **fields, "content": content}, ensure_ascii=False)[:-2]
    return ScriptedTurn(
        tool_calls=[ScriptedToolCall(name="artifact.export", arguments=raw, call_id=call_id)],
        stop_reason=StopReason.MAX_TOKENS,
    )


def _finish(suffix: str, source: str = "cut", **fields: str) -> ScriptedTurn:
    return ScriptedTurn(
        tool_calls=[
            ScriptedToolCall(
                name="artifact.export",
                arguments={**NAME, "continue_from": source, "content": suffix, **fields},
                call_id="finish",
            )
        ]
    )


async def test_cut_off_export_only_needs_the_missing_suffix(tmp_path: Path) -> None:
    prefix = 'A "quoted" line, café and 🌊.\n' * 1200 + "Final sec"
    suffix = "tion.\n"
    script = FakeModelScript(turns=[_cutoff(prefix), _finish(suffix), ScriptedTurn(text="Done.")])
    async with build(settings=_settings(tmp_path), script=script) as app:
        run_id = await app.runs.submit("Give me notes.md.")
        run = await app.runs.wait_terminal(run_id)
        events = await app.runs.events(run_id)
        async with app.uow_factory() as uow:
            artifacts = await uow.artifacts.list_for_run(run_id, app.principal)
    assert run.status is RunStatus.COMPLETED, run.failure
    assert len(artifacts) == 1
    [artifact] = artifacts
    assert artifact.origin == ArtifactOrigin.MODEL_OUTPUT.value
    assert artifact.sha256 == hashlib.sha256((prefix + suffix).encode()).hexdigest()
    assert _payload(events, "tool.call.started")["call_id"] == "finish"
    failed = _payload(events, "tool.call.failed")
    assert failed["reason_code"] == "tool.arguments_invalid"
    assert "continue_from" in json.dumps(failed["result_item"])
    assert prefix[:100] not in json.dumps(failed["result_item"])
    [attached] = _files(_payload(events, "assistant.message.completed")["message"])
    assert attached["artifact_id"] == str(artifact.id)


async def test_two_cutoffs_keep_one_file_and_the_exact_join(tmp_path: Path) -> None:
    script = FakeModelScript(
        turns=[
            _cutoff("First\n"),
            _cutoff("Second\n", "next", continue_from="cut"),
            _finish("Last", "next"),
            ScriptedTurn(text="Done."),
        ]
    )
    async with build(settings=_settings(tmp_path), script=script) as app:
        run_id = await app.runs.submit("Write the notes.")
        run = await app.runs.wait_terminal(run_id)
        async with app.uow_factory() as uow:
            [artifact] = await uow.artifacts.list_for_run(run_id, app.principal)
    assert run.status is RunStatus.COMPLETED
    assert artifact.sha256 == hashlib.sha256(b"First\nSecond\nLast").hexdigest()


async def test_continuation_is_scoped_to_one_run_even_in_same_session(tmp_path: Path) -> None:
    script = FakeModelScript(
        turns=[
            _cutoff("Private"),
            ScriptedTurn(text="Stopped."),
            _finish(" text"),
            ScriptedTurn(text="No file."),
        ]
    )
    async with build(settings=_settings(tmp_path), script=script) as app:
        first = await app.runs.wait_terminal(await app.runs.submit("Draft notes."))
        second = await app.runs.submit("Continue.", session_id=first.session_id)
        assert (await app.runs.wait_terminal(second)).status is RunStatus.COMPLETED
        events = await app.runs.events(second)
        async with app.uow_factory() as uow:
            assert not await uow.artifacts.list_for_run(second, app.principal)
    assert _payload(events, "tool.call.failed")["reason_code"] == "tool.arguments_invalid"


@pytest.mark.parametrize(
    ("start", "finish"),
    [
        (
            ScriptedTurn(
                tool_calls=[
                    ScriptedToolCall(
                        name="artifact.export",
                        call_id="cut",
                        arguments='{"media_type":"text/plain","content":"prefix',
                    )
                ],
                stop_reason=StopReason.MAX_TOKENS,
            ),
            _finish("suffix"),
        ),
        (_cutoff("prefix", filename=""), _finish("suffix")),
        (_cutoff("prefix"), _finish("suffix", filename="other.md")),
        (_cutoff("prefix"), _finish("suffix", media_type="text/plain")),
        (_cutoff("prefix"), _finish("suffix", path="report")),
        (
            _cutoff("prefix").model_copy(update={"stop_reason": StopReason.TOOL_USE}),
            _finish("suffix"),
        ),
        (_cutoff("prefix"), _finish("suffix", source="missing")),
        (_cutoff("sk-"), _finish("abcdefghijklmno")),
    ],
    ids=[
        "no-filename",
        "empty-filename",
        "filename",
        "media-type",
        "path",
        "ordinary-parse-error",
        "missing",
        "split-credential",
    ],
)
async def test_invalid_continuations_never_publish_the_suffix(
    tmp_path: Path, start: ScriptedTurn, finish: ScriptedTurn
) -> None:
    script = FakeModelScript(turns=[start, finish, ScriptedTurn(text="No file.")])
    async with build(settings=_settings(tmp_path), script=script) as app:
        run_id = await app.runs.submit("Write a file.")
        run = await app.runs.wait_terminal(run_id)
        events = await app.runs.events(run_id)
        async with app.uow_factory() as uow:
            assert not await uow.artifacts.list_for_run(run_id, app.principal)
    assert run.status is RunStatus.COMPLETED, run.failure
    assert not any(event.event_type == "tool.call.started" for event in events)
    failures = [event.payload for event in events if event.event_type == "tool.call.failed"]
    assert len(failures) == 2
    if start.stop_reason is StopReason.TOOL_USE or not json.loads(
        str(start.tool_calls[0].arguments) + '"}'
    ).get("filename"):
        assert "continue_from" not in json.dumps(failures[0]["result_item"])


def test_long_file_guidance_prefers_compact_generation_before_inline_text() -> None:
    from agent_core.bootstrap import CODE_MODE_AGENT_INSTRUCTIONS, DEFAULT_AGENT_INSTRUCTIONS

    assert "filename and media_type before content" in DEFAULT_AGENT_INSTRUCTIONS
    assert "large files" in CODE_MODE_AGENT_INSTRUCTIONS
    assert "export by path" in CODE_MODE_AGENT_INSTRUCTIONS
