"""Require positive execution evidence for every selected live case."""

import sys

import pytest

PROVIDERS = "tests/live/test_model_providers_m3.py"
JUDGMENT = "tests/live/test_judgment_provider_live.py"
REPLAY = "tests/live/test_recall_audit_replay.py"


class LiveResults:
    def __init__(self) -> None:
        self.passed: set[str] = set()
        self.skipped: set[str] = set()

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.skipped:
            self.skipped.add(report.nodeid)
        elif report.when == "call" and report.passed:
            self.passed.add(report.nodeid)


def main(suite: str) -> int:
    cases = (
        "garden-explicit",
        "training-implicit",
        "portfolio-implicit",
        "mother-implicit",
        "mother-planning",
    )
    if suite == "providers":
        paths = [PROVIDERS, JUDGMENT, f"{REPLAY}::test_synthetic_recall"]
        required = {
            f"{PROVIDERS}::test_vendor_one_call_smoke[openai]",
            f"{PROVIDERS}::test_vendor_one_call_smoke[anthropic]",
            f"{JUDGMENT}::test_typesafe_one_call_smoke",
            *(f"{REPLAY}::test_synthetic_recall[{case}]" for case in cases),
        }
    elif suite == "replay":
        paths = [f"{REPLAY}::test_recall_planning_and_answer_use"]
        required = {f"{paths[0]}[{case}]" for case in cases}
    else:
        raise ValueError("Choose providers or replay")
    results = LiveResults()
    status = pytest.main(["-m", "live", "-rs", "--tb=short", *paths], plugins=[results])
    if status:
        return int(status)
    missing = (required - results.passed) | results.skipped
    if missing:
        print("Required live checks did not pass:", *sorted(missing), sep="\n", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
