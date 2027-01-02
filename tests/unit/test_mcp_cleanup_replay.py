"""Only a matching behavioral failure with both passing controls verifies a replay."""

import hashlib
from importlib.resources import files

import pytest

from agent_core.adapters.persistence.mcp_cleanup_replay import (
    FIXTURE_NAME,
    FIXTURE_SHA256,
    TEST_PATH,
    _verdict,
)
from agent_core.domain.code import CodeCheckResult

FINGERPRINT = "a" * 64
OUTPUT = "\n".join(
    (
        f"background cleanup fingerprint: {FINGERPRINT}",
        "cleanup classes: MCPTransportError -> CancelledError",
        "pre-release cancel callers: anyio._backends._asyncio.TaskGroup.task_done:875",
        f"FAILED {TEST_PATH}::test_ready_http_release[http-read-failure] - AssertionError",
        "1 failed, 2 passed, 1 warning in 1.53s",
    )
)


@pytest.mark.parametrize(
    ("output", "timed_out", "expected"),
    [
        (OUTPUT, False, "reproduced"),
        (OUTPUT.replace(FINGERPRINT, "b" * 64), False, "inconclusive"),
        (OUTPUT.replace("http-read-failure", "http-404"), False, "inconclusive"),
        (OUTPUT.replace(".task_done:", ".cancel:"), False, "inconclusive"),
        (OUTPUT.replace("2 passed", "1 passed"), False, "inconclusive"),
        (OUTPUT, True, "inconclusive"),
        ("ERROR collecting test", False, "inconclusive"),
    ],
)
def test_replay_requires_matching_fingerprint_caller_and_controls(
    output: str, timed_out: bool, expected: str
) -> None:
    result = CodeCheckResult(passed=False, exit_code=1, output=output, timed_out=timed_out)
    assert _verdict(result, FINGERPRINT) == expected


@pytest.mark.parametrize(
    ("output", "exit_code", "timed_out", "expected"),
    [
        ("3 passed in 1.20s", 0, False, "not_reproduced"),
        ("collected 3 items\n\n3 passed, 1 warning in 1.20s", 0, False, "not_reproduced"),
        ("3 passed, 2 warnings in 1.20s", 0, False, "not_reproduced"),
        # Anything but exactly the three reviewed cases passing settles nothing.
        ("2 passed in 1.20s", 0, False, "inconclusive"),
        ("13 passed in 1.20s", 0, False, "inconclusive"),
        ("3 passed, 1 skipped in 1.20s", 0, False, "inconclusive"),
        ("3 passed in 1.20s", 0, True, "inconclusive"),
        ("", 0, False, "inconclusive"),
        # A passing check cannot claim the failure, whatever its output says.
        (OUTPUT, 0, False, "inconclusive"),
    ],
)
def test_only_three_clean_passes_record_that_the_failure_is_gone(
    output: str, exit_code: int, timed_out: bool, expected: str
) -> None:
    result = CodeCheckResult(passed=True, exit_code=exit_code, output=output, timed_out=timed_out)
    assert _verdict(result, FINGERPRINT) == expected


@pytest.mark.parametrize(
    ("passed", "exit_code"),
    [(False, 2), (False, 0), (False, 137), (True, 1)],
)
def test_a_reproduction_needs_the_plain_test_failure_exit(passed: bool, exit_code: int) -> None:
    """Exit 1 is pytest's "tests failed"; an interrupted or crashed check proves nothing."""
    result = CodeCheckResult(passed=passed, exit_code=exit_code, output=OUTPUT, timed_out=False)
    assert _verdict(result, FINGERPRINT) == "inconclusive"


def test_the_shipped_specimen_is_the_reviewed_one() -> None:
    """The service refuses a specimen that differs from its reviewed digest, so an edit to
    the fixture without its digest would leave every case pending in production."""
    specimen = files("agent_core.observability").joinpath(FIXTURE_NAME).read_bytes()
    assert hashlib.sha256(specimen).hexdigest() == FIXTURE_SHA256
