"""A release step that fails before activation says which step, and leaves nothing behind.

`deploy/app/release.sh` runs over SSH from CircleCI, so its last lines are what
an operator reads. Every tool is a stub here: nothing is installed, built or
contacted (docs/deployment.md, release flow).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RELEASE_ID = "20260813-152233-abcdef1"
REQUIRED_FILES = (
    "pyproject.toml",
    "uv.lock",
    "alembic.ini",
    "docker-compose.yml",
    "deploy/docker-compose.production.yml",
    "deploy/docker-compose.browser-verification.yml",
    "deploy/veetbot.env.example",
    "deploy/app/owner-scopes.sh",
    "deploy/app/verify_runtime_assets.py",
    "deploy/browser-profile-service.Dockerfile",
    "deploy/postgres.Dockerfile",
    "deploy/veetbot-schedule.env.example",
    "deploy/veetbot-notify.env.example",
    "deploy/veetbot-surface.env.example",
    "deploy/veetbot-call.env.example",
    "deploy/veetbot-call-ingress.env.example",
    "deploy/systemd/veetbot-api.service",
    "deploy/systemd/veetbot-worker.service",
    "deploy/systemd/veetbot-async-worker.service",
    "deploy/systemd/veetbot-execution.service",
    "deploy/systemd/veetbot-maintenance.service",
    "deploy/systemd/veetbot-schedule.service",
    "deploy/systemd/veetbot-notify.service",
    "deploy/systemd/veetbot-surface.service",
    "deploy/systemd/veetbot-call.service",
    "deploy/systemd/veetbot-call-ingress.service",
    "execution/sandbox.Dockerfile",
    "execution/cockpit-builder.Dockerfile",
    "execution/code-sandbox.Dockerfile",
    "scripts/check_schedule_database_permissions.py",
    "scripts/check_surface_database_permissions.py",
    "scripts/database_role_permissions.py",
    "scripts/check_provider_pins.py",
    "scripts/check_production_deployment.py",
)
# One recording stand-in for every tool the release calls before it reads the
# host environment. FAIL_WHEN names the one invocation that fails.
STUB = """\
import json, os, sys
call = [os.path.basename(sys.argv[0]), *sys.argv[1:]]
with open(os.environ["RELEASE_TEST_LOG"], "a") as log:
    log.write(json.dumps(call) + "\\n")
failing = os.environ.get("FAIL_WHEN")
if failing and failing in " ".join(call):
    print("synthetic tool failure", file=sys.stderr)
    sys.exit(7)
if call[:2] == ["docker", "create"]:
    print("runtime-container")
"""


class Release:
    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "opt" / "veetbot"
        self.stage = self.root / "releases" / RELEASE_ID
        self.log = tmp_path / "commands.jsonl"
        self.bin = tmp_path / "bin"
        self.environment = tmp_path / "veetbot.env"
        for relative in REQUIRED_FILES:
            path = self.stage / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        self.bin.mkdir()
        (self.stage / ".venv" / "bin").mkdir(parents=True)
        stub = tmp_path / "stub.py"
        stub.write_text(f"#!{sys.executable}\n{STUB}", encoding="utf-8")
        stub.chmod(0o755)
        for name in ("uv", "docker", "flock", "sudo"):
            (self.bin / name).symlink_to(stub)
        (self.stage / ".venv" / "bin" / "python").symlink_to(stub)
        self.environment.write_text(
            f"AGENT_ARTIFACT_ROOT={tmp_path / 'artifacts'}\n", encoding="utf-8"
        )
        self.log.touch()

    def run(self, fail_when: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(ROOT / "deploy/app/release.sh"), RELEASE_ID],
            env={
                **os.environ,
                "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                "VEETBOT_ROOT": str(self.root),
                "VEETBOT_ENV_FILE": str(self.environment),
                "RELEASE_TEST_LOG": str(self.log),
                "FAIL_WHEN": fail_when,
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()]


@pytest.mark.parametrize(
    ("fail_when", "step"),
    [
        ("uv sync", "could not install the release's locked dependencies"),
        ("python -m compileall", "could not compile the release's bytecode"),
        ("build -f deploy/postgres.Dockerfile", "could not build the PostgreSQL image"),
        ("build -f execution/sandbox.Dockerfile", "could not build the sandbox image"),
        (
            "build -f execution/cockpit-builder.Dockerfile",
            "could not build the Cockpit builder image",
        ),
        (
            "build -f execution/code-sandbox.Dockerfile",
            "could not build the code sandbox image",
        ),
        (
            "build -f deploy/browser-profile-service.Dockerfile",
            "could not build the browser profile service image",
        ),
    ],
)
def test_a_failed_preparation_step_is_named_and_its_stage_removed(
    tmp_path: Path, fail_when: str, step: str
) -> None:
    release = Release(tmp_path)

    result = release.run(fail_when)

    assert result.returncode != 0
    assert f"release failed: {step}" in result.stderr
    # The failing tool's own output stays above the summary line.
    assert "synthetic tool failure" in result.stderr
    assert not release.stage.exists(), "a failure before migration removes its staged directory"
    assert not (release.root / "current").exists()
    assert not any(call[:2] == ["sudo", "systemctl"] for call in release.calls())


def test_a_failed_runtime_export_removes_the_container_it_created(tmp_path: Path) -> None:
    """A container left behind pins the builder image, so image retention could never remove it."""
    release = Release(tmp_path)

    result = release.run("docker cp")

    assert result.returncode != 0
    assert (
        "release failed: could not copy the Cockpit runtime out of the builder image"
        in result.stderr
    )
    calls = release.calls()
    assert ["docker", "create", f"veetbot-cockpit-builder:{RELEASE_ID}"] in calls
    assert ["docker", "rm", "runtime-container"] in calls
    assert not release.stage.exists()
