"""MCPBridgeSignIn contract (ADR-0384): a sign-in page, then a renewal, and no token back."""

from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from agent_core.adapters.mcp.bridge_sign_in import SubprocessBridgeSignIn
from agent_core.domain.errors import MCPGrantRejectedError, MCPServerUnavailableError
from agent_core.ports.mcp import MCPBridgeSignIn
from tests.gates.test_svp_renewal_adr0384 import FakeBridge

CALLBACK = "https://api.veetbot.example/v1/mcp-oauth/callback"
# A stand-in for a bridge package: it answers like `python -m svp_mcp renew`.
CHILD = """
import json, sys
SERVER = {
    "resource": "https://scalevp-mcp.com/",
    "issuer": "https://scalevp-mcp.com/",
    "authorization_endpoint": "https://scalevp-mcp.com/authorize",
    "token_endpoint": "https://scalevp-mcp.com/token",
    "registration_endpoint": "https://scalevp-mcp.com/register",
    "sign_in_lifetime_seconds": 2592000,
}
step = sys.argv[-1]
received = json.loads(sys.stdin.read())
receipt = __file__ + ".renewal"
if step == "status":
    try:
        answer = json.loads(open(receipt).read())
    except FileNotFoundError:
        answer = {"attempt": None, "renewed_at": None}
    print(json.dumps({**answer, "sign_in_lifetime_seconds": 2592000}))
    sys.exit(0)
if MODE != "works":
    sys.exit("svp.credential_rejected" if MODE == "refuses" else "svp.provider_unavailable")
if step == "start":
    client_id = received["client_id"] or "client-1"
    print(json.dumps({
        "client_id": client_id,
        "authorization_url": SERVER["authorization_endpoint"]
        + "?state=" + received["state"] + "&code_challenge=" + received["challenge"],
        "authorization_server": SERVER,
    }))
else:
    floor = received["not_before"]
    renewed = {
        "attempt": received["attempt"],
        "renewed_at": 1800000000.0 if floor is None or floor < 1800000000.0 else floor + 0.001,
    }
    open(receipt, "w").write(json.dumps(renewed))
    print(json.dumps(renewed))
"""


async def assert_bridge_sign_in_contract(
    bridge: MCPBridgeSignIn, *, refusing: MCPBridgeSignIn, unavailable: MCPBridgeSignIn
) -> None:
    """``refusing`` and ``unavailable`` are the same bridge, failing in each closed way."""
    started = await bridge.start(
        redirect_uri=CALLBACK, client_id=None, state="state-1", challenge="challenge-1"
    )
    assert started.client_id
    page = urlsplit(started.authorization_url)
    endpoint = urlsplit(started.metadata.authorization_endpoint)
    # The owner's browser goes only to the authorization server the bridge named.
    assert (page.scheme, page.netloc, page.path) == ("https", endpoint.netloc, endpoint.path)
    query = parse_qs(page.query)
    assert query["state"] == ["state-1"] and query["code_challenge"] == ["challenge-1"]

    kept = await bridge.start(
        redirect_uri=CALLBACK, client_id="client-kept", state="state-2", challenge="challenge-2"
    )
    assert kept.client_id == "client-kept"

    # A completed renewal brings back its name and time, and never a token.
    before = await bridge.status()
    assert before.renewal is None and before.sign_in_lifetime_seconds == 30 * 86_400
    completed = await bridge.complete(
        redirect_uri=CALLBACK,
        client_id=started.client_id,
        code="code-1",
        verifier="verifier-1",
        attempt="attempt-1",
        not_before=None,
    )
    assert completed.attempt == "attempt-1" and completed.renewed_at.utcoffset() is not None
    # A caller that never read that answer can still learn which attempt is in place.
    assert (await bridge.status()).renewal == completed

    for failing, error in (
        (refusing, MCPGrantRejectedError),
        (unavailable, MCPServerUnavailableError),
    ):
        with pytest.raises(error):
            await failing.complete(
                redirect_uri=CALLBACK,
                client_id="client-1",
                code="code-1",
                verifier="verifier-1",
                attempt="attempt-2",
                not_before=None,
            )
        # A refused or failed attempt is never reported as the grant in place.
        assert (await failing.status()).renewal is None

    # A renewal is dated after the sign-in its caller last recorded, whatever the clock says.
    floor = completed.renewed_at + timedelta(days=1)
    after = await bridge.complete(
        redirect_uri=CALLBACK,
        client_id=started.client_id,
        code="code-3",
        verifier="verifier-3",
        attempt="attempt-3",
        not_before=floor,
    )
    assert after.renewed_at > floor


def _child(tmp_path: Path, mode: str) -> SubprocessBridgeSignIn:
    script = tmp_path / f"{mode}.py"
    script.write_text(f"MODE = {mode!r}\n{CHILD}", encoding="utf-8")
    return SubprocessBridgeSignIn(command=(sys.executable, str(script)), environment={})


async def test_the_child_process_adapter_is_a_bridge_sign_in(tmp_path: Path) -> None:
    await assert_bridge_sign_in_contract(
        _child(tmp_path, "works"),
        refusing=_child(tmp_path, "refuses"),
        unavailable=_child(tmp_path, "fails"),
    )


async def test_the_gate_double_is_a_bridge_sign_in() -> None:
    await assert_bridge_sign_in_contract(
        FakeBridge(),
        refusing=FakeBridge(complete_error=MCPGrantRejectedError("refused")),
        unavailable=FakeBridge(complete_error=MCPServerUnavailableError("unavailable")),
    )
