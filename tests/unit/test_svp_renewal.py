"""The bridge renews its own grant from the platform's callback (ADR-0384)."""

from __future__ import annotations

import io
import json
import os
import stat
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx
import pytest

import svp_mcp.__main__ as svp_main
from svp_mcp import renewal
from svp_mcp.constants import (
    AUTHORIZATION_ENDPOINT,
    CREDENTIAL_VARIABLE,
    DOCUMENT_URL,
    GRANT_LIFETIME_SECONDS,
    REGISTRATION_ENDPOINT,
    RESOURCE,
    TOKEN_ENDPOINT,
)
from svp_mcp.credential import CredentialStore, read_state
from svp_mcp.errors import SvpError

NOW = 1_800_000_000.0
CALLBACK = "https://api.example.test/v1/mcp-oauth/callback"
# Later grants' refresh tokens, spelled so the secret scanner reads them as the
# placeholders they are.
SECOND = "-".join(("refresh", "second"))
THIRD = "-".join(("refresh", "third"))
NEWER = "-".join(("refresh", "newer"))
_ENTRY = '{"attempt": "a", "renewed_at": 1, "grants": ["' + "0" * 64 + '"]}'
NO_RENEWAL = {
    "attempt": None,
    "renewed_at": None,
    "sign_in_lifetime_seconds": GRANT_LIFETIME_SECONDS,
}
ENDED = {
    "version": 1,
    "client_id": "client-old",
    "refresh_token": "refresh-ended",
    "access_token": "access-ended",
    "expires_at": NOW - 86_400,
}


class Service:
    def __init__(
        self,
        *,
        registration: dict[str, object] | None = None,
        token_status: int = 200,
        refresh_token: str | None = "refresh-new",
        access: str = "access-new",
        document_status: int = 200,
    ) -> None:
        self.requests: list[httpx.Request] = []
        self.registration = registration or {"client_id": "client-new"}
        self.token_status = token_status
        self.refresh_token = refresh_token
        self.access = access
        self.document_status = document_status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if url == REGISTRATION_ENDPOINT:
            return httpx.Response(201, json=self.registration)
        if url == TOKEN_ENDPOINT:
            if self.token_status != 200:
                return httpx.Response(
                    self.token_status,
                    json={"error": "invalid_grant", "error_description": "private diagnostic"},
                )
            grant: dict[str, object] = {
                "access_token": self.access,
                "token_type": "Bearer",
                "expires_in": 86_400,
            }
            if self.refresh_token is not None:
                grant["refresh_token"] = self.refresh_token
            return httpx.Response(200, json=grant)
        if url == DOCUMENT_URL:
            return httpx.Response(self.document_status, json={"paths": {}})
        return httpx.Response(404)

    @property
    def urls(self) -> list[str]:
        return [str(request.url) for request in self.requests]

    def form(self, index: int) -> dict[str, str]:
        return dict(parse_qsl(self.requests[index].content.decode("ascii")))


def _http(service: Service) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(service))


def _grant_file(directory: Path, state: object = ENDED, mode: int = 0o600) -> Path:
    path = directory / "svp.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    os.chmod(path, mode)
    return path


def _start(service: Service, path: Path, **changes: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "redirect_uri": CALLBACK,
        "client_id": None,
        "state": "state-1",
        "challenge": "challenge-1",
    }
    arguments.update(changes)
    return renewal.start(_http(service), path, **arguments)


def _complete(service: Service, path: Path, **changes: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "redirect_uri": CALLBACK,
        "client_id": "client-new",
        "code": "code-1",
        "verifier": "verifier-1",
        "attempt": "attempt-1",
        "not_before": None,
    }
    arguments.update(changes)
    arguments.setdefault("clock", lambda: NOW)
    return renewal.complete(_http(service), path, **arguments)


def test_starting_registers_a_public_client_for_the_platform_callback(tmp_path: Path) -> None:
    service = Service()

    started = _start(service, _grant_file(tmp_path))

    assert service.urls == [REGISTRATION_ENDPOINT]
    registration = json.loads(service.requests[0].content)
    assert registration["redirect_uris"] == [CALLBACK]
    assert registration["token_endpoint_auth_method"] == "none"
    assert started["client_id"] == "client-new"
    url = urlsplit(started["authorization_url"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == AUTHORIZATION_ENDPOINT
    query = {key: values[0] for key, values in parse_qs(url.query).items()}
    assert query["client_id"] == "client-new"
    assert query["redirect_uri"] == CALLBACK
    assert query["state"] == "state-1"
    assert query["code_challenge"] == "challenge-1"
    assert query["code_challenge_method"] == "S256"
    assert query["resource"] == RESOURCE
    assert started["authorization_server"] == {
        "resource": RESOURCE,
        "issuer": RESOURCE,
        "authorization_endpoint": AUTHORIZATION_ENDPOINT,
        "token_endpoint": TOKEN_ENDPOINT,
        "registration_endpoint": REGISTRATION_ENDPOINT,
        "sign_in_lifetime_seconds": GRANT_LIFETIME_SECONDS,
    }
    assert GRANT_LIFETIME_SECONDS == 30 * 86_400


def test_a_client_already_registered_for_the_callback_is_reused(tmp_path: Path) -> None:
    service = Service()

    started = _start(service, _grant_file(tmp_path), client_id="client-kept")

    assert service.urls == []
    assert started["client_id"] == "client-kept"
    assert "client_id=client-kept" in started["authorization_url"]


@pytest.mark.parametrize(
    "changes",
    [
        {"redirect_uri": "http://api.example.test/v1/mcp-oauth/callback"},
        {"redirect_uri": "https://owner@api.example.test/callback"},
        {"redirect_uri": "https://api.example.test/callback#fragment"},
        {"redirect_uri": "/v1/mcp-oauth/callback"},
        {"state": ""},
        {"state": "two words"},
        {"challenge": "x" * 129},
        {"client_id": ""},
    ],
    ids=[
        "plain-http",
        "user-information",
        "fragment",
        "relative",
        "no-state",
        "spaced-state",
        "long-challenge",
        "empty-client",
    ],
)
def test_a_malformed_start_is_refused_before_any_request(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    service = Service()

    with pytest.raises(SvpError, match=r"^svp\.arguments_invalid$"):
        _start(service, _grant_file(tmp_path), **changes)

    assert service.urls == []


def test_a_loopback_callback_is_allowed_for_development(tmp_path: Path) -> None:
    started = _start(
        Service(), _grant_file(tmp_path), redirect_uri="http://127.0.0.1:8000/v1/mcp-oauth/callback"
    )

    assert "redirect_uri=http%3A%2F%2F127.0.0.1%3A8000" in started["authorization_url"]


def test_only_an_existing_grant_is_renewed(tmp_path: Path) -> None:
    service = Service()
    missing = tmp_path / "svp.json"

    with pytest.raises(SvpError, match=r"^svp\.credential_invalid$"):
        _start(service, missing)
    with pytest.raises(SvpError, match=r"^svp\.credential_invalid$"):
        _complete(service, missing)

    assert service.urls == []
    assert not missing.exists()


def test_a_registration_that_issues_a_secret_is_refused(tmp_path: Path) -> None:
    service = Service(
        registration={"client_id": "client-new", "client_secret": "-".join(("issued", "value"))}
    )

    with pytest.raises(SvpError, match=r"^svp\.response_invalid$"):
        _start(service, _grant_file(tmp_path))


def test_completing_exchanges_the_code_and_replaces_the_grant(tmp_path: Path) -> None:
    service = Service()
    path = _grant_file(tmp_path)

    completed = _complete(service, path)

    assert service.urls == [TOKEN_ENDPOINT, DOCUMENT_URL]
    assert service.form(0) == {
        "grant_type": "authorization_code",
        "code": "code-1",
        "code_verifier": "verifier-1",
        "redirect_uri": CALLBACK,
        "client_id": "client-new",
        "resource": RESOURCE,
    }
    assert service.requests[1].headers["authorization"] == "Bearer access-new"
    assert read_state(path) == {
        "version": 1,
        "client_id": "client-new",
        "refresh_token": "refresh-new",
        "access_token": "access-new",
        "expires_at": NOW + 86_400,
    }
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert sorted(entry.name for entry in tmp_path.iterdir()) == [
        "svp.json",
        "svp.json.lock",
        "svp.json.renewal",
    ]
    assert stat.S_IMODE((tmp_path / "svp.json.renewal").stat().st_mode) == 0o600
    assert completed == {"attempt": "attempt-1", "renewed_at": NOW}
    # The receipt lets the platform learn of a renewal whose answer it never read.
    assert renewal.status(path) == {**NO_RENEWAL, "attempt": "attempt-1", "renewed_at": NOW}


@pytest.mark.parametrize(
    ("service", "code"),
    [
        (Service(token_status=400), "svp.credential_rejected"),
        (Service(token_status=503), "svp.provider_unavailable"),
        (Service(refresh_token=None), "svp.response_invalid"),
        (Service(document_status=401), "svp.credential_rejected"),
        (Service(document_status=503), "svp.provider_unavailable"),
        # Neither answer shows that the new grant can read anything.
        (Service(document_status=429), "svp.rate_limited"),
        (Service(document_status=404), "svp.provider_rejected"),
    ],
    ids=[
        "code-refused",
        "token-outage",
        "no-refresh-token",
        "api-refuses",
        "api-outage",
        "api-rate-limited",
        "document-missing",
    ],
)
def test_a_failed_renewal_leaves_the_grant_untouched(
    tmp_path: Path, service: Service, code: str
) -> None:
    path = _grant_file(tmp_path)

    with pytest.raises(SvpError) as raised:
        _complete(service, path)

    assert raised.value.code == code
    assert read_state(path) == ENDED
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["svp.json", "svp.json.lock"]
    assert renewal.status(path) == NO_RENEWAL


@pytest.mark.parametrize(
    "changes",
    [
        {"code": ""},
        {"code": "x" * 4097},
        {"verifier": "two words"},
        {"client_id": None},
        {"attempt": ""},
        {"attempt": "x" * 129},
        {"not_before": "yesterday"},
        {"not_before": True},
        {"not_before": -1},
        {"not_before": float("inf")},
    ],
    ids=[
        "no-code",
        "long-code",
        "spaced-verifier",
        "no-client",
        "no-attempt",
        "long-attempt",
        "floor-not-a-number",
        "floor-a-boolean",
        "floor-negative",
        "floor-not-finite",
    ],
)
def test_a_malformed_completion_is_refused_before_any_request(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    service = Service()
    path = _grant_file(tmp_path)

    with pytest.raises(SvpError, match=r"^svp\.arguments_invalid$"):
        _complete(service, path, **changes)

    assert service.urls == []
    assert read_state(path) == ENDED


def test_a_running_server_adopts_the_renewed_grant(tmp_path: Path) -> None:
    path = _grant_file(tmp_path)
    refused = Service(token_status=400)
    store = CredentialStore(path, http=_http(refused), clock=lambda: NOW)
    with pytest.raises(SvpError, match=r"^svp\.sign_in_ended$"):
        store.access_token()

    _complete(Service(), path)

    assert store.access_token() == "access-new"
    assert refused.urls == [TOKEN_ENDPOINT]


def test_a_server_holding_a_live_token_stops_using_the_replaced_grant(tmp_path: Path) -> None:
    """A renewal made before the old sign-in ends: its token is still good, and is dropped."""
    live = {**ENDED, "access_token": "access-old", "expires_at": NOW + 3600}
    path = _grant_file(tmp_path, live)
    silent = Service()
    store = CredentialStore(path, http=_http(silent), clock=lambda: NOW)
    assert store.access_token() == "access-old"

    _complete(Service(), path)

    assert store.access_token() == "access-new"
    assert silent.urls == []


def test_only_the_latest_renewal_is_remembered(tmp_path: Path) -> None:
    path = _grant_file(tmp_path)
    assert renewal.status(path) == NO_RENEWAL

    _complete(Service(), path, attempt="attempt-1")
    _complete(Service(refresh_token=NEWER, access="access-newer"), path, attempt="attempt-2")

    # Made in the same instant, the second is still dated after the first.
    assert renewal.status(path) == {
        **NO_RENEWAL,
        "attempt": "attempt-2",
        "renewed_at": NOW + 0.001,
    }


@pytest.mark.parametrize(
    "receipt",
    [
        "not json",
        "[]",
        '{"attempt": "a"}',
        '{"renewals": []}',
        '{"renewals": [{"attempt": 7, "renewed_at": 1, "grants": []}]}',
        '{"renewals": [{"attempt": "a", "renewed_at": 1, "grants": ["not-a-digest"]}]}',
        '{"renewals": [{"attempt": "a", "renewed_at": 1, "grants": "' + "0" * 64 + '"}]}',
        '{"renewals": [' + ", ".join([_ENTRY] * 3) + "]}",
        "x" * 5000,
    ],
    ids=[
        "not-json",
        "not-an-object",
        "incomplete",
        "no-renewals",
        "wrong-types",
        "bad-digest",
        "digests-not-a-list",
        "too-many",
        "oversized",
    ],
)
def test_a_receipt_that_cannot_be_trusted_reports_no_renewal(tmp_path: Path, receipt: str) -> None:
    path = _grant_file(tmp_path)
    marker = tmp_path / "svp.json.renewal"
    marker.write_text(receipt, encoding="utf-8")
    os.chmod(marker, 0o600)

    assert renewal.status(path) == NO_RENEWAL


def test_a_receipt_others_can_read_or_a_link_reports_no_renewal(tmp_path: Path) -> None:
    path = _grant_file(tmp_path)
    _complete(Service(), path)
    marker = tmp_path / "svp.json.renewal"
    assert renewal.status(path)["attempt"] == "attempt-1"

    os.chmod(marker, 0o644)
    assert renewal.status(path) == NO_RENEWAL

    target = tmp_path / "elsewhere"
    marker.rename(target)
    os.chmod(target, 0o600)
    marker.symlink_to(target)
    assert renewal.status(path) == NO_RENEWAL


def test_the_receipt_follows_the_grant_through_each_rotation(tmp_path: Path) -> None:
    path = _grant_file(tmp_path)
    _complete(Service(), path)
    clock = [NOW + 86_400]
    rotating = Service()
    store = CredentialStore(path, http=_http(rotating), clock=lambda: clock[0])

    # The renewed grant's token has expired: the store rotates it, twice.
    rotating.refresh_token = SECOND
    assert store.access_token() == "access-new"
    assert read_state(path)["refresh_token"] == SECOND
    clock[0] += 86_400
    rotating.refresh_token = THIRD
    store.access_token()
    assert read_state(path)["refresh_token"] == THIRD

    assert renewal.status(path) == {**NO_RENEWAL, "attempt": "attempt-1", "renewed_at": NOW}


def _stop_before_the_grant_is_renamed(monkeypatch: pytest.MonkeyPatch, path: Path) -> Any:
    replace = os.replace

    def stopped(source: Any, target: Any) -> None:
        if Path(target) == path:
            raise OSError("stopped before the grant was renamed into place")
        replace(source, target)

    monkeypatch.setattr(os, "replace", stopped)
    return replace


def test_a_renewal_stopped_before_its_grant_is_in_place_is_not_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The receipt is written first and names its grant, so it cannot describe another."""
    path = _grant_file(tmp_path)
    replace = _stop_before_the_grant_is_renamed(monkeypatch, path)
    with pytest.raises(SvpError, match=r"^svp\.credential_invalid$"):
        _complete(Service(), path, attempt="attempt-1")
    monkeypatch.setattr(os, "replace", replace)

    assert read_state(path) == ENDED
    assert renewal.status(path) == NO_RENEWAL


def test_a_stopped_renewal_does_not_erase_the_one_still_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first renewal's grant stays installed, so its receipt must stay readable."""
    path = _grant_file(tmp_path)
    _complete(Service(), path, attempt="attempt-1")
    replace = _stop_before_the_grant_is_renamed(monkeypatch, path)
    with pytest.raises(SvpError, match=r"^svp\.credential_invalid$"):
        _complete(Service(refresh_token=NEWER), path, attempt="attempt-2")
    monkeypatch.setattr(os, "replace", replace)

    assert read_state(path)["refresh_token"] == "refresh-new"
    assert renewal.status(path) == {**NO_RENEWAL, "attempt": "attempt-1", "renewed_at": NOW}

    # The grant in place still rotates with its receipt, and a later renewal replaces both.
    store = CredentialStore(
        path, http=_http(Service(refresh_token=SECOND)), clock=lambda: NOW + 86_400
    )
    store.access_token()
    assert read_state(path)["refresh_token"] == SECOND
    assert renewal.status(path)["attempt"] == "attempt-1"
    _complete(Service(refresh_token=THIRD), path, attempt="attempt-3")
    assert renewal.status(path)["attempt"] == "attempt-3"
    assert len(json.loads((tmp_path / "svp.json.renewal").read_text())["renewals"]) <= 2


def test_a_reissued_refresh_token_does_not_make_a_stopped_renewal_look_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A service that hands back the refresh token already on file still issues a new grant."""
    path = _grant_file(tmp_path)
    _complete(Service(), path, attempt="attempt-1")
    replace = _stop_before_the_grant_is_renamed(monkeypatch, path)
    with pytest.raises(SvpError, match=r"^svp\.credential_invalid$"):
        _complete(
            Service(access="access-newer"),
            path,
            attempt="attempt-2",
            clock=lambda: NOW + 3600,
        )
    monkeypatch.setattr(os, "replace", replace)

    # The grant in place is the first renewal's, and so is the time reported.
    assert read_state(path)["access_token"] == "access-new"
    assert renewal.status(path) == {**NO_RENEWAL, "attempt": "attempt-1", "renewed_at": NOW}


def test_a_renewal_that_returns_the_grant_already_in_place_is_refused(tmp_path: Path) -> None:
    """Nothing was renewed, so nothing may record a later sign-in time for it."""
    path = _grant_file(tmp_path)
    _complete(Service(), path, attempt="attempt-1")
    before = (tmp_path / "svp.json.renewal").read_bytes()

    with pytest.raises(SvpError, match=r"^svp\.response_invalid$"):
        _complete(Service(), path, attempt="attempt-2", clock=lambda: NOW + 3600)

    assert (tmp_path / "svp.json.renewal").read_bytes() == before
    assert renewal.status(path) == {**NO_RENEWAL, "attempt": "attempt-1", "renewed_at": NOW}
    assert sorted(entry.name for entry in tmp_path.iterdir()) == [
        "svp.json",
        "svp.json.lock",
        "svp.json.renewal",
    ]


def test_a_later_renewal_is_never_dated_before_the_one_it_replaces(tmp_path: Path) -> None:
    """The host clock is set back between two renewals; the lock still orders them."""
    path = _grant_file(tmp_path)
    _complete(Service(), path, attempt="attempt-1", clock=lambda: NOW)

    second = _complete(
        Service(refresh_token=NEWER, access="access-newer"),
        path,
        attempt="attempt-2",
        clock=lambda: NOW - 3600,
    )

    assert second["attempt"] == "attempt-2"
    assert isinstance(second["renewed_at"], float) and second["renewed_at"] > NOW
    assert second["renewed_at"] - NOW < 1
    assert renewal.status(path) == {**NO_RENEWAL, **second}
    # The grant's own expiry still follows the clock it was issued under.
    assert read_state(path)["expires_at"] == NOW - 3600 + 86_400


def test_a_renewal_is_dated_after_the_sign_in_the_caller_last_recorded(tmp_path: Path) -> None:
    """The grant in place came from the ceremony, so no receipt gives the order; the caller does."""
    path = _grant_file(tmp_path)

    renewed = _complete(Service(), path, clock=lambda: NOW - 3600, not_before=NOW)

    assert isinstance(renewed["renewed_at"], float) and renewed["renewed_at"] > NOW
    assert renewed["renewed_at"] - NOW < 1
    assert renewal.status(path) == {**NO_RENEWAL, **renewed}

    # A floor in the past changes nothing: the clock is already later.
    later = _complete(
        Service(refresh_token=NEWER, access="access-newer"),
        path,
        attempt="attempt-2",
        clock=lambda: NOW + 60,
        not_before=NOW - 86_400,
    )
    assert later["renewed_at"] == NOW + 60


def test_a_renewal_that_cannot_write_its_receipt_installs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the receipt nothing could later say which renewal the grant in place is."""
    path = _grant_file(tmp_path)
    replace = os.replace

    def no_receipt(source: Any, target: Any) -> None:
        if Path(target).name.endswith(".renewal"):
            raise OSError("no space left for the receipt")
        replace(source, target)

    monkeypatch.setattr(os, "replace", no_receipt)
    with pytest.raises(SvpError, match=r"^svp\.credential_invalid$"):
        _complete(Service(), path)
    monkeypatch.setattr(os, "replace", replace)

    assert read_state(path) == ENDED
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["svp.json", "svp.json.lock"]


def test_a_renewal_is_dated_after_every_renewal_the_receipt_remembers(tmp_path: Path) -> None:
    """A rotation that lost the receipt's thread must not lose the order with it."""
    path = _grant_file(tmp_path)
    _complete(Service(), path, attempt="attempt-1", clock=lambda: NOW)
    # The first renewal's grant rotates and its receipt is not brought along.
    _grant_file(tmp_path, {**read_state(path), "refresh_token": SECOND, "access_token": "a-2"})
    assert renewal.status(path) == NO_RENEWAL

    second = _complete(
        Service(refresh_token=NEWER, access="access-newer"),
        path,
        attempt="attempt-2",
        clock=lambda: NOW - 3600,
    )

    assert isinstance(second["renewed_at"], float) and second["renewed_at"] > NOW
    assert renewal.status(path) == {**NO_RENEWAL, **second}


def test_a_rotation_stopped_before_its_grant_is_in_place_keeps_the_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _grant_file(tmp_path)
    _complete(Service(), path)
    rotating = Service(refresh_token=SECOND)
    store = CredentialStore(path, http=_http(rotating), clock=lambda: NOW + 86_400)
    replace = _stop_before_the_grant_is_renamed(monkeypatch, path)
    with pytest.raises(SvpError, match=r"^svp\.credential_invalid$"):
        store.access_token()
    monkeypatch.setattr(os, "replace", replace)

    # The grant in place is still the renewed one, and the receipt still says so.
    assert read_state(path)["refresh_token"] == "refresh-new"
    assert renewal.status(path)["attempt"] == "attempt-1"


def test_a_grant_installed_some_other_way_has_no_renewal(tmp_path: Path) -> None:
    path = _grant_file(tmp_path)
    _complete(Service(), path)

    # The ceremony's file, moved over the renewed one.
    _grant_file(tmp_path, {**ENDED, "refresh_token": "refresh-ceremony"})

    assert renewal.status(path) == NO_RENEWAL


def test_status_needs_a_grant(tmp_path: Path) -> None:
    with pytest.raises(SvpError, match=r"^svp\.credential_invalid$"):
        renewal.status(tmp_path / "missing.json")


def test_the_entry_point_reads_standard_input_and_prints_one_json_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    service = Service()
    path = _grant_file(tmp_path)
    monkeypatch.setattr(svp_main, "_http_client", lambda: _http(service))
    monkeypatch.setenv(CREDENTIAL_VARIABLE, str(path))
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps(
                {
                    "redirect_uri": CALLBACK,
                    "client_id": "client-new",
                    "code": "code-1",
                    "verifier": "verifier-1",
                    "attempt": "attempt-1",
                    "not_before": None,
                }
            )
        ),
    )

    svp_main.main(["renew", "complete"])

    renewed = json.loads(capsys.readouterr().out)
    assert renewed["attempt"] == "attempt-1" and isinstance(renewed["renewed_at"], float)
    assert read_state(path)["refresh_token"] == "refresh-new"
    assert CREDENTIAL_VARIABLE not in os.environ

    monkeypatch.setenv(CREDENTIAL_VARIABLE, str(path))
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    svp_main.main(["renew", "status"])

    assert json.loads(capsys.readouterr().out) == {
        **renewed,
        "sign_in_lifetime_seconds": GRANT_LIFETIME_SECONDS,
    }


@pytest.mark.parametrize(
    ("document", "code"),
    [
        ("not json", "svp.arguments_invalid"),
        (json.dumps([]), "svp.arguments_invalid"),
        (json.dumps({"redirect_uri": CALLBACK}), "svp.arguments_invalid"),
        (
            json.dumps(
                {"redirect_uri": CALLBACK, "client_id": None, "state": "s", "challenge": "c"}
            ),
            "svp.credential_invalid",
        ),
    ],
    ids=["not-json", "not-an-object", "missing-keys", "no-grant-file"],
)
def test_the_entry_point_fails_with_only_a_stable_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    document: str,
    code: str,
) -> None:
    service = Service()
    monkeypatch.setattr(svp_main, "_http_client", lambda: _http(service))
    monkeypatch.setenv(CREDENTIAL_VARIABLE, str(tmp_path / "missing.json"))
    monkeypatch.setattr("sys.stdin", io.StringIO(document))

    with pytest.raises(SystemExit) as stopped:
        svp_main.main(["renew", "start"])

    assert stopped.value.code == code
    assert capsys.readouterr().out == ""
    assert service.urls == []
