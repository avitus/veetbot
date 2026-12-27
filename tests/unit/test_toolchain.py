"""Repository-foundation smoke tests."""

import asyncio
import importlib
import json
import os
import re
import socket
import subprocess
import sys
import tomllib
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from uuid import UUID

import pytest
import yaml
from typer.testing import CliRunner

import agent_core.cli.main as cli_main
import scripts.check_production_deployment as production_check
from agent_core.bootstrap import build
from agent_core.browser_control_plane.sessions import MAXIMUM_LIVE_BROWSERS
from agent_core.cli.main import app
from agent_core.config import ConfigurationError, load_settings
from agent_core.domain.errors import ExportConsentError, NotFoundError
from agent_core.domain.events import EventEnvelope
from agent_core.domain.memory import ConsolidationResult, ConsolidationRun, MemoryEdit
from agent_core.domain.messages import AssistantMessage, TextPart
from agent_core.domain.runs import Run, RunStatus
from agent_core.domain.views import PersistedStreamFrame
from agent_core.policy.scopes import PLATFORM_SCOPES
from tests.conftest import INTEGRATION_DIRECTORIES, NETWORK_MODE, _integration_endpoints
from tests.contract.memory_fixtures import memory, trace
from tests.contract.support import NOW, SESSION_ID, principal, run
from tests.integration.m2_support import memory_settings
from tests.real_browser_support import allow_local_browser_relay

ROOT = Path(__file__).resolve().parents[2]


def test_static_suite_blocks_network_egress() -> None:
    with (
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client,
        pytest.raises(RuntimeError, match=r"blocked network.*203\.0\.113\.1"),
    ):
        client.connect(("203.0.113.1", 443))


@pytest.mark.parametrize("entrypoint", ["connect_ex", "sendto", "sendmsg"])
def test_static_suite_blocks_all_socket_egress_entrypoints(entrypoint: str) -> None:
    with (
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client,
        pytest.raises(RuntimeError, match=r"blocked network.*203\.0\.113\.1"),
    ):
        if entrypoint == "connect_ex":
            client.connect_ex(("203.0.113.1", 443))
        elif entrypoint == "sendto":
            client.sendto(b"probe", ("203.0.113.1", 443))
        else:
            client.sendmsg([b"probe"], [], 0, ("203.0.113.1", 443))


def test_integration_mode_permits_only_configured_database_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://127.0.0.1:9/agent")
    _integration_endpoints.cache_clear()
    token = NETWORK_MODE.set("integration")
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.connect_ex(("127.0.0.1", 9))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            assert client.sendto(b"probe", ("127.0.0.1", 9)) == 5
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            assert client.sendmsg([b"probe"], [], 0, ("127.0.0.1", 9)) == 5
    finally:
        NETWORK_MODE.reset(token)
        _integration_endpoints.cache_clear()


def test_required_make_targets_exist() -> None:
    """Keep every documented development and verification target available."""
    text = (ROOT / "Makefile").read_text(encoding="utf-8")
    for target in (
        "install",
        "format",
        "lint",
        "typecheck",
        "test",
        "check",
        "db-up",
        "migrate",
        "env-pull",
        "test-static",
        "test-contract",
        "test-fast",
        "test-integration",
        "test-live",
        "test-apple",
        "test-apple-ui",
        "test-apple-ui-macos",
        "test-apple-ui-ios",
        "test-deploy",
        "browser-image",
        "test-browser-image",
        "production-check",
        "client-build",
        "docs",
        "website-install",
        "test-website",
        "cockpit-install",
        "test-cockpit",
        "cockpit-builder-image",
        "code-sandbox-image",
        "cockpit-runtime",
    ):
        assert f"{target}:" in text
    # The real-runtime gates build widgets in the builder image (Milestone 35).
    assert re.search(r"^test-sandbox: sandbox-image cockpit-builder-image$", text, re.M)

    assert "docker inspect --format '{{.State.Health.Status}}'" in text
    assert "docker compose ps --status healthy" not in text


def test_migrations_env_escapes_percent_signs_in_database_url() -> None:
    """``migrations/env.py`` hands ``DATABASE_URL`` to Alembic's ConfigParser-backed
    config, whose ``%`` interpolation would reject a percent-encoded password; the
    offline run exercises that binding without a database."""
    completed = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "--sql", "head"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={
            **os.environ,
            "DATABASE_URL": "postgresql+asyncpg://" + "agent:p%40ss@localhost:5432/agent",
        },
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "COMMIT;" in completed.stdout


def _make_target(makefile: str, target: str) -> str:
    match = re.search(rf"^{re.escape(target)}:.*?(?=^\S|\Z)", makefile, re.M | re.S)
    assert match is not None, f"{target} is not a Makefile target"
    return match.group(0)


def test_local_mac_ui_lane_runs_the_unchanged_target_inside_a_vm() -> None:
    """Keep the local macOS UI cases off the owner's desktop."""
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "scripts/run_apple_ui_macos_vm.sh" in _make_target(makefile, "test-apple-ui-macos-vm")
    aggregate = _make_target(makefile, "test-apple-ui")
    assert "test-apple-ui-macos-vm" in aggregate
    assert "test-apple-ui-macos\n" not in aggregate
    script = (ROOT / "scripts" / "run_apple_ui_macos_vm.sh").read_text(encoding="utf-8")
    # The guest runs the same target CI runs; the host never opens a VM window.
    assert "set -- make test-apple-ui-macos" in script
    assert "tart run --no-graphics" in script


def test_every_mac_capable_ui_journey_is_in_the_mac_lane() -> None:
    """The Mac lane is an explicit allowlist; a journey left off it runs nowhere.

    Six journeys added between 2026-09-25 and 2026-10-21 were never listed, so
    three `#if os(macOS)` journeys (the Chat right panel, the Email budget
    pause) had no lane at all. Every journey the macOS build compiles must be
    named here; only `#if os(iOS)` journeys belong to the iOS lane alone.
    """
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    lane = _make_target(makefile, "test-apple-ui-macos")
    listed = set(re.findall(r"ConversationNavigationUITests/(test\w+)", lane))
    source = (
        ROOT / "clients" / "apple" / "VeetbotUITests" / "ConversationNavigationUITests.swift"
    ).read_text(encoding="utf-8")
    guards: list[str] = []
    mac_capable: set[str] = set()
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith("#if"):
            guards.append(stripped)
        elif stripped.startswith("#else"):
            guards[-1] = "#else " + guards[-1]
        elif stripped.startswith("#endif"):
            guards.pop()
        elif (match := re.match(r"func (test\w+)\(", stripped)) and not any(
            "os(iOS)" in guard and not guard.startswith("#else") for guard in guards
        ):
            mac_capable.add(match.group(1))
    assert mac_capable, "the journey file lost its tests"
    assert mac_capable - listed == set(), sorted(mac_capable - listed)
    assert listed - mac_capable == set(), sorted(listed - mac_capable)


def test_env_pull_writes_the_dotenv_from_doppler_without_exposing_values() -> None:
    body = _make_target((ROOT / "Makefile").read_text(encoding="utf-8"), "env-pull")
    # Doppler is the source of truth. The fetch prints to a redirected file
    # descriptor and leaves no second plaintext copy behind.
    assert "doppler secrets download --format=env --no-file --no-fallback" in body
    # The replacement is atomic and owner-only, and a failed fetch leaves the
    # existing .env in place rather than truncating it.
    assert 'chmod 600 "$$tmp"' in body
    assert 'mv -f "$$tmp"' in body
    assert 'rm -f "$$tmp"' in body
    # A missing CLI fails with a message naming what to install.
    assert "command -v doppler" in body


def test_generated_dotenv_temporary_files_cannot_be_committed() -> None:
    # The fetch writes to a temporary file beside .env so that the replacement
    # is atomic. A hard kill between creating it and moving it into place would
    # leave plaintext secrets in the working tree, so the pattern is ignored
    # and cannot collide with the tracked .env.example.
    body = _make_target((ROOT / "Makefile").read_text(encoding="utf-8"), "env-pull")
    assert 'mktemp "$(CURDIR)/.env.tmp.XXXXXX"' in body
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").split()
    assert ".env.tmp.*" in ignored


def test_install_does_not_require_doppler_authentication() -> None:
    # A fresh clone and the chunk sidecar have no Doppler credentials, so the
    # documented .env.example path must keep working without env-pull.
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert re.search(r"^install:[ \t]*$", makefile, re.M) is not None


def test_doppler_binding_pins_the_development_project_and_config() -> None:
    document = yaml.safe_load((ROOT / "doppler.yaml").read_text(encoding="utf-8"))
    assert document["setup"] == {"project": "veetbot", "config": "dev"}


def test_apple_app_target_compiles_every_production_swift_source() -> None:
    apple = ROOT / "clients" / "apple"
    project = (apple / "Veetbot.xcodeproj" / "project.pbxproj").read_text(encoding="utf-8")
    app_sources = project.split("/* Begin PBXSourcesBuildPhase section */", 1)[1].split(
        "runOnlyForDeploymentPostprocessing", 1
    )[0]
    compiled_names = set(re.findall(r"/\* (\w+\.swift) in Sources \*/", app_sources))
    source_names = {path.name for path in (apple / "Veetbot").rglob("*.swift")}
    assert source_names <= compiled_names, sorted(source_names - compiled_names)


def test_apple_target_declares_phone_and_tablet_orientations() -> None:
    project = (ROOT / "clients" / "apple" / "Veetbot.xcodeproj" / "project.pbxproj").read_text(
        encoding="utf-8"
    )
    phone = (
        "INFOPLIST_KEY_UISupportedInterfaceOrientations_iPhone = "
        '"UIInterfaceOrientationPortrait UIInterfaceOrientationLandscapeLeft '
        'UIInterfaceOrientationLandscapeRight";'
    )
    tablet = (
        "INFOPLIST_KEY_UISupportedInterfaceOrientations_iPad = "
        '"UIInterfaceOrientationPortrait UIInterfaceOrientationPortraitUpsideDown '
        'UIInterfaceOrientationLandscapeLeft UIInterfaceOrientationLandscapeRight";'
    )

    assert project.count(phone) == 2
    assert project.count(tablet) == 2


def test_apple_target_declares_only_exempt_encryption() -> None:
    project = (ROOT / "clients" / "apple" / "Veetbot.xcodeproj" / "project.pbxproj").read_text(
        encoding="utf-8"
    )

    assert project.count("INFOPLIST_KEY_ITSAppUsesNonExemptEncryption = NO;") == 2


def test_every_database_role_example_skips_the_client_certificate_probe() -> None:
    # Every unit runs with ProtectHome=true. Without PGSSLMODE=disable, asyncpg
    # stats ~/.postgresql/postgresql.key, gets EACCES, and the role exits.
    examples = sorted((ROOT / "deploy").glob("*.env.example"))
    with_database = [
        example
        for example in examples
        if any(
            line.startswith("DATABASE_URL=")
            for line in example.read_text(encoding="utf-8").splitlines()
        )
    ]
    assert {example.name for example in with_database} >= {
        "veetbot.env.example",
        "veetbot-call.env.example",
        "veetbot-call-ingress.env.example",
    }
    missing = [
        example.name
        for example in with_database
        if "PGSSLMODE=disable" not in example.read_text(encoding="utf-8").splitlines()
    ]
    assert missing == []


def test_production_environment_preserves_process_boundaries() -> None:
    deploy = ROOT / "deploy"
    environment = (deploy / "veetbot.env.example").read_text(encoding="utf-8")
    assert "DEPLOYMENT_MODE=production" in environment
    assert "AUTH_MODE=token" in environment
    assert "SANDBOX_MECHANISM=gvisor" in environment
    assert "AGENT_ARTIFACT_ROOT=/var/lib/veetbot/artifacts" in environment
    assert "REQUIRED_RANDOM_TOKEN" in environment
    assert "POSTGRES_PORT=REQUIRED_FREE_LOOPBACK_PORT" in environment
    assert environment.count("REQUIRED_FREE_LOOPBACK_PORT") == 2
    assert "COMPOSE_PROJECT_NAME=veetbot" in environment
    assert "PGSSLMODE=disable" in environment
    assert "WEB_SEARCH_PROVIDER=disabled" in environment
    assert "WEB_FETCH_PROVIDER=disabled" in environment
    assert "WEB_SEARCH_PROVIDERS=" in environment
    assert "WEB_FETCH_PROVIDERS=" in environment
    assert "JUDGMENT_PROVIDER=disabled" in environment
    assert "AGENT_POLICY_ADVISORY_OBSERVE_ENABLED=0" in environment
    assert "BROWSER_PROVIDER=disabled" in environment
    assert "BROWSER_PROFILE_SERVICE_URL=https://browser.veetbot.com" in environment
    assert "BROWSER_PROFILE_CEREMONY_BASE_URL=https://browser.veetbot.com" in environment
    assert "BROWSER_PROFILE_DEVICE_SIGN_IN_ENABLED=true" in environment.splitlines()
    assert "BROWSER_PROFILE_CONTROL_PLANE_CREDENTIAL_FILE=" not in environment
    assert "AGENT_EXECUTION_SERVICE_SOCKET=/run/veetbot/execution.sock" in environment
    example_values = dict(
        line.split("=", 1)
        for line in environment.splitlines()
        if "=" in line and not line.startswith("#")
    )
    assert "BROWSER_PROFILE_CONTROL_PLANE_CREDENTIAL_FILE" not in example_values
    assert example_values["BROWSER_PROFILE_SERVICE_AUTH_FILE"].endswith(
        "browser-profile-service-auth"
    )
    template_lines = environment.splitlines()
    assert "TAVILY_API_KEY=" in template_lines
    assert "FIRECRAWL_API_KEY=" in template_lines
    assert "KEENABLE_API_KEY=" in template_lines
    assert "TYPESAFE_API_KEY=" in template_lines
    configured_scopes = next(
        line.removeprefix("AUTH_SCOPES=").split(",")
        for line in environment.splitlines()
        if line.startswith("AUTH_SCOPES=")
    )
    assert set(configured_scopes) <= PLATFORM_SCOPES


def test_deployment_validation_rejects_shared_browser_credential_path() -> None:
    shared_path = "/etc/veetbot/secrets/browser-profile-service-auth"
    shared = {
        "BROWSER_PROFILE_CONTROL_PLANE_CREDENTIAL_FILE": shared_path,
        "BROWSER_PROFILE_SERVICE_AUTH_FILE": shared_path,
    }
    failures = production_check._browser_credential_failures(shared)
    assert failures
    assert "different files" in failures[0]

    distinct = {
        "BROWSER_PROFILE_CONTROL_PLANE_CREDENTIAL_FILE": (
            "/etc/veetbot/secrets/browser-control-plane-credential"
        ),
        "BROWSER_PROFILE_SERVICE_AUTH_FILE": shared_path,
    }
    assert production_check._browser_credential_failures(distinct) == []
    assert production_check._browser_credential_failures({}) == []


def test_deployment_validation_rejects_aliased_browser_credential_paths(
    tmp_path: Path,
) -> None:
    # A `..` alias of the same file must be rejected like the literal path.
    dotted = {
        "BROWSER_PROFILE_CONTROL_PLANE_CREDENTIAL_FILE": (
            "/etc/veetbot/secrets/../secrets/browser-profile-service-auth"
        ),
        "BROWSER_PROFILE_SERVICE_AUTH_FILE": "/etc/veetbot/secrets/browser-profile-service-auth",
    }
    assert production_check._browser_credential_failures(dotted)

    # A symlinked parent directory reaching the same file must be rejected.
    real = tmp_path / "real"
    real.mkdir()
    (real / "auth").write_text("credential\n", encoding="utf-8")
    (tmp_path / "alias").symlink_to(real, target_is_directory=True)
    symlinked = {
        "BROWSER_PROFILE_CONTROL_PLANE_CREDENTIAL_FILE": str(tmp_path / "alias" / "auth"),
        "BROWSER_PROFILE_SERVICE_AUTH_FILE": str(real / "auth"),
    }
    assert production_check._browser_credential_failures(symlinked)


def test_deployment_validation_rejects_hard_linked_browser_credential_paths(
    tmp_path: Path,
) -> None:
    # Hard links share an inode but resolve to distinct paths, so identity
    # must be compared with samefile when both files exist.
    original = tmp_path / "browser-profile-service-auth"
    original.write_text("credential\n", encoding="utf-8")
    linked = tmp_path / "browser-control-plane-credential"
    os.link(original, linked)
    hard_linked = {
        "BROWSER_PROFILE_CONTROL_PLANE_CREDENTIAL_FILE": str(linked),
        "BROWSER_PROFILE_SERVICE_AUTH_FILE": str(original),
    }
    assert production_check._browser_credential_failures(hard_linked)


def test_device_sign_in_verification_has_room_for_both_browser_processes() -> None:
    """The two verification loads exhausted /tmp at 128 MiB and crashed Chromium."""
    production_compose = yaml.safe_load(
        (ROOT / "deploy" / "docker-compose.production.yml").read_text(encoding="utf-8")
    )
    profile_service = production_compose["services"]["browser-profile-service"]

    # Playwright's Chromium redirects shared-memory files into /tmp. Its two
    # verification processes need this space within the container cap. Headed,
    # the pair measured about 1.1 GiB and 370 processes and threads, and the
    # container budgets a gibibyte for each browser the service admits (ADR-0145).
    assert profile_service["tmpfs"] == ["/tmp:rw,noexec,nosuid,nodev,size=512m"]
    assert profile_service["mem_limit"] == f"{MAXIMUM_LIVE_BROWSERS}g"
    assert profile_service["pids_limit"] == 1024
    assert profile_service["read_only"] is True


def test_production_compose_preserves_browser_profile_isolation() -> None:
    deploy = ROOT / "deploy"
    production_compose = yaml.safe_load(
        (deploy / "docker-compose.production.yml").read_text(encoding="utf-8")
    )
    profile_service = production_compose["services"]["browser-profile-service"]
    assert profile_service["user"] == "65532:65532"
    assert profile_service["read_only"] is True
    assert profile_service["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in profile_service["security_opt"]
    assert profile_service["networks"] == [
        "browser-profile-private",
        "browser-profile-egress",
    ]
    assert profile_service["ports"] == ["127.0.0.1:${BROWSER_PROFILE_PORT:-8081}:8080"]
    assert profile_service["pids_limit"] == 1024
    assert profile_service["mem_limit"] == "3g"
    assert profile_service["cpus"] == 2.0
    assert profile_service["shm_size"] == "256m"
    assert profile_service["environment"] == {
        "BROWSER_PROFILE_SERVICE_AUTH_FILE": "/run/secrets/browser-profile-service-auth",
        "BROWSER_PROFILE_SESSION_SECRET_FILE": "/run/secrets/browser-profile-session-secret",
        "BROWSER_PROFILE_KEY_DIR": "/run/secrets/browser-profile-keys",
        "BROWSER_PROFILE_MATERIAL_ROOT": "/var/lib/veetbot/browser-profiles",
        "BROWSER_PROFILE_BIND_HOST": "0.0.0.0",  # noqa: S104 - boundary fixture
        "BROWSER_PROFILE_BIND_PORT": "8080",
        "BROWSER_PROFILE_CEREMONY_BASE_URL": "${BROWSER_PROFILE_CEREMONY_BASE_URL}",
        # ADR-0128 kill switch: on unless the release environment says false.
        "BROWSER_PROFILE_DEVICE_SIGN_IN_ENABLED": "${BROWSER_PROFILE_DEVICE_SIGN_IN_ENABLED:-true}",
    }
    mounts = profile_service["volumes"]
    assert mounts == [
        "${BROWSER_PROFILE_SERVICE_AUTH_FILE}:/run/secrets/browser-profile-service-auth:ro",
        "${BROWSER_PROFILE_SESSION_SECRET_FILE}:/run/secrets/browser-profile-session-secret:ro",
        "${BROWSER_PROFILE_KEY_DIR}:/run/secrets/browser-profile-keys:ro",
        "browser-profile-material:/var/lib/veetbot/browser-profiles",
    ]
    assert not any("docker.sock" in mount for mount in mounts)
    assert "postgres" not in profile_service.get("depends_on", {})
    assert production_compose["networks"]["browser-profile-private"]["internal"] is True
    assert production_compose["networks"]["browser-profile-egress"]["internal"] is False
    assert "browser-profile-material" in production_compose["volumes"]


def test_optional_account_catalog_mount_is_isolated_and_read_only() -> None:
    overlay = yaml.safe_load(
        (ROOT / "deploy/docker-compose.browser-verification.yml").read_text(encoding="utf-8")
    )
    assert set(overlay["services"]) == {"browser-profile-service"}
    service = overlay["services"]["browser-profile-service"]
    assert set(service) == {"environment", "volumes"}
    target = "/run/secrets/browser-profile-verification.json"
    assert service["environment"] == {"BROWSER_PROFILE_VERIFICATION_FILE": target}
    assert service["volumes"] == [
        {
            "type": "bind",
            "source": "${BROWSER_PROFILE_VERIFICATION_FILE:?private catalog path required}",
            "target": target,
            "read_only": True,
            "bind": {"create_host_path": False},
        }
    ]


def test_browser_profile_dockerfile_preserves_process_isolation() -> None:
    deploy = ROOT / "deploy"
    profile_dockerfile = (deploy / "browser-profile-service.Dockerfile").read_text(encoding="utf-8")
    assert "USER 65532:65532" in profile_dockerfile
    assert 'ENTRYPOINT ["browser-profile-service"]' in profile_dockerfile
    assert "execution/sandbox.Dockerfile" not in profile_dockerfile
    assert "uv sync --frozen --no-dev" in profile_dockerfile
    assert "pip install --no-cache-dir /opt/veetbot" not in profile_dockerfile
    assert "chmod 0700 /var/lib/veetbot/browser-profiles" in profile_dockerfile
    assert "PLAYWRIGHT_BROWSERS_PATH=/ms-playwright" in profile_dockerfile
    assert "playwright install --with-deps chromium" in profile_dockerfile


def test_browser_profile_image_carries_the_ceremony_display_server() -> None:
    """A headed ceremony needs Xvfb in the shared browser layer, above the source copy."""

    profile_dockerfile = (ROOT / "deploy" / "browser-profile-service.Dockerfile").read_text(
        encoding="utf-8"
    )
    display_server = profile_dockerfile.index("apt-get install -y --no-install-recommends xvfb")
    browser_layer = profile_dockerfile.index("playwright install --with-deps chromium")
    source_copy = profile_dockerfile.index("COPY src /opt/veetbot/src")
    assert browser_layer < display_server < source_copy


def test_browser_profile_image_carries_the_chromium_managed_policy() -> None:
    """No launch switch stops the dictionary download; Chromium's flavours differ (ADR-0146)."""

    profile_dockerfile = (ROOT / "deploy" / "browser-profile-service.Dockerfile").read_text(
        encoding="utf-8"
    )
    policy = profile_dockerfile.index("""'{"SpellcheckLanguageBlocklist": ["en-US"]}'""")
    browser_layer = profile_dockerfile.index("playwright install --with-deps chromium")
    source_copy = profile_dockerfile.index("COPY src /opt/veetbot/src")
    assert browser_layer < policy < source_copy
    # Chrome for Testing, which Playwright installs on x86_64, and the Chromium
    # build it installs on arm64 read managed policy from different directories.
    for directory in ("/etc/opt/chrome_for_testing/policies", "/etc/chromium/policies"):
        assert profile_dockerfile.count(f"{directory}/managed/veetbot.json") == 1


def test_browser_profile_dockerfile_caches_runtime_layers_before_source() -> None:
    """Dependency and browser layers precede the source copy so releases share them."""

    deploy = ROOT / "deploy"
    profile_dockerfile = (deploy / "browser-profile-service.Dockerfile").read_text(encoding="utf-8")
    lock_copy = profile_dockerfile.index("COPY pyproject.toml uv.lock /opt/veetbot/")
    dependency_layer = profile_dockerfile.index(
        "uv sync --frozen --no-dev --no-editable --no-install-project"
    )
    browser_layer = profile_dockerfile.index("playwright install --with-deps chromium")
    source_copy = profile_dockerfile.index("COPY src /opt/veetbot/src")
    project_layer = profile_dockerfile.rindex("uv sync --frozen --no-dev --no-editable")
    assert lock_copy < dependency_layer < browser_layer < source_copy < project_layer
    assert "COPY pyproject.toml uv.lock README.md" not in profile_dockerfile


def test_systemd_units_preserve_role_boundaries() -> None:
    deploy = ROOT / "deploy"
    units = deploy / "systemd"
    api = (units / "veetbot-api.service").read_text(encoding="utf-8")
    worker = (units / "veetbot-worker.service").read_text(encoding="utf-8")
    async_worker = (units / "veetbot-async-worker.service").read_text(encoding="utf-8")
    execution = (units / "veetbot-execution.service").read_text(encoding="utf-8")
    maintenance = (units / "veetbot-maintenance.service").read_text(encoding="utf-8")
    scheduler = (units / "veetbot-schedule.service").read_text(encoding="utf-8")
    notify = (units / "veetbot-notify.service").read_text(encoding="utf-8")
    schedule_environment = (deploy / "veetbot-schedule.env.example").read_text(encoding="utf-8")
    notify_environment = (deploy / "veetbot-notify.env.example").read_text(encoding="utf-8")
    shared_environment = (deploy / "veetbot.env.example").read_text(encoding="utf-8")
    assert "agent api" in api
    assert cli_main.API_BIND_HOST == "127.0.0.1"
    assert "SupplementaryGroups=docker" not in api
    assert "agent worker --role interactive" in worker
    assert "SupplementaryGroups=docker" not in worker
    assert "agent worker --role async" in async_worker
    assert "SupplementaryGroups=docker" not in async_worker
    assert "agent execution-service" in execution
    # The service admits only the production images (docs/plan/cockpit.md, ADR-0281).
    assert (
        "--allow-image agent-core-sandbox:production "
        "--allow-image veetbot-cockpit-builder:production "
        "--allow-image veetbot-code-sandbox:production"
    ) in execution
    assert "--runtime" not in execution
    assert "User=veetbot-exec" in execution
    assert "DynamicUser=yes" in execution.splitlines()
    assert "Group=veetbot" in execution.splitlines()
    assert "SupplementaryGroups=docker" in execution
    assert "/run/docker.sock" in execution
    assert "/var/run/docker.sock" not in execution
    for unit in (api, worker, async_worker, maintenance, scheduler, notify):
        assert "/run/docker.sock" not in unit
        assert "/var/run/docker.sock" not in unit
    assert "EnvironmentFile=" not in execution
    assert "veetbot-execution.service" in worker
    assert "veetbot-execution.service" in async_worker
    # ADR-0067: dependents require and order after the execution service; an
    # explicit restart of it propagates through Requires=, while its own
    # on-failure recovery propagates nowhere because nothing binds to it.
    for dependent in (worker, async_worker, maintenance):
        lines = dependent.splitlines()
        assert "Requires=veetbot-execution.service" in lines
        assert any(
            line.startswith("After=") and "veetbot-execution.service" in line.split()
            for line in lines
        )
    assert "Restart=on-failure" in execution.splitlines()
    for unit in (api, worker, async_worker, execution, maintenance, scheduler, notify):
        assert not any(line.startswith(("BindsTo=", "PartOf=")) for line in unit.splitlines())
    assert "agent worker --role maintenance" in maintenance
    assert "SupplementaryGroups=docker" not in maintenance
    assert "agent worker --role schedule" in scheduler
    assert "SupplementaryGroups=docker" not in scheduler
    assert "SANDBOX_MECHANISM=" not in schedule_environment
    assert "AGENT_EXECUTION_SERVICE_SOCKET=" not in schedule_environment
    assert "ReadWritePaths=" not in scheduler
    assert "EnvironmentFile=/etc/veetbot/veetbot-schedule.env" in scheduler
    assert "EnvironmentFile=/etc/veetbot/veetbot.env" not in scheduler
    assert "UnsetEnvironment=" not in scheduler
    assert "DATABASE_URL=" in schedule_environment
    assert "AGENT_SCHEDULE_WORKER_ENABLED=1" in schedule_environment
    assert "AGENT_EMAIL_ENABLED=0" in schedule_environment
    assert "GMAIL_ACCOUNTS_FILE=" in schedule_environment
    assert "AGENT_NOTIFICATION_API_ENABLED=0" in schedule_environment
    assert "AGENT_NOTIFICATION_DISPATCH_ENABLED=0" in schedule_environment
    assert not {
        "AUTH_TOKEN",
        "VEETBOT_OPENAI_KEY",
        "ANTHROPIC_API_KEY",
        "TAVILY_API_KEY",
        "FIRECRAWL_API_KEY",
        "KEENABLE_API_KEY",
        "TYPESAFE_API_KEY",
        "BROWSER_PROFILE_CONTROL_PLANE_CREDENTIAL_FILE",
        "GMAIL_READ_CREDENTIAL_FILE",
        "GMAIL_WRITE_CREDENTIAL_FILE",
        "GMAIL_SEND_CREDENTIAL_FILE",
        "SVP_CREDENTIAL_FILE",
    } & {line.partition("=")[0] for line in schedule_environment.splitlines()}
    assert "agent worker --role notify" in notify
    assert "EnvironmentFile=/etc/veetbot/veetbot-notify.env" in notify
    assert "EnvironmentFile=/etc/veetbot/veetbot.env" not in notify
    assert "SupplementaryGroups=docker" not in notify
    assert "ReadWritePaths=" not in notify
    assert "AGENT_NOTIFICATION_API_ENABLED=1" in notify_environment
    assert "AGENT_NOTIFICATION_DISPATCH_ENABLED=1" in notify_environment
    assert "PUSH_PROVIDER=apns" in notify_environment
    assert {
        "DATABASE_URL",
        "APNS_KEY_FILE",
        "APNS_KEY_ID",
        "APNS_TEAM_ID",
        "APNS_TOPIC",
    } <= {line.partition("=")[0] for line in notify_environment.splitlines()}
    assert not {
        "AUTH_TOKEN",
        "VEETBOT_OPENAI_KEY",
        "ANTHROPIC_API_KEY",
        "TAVILY_API_KEY",
        "FIRECRAWL_API_KEY",
        "KEENABLE_API_KEY",
        "TYPESAFE_API_KEY",
        "BROWSER_PROFILE_CONTROL_PLANE_CREDENTIAL_FILE",
        "SANDBOX_MECHANISM",
        "AGENT_EXECUTION_SERVICE_SOCKET",
    } & {line.partition("=")[0] for line in notify_environment.splitlines()}
    assert "APNS_KEY_FILE=" not in shared_environment
    assert "APNS_KEY_FILE=" not in schedule_environment
    assert all(
        "EnvironmentFile=/etc/veetbot/veetbot.env" in unit
        for unit in (api, worker, async_worker, maintenance)
    )
    assert all(
        "EnvironmentFile=-/opt/veetbot/current/.release.env" in unit
        for unit in (api, worker, async_worker, maintenance)
    )
    credential_source = (
        "LoadCredential=browser-control-plane:/etc/veetbot/secrets/browser-control-plane-credential"
    )
    credential_environment = (
        "Environment=BROWSER_PROFILE_CONTROL_PLANE_CREDENTIAL_FILE=%d/browser-control-plane"
    )
    assert all(
        credential_source in unit and credential_environment in unit
        for unit in (api, worker, async_worker, maintenance)
    )
    assert credential_source not in execution
    assert credential_environment not in execution


def test_deployment_accounts_and_documentation_are_separated() -> None:
    deployment = (ROOT / "docs" / "deployment.md").read_text(encoding="utf-8")
    normalized = " ".join(deployment.split())

    assert "useradd --system --create-home --shell /bin/bash veetbot-deploy" in deployment
    assert "useradd --system --no-create-home --shell /usr/sbin/nologin veetbot" in deployment
    assert "useradd --system --no-create-home --shell /usr/sbin/nologin veetbot-exec" in deployment
    assert "usermod -aG docker veetbot-deploy" in deployment
    assert "usermod -aG docker veetbot-exec" in deployment
    assert "usermod -aG docker veetbot\n" not in deployment
    assert "chown -R veetbot-deploy:veetbot /opt/veetbot" in deployment
    assert "application services have no Docker-socket access" in normalized
    assert (
        "replace `/run/veetbot/execution.sock` with an authenticated network "
        "transport while preserving the `ExecutionEnvironment` port"
    ) in normalized
    assert "without changing the port" not in deployment
    assert "public key for the `veetbot-deploy` account" in deployment


def test_nginx_deployment_test_exercises_declared_gnu_toolchain() -> None:
    harness = (ROOT / "deploy" / "nginx" / "deploy.test.sh").read_text(encoding="utf-8")
    deployment = (ROOT / "docs" / "deployment.md").read_text(encoding="utf-8")

    for command in ("MV", "SHA256SUM", "TAR", "FIND", "FLOCK"):
        assert f"GNU_{command}=" in harness
        assert f"VEETBOT_TEST_GNU_{command}" in harness
    assert "brew install coreutils gnu-tar findutils util-linux" in deployment


def test_documentation_verification_reads_the_resolved_release_identity() -> None:
    deployment = (ROOT / "docs" / "deployment.md").read_text(encoding="utf-8")

    assert 'docs_release="$(readlink -f /opt/veetbot/shared/docs/current)"' in deployment
    assert 'test "$(cat "$docs_release/release.txt")" = "$VEETBOT_RELEASE_ID"' in deployment


def test_manual_rollback_checks_pending_collector_widgets_before_either_switch() -> None:
    deployment = (ROOT / "docs" / "deployment.md").read_text(encoding="utf-8")
    manual = deployment.partition("## Manual rollback")[2]
    assert "check_collector_handoffs()" in manual
    assert "FROM cockpit_commit_outbox" in manual
    assert "collector_revision" in manual
    guard = manual.split("check_collector_handoffs() {", 1)[1].split("check_script_handoffs()", 1)[
        0
    ]
    assert "cockpit.install.pending" in guard
    assert "NOT EXISTS" in guard and "p.derivation_key || ':finished'" in guard
    assert "resume_pending" in guard and "WidgetScheduleCreation" in guard
    for target, pointer in (("target", "app_next"), ("previous_target", "app_restore")):
        probe = manual.index(f'check_collector_handoffs "${target}"')
        switch = manual.index(f'mv -Tf "${pointer}" /opt/veetbot/current')
        assert manual.rfind('systemctl stop "${managed_units[@]}"', 0, probe) >= 0
        assert probe < switch


def test_manual_rollback_keeps_documentation_and_application_releases_aligned() -> None:
    deployment = (ROOT / "docs" / "deployment.md").read_text(encoding="utf-8")
    manual = deployment.partition("## Manual rollback")[2].partition("## Accepted limitations")[0]
    app_precondition = 'grep -Fqx "VEETBOT_RELEASE_ID=$target_id" "$target/.release.env"'
    docs_precondition = 'test "$(cat "$docs_target/release.txt")" = "$target_id"'
    website_precondition = 'test "$(cat "$website_target/release.txt")" = "$target_id"'
    image_validation = 'docker image inspect "agent-core-sandbox:$target_id"'
    image_tag = 'docker tag "agent-core-sandbox:$target_id" agent-core-sandbox:production'
    readiness_identity = 'tolower($1) == "x-veetbot-release"'
    unit_process_validation = 'test "$process_cwd" = "$release_path"'
    app_switch = 'mv -Tf "$app_next" /opt/veetbot/current'
    docs_switch = 'mv -Tf "$docs_next" /opt/veetbot/shared/docs/current'
    website_switch = 'mv -Tf "$website_next" /opt/veetbot/shared/website/current'
    writer_stop = 'sudo systemctl stop "${managed_units[@]}"'
    compatibility_query = "SELECT count(*) FROM schedule_revisions"
    external_timeout = "timeout --signal=TERM --kill-after=5s 20s"
    connection_timeout = "--env PGCONNECT_TIMEOUT=5"
    statement_timeout = "--env 'PGOPTIONS=-c statement_timeout=5000 -c row_security=off'"
    required_units = (
        "veetbot-execution",
        "veetbot-maintenance",
        "veetbot-worker",
        "veetbot-async-worker",
        "veetbot-api",
    )

    assert 'docs_target="/opt/veetbot/shared/docs/releases/$target_id"' in manual
    assert 'website_target="/opt/veetbot/shared/website/releases/$target_id"' in manual
    assert 'test -d "$docs_target"' in manual
    assert 'test -f "$docs_target/release.txt"' in manual
    assert app_precondition in manual
    assert docs_precondition in manual
    assert website_precondition in manual
    assert 'test -d "$previous_website_target"' in manual
    assert 'test -f "$previous_website_target/release.txt"' in manual
    assert image_validation in manual
    assert image_tag in manual
    assert readiness_identity in manual
    assert "IGNORECASE" not in manual
    verifier = manual.split("verify_running_release() {", 1)[1].split("\n}", 1)[0]
    assert unit_process_validation in verifier
    assert 'local release_path="$1"' in verifier
    assert 'verify_running_release "$previous_target"' in manual
    assert 'ln -s "$docs_target" "$docs_next"' in manual
    assert 'ln -s "$website_target" "$website_next"' in manual
    assert docs_switch in manual
    assert website_switch in manual
    unit_list_start = manual.index("managed_units=(")
    unit_list = manual[unit_list_start : manual.index(")", unit_list_start)]
    for unit in required_units:
        assert f"  {unit}" in unit_list
    assert 'for unit in "${managed_units[@]}"; do' in manual
    # The board's runtime manifest returns to the target release's with the app.
    runtime_restore = 'cp "$target/.cockpit-runtime/manifest.json"'
    assert 'if test -f "$target/.cockpit-runtime/manifest.json"; then' in manual
    assert runtime_restore in manual
    # It is the runtime under the artifact root the release used, not a fixed path.
    runtime_root = "printf '%s' \"${AGENT_ARTIFACT_ROOT:-/var/lib/veetbot/artifacts}\""
    assert runtime_root in manual
    assert '"$cockpit_runtime_dir/.manifest.json.next"' in manual
    assert "/var/lib/veetbot/artifacts/cockpit-runtime/" not in manual
    assert manual.index(runtime_root) < manual.index(runtime_restore)
    assert manual.index(app_switch) < manual.index(runtime_restore)
    assert manual.index(image_validation) < manual.index(app_switch)
    assert manual.index(image_validation) < manual.index(docs_switch)
    assert manual.index(image_validation) < manual.index(website_switch)
    assert manual.index(image_tag) < manual.index(app_switch)
    assert manual.index(image_tag) < manual.index(docs_switch)
    assert manual.index(image_tag) < manual.index(website_switch)
    assert manual.index(app_precondition) < manual.index(app_switch)
    assert manual.index(app_precondition) < manual.index(docs_switch)
    assert manual.index(app_precondition) < manual.index(website_switch)
    assert manual.index(docs_precondition) < manual.index(app_switch)
    assert manual.index(docs_precondition) < manual.index(docs_switch)
    assert manual.index(docs_precondition) < manual.index(website_switch)
    assert manual.index(website_precondition) < manual.index(website_switch)
    assert manual.index("flock -w 900 9") < manual.index(writer_stop)
    assert manual.index(writer_stop) < manual.index(compatibility_query)
    assert manual.index(compatibility_query) < manual.index(app_switch)
    assert manual.index(compatibility_query) < manual.index(docs_switch)
    assert manual.index(compatibility_query) < manual.index(website_switch)
    assert external_timeout in manual
    assert connection_timeout in manual
    assert statement_timeout in manual
    restart_position = manual.rindex("sudo systemctl restart")
    validation_position = manual.index('verify_running_release "$target"')
    assert manual.index(app_switch) < restart_position < validation_position
    assert validation_position < manual.index(docs_switch)
    assert validation_position < manual.index(website_switch)
    assert validation_position < manual.rindex("rollback_pending=0")


def test_manual_rollback_has_failure_injection_coverage() -> None:
    harness = (ROOT / "deploy" / "app" / "rollback.test.sh").read_text(encoding="utf-8")
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")

    assert "VEETBOT_TEST_FAIL_DOCS_SWITCH_ONCE" in harness
    assert "VEETBOT_TEST_FAIL_WEBSITE_SWITCH_ONCE" in harness
    assert "VEETBOT_TEST_READY_RELEASE" in harness
    assert "rollback with a mismatched readiness identity unexpectedly succeeded" in harness
    assert "application pointer was not restored" in harness
    assert "documentation pointer was not restored" in harness
    assert "website pointer was not restored" in harness
    assert "production image tag was not restored" in harness
    assert "deploy/app/rollback.test.sh" in makefile


def test_selected_release_retry_observes_rollback_under_lock(tmp_path: Path) -> None:
    config = (ROOT / ".circleci" / "config.yml").read_text()
    stage = config.split("<<'STAGE'", 1)[1].split("\n            STAGE", 1)[0]
    assert stage.index("flock -w 900 9") < stage.index("/shared/rollback-pending")
    stage = stage.replace("/opt/veetbot", str(tmp_path))
    release_id = "20260810-152233-abcdef0"
    release = tmp_path / "releases" / release_id
    release.mkdir(parents=True)
    (release / ".release.env").write_text(f"VEETBOT_RELEASE_ID={release_id}\n")
    (tmp_path / "current").symlink_to(release)
    shared = tmp_path / "shared"
    shared.mkdir()
    receipt = shared / "rollback-pending"
    receipt.touch()
    # The staging shell normally receives an exclusive host lock from flock.
    command = ["bash", "-c", "flock() { return 0; }\n" + stage, "stage", release_id]
    blocked = subprocess.run(command, capture_output=True, text=True, check=False)
    assert blocked.returncode != 0 and "rollback" in blocked.stderr
    receipt.unlink()
    competing = release.parent / "20260810-152244-abcdef1"
    competing.mkdir()
    marker = competing / ".migration-attempt"
    marker.touch()
    blocked = subprocess.run(command, capture_output=True, text=True, check=False)
    assert blocked.returncode != 0 and "recovery" in blocked.stderr
    marker.unlink()
    ready = subprocess.run(command, capture_output=True, text=True, check=True)
    assert "already active" in ready.stdout


def test_release_script_preserves_release_boundaries() -> None:
    deploy = ROOT / "deploy"
    release = (deploy / "app" / "release.sh").read_text(encoding="utf-8")
    assert "flock -w" in release
    upgrade = (
        '"$STAGE/.venv/bin/alembic" -x '
        '"verify_project_catalogs=${AGENT_RECORDS_ENABLED:-0}" upgrade head'
    )
    assert release.index("check_production_deployment.py --skip-database") < release.index(upgrade)
    checkpoint = 'mv -f -- "$ACTIVATION_MARKER.next" "$ACTIVATION_MARKER"'
    profile_switch = release.index("reconcile_browser_profile", release.index(checkpoint))
    assert release.index(upgrade) < release.index(checkpoint) < profile_switch
    assert profile_switch < release.index('mv -Tf "$NEXT_CURRENT"')
    assert "X-Veetbot-Release" not in release
    assert "IGNORECASE" not in release
    assert "VEETBOT_RELEASE_ID" in release
    assert "systemctl enable --now" in release
    assert "VEETBOT_KEEP_RELEASES:-5" in release
    assert "VEETBOT_KEEP_IMAGES:-2" in release
    assert "docker builder prune --all --force --filter until=48h" in release
    assert '--project-name "$COMPOSE_PROJECT_NAME"' in release
    assert "browser-profile-service.Dockerfile" in release
    assert 'up -d --wait --wait-timeout "$HEALTH_TIMEOUT_SECS"' in release
    assert '[[ -f "$BROWSER_PROFILE_SERVICE_AUTH_FILE" ]]' in release
    assert '[[ -f "$BROWSER_PROFILE_SESSION_SECRET_FILE" ]]' in release
    assert '[[ -d "$BROWSER_PROFILE_KEY_DIR" ]]' in release
    assert '[[ -f "$BROWSER_CONTROL_CREDENTIAL_FILE" ]]' in release
    assert release.count("VEETBOT_BROWSER_CONTROL_PLANE_CREDENTIAL_FILE must") == 3
    assert release.count(": $BROWSER_CONTROL_CREDENTIAL_FILE") == 3
    assert "BROWSER_PROFILE_CEREMONY_BASE_URL must be one HTTPS origin" in release
    assert "AGENT_SCHEDULE_WORKER_ENABLED" in release
    assert "scripts/check_schedule_database_permissions.py" in release
    assert "-m scripts.check_schedule_database_permissions" in release
    assert "scripts/check_surface_database_permissions.py" in release
    assert "scripts/database_role_permissions.py" in release
    surface_check = release.split("-m scripts.check_surface_database_permissions", 1)[0]
    assert '. "$SURFACE_ENV_FILE"' in surface_check.rsplit("AGENT_SURFACE_WORKER_ENABLED", 1)[1]
    assert release.index("-m scripts.check_surface_database_permissions") < release.index(
        'mv -Tf "$NEXT_CURRENT" "$CURRENT"'
    )
    assert "veetbot-async-worker" in release
    assert "veetbot-schedule" in release
    assert "veetbot-notify" in release
    assert "AGENT_NOTIFICATION_DISPATCH_ENABLED" in release


def test_nginx_configuration_preserves_public_process_boundaries() -> None:
    deploy = ROOT / "deploy"
    nginx = (ROOT / "nginx" / "veetbot.conf").read_text(encoding="utf-8")
    assert "server_name api.veetbot.com" in nginx
    assert "server_name docs.veetbot.com" in nginx
    assert "proxy_pass http://127.0.0.1:8000" in nginx
    assert "server_name browser.veetbot.com" in nginx
    assert "proxy_pass http://127.0.0.1:8081" in nginx
    assert "/etc/letsencrypt/live/browser.veetbot.com/fullchain.pem" in nginx
    assert "proxy_buffering off" in nginx
    assert "root /opt/veetbot/shared/docs/current" in nginx
    assert "try_files $uri $uri/ =404" in nginx
    assert "server_name veetbot.com" in nginx
    assert "server_name www.veetbot.com" in nginx
    assert "/etc/letsencrypt/live/veetbot.com/fullchain.pem" in nginx
    assert "root /opt/veetbot/shared/website/current" in nginx
    assert "try_files $uri $uri.html $uri/ =404" in nginx
    nginx_deploy = (deploy / "nginx" / "deploy.sh").read_text(encoding="utf-8")
    assert "nginx -t" in nginx_deploy
    assert "rollback" in nginx_deploy
    assert "flock -w" in nginx_deploy
    assert "VEETBOT_EXPECTED_RELEASE_ID" in nginx_deploy
    assert "VEETBOT_DOCS_ROOT" in nginx_deploy
    assert 'DOCS_ROOT="${VEETBOT_DOCS_ROOT:-$DEPLOY_ROOT/shared/docs}"' in nginx_deploy
    assert 'sha256sum "$DOCS_ARCHIVE"' in nginx_deploy
    assert 'mv -Tf "$NEXT_DOCS_CURRENT" "$DOCS_ROOT/current"' in nginx_deploy
    assert "VEETBOT_WEBSITE_ROOT" in nginx_deploy
    assert 'WEBSITE_ROOT="${VEETBOT_WEBSITE_ROOT:-$DEPLOY_ROOT/shared/website}"' in nginx_deploy
    assert 'sha256sum "$WEBSITE_ARCHIVE"' in nginx_deploy
    assert 'mv -Tf "$NEXT_WEBSITE_CURRENT" "$WEBSITE_ROOT/current"' in nginx_deploy


_HANDOFF_LOCATION = (
    'location ~ "^/authentication/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
    '/handoff\\z" {'
)


def test_browser_handoff_location_streams_its_body_and_keeps_the_vhost_limit() -> None:
    """ADR-0128: one handoff streams up to 1 MiB and never reaches Nginx's disk."""

    nginx = (ROOT / "nginx/veetbot.conf").read_text(encoding="utf-8")
    browser = nginx.split("live/browser.veetbot.com/fullchain.pem;", 1)[1]
    browser = browser.split("\nserver {", 1)[0]
    assert browser.count("client_max_body_size 64k;") == 1
    assert browser.count("client_max_body_size 1m;") == 1
    assert nginx.count(_HANDOFF_LOCATION) == 1
    assert _HANDOFF_LOCATION in browser
    handoff = browser.split(_HANDOFF_LOCATION, 1)[1].split("\n    }", 1)[0]
    for directive in (
        "client_max_body_size 1m;",
        "client_body_buffer_size 1m;",
        "client_body_timeout 10s;",
        "proxy_pass http://127.0.0.1:8081;",
        "proxy_http_version 1.1;",
        "proxy_buffering off;",
        "proxy_request_buffering off;",
        "proxy_read_timeout 60s;",
        "proxy_send_timeout 60s;",
    ):
        assert directive in handoff, directive
    assert "$request_body" not in nginx


def test_browser_handoff_location_matches_only_a_canonical_ceremony_path() -> None:
    """ADR-0128 D5: only the service's own spelling of a ceremony path gets the
    1 MiB unbuffered location. Nginx decodes ``%0A`` into ``$uri`` and PCRE's
    ``$`` also matches before a final newline, so the pattern ends at ``\\z``;
    any other path falls to the virtual host's 64k location."""

    nginx = (ROOT / "nginx/veetbot.conf").read_text(encoding="utf-8")
    browser = nginx.split("live/browser.veetbot.com/fullchain.pem;", 1)[1]
    browser = browser.split("\nserver {", 1)[0]
    [pattern] = re.findall(r'location ~ "([^"]*authentication[^"]*)" \{', browser)
    # PCRE's \Z, like its $, allows a final newline; its \z is Python's \Z.
    assert "\\Z" not in pattern
    location = re.compile(pattern.replace("\\z", "\\Z"))
    ceremony = "6f1c0000-0000-4000-8000-00000000c001"

    assert location.search(f"/authentication/{ceremony}/handoff")
    for refused in (
        f"/authentication/{ceremony}/handoff\n",
        f"/authentication/{ceremony.upper()}/handoff",
        f"/authentication/{ceremony.replace('-', '')}/handoff",
        f"/authentication/{'-' * 36}/handoff",
        f"/authentication/{ceremony}/handoff/",
        f"/authentication/{ceremony}/events",
    ):
        assert location.search(refused) is None, repr(refused)


def test_every_tls_server_block_allows_only_tls_1_2_and_1_3() -> None:
    """ADR-0128 D21: the floor holds whichever block is the listener's default."""

    nginx = (ROOT / "nginx/veetbot.conf").read_text(encoding="utf-8")
    blocks = ["server {" + block for block in nginx.split("server {")[1:]]
    tls_blocks = [block for block in blocks if "listen 443" in block]
    assert len(tls_blocks) == 5
    for block in tls_blocks:
        assert block.count("ssl_protocols TLSv1.2 TLSv1.3;") == 1, block.splitlines()[3]
    assert re.findall(r"ssl_protocols[^;]*;", nginx) == ["ssl_protocols TLSv1.2 TLSv1.3;"] * 5


def test_production_preflight_normalizes_missing_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        del args, kwargs
        raise FileNotFoundError("missing")

    monkeypatch.setattr(subprocess, "run", missing)
    result = production_check._run("missing-command")
    assert result.returncode == 127
    assert "missing" in result.stderr


def test_production_preflight_normalizes_command_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def timeout(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        del args, kwargs
        raise subprocess.TimeoutExpired(("slow-command",), 1)

    monkeypatch.setattr(subprocess, "run", timeout)
    result = production_check._run("slow-command", timeout=1)
    assert result.returncode == 124
    assert "timed out" in result.stderr


def test_production_preflight_requires_the_sandbox_builder_and_code_images(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    present = {
        "agent-core-sandbox:20260810-152233-abcdef0",
        "veetbot-code-sandbox:20260810-152233-abcdef0",
    }
    inspected: list[tuple[str, ...]] = []

    def inspect(*command: str, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
        del timeout
        inspected.append(command)
        return subprocess.CompletedProcess(command, 0 if command[-1] in present else 1, "", "")

    monkeypatch.setattr(production_check, "_run", inspect)
    settings = load_settings(
        {
            "DATABASE_URL": "postgresql+asyncpg://" + "agent:agent@localhost:5432/agent",
            "DEPLOYMENT_MODE": "development",
            "AUTH_MODE": "dev",
            "SANDBOX_MECHANISM": "docker",
            "AGENT_SANDBOX_IMAGE": "agent-core-sandbox:20260810-152233-abcdef0",
            "AGENT_COCKPIT_BUILDER_IMAGE": "veetbot-cockpit-builder:20260810-152233-abcdef0",
            "AGENT_CODE_TOOLS_ENABLED": "1",
            "AGENT_CODE_SOURCE_ROOT": str(tmp_path),
            "AGENT_CODE_SANDBOX_IMAGE": "veetbot-code-sandbox:20260810-152233-abcdef0",
        }
    )
    assert production_check._image_failures(settings) == [
        "Cockpit builder image is unavailable: veetbot-cockpit-builder:20260810-152233-abcdef0"
    ]
    present.add("veetbot-cockpit-builder:20260810-152233-abcdef0")
    assert production_check._image_failures(settings) == []
    present.remove("veetbot-code-sandbox:20260810-152233-abcdef0")
    assert production_check._image_failures(settings) == [
        "code sandbox image is unavailable: veetbot-code-sandbox:20260810-152233-abcdef0"
    ]
    present.add("veetbot-code-sandbox:20260810-152233-abcdef0")
    assert {command[:3] for command in inspected} == {("docker", "image", "inspect")}


def test_production_preflight_skips_the_code_image_while_code_tools_are_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host that never enabled code tools has no reason to hold their image."""

    def inspect(*command: str, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
        del timeout
        missing = command[-1].startswith("veetbot-code-sandbox:")
        return subprocess.CompletedProcess(command, 1 if missing else 0, "", "")

    monkeypatch.setattr(production_check, "_run", inspect)
    settings = load_settings(
        {
            "DATABASE_URL": "postgresql+asyncpg://" + "agent:agent@localhost:5432/agent",
            "DEPLOYMENT_MODE": "development",
            "AUTH_MODE": "dev",
            "SANDBOX_MECHANISM": "docker",
        }
    )
    assert production_check._image_failures(settings) == []


def test_production_preflight_requires_the_chat_default_provider_credential(tmp_path: Path) -> None:
    environment = {
        "DATABASE_URL": "postgresql+asyncpg://" + "agent:agent@localhost:5432/agent",
        "DEPLOYMENT_MODE": "development",
        "AUTH_MODE": "dev",
        "SANDBOX_MECHANISM": "docker",
    }
    assert production_check._model_policy_failures(load_settings(environment)) == [
        "production model provider credential is missing: openai"
    ]
    configured = load_settings({**environment, "VEETBOT_OPENAI_KEY": "synthetic-key"})
    assert production_check._model_policy_failures(configured) == []

    overlay = tmp_path / "models" / "policies.yaml"
    overlay.parent.mkdir(parents=True)
    overlay.write_text("model_policies:\n  astra:\n    provider: ollama\n", encoding="utf-8")
    local = load_settings({**environment, "AGENT_CONFIG_DIR": str(tmp_path)})
    assert production_check._model_policy_failures(local) == []


def test_compose_has_one_healthy_postgres_service() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    assert set(compose["services"]) == {"postgres"}
    postgres = compose["services"]["postgres"]
    assert postgres["image"] == "veetbot-postgres:16-alpine-vector0.8.7"
    assert postgres["build"] == {"context": ".", "dockerfile": "deploy/postgres.Dockerfile"}
    assert postgres["environment"] == {
        "POSTGRES_DB": "${POSTGRES_DB:-agent}",
        "POSTGRES_USER": "${POSTGRES_USER:-agent}",
        "POSTGRES_PASSWORD": "${POSTGRES_PASSWORD:-agent}",
    }
    assert postgres["ports"] == ["127.0.0.1:${POSTGRES_PORT:-5432}:5432"]
    assert postgres["volumes"] == ["agent-pgdata:/var/lib/postgresql/data"]
    assert postgres["healthcheck"] == {
        "test": [
            "CMD-SHELL",
            "pg_isready -U ${POSTGRES_USER:-agent} -d ${POSTGRES_DB:-agent}",
        ],
        "interval": "2s",
        "timeout": "2s",
        "retries": 30,
    }
    assert set(compose["volumes"]) == {"agent-pgdata"}


def test_media_fixtures_have_decoders_before_static_and_integration_tests() -> None:
    """Every shard can receive a video fixture, including the catalog-to-render journey."""
    config = yaml.safe_load((ROOT / ".circleci/config.yml").read_text(encoding="utf-8"))
    for job in ("static", "integration"):
        steps = config["jobs"][job]["steps"]
        run = next(
            i
            for i, step in enumerate(steps)
            if isinstance(step, dict)
            and "run" in step
            and f'circleci testsuite run "{job}"' in step["run"]["command"]
        )
        assert "install_media_tools" in steps[:run], job
    install = config["commands"]["install_media_tools"]["steps"][0]["run"]["command"]
    for tool in ("ffmpeg", "ffprobe"):
        assert f"{tool} -version" in install
    # Ubuntu 22.04 provides both commands but lacks the fixture options.
    assert "-fps_mode" in install
    assert "-enable_drefs" in install
    assert "BASH_ENV" in install
    assert install.index("sha256sum --check") < install.index("tar ")
    image = (ROOT / "deploy/browser-test.Dockerfile").read_text(encoding="utf-8")
    assert "ffmpeg" in image.split()


def test_only_the_ci_integration_job_marks_its_database_disposable() -> None:
    """CI's database URL equals the shared local one, so the opt-in, not the URL,
    is what lets the integration suite erase it."""

    config = yaml.safe_load((ROOT / ".circleci" / "config.yml").read_text(encoding="utf-8"))
    jobs = config["jobs"]
    assert jobs["integration"]["environment"]["VEETBOT_TEST_DATABASE_DISPOSABLE"] == "1"
    marked = {
        name
        for name, job in jobs.items()
        if "VEETBOT_TEST_DATABASE_DISPOSABLE" in job.get("environment", {})
    }
    assert marked == {"integration"}
    for shared in (".env.example", "docker-compose.yml"):
        assert "VEETBOT_TEST_DATABASE_DISPOSABLE" not in (ROOT / shared).read_text(encoding="utf-8")


def _test_suites() -> dict[str, dict[str, Any]]:
    """The CircleCI Smarter Testing suites, by name (ADR-0228)."""
    path = ROOT / ".circleci" / "test-suites.yml"
    if not path.is_file():
        return {}
    return {suite["name"]: suite for suite in yaml.safe_load_all(path.read_text(encoding="utf-8"))}


def _run_command(step: dict[str, Any]) -> str:
    """A run step's command, with a Smarter Testing step resolved to its suite's run."""
    command: str = step["run"]["command"]
    suite = re.fullmatch(r'circleci testsuite run "([a-z-]+)"\s*', command)
    return _test_suites()[suite.group(1)]["run"] if suite else command


def test_ci_has_the_required_partitions() -> None:
    """Require the hosted jobs and dependency structure owned by CircleCI."""
    workflow_directory = ROOT / ".github" / "workflows"
    assert not list(workflow_directory.glob("*.yml"))
    assert not list(workflow_directory.glob("*.yaml"))

    config = yaml.safe_load((ROOT / ".circleci" / "config.yml").read_text(encoding="utf-8"))
    assert config["version"] == 2.1
    jobs = config["jobs"]
    assert set(jobs) == {
        "static",
        "contract",
        "integration",
        "sandbox",
        "apple",
        "apple-ios-device",
        "apple-ios",
        "apple-signing-smoke",
        "apple-testflight",
        "live",
        "package-release",
        "deploy-app",
        "deploy-nginx",
        "public-site",
        "browser-image",
        "browser",
    }
    for name, job in jobs.items():
        if name in {"sandbox", "browser-image"}:
            assert job["machine"] == {"image": "ubuntu-2404:current"}
            continue
        if name in {"apple", "apple-ios-device", "apple-signing-smoke", "apple-testflight"}:
            assert job["macos"]["xcode"] == "27.0.0"
            if name in {"apple", "apple-ios-device"}:
                assert job["macos"] == {"xcode": "27.0.0"}
            assert job["resource_class"] == "m4pro.medium"
            continue
        expected_image = {
            "static": "cimg/python:3.12-node",
            "deploy-app": "cimg/base:stable",
            "deploy-nginx": "cimg/base:stable",
            "apple-ios": "cimg/base:stable",
            "public-site": "cimg/node:22.23.5",
        }.get(name, "cimg/python:3.12")
        assert job["docker"][0]["image"] == expected_image

    assert jobs["static"]["resource_class"] == "medium.gen2"

    postgres = jobs["integration"]["docker"][1]
    assert postgres == {
        "image": "pgvector/pgvector:0.8.7-pg16-bookworm",
        "environment": {
            "POSTGRES_DB": "agent",
            "POSTGRES_USER": "agent",
            "POSTGRES_PASSWORD": "agent",
        },
    }

    commands = {}
    for name, job in jobs.items():
        commands[name] = [
            _run_command(step) for step in job["steps"] if isinstance(step, dict) and "run" in step
        ]
    for target in ("lint", "typecheck", "test-static", "test-deploy", "docs-check"):
        assert any(f"make {target}" in command for command in commands["static"])
    assert "make test-website" in commands["public-site"]
    assert any("make test-cockpit" in command for command in commands["public-site"])
    assert any("make client-build" in command for command in commands["static"])
    assert any(
        "python -m scripts.check_reading_lane" in command and "READING_LANE_BASE" in command
        for command in commands["static"]
    )
    assert any("make test-contract" in command for command in commands["contract"])
    assert "make migrate" in commands["integration"]
    assert any("make test-integration" in command for command in commands["integration"])
    assert any("make test-sandbox" in command for command in commands["sandbox"])
    assert any("make test-browser-image" in command for command in commands["browser-image"])
    assert "make test-apple" in commands["apple"]
    assert any("make test-apple-ui-macos" in command for command in commands["apple"])
    assert not any("make test-apple-ui-ios" in command for command in commands["apple"])
    assert any("make test-apple-ui-ios" in command for command in commands["apple-ios-device"])
    assert not any(
        "make test-apple-ui-macos" in command for command in commands["apple-ios-device"]
    )
    testflight_job = jobs["apple-testflight"]
    assert testflight_job["macos"]["code_signing"] == ["veetbot-app-store"]
    assert "install_signing_bundle" in testflight_job["steps"]
    xcode_project = (
        ROOT / "clients" / "apple" / "Veetbot.xcodeproj" / "project.pbxproj"
    ).read_text(encoding="utf-8")
    project_team_ids = set(re.findall(r"DEVELOPMENT_TEAM = ([A-Z0-9]{10});", xcode_project))
    assert len(project_team_ids) == 1
    testflight_command = "\n".join(commands["apple-testflight"])
    assert "APPLE_TEAM_ID" not in testflight_command
    assert "plutil -insert teamID" not in testflight_command
    assert "DEVELOPMENT_TEAM=" not in testflight_command
    assert any(
        'APPLE_BUILD_NUMBER="<< pipeline.number >>"' in command
        and "scripts/build_macos_testflight_package.sh" in command
        for command in commands["apple-testflight"]
    )
    assert any(
        "xcrun altool --upload-app" in command
        and "APP_STORE_CONNECT_API_KEY_BASE64" in command
        and "APP_STORE_CONNECT_API_KEY_ID" in command
        and "APP_STORE_CONNECT_ISSUER_ID" in command
        for command in commands["apple-testflight"]
    )
    assert "make test-live" in commands["live"]
    assert any("git archive --format=tar.gz" in command for command in commands["package-release"])
    assert any(
        "uv run --frozen --only-group docs mkdocs build --strict" in command
        and "veetbot-docs.tar.gz" in command
        for command in commands["package-release"]
    )
    package_workspace = next(
        step["persist_to_workspace"]
        for step in jobs["package-release"]["steps"]
        if isinstance(step, dict) and "persist_to_workspace" in step
    )
    assert "release-id" in package_workspace["paths"]
    assert "veetbot-docs.tar.gz" in package_workspace["paths"]
    assert "veetbot-docs.tar.gz.sha256" in package_workspace["paths"]
    assert "veetbot-website.tar.gz" in package_workspace["paths"]
    assert "veetbot-website.tar.gz.sha256" in package_workspace["paths"]
    assert any("deploy/app/release.sh" in command for command in commands["deploy-app"])
    assert any(
        "X-Veetbot-Release" not in command and "x-veetbot-release" in command
        for command in commands["deploy-app"]
    )
    assert any(
        "while (( attempt < max_attempts ))" in command
        and "production did not report release" in command
        for command in commands["deploy-app"]
    )
    assert any("deploy/nginx/deploy.sh" in command for command in commands["deploy-nginx"])
    assert any(
        "veetbot-docs.tar.gz" in command and "veetbot-docs.tar.gz.sha256" in command
        for command in commands["deploy-nginx"]
    )
    assert any(
        "veetbot-website.tar.gz" in command and "veetbot-website.tar.gz.sha256" in command
        for command in commands["deploy-nginx"]
    )
    assert any(
        "VEETBOT_EXPECTED_RELEASE_ID" in command
        and '[[ "$expected_release_id" =~ ^[0-9]{8}-[0-9]{6}-[0-9a-f]{7,40}$ ]]' in command
        for command in commands["deploy-nginx"]
    )
    assert any(
        "https://docs.veetbot.com" in command and "documentation did not report release" in command
        for command in commands["deploy-nginx"]
    )
    assert any(
        "https://www.veetbot.com" in command and "website did not report release" in command
        for command in commands["deploy-nginx"]
    )
    assert any(
        "nginx-deployment-outcome" in command
        and '[[ "$deployment_status" == 3 ]]' in command
        and "printf 'stale\\n'" in command
        for command in commands["deploy-nginx"]
    )
    assert any(
        "nginx-deployment-outcome" in command
        and "Skipping documentation and website identity probes for stale release" in command
        for command in commands["deploy-nginx"]
    )
    assert "EE3+mp97" not in (ROOT / ".circleci" / "config.yml").read_text(encoding="utf-8")
    deployment_key_step = {
        "add_ssh_keys": {"fingerprints": ["SHA256:vt3iKfD3dv6dxtjS+Tre6B1EH6408yvMHFrMpp64sao"]}
    }
    for name in ("deploy-app", "deploy-nginx"):
        assert deployment_key_step in jobs[name]["steps"]

    workflows = config["workflows"]
    assert set(workflows) == {"verify", "live_manual", "live_nightly"}
    verify = workflows["verify"]
    assert verify["jobs"][:8] == [
        "static",
        "contract",
        "integration",
        "sandbox",
        "apple",
        {"apple-ios-device": {"name": "apple-ios-iphone", "device": "iphone"}},
        {"apple-ios-device": {"name": "apple-ios-ipad", "device": "ipad"}},
        {"apple-ios": {"requires": ["apple-ios-iphone", "apple-ios-ipad"]}},
    ]
    assert verify["jobs"][8] == {
        "apple-signing-smoke": {
            "context": "veetbot-apple-signing",
            "filters": {
                "branches": {
                    "only": [
                        "dev",
                        "codex/recall-production-release",
                        "codex/dreaming-candidate-evidence-release",
                    ]
                }
            },
        }
    }
    assert verify["jobs"][9:12] == [
        "public-site",
        {"browser-image": {"name": "browser-image-x86_64", "resource_class": "medium.gen2"}},
        {"browser-image": {"name": "browser-image-arm64", "resource_class": "arm.medium.gen2"}},
    ]
    assert verify["jobs"][12] == "browser"
    delivery_jobs = {next(iter(job)): next(iter(job.values())) for job in verify["jobs"][13:]}
    assert set(delivery_jobs) == {
        "package-release",
        "deploy-app",
        "deploy-nginx",
        "apple-testflight",
    }
    assert delivery_jobs["package-release"]["requires"] == [
        "static",
        "contract",
        "integration",
        "sandbox",
        "apple",
        "apple-ios",
        "public-site",
        "browser-image-x86_64",
        "browser-image-arm64",
        "browser",
    ]
    assert delivery_jobs["deploy-app"]["requires"] == ["package-release"]
    assert delivery_jobs["deploy-app"]["context"] == "veetbot-production"
    assert delivery_jobs["deploy-app"]["serial-group"] == (
        "<< pipeline.project.slug >>/veetbot-production"
    )
    assert delivery_jobs["deploy-nginx"]["requires"] == ["deploy-app"]
    assert delivery_jobs["deploy-nginx"]["context"] == "veetbot-production"
    assert delivery_jobs["deploy-nginx"]["serial-group"] == (
        "<< pipeline.project.slug >>/veetbot-production"
    )
    assert delivery_jobs["apple-testflight"]["requires"] == ["deploy-app"]
    assert delivery_jobs["apple-testflight"]["context"] == [
        "veetbot-apple-signing",
        "veetbot-apple-testflight",
    ]
    assert delivery_jobs["apple-testflight"]["serial-group"] == (
        "<< pipeline.project.slug >>/veetbot-apple-testflight"
    )
    for name, job in delivery_jobs.items():
        assert job["filters"] == {"branches": {"only": "main"}}, name
    assert workflows["live_manual"]["when"] == "<< pipeline.parameters.run_live >>"
    nightly = workflows["live_nightly"]
    assert nightly["triggers"] == [
        {
            "schedule": {
                "cron": "17 7 * * *",
                "filters": {"branches": {"only": "main"}},
            }
        }
    ]
    assert config["commands"]["install_uv"]["steps"][0]["restore_cache"]["keys"][0].endswith(
        '{{ checksum "uv.lock" }}'
    )


def test_hosted_verification_is_automatic_only_on_main() -> None:
    config = yaml.safe_load((ROOT / ".circleci" / "config.yml").read_text(encoding="utf-8"))

    # Both switches default off, so an ordinary push carries neither.
    assert config["parameters"] == {
        "run_live": {"type": "boolean", "default": False},
        "run_verify": {"type": "boolean", "default": False},
    }

    # A push to main verifies and delivers by itself; every other branch spends
    # hosted credits only when a pipeline asks with run_verify, and a live
    # pipeline never runs verification.
    verify = config["workflows"]["verify"]
    assert "unless" not in verify
    assert verify["when"] == {
        "and": [
            {"not": "<< pipeline.parameters.run_live >>"},
            {
                "or": [
                    {"equal": ["main", "<< pipeline.git.branch >>"]},
                    "<< pipeline.parameters.run_verify >>",
                ]
            },
        ]
    }

    # Signing selects dev and approved isolated releases; delivery stays main-only.
    filtered = {
        next(iter(job)): next(iter(job.values()))["filters"]
        for job in verify["jobs"]
        if isinstance(job, dict) and "filters" in next(iter(job.values()))
    }
    assert filtered == {
        "apple-signing-smoke": {
            "branches": {
                "only": [
                    "dev",
                    "codex/recall-production-release",
                    "codex/dreaming-candidate-evidence-release",
                ]
            }
        },
        "package-release": {"branches": {"only": "main"}},
        "deploy-app": {"branches": {"only": "main"}},
        "deploy-nginx": {"branches": {"only": "main"}},
        "apple-testflight": {"branches": {"only": "main"}},
    }


def test_main_skips_verification_a_tree_already_passed() -> None:
    config = yaml.safe_load((ROOT / ".circleci" / "config.yml").read_text(encoding="utf-8"))
    commands = config["commands"]
    jobs = config["jobs"]

    # The record is keyed by the source tree, not the commit, so the merge
    # commit that reproduces a verified pull-request head finds it, and a merge
    # whose tree nothing verified does not (ADR-0114). Each node of a parallel
    # job keeps its own record (ADR-0230, test_ci_parallel_partitions.py).
    skip_steps = commands["skip_verified_tree"]["steps"]
    assert "git rev-parse 'HEAD^{tree}'" in skip_steps[0]["run"]["command"]
    skip_command = skip_steps[-1]["run"]["command"]
    # Since ADR-0257 the record is honoured on every branch.
    assert "pipeline.git.branch" not in skip_command
    assert "circleci-agent step halt" in skip_command

    # Every verification partition consults the record before its tests and
    # writes it only after its last test passed. The public site still builds
    # on main because packaging consumes its output, and delivery never skips.
    partitions = {
        "static",
        "contract",
        "integration",
        "sandbox",
        "apple",
        "apple-ios-device",
        "browser",
    }
    for name, job in jobs.items():
        names = [next(iter(step)) if isinstance(step, dict) else step for step in job["steps"]]
        if name not in partitions:
            assert "skip_verified_tree" not in names
            assert "record_verified_tree" not in names
            continue
        skip_index = names.index("skip_verified_tree")
        record_index = names.index("record_verified_tree")
        recorded = "apple-ios-<< parameters.device >>" if name == "apple-ios-device" else name
        # The Apple jobs also name their inputs (test_ci_parallel_partitions.py).
        assert job["steps"][skip_index]["skip_verified_tree"]["job"] == recorded
        assert job["steps"][record_index]["record_verified_tree"] == {"job": recorded}
        assert names.index("checkout") < skip_index
        run_indexes = [index for index, step in enumerate(names) if step == "run"]
        test_indexes = [
            index for index in run_indexes if "make test-" in _run_command(job["steps"][index])
        ]
        assert test_indexes and skip_index < min(test_indexes)
        assert record_index > max(run_indexes)
    # The reading-lane floor judges commits, not the tree, so it always runs.
    static_names = [
        step["run"]["name"] if isinstance(step, dict) and "run" in step else None
        for step in jobs["static"]["steps"]
    ]
    static_skip = [
        next(iter(step)) if isinstance(step, dict) else step for step in jobs["static"]["steps"]
    ].index("skip_verified_tree")
    assert static_names.index("Reading lane floor") < static_skip


def test_the_browser_image_check_runs_on_both_architectures_when_its_inputs_change() -> None:
    """ADR-0152: measure the shipped image per architecture, once per set of inputs."""

    config = yaml.safe_load((ROOT / ".circleci" / "config.yml").read_text(encoding="utf-8"))
    job = config["jobs"]["browser-image"]
    assert job["parameters"] == {"resource_class": {"type": "string"}}
    assert job["resource_class"] == "<< parameters.resource_class >>"

    names = [next(iter(step)) if isinstance(step, dict) else step for step in job["steps"]]
    assert names[:4] == ["checkout", "run", "restore_cache", "run"]
    inputs_command = job["steps"][1]["run"]["command"]
    # The executor's own Python reads the inputs, before the project installs.
    assert "python3 -m scripts.browser_image_inputs > /tmp/veetbot-browser-image/inputs" in (
        inputs_command
    )
    key = 'browser-image-v1-{{ arch }}-{{ checksum "/tmp/veetbot-browser-image/inputs" }}'
    assert job["steps"][2] == {"restore_cache": {"keys": [key]}}
    halt_command = job["steps"][3]["run"]["command"]
    assert "if [[ -f /tmp/veetbot-browser-image-record/passed ]]" in halt_command
    assert "circleci-agent step halt" in halt_command
    # Unlike ADR-0114's tree record, this one is honoured on every branch: the
    # key names everything the measurement depends on.
    assert "pipeline.git.branch" not in halt_command
    assert names.index("install_uv") > 3
    test_index = next(
        index
        for index, step in enumerate(job["steps"])
        if isinstance(step, dict)
        and "run" in step
        and "make test-browser-image" in step["run"]["command"]
    )
    record_command = job["steps"][test_index + 1]["run"]["command"]
    assert "touch /tmp/veetbot-browser-image-record/passed" in record_command
    assert job["steps"][test_index + 2] == {
        "save_cache": {"key": key, "paths": ["/tmp/veetbot-browser-image-record"]}
    }
    assert len(job["steps"]) == test_index + 3


def test_ci_parallelizes_measured_bottlenecks_and_publishes_test_results() -> None:
    config = yaml.safe_load((ROOT / ".circleci" / "config.yml").read_text(encoding="utf-8"))
    jobs = config["jobs"]

    expected_python_lanes = {
        "static": "test-static",
        "contract": "test-contract",
        "integration": "test-integration",
        "sandbox": "test-sandbox",
        "browser": "test-browser",
    }
    suites = _test_suites()
    for job_name, target in expected_python_lanes.items():
        commands = [
            _run_command(step)
            for step in jobs[job_name]["steps"]
            if isinstance(step, dict) and "run" in step
        ]
        test_command = next(command for command in commands if f"make {target}" in command)
        if job_name in suites:
            # Smarter Testing names the report; the suite places it in the job's directory.
            assert "--junitxml=<< outputs.junit >>" in test_command
            assert suites[job_name]["outputs"]["junit"] == f"test-results/{job_name}/results.xml"
        else:
            assert f"--junitxml=test-results/{job_name}/results.xml" in test_command
        assert {"store_test_results": {"path": f"test-results/{job_name}"}} in jobs[job_name][
            "steps"
        ]

    # CI's static lane keeps the local target's two load-scope workers.
    static_command = next(
        _run_command(step)
        for step in jobs["static"]["steps"]
        if isinstance(step, dict) and "run" in step and "make test-static" in _run_command(step)
    )
    assert "STATIC_TEST_WORKERS" not in static_command
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert re.search(r"^STATIC_TEST_WORKERS \?= 2$", makefile, re.M) is not None
    assert "-n $(STATIC_TEST_WORKERS) --dist loadscope" in _make_target(makefile, "test-static")

    # The Mac and simulator UI suites run on separate executors at the same time,
    # and each uploads its result bundles as one archive instead of thousands of
    # bundle files.
    for job_name, family, platform in (
        ("apple", "macos", "macos"),
        ("apple-ios-device", "ios", "ios-<< parameters.device >>"),
    ):
        apple_commands = [
            step["run"]["command"]
            for step in jobs[job_name]["steps"]
            if isinstance(step, dict) and "run" in step
        ]
        assert any(
            'APPLE_TEST_RESULTS_DIR="$PWD/build/apple-test-results"' in command
            and f"make test-apple-ui-{family}" in command
            for command in apple_commands
        )
        assert {"store_apple_test_results": {"platform": platform}} in jobs[job_name]["steps"]
        assert not any(
            isinstance(step, dict) and "store_artifacts" in step for step in jobs[job_name]["steps"]
        )

    store_results = config["commands"]["store_apple_test_results"]
    assert store_results["parameters"] == {"platform": {"type": "string"}}
    archive_step, upload_step = store_results["steps"]
    assert archive_step["run"]["when"] == "always"
    archive_command = archive_step["run"]["command"]
    assert "if [[ -d build/apple-test-results ]]" in archive_command
    assert (
        "COPYFILE_DISABLE=1 tar -cf build/apple-test-results.tar -C build apple-test-results"
        in archive_command
    )
    assert upload_step == {
        "store_artifacts": {
            "path": "build/apple-test-results.tar",
            "destination": "apple-test-results-<< parameters.platform >>.tar",
        }
    }


def test_smarter_testing_runs_three_partitions_through_their_make_targets() -> None:
    """ADR-0228: CircleCI Smarter Testing schedules static, contract and integration.

    Discovery and execution both go through the partition's own Make target, so
    the marker selection stays in the Makefile. Each test atom is a file, and the
    report records every case's file so results map back to atoms. Only the free
    features are configured: no run selects fewer tests than its partition.
    """

    suites = _test_suites()
    assert set(suites) == {"static", "contract", "integration"}
    config = yaml.safe_load((ROOT / ".circleci" / "config.yml").read_text(encoding="utf-8"))
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert re.search(r"^PYTEST_ARGS \?=$", makefile, re.M) is not None
    for name, suite in suites.items():
        assert set(suite) == {"name", "discover", "run", "outputs"}
        discover = suite["discover"]
        # Integration discovery also names its directories (ADR-0323).
        assert re.match(rf'make -s test-{name} PYTEST_ARGS="--collect-only -q[^"]*"', discover)
        assert discover.endswith(r"| sed -nE 's#^(tests/[^:[:space:]]+\.py)::.*#\1#p' | sort -u")
        run = suite["run"]
        assert run.startswith(f"make test-{name} PYTEST_ARGS=")
        assert "-o junit_family=xunit1" in run
        assert run.endswith('--junitxml=<< outputs.junit >> << test.atoms >>"')
        assert suite["outputs"] == {"junit": f"test-results/{name}/results.xml"}
        recipe = re.search(rf"^test-{name}:\n((?:\t.*\n)+)", makefile, re.M)
        assert recipe is not None and "$(PYTEST_ARGS)" in recipe.group(1)

        steps = config["jobs"][name]["steps"]
        assert {
            "run": {
                "name": f"{name.capitalize()} tests",
                "command": f'circleci testsuite run "{name}"',
            }
        } in steps
        assert {"store_test_results": {"path": f"test-results/{name}"}} in steps


def test_integration_discovery_collects_only_the_integration_directories() -> None:
    """ADR-0323: discovery does not collect the static tree only to deselect it.

    It names the directories conftest routes to the partition and every other
    top-level test directory holding a module that marks itself integration, so
    no integration file falls outside discovery.
    """
    discover = _test_suites()["integration"]["discover"]
    named = re.search(r'--collect-only -q ([^"]+)"', discover)
    assert named is not None, discover
    tests = ROOT / "tests"
    self_marked = {
        path.relative_to(tests).parts[0]
        for path in tests.rglob("test_*.py")
        if re.search(
            r"^(?:pytestmark\b.*|@)pytest\.mark\.integration\b",
            path.read_text(encoding="utf-8"),
            re.M,
        )
    }
    expected = {f"tests/{name}" for name in (*INTEGRATION_DIRECTORIES, *self_marked)}
    assert sorted(named.group(1).split()) == sorted(expected)


def test_testflight_archive_uses_the_uploaded_distribution_profile() -> None:
    archive_command = (ROOT / "scripts" / "build_macos_testflight_package.sh").read_text(
        encoding="utf-8"
    )

    assert "CODE_SIGN_STYLE=Manual" in archive_command
    assert 'CODE_SIGN_IDENTITY="Apple Distribution"' in archive_command
    assert 'PROVISIONING_PROFILE_SPECIFIER="Veetbot Mac App Store"' in archive_command
    assert (
        'security find-certificate -a -c "3rd Party Mac Developer Installer" -Z' in archive_command
    )
    assert "awk '/^SHA-1 hash: / {print $3}'" in archive_command
    assert '[[ "$installer_certificate_sha1" =~ ^[A-F0-9]{40}$ ]]' in archive_command


def test_testflight_upload_builds_package_directly_before_using_altool() -> None:
    config = yaml.safe_load((ROOT / ".circleci" / "config.yml").read_text(encoding="utf-8"))
    package_command = (ROOT / "scripts" / "build_macos_testflight_package.sh").read_text(
        encoding="utf-8"
    )
    package_step = next(
        step["run"]
        for step in config["jobs"]["apple-testflight"]["steps"]
        if isinstance(step, dict)
        and "run" in step
        and "scripts/build_macos_testflight_package.sh" in step["run"]["command"]
    )
    upload_step = next(
        step["run"]
        for step in config["jobs"]["apple-testflight"]["steps"]
        if isinstance(step, dict)
        and "run" in step
        and "xcrun altool --upload-app" in step["run"]["command"]
    )

    upload_command = upload_step["command"]
    assert "no_output_timeout" not in package_step
    assert "no_output_timeout" not in upload_step
    assert "xcodebuild -exportArchive" not in package_command
    assert "-allowProvisioningUpdates" not in package_command
    assert "-authenticationKeyPath" not in package_command
    assert 'pkg_path="$testflight_dir/Veetbot.pkg"' in package_command
    assert "APPLE_INSTALLER_CERTIFICATE_BASE64:?" in package_command
    assert "APPLE_INSTALLER_CERTIFICATE_PASSWORD:?" in package_command
    assert 'installer_certificate="$packaging_root/installer.p12"' in package_command
    assert "printf '%s' \"$APPLE_INSTALLER_CERTIFICATE_BASE64\"" in package_command
    assert 'base64 --decode > "$installer_certificate"' in package_command
    assert "security list-keychains -d user" not in package_command
    assert "circleci-signing.keychain-db" not in package_command
    assert "security export" not in package_command
    assert "security create-keychain" in package_command
    assert "security import" in package_command
    assert '-P "$APPLE_INSTALLER_CERTIFICATE_PASSWORD"' in package_command
    assert "unset APPLE_INSTALLER_CERTIFICATE_BASE64" in package_command
    assert "unset APPLE_INSTALLER_CERTIFICATE_PASSWORD" in package_command
    assert "security set-key-partition-list -S apple-tool:,apple:,codesign:" in package_command
    assert '-s -k "$packaging_keychain_passphrase" "$packaging_keychain"' in package_command
    assert "security delete-keychain" in package_command
    assert 'rm -f -- "$installer_certificate" "$packaging_keychain"' in package_command
    assert "productbuild \\" in package_command
    assert '--sign "$installer_certificate_sha1"' in package_command
    assert '--keychain "$packaging_keychain"' in package_command
    assert '--component "$app_path" /Applications' in package_command
    assert 'test -s "$pkg_path"' in package_command
    assert 'pkgutil --check-signature "$pkg_path"' in package_command
    assert "xcrun altool --upload-app" not in package_command
    assert 'pkg_path="build/testflight/Veetbot.pkg"' in upload_command
    assert 'test -s "$pkg_path"' in upload_command
    assert "$testflight_dir" not in upload_command
    assert "xcrun altool --upload-app" in upload_command
    productbuild_index = package_command.rindex("\nproductbuild \\")
    assert package_command.index("security set-key-partition-list") < productbuild_index
    assert productbuild_index < package_command.index("pkgutil --check-signature")
    assert '--file "$pkg_path"' in upload_command
    assert "--type macos" in upload_command
    # altool retries a rejected upload part without limit, so the step bounds
    # the upload itself; CircleCI's no-output timeout never fires while the
    # retry loop keeps logging.
    assert "upload_timeout_secs=900" in upload_command
    assert 'kill -0 "$altool_pid"' in upload_command
    assert 'kill -TERM "$altool_pid"' in upload_command
    assert "exit 124" in upload_command
    assert 'wait "$altool_pid"' in upload_command
    assert '--apiKey "$APP_STORE_CONNECT_API_KEY_ID"' in upload_command
    assert '--apiIssuer "$APP_STORE_CONNECT_ISSUER_ID"' in upload_command
    assert '--p8-file-path "$asc_auth_file"' in upload_command
    assert "--show-progress" in upload_command
    assert "--verbose" in upload_command


def test_dev_signing_smoke_exercises_shared_package_script_without_upload() -> None:
    config = yaml.safe_load((ROOT / ".circleci" / "config.yml").read_text(encoding="utf-8"))
    jobs = config["jobs"]
    smoke_job = jobs["apple-signing-smoke"]

    assert smoke_job["macos"] == {
        "xcode": "27.0.0",
        "code_signing": ["veetbot-app-store"],
    }
    assert smoke_job["resource_class"] == "m4pro.medium"
    assert "install_signing_bundle" in smoke_job["steps"]
    smoke_command = "\n".join(
        step["run"]["command"]
        for step in smoke_job["steps"]
        if isinstance(step, dict) and "run" in step
    )
    assert 'APPLE_BUILD_NUMBER="<< pipeline.number >>"' in smoke_command
    assert "scripts/build_macos_testflight_package.sh" in smoke_command
    assert "APP_STORE_CONNECT" not in smoke_command
    assert "altool" not in smoke_command

    verify_jobs = config["workflows"]["verify"]["jobs"]
    smoke_invocation = next(
        invocation["apple-signing-smoke"]
        for invocation in verify_jobs
        if isinstance(invocation, dict) and "apple-signing-smoke" in invocation
    )
    assert smoke_invocation == {
        "context": "veetbot-apple-signing",
        "filters": {
            "branches": {
                "only": [
                    "dev",
                    "codex/recall-production-release",
                    "codex/dreaming-candidate-evidence-release",
                ]
            }
        },
    }
    assert "Diagnose the managed signing handoff" not in {
        step["run"]["name"]
        for step in smoke_job["steps"]
        if isinstance(step, dict) and "run" in step
    }

    production_command = "\n".join(
        step["run"]["command"]
        for step in jobs["apple-testflight"]["steps"]
        if isinstance(step, dict) and "run" in step
    )
    assert "scripts/build_macos_testflight_package.sh" in production_command
    assert "xcrun altool --upload-app" in production_command

    package_script_path = ROOT / "scripts" / "build_macos_testflight_package.sh"
    assert os.access(package_script_path, os.X_OK)
    subprocess.run(["bash", "-n", package_script_path], check=True)
    package_script = package_script_path.read_text(encoding="utf-8")
    assert "xcodebuild archive" in package_script
    assert "security set-key-partition-list" in package_script
    assert "productbuild" in package_script
    assert "pkgutil --check-signature" in package_script
    assert "APP_STORE_CONNECT" not in package_script
    assert "altool" not in package_script


def test_mkdocs_site_has_its_public_origin() -> None:
    config = yaml.safe_load((ROOT / "mkdocs.yml").read_text(encoding="utf-8"))

    assert config["site_url"] == "https://docs.veetbot.com/"
    assert config["theme"]["font"] is False


def test_mkdocs_site_uses_veetbot_visual_identity() -> None:
    config = yaml.safe_load((ROOT / "mkdocs.yml").read_text(encoding="utf-8"))
    theme = config["theme"]
    css = (ROOT / "docs" / "assets" / "stylesheets" / "extra.css").read_text(encoding="utf-8")
    source_icon = (ROOT / "assets" / "brand" / "veetbot-icon.svg").read_text(encoding="utf-8")
    docs_icon = (ROOT / "docs" / "assets" / "images" / "veetbot-icon.svg").read_text(
        encoding="utf-8"
    )

    assert config["site_name"] == "Veetbot Documentation"
    assert theme["logo"] == "assets/images/veetbot-icon.svg"
    assert theme["favicon"] == "assets/images/veetbot-icon.svg"
    assert all(palette["primary"] == "custom" for palette in theme["palette"])
    assert all(palette["accent"] == "custom" for palette in theme["palette"])
    assert "--veetbot-turquoise: #00706d" in css
    assert "--veetbot-orange: #a73e00" in css
    assert "--veetbot-ink: #0d172a" in css
    assert "--veetbot-paper: #fafaf7" in css
    assert source_icon == docs_icon


def test_repository_contract_requires_red_green_tdd_evidence() -> None:
    contract = (ROOT / "AGENTS.md").read_text(encoding="utf-8")

    assert "## Test-driven development" in contract
    assert "Run the new or changed test first and record the expected failure" in contract
    assert "Do not weaken, delete, skip, or rewrite a failing test" in contract
    assert "Red test command and expected failure" in contract


def test_project_metadata_and_test_layout_match_the_toolchain_spec() -> None:
    """Verify project metadata and test layout match the toolchain spec."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["requires-python"] == ">=3.12"
    assert project["project"]["scripts"]["agent"] == "agent_core.cli.main:app"
    assert set(project["dependency-groups"]) == {"dev", "test", "docs"}
    assert any(
        dependency.startswith("pytest-xdist") for dependency in project["dependency-groups"]["test"]
    )
    assert project["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == [
        "src/agent_core",
        "src/gmail_mcp",
        "src/bland_mcp",
        "src/svp_mcp",
        "src/calendar_mcp",
        "src/final_cut",
        "src/task_library",
    ]
    assert project["tool"]["pytest"]["ini_options"]["addopts"] == (
        "--strict-markers --strict-config"
    )
    for directory in (
        "unit",
        "gates",
        "contract",
        "integration",
        "resilience",
        "security",
        "live",
        "eval_cases",
    ):
        assert (ROOT / "tests" / directory).is_dir()


def test_cli_entry_point_resolves() -> None:
    result = CliRunner().invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == "0.1.0.dev0"


def test_run_reserved_words_and_implicit_submission_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, object]] = []

    async def fake_submit(
        prompt: str,
        session_id: UUID | None,
        idempotency_key: str | None,
        model_policy: str | None,
        *,
        wait_timeout_seconds: float,
    ) -> tuple[Run, list[PersistedStreamFrame]]:
        del idempotency_key, model_policy, wait_timeout_seconds
        seen.append((prompt, session_id))
        completed = run(status=RunStatus.COMPLETED).model_copy(
            update={"final_message": "answer"}, deep=True
        )
        event = PersistedStreamFrame(
            sequence=1,
            event="run.completed",
            data={
                "final_message": AssistantMessage(content=[TextPart(text="answer")]).model_dump(
                    mode="json"
                )
            },
        )
        return completed, [event]

    async def fake_read(run_id: UUID, *, events: bool) -> str:
        seen.append(("events" if events else "get", run_id))
        return "read-result"

    monkeypatch.setattr(cli_main, "_submit", fake_submit)
    monkeypatch.setattr(cli_main, "_ephemeral_read", fake_read)
    runner = CliRunner()

    submitted = runner.invoke(app, ["run", "hello"])
    assert submitted.exit_code == 0
    assert submitted.stdout.strip() == "answer"

    literal_reserved = runner.invoke(app, ["run", "--", "get"])
    assert literal_reserved.exit_code == 0
    assert literal_reserved.stdout.strip() == "answer"

    session_id = "00000000-0000-0000-0000-000000000020"
    json_result = runner.invoke(
        app,
        ["run", "--session", session_id, "--json", "with options"],
    )
    assert json_result.exit_code == 0
    assert '"status":"COMPLETED"' in json_result.stdout

    run_id = "00000000-0000-0000-0000-000000000030"
    fetched = runner.invoke(app, ["run", "get", run_id])
    events = runner.invoke(app, ["run", "events", run_id])
    assert fetched.exit_code == events.exit_code == 0
    assert fetched.stdout.strip() == events.stdout.strip() == "read-result"
    assert [entry[0] for entry in seen] == [
        "hello",
        "get",
        "with options",
        "get",
        "events",
    ]
    assert seen[2][1] == UUID(session_id)

    conflicting_policy = runner.invoke(
        app,
        [
            "run",
            "--session",
            session_id,
            "--model-policy",
            "balanced",
            "with conflict",
        ],
    )
    assert conflicting_policy.exit_code == 2
    assert "--model-policy can only be used for a new session" in conflicting_policy.stderr


def test_run_export_prints_json_and_reports_consent_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact_id = UUID("00000000-0000-0000-0000-000000000041")
    exported_run_id = UUID("00000000-0000-0000-0000-000000000042")

    async def fake_export(run_id: UUID) -> object:
        assert run_id == exported_run_id
        return SimpleNamespace(
            id=artifact_id,
            model_dump_json=lambda: json.dumps({"id": str(artifact_id)}),
        )

    monkeypatch.setattr(cli_main, "_export_run", fake_export)
    runner = CliRunner()

    exported = runner.invoke(
        app,
        ["run", "export", str(exported_run_id), "--json"],
    )

    assert exported.exit_code == 0
    assert json.loads(exported.stdout) == {"id": str(artifact_id)}

    async def deny_export(_run_id: UUID) -> object:
        raise ExportConsentError("trajectory export requires active consent")

    monkeypatch.setattr(cli_main, "_export_run", deny_export)
    denied = runner.invoke(app, ["run", "export", str(exported_run_id)])

    assert denied.exit_code == 1
    assert "requires active consent" in denied.stderr


@pytest.mark.parametrize(
    ("command", "limit"),
    [
        ("list", "0"),
        ("list", "201"),
        ("formations", "0"),
        ("formations", "201"),
    ],
)
def test_memory_cli_rejects_limits_outside_the_governed_bounds(
    command: str,
    limit: str,
) -> None:
    result = CliRunner().invoke(app, ["memory", command, "--limit", limit])

    assert result.exit_code == 2
    assert "Invalid value" in result.stderr


def test_memory_management_and_diagnostics_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    belief = memory()
    recall_trace = trace()
    formation = ConsolidationRun(
        id=belief.formation_run_id,
        tenant_id=belief.tenant_id,
        principal_id=belief.principal_id,
        trigger="session_idle",
        scope=belief.scope,
        session_id=belief.source_session_id,
        watermark_before=0,
        watermark_after=1,
        model="deterministic-formation-v2",
        policy_version="formation@2",
        candidates_proposed=1,
        committed=1,
        reinforced=0,
        superseded=0,
        rejected=0,
        started_at=NOW,
        finished_at=NOW,
    )
    seen: list[tuple[str, object]] = []

    async def fake_list(
        include_inactive: bool, session_id: UUID | None, limit: int
    ) -> list[object]:
        seen.append(("list", (include_inactive, session_id, limit)))
        return [belief]

    async def fake_get(belief_id: UUID) -> object:
        seen.append(("get", belief_id))
        return belief

    async def fake_edit(belief_id: UUID, edit: MemoryEdit) -> object:
        seen.append(("edit", (belief_id, edit.statement)))
        return belief.model_copy(update={"statement": edit.statement})

    async def fake_delete(belief_id: UUID) -> None:
        seen.append(("delete", belief_id))

    async def fake_formations(session_id: UUID | None, limit: int) -> list[object]:
        seen.append(("formations", (session_id, limit)))
        return [formation]

    async def fake_trace(trace_id: UUID) -> object:
        seen.append(("trace", trace_id))
        return recall_trace

    async def fake_diagnose(session_id: UUID) -> object:
        seen.append(("diagnose", session_id))
        return {"session_id": str(session_id), "pending_retry": False}

    async def fake_replay(session_id: UUID) -> object:
        seen.append(("replay", session_id))
        return ConsolidationResult(
            run=formation.model_copy(update={"trigger": "operator_replay"}),
            beliefs=[belief],
        )

    monkeypatch.setattr(cli_main, "_memory_list", fake_list)
    monkeypatch.setattr(cli_main, "_memory_get", fake_get)
    monkeypatch.setattr(cli_main, "_memory_edit", fake_edit)
    monkeypatch.setattr(cli_main, "_memory_delete", fake_delete)
    monkeypatch.setattr(cli_main, "_memory_formations", fake_formations)
    monkeypatch.setattr(cli_main, "_memory_trace", fake_trace)
    monkeypatch.setattr(cli_main, "_memory_diagnose", fake_diagnose)
    monkeypatch.setattr(cli_main, "_memory_replay", fake_replay)
    runner = CliRunner()

    listed = runner.invoke(
        app,
        [
            "memory",
            "list",
            "--include-inactive",
            "--session",
            str(SESSION_ID),
            "--limit",
            "7",
        ],
    )
    fetched = runner.invoke(app, ["memory", "get", str(belief.id)])
    edited = runner.invoke(
        app,
        ["memory", "edit", str(belief.id), "--statement", "User prefers direct answers"],
    )
    formations = runner.invoke(
        app,
        ["memory", "formations", "--session", str(SESSION_ID), "--limit", "9"],
    )
    traced = runner.invoke(app, ["memory", "trace", str(recall_trace.id)])
    diagnosed = runner.invoke(app, ["memory", "diagnose", "--session", str(SESSION_ID)])
    unconfirmed_replay = runner.invoke(app, ["memory", "replay", "--session", str(SESSION_ID)])
    replayed = runner.invoke(app, ["memory", "replay", "--session", str(SESSION_ID), "--confirm"])
    deleted = runner.invoke(app, ["memory", "delete", str(belief.id)])

    assert all(
        result.exit_code == 0
        for result in (listed, fetched, edited, formations, traced, diagnosed, replayed, deleted)
    )
    assert json.loads(listed.stdout)[0]["formation_run_id"] == str(formation.id)
    assert json.loads(fetched.stdout)["source_session_id"] == str(SESSION_ID)
    assert json.loads(edited.stdout)["statement"] == "User prefers direct answers"
    assert json.loads(formations.stdout)[0]["committed"] == 1
    assert json.loads(traced.stdout)["query"]["text"] == "concise answers"
    assert json.loads(diagnosed.stdout)["pending_retry"] is False
    assert unconfirmed_replay.exit_code == 2
    assert "requires --confirm" in unconfirmed_replay.stderr
    assert json.loads(replayed.stdout)["run"]["trigger"] == "operator_replay"
    assert json.loads(deleted.stdout) == {"id": str(belief.id)}
    assert seen == [
        ("list", (True, SESSION_ID, 7)),
        ("get", belief.id),
        ("edit", (belief.id, "User prefers direct answers")),
        ("formations", (SESSION_ID, 9)),
        ("trace", recall_trace.id),
        ("diagnose", SESSION_ID),
        ("replay", SESSION_ID),
        ("delete", belief.id),
    ]


@pytest.mark.parametrize(
    ("error", "expected_exit_code"),
    [
        (ConfigurationError("invalid memory configuration"), 4),
        (NotFoundError("memory session not found"), 1),
    ],
)
def test_memory_diagnose_and_replay_distinguish_configuration_failures(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    expected_exit_code: int,
) -> None:
    async def fail(_session_id: UUID) -> object:
        raise error

    monkeypatch.setattr(cli_main, "_memory_diagnose", fail)
    monkeypatch.setattr(cli_main, "_memory_replay", fail)
    runner = CliRunner()

    diagnosed = runner.invoke(app, ["memory", "diagnose", "--session", str(SESSION_ID)])
    replayed = runner.invoke(
        app,
        ["memory", "replay", "--session", str(SESSION_ID), "--confirm"],
    )

    assert diagnosed.exit_code == expected_exit_code
    assert replayed.exit_code == expected_exit_code
    assert str(error) in diagnosed.stderr
    assert str(error) in replayed.stderr


def test_docs_stylesheet_uses_portable_linter_compatible_declarations() -> None:
    stylesheet = (ROOT / "docs/assets/stylesheets/extra.css").read_text(encoding="utf-8")

    assert "Consolas" not in stylesheet
    assert "currentColor" not in stylesheet
    assert "word-break: break-word" not in stylesheet
    assert "overflow-wrap: anywhere" in stylesheet


async def test_in_memory_composition_round_trips_a_recall_trace_through_the_public_service(
    tmp_path: Path,
) -> None:
    value = trace()
    settings = replace(memory_settings(), artifact_root=tmp_path / "artifacts")

    async with build(settings=settings, storage="memory", principal=principal()) as composition:
        async with composition.uow_factory() as uow:
            await uow.traces.record(value)

        assert await composition.memory.get_recall_trace(value.id) == value


def test_run_reports_durable_id_when_wait_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    queued_id = UUID("00000000-0000-0000-0000-000000000040")

    async def timeout_submit(
        prompt: str,
        session_id: UUID | None,
        idempotency_key: str | None,
        model_policy: str | None,
        *,
        wait_timeout_seconds: float,
    ) -> tuple[Run, list[EventEnvelope]]:
        del prompt, session_id, idempotency_key, model_policy, wait_timeout_seconds
        raise cli_main.QueuedRunTimeoutError(queued_id)

    monkeypatch.setattr(cli_main, "_submit", timeout_submit)
    result = CliRunner().invoke(app, ["run", "queued work"])

    assert result.exit_code == 5
    assert "run did not reach a terminal state" in result.stderr
    assert "run queued" not in result.stderr
    assert str(queued_id) in result.stderr


def test_run_wait_timeout_is_configurable_and_positive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[float] = []

    async def fake_submit(
        prompt: str,
        session_id: UUID | None,
        idempotency_key: str | None,
        model_policy: str | None,
        *,
        wait_timeout_seconds: float,
    ) -> tuple[Run, list[PersistedStreamFrame]]:
        del prompt, session_id, idempotency_key, model_policy
        seen.append(wait_timeout_seconds)
        completed = run(status=RunStatus.COMPLETED)
        event = PersistedStreamFrame(
            sequence=1,
            event="run.completed",
            data={
                "final_message": AssistantMessage(content=[TextPart(text="answer")]).model_dump(
                    mode="json"
                )
            },
        )
        return completed, [event]

    monkeypatch.setattr(cli_main, "_submit", fake_submit)
    runner = CliRunner()

    configured = runner.invoke(
        app,
        ["run", "--wait-timeout", "90.5", "timed work"],
    )
    defaulted = runner.invoke(app, ["run", "default wait"])
    invalid = runner.invoke(app, ["run", "--wait-timeout", "0", "invalid wait"])

    assert configured.exit_code == defaulted.exit_code == 0
    assert invalid.exit_code == 2
    assert "--wait-timeout must be greater than zero" in invalid.stderr
    assert seen == [90.5, 300.0]


async def _async_value(value: Any) -> Any:
    return value


async def test_submit_uses_one_total_timeout_for_status_and_event_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000041")
    observed_timeouts: list[float] = []

    class RecordingTimeout:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_args: object) -> None:
            return None

    def timeout(seconds: float) -> RecordingTimeout:
        observed_timeouts.append(seconds)
        return RecordingTimeout()

    async def stream() -> AsyncIterator[PersistedStreamFrame]:
        yield PersistedStreamFrame(sequence=1, event="run.completed", data={})

    services = SimpleNamespace(
        runs=SimpleNamespace(
            submit=lambda *_args: _async_value(SimpleNamespace(run_id=run_id)),
            get=lambda *_args: _async_value(SimpleNamespace(id=run_id, status=RunStatus.COMPLETED)),
            stream=lambda *_args: stream(),
        )
    )
    composition = SimpleNamespace(
        services=services,
        principal=object(),
        runs=SimpleNamespace(interrupt=lambda: None),
    )

    class BuildContext:
        async def __aenter__(self) -> Any:
            return composition

        async def __aexit__(self, *_args: object) -> None:
            return None

    def fake_build(**_kwargs: object) -> BuildContext:
        return BuildContext()

    monkeypatch.setattr(cli_main, "build", fake_build)
    monkeypatch.setattr(asyncio, "timeout", timeout)

    completed, events = await cli_main._submit(
        "one total budget",
        UUID("00000000-0000-0000-0000-000000000020"),
        None,
        None,
        wait_timeout_seconds=12.5,
    )

    assert completed.status is RunStatus.COMPLETED
    assert [event.event for event in events] == ["run.completed"]
    assert observed_timeouts == [12.5]


def test_eval_command_normalizes_lazy_import_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_import(_name: str) -> object:
        raise ImportError("eval dependency unavailable")

    monkeypatch.setattr(importlib, "import_module", fail_import)
    result = CliRunner().invoke(app, ["eval", "run"])
    assert result.exit_code == 1
    assert "evaluation failed: eval dependency unavailable" in result.stderr


def test_required_files_include_the_status_split_surfaces(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    check_docs = importlib.import_module("check_docs")

    monkeypatch.setattr(check_docs, "errors", [])
    check_docs.check_required_files()
    assert [
        error
        for error in check_docs.errors
        if "verification-history" in error or "corpus-audit-log" in error
    ] == []

    monkeypatch.setattr(check_docs, "ROOT", tmp_path)
    monkeypatch.setattr(check_docs, "errors", [])
    check_docs.check_required_files()
    assert "required file missing: docs/status/verification-history.yaml" in check_docs.errors
    assert "required file missing: docs/status/corpus-audit-log.md" in check_docs.errors


def test_docs_checks_admit_the_roadmap_milestones(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Milestones 12 through 35 are authorized; project state and plan checks follow."""
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    check_docs = importlib.import_module("check_docs")

    status = tmp_path / "docs" / "status"
    status.mkdir(parents=True)
    milestones = {str(n): {"title": f"milestone {n}", "status": "planned"} for n in range(36)}
    (status / "project-state.yaml").write_text(
        yaml.safe_dump({"project": {"current_milestone": 11}, "milestones": milestones}),
        encoding="utf-8",
    )
    monkeypatch.setattr(check_docs, "ROOT", tmp_path)
    monkeypatch.setattr(check_docs, "errors", [])
    check_docs.check_project_state()
    assert check_docs.errors == []
    assert check_docs.project_current_milestone() == 11

    plan = tmp_path / "docs" / "plan" / "engineering-plan.md"
    plan.parent.mkdir(parents=True)
    sections = "\n".join(f"## {n}. Section" for n in range(1, 26))
    headings = "\n".join(f"### Milestone {n}: title" for n in range(12))
    plan.write_text(
        "---\ncanonical: true\n---\n# Plan\n"
        f"{sections}\n## 26. First assignment for the coding agent\n{headings}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(check_docs, "PLAN", plan)
    monkeypatch.setattr(check_docs, "errors", [])
    check_docs.check_plan()
    for milestone in range(12, 36):
        assert f"engineering-plan.md missing 'Milestone {milestone}' section" in check_docs.errors


_SUDOERS_RULE = re.compile(r"^(\S+) (\S+)=\((\S+)\) NOPASSWD: (/\S+)( .+)?$")
_SUDOERS_INCLUDE = re.compile(r"^[#@]include(dir)?\b")


def _sudoers_rules(lines: list[str]) -> list[str]:
    """The non-comment, non-blank lines of a sudoers file, unfiltered of directives."""

    return [
        line.strip()
        for line in lines
        if line.strip()
        and (_SUDOERS_INCLUDE.match(line.strip()) or not line.strip().startswith("#"))
    ]


def _sudoers_rule_violations(lines: list[str]) -> list[str]:
    """Reject any sudoers line wider than the deploy contract permits.

    Operates on raw file lines: true comments are skipped, but #include and
    #includedir (and their modern @ forms) are active sudoers directives that
    pull in additional grants, so they are rejected rather than filtered.
    """

    violations = []
    for rule in _sudoers_rules(lines):
        if _SUDOERS_INCLUDE.match(rule):
            violations.append(f"include directives are forbidden in the contract: {rule}")
            continue
        match = _SUDOERS_RULE.match(rule)
        if match is None:
            violations.append(f"not a NOPASSWD rule with an absolute command path: {rule}")
            continue
        subject, host, runas, _path, arguments = match.groups()
        if subject != "deploy":
            violations.append(f"subject must be the documented deploy placeholder: {rule}")
        if host != "ALL":
            violations.append(f"host must be ALL: {rule}")
        if runas != "root":
            violations.append(f"run-as target must be root only: {rule}")
        if arguments is None:
            violations.append(f"command must constrain its arguments: {rule}")
        if "," in rule:
            violations.append(f"one rule per command specification: {rule}")
    return violations


def test_sudoers_contract_rejects_include_directives() -> None:
    # In sudoers, #include and #includedir are active directives, not
    # comments; an included file could grant extra root commands invisibly.
    for directive in (
        "#include /etc/sudoers.local",
        "#includedir /etc/sudoers.d",
        "@include /etc/sudoers.local",
        "@includedir /etc/sudoers.d",
    ):
        assert _sudoers_rule_violations(["# an ordinary comment", directive]), directive
    assert _sudoers_rule_violations(["# an ordinary comment", ""]) == []


def test_sudoers_contract_rejects_widened_rules() -> None:
    for widened in (
        "ALL ALL=(root) NOPASSWD: /usr/bin/systemctl daemon-reload",
        "%admin ALL=(root) NOPASSWD: /usr/bin/systemctl daemon-reload",
        "deploy ALL=(ALL) NOPASSWD: /usr/bin/systemctl daemon-reload",
        "deploy ALL=(root) NOPASSWD: /usr/bin/systemctl",
        "deploy ALL=(root) NOPASSWD: /usr/bin/systemctl daemon-reload, /bin/sh",
        "deploy ALL=(root) NOPASSWD: systemctl daemon-reload",
        "deploy ALL=(root) PASSWD: /usr/bin/systemctl daemon-reload",
        "deploy ALL=(root) NOPASSWD: ALL",
    ):
        assert _sudoers_rule_violations([widened]), widened


def test_deploy_sudoers_contract_covers_every_sudo_command() -> None:
    contract = ROOT / "deploy" / "sudoers" / "veetbot-deploy"
    assert contract.is_file(), "deploy/sudoers/veetbot-deploy is the deploy account's sudo contract"

    raw_lines = contract.read_text(encoding="utf-8").splitlines()
    assert _sudoers_rule_violations(raw_lines) == []
    rules = _sudoers_rules(raw_lines)
    assert rules
    specs = set()
    for rule in rules:
        match = _SUDOERS_RULE.match(rule)
        assert match is not None
        specs.add(f"{match.group(4)}{match.group(5) or ''}")

    # systemctl argv is deterministic, so its rules are exact — never globbed.
    assert all("*" not in spec for spec in specs if spec.startswith("/usr/bin/systemctl")), (
        "systemctl rules must name exact units and arguments"
    )

    # The exact unit lists come from release.sh itself, so a UNITS change
    # fails this test until the contract names the new argv.
    release_text = (ROOT / "deploy" / "app" / "release.sh").read_text(encoding="utf-8")
    units_match = re.search(r"^UNITS=\(([^)]*)\)", release_text, re.MULTILINE)
    assert units_match is not None
    units = units_match.group(1).split()
    scheduled_units = ["veetbot-schedule", *units]
    notification_units = ["veetbot-notify", *units]
    scheduled_notification_units = ["veetbot-notify", *scheduled_units]
    surface_units = ["veetbot-surface", *units]
    scheduled_surface_units = ["veetbot-surface", *scheduled_units]
    notification_surface_units = ["veetbot-surface", *notification_units]
    all_optional_units = ["veetbot-surface", *scheduled_notification_units]
    for argv in (
        units,
        scheduled_units,
        notification_units,
        scheduled_notification_units,
        surface_units,
        scheduled_surface_units,
        notification_surface_units,
        all_optional_units,
    ):
        assert f"/usr/bin/systemctl enable --now {' '.join(argv)}" in specs
        assert f"/usr/bin/systemctl restart {' '.join(argv)}" in specs
    for unit in [*scheduled_units, "veetbot-notify", "veetbot-surface"]:
        assert f"/usr/bin/systemctl is-active --quiet {unit}" in specs
        assert f"/usr/bin/systemctl show --property MainPID --value {unit}" in specs
    # Calling units have no readiness probe, so the release also confirms that
    # neither one restarted automatically after promotion.
    for unit in ("veetbot-call", "veetbot-call-ingress"):
        assert f"/usr/bin/systemctl is-active --quiet {unit}" in specs
        for unit_property in ("MainPID", "NRestarts"):
            assert f"/usr/bin/systemctl show --property {unit_property} --value {unit}" in specs
    assert "/usr/bin/systemctl daemon-reload" in specs
    assert "/usr/bin/systemctl stop veetbot-worker veetbot-async-worker" in specs
    assert "/usr/bin/systemctl restart veetbot-worker veetbot-async-worker" in specs
    assert "/usr/bin/systemctl disable --now veetbot-schedule" in specs
    assert "/usr/bin/systemctl disable --now veetbot-notify" in specs
    assert "/usr/bin/systemctl disable --now veetbot-surface" in specs
    assert (
        "/usr/bin/install -m 0644 "
        "/opt/veetbot/releases/*/.veetbot-notify.service "
        "/etc/systemd/system/veetbot-notify.service"
    ) in specs
    assert (
        "/usr/bin/install -m 0644 "
        "/opt/veetbot/releases/*/.veetbot-surface.service "
        "/etc/systemd/system/veetbot-surface.service"
    ) in specs

    used = set()
    for script in ("deploy/app/release.sh", "deploy/nginx/deploy.sh"):
        used.update(
            re.findall(
                r"\bsudo\s+([a-z][a-z0-9_.-]*)",
                (ROOT / script).read_text(encoding="utf-8"),
            )
        )
    assert used, "the contract exists because the deploy scripts invoke sudo"
    rule_binaries = {Path(spec.split()[0]).name for spec in specs}
    assert used <= rule_binaries, (
        f"sudo commands without a contract rule: {sorted(used - rule_binaries)}"
    )


def test_apple_ui_macos_destination_signs_ad_hoc_for_ci() -> None:
    """The macOS UI-test arm must not require a certificate or profile.

    CircleCI mac runners hold no Mac Development certificate for the team,
    and the app's entitlements (aps-environment, keychain access groups)
    require a provisioning profile no runner can mint. The macOS destination
    therefore builds with manual ad-hoc signing and no entitlements; the iOS
    simulator destinations never needed signing at all.
    """
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    recipe = _make_recipe(makefile, "test-apple-ui-macos")
    parts = recipe.split("-destination 'platform=macOS'")
    assert len(parts) == 2, "the macOS UI-test destination is missing"
    invocation_tail = parts[1]
    for override in (
        "CODE_SIGN_STYLE=Manual",
        "CODE_SIGN_IDENTITY=-",
        "CODE_SIGNING_REQUIRED=NO",
        "CODE_SIGN_ENTITLEMENTS=",
        "PROVISIONING_PROFILE_SPECIFIER=",
        "DEVELOPMENT_TEAM=",
    ):
        assert override in invocation_tail, f"macOS UI-test arm is missing {override}"


def test_apple_ui_builds_once_and_runs_phone_and_tablet_concurrently() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    recipe = _make_recipe(makefile, "test-apple-ui-ios")
    results = makefile.split("APPLE_RESULTS_RUN_DIR =", 1)[1].split("\n\n", 1)[0]

    assert "APPLE_TEST_RESULTS_DIR" in results
    assert "$(APPLE_RESULTS_RUN_DIR)" in recipe
    assert "-resultBundlePath" in recipe
    assert recipe.count("xcodebuild build-for-testing") == 1
    assert "-testProductsPath" in recipe
    invocations = recipe.split("xcodebuild test-without-building")[1:]
    # A sharded run first lists the cases (ADR-0230); one invocation runs them.
    assert sum("-enumerate-tests" not in tail.split(";", 1)[0] for tail in invocations) == 1
    assert "run_ios_ui_tests" in recipe
    assert 'run_ios_ui_tests iphone "$$iphone_device_id" &' in recipe
    assert 'run_ios_ui_tests ipad "$$ipad_device_id" &' in recipe
    assert "iphone_pid=$$!" in recipe
    assert "ipad_pid=$$!" in recipe
    assert 'wait "$$iphone_pid"' in recipe
    assert 'wait "$$ipad_pid"' in recipe


def test_apple_ui_test_products_run_without_project_or_scheme_options() -> None:
    """An xctestproducts run cannot also select a project or scheme."""
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    recipe = _make_recipe(makefile, "test-apple-ui-ios")

    invocations = [
        tail.split(";", 1)[0] for tail in recipe.split("xcodebuild test-without-building")[1:]
    ]
    assert invocations
    for invocation in invocations:
        assert "-testProductsPath" in invocation
        assert "-project" not in invocation
        assert "-scheme" not in invocation


def test_apple_ui_simulator_runs_collect_no_sysdiagnose() -> None:
    """A simulator run must not end the job on CircleCI's output timeout.

    Under Xcode 27 xcodebuild ended both hosted runs, one with a failure and one
    with only a skipped case, with ``simctl diagnose --timeout=600``. It printed
    nothing for those 600 seconds and collected nothing, so the step was ended
    at ten minutes without output and the failing case was never named. The
    result bundle already holds the failure, its screenshot and the element tree.
    """
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    recipe = _make_recipe(makefile, "test-apple-ui-ios")

    invocations = [
        tail.split(";", 1)[0] for tail in recipe.split("xcodebuild test-without-building")[1:]
    ]
    assert invocations
    for invocation in invocations:
        assert "-collect-test-diagnostics never" in invocation


def test_apple_ui_simulators_finish_booting_before_the_concurrent_runs() -> None:
    """Both simulators finish booting before either run installs its runner.

    Under Xcode 27.0 xcodebuild installs the UI-test runner about four seconds
    into a boot it starts itself, without waiting for SpringBoard. One cold boot
    has SpringBoard up by then; two at once delay it to about seven seconds, so
    it starts after the install, holds the runner as still being updated, and
    refuses the launch as Busy, "Application failed preflight checks". Separate
    copies of the test products fail the same way, so the shared bundle is not
    the cause. A simulator whose data migration failed ends ``bootstatus`` in
    about a second, so that boot waits for SpringBoard's own startup state.
    """
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    recipe = _make_recipe(makefile, "test-apple-ui-ios")

    assert "boot_ios_simulator() {" in recipe
    boot = recipe.split("boot_ios_simulator() {", 1)[1].split("run_ios_ui_tests() {", 1)[0]
    assert 'xcrun simctl bootstatus "$$1" -b' in boot
    assert "Finished" in boot
    assert "notifyutil -g com.apple.springboard.finishedstartup" in boot

    build = recipe.index("xcodebuild build-for-testing")
    first_run = recipe.index('run_ios_ui_tests iphone "$$iphone_device_id" &')
    for step in (
        'boot_ios_simulator "$$iphone_device_id" &',
        'boot_ios_simulator "$$ipad_device_id" &',
        'wait "$$iphone_boot_pid"',
        'wait "$$ipad_boot_pid"',
    ):
        assert build < recipe.index(step) < first_run, step


@pytest.mark.parametrize(
    ("boot_report", "startup_states", "expected_exit", "expected_polls"),
    [
        ("Finished", [], 0, 0),
        ("Data Migration Failed", ["no-answer", "0", "4242"], 0, 3),
        ("Data Migration Failed", ["0"], 1, 120),
    ],
    ids=["finished-boot", "springboard-starts-late", "springboard-never-starts"],
)
def test_apple_ui_boot_waits_until_springboard_has_started(
    tmp_path: Path,
    boot_report: str,
    startup_states: list[str],
    expected_exit: int,
    expected_polls: int,
) -> None:
    """A boot that does not report Finished returns only once SpringBoard is up.

    ``finishedstartup`` answers nothing or 0 until SpringBoard has started and
    its process id afterwards. Returning on the first answer would start the
    runs early and restore the refused launch, so the helper is run here
    against a stand-in ``xcrun`` instead of being matched as text.
    """
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    recipe = _make_recipe(makefile, "test-apple-ui-ios")
    helper = re.search(r"^\tboot_ios_simulator\(\) \{.*?^\t\}; \\\n", recipe, re.M | re.S)
    assert helper, "boot_ios_simulator is missing"
    states = tmp_path / "states"
    states.write_text("".join(f"{state}\n" for state in startup_states), encoding="utf-8")

    result = _run_recipe_shell(
        tmp_path,
        f"{helper.group(0)}\tboot_ios_simulator DEVICE-1\n",
        xcrun=(
            'case "$2" in\n'
            f"bootstatus) echo '{boot_report}' ;;\n"
            "spawn)\n"
            f'  polls=$(($(cat "{tmp_path}/polls" 2>/dev/null || echo 0) + 1))\n'
            f'  echo "$polls" > "{tmp_path}/polls"\n'
            f'  state=$(sed -n "${{polls}}p" "{states}")\n'
            f'  test -n "$state" || state=$(tail -n 1 "{states}")\n'
            '  test "$state" = no-answer ||\n'
            '    echo "com.apple.springboard.finishedstartup $state" ;;\n'
            "esac\n"
        ),
    )

    assert result.returncode == expected_exit, result.stderr
    polls = tmp_path / "polls"
    assert (int(polls.read_text()) if polls.exists() else 0) == expected_polls


def test_apple_ui_shuts_down_only_the_simulators_it_booted() -> None:
    """xcodebuild shuts down a simulator it booted but not one it found booted.

    Booting ahead of the runs would otherwise leave both simulators running
    after the target, while a simulator the developer already had open must
    stay open.
    """
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    recipe = _make_recipe(makefile, "test-apple-ui-ios")

    first_boot = recipe.index('boot_ios_simulator "$$iphone_device_id" &')
    assert recipe.index("xcrun simctl list devices booted") < first_boot
    finish = recipe.split("finish_apple_ui() {", 1)[1].split("};", 1)[0]
    assert "for device_id in $$simulators_booted_here" in finish
    assert 'xcrun simctl shutdown "$$device_id"' in finish
    assert 'rm -rf -- "$$apple_ui_tmp"' in finish
    assert "trap finish_apple_ui EXIT" in recipe


@pytest.mark.parametrize(
    ("already_booted", "expected"),
    [
        ([], ["IPHONE-1", "IPAD-1"]),
        (["IPAD-1"], ["IPHONE-1"]),
        (["IPHONE-1", "IPAD-1"], []),
    ],
    ids=["none-booted", "ipad-booted", "both-booted"],
)
def test_apple_ui_records_only_the_simulators_that_were_not_booted(
    tmp_path: Path, already_booted: list[str], expected: list[str]
) -> None:
    """A simulator found booted is left out of the list the target shuts down."""
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    recipe = _make_recipe(makefile, "test-apple-ui-ios")
    record = re.search(
        r'^\tfor device_id in "\$\$iphone_device_id" "\$\$ipad_device_id"; do \\\n.*?^\tdone; \\\n',
        recipe,
        re.M | re.S,
    )
    assert record, "the booted-simulator check is missing"
    assert record.start() < recipe.index('boot_ios_simulator "$$iphone_device_id" &')
    booted = "".join(f"    Simulator ({device_id}) (Booted)\n" for device_id in already_booted)

    result = _run_recipe_shell(
        tmp_path,
        'iphone_device_id=IPHONE-1; ipad_device_id=IPAD-1; simulators_booted_here=""; \\\n'
        f'{record.group(0)}\techo "$$simulators_booted_here"\n',
        xcrun=f"test \"$*\" = 'simctl list devices booted' || exit 64\nprintf '%s' '{booted}'\n",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == expected


def _simctl_device(name: str, device_type: str, udid: str) -> dict[str, object]:
    return {
        "name": name,
        "udid": udid,
        "deviceTypeIdentifier": f"com.apple.CoreSimulator.SimDeviceType.{device_type}",
        "isAvailable": True,
        "state": "Shutdown",
    }


# The owner's Mac on 2026-10-17: the iOS 27.1 runtime offers only the foldable
# iPhone Duo, while iOS 27.0 and 26.5 carry the standard iPhones and iPads.
_SIMCTL_WITH_FOLDABLE_ONLY_RUNTIME = {
    "devices": {
        "com.apple.CoreSimulator.SimRuntime.iOS-27-1": [
            _simctl_device("iPhone Duo", "iPhone-Duo", "FFFF0000-DUO"),
        ],
        "com.apple.CoreSimulator.SimRuntime.iOS-27-0": [
            _simctl_device("iPhone 18 Pro", "iPhone-18-Pro", "E7F5F449-18PRO"),
            _simctl_device("iPhone 17e", "iPhone-17e", "B2D0EFA5-17E"),
            _simctl_device("iPad Pro 13-inch (M5)", "iPad-Pro-13-inch-M5-12GB", "56B044C6-IPAD"),
            _simctl_device("iPad (A16)", "iPad-A16", "752B083E-IPAD"),
        ],
        "com.apple.CoreSimulator.SimRuntime.iOS-26-5": [
            _simctl_device("iPhone 17 Pro", "iPhone-17-Pro", "FFFE0000-17PRO"),
            _simctl_device("iPad (A16)", "iPad-A16", "FFFE0000-IPAD"),
        ],
        "com.apple.CoreSimulator.SimRuntime.watchOS-12-0": [
            _simctl_device("Apple Watch Series 11", "Apple-Watch-Series-11-46mm", "FFFFFFFF-W"),
        ],
    }
}


def _simulator_pick(makefile: str, variable: str, simctl: Any) -> str:
    """Run the target's own selection for ``variable`` over a simctl fixture."""
    recipe = _make_recipe(makefile, "test-apple-ui-ios")
    selection = re.search(
        rf"^\t{variable}=\$\$\(.*?\\\n\t\t\| python3 -c '(?P<program>[^']*)'\); \\$",
        recipe,
        re.M | re.S,
    )
    assert selection, f"the {variable} selection is missing"
    result = subprocess.run(
        ["python3", "-I", "-c", selection.group("program").replace("$$", "$")],
        input=json.dumps(simctl),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_apple_ui_ios_picks_a_standard_iphone_over_the_foldable_iphone_duo() -> None:
    """The iPhone journeys run on a conventional iPhone, never the iPhone Duo.

    The iOS 27.1 runtime supports only the foldable iPhone Duo device type, so
    ranking every iPhone by runtime alone chose it. The pick is the newest
    runtime that offers a standard iPhone, and the iPad pick is unchanged.
    """
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")

    assert (
        _simulator_pick(makefile, "iphone_device_id", _SIMCTL_WITH_FOLDABLE_ONLY_RUNTIME)
        == "E7F5F449-18PRO"
    )
    assert (
        _simulator_pick(makefile, "ipad_device_id", _SIMCTL_WITH_FOLDABLE_ONLY_RUNTIME)
        == "752B083E-IPAD"
    )


def test_apple_ui_ios_skips_a_renamed_iphone_duo() -> None:
    """The foldable is recognized by its device type, not by the name it shows."""
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    simctl = json.loads(json.dumps(_SIMCTL_WITH_FOLDABLE_ONLY_RUNTIME))
    simctl["devices"]["com.apple.CoreSimulator.SimRuntime.iOS-27-1"][0]["name"] = "iPhone 99"

    assert _simulator_pick(makefile, "iphone_device_id", simctl) == "E7F5F449-18PRO"


def test_apple_ui_ios_reports_no_iphone_when_only_the_foldable_is_available() -> None:
    """With no standard iPhone the pick is empty, so the target names what is missing."""
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    simctl = {
        "devices": {
            "com.apple.CoreSimulator.SimRuntime.iOS-27-1": [
                _simctl_device("iPhone Duo", "iPhone-Duo", "FFFF0000-DUO"),
            ]
        }
    }

    assert _simulator_pick(makefile, "iphone_device_id", simctl) == ""


def _run_recipe_shell(
    tmp_path: Path, fragment: str, *, xcrun: str
) -> subprocess.CompletedProcess[str]:
    """Run part of a Makefile recipe as make would, with a stand-in ``xcrun``.

    ``sleep`` is replaced as well, so a wait loop costs no wall-clock time.
    """
    stand_ins = tmp_path / "bin"
    stand_ins.mkdir()
    for name, body in (("xcrun", xcrun), ("sleep", "")):
        (stand_ins / name).write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
        (stand_ins / name).chmod(0o755)
    script = f"apple_developer_dir=/unused; \\\n{fragment}".replace("$$", "$")
    return subprocess.run(
        ["/bin/sh", "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={"PATH": f"{stand_ins}:/usr/bin:/bin"},
    )


def _make_recipe(makefile: str, target: str) -> str:
    """Return one Makefile rule, from its target line to the next rule."""
    rule = re.search(rf"^{re.escape(target)}:.*?(?=^[A-Za-z][\w.-]*:)", makefile, re.M | re.S)
    assert rule, f"{target} is missing"
    return rule.group(0)


def test_apple_ui_platform_targets_split_the_macos_and_simulator_suites() -> None:
    """CI runs each platform family on its own executor; the aggregate keeps both.

    Mac UI tests drive the real desktop, so the aggregate runs the two families
    one after the other even under ``make -j``.
    """
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    phony = makefile.split(".PHONY:", 1)[1].split("\n\n", 1)[0]
    assert "test-apple-ui-macos" in phony
    assert "test-apple-ui-ios" in phony

    aggregate = _make_recipe(makefile, "test-apple-ui")
    assert aggregate.splitlines()[0] == "test-apple-ui:"
    assert aggregate.index("$(MAKE) --no-print-directory test-apple-ui-macos") < aggregate.index(
        "$(MAKE) --no-print-directory test-apple-ui-ios"
    )
    assert "xcodebuild" not in aggregate

    macos = _make_recipe(makefile, "test-apple-ui-macos")
    assert "-destination 'platform=macOS'" in macos
    assert "simctl" not in macos
    assert "build-for-testing" not in macos

    ios = _make_recipe(makefile, "test-apple-ui-ios")
    assert "platform=macOS" not in ios
    assert ios.count("xcodebuild build-for-testing") == 1
    assert "run_ios_ui_tests iphone" in ios
    assert "run_ios_ui_tests ipad" in ios

    for recipe in (_make_recipe(makefile, "test-apple"), macos, ios):
        assert "$(APPLE_FULL_XCODE)" in recipe
    for recipe in (macos, ios):
        assert "$(APPLE_RESULTS_RUN_DIR)" in recipe


def _swift_functions(source: str) -> dict[str, str]:
    """Split a Swift type's members into function bodies keyed by name."""
    starts = list(re.finditer(r"^    (?:override )?(?:private )?func (\w+)\(", source, re.M))
    return {
        match.group(1): source[match.end() : following.start() if following else len(source)]
        for match, following in zip(starts, [*starts[1:], None], strict=True)
    }


def test_apple_ui_cases_configure_the_fixture_before_one_launch() -> None:
    """Each case pays for one app launch unless it is exercising a relaunch.

    Launching in ``setUp`` and then terminating to add a launch argument
    doubled the launch cost of every such case on all three destinations.
    """
    source = (
        ROOT / "clients" / "apple" / "VeetbotUITests" / "ConversationNavigationUITests.swift"
    ).read_text(encoding="utf-8")
    functions = _swift_functions(source)

    setup = functions["setUp"]
    assert "app.launch()" not in setup
    assert 'app.launchArguments.append("--ui-testing-conversation-navigation")' in setup
    for name, body in functions.items():
        first = re.search(r"app\.(launch|terminate)\(\)", body)
        assert first is None or first.group(1) == "launch", (
            f"{name} terminates the app before launching it"
        )
        if name.startswith("test"):
            launches = re.search(
                r"app\.launch\(\)|launchFullEmailInbox\(\)|submitSlowChatMessage\(", body
            )
            assert launches, f"{name} never launches the app"


def test_apple_ui_mac_cases_launch_without_restoring_saved_windows() -> None:
    """Each Mac case opens a new main window instead of restoring saved ones.

    XCTest ends the app without quitting it, so AppKit kept whatever window list
    the previous launch saved. After the macOS 27 upgrade SwiftUI could not
    restore the saved window, the launch saved an empty list, and every later
    launch restored that empty list and opened no window.

    The pair must come before the bare fixture flags. Launch arguments are read
    as ``-key value`` pairs, so a flag ahead of it takes the key as its value and
    leaves ``YES`` for AppKit to open as a document, which also opens no window.
    """
    source = (
        ROOT / "clients" / "apple" / "VeetbotUITests" / "ConversationNavigationUITests.swift"
    ).read_text(encoding="utf-8")
    setup = _swift_functions(source)["setUp"]

    mac = re.search(r"#if os\(macOS\)\n(.*?)#endif", setup, re.S)
    assert mac, "setUp has no macOS launch configuration"
    assert 'app.launchArguments = ["-ApplePersistenceIgnoreState", "YES"]' in mac.group(1)
    assert mac.start() < setup.index('app.launchArguments.append("--ui-testing-'), (
        "a fixture flag precedes the state pair and would consume its key"
    )


def test_apple_ui_overflow_destinations_are_tapped_at_a_point() -> None:
    """The overflow menu's items are tapped at their centre, not as elements.

    On the iOS 27.0 iPad simulator XCUITest's element tap on the menu's first
    item, Memory, is swallowed and the menu stays open, three runs of three,
    while a tap at any of eleven points across that item, its centre included,
    opens the browser. The item must still exist and be hittable first.
    The point is anchored to the app window because menu-element coordinates
    can carry zero-size parent-window metadata on the hosted simulator.
    """
    source = (
        ROOT / "clients" / "apple" / "VeetbotUITests" / "ConversationNavigationUITests.swift"
    ).read_text(encoding="utf-8")
    helper = _swift_functions(source)["openSidebarDestination"]

    assert "XCTAssertTrue(destination.waitForExistence(timeout: 5))" in helper
    assert (
        r"XCTAssertTrue(destination.wait(for: \.isHittable, toEqual: true, timeout: 10))" in helper
    )
    assert "let window = app.windows.firstMatch" in helper
    assert 'let toolbarMore = window.buttons["chat.more"]' in helper
    assert 'let compactMore = window.buttons["sidebar.more"]' in helper
    assert "toolbarMore.exists || compactMore.exists" in helper
    assert "let regularWidth = toolbarMore.exists" in helper
    assert "let moreButton = regularWidth ? toolbarMore : compactMore" in helper
    for identifier, label in {
        "sidebar.memory": "Memory",
        "sidebar.schedules": "Schedules",
        "sidebar.persona": "Persona",
        "sidebar.settings": "Settings",
    }.items():
        assert f'"{identifier}": "{label}"' in helper
    assert (
        "let destination = window.buttons[regularWidth ? "
        "(utilityLabels[identifier] ?? identifier) : identifier]"
    ) in helper
    assert "let target = destination.frame" in helper
    assert "let windowFrame = window.frame" in helper
    assert "XCTAssertTrue(windowFrame.contains(target))" in helper
    assert "window.coordinate(withNormalizedOffset: .zero).withOffset(CGVector(" in helper
    assert "dx: target.midX - windowFrame.minX, dy: target.midY - windowFrame.minY" in helper
    assert ")).tap()" in helper
    assert "destination.waitForNonExistence(timeout: 2)" in helper
    assert "destination.tap()" not in helper


def _milestones_fixture(tmp_path: Path, page: str | None) -> None:
    status = tmp_path / "docs" / "status"
    status.mkdir(parents=True, exist_ok=True)
    milestones = {
        "0": {"title": "Repository and engineering foundation", "status": "complete"},
        "1": {
            "title": "In-memory vertical slice",
            "status": "in_progress",
            "open_items": ["Hosted CI on the final head", "Owner smoke of the flow"],
        },
        "2": {"title": "PostgreSQL persistence and durable worker", "status": "authorized"},
    }
    (status / "project-state.yaml").write_text(
        yaml.safe_dump({"project": {"current_milestone": 0}, "milestones": milestones}),
        encoding="utf-8",
    )
    if page is not None:
        (status / "milestones.md").write_text(page, encoding="utf-8")


_CONSISTENT_MILESTONES_PAGE = """\
# Milestones

## Complete

- **Milestone 0 — Repository and engineering foundation** — delivered.

## In progress

### Milestone 1 — In-memory vertical slice

- [ ] Hosted CI on the final head
- [ ] Owner smoke of the flow

## Authorized

- **Milestone 2 — PostgreSQL persistence and durable worker**

## Deferred

Roadmap prose only; no milestone entries live here.
"""


def _milestones_page_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, page: str | None
) -> list[str]:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    check_docs = importlib.import_module("check_docs")
    _milestones_fixture(tmp_path, page)
    monkeypatch.setattr(check_docs, "ROOT", tmp_path)
    monkeypatch.setattr(check_docs, "errors", [])
    check_docs.check_milestones_page()
    return list(check_docs.errors)


def test_milestones_page_reconciles_against_project_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert _milestones_page_errors(monkeypatch, tmp_path, _CONSISTENT_MILESTONES_PAGE) == []


def test_milestones_page_reports_nonnumeric_state_key_and_continues(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    check_docs = importlib.import_module("check_docs")
    _milestones_fixture(tmp_path, _CONSISTENT_MILESTONES_PAGE)
    state_path = tmp_path / "docs" / "status" / "project-state.yaml"
    state = yaml.safe_load(state_path.read_text(encoding="utf-8"))
    state["milestones"]["current"] = {
        "title": "Invalid milestone key",
        "status": "authorized",
    }
    state["milestones"]["2"]["title"] = "Drifted title"
    state_path.write_text(yaml.safe_dump(state), encoding="utf-8")
    monkeypatch.setattr(check_docs, "ROOT", tmp_path)
    monkeypatch.setattr(check_docs, "errors", [])

    check_docs.check_milestones_page()

    assert "project-state.yaml has a non-numeric milestone key 'current'" in check_docs.errors
    assert any("milestone 2" in error and "title" in error for error in check_docs.errors)


def test_milestones_page_rejects_duplicate_normalized_state_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    check_docs = importlib.import_module("check_docs")
    _milestones_fixture(tmp_path, _CONSISTENT_MILESTONES_PAGE)
    state_path = tmp_path / "docs" / "status" / "project-state.yaml"
    state = yaml.safe_load(state_path.read_text(encoding="utf-8"))
    state["milestones"]["01"] = dict(state["milestones"]["1"])
    state["milestones"]["01"]["title"] = "Duplicate milestone record"
    state_path.write_text(yaml.safe_dump(state, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(check_docs, "ROOT", tmp_path)
    monkeypatch.setattr(check_docs, "errors", [])

    check_docs.check_milestones_page()

    assert check_docs.errors == ["project-state.yaml declares milestone 1 more than once"]


def test_milestones_page_accepts_normalized_state_key_alias(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    check_docs = importlib.import_module("check_docs")
    _milestones_fixture(tmp_path, _CONSISTENT_MILESTONES_PAGE)
    state_path = tmp_path / "docs" / "status" / "project-state.yaml"
    state = yaml.safe_load(state_path.read_text(encoding="utf-8"))
    state["milestones"]["01"] = state["milestones"].pop("1")
    state_path.write_text(yaml.safe_dump(state, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(check_docs, "ROOT", tmp_path)
    monkeypatch.setattr(check_docs, "errors", [])

    check_docs.check_milestones_page()

    assert check_docs.errors == []


def test_milestones_page_flags_absence_coverage_and_grouping(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    errors = _milestones_page_errors(monkeypatch, tmp_path, None)
    assert any("docs/status/milestones.md" in e and "missing" in e for e in errors)

    dropped = _CONSISTENT_MILESTONES_PAGE.replace(
        "- **Milestone 2 — PostgreSQL persistence and durable worker**\n", ""
    )
    errors = _milestones_page_errors(monkeypatch, tmp_path, dropped)
    assert any("milestone 2" in e and "missing" in e for e in errors)

    misgrouped = _CONSISTENT_MILESTONES_PAGE.replace(
        "## Authorized\n\n- **Milestone 2 — PostgreSQL persistence and durable worker**",
        "## Authorized\n",
    ).replace(
        "- **Milestone 0 — Repository and engineering foundation** — delivered.",
        "- **Milestone 0 — Repository and engineering foundation** — delivered.\n"
        "- **Milestone 2 — PostgreSQL persistence and durable worker**",
    )
    errors = _milestones_page_errors(monkeypatch, tmp_path, misgrouped)
    assert any("milestone 2" in e and "'Complete'" in e and "'authorized'" in e for e in errors)

    retitled = _CONSISTENT_MILESTONES_PAGE.replace(
        "Milestone 0 — Repository and engineering foundation",
        "Milestone 0 — Repository foundation",
    )
    errors = _milestones_page_errors(monkeypatch, tmp_path, retitled)
    assert any("milestone 0" in e and "title" in e for e in errors)

    duplicated = _CONSISTENT_MILESTONES_PAGE.replace(
        "- **Milestone 2 — PostgreSQL persistence and durable worker**",
        "- **Milestone 2 — PostgreSQL persistence and durable worker**\n"
        "- **Milestone 2 — PostgreSQL persistence and durable worker**",
    )
    errors = _milestones_page_errors(monkeypatch, tmp_path, duplicated)
    assert any("milestone 2" in e and "once" in e for e in errors)


def test_milestones_page_flags_checklist_drift(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    drifted = _CONSISTENT_MILESTONES_PAGE.replace("- [ ] Owner smoke of the flow\n", "")
    errors = _milestones_page_errors(monkeypatch, tmp_path, drifted)
    assert any("milestone 1" in e and "open_items" in e for e in errors)

    checked = _CONSISTENT_MILESTONES_PAGE.replace(
        "- [ ] Hosted CI on the final head", "- [x] Hosted CI on the final head"
    )
    errors = _milestones_page_errors(monkeypatch, tmp_path, checked)
    assert any("milestone 1" in e and "checked" in e for e in errors)


def test_milestones_page_requires_open_items_for_in_progress(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    check_docs = importlib.import_module("check_docs")
    _milestones_fixture(tmp_path, _CONSISTENT_MILESTONES_PAGE)
    state_path = tmp_path / "docs" / "status" / "project-state.yaml"
    state = yaml.safe_load(state_path.read_text(encoding="utf-8"))
    del state["milestones"]["1"]["open_items"]
    state_path.write_text(yaml.safe_dump(state), encoding="utf-8")
    monkeypatch.setattr(check_docs, "ROOT", tmp_path)
    monkeypatch.setattr(check_docs, "errors", [])
    check_docs.check_milestones_page()
    assert any("milestone 1" in e and "open_items" in e for e in check_docs.errors)


def test_iphone_shard_runs_ios_package_cases() -> None:
    config = yaml.safe_load((ROOT / ".circleci/config.yml").read_text())
    job = config["jobs"]["apple-ios-device"]
    commands = "\n".join(_run_command(step) for step in job["steps"] if "run" in step)
    assert "make test-apple-ios-package" in commands
    assert "CIRCLE_NODE_INDEX" in commands
    recipe = _make_recipe((ROOT / "Makefile").read_text(), "test-apple-ios-package")
    assert "iOS Simulator" in recipe
    assert "-scheme VeetbotAppleClient" in recipe


def test_live_targets_separate_private_replays_and_require_passes() -> None:
    makefile = (ROOT / "Makefile").read_text()
    providers = _make_recipe(makefile, "test-live")
    assert "run_live_tests.py providers" in providers
    assert "-eq 5" not in providers
    replay = _make_recipe(makefile, "test-live-replay")
    assert "run_live_tests.py replay" in replay


@pytest.mark.parametrize("outcome", ["skipped", "missing", "passed"])
def test_nightly_requires_every_live_case(monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    from scripts import run_live_tests

    def simulate(args: list[str], *, plugins: list[Any]) -> int:
        # A successful pytest status alone also covers skipped or deselected cases.
        cases = [
            "test_judgment_provider_live.py::test_typesafe_one_call_smoke",
            "test_model_providers_m3.py::test_vendor_one_call_smoke[anthropic]",
            "test_model_providers_m3.py::test_vendor_one_call_smoke[openai]",
            *(
                f"test_recall_audit_replay.py::test_synthetic_recall[{name}]"
                for name in (
                    "garden-explicit",
                    "training-implicit",
                    "portfolio-implicit",
                    "mother-implicit",
                    "mother-planning",
                )
            ),
        ]
        for case in cases:
            last = case == cases[-1]
            if last and outcome == "missing":
                continue
            passed = not last or outcome == "passed"
            plugins[0].pytest_runtest_logreport(
                SimpleNamespace(
                    nodeid=f"tests/live/{case}", when="call", passed=passed, skipped=not passed
                )
            )
        return 0

    monkeypatch.setattr(pytest, "main", simulate)
    assert run_live_tests.main("providers") == (0 if outcome == "passed" else 1)


def test_people_load_target_selects_the_opt_in_diagnostic() -> None:
    recipe = _make_recipe((ROOT / "Makefile").read_text(), "test-people-load")
    assert "RUN_PEOPLE_LOAD_TESTS=1" in recipe
    assert "tests/integration/test_people_load_m28.py" in recipe
    assert "VEETBOT_TEST_DATABASE_DISPOSABLE=1" not in recipe


@pytest.mark.parametrize(("mode", "allowed"), [("blocked", False), ("browser", True)])
def test_only_browser_tests_reach_their_registered_relay(
    mode: Literal["blocked", "browser"], allowed: bool
) -> None:
    token = NETWORK_MODE.set(mode)
    try:
        with (
            allow_local_browser_relay(9),
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client,
        ):
            if allowed:
                client.connect(("127.0.0.1", 9))
            else:
                with pytest.raises(RuntimeError, match="blocked network connection"):
                    client.connect(("127.0.0.1", 9))
            with pytest.raises(RuntimeError, match="blocked network connection"):
                client.connect(("127.0.0.1", 10))
    finally:
        NETWORK_MODE.reset(token)
