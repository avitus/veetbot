"""The local Linux test runner admits only explicitly requested service access."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("network", [False, True])
@pytest.mark.parametrize("disposable", [False, True])
@pytest.mark.parametrize("docker_access", [False, True])
def test_local_runner_service_access_is_explicit(
    tmp_path: Path, network: bool, disposable: bool, docker_access: bool
) -> None:
    """Record Docker arguments without starting containers or contacting a database."""
    run = docker_arguments(tmp_path, ["true"], network, disposable, docker_access)
    assert "VEETBOT_OPENAI_KEY" not in run
    assert "ANTHROPIC_API_KEY" not in run
    assert "TYPESAFE_API_KEY" not in run
    assert not any("RECALL_AUDIT_ROOT" in arg for arg in run)
    assert ("/var/run/docker.sock:/var/run/docker.sock" in run) is docker_access
    assert ("--network" in run) is network
    if network:
        assert run[run.index("--network") + 1] == "synthetic-test-network"
    assert ("DATABASE_URL" in run) is (network and disposable)
    assert ("VEETBOT_TEST_DATABASE_DISPOSABLE" in run) is (network and disposable)


@pytest.mark.parametrize("target", ["test-live", "test-live-replay"])
def test_live_inputs_are_isolated_by_target(tmp_path: Path, target: str) -> None:
    (tmp_path / "requests").mkdir()
    (tmp_path / "replay-criteria.json").write_text("{}")
    run = docker_arguments(tmp_path, ["make", target])
    assert "VEETBOT_OPENAI_KEY" in run
    assert "synthetic-value" not in " ".join(run)
    assert ("ANTHROPIC_API_KEY" in run) is (target == "test-live")
    assert ("TYPESAFE_API_KEY" in run) is (target == "test-live")
    assert ("RECALL_AUDIT_ROOT=/audit" in run) is (target == "test-live-replay")
    assert (f"{tmp_path}:/audit:ro" in run) is (target == "test-live-replay")


def docker_arguments(
    tmp_path: Path,
    command: list[str],
    network: bool = False,
    disposable: bool = False,
    docker_access: bool = False,
) -> list[str]:
    capture = tmp_path / "docker.jsonl"
    docker = tmp_path / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "with open(os.environ['DOCKER_CAPTURE'], 'a') as output:\n"
        "    output.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if sys.argv[1] == 'build': sys.stdin.buffer.read()\n"
    )
    docker.chmod(0o755)
    environment = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "DOCKER_CAPTURE": str(capture),
        "VEETBOT_OPENAI_KEY": "synthetic-value",
        "RECALL_AUDIT_ROOT": str(tmp_path),
        "DATABASE_URL": "postgresql+asyncpg://postgres/test",
        "VEETBOT_TEST_DATABASE_DISPOSABLE": "1" if disposable else "0",
        "VEETBOT_TEST_NETWORK": "synthetic-test-network" if network else "",
        "VEETBOT_TEST_DOCKER": "1" if docker_access else "0",
    }
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/run_in_linux_container.sh"), *command],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    calls: list[list[str]] = [json.loads(line) for line in capture.read_text().splitlines()]
    return next(call for call in calls if call[0] == "run")
