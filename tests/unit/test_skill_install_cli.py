"""Operator installation through the CLI and the new-chat catalog."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from typer.testing import CliRunner

import agent_core.cli.main as cli
from agent_core.bootstrap import Composition, build
from agent_core.domain.skills import SkillRef, SkillSource
from tests.integration.m2_support import memory_settings


def test_install_enable_and_update_shared_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    folder = tmp_path / "weekly-review"
    folder.mkdir()
    markdown = folder / "SKILL.md"
    manifest = "---\nname: weekly-review\nversion: 1.0.0\ndescription: Review.\n---\n"
    markdown.write_text(manifest + "Summarize the week.")
    runner = CliRunner()
    with asyncio.Runner() as loop:
        manager = build(settings=memory_settings(), storage="memory")
        app = loop.run(manager.__aenter__())

        @asynccontextmanager
        async def reuse(**_: object) -> AsyncIterator[Composition]:
            yield app

        monkeypatch.setattr(cli, "build", reuse)

        def install(*options: str) -> int:
            result = runner.invoke(cli.app, ["skill", "install", str(folder), *options])
            assert result.exit_code == 0, result.output
            return int(json.loads(result.stdout)["revision"])

        async def new_pins() -> list[int]:
            session = await app.services.sessions.create(app.principal, "general", {})
            return [pin.revision for pin in app.skill_catalogs.current(session.id).pins]

        try:
            assert install() == 1
            assert loop.run(new_pins()) == []
            assert install("--enable") == install("--enable") == 1
            old = loop.run(app.services.sessions.create(app.principal, "general", {}))
            assert [p.revision for p in app.skill_catalogs.current(old.id).pins] == [1]
            markdown.write_text(manifest + "Summarize decisions and open questions.")
            assert install() == 2
            assert loop.run(new_pins()) == [2]
            assert [p.revision for p in app.skill_catalogs.current(old.id).pins] == [1]

            async def check_package() -> None:
                async with app.uow_factory() as uow:
                    skill = await uow.skills.resolve(
                        app.principal.tenant_id, SkillRef(name=folder.name)
                    )
                    assert skill.source is SkillSource.OPERATOR

            loop.run(check_package())
        finally:
            loop.run(manager.__aexit__(None, None, None))


@pytest.mark.parametrize("failure", ["invalid", "unauthorized", "source-conflict"])
def test_rejected_install_leaves_catalog_empty(
    failure: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    folder = tmp_path / "weekly-review"
    folder.mkdir()
    (folder / "SKILL.md").write_text(
        "---\nname: weekly-review\nversion: 1.0.0\ndescription: Review.\n---\nSummarize."
    )
    if failure == "invalid":
        (folder / "alias").symlink_to(folder / "SKILL.md")

    @asynccontextmanager
    async def seeded(**_: object) -> AsyncIterator[Composition]:
        from agent_core.skills.package import package_from_directory

        async with build(settings=memory_settings(), storage="memory") as app:
            if failure == "unauthorized":
                app.principal.scopes.discard("skill.write")
            if failure == "source-conflict":
                async with app.uow_factory() as uow:
                    await uow.skills.install(
                        app.principal.tenant_id,
                        package_from_directory(folder),
                        SkillSource.BUILTIN,
                        None,
                        None,
                    )
            try:
                yield app
            finally:
                await check_empty(app)

    async def check_empty(app: Composition) -> None:
        session = await app.services.sessions.create(app.principal, "general", {})
        assert not app.skill_catalogs.current(session.id).pins
        async with app.uow_factory() as uow:
            revisions = await uow.skills.list_active(app.principal.tenant_id, 8)
            assert [row.source for row in revisions] == (
                [SkillSource.BUILTIN] if failure == "source-conflict" else []
            )

    monkeypatch.setattr(cli, "build", seeded)
    result = CliRunner().invoke(cli.app, ["skill", "install", str(folder), "--enable"])
    assert result.exit_code == 1, result.output
    assert not result.stdout
    assert {"invalid": "symlink", "unauthorized": "skill.write", "source-conflict": "source"}[
        failure
    ] in result.stderr
