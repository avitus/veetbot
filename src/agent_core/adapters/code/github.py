"""Veetbot's pull request proposals through the GitHub App (ADR-0281).

Only the maintenance role holds the App's private key. A proposal creates new
Git objects, one new `veetbot/` branch and one pull request to `dev`. The adapter
keeps the separately authorized repair ref update out of the PR path. A bad draft is
refused before any request. A retry after a lost response recognizes its own
branch by the commit trailer and refuses a branch it did not write.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from uuid import UUID

import httpx

from agent_core.adapters.cockpit.github import GITHUB_API_URL, GitHubAppTokens
from agent_core.domain.code import (
    BASE_BRANCH,
    BRANCH_PREFIX,
    REPAIR_BRANCH,
    CodeDraft,
    CodeProposal,
    CodeReceipt,
    RepairProof,
    draft_digest,
    path_is_protected,
    repair_commit_message,
)
from agent_core.domain.errors import ConflictError
from agent_core.ports.cockpit import WidgetRepositoryUnavailableError
from agent_core.ports.code import (
    EquivalentRepairError,
    PublishedRepairChangedError,
    RepairRefRejectedError,
)

DRAFT_TRAILER = "Veetbot-Code-Draft"
_REPOSITORY = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$")
_BRANCH_TAIL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*")
# Only hexadecimal: `GET /commits/dev` would resolve a branch name as a base.
_BASE_REVISION = re.compile(r"[0-9a-f]{7,40}")
_EXECUTABLE = "100755"
_REGULAR = "100644"


class CodeProposalRefusedError(ConflictError):
    """The draft or the branch it names may not be published; no retry changes that."""

    def __init__(self, message: str) -> None:
        super().__init__(message, reason="code_proposal_refused")


class _CaseHistoryError(CodeProposalRefusedError):
    """The case path has history without a matching publication receipt."""


def _branch_allowed(branch: str) -> bool:
    """Whether a branch sits under the Veetbot prefix and is a valid ref name."""
    if not branch.startswith(BRANCH_PREFIX) or ".." in branch:
        return False
    tail = branch.removeprefix(BRANCH_PREFIX)
    named = f"{tail}/"
    return _BRANCH_TAIL.fullmatch(tail) is not None and ".lock/" not in named and "./" not in named


def _path_allowed(path: str) -> bool:
    """A plain repository path outside what decides credentials or platform rules.

    Lowercased because the owner's Mac folds case, and with a trailing slash so
    a file named exactly like a protected directory is refused too.
    """

    if not path.isprintable() or path.startswith("/") or "\\" in path or ".." in path:
        return False
    if any(part in {"", "."} or part.lower() == ".git" for part in path.split("/")):
        return False
    return not path_is_protected(f"{path.lower()}/")


def _blob_id(content: str) -> str:
    data = content.encode("utf-8")
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()


def _checked_proposal(draft: CodeDraft) -> CodeProposal:
    """Everything that can be refused without asking GitHub."""

    proposal = draft.proposal
    if proposal is None:
        raise CodeProposalRefusedError("The draft has no approved proposal.")
    if not draft.files:
        raise CodeProposalRefusedError("The draft changes nothing.")
    if not _branch_allowed(proposal.branch):
        raise CodeProposalRefusedError(f"A proposal branch is a new {BRANCH_PREFIX} branch.")
    if not all(_path_allowed(path) for path in draft.files):
        raise CodeProposalRefusedError("The draft names a protected or unsafe path.")
    if _BASE_REVISION.fullmatch(draft.base_revision) is None:
        raise CodeProposalRefusedError("The draft's base is not a commit id.")
    # One line, so a title cannot forge the trailer that identifies a branch.
    if len(proposal.title.splitlines()) != 1:
        raise CodeProposalRefusedError("A proposal title is one line.")
    return proposal


def _commit_message(title: str, draft_id: UUID) -> str:
    return f"{title}\n\n{DRAFT_TRAILER}: {draft_id}"


def _carries_trailer(message: str, draft_id: UUID) -> bool:
    return message.rstrip().rsplit("\n", 1)[-1] == f"{DRAFT_TRAILER}: {draft_id}"


class GitHubCodeProposals:
    """The `CodeProposalPublisher` port over one repository."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        tokens: GitHubAppTokens,
        *,
        repository: str,
        api_url: str = GITHUB_API_URL,
    ) -> None:
        """Bind the GitHub client to its configured credentials and repository."""
        if not _REPOSITORY.fullmatch(repository):
            raise ValueError("the proposal repository is owner/name")
        self._client = client
        self._tokens = tokens
        self._owner = repository.split("/", 1)[0]
        self._repo_url = f"{api_url.rstrip('/')}/repos/{repository}"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: object = None,
        params: Mapping[str, str | int] | None = None,
        accept: tuple[int, ...] = (200,),
        before_send: Callable[[], Awaitable[None]] | None = None,
    ) -> httpx.Response:
        """Send one repository request, replacing a rejected token once."""
        for attempt in range(2):
            token = await self._tokens.token()
            if before_send is not None:
                await before_send()
            try:
                response = await self._client.request(
                    method,
                    f"{self._repo_url}{path}",
                    json=json_body,
                    params=params,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                )
            except httpx.HTTPError as error:
                raise WidgetRepositoryUnavailableError(
                    f"GitHub did not answer {method} {path}"
                ) from error
            if response.status_code == 401 and attempt == 0:
                self._tokens.invalidate()
                if before_send is None:
                    continue
            if response.status_code in accept:
                return response
            if before_send is not None and response.status_code in (
                400,
                401,
                403,
                404,
                409,
                422,
                429,
            ):
                raise RepairRefRejectedError(
                    f"GitHub rejected the ref request ({response.status_code})."
                )
            raise WidgetRepositoryUnavailableError(
                f"GitHub answered {response.status_code} to {method} {path}"
            )
        raise WidgetRepositoryUnavailableError("GitHub rejected a fresh installation token")

    async def publish(self, draft: CodeDraft) -> CodeReceipt:
        """Open the draft's pull request, or find the one an earlier attempt opened."""
        proposal = _checked_proposal(draft)
        commit_sha = await self._own_head(draft.id, proposal.branch)
        if commit_sha is None:
            commit_sha = await self._create_branch(draft, proposal)
        pull = await self._open_pull(proposal)
        return CodeReceipt(
            commit_sha=commit_sha,
            pull_number=int(pull["number"]),
            pull_url=str(pull["html_url"]),
        )

    async def push_repair(
        self,
        draft: CodeDraft,
        proof: RepairProof,
        authorize: Callable[[str | None], Awaitable[None]] | None = None,
    ) -> str:
        """Append only the verified paths to the owner-designated review branch."""
        case_id = proof.case_id
        test = f"tests/unit/test_incident_{case_id.hex}.py"
        sources = set(draft.files) - {test}
        if (
            not draft.proposal
            or draft.proposal.branch != REPAIR_BRANCH
            or draft.slug != f"repair-{case_id.hex}"
            or test not in draft.files
            or len(sources) != 1
            or not next(iter(sources)).startswith("src/agent_core/")
            or not _BASE_REVISION.fullmatch(draft.base_revision)
            or any(not _path_allowed(p) or body is None for p, body in draft.files.items())
        ):
            raise CodeProposalRefusedError("Invalid incident repair.")
        ref = await self._request("GET", f"/git/ref/heads/{REPAIR_BRANCH}", accept=(200, 404))
        exists = ref.status_code == 200
        prior_case = False
        if exists:
            try:
                landed = await self._landed_repair(draft, proof, ref.json()["object"]["sha"])
            except _CaseHistoryError:
                # Allow read-only recognition at exactly this path. Never write it again.
                prior_case = True
            else:
                if landed:
                    return landed
        base = (await self._request("GET", f"/commits/{draft.base_revision}")).json()
        if not base["sha"].startswith(draft.base_revision):
            raise CodeProposalRefusedError("GitHub resolved another release.")
        parent = ref.json()["object"]["sha"] if exists else base["sha"]
        base_tree = base["commit"]["tree"]["sha"]
        head_tree = (
            base_tree
            if parent == base["sha"]
            else (await self._request("GET", f"/git/commits/{parent}")).json()["tree"]["sha"]
        )
        original = await self._listing(base_tree)
        current = original if head_tree == base_tree else await self._listing(head_tree)
        source = next(iter(sources))
        if test in original or original.get(source, {}).get("mode") not in (_REGULAR, _EXECUTABLE):
            raise CodeProposalRefusedError("The regression or source differs from its release.")
        # Compare both Git blobs. A prior incident can have a different case ID.
        # Never let an equivalent source excuse a collision at this case's path.
        present = current.get(source, {})
        regression = _blob_id(draft.files[test] or "")
        if (
            present.get("type") == "blob"
            and present.get("mode") == original[source]["mode"]
            and present.get("sha") == _blob_id(draft.files[source] or "")
            and present["sha"] != original[source]["sha"]
            and any(
                (
                    path == test
                    if prior_case or test in current
                    else re.fullmatch(r"tests/unit/test_incident_[0-9a-f]{32}\.py", path)
                )
                and item.get("mode") == _REGULAR
                and item.get("type") == "blob"
                and item.get("sha") == regression
                for path, item in current.items()
            )
        ):
            raise EquivalentRepairError(parent)
        if prior_case:
            raise CodeProposalRefusedError("The review branch already has history for this case.")
        for path in draft.files:
            if current.get(path) != original.get(path):
                raise CodeProposalRefusedError("A tested path changed on the review branch.")
            parts = path.split("/")
            for depth in range(1, len(parts)):
                ancestor = current.get("/".join(parts[:depth]))
                if ancestor is not None and ancestor["type"] != "tree":
                    raise CodeProposalRefusedError(
                        "A parent directory changed on the review branch."
                    )
        entries = [
            {
                "path": path,
                "type": "blob",
                "mode": current.get(path, {}).get("mode", _REGULAR),
                "content": body,
            }
            for path, body in sorted(draft.files.items())
        ]
        if authorize is not None:
            await authorize(None)  # Authorize transferring this screened tree and its commit.
        tree = await self._request(
            "POST", "/git/trees", json_body={"base_tree": head_tree, "tree": entries}, accept=(201,)
        )
        commit = await self._request(
            "POST",
            "/git/commits",
            json_body={
                "message": repair_commit_message(draft, proof, source),
                "tree": tree.json()["sha"],
                "parents": [parent],
            },
            accept=(201,),
        )
        sha = str(commit.json()["sha"])
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise WidgetRepositoryUnavailableError("GitHub returned an invalid prepared commit.")

        async def reserve() -> None:
            if authorize is not None:
                await authorize(sha)

        if exists:
            await self._request(
                "PATCH",
                f"/git/refs/heads/{REPAIR_BRANCH}",
                json_body={"sha": sha, "force": False},
                before_send=reserve if authorize is not None else None,
            )
        else:
            await self._request(
                "POST",
                "/git/refs",
                json_body={"ref": f"refs/heads/{REPAIR_BRANCH}", "sha": sha},
                accept=(201,),
                before_send=reserve if authorize is not None else None,
            )
        # The ref response alone does not establish what a reviewer can see.
        # Once reserved, a failed read-back may only trigger reconciliation.
        try:
            confirmed = await self.reconcile_repair(draft, proof)
        except _CaseHistoryError as exc:
            raise WidgetRepositoryUnavailableError("Could not confirm the repair commit.") from exc
        if confirmed != sha:
            raise WidgetRepositoryUnavailableError("Could not confirm the repair commit.")
        return sha

    async def reconcile_repair(self, draft: CodeDraft, proof: RepairProof) -> str | None:
        """Read only the public branch and its case-specific commit history."""
        ref = await self._request("GET", f"/git/ref/heads/{REPAIR_BRANCH}", accept=(200, 404))
        if ref.status_code == 404:
            return None
        return await self._landed_repair(draft, proof, ref.json()["object"]["sha"])

    async def _landed_repair(self, draft: CodeDraft, proof: RepairProof, head: str) -> str | None:
        test = f"tests/unit/test_incident_{proof.case_id.hex}.py"
        trailer = f"Veetbot-Repair: {proof.case_id} {draft_digest(draft)}"
        page = 1
        while True:
            response = await self._request(
                "GET", "/commits", params={"sha": head, "path": test, "per_page": 100, "page": page}
            )
            history = response.json()
            for entry in history:
                if not entry["commit"]["message"].rstrip().endswith("\n" + trailer):
                    continue
                published = await self._listing(entry["commit"]["tree"]["sha"])
                if not all(
                    body is not None and published.get(path, {}).get("sha") == _blob_id(body)
                    for path, body in draft.files.items()
                ):
                    continue
                sha = str(entry["sha"])
                if head != sha:
                    commit = (await self._request("GET", f"/git/commits/{head}")).json()
                    current = await self._listing(commit["tree"]["sha"])
                    if any(current.get(path) != published[path] for path in draft.files):
                        raise PublishedRepairChangedError(sha)
                return sha
            if page == 1 and not history:
                return None
            if len(history) < 100:
                raise _CaseHistoryError("The review branch already has history for this case.")
            page += 1

    async def _listing(self, tree_sha: str) -> dict[str, dict[str, Any]]:
        listing = await self._request("GET", f"/git/trees/{tree_sha}", params={"recursive": "1"})
        body = listing.json()
        if body.get("truncated"):
            raise WidgetRepositoryUnavailableError("the tree is too large to list")
        return {item["path"]: item for item in body["tree"]}

    async def _own_head(self, draft_id: UUID, branch: str) -> str | None:
        """The branch's head if this draft wrote it, None if the branch is free."""
        ref = await self._request("GET", f"/git/ref/heads/{branch}", accept=(200, 404))
        if ref.status_code == 404:
            return None
        sha = str(ref.json()["object"]["sha"])
        commit = await self._request("GET", f"/git/commits/{sha}")
        if not _carries_trailer(str(commit.json()["message"]), draft_id):
            raise CodeProposalRefusedError("The branch already exists and is not this draft's.")
        return sha

    async def _create_branch(self, draft: CodeDraft, proposal: CodeProposal) -> str:
        """Commit the draft on the release's base and create its new branch."""
        base = await self._request("GET", f"/commits/{draft.base_revision}")
        body = base.json()
        base_sha = str(body["sha"])
        if not base_sha.startswith(draft.base_revision):
            raise CodeProposalRefusedError("GitHub resolved the draft's base to another commit.")
        tree_sha = str(body["commit"]["tree"]["sha"])
        tree = await self._request(
            "POST",
            "/git/trees",
            json_body={"base_tree": tree_sha, "tree": await self._entries(draft, tree_sha)},
            accept=(201,),
        )
        commit = await self._request(
            "POST",
            "/git/commits",
            json_body={
                "message": _commit_message(proposal.title, draft.id),
                "tree": tree.json()["sha"],
                "parents": [base_sha],
            },
            accept=(201,),
        )
        sha = str(commit.json()["sha"])
        created = await self._request(
            "POST",
            "/git/refs",
            json_body={"ref": f"refs/heads/{proposal.branch}", "sha": sha},
            accept=(201, 422),
        )
        if created.status_code == 201:
            return sha
        # A concurrent attempt may have won; anything else on the branch is refused.
        head = await self._own_head(draft.id, proposal.branch)
        if head is None:
            raise WidgetRepositoryUnavailableError("GitHub answered 422 to POST /git/refs")
        return head

    async def _entries(self, draft: CodeDraft, tree_sha: str) -> list[dict[str, Any]]:
        """Tree entries for what the draft really changes, keeping an executable bit.

        GitHub answers 422 to a null sha for a path the base lacks, and such a
        delete is already satisfied, so it is not sent.
        """

        listing = await self._listing(tree_sha)
        modes = {path: item["mode"] for path, item in listing.items()}
        entries: list[dict[str, Any]] = []
        for path, content in sorted(draft.files.items()):
            if content is not None:
                blob = await self._request(
                    "POST",
                    "/git/blobs",
                    json_body={"content": content, "encoding": "utf-8"},
                    accept=(201,),
                )
                mode = _EXECUTABLE if modes.get(path) == _EXECUTABLE else _REGULAR
                sha: str | None = str(blob.json()["sha"])
                entries.append({"path": path, "mode": mode, "type": "blob", "sha": sha})
            elif path in modes:
                entries.append({"path": path, "mode": _REGULAR, "type": "blob", "sha": None})
        if not entries:
            raise CodeProposalRefusedError("The draft changes nothing on its base.")
        return entries

    async def _find_pull(self, branch: str) -> dict[str, Any] | None:
        """The open pull request from this branch to the base branch, if any."""
        response = await self._request(
            "GET",
            "/pulls",
            params={"head": f"{self._owner}:{branch}", "base": BASE_BRANCH, "state": "open"},
        )
        found = response.json()
        return dict(found[0]) if found else None

    async def _open_pull(self, proposal: CodeProposal) -> dict[str, Any]:
        """Return the branch's pull request, opening it only when none exists."""
        existing = await self._find_pull(proposal.branch)
        if existing is not None:
            return existing
        created = await self._request(
            "POST",
            "/pulls",
            json_body={
                "title": proposal.title,
                "body": proposal.body,
                "head": proposal.branch,
                "base": BASE_BRANCH,
            },
            accept=(201, 422),
        )
        if created.status_code == 201:
            return dict(created.json())
        # A concurrent attempt may have opened it. Otherwise the 422 is the answer.
        existing = await self._find_pull(proposal.branch)
        if existing is None:
            raise WidgetRepositoryUnavailableError("GitHub answered 422 to POST /pulls")
        return existing
