"""Operator installs persist across CLI invocations and running API sessions."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest
from typer.testing import CliRunner

import agent_core.bootstrap as bootstrap
from agent_core.bootstrap import build
from agent_core.cli.main import app
from agent_core.domain.errors import NotFoundError
from tests.integration.m2_support import database_settings

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("managed", [False, True])
async def test_install_into_running_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, managed: bool
) -> None:
    settings = replace(
        database_settings(),
        artifact_root=tmp_path / "archives",
        managed_skills_root=tmp_path / "library" if managed else None,
    )
    monkeypatch.setattr(bootstrap, "load_settings", lambda: settings)
    folder = tmp_path / "weekly-review"
    folder.mkdir()
    (folder / "SKILL.md").write_text(
        "---\nname: weekly-review\nversion: 1.0.0\ndescription: Review.\n---\nRead notes."
    )
    reference = folder / "notes.txt"
    reference.write_text("First notes.")

    def install() -> int:
        result = CliRunner().invoke(app, ["skill", "install", str(folder), "--enable"])
        assert result.exit_code == 0, (result.output, result.exception)
        return int(json.loads(result.stdout)["revision"])

    async with build(settings=settings, storage="postgres") as server:
        owner = server.principal
        other = owner.model_copy(update={"principal_id": "someone-else"})
        assert await asyncio.to_thread(install) == 1

        def create_cli_session() -> UUID:
            result = CliRunner().invoke(app, ["session", "create"])
            assert result.exit_code == 0, (result.output, result.exception)
            return UUID(result.stdout.strip())

        cli_session = await asyncio.to_thread(create_cli_session)
        body, _ = await server.skill_catalogs.load(
            cli_session, owner, folder.name, "notes.txt", (), frozenset()
        )
        assert body.content == "First notes."
        initial = await server.services.sessions.create(owner, "general", {})
        assert [p.revision for p in server.skill_catalogs.current(initial.id).pins] == [1]
        assert await asyncio.to_thread(install) == 1
        reference.write_text("Second notes.")
        concurrent = await asyncio.gather(
            server.install_skill(folder, enable=True), server.install_skill(folder, enable=True)
        )
        assert [row["revision"] for row in concurrent] == [2, 2]
        assert await asyncio.to_thread(install) == 2
        latest = await server.services.sessions.create(owner, "general", {})
        assert [p.revision for p in server.skill_catalogs.current(latest.id).pins] == [2]
        other_chat = await server.services.sessions.create(other, "general", {})
        assert not server.skill_catalogs.current(other_chat.id).pins
        with pytest.raises(NotFoundError):
            await server.services.sessions.create(other, str(latest.agent_id), {})

    async with build(settings=settings, storage="postgres") as restarted:
        body, _ = await restarted.skill_catalogs.load(
            initial.id, owner, folder.name, "notes.txt", (), frozenset()
        )
        assert body.content == "First notes."


async def test_downgrade_preserves_saved_chat_skill_selection(tmp_path: Path) -> None:
    from tests.integration.test_cockpit_store_postgres_m35 import _alembic

    settings = replace(database_settings(), artifact_root=tmp_path / "archives")
    folder = tmp_path / "weekly-review"
    folder.mkdir()
    (folder / "SKILL.md").write_text(
        "---\nname: weekly-review\nversion: 1.0.0\ndescription: Review.\n---\nRead notes."
    )
    async with build(settings=settings, storage="postgres") as app:
        await app.install_skill(folder, enable=True)
        try:
            with pytest.raises(RuntimeError, match="saved chat skill selections"):
                _alembic("downgrade", "b4e8c1a7d924")
        finally:
            _alembic("upgrade", "head")
        async with app.uow_factory() as uow:
            assert await uow.skills.enabled_for_chat(app.principal) == ["weekly-review"]
