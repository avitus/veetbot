"""Milestone 6 structural gates for the isolated execution boundary."""

from __future__ import annotations

import ast
import asyncio
import inspect
import sys
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import get_args, get_type_hints
from uuid import UUID

import pytest

from agent_core.adapters.artifacts.filesystem import artifact_storage_key
from agent_core.adapters.determinism import FixedClock, SequenceIdFactory
from agent_core.adapters.execution import docker as docker_adapter
from agent_core.adapters.execution.docker import DockerExecutionEnvironment
from agent_core.adapters.execution.fake import FakeExecutionEnvironment, fake_image_digest
from agent_core.domain.errors import ExecutionUnavailable
from agent_core.domain.execution import (
    EgressPolicy,
    EnvironmentHandle,
    EnvironmentSpec,
    ExecutionResult,
    FileChange,
    ResourceLimits,
)
from agent_core.domain.tools import ToolFailureKind
from agent_core.execution.egress_core import address_is_public
from agent_core.execution.environment import build_sandbox_environment
from agent_core.execution.manager import SandboxManager
from agent_core.ports.execution import WorkspaceHandle
from agent_core.tools.sandbox_run_command import SandboxRunCommandTool
from tests.contract.support import tool_context

ROOT = Path(__file__).resolve().parents[2]


def _docker_workspace(clock: FixedClock) -> WorkspaceHandle:
    adapter = DockerExecutionEnvironment(clock, SequenceIdFactory())
    run_id = UUID(int=93)
    handle = EnvironmentHandle(
        "environment",
        "tenant-a",
        run_id,
        1,
        clock.now(),
        clock.now() + timedelta(minutes=1),
    )
    adapter._states[handle.environment_id] = docker_adapter._DockerState(
        EnvironmentSpec(
            "tenant-a",
            run_id,
            1,
            "sha256:" + "0" * 64,
            ResourceLimits(1000, 64 * 1024 * 1024, 32, 1024 * 1024, 100, 30),
            EgressPolicy(),
            {},
        ),
        "container",
        "volume",
    )
    return adapter.workspace(handle)


def test_no_runtime_in_worker() -> None:
    forbidden_import_roots = {"docker", "firecracker", "kubernetes", "libvirt", "subprocess"}
    forbidden_call_prefixes = (
        "asyncio.create_subprocess_",
        "os.exec",
        "os.fork",
        "os.popen",
        "os.posix_spawn",
        "os.spawn",
        "os.system",
        "subprocess.",
    )
    findings: list[str] = []
    for package in ("runtime", "tools"):
        for path in (ROOT / "src" / "agent_core" / package).rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            aliases: dict[str, set[str]] = {}
            for statement in ast.walk(tree):
                if isinstance(statement, ast.Import):
                    for alias in statement.names:
                        aliases.setdefault(alias.asname or alias.name.split(".", 1)[0], set()).add(
                            alias.name
                        )
                elif isinstance(statement, ast.ImportFrom):
                    for alias in statement.names:
                        aliases.setdefault(alias.asname or alias.name, set()).add(
                            f"{statement.module or ''}.{alias.name}"
                        )

            def qualified(node: ast.expr, current_aliases: dict[str, set[str]]) -> set[str]:
                if isinstance(node, ast.Name):
                    return current_aliases.get(node.id, {node.id})
                if isinstance(node, ast.Attribute):
                    return {
                        f"{prefix}.{node.attr}" for prefix in qualified(node.value, current_aliases)
                    }
                return {ast.unparse(node)}

            for candidate in ast.walk(tree):
                if isinstance(candidate, (ast.Import, ast.ImportFrom)):
                    modules = (
                        [alias.name for alias in candidate.names]
                        if isinstance(candidate, ast.Import)
                        else [candidate.module or ""]
                    )
                    if any(module.split(".", 1)[0] in forbidden_import_roots for module in modules):
                        findings.append(f"{path}:{candidate.lineno}: runtime import")
                if isinstance(candidate, ast.Call):
                    targets = qualified(candidate.func, aliases)
                    if any(target.startswith(forbidden_call_prefixes) for target in targets):
                        findings.append(f"{path}:{candidate.lineno}: runtime process spawn")
    assert findings == []


async def test_sandbox_command_uses_the_configured_hard_output_ceiling() -> None:
    clock = FixedClock(datetime(2026, 1, 1, tzinfo=UTC))
    adapter = FakeExecutionEnvironment(clock, SequenceIdFactory())
    limits = ResourceLimits(1000, 64 * 1024 * 1024, 32, 1024 * 1024, 100, 30)
    manager = SandboxManager(adapter, image_digest=fake_image_digest(), limits=limits)
    context = replace(
        tool_context(),
        maximum_output_bytes=1024,
        workspace=manager.for_run("tenant-a", UUID(int=94), 1),
    )

    result = await SandboxRunCommandTool(manager, hard_ceiling_multiplier=3).execute(
        {"command": ["true"]}, context
    )

    assert result.ok is True
    assert adapter.commands[-1][1].maximum_output_bytes == 3 * 1024
    await manager.close()


async def test_sandbox_command_reports_execution_service_unavailability_as_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FixedClock(datetime(2026, 1, 1, tzinfo=UTC))
    adapter = FakeExecutionEnvironment(clock, SequenceIdFactory())
    limits = ResourceLimits(1000, 64 * 1024 * 1024, 32, 1024 * 1024, 100, 30)
    manager = SandboxManager(adapter, image_digest=fake_image_digest(), limits=limits)

    async def unavailable(*_args: object, **_kwargs: object) -> ExecutionResult:
        raise ExecutionUnavailable("container runtime operation failed")

    monkeypatch.setattr(manager, "execute_for", unavailable)

    run_id = UUID(int=95)
    context = replace(
        tool_context(),
        run_id=run_id,
        workspace=manager.for_run("tenant-a", run_id, 1),
    )

    result = await SandboxRunCommandTool(manager).execute(
        {"command": ["python", "-c", "print(5050)"]}, context
    )

    assert result.ok is False
    assert result.failure is not None
    assert result.failure.kind is ToolFailureKind.TRANSPORT
    assert result.failure.reason_code == "tool.server_unreachable"
    assert result.failure.retryable is True
    assert "container runtime operation failed" not in result.failure.detail
    await manager.close()


def test_spec_has_no_host_path() -> None:
    def contains_host_path(annotation: object) -> bool:
        if annotation is Path:
            return True
        return any(contains_host_path(item) for item in get_args(annotation))

    for value_type in (EnvironmentSpec, EnvironmentHandle, ExecutionResult, FileChange):
        hints = get_type_hints(value_type)
        annotations = {field.name: hints[field.name] for field in fields(value_type)}
        assert not {
            name: annotation
            for name, annotation in annotations.items()
            if contains_host_path(annotation)
        }
        assert all("host_path" not in name and "container_id" not in name for name in annotations)


def test_artifact_key_opaque() -> None:
    assert tuple(inspect.signature(artifact_storage_key).parameters) == (
        "tenant_id",
        "artifact_id",
    )
    tree = ast.parse(inspect.getsource(artifact_storage_key))
    referenced = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    assert "filename" not in referenced
    assert "media_type" not in referenced
    assert "metadata" not in referenced


def test_secret_like_passthrough_names_fail_closed() -> None:
    with pytest.raises(ValueError, match="tier-0"):
        build_sandbox_environment({"PRIVATE_SERVICE_TOKEN": "secret"}, ("PRIVATE_SERVICE_TOKEN",))
    with pytest.raises(ValueError, match="tier-1"):
        build_sandbox_environment({"UNREVIEWED_VALUE": "value"}, ("UNREVIEWED_VALUE",))
    with pytest.raises(ValueError, match="credential-bearing"):
        build_sandbox_environment(
            {"HTTPS_PROXY": "http://operator@proxy.example:3128"},
            ("HTTPS_PROXY",),
        )
    assert build_sandbox_environment({"TZ": "UTC"}, ("TZ",))["TZ"] == "UTC"


async def test_docker_commands_are_bounded_and_reaped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class HangingProcess:
        returncode: int | None = None
        killed = False
        waited = False

        async def communicate(self, stdin: bytes | None = None) -> tuple[bytes, bytes]:
            del stdin
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9
            raise ProcessLookupError

        async def wait(self) -> int:
            self.waited = True
            assert self.returncode is not None
            return self.returncode

    process = HangingProcess()

    async def spawn(*args: object, **kwargs: object) -> HangingProcess:
        del args, kwargs
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(ExecutionUnavailable, match="timed out"):
        await docker_adapter._docker("ps", timeout_seconds=0.001)
    assert process.killed is True
    assert process.waited is True


async def test_docker_snapshot_uses_isolated_python(monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = _docker_workspace(FixedClock(datetime(2026, 1, 1, tzinfo=UTC)))
    assert isinstance(workspace, docker_adapter.DockerWorkspaceHandle)
    adapter = workspace._owner
    state = adapter._state(workspace._handle)

    async def docker(*args: str, stdin: bytes, **kwargs: object) -> bytes:
        assert args[:8] == ("exec", "-i", "-w", "/", state.container_id, "python", "-I", "-S")
        assert stdin == b"{}"
        return b'{"hello.txt":[5,1,2,"test-digest"]}'

    monkeypatch.setattr(docker_adapter, "_docker", docker)
    assert await adapter._snapshot(state) == {"hello.txt": (5, 1, 2, "test-digest")}


@pytest.mark.parametrize("stdout_bytes,stderr_bytes", [(9, 0), (0, 9), (5, 4)])
async def test_docker_helper_limits_combined_capture(
    monkeypatch: pytest.MonkeyPatch, stdout_bytes: int, stderr_bytes: int
) -> None:
    spawn = asyncio.create_subprocess_exec
    processes: list[asyncio.subprocess.Process] = []

    async def docker(*_args: str, **kwargs: object) -> asyncio.subprocess.Process:
        del kwargs
        process = await spawn(
            sys.executable,
            "-c",
            (
                "import os, time; "
                f"os.write(1, b'x' * {stdout_bytes}); "
                f"os.write(2, b'y' * {stderr_bytes}); "
                "time.sleep(10)"
            ),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", docker)
    with pytest.raises(ExecutionUnavailable, match="output limit"):
        await docker_adapter._docker("exec", maximum_output_bytes=8, timeout_seconds=2)
    assert processes[0].returncode is not None


async def test_bounded_docker_capture_preserves_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    spawn = asyncio.create_subprocess_exec

    async def docker(
        *_args: str, stdin: int, stdout: int, stderr: int
    ) -> asyncio.subprocess.Process:
        return await spawn(
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())",
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", docker)
    assert await docker_adapter._docker("exec", stdin=b"snapshot", maximum_output_bytes=64) == (
        b"snapshot"
    )


async def test_docker_workspace_stream_is_bounded_and_reaped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class HangingReader:
        async def read(self, maximum_bytes: int) -> bytes:
            del maximum_bytes
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    class HangingProcess:
        stdout = HangingReader()
        returncode: int | None = None
        killed = False
        waited = False

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9
            raise ProcessLookupError

        async def wait(self) -> int:
            self.waited = True
            assert self.returncode is not None
            return self.returncode

    process = HangingProcess()

    async def spawn(*args: object, **kwargs: object) -> HangingProcess:
        del args, kwargs
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(docker_adapter, "_DOCKER_COMMAND_TIMEOUT_SECONDS", 0.001)
    workspace = _docker_workspace(FixedClock(datetime(2026, 1, 1, tzinfo=UTC)))
    stream = workspace.stream("file", 1024)
    with pytest.raises(ExecutionUnavailable, match="stream timed out"):
        await anext(stream)
    assert process.killed is True
    assert process.waited is True


async def test_docker_workspace_stream_uses_one_total_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class PeriodicReader:
        reads = 0

        async def read(self, maximum_bytes: int) -> bytes:
            del maximum_bytes
            await asyncio.sleep(0.006)
            self.reads += 1
            return b"x"

    class PeriodicProcess:
        stdout = PeriodicReader()
        returncode: int | None = None
        killed = False
        waited = False

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

        async def wait(self) -> int:
            self.waited = True
            assert self.returncode is not None
            return self.returncode

    process = PeriodicProcess()

    async def spawn(*args: object, **kwargs: object) -> PeriodicProcess:
        del args, kwargs
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(docker_adapter, "_DOCKER_COMMAND_TIMEOUT_SECONDS", 0.03)
    workspace = _docker_workspace(FixedClock(datetime(2026, 1, 1, tzinfo=UTC)))

    async def consume() -> list[bytes]:
        return [chunk async for chunk in workspace.stream("file", 1024)]

    with pytest.raises(ExecutionUnavailable, match="stream timed out"):
        await asyncio.wait_for(consume(), timeout=0.2)
    assert process.stdout.reads >= 1
    assert process.killed is True
    assert process.waited is True


async def test_docker_workspace_deadline_runs_while_iterator_is_suspended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class OneChunkReader:
        delivered = False

        async def read(self, maximum_bytes: int) -> bytes:
            del maximum_bytes
            if not self.delivered:
                self.delivered = True
                return b"chunk"
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    class SuspendedProcess:
        stdout = OneChunkReader()
        returncode: int | None = None
        killed = asyncio.Event()
        reaped = asyncio.Event()

        def kill(self) -> None:
            self.returncode = -9
            self.killed.set()

        async def wait(self) -> int:
            self.reaped.set()
            assert self.returncode is not None
            return self.returncode

    process = SuspendedProcess()

    async def spawn(*args: object, **kwargs: object) -> SuspendedProcess:
        del args, kwargs
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(docker_adapter, "_DOCKER_COMMAND_TIMEOUT_SECONDS", 0.01)
    workspace = _docker_workspace(FixedClock(datetime(2026, 1, 1, tzinfo=UTC)))
    stream = workspace.stream("file", 1024)
    assert await anext(stream) == b"chunk"
    await asyncio.wait_for(process.killed.wait(), timeout=0.1)
    await asyncio.wait_for(process.reaped.wait(), timeout=0.1)
    with pytest.raises(ExecutionUnavailable, match="stream timed out"):
        await anext(stream)


@pytest.mark.parametrize(
    "address",
    ("198.18.0.1", "224.0.0.1", "255.255.255.255", "::", "ff02::1", "::ffff:127.0.0.1"),
)
def test_special_and_multicast_addresses_are_not_public(address: str) -> None:
    assert address_is_public(address) is False


async def test_reaper_grace_protects_a_new_lease_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    clock = FixedClock(now)
    run_id = UUID(int=91)
    line = (
        f"container\tenvironment\t{run_id}\t1\t"
        f"{int((now + timedelta(minutes=5)).timestamp())}\t{int(now.timestamp())}\n"
    ).encode()
    operations: list[tuple[str, ...]] = []

    async def docker(*arguments: str, stdin: bytes | None = None) -> bytes:
        del stdin
        operations.append(arguments)
        return line if arguments[0] == "ps" else b""

    monkeypatch.setattr("agent_core.adapters.execution.docker._docker", docker)
    adapter = DockerExecutionEnvironment(clock, SequenceIdFactory(), reaper_grace_seconds=60)
    assert await adapter.reap(frozenset()) == 0
    assert [operation[0] for operation in operations] == ["ps"]
    clock.advance(timedelta(seconds=61))
    assert await adapter.reap(frozenset()) == 1
    assert "rm" in [operation[0] for operation in operations]


async def test_reaper_cleans_legacy_containers_without_creation_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    line = (
        f"container\tenvironment\t{UUID(int=92)}\t1\t"
        f"{int((now + timedelta(minutes=5)).timestamp())}\t\n"
    ).encode()
    operations: list[tuple[str, ...]] = []

    async def docker(*arguments: str, stdin: bytes | None = None) -> bytes:
        del stdin
        operations.append(arguments)
        return line if arguments[0] == "ps" else b""

    monkeypatch.setattr("agent_core.adapters.execution.docker._docker", docker)
    adapter = DockerExecutionEnvironment(
        FixedClock(now), SequenceIdFactory(), reaper_grace_seconds=60
    )
    assert await adapter.reap(frozenset()) == 1
    assert "rm" in [operation[0] for operation in operations]
