"""The platform reaches a bridge's renewal only through its child process (ADR-0384)."""

from __future__ import annotations

import sys
import textwrap
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from agent_core.adapters.mcp.bridge_sign_in import SubprocessBridgeSignIn
from agent_core.domain.errors import MCPGrantRejectedError, MCPServerUnavailableError

ORIGIN = "https://scalevp-mcp.com"
SERVER = {
    "resource": ORIGIN + "/",
    "issuer": ORIGIN + "/",
    "authorization_endpoint": ORIGIN + "/authorize",
    "token_endpoint": ORIGIN + "/token",
    "registration_endpoint": ORIGIN + "/register",
    "sign_in_lifetime_seconds": 2_592_000,
}
START: dict[str, Any] = {
    "redirect_uri": "https://api.example.test/v1/mcp-oauth/callback",
    "client_id": None,
    "state": "state-1",
    "challenge": "challenge-1",
}
COMPLETE: dict[str, Any] = {
    "redirect_uri": "https://api.example.test/v1/mcp-oauth/callback",
    "client_id": "client-1",
    "code": "code-1",
    "verifier": "verifier-1",
    "attempt": "attempt-1",
    "not_before": datetime.fromtimestamp(1_800_000_000.25, UTC),
}


def _bridge(tmp_path: Path, body: str, **options: float) -> SubprocessBridgeSignIn:
    """A stand-in bridge: `body` runs with `step`, `received` and `SERVER` bound."""

    script = tmp_path / "bridge.py"
    script.write_text(
        "import json, os, sys, time\n"
        f"SERVER = {SERVER!r}\n"
        "step = sys.argv[1:]\n"
        "received = json.loads(sys.stdin.read())\n" + textwrap.dedent(body),
        encoding="utf-8",
    )
    return SubprocessBridgeSignIn(
        command=(sys.executable, str(script)),
        environment={"SVP_MCP_CREDENTIAL_FILE": "/grant/credential.json"},
        **options,
    )


async def test_starting_sends_the_attempt_on_standard_input_and_reads_one_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AMBIENT_VALUE", "must-not-reach-the-child")
    bridge = _bridge(
        tmp_path,
        """
        assert step == ["renew", "start"], step
        assert "AMBIENT_VALUE" not in os.environ
        assert os.environ["SVP_MCP_CREDENTIAL_FILE"] == "/grant/credential.json"
        assert received["client_id"] is None
        url = SERVER["authorization_endpoint"] + "?state=" + received["state"]
        print(json.dumps({
            "client_id": "client-1",
            "authorization_url": url + "&code_challenge=" + received["challenge"],
            "authorization_server": SERVER,
        }))
        """,
    )

    started = await bridge.start(**START)

    assert started.client_id == "client-1"
    assert started.authorization_url == (
        f"{ORIGIN}/authorize?state=state-1&code_challenge=challenge-1"
    )
    assert started.metadata.token_endpoint == ORIGIN + "/token"
    assert started.metadata.sign_in_lifetime_seconds == 30 * 86_400


async def test_completing_sends_the_code_and_brings_back_only_the_receipt(tmp_path: Path) -> None:
    done = tmp_path / "done"
    bridge = _bridge(
        tmp_path,
        f"""
        assert step == ["renew", "complete"], step
        assert received == {{
            "redirect_uri": "https://api.example.test/v1/mcp-oauth/callback",
            "client_id": "client-1",
            "code": "code-1",
            "verifier": "verifier-1",
            "attempt": "attempt-1",
            "not_before": 1800000000.25,
        }}
        open({str(done)!r}, "w").close()
        print(json.dumps({{
            "attempt": received["attempt"],
            "renewed_at": 1800000000.5,
            "access_token": "must-not-be-read",
        }}))
        """,
    )

    renewal = await bridge.complete(**COMPLETE)

    assert done.exists()
    assert renewal.model_dump() == {
        "attempt": "attempt-1",
        "renewed_at": datetime.fromtimestamp(1_800_000_000.5, UTC),
    }


@pytest.mark.parametrize(
    ("code", "error"),
    [
        ("svp.credential_rejected", MCPGrantRejectedError),
        ("svp.response_invalid", MCPGrantRejectedError),
        ("svp.arguments_invalid", MCPGrantRejectedError),
        ("svp.provider_rejected", MCPGrantRejectedError),
        ("svp.provider_unavailable", MCPServerUnavailableError),
        ("svp.rate_limited", MCPServerUnavailableError),
        ("svp.credential_invalid", MCPServerUnavailableError),
        ("Traceback: private diagnostic", MCPServerUnavailableError),
    ],
)
async def test_a_failed_child_becomes_a_content_free_failure(
    tmp_path: Path, code: str, error: type[Exception]
) -> None:
    bridge = _bridge(tmp_path, f"sys.exit({code!r})\n")

    with pytest.raises(error) as raised:
        await bridge.complete(**COMPLETE)

    assert "private" not in str(raised.value) and "svp." not in str(raised.value)


@pytest.mark.parametrize(
    "answer",
    [
        "print('not json')",
        "print(json.dumps([]))",
        "print(json.dumps({'client_id': 'client-1'}))",
        "print(json.dumps({'client_id': 'c', 'authorization_server': SERVER,"
        " 'authorization_url': 'https://elsewhere.example/authorize?state=s'}))",
        "print(json.dumps({'client_id': 'c', 'authorization_server': SERVER,"
        " 'authorization_url': 'http://scalevp-mcp.com/authorize?state=s'}))",
        "print(json.dumps({'client_id': 'c', 'authorization_server': SERVER,"
        " 'authorization_url': 'https://scalevp-mcp.com/consent?state=s'}))",
        "print(json.dumps({'client_id': 'c', 'authorization_server': SERVER,"
        " 'authorization_url': 'https://scalevp-mcp.com:8443/authorize?state=s'}))",
        "print('x' * 70000)",
    ],
    ids=[
        "not-json",
        "not-an-object",
        "incomplete",
        "another-host",
        "plain-http",
        "another-path",
        "another-port",
        "oversized",
    ],
)
async def test_an_answer_the_platform_cannot_trust_is_an_outage(
    tmp_path: Path, answer: str
) -> None:
    with pytest.raises(MCPServerUnavailableError):
        await _bridge(tmp_path, answer + "\n").start(**START)


@pytest.mark.parametrize("seconds", ["0", "-5", "'soon'", str(11 * 365 * 86_400)])
async def test_an_implausible_lifetime_is_an_outage(tmp_path: Path, seconds: str) -> None:
    bridge = _bridge(
        tmp_path,
        f"""
        print(json.dumps({{
            "client_id": "client-1",
            "authorization_url": SERVER["authorization_endpoint"] + "?state=s",
            "authorization_server": {{**SERVER, "sign_in_lifetime_seconds": {seconds}}},
        }}))
        """,
    )

    with pytest.raises(MCPServerUnavailableError):
        await bridge.start(**START)


async def test_the_latest_renewal_is_read_from_the_bridge(tmp_path: Path) -> None:
    renewed = _bridge(
        tmp_path,
        """
        assert step == ["renew", "status"], step
        assert received == {}
        print(json.dumps({
            "attempt": "attempt-1",
            "renewed_at": 1800000000.5,
            "sign_in_lifetime_seconds": 2592000,
        }))
        """,
    )

    status = await renewed.status()

    assert status.renewal is not None and status.renewal.attempt == "attempt-1"
    assert status.renewal.renewed_at == datetime.fromtimestamp(1_800_000_000.5, UTC)
    assert status.sign_in_lifetime_seconds == 30 * 86_400
    # Each stand-in replaces the one before it, so the empty case comes second.
    never = _bridge(tmp_path, "print(json.dumps({'attempt': None, 'renewed_at': None}))\n")
    assert (await never.status()).model_dump() == {
        "renewal": None,
        "sign_in_lifetime_seconds": None,
    }


@pytest.mark.parametrize(
    "receipt",
    [
        "{'attempt': 'attempt-1', 'renewed_at': None}",
        "{'attempt': None, 'renewed_at': 1800000000}",
        "{'attempt': 7, 'renewed_at': 1800000000}",
        "{'attempt': 'attempt-1', 'renewed_at': 'today'}",
        "{'attempt': 'attempt-1', 'renewed_at': True}",
        "{'attempt': 'attempt-1', 'renewed_at': -1}",
        "{'attempt': 'attempt-1', 'renewed_at': 1e30}",
        "{'attempt': 'x' * 129, 'renewed_at': 1800000000}",
        "{'attempt': None, 'renewed_at': None, 'sign_in_lifetime_seconds': 0}",
        "{'attempt': None, 'renewed_at': None, 'sign_in_lifetime_seconds': 'long'}",
    ],
)
async def test_a_receipt_the_platform_cannot_trust_is_an_outage(
    tmp_path: Path, receipt: str
) -> None:
    with pytest.raises(MCPServerUnavailableError):
        await _bridge(tmp_path, f"print(json.dumps({receipt}))\n").status()


async def test_a_completion_that_answers_without_its_receipt_is_an_outage(tmp_path: Path) -> None:
    """The sweep will ask the bridge instead; the callback does not guess the time."""
    with pytest.raises(MCPServerUnavailableError):
        await _bridge(tmp_path, "print(json.dumps({'status': 'renewed'}))\n").complete(**COMPLETE)


async def test_a_receipt_for_another_attempt_does_not_complete_this_one(tmp_path: Path) -> None:
    """An earlier renewal's receipt says nothing about the code this callback carried."""
    bridge = _bridge(
        tmp_path, "print(json.dumps({'attempt': 'attempt-0', 'renewed_at': 1800000000.5}))\n"
    )

    with pytest.raises(MCPServerUnavailableError):
        await bridge.complete(**COMPLETE)


async def test_a_bridge_that_does_not_answer_is_stopped(tmp_path: Path) -> None:
    marker = tmp_path / "finished"
    bridge = _bridge(
        tmp_path,
        f"""
        time.sleep(3)
        open({str(marker)!r}, "w").close()
        """,
        timeout_seconds=0.3,
    )

    with pytest.raises(MCPServerUnavailableError):
        await bridge.complete(**COMPLETE)

    assert not marker.exists()


async def test_a_command_that_cannot_run_is_an_outage(tmp_path: Path) -> None:
    bridge = SubprocessBridgeSignIn(command=(str(tmp_path / "absent"),), environment={})

    with pytest.raises(MCPServerUnavailableError):
        await bridge.start(**START)


async def test_the_real_bridge_refuses_to_start_without_a_grant_and_sends_nothing(
    tmp_path: Path,
) -> None:
    """The shipped package, as a real child: a missing grant stops it before any request."""

    bridge = SubprocessBridgeSignIn(
        command=(sys.executable, "-m", "svp_mcp"),
        environment={"SVP_MCP_CREDENTIAL_FILE": str(tmp_path / "missing.json")},
    )

    with pytest.raises(MCPServerUnavailableError):
        await bridge.start(**START)

    assert list(tmp_path.iterdir()) == []
