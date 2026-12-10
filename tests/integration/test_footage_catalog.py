"""The paired Mac catalogs a folder and finishes its preview independently of chat."""

import json
import os
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.integration.disposable_database import cloned_migration_database


@pytest.fixture
async def catalog_database() -> AsyncIterator[str]:
    async with cloned_migration_database() as (url, environment):
        with patch.dict(os.environ, environment):
            yield url


async def test_paired_mac_catalog_commits_and_recovers_after_a_lost_reply(
    catalog_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_core.adapters.persistence.database import create_engine
    from agent_core.adapters.persistence.project_tables import PostgresProjectTables
    from agent_core.domain.agents import Principal
    from final_cut.catalog_store import receive

    monkeypatch.setenv("AGENT_RECORDS_ENABLED", "1")
    monkeypatch.setenv("AUTH_TENANT_ID", "catalog-test")
    monkeypatch.setenv("AUTH_PRINCIPAL_ID", "owner")
    key = "a" * 64
    fields = {"sha256": "b" * 64, "first": 0, "end": 48, "local_motion": 2.7}
    write = json.dumps(
        {"table": "footage_motion", "insert": [{"key": key, "fields": fields}]}
    ).encode()
    read = json.dumps({"table": "footage_motion", "lookup": [key]}).encode()
    await receive(write)
    await receive(write)
    assert await receive(read) == {key: fields}
    owner = Principal(tenant_id="catalog-test", principal_id="owner")
    engine = create_engine(catalog_database)
    try:
        await PostgresProjectTables(engine).write(
            owner,
            "footage_motion",
            [{"key": key, "fields": {"local_motion": 1.0}, "expected_revision": 1}],
        )
    finally:
        await engine.dispose()
    second = "c" * 64
    batch = {
        "table": "footage_motion",
        "insert": [{"key": identity, "fields": fields} for identity in (key, second)],
        "lookup": [key, second],
    }
    assert await receive(json.dumps(batch).encode()) == {
        key: {**fields, "local_motion": 1.0},
        second: fields,
    }
    monkeypatch.setenv("AUTH_PRINCIPAL_ID", "another-owner")
    assert await receive(read) == {}
    monkeypatch.setenv("AGENT_RECORDS_ENABLED", "0")
    with pytest.raises(ValueError, match="Enable owner project records"):
        await receive(read)


@pytest.mark.parametrize("table", ["footage_cuts", "footage_edits"])
async def test_owner_can_read_but_cannot_replace_a_verified_edit_record(
    catalog_database: str, monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    from agent_core.adapters.persistence.database import create_engine
    from agent_core.adapters.persistence.project_tables import PostgresProjectTables
    from agent_core.domain.agents import Principal
    from agent_core.ports.project_tables import ProjectTableError
    from final_cut.catalog_store import receive

    monkeypatch.setenv("AGENT_RECORDS_ENABLED", "1")
    monkeypatch.setenv("AUTH_TENANT_ID", "catalog-test")
    monkeypatch.setenv("AUTH_PRINCIPAL_ID", "owner")
    owner = Principal(tenant_id="catalog-test", principal_id="owner")
    engine = create_engine(catalog_database)
    store = PostgresProjectTables(engine)
    key = "c" * 64
    fields = {"frames": 24}
    write = json.dumps({"table": table, "insert": [{"key": key, "fields": fields}]}).encode()
    try:
        # A receipt from the earlier receiver can already have committed its unmarked row.
        await store.write(owner, table, [{"key": key, "fields": fields}])
        await receive(write)
        after_replay = await store.read(owner, table, key=key, after=None, limit=1)
        assert after_replay["rows"] == [
            {"key": key, "revision": 1, "fields": {**fields, "verified_by_paired_mac": True}}
        ]
        with pytest.raises(ProjectTableError, match="verified"):
            await store.write(
                owner, table, [{"key": key, "expected_revision": 1, "fields": {"frames": 48}}]
            )
        with pytest.raises(ProjectTableError, match="verified"):
            await store.write(
                owner, table, [{"key": "d" * 64, "fields": {"verified_by_paired_mac": True}}]
            )
        await store.write(owner, table, [{"key": "notes", "fields": {"label": "Owner notes"}}])
        await receive(write)
        read = json.dumps({"table": table, "lookup": [key]}).encode()
        assert await receive(read) == {key: {**fields, "verified_by_paired_mac": True}}
    finally:
        await engine.dispose()


async def test_catalog_job_hands_a_reel_to_the_renderer_with_chat_closed(
    tmp_path: Path, catalog_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import shutil
    import socketserver
    import sqlite3
    import sys
    import tempfile
    import time
    from contextlib import closing
    from contextvars import copy_context
    from typing import Any

    from mcp.types import CallToolResult

    from final_cut import catalog_store, media, observations, video_tasks, worker
    from final_cut.catalog import CatalogStoppedError
    from final_cut.editor import DTD, Editor, preview_verified
    from final_cut.plan import Shot
    from final_cut.server import create_server
    from tests.unit.test_final_cut_highlight_reel import running_worker

    if shutil.which("ffmpeg") is None:
        pytest.skip("Requires the media sandbox with FFmpeg.")
    monkeypatch.setenv("AGENT_RECORDS_ENABLED", "1")
    monkeypatch.setenv("AUTH_TENANT_ID", "reel-test")
    monkeypatch.setenv("AUTH_PRINCIPAL_ID", "owner")
    test_context = copy_context()
    saved_edits = []
    rankings: list[int] = []

    def exchange(host: str, req: catalog_store.Exchange, authorize: Any) -> Any:
        with authorize():
            answer = test_context.run(
                asyncio.run, catalog_store.receive(req.model_dump_json().encode())
            )
        if req.table == "footage_edits" and req.insert:
            saved_edits.append((req.insert[0].key, len(rankings)))
            if len(saved_edits) == 1:
                # Interrupt the worker after the commit, before the receipt is published.
                raise CatalogStoppedError
            if len(saved_edits) == 2:
                raise catalog_store.CatalogRejectedError
        return answer

    monkeypatch.setattr(catalog_store, "exchange", exchange)
    folder = tmp_path / "originals"
    folder.mkdir()
    for name, pattern in (("Opening", "testsrc2"), ("Ending", "smptebars")):
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                pattern + "=size=96x64:rate=24",
                "-t",
                "2",
                "-c:v",
                "mpeg4",
                str(folder / (name + ".mov")),
            ],
            check=True,
        )
    editor = Editor(tmp_path / "private", 0, tmp_path)
    editor.catalog_host = "test-pair"
    grant = editor.select(folder, share_notes=True)["grant"]
    analyses = []
    confirmations = []

    def report(e: Editor, g: str, task: str, shot: Shot, *args: Any, **kw: Any) -> Any:
        ranges = [{"first": shot.first, "end": shot.end, "state": "usable"}]
        if kw.get("local") is None:
            analyses.append(task)
            if task == video_tasks.STABILITY:
                return {
                    "method": "local_motion_accessibility_unconfirmed",
                    "revision": video_tasks.revisions()[task],
                    "ranges": ranges,
                    "local_ranges": ranges,
                }
        else:
            assert task == video_tasks.STABILITY
            assert [(s.first, s.end, s.state) for s in kw["local"]] == [
                (shot.first, shot.end, "usable")
            ]
            confirmations.append(shot)
        return {
            "method": "subject_regions"
            if task == video_tasks.FOCUS
            else "final_cut_tags_and_local_motion",
            "revision": video_tasks.revisions()[task],
            "ranges": ranges,
        }

    monkeypatch.setattr(video_tasks, "run_range", report)
    monkeypatch.setattr(
        observations,
        "observations",
        lambda *_: {"audiovisual_observation": "A synthetic color pattern.", "transcript": []},
    )

    def rank(model: Path, reviews: list[dict[str, Any]], *args: Any) -> list[tuple[int, str]]:
        rankings.append(len(reviews))
        return [(i, "steady_composition") for i in range(len(reviews))]

    monkeypatch.setattr(observations, "rank", rank)
    if not DTD.exists():
        run = media.run
        monkeypatch.setattr(
            media,
            "run",
            lambda command, *args, **kw: (
                b"" if command[0] == "/usr/bin/xmllint" else run(command, *args, **kw)
            ),
        )
    failures = []
    from final_cut import jobs

    monkeypatch.setattr(jobs, "CATALOG_RETRY_SECONDS", 0.1, raising=False)
    from final_cut.reel import make_preview

    def preview(*args: Any, **kw: Any) -> Any:
        try:
            return make_preview(*args, **kw)
        except (CatalogStoppedError, catalog_store.CatalogRejectedError):
            raise
        except Exception as exc:
            failures.append(exc)
            raise

    monkeypatch.setattr(worker, "make_preview", preview)
    servers: list[socketserver.UnixStreamServer] = []

    class Server(socketserver.ThreadingUnixStreamServer):
        def serve_forever(self, poll_interval: float = 0.5) -> None:
            servers.append(self)
            super().serve_forever(0.01)

    monkeypatch.setattr(socketserver, "ThreadingUnixStreamServer", Server)
    original_retry = jobs.EditJobs.retry_publication
    tickets = []

    def start_picker_after_admission(queue: jobs.EditJobs, g: str, handle: str) -> Any:
        result = original_retry(queue, g, handle)
        tickets.append(editor.begin_selection(reel=True))
        return result

    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        socket = Path(directory) / "paired.sock"
        with running_worker(editor, socket, servers):
            for name in ("catalog_folder", "highlight_reel"):
                args: dict[str, Any] = {"grant": grant}
                if name == "highlight_reel":
                    args.update(seconds=3, brief="Hold the ending.")
                receipt = await create_server(socket).call_tool(name, args)
                assert isinstance(receipt, CallToolResult) and not receipt.is_error, receipt
                assert receipt.structured_content
                job = receipt.structured_content["job"]
                # No further MCP calls drive the job. A new chat reads its terminal receipt.
                deadline = time.monotonic() + 120

                repaired = False
                while time.monotonic() < deadline:
                    with closing(sqlite3.connect(editor.state / "jobs.sqlite3")) as db:
                        status = db.execute(
                            "SELECT status FROM jobs WHERE job=?", (job,)
                        ).fetchone()
                    if status[0] == "gaps":
                        assert not repaired and len(saved_edits) == 2
                        parked = await create_server(socket).call_tool(
                            "job_status", {"grant": grant, "job": job}
                        )
                        assert isinstance(parked, CallToolResult) and parked.structured_content
                        assert (
                            parked.structured_content["completed_steps"][-1]["title"]
                            == "Verified preview"
                        )
                        parked_result = parked.structured_content["result"]
                        assert preview_verified(editor.state / grant / parked_result["version"])
                        assert "_catalog_publication" not in parked_result
                        (editor.state / "editor.sock").symlink_to(socket)
                        retry_command = [
                            sys.executable,
                            "-m",
                            "final_cut.worker",
                            "retry-publication",
                            "--state",
                            str(editor.state),
                            "--grant",
                            grant,
                            "--job",
                            job,
                        ]
                        subprocess.run(retry_command, check=True, capture_output=True)
                        repaired = True
                    if status[0] in ("complete", "failed"):
                        break
                    await asyncio.sleep(0.1)
                saved = await create_server(socket).call_tool(
                    "job_status", {"grant": grant, "job": job}
                )
                assert isinstance(saved, CallToolResult) and saved.structured_content
                state = saved.structured_content
                if failures:
                    raise failures[0]
                assert state["status"] == "complete", state
                titles = [s["title"] for s in state["completed_steps"]]
                assert len(set(titles)) == len(titles)
                assert [t for t in titles if t != "Checked saved measurements"][:4] == [
                    "Scanned folder",
                    "Identified originals",
                    "Sampled footage",
                    "Checked motion and audio",
                ]
                assert titles[-1] == (
                    "Published edit" if name == "highlight_reel" else "Cataloged footage"
                )
                assert len(analyses) == 4  # A fresh cut reused the catalog-only job.
                assert state["result"]["catalog"]["described_clips"] == 2
                if name == "highlight_reel":
                    assert len(confirmations) == 2
                    details = {step["title"]: step["detail"] for step in state["completed_steps"]}
                    for title in ("Checked motion and audio", "Checked focus", "Checked stability"):
                        assert "2 restored · 0 newly measured" in details[title]
                    assert preview_verified(editor.state / grant / state["result"]["version"])
                    assert repaired
                    assert len(saved_edits) == 3 and len(set(saved_edits)) == 1
                    # A picker opened after admission cannot turn a committed reply into a refusal.
                    with monkeypatch.context() as boundary:
                        boundary.setattr(
                            jobs.EditJobs, "retry_publication", start_picker_after_admission
                        )
                        assert b"complete" in subprocess.check_output(retry_command)
                    editor.end_selection(tickets[0])
                    edit = state["result"]["catalog_edit"]
                    lookup = catalog_store.Exchange(table="footage_edits", lookup=[edit])
                    header = await catalog_store.receive(lookup.model_dump_json().encode())
                    assert header[edit]["version"] == state["result"]["version"]
                    assert "brief" not in header[edit]
                else:
                    assert "preview" not in state["result"]


async def test_optional_samples_reserve_room_for_required_catalogs(
    catalog_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut.catalog_store import receive

    monkeypatch.setenv("AGENT_RECORDS_ENABLED", "1")
    monkeypatch.setenv("AUTH_TENANT_ID", "catalog-test")
    monkeypatch.setenv("AUTH_PRINCIPAL_ID", "owner")

    async def existing_tables(*args: object) -> list[str]:
        # Five places remain and five required footage catalogs still need a table.
        return ["footage_sources", *(f"project_{i}" for i in range(122))]

    monkeypatch.setattr("agent_core.adapters.persistence.project_tables._tables", existing_tables)
    request = {
        "table": "footage_local_samples",
        "insert": [{"key": "a" * 64, "fields": {"confirmation": "pending"}}],
    }
    with pytest.raises(ValueError, match="reserved"):
        await receive(json.dumps(request).encode())
    request["table"] = "footage_quality"
    await receive(json.dumps(request).encode())
