"""Only a matching behavioral failure with both passing controls verifies a replay."""

import pytest

from agent_core.adapters.persistence.mcp_cleanup_replay import TEST_PATH, _verdict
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
