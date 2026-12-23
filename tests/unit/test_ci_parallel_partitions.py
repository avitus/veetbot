"""The hosted verify run's longest jobs split across executors (ADR-0230, ADR-0257)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _config() -> dict[str, Any]:
    config: dict[str, Any] = yaml.safe_load(
        (ROOT / ".circleci" / "config.yml").read_text(encoding="utf-8")
    )
    return config


def _verify_entries() -> dict[str, dict[str, Any]]:
    """Each verify workflow entry by its name, with its settings."""
    entries: dict[str, dict[str, Any]] = {}
    for item in _config()["workflows"]["verify"]["jobs"]:
        if isinstance(item, str):
            entries[item] = {"job": item}
            continue
        job, settings = next(iter(item.items()))
        entries[settings.get("name", job)] = {"job": job, **settings}
    return entries


APPLE_INPUTS = "clients/apple Makefile .circleci/config.yml scripts/ios_ui_shard.py"


def test_the_simulator_ui_job_runs_once_per_device_on_its_own_executor() -> None:
    """ADR-0257 measured both devices on one machine failing two cases on hit-testing."""
    job = _config()["jobs"]["apple-ios-device"]
    assert job["parameters"] == {"device": {"type": "enum", "enum": ["iphone", "ipad"]}}
    commands = [step["run"]["command"] for step in job["steps"] if "run" in step]
    assert any(
        "IOS_UI_DEVICES=<< parameters.device >>" in command and "make test-apple-ui-ios" in command
        for command in commands
    )
    assert {
        "skip_verified_tree": {
            "job": "apple-ios-<< parameters.device >>",
            "inputs": APPLE_INPUTS + " tests/native_simulators.py",
        }
    } in job["steps"]
    assert {"record_verified_tree": {"job": "apple-ios-<< parameters.device >>"}} in job["steps"]
    assert {"store_apple_test_results": {"platform": "ios-<< parameters.device >>"}} in job["steps"]

    entries = _verify_entries()
    for device in ("iphone", "ipad"):
        assert entries[f"apple-ios-{device}"] == {
            "job": "apple-ios-device",
            "name": f"apple-ios-{device}",
            "device": device,
        }


def test_the_required_apple_ios_status_passes_only_after_both_devices() -> None:
    """main's branch protection requires the status named apple-ios."""
    gate = _config()["jobs"]["apple-ios"]
    assert [next(iter(step)) for step in gate["steps"]] == ["run"]
    entries = _verify_entries()
    assert entries["apple-ios"]["requires"] == ["apple-ios-iphone", "apple-ios-ipad"]
    assert "apple-ios" in entries["package-release"]["requires"]


def test_each_device_splits_its_cases_across_two_executors() -> None:
    job = _config()["jobs"]["apple-ios-device"]
    assert job["parallelism"] == 2
    commands = [step["run"]["command"] for step in job["steps"] if "run" in step]
    assert any(
        'IOS_UI_SHARD="$CIRCLE_NODE_INDEX/$CIRCLE_NODE_TOTAL"' in command for command in commands
    )


def test_the_macos_job_builds_the_runtime_and_keys_its_record_on_all_inputs() -> None:
    steps = _config()["jobs"]["apple"]["steps"]
    commands = [step["run"]["command"] for step in steps if "run" in step]
    before_tests = "\n".join(commands[: commands.index("make test-apple")])
    assert "make cockpit-runtime-build" in before_tests
    inputs = f"{APPLE_INPUTS} cockpit scripts/install_website.mjs"
    assert {"skip_verified_tree": {"job": "apple", "inputs": inputs}} in steps
    assert {"record_verified_tree": {"job": "apple"}} in steps


@pytest.mark.parametrize("name", ["static", "integration"])
def test_the_longest_python_partitions_split_across_four_executors(name: str) -> None:
    """ADR-0323: four nodes halved both jobs at about the same credits."""
    assert _config()["jobs"][name]["parallelism"] == 4


def test_integration_nodes_stay_on_one_cpu() -> None:
    """ADR-0323: two CPUs a node measured no faster at twice the credits."""
    assert _config()["jobs"]["integration"]["resource_class"] == "small.gen2"


def test_every_hosted_linux_job_runs_on_a_gen2_class() -> None:
    """ADR-0385: Linux jobs keep their size on gen 2; macOS has no gen 2 class."""
    config = _config()
    parameterized = "<< parameters.resource_class >>"
    linux: dict[str, str] = {}
    for name, job in config["jobs"].items():
        if "macos" in job:
            assert job["resource_class"] == "m4pro.medium", name
            continue
        assert "docker" in job or "machine" in job, name
        linux[name] = job["resource_class"]
    assert [name for name, value in linux.items() if value == parameterized] == ["browser-image"]
    for workflow in config["workflows"].values():
        for item in workflow["jobs"]:
            if isinstance(item, dict) and "browser-image" in item:
                settings = item["browser-image"]
                linux[settings["name"]] = settings["resource_class"]
    del linux["browser-image"]

    assert {name: value for name, value in linux.items() if not value.endswith(".gen2")} == {}
    assert linux["browser-image-x86_64"] == "medium.gen2"
    assert linux["browser-image-arm64"] == "arm.medium.gen2"
    assert {linux[name] for name in ("static", "sandbox")} == {"medium.gen2"}


def test_static_spreads_its_non_test_checks_over_the_nodes() -> None:
    """ADR-0323: the checks run before the tests, on nodes other than the first.

    The node that discovers the test files has no check ahead of it, and each
    other node runs its check while discovery is still in progress.
    """
    steps = _config()["jobs"]["static"]["steps"]
    names = [step["run"]["name"] for step in steps if "run" in step]
    named = {step["run"]["name"]: step["run"]["command"] for step in steps if "run" in step}
    nodes = {
        "Type check": 1,
        "Install Pandoc": 2,
        "Documentation checks": 2,
        "Lint": 3,
        "Deployment tests": 3,
        "Build downloadable client": 3,
    }
    for check, node in nodes.items():
        assert f'[[ "$CIRCLE_NODE_INDEX" != {node} ]] && exit 0' in named[check], check
        assert names.index(check) < names.index("Static tests"), check
    assert "CIRCLE_NODE_INDEX" not in named["Static tests"]
    assert "CIRCLE_NODE_INDEX" not in named["Reading lane floor"]


def _shell(command: str, job: str, branch: str = "main", inputs: str = "") -> str:
    return (
        command.replace("<< parameters.job >>", job)
        .replace("<< pipeline.git.branch >>", branch)
        .replace("<< parameters.inputs >>", inputs)
    )


def test_each_node_records_its_own_pass_of_the_tree() -> None:
    commands = _config()["commands"]
    record = commands["record_verified_tree"]["steps"]
    key = (
        "verified-v2-<< parameters.job >>-{{ .Environment.CIRCLE_NODE_INDEX }}-"
        '{{ checksum "/tmp/veetbot-verified/tree" }}'
    )
    assert record[-1] == {"save_cache": {"key": key, "paths": ["/tmp/veetbot-verified"]}}
    touch = record[0]["run"]["command"]
    assert "<< parameters.job >>-$CIRCLE_NODE_INDEX-of-$CIRCLE_NODE_TOTAL-" in touch

    skip = commands["skip_verified_tree"]["steps"]
    restored = [step["restore_cache"]["keys"] for step in skip if "restore_cache" in step]
    assert restored == [
        [f'verified-v2-<< parameters.job >>-{node}-{{{{ checksum "/tmp/veetbot-verified/tree" }}}}']
        for node in range(4)
    ]


@pytest.mark.parametrize(
    ("total", "recorded", "halts"),
    [
        ("1", ["0-of-1"], True),
        ("2", ["0-of-2"], False),
        ("2", ["0-of-2", "1-of-2"], True),
        ("2", ["0-of-1", "1-of-1"], False),
        ("4", ["0-of-4", "1-of-4", "2-of-4"], False),
        ("4", ["0-of-4", "1-of-4", "2-of-4", "3-of-4"], True),
    ],
    ids=[
        "single-node-passed",
        "one-of-two-passed",
        "both-passed",
        "other-split-passed",
        "three-of-four-passed",
        "all-four-passed",
    ],
)
@pytest.mark.parametrize("branch", ["main", "dev"])
def test_a_job_skips_on_any_branch_only_when_every_node_passed_its_identity(
    tmp_path: Path, total: str, recorded: list[str], halts: bool, branch: str
) -> None:
    """ADR-0257: a rerun of a passed identity halts on every branch, not only main."""
    skip = _config()["commands"]["skip_verified_tree"]["steps"]
    command = next(
        step["run"]["command"]
        for step in skip
        if "run" in step and "circleci-agent step halt" in step["run"]["command"]
    )
    records = tmp_path / "records"
    records.mkdir()
    (records / "tree").write_text("abc123\n", encoding="utf-8")
    for node in recorded:
        (records / f"static-{node}-abc123").touch()
    agent = tmp_path / "bin" / "circleci-agent"
    agent.parent.mkdir()
    agent.write_text(f"#!/bin/sh\ntouch {tmp_path}/halted\n", encoding="utf-8")
    agent.chmod(0o755)

    result = subprocess.run(
        [
            "bash",
            "-c",
            _shell(command, "static", branch).replace("/tmp/veetbot-verified", str(records)),
        ],
        env={
            **os.environ,
            "PATH": f"{agent.parent}:{os.environ['PATH']}",
            "CIRCLE_NODE_TOTAL": total,
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "halted").exists() is halts


def _identity(checkout: Path, inputs: str) -> str:
    """Run the skip command's identity step in a checkout and return what it wrote."""
    skip = _config()["commands"]["skip_verified_tree"]
    assert skip["parameters"]["inputs"] == {"type": "string", "default": ""}
    command = skip["steps"][0]["run"]["command"]
    records = checkout / "records"
    subprocess.run(
        [
            "bash",
            "-eo",
            "pipefail",
            "-c",
            _shell(command, "apple", inputs=inputs).replace("/tmp/veetbot-verified", str(records)),
        ],
        cwd=checkout,
        check=True,
        capture_output=True,
    )
    return (records / "tree").read_text(encoding="utf-8")


def _commit(checkout: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (checkout / name).parent.mkdir(parents=True, exist_ok=True)
        (checkout / name).write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=checkout, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "change"],
        cwd=checkout,
        check=True,
    )


def test_a_named_identity_changes_only_with_its_own_inputs(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    _commit(tmp_path, {"clients/apple/App.swift": "a", "Makefile": "m", "src/core.py": "p"})
    tree = _identity(tmp_path, "")
    apple = _identity(tmp_path, "clients/apple Makefile")

    _commit(tmp_path, {"src/core.py": "changed"})
    assert _identity(tmp_path, "clients/apple Makefile") == apple
    assert _identity(tmp_path, "") != tree

    _commit(tmp_path, {"clients/apple/App.swift": "changed"})
    assert _identity(tmp_path, "clients/apple Makefile") != apple


def test_a_named_identity_fails_when_an_input_is_missing(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    _commit(tmp_path, {"Makefile": "m"})
    with pytest.raises(subprocess.CalledProcessError):
        _identity(tmp_path, "clients/apple Makefile")


_SIMCTL = {
    "devices": {
        "com.apple.CoreSimulator.SimRuntime.iOS-27-0": [
            {
                "name": "iPhone 18 Pro",
                "udid": "IPHONE-1",
                "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-18-Pro",
            },
            {
                "name": "iPad (A16)",
                "udid": "IPAD-1",
                "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPad-A16",
            },
        ]
    }
}


@pytest.fixture
def simulator_checkout(tmp_path: Path) -> Path:
    """A copy of the Makefile with stand-ins that log every xcrun and xcodebuild call."""
    shutil.copyfile(ROOT / "Makefile", tmp_path / "Makefile")
    stand_ins = tmp_path / "bin"
    stand_ins.mkdir()
    (tmp_path / "simctl.json").write_text(json.dumps(_SIMCTL), encoding="utf-8")
    cases = [f"VeetbotUITests/ConversationNavigationUITests/test{name}" for name in "ABCD"]
    (tmp_path / "enumeration.json").write_text(
        json.dumps({"values": [{"enabledTests": [{"identifier": case} for case in cases]}]}),
        encoding="utf-8",
    )
    shutil.copytree(ROOT / "scripts", tmp_path / "scripts", ignore=shutil.ignore_patterns("*.pyc"))
    log = tmp_path / "calls.log"
    for name, body in (
        (
            "xcrun",
            'case "$2 $3" in\n'
            f'"list devices") test "$4" = booted || cat "{tmp_path}/simctl.json" ;;\n'
            '"bootstatus "*) echo Finished ;;\n'
            "esac\n",
        ),
        (
            "xcodebuild",
            # -enumerate-tests writes its JSON to the path after this option.
            'while test "$#" -gt 0; do\n'
            '  if test "$1" = -test-enumeration-output-path; then\n'
            f'    cp "{tmp_path}/enumeration.json" "$2"\n'
            "  fi\n"
            "  shift\n"
            "done\n",
        ),
    ):
        script = stand_ins / name
        script.write_text(
            f'#!/bin/sh\nprintf "%s\\n" "{name} $*" >> "{log}"\n{body}', encoding="utf-8"
        )
        script.chmod(0o755)
    return tmp_path


def _run_simulator_target(checkout: Path, *settings: str) -> list[str]:
    environment = {
        **os.environ,
        "PATH": f"{checkout / 'bin'}:{os.environ['PATH']}",
        "DEVELOPER_DIR": "/Applications/Xcode.app/Contents/Developer",
        "TMPDIR": str(checkout),
    }
    for variable in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL"):
        environment.pop(variable, None)
    result = subprocess.run(
        ["make", "--no-print-directory", "test-apple-ui-ios", *settings],
        cwd=checkout,
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return (checkout / "calls.log").read_text(encoding="utf-8").splitlines()


def test_the_simulator_target_runs_both_devices_by_default(simulator_checkout: Path) -> None:
    calls = _run_simulator_target(simulator_checkout)

    runs = [call for call in calls if "test-without-building" in call]
    assert len(runs) == 2
    assert any("id=IPHONE-1" in call for call in runs)
    assert any("id=IPAD-1" in call for call in runs)


@pytest.mark.parametrize(
    ("device", "chosen", "other"),
    [("ipad", "IPAD-1", "IPHONE-1"), ("iphone", "IPHONE-1", "IPAD-1")],
)
def test_the_simulator_target_builds_boots_and_runs_only_the_named_device(
    simulator_checkout: Path, device: str, chosen: str, other: str
) -> None:
    calls = _run_simulator_target(simulator_checkout, f"IOS_UI_DEVICES={device}")

    build = [call for call in calls if "build-for-testing" in call]
    runs = [call for call in calls if "test-without-building" in call]
    boots = [call for call in calls if "bootstatus" in call]
    assert len(build) == 1 and f"id={chosen}" in build[0]
    assert len(runs) == 1 and f"id={chosen}" in runs[0]
    assert boots and all(chosen in call for call in boots)
    assert not any(other in call for call in calls if "simctl list" not in call)


def test_the_simulator_target_rejects_an_unknown_device(simulator_checkout: Path) -> None:
    environment = {
        **os.environ,
        "PATH": f"{simulator_checkout / 'bin'}:{os.environ['PATH']}",
        "DEVELOPER_DIR": "/Applications/Xcode.app/Contents/Developer",
    }
    result = subprocess.run(
        ["make", "--no-print-directory", "test-apple-ui-ios", "IOS_UI_DEVICES=watch"],
        cwd=simulator_checkout,
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode != 0
    assert "watch" in result.stderr


def test_a_shard_runs_every_other_enumerated_case(simulator_checkout: Path) -> None:
    calls = _run_simulator_target(simulator_checkout, "IOS_UI_DEVICES=ipad", "IOS_UI_SHARD=1/2")

    enumerations = [call for call in calls if "-enumerate-tests" in call]
    runs = [call for call in calls if "test-without-building" in call and "-enumerate" not in call]
    assert len(enumerations) == 1 and "id=IPAD-1" in enumerations[0]
    # Pipeline 1306: the default hierarchical listing has no enabledTests list.
    assert "-test-enumeration-style flat" in enumerations[0]
    assert len(runs) == 1
    assert "ConversationNavigationUITests/testB" in runs[0]
    assert "ConversationNavigationUITests/testD" in runs[0]
    assert "testA" not in runs[0] and "testC" not in runs[0]


def test_an_unsharded_run_names_the_whole_suite(simulator_checkout: Path) -> None:
    calls = _run_simulator_target(simulator_checkout, "IOS_UI_DEVICES=iphone")

    assert not any("-enumerate-tests" in call for call in calls)
    runs = [call for call in calls if "test-without-building" in call]
    assert len(runs) == 1 and runs[0].endswith("-only-testing:VeetbotUITests")
