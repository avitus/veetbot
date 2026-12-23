"""The native gates' journeys run on a standard iPhone, as `make test-apple-ui-ios` does."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.native import test_email_m26, test_email_unsubscribe_native_m31
from tests.native_simulators import newest_simulator

RUNTIME = "com.apple.CoreSimulator.SimRuntime.iOS-{}"


def device(name: str, udid: str, type_suffix: str) -> dict[str, object]:
    return {
        "name": name,
        "udid": udid,
        "isAvailable": True,
        "deviceTypeIdentifier": f"com.apple.CoreSimulator.SimDeviceType.{type_suffix}",
    }


def test_the_foldable_iphone_duo_is_never_chosen() -> None:
    # The iOS 27.1 runtime offers only the foldable iPhone Duo, whose wide
    # layout has no compact navigation; the newest standard iPhone wins.
    inventory = {
        "devices": {
            RUNTIME.format("27-1"): [device("iPhone Duo", "duo", "iPhone-Duo")],
            RUNTIME.format("27-0"): [device("iPhone 17", "standard", "iPhone-17")],
        }
    }
    assert newest_simulator(inventory, "iPhone") == "standard"


def test_the_newest_runtime_wins_and_unavailable_devices_are_skipped() -> None:
    inventory = {
        "devices": {
            RUNTIME.format("26-5"): [device("iPad Air", "old", "iPad-Air")],
            RUNTIME.format("27-0"): [
                {**device("iPad Pro", "gone", "iPad-Pro"), "isAvailable": False},
                device("iPad Pro", "new", "iPad-Pro"),
            ],
        }
    }
    assert newest_simulator(inventory, "iPad") == "new"
    assert newest_simulator({"devices": {}}, "iPhone") is None


@pytest.mark.parametrize(
    ("module", "journey"),
    [
        (test_email_m26, "test_email_native_layouts"),
        (test_email_unsubscribe_native_m31, "test_unsubscribe_native_journeys"),
    ],
)
def test_simulator_journeys_keep_results_without_waiting_for_sysdiagnose(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, module: object, journey: str
) -> None:
    inventory = [device(family, family, family) for family in ("iPhone", "iPad")]
    commands: list[list[str]] = []

    def record(args: list[str], env: dict[str, str], **kwargs: object) -> str:
        if "simctl" in args:
            return json.dumps({"devices": {RUNTIME.format("27-0"): inventory}})
        if args[0] == "xcodebuild":
            commands.append(args)
            return ""
        count = sum(arg.startswith("-only-testing:") for arg in commands[-1])
        return json.dumps(
            {"passedTests": count, "failedTests": 0, "skippedTests": 0, "expectedFailures": 0}
        )

    monkeypatch.setattr(module, "native_command", record)
    monkeypatch.setattr(module, "macos_journeys_unavailable", lambda env: "simulator test")
    with pytest.raises(pytest.skip.Exception, match="simulator test"):
        getattr(module, journey)({}, tmp_path)
    assert len(commands) == 2
    for args in commands:
        assert "-resultBundlePath" in args
        assert "-collect-test-diagnostics" in args
        assert args[args.index("-collect-test-diagnostics") + 1] == "never"
