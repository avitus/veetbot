"""The owner's writable server skill directory and its immutable catalog revisions."""

import asyncio
import fcntl
import json
import logging
import os
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath

from agent_core.domain.agents import Principal, owned_by
from agent_core.domain.errors import ConflictError, NotFoundError, SkillValidationError
from agent_core.domain.skills import (
    SKILL_NAME_PATTERN,
    AuthoringContext,
    SkillPackage,
    SkillRef,
    SkillRevision,
    SkillSource,
    SkillStatus,
)
from agent_core.ports.persistence import UnitOfWorkFactory
from agent_core.skills.package import package_from_directory

logger = logging.getLogger(__name__)


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class ManagedSkillLibrary:
    def __init__(self, root: Path, owner: Principal, uow_factory: UnitOfWorkFactory) -> None:
        self.root = root
        self.owner = owner
        self._uow_factory = uow_factory

    def _folder(self, name: str) -> Path:
        if not SKILL_NAME_PATTERN.fullmatch(name):
            raise SkillValidationError("name.grammar", "Invalid skill folder name.")
        folder = self.root / name
        if folder.is_symlink():
            raise SkillValidationError(
                "package.symlink", "A managed skill directory cannot be a symlink."
            )
        return folder

    @asynccontextmanager
    async def _locked(self) -> AsyncIterator[None]:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.root, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.02)
            await self._finish_pending()
            yield
        finally:
            os.close(fd)

    async def _finish_pending(self) -> None:
        """Complete a committed directory swap, or discard a rolled-back transaction."""
        pending = self.root / ".pending-change"
        if not pending.exists():
            return
        if pending.is_symlink() or (pending / "receipt").is_symlink():
            raise ValueError("Invalid pending skill change.")
        receipt = json.loads((pending / "receipt").read_text())
        if receipt["tenant"] != self.owner.tenant_id:
            raise ConflictError("The pending skill change belongs to a different deployment.")
        name = receipt["name"]
        target = self._folder(name)
        async with self._uow_factory() as uow:
            try:
                revision = await uow.skills.resolve(
                    self.owner.tenant_id, SkillRef(name=name, revision=receipt["revision"])
                )
            except NotFoundError:
                revision = None
        if revision is not None and self._receipt(revision) == receipt:
            staged, previous = pending / "new", pending / "previous"
            if staged.is_symlink():
                raise ValueError("Invalid staged skill directory.")
            if (
                target.exists()
                and not previous.exists()
                and (staged.exists() or revision.status is SkillStatus.ARCHIVED)
            ):
                target.rename(previous)
                _sync_directory(pending)
                _sync_directory(self.root)
            if staged.exists():
                staged.rename(target)
                _sync_directory(self.root)
                _sync_directory(pending)
        # Retire the entire journal before removing any of its recovery information.
        with tempfile.TemporaryDirectory(prefix=".finished-", dir=self.root) as temp:
            pending.rename(Path(temp) / "change")
            _sync_directory(self.root)

    @staticmethod
    def _receipt(revision: SkillRevision) -> dict[str, object]:
        return {
            "name": revision.manifest.name,
            "tenant": revision.tenant_id,
            "skill_id": str(revision.skill_id),
            "revision": revision.revision,
            "sha256": revision.content_sha256,
            "status": revision.status.value,
            "source": revision.source.value,
        }

    def _stage(self, revision: SkillRevision, package: SkillPackage | None) -> None:
        with tempfile.TemporaryDirectory(prefix=".staging-", dir=self.root) as temp:
            change = Path(temp) / "change"
            change.mkdir()
            if package is not None:
                new = change / "new"
                new.mkdir()
                for member in package.members:
                    path = PurePosixPath(member.path)
                    target = new / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with target.open("xb") as stream:
                        stream.write(member.data)
                        stream.flush()
                        os.fsync(stream.fileno())
            with (change / "receipt").open("x") as stream_receipt:
                json.dump(self._receipt(revision), stream_receipt)
                stream_receipt.flush()
                os.fsync(stream_receipt.fileno())
            for directory, _, _ in os.walk(change, topdown=False):
                _sync_directory(Path(directory))
            change.rename(self.root / ".pending-change")
            _sync_directory(self.root)

    async def chat_refs(self, principal: Principal) -> list[str]:
        """Pin the current contents of enabled folders when the owner opens a chat."""
        if not owned_by(self.owner, principal):
            async with self._uow_factory() as uow:
                return await uow.skills.enabled_for_chat(principal)
        async with self._locked():
            # A package copied directly into the library is selected on first import.
            # An existing install without --enable keeps the owner's explicit selection.
            for folder in sorted(self.root.iterdir()):
                if (
                    folder.is_symlink()
                    or not SKILL_NAME_PATTERN.fullmatch(folder.name)
                    or not folder.is_dir()
                ):
                    continue
                async with self._uow_factory() as uow:
                    try:
                        await uow.skills.resolve(
                            principal.tenant_id, SkillRef(name=folder.name, revision=1)
                        )
                    except NotFoundError:
                        try:
                            await uow.skills.install(
                                principal.tenant_id,
                                package_from_directory(folder),
                                SkillSource.MANAGED,
                                None,
                                None,
                                reuse_identical=True,
                            )
                        except (SkillValidationError, OSError):
                            logger.warning("Invalid managed skill folder %s", folder.name)
                            continue
                        await uow.skills.enable_for_chat(principal, folder.name)

            async with self._uow_factory() as uow:
                names = await uow.skills.enabled_for_chat(principal)
                refs = []
                for name in names:
                    revision = await uow.skills.resolve(principal.tenant_id, SkillRef(name=name))
                    if revision.source is not SkillSource.MANAGED:
                        refs.append(name)
                        continue
                    folder = self.root / name
                    if folder.is_dir() and not folder.is_symlink():
                        try:
                            revision = await uow.skills.install(
                                principal.tenant_id,
                                package_from_directory(folder),
                                SkillSource.MANAGED,
                                None,
                                None,
                                reuse_identical=True,
                            )
                        except (SkillValidationError, OSError):
                            logger.warning("Invalid managed skill folder %s", name)
                            continue
                        refs.append(f"{name}@{revision.revision}")
                return refs

    async def change(
        self,
        name: str,
        package: SkillPackage | None,
        *,
        expected: int | None,
        author: AuthoringContext | None,
        enable: bool,
    ) -> SkillRevision:
        """Serialize an install, author edit or archive with every other library reader."""
        if package is not None:
            if package.directory_name != name:
                raise ValueError("The package must match the managed directory name.")
            paths = {PurePosixPath(member.path) for member in package.members}
            for member in package.members:
                path = PurePosixPath(member.path)
                if (
                    member.kind != "file"
                    or not path.parts
                    or path.is_absolute()
                    or ".." in path.parts
                    or ".git" in (part.casefold() for part in path.parts)
                    or member.path != str(path)
                    or any(parent in paths for parent in path.parents)
                ):
                    raise SkillValidationError("package.path", "Invalid managed skill member path.")
        tenant = self.owner.tenant_id
        async with self._locked():
            if author is not None and expected is not None:
                # A lost tool result can be retried even after a later edit or archive.
                number = expected if package is None else expected + 1
                async with self._uow_factory() as uow:
                    try:
                        prior = await uow.skills.resolve(
                            tenant, SkillRef(name=name, revision=number)
                        )
                    except NotFoundError:
                        prior = None
                if prior is not None:
                    invocation = (
                        prior.archived_by_invocation_id
                        if package is None
                        else prior.authored_by_invocation_id
                    )
                    key = (
                        prior.archive_idempotency_key
                        if package is None
                        else prior.authoring_idempotency_key
                    )
                    if invocation == author.invocation_id and key == author.idempotency_key:
                        return prior
            folder = self._folder(name)
            if folder.exists():
                # Record a manual edit before comparing the revision the owner approved.
                if next(folder.rglob(".git"), None) is not None:
                    raise ConflictError("A Git checkout cannot be replaced as a managed skill.")
                async with self._uow_factory() as uow:
                    await uow.skills.install(
                        tenant,
                        package_from_directory(folder),
                        SkillSource.MANAGED,
                        None,
                        None,
                        reuse_identical=True,
                    )
            elif expected and author is not None:
                raise ConflictError("The managed skill folder was removed.")
            async with self._uow_factory() as uow:
                if package is None:
                    if expected is None:
                        raise ValueError("Archiving requires a revision.")
                    current = await uow.skills.resolve(
                        tenant, SkillRef(name=name, revision=expected)
                    )
                    if current.source is not SkillSource.MANAGED:
                        raise ConflictError("Only a managed skill may be archived here.")
                    revision = await uow.skills.archive(tenant, name, expected, author)
                    await uow.skills.disable_for_chat(self.owner, name)
                else:
                    revision = await uow.skills.install(
                        tenant,
                        package,
                        SkillSource.MANAGED,
                        expected,
                        author,
                        reuse_identical=author is None,
                    )
                    if enable:
                        await uow.skills.enable_for_chat(self.owner, name)
                self._stage(revision, package)
            await self._finish_pending()
            return revision
