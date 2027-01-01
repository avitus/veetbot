"""The TestFlight packaging script says which check refused a build.

It runs unattended on a hosted macOS runner, where a bare non-zero exit leaves
nothing to diagnose. Only the checks before the first Apple tool run here.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "build_macos_testflight_package.sh"


def package(tmp_path: Path, **settings: str) -> subprocess.CompletedProcess[str]:
    # The refused runs below stop before the script looks up its first Apple
    # tool, so nothing is stubbed and nothing is built.
    environment = {key: value for key, value in os.environ.items() if not key.startswith("APPLE_")}
    return subprocess.run(
        ["bash", str(SCRIPT)],
        cwd=tmp_path,
        env={**environment, **settings},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


@pytest.mark.parametrize("build_number", ["0", "012", "12a", "-3", "1.5"])
def test_a_malformed_build_number_is_refused_by_name(tmp_path: Path, build_number: str) -> None:
    result = package(
        tmp_path,
        APPLE_BUILD_NUMBER=build_number,
        APPLE_INSTALLER_CERTIFICATE_BASE64="c3ludGhldGlj",
        APPLE_INSTALLER_CERTIFICATE_PASSWORD="synthetic",
    )

    assert result.returncode == 1
    assert result.stdout == ""
    assert "TestFlight packaging failed: APPLE_BUILD_NUMBER must be a positive integer" in (
        result.stderr
    )
    assert not (tmp_path / "build").exists()


def test_every_silent_check_reports_through_the_same_failure_line() -> None:
    """A bare `test` or `[[ ]]` under errexit exits without a word."""
    lines = SCRIPT.read_text(encoding="utf-8").splitlines()
    bare = [
        line
        for line in lines
        if line.startswith(("test ", "[[ ")) and "|| fail" not in line and not line.endswith("\\")
    ]
    assert bare == []
