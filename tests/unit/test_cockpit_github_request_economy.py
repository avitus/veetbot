"""A widget write asks GitHub for its parent commit once.

A commit's tree never changes, so the tree a write lists to find the files it
replaces is the tree its new commit is based on. Each publication is a series
of sequential requests to one remote; reading the same commit twice only adds
a round trip.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import UUID

import httpx
import pytest

from agent_core.adapters.cockpit.github import GitHubAppTokens, GitHubWidgetRepository
from agent_core.adapters.determinism import FixedClock
from agent_core.domain.cockpit import widget_commit_message
from tests.contract.fake_github import (
    APP_ID,
    INSTALLATION_ID,
    NAME,
    OWNER,
    FakeGitHubRemote,
    app_private_key,
)

REVISION = UUID("00000000-0000-0000-0000-00000000c0de")
FILES = {"widget.json": "{}", "widget.tsx": "export default () => null;"}


@pytest.fixture
async def wired() -> AsyncIterator[tuple[FakeGitHubRemote, GitHubWidgetRepository]]:
    key = app_private_key()
    clock = FixedClock(datetime(2026, 10, 23, 18, 0, tzinfo=UTC))
    remote = FakeGitHubRemote(private_key_pem=key, now=clock.now)
    async with httpx.AsyncClient(transport=remote.transport()) as client:
        tokens = GitHubAppTokens(
            client,
            app_id=APP_ID,
            installation_id=INSTALLATION_ID,
            private_key_pem=key,
            clock=clock,
        )
        yield remote, GitHubWidgetRepository(client, tokens, repository=f"{OWNER}/{NAME}")


def _commit_reads(remote: FakeGitHubRemote, since: int, sha: str) -> int:
    path = f"/repos/{OWNER}/{NAME}/git/commits/{sha}"
    return sum(
        1 for request in remote.requests[since:] if request.method == "GET" and request.path == path
    )


async def test_a_write_and_a_removal_each_read_their_parent_commit_once(
    wired: tuple[FakeGitHubRemote, GitHubWidgetRepository],
) -> None:
    remote, repository = wired
    root = await repository.ensure_branch()

    before = len(remote.requests)
    head = await repository.write_widget(
        "weather",
        FILES,
        parent_sha=root,
        message=widget_commit_message("create", "weather", REVISION),
    )
    assert _commit_reads(remote, before, root) == 1

    before = len(remote.requests)
    removed = await repository.remove_widget(
        "weather", parent_sha=head, message=widget_commit_message("delete", "weather", REVISION)
    )
    assert _commit_reads(remote, before, head) == 1

    # The result is unchanged: the write landed its files and the removal took them away.
    assert await repository.read_widget("weather", at=head) == FILES
    assert await repository.read_widget("weather", at=removed) is None
    assert await repository.head() == removed
