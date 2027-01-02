"""Operator-owned account labels must identify the observed account control."""

import asyncio
import logging
import secrets
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

from agent_core.browser_control_plane.configuration import load_profile_service_settings
from agent_core.browser_control_plane.models import ProfileStoreIntegrityError
from agent_core.browser_control_plane.sessions import ACCOUNT_SETTLE_SECONDS, DeviceSessionRejected
from agent_core.browser_control_plane.verification import BrowserVerificationCatalog
from agent_core.domain.browser import (
    BrowserAuthenticationStatus,
    BrowserElement,
    BrowserElementFacts,
    BrowserFieldKind,
    BrowserLabelSource,
    BrowserObservation,
    BrowserObservationFacts,
    BrowserPageEvidence,
    BrowserProviderError,
    BrowserVerificationStage,
)
from tests.contract.support import NOW, principal
from tests.contract.test_hosted_profile_session_service_contract import (
    PROFILE_ID,
    PROVIDER_REF,
    RUN_ID,
    FakeSessionRuntime,
    HandoffScenario,
    begin_device,
    device_handoff,
    provision,
    record_writes,
    services,
)
from tests.contract.test_profile_service_configuration_contract import (
    environment,
    private_file,
)


def catalog() -> BrowserVerificationCatalog:
    return BrowserVerificationCatalog.model_validate(
        {
            "sites": [
                {
                    "id": "fixture-account-menu",
                    "version": 1,
                    "profile_id": str(PROFILE_ID),
                    "origin": "https://example.org",
                    "protected_path": "/home",
                    "ready": {"kind": "text", "text": "Your Home Timeline"},
                    "account": {
                        "kind": "control",
                        "role": "button",
                        "name": "Account menu",
                        "text": "Fixture Owner @fixture_owner",
                    },
                }
            ]
        }
    )


def observed() -> BrowserObservation:
    return BrowserObservation(
        url="https://example.org/home",
        revision="fresh",
        text="Your Home Timeline\nFixture Owner @fixture_owner",
        elements=(BrowserElement(ref="menu", role="button", name="Account menu"),),
    )


def private_facts() -> BrowserObservationFacts:
    return BrowserObservationFacts(
        revision="fresh",
        elements={
            "menu": BrowserElementFacts(
                field_kind=BrowserFieldKind.NONE,
                labels={BrowserLabelSource.VISIBLE_TEXT: "Fixture Owner\n@fixture_owner"},
            )
        },
    )


def test_exact_account_menu_uses_private_visible_label() -> None:
    definition = catalog().sites[0]
    assert definition.confirms(observed(), private_facts())
    assert "fixture_owner" not in repr(definition)


@pytest.mark.parametrize(
    "change",
    [
        {"role": "textbox"},
        {"text": " "},
        {"name": " "},
        {"text": "a" * 257},
        {"script": "return true"},
        {"selector": "#account"},
    ],
)
def test_control_definition_is_bounded_and_declarative(change: dict[str, str]) -> None:
    data = catalog().model_dump(mode="json")
    data["sites"][0]["account"].update(change)
    with pytest.raises(ValidationError):
        BrowserVerificationCatalog.model_validate(data)


@pytest.mark.parametrize(
    "change",
    [
        {"id": "Fixture Menu"},
        {"version": 0},
        {"profile_id": "not-a-profile"},
        {"origin": "http://example.org"},
        {"origin": "https://example.org/app"},
        {"origin": "https://example.org?next=/home"},
        {"protected_path": "home"},
        {"protected_path": "/home?next=/elsewhere"},
        {"protected_path": "/home/../settings"},
        {"protected_path": "/home timeline"},
        {"selector": "#timeline"},
    ],
)
def test_site_definition_is_an_exact_origin_and_a_plain_path(change: dict[str, object]) -> None:
    data = catalog().model_dump(mode="json")
    data["sites"][0].update(change)
    with pytest.raises(ValidationError):
        BrowserVerificationCatalog.model_validate(data)


def test_a_profile_has_one_definition_and_the_catalog_holds_at_most_32() -> None:
    first = catalog().model_dump(mode="json")["sites"][0]
    sites = [
        {**first, "id": f"site-{index}", "profile_id": str(UUID(int=index + 1))}
        for index in range(33)
    ]

    assert len(BrowserVerificationCatalog.model_validate({"sites": sites[:32]}).sites) == 32
    with pytest.raises(ValidationError):
        BrowserVerificationCatalog.model_validate({"sites": sites})
    with pytest.raises(ValidationError, match="one verification definition"):
        BrowserVerificationCatalog.model_validate(
            {"sites": [first, {**first, "id": "second-definition"}]}
        )


def test_profile_service_loads_control_catalog_only_from_private_file(tmp_path: Path) -> None:
    values = environment(tmp_path)
    path = tmp_path / "verification.json"
    private_file(path, catalog().model_dump_json())
    values["BROWSER_PROFILE_VERIFICATION_FILE"] = str(path)
    assert load_profile_service_settings(values).verification == catalog()
    path.chmod(0o644)
    with pytest.raises(ProfileStoreIntegrityError):
        load_profile_service_settings(values)


def test_label_equal_to_accessible_name_uses_runtime_omission_contract() -> None:
    data = catalog().model_dump(mode="json")
    data["sites"][0]["account"]["name"] = "Fixture Owner @fixture_owner"
    definition = BrowserVerificationCatalog.model_validate(data).sites[0]
    observation = observed().model_copy(
        update={
            "elements": (
                BrowserElement(ref="menu", role="button", name="Fixture Owner @fixture_owner"),
            )
        }
    )
    facts = private_facts().model_copy(
        update={
            "elements": {
                "menu": BrowserElementFacts(field_kind=BrowserFieldKind.NONE),
            }
        }
    )
    assert definition.confirms(observation, facts)


@pytest.mark.parametrize(
    "case",
    [
        "missing_facts",
        "missing_control_facts",
        "stale",
        "truncated",
        "editable",
        "wrong_account",
        "duplicate",
        "wrong_role",
        "wrong_name",
        "missing_control",
        "wrong_page",
        "not_ready",
        "interrupted",
        "missing_label",
    ],
)
def test_incomplete_or_unrelated_account_evidence_cannot_verify(case: str) -> None:
    observation = observed()
    complete = private_facts()
    facts: BrowserObservationFacts | None = complete
    element = complete.elements["menu"]
    if case == "missing_facts":
        facts = None
    elif case == "missing_control_facts":
        facts = complete.model_copy(update={"elements": {}})
    elif case == "stale":
        facts = complete.model_copy(update={"revision": "old"})
    elif case in {"truncated", "editable", "wrong_account", "missing_label"}:
        changes_by_case: dict[str, dict[str, object]] = {
            "truncated": {"labels_truncated": True},
            "editable": {"field_kind": BrowserFieldKind.EDITABLE},
            "wrong_account": {"labels": {BrowserLabelSource.VISIBLE_TEXT: "Other @other"}},
            "missing_label": {"labels": {}},
        }
        facts = complete.model_copy(
            update={
                "elements": {"menu": element.model_copy(update=changes_by_case[case])},
            }
        )
    elif case == "duplicate":
        observation = observation.model_copy(
            update={
                "elements": (
                    *observation.elements,
                    observation.elements[0].model_copy(update={"ref": "other"}),
                )
            }
        )
    elif case in {"wrong_role", "wrong_name"}:
        change = {"role": "textbox"} if case == "wrong_role" else {"name": "Post"}
        observation = observation.model_copy(
            update={"elements": (observation.elements[0].model_copy(update=change),)}
        )
    elif case == "missing_control":
        observation = observation.model_copy(update={"elements": ()})
    elif case == "wrong_page":
        observation = observation.model_copy(update={"url": "https://example.org/public"})
    elif case == "not_ready":
        observation = observation.model_copy(update={"text": "Loading"})
    else:
        observation = observation.model_copy(update={"interruption": "needs_user"})
    assert not catalog().sites[0].confirms(observation, facts)


@pytest.mark.parametrize("mode", ["device", "remote", "lease"])
@pytest.mark.parametrize("case", ["valid", "wrong_account", "missing_facts"])
async def test_service_checks_control_evidence_on_every_entry_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    case: str,
) -> None:
    active_case = "valid" if mode == "lease" else case

    def facts(self: FakeSessionRuntime, revision: str) -> BrowserObservationFacts | None:
        del self
        if active_case == "missing_facts":
            return None
        value = private_facts().model_copy(update={"revision": revision})
        if active_case == "wrong_account":
            return value.model_copy(
                update={
                    "elements": {
                        "menu": BrowserElementFacts(
                            field_kind=BrowserFieldKind.NONE,
                            labels={BrowserLabelSource.VISIBLE_TEXT: "Other @other"},
                        )
                    }
                }
            )
        return value

    monkeypatch.setattr(FakeSessionRuntime, "facts", facts)
    lifecycle, sessions, runtimes, _times = services(
        tmp_path,
        scenario=HandoffScenario(with_observation=observed()),
        verification=catalog(),
    )
    await provision(lifecycle)
    if mode == "lease":
        ceremony_id, capability = await begin_device(sessions)
        await sessions.accept_device_session(ceremony_id, capability, device_handoff())
        active_case = case
    writes = record_writes(sessions)
    valid = case == "valid"
    if mode == "lease":

        async def acquire() -> None:
            lease = await sessions.acquire(
                PROFILE_ID,
                principal(),
                PROVIDER_REF,
                run_id=RUN_ID,
                attempt_number=1,
                deadline_at=NOW + timedelta(minutes=1),
                acquisition_id=secrets.token_urlsafe(32),
            )
            # A lease some operation used is resealed on close (ADR-0387).
            await sessions.observe(lease.lease_ref)
            await sessions.close(lease.lease_ref)

        if valid:
            await acquire()
        else:
            with pytest.raises(BrowserProviderError, match="authentication_required"):
                await acquire()
        assert all(runtime.closed for runtime in runtimes)
        # Closing a valid lease reseals its session; a rejected lease writes nothing.
        assert len(writes) == int(valid)
        assert all(not runtime.actions for runtime in runtimes)
        return
    if mode == "device":
        ceremony_id, capability = await begin_device(sessions)
        if valid:
            await sessions.accept_device_session(ceremony_id, capability, device_handoff())
        else:
            with pytest.raises(DeviceSessionRejected):
                await sessions.accept_device_session(ceremony_id, capability, device_handoff())
    else:
        ceremony = await sessions.begin_authentication(
            PROFILE_ID,
            principal(),
            PROVIDER_REF,
            login_url="https://example.org/login",
        )
        ceremony_id = ceremony.id
        await sessions.refresh_authentication(ceremony_id, principal())
    status = await sessions.authentication_status(ceremony_id, principal())
    assert (status.status is BrowserAuthenticationStatus.READY) is valid
    assert len(writes) == int(valid)


async def test_a_lease_check_that_does_not_finish_says_where_it_stopped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """ADR-0387: a slow acquisition names its stage, as a device verification does."""

    monkeypatch.setattr(
        FakeSessionRuntime,
        "facts",
        lambda self, revision: private_facts().model_copy(update={"revision": revision}),
    )
    scenario = HandoffScenario(with_observation=observed())
    lifecycle, sessions, runtimes, _times = services(
        tmp_path, scenario=scenario, verification=catalog()
    )
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)
    await sessions.accept_device_session(ceremony_id, capability, device_handoff())
    # The saved session's page loads, then never goes quiet.
    scenario.stages = (
        BrowserVerificationStage.NAVIGATE,
        BrowserVerificationStage.IDLE,
        BrowserVerificationStage.INSPECT,
        BrowserVerificationStage.SETTLE,
    )
    scenario.with_session = "hang"
    scenario.gate = asyncio.Event()
    scenario.started = asyncio.Event()
    caplog.set_level(logging.WARNING, logger="agent_core.browser_control_plane.sessions")

    acquiring = asyncio.create_task(
        sessions.acquire(
            PROFILE_ID,
            principal(),
            PROVIDER_REF,
            run_id=RUN_ID,
            attempt_number=1,
            deadline_at=NOW + timedelta(minutes=1),
            acquisition_id=secrets.token_urlsafe(32),
        )
    )
    await scenario.started.wait()
    scenario.gate.set()
    await asyncio.sleep(0)
    acquiring.cancel()
    with pytest.raises(asyncio.CancelledError):
        await acquiring

    stopped = [
        record.args
        for record in caplog.records
        if record.msg == "lease verification did not finish (%s) after %.1f s"
    ]
    assert len(stopped) == 1
    assert isinstance(stopped[0], tuple) and stopped[0][0] == "settle"
    assert all(runtime.closed for runtime in runtimes)


async def acquire_from_a_busy_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    readings: list[BrowserObservation],
    later: BrowserPageEvidence | None = None,
) -> tuple[list[FakeSessionRuntime], list[int]]:
    """Seal a session, then lease it while its page's requests never finish (ADR-0388)."""

    monkeypatch.setattr(
        FakeSessionRuntime,
        "facts",
        lambda self, revision: private_facts().model_copy(update={"revision": revision}),
    )
    scenario = HandoffScenario(with_observation=observed())
    lifecycle, sessions, runtimes, _times = services(
        tmp_path, scenario=scenario, verification=catalog(), verification_seconds=1.5
    )
    await provision(lifecycle)
    ceremony_id, capability = await begin_device(sessions)
    await sessions.accept_device_session(ceremony_id, capability, device_handoff())
    scenario.with_session = BrowserPageEvidence(
        on_allowed_origin=True, path="/home", challenge_visible=False, settled=False
    )
    scenario.with_session_later = later
    reads: list[int] = []

    async def observe(self: FakeSessionRuntime) -> BrowserObservation:
        del self
        reads.append(len(reads))
        return readings[min(len(reads), len(readings)) - 1]

    monkeypatch.setattr(FakeSessionRuntime, "observe", observe)
    try:
        await sessions.acquire(
            PROFILE_ID,
            principal(),
            PROVIDER_REF,
            run_id=RUN_ID,
            attempt_number=1,
            deadline_at=NOW + timedelta(minutes=1),
            acquisition_id=secrets.token_urlsafe(32),
        )
    finally:
        assert runtimes[2].settle_limits == [ACCOUNT_SETTLE_SECONDS]
    return runtimes, reads


async def test_a_lease_accepts_its_account_on_a_page_whose_requests_never_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0388: X keeps a request open, so the account it shows decides."""

    runtimes, reads = await acquire_from_a_busy_page(tmp_path, monkeypatch, readings=[observed()])

    assert len(reads) == 1
    assert not runtimes[-1].closed


async def test_a_busy_page_is_read_until_its_account_appears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0388: an account not drawn yet is no proof of a signed-out session."""

    loading = observed().model_copy(update={"text": "Loading", "elements": ()})
    runtimes, reads = await acquire_from_a_busy_page(
        tmp_path, monkeypatch, readings=[loading, observed()]
    )

    assert len(reads) == 2
    assert not runtimes[-1].closed


async def test_a_busy_page_that_never_shows_its_account_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """ADR-0388: without the account no lease opens, and the owner is not asked to sign in."""

    caplog.set_level(logging.WARNING, logger="agent_core.browser_control_plane.sessions")
    loading = observed().model_copy(update={"text": "Loading", "elements": ()})
    with pytest.raises((TimeoutError, BrowserProviderError)) as refused:
        await acquire_from_a_busy_page(tmp_path, monkeypatch, readings=[loading])

    assert "authentication_required" not in str(refused.value)
    stopped = [
        record.args
        for record in caplog.records
        if record.msg == "lease verification did not finish (%s) after %.1f s"
    ]
    assert len(stopped) == 1
    assert isinstance(stopped[0], tuple) and stopped[0][0] == "settle"


@pytest.mark.parametrize(
    "later",
    [
        BrowserPageEvidence(on_allowed_origin=True, path="/home", challenge_visible=True),
        BrowserPageEvidence(on_allowed_origin=True, path="/log-in", challenge_visible=False),
        BrowserPageEvidence(on_allowed_origin=False, path="/", challenge_visible=False),
        BrowserPageEvidence(
            on_allowed_origin=True,
            path="/home",
            challenge_visible=False,
            security_challenge_seen=True,
        ),
    ],
    ids=["challenge", "moved", "left", "security_challenge"],
)
async def test_a_busy_page_that_turns_signed_out_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, later: BrowserPageEvidence
) -> None:
    """ADR-0388: an account drawn before the page asks to sign in opens no lease."""

    with pytest.raises(BrowserProviderError, match="authentication_required"):
        await acquire_from_a_busy_page(tmp_path, monkeypatch, readings=[observed()], later=later)


@pytest.mark.parametrize("mode", ["lease", "device", "remote"])
@pytest.mark.parametrize("path", ["/home", "/other"])
async def test_a_busy_page_that_moves_after_its_account_shows_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, path: str
) -> None:
    """ADR-0388: another allowed origin is not the configured site, whatever its path."""

    origin = "https://accounts.example.org" if path == "/home" else "https://example.org"

    async def moved(self: FakeSessionRuntime) -> str:
        # The remote ceremony's own page never loads for verification.
        return origin + path if self.evidence_urls else "https://example.org/home"

    monkeypatch.setattr(FakeSessionRuntime, "page_url", moved)
    if mode == "lease":
        # The sign-in's page settles, so it is read once and never looked at again.
        with pytest.raises(BrowserProviderError, match="authentication_required"):
            await acquire_from_a_busy_page(tmp_path, monkeypatch, readings=[observed()])
        return
    status, writes, _, _ = await sign_in_on_a_busy_page(tmp_path, monkeypatch, mode)
    assert status is not BrowserAuthenticationStatus.READY
    assert writes == 0


async def sign_in_on_a_busy_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    *,
    signed_in_page: BrowserObservation | None = None,
    later: BrowserPageEvidence | None = None,
    control_shows_account: bool = False,
) -> tuple[BrowserAuthenticationStatus, int, list[FakeSessionRuntime], Exception | None]:
    """Sign in at a site whose signed-in page never goes quiet (ADR-0388)."""

    monkeypatch.setattr(
        FakeSessionRuntime,
        "facts",
        lambda self, revision: private_facts().model_copy(update={"revision": revision}),
    )
    scenario = HandoffScenario(
        with_session=BrowserPageEvidence(
            on_allowed_origin=True, path="/home", challenge_visible=False, settled=False
        ),
        with_observation=signed_in_page or observed(),
        with_session_later=later,
    )
    if control_shows_account:
        scenario.without_session = None
        scenario.without_observation = observed()
    scenario.stages = (BrowserVerificationStage.NAVIGATE, BrowserVerificationStage.SETTLE)
    lifecycle, sessions, runtimes, _times = services(
        tmp_path, scenario=scenario, verification=catalog(), verification_seconds=1.5
    )
    await provision(lifecycle)
    writes = record_writes(sessions)
    refused: Exception | None = None
    if mode == "device":
        ceremony_id, capability = await begin_device(sessions)
        try:
            await sessions.accept_device_session(ceremony_id, capability, device_handoff())
        except (DeviceSessionRejected, BrowserProviderError) as exc:
            refused = exc
    else:
        ceremony = await sessions.begin_authentication(
            PROFILE_ID, principal(), PROVIDER_REF, login_url="https://example.org/login"
        )
        ceremony_id = ceremony.id
        try:
            await sessions.refresh_authentication(ceremony_id, principal())
        except (TimeoutError, BrowserProviderError) as exc:
            refused = exc
    status = await sessions.authentication_status(ceremony_id, principal())
    return status.status, len(writes), runtimes, refused


@pytest.mark.parametrize("mode", ["device", "remote"])
async def test_a_sign_in_is_saved_on_the_account_a_busy_page_shows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """ADR-0388: only the signed-in copy may stop waiting for the network."""

    status, writes, runtimes, _ = await sign_in_on_a_busy_page(tmp_path, monkeypatch, mode)

    assert status is BrowserAuthenticationStatus.READY
    assert writes == 1
    limits = [limit for runtime in runtimes for limit in runtime.settle_limits]
    assert limits == [ACCOUNT_SETTLE_SECONDS, None]


@pytest.mark.parametrize("mode", ["device", "remote"])
@pytest.mark.parametrize("case", ["never_shown", "asks_to_sign_in", "public_page"])
async def test_a_busy_sign_in_without_proof_saves_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mode: str,
    case: str,
) -> None:
    """ADR-0388: no account, a sign-in form or a matching control all fail closed."""

    caplog.set_level(logging.WARNING, logger="agent_core.browser_control_plane.sessions")
    loading = observed().model_copy(update={"text": "Loading", "elements": ()})
    status, writes, runtimes, refused = await sign_in_on_a_busy_page(
        tmp_path,
        monkeypatch,
        mode,
        signed_in_page=loading if case == "never_shown" else None,
        later=(
            BrowserPageEvidence(on_allowed_origin=True, path="/home", challenge_visible=True)
            if case == "asks_to_sign_in"
            else None
        ),
        control_shows_account=case == "public_page",
    )

    assert status is not BrowserAuthenticationStatus.READY
    assert writes == 0
    assert any(runtime.evidence_urls for runtime in runtimes)
    if mode == "device" and case == "never_shown":
        assert isinstance(refused, BrowserProviderError)
        assert [
            record.args[0]
            for record in caplog.records
            if record.msg == "device verification did not finish (%s) after %.1f s"
            and isinstance(record.args, tuple)
        ] == ["with_session=settle"]
    elif mode == "device":
        assert isinstance(refused, DeviceSessionRejected)
        assert refused.code == "session_unconfirmed"


@pytest.mark.parametrize("mode", ["device", "remote"])
async def test_account_menu_on_public_page_cannot_confirm_sign_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    monkeypatch.setattr(FakeSessionRuntime, "facts", lambda self, revision: private_facts())
    lifecycle, sessions, _runtimes, _times = services(
        tmp_path,
        verification=catalog(),
        scenario=HandoffScenario(
            with_observation=observed(),
            without_observation=observed(),
            without_session=None,
        ),
    )
    await provision(lifecycle)
    writes = record_writes(sessions)
    if mode == "device":
        ceremony_id, capability = await begin_device(sessions)
        with pytest.raises(DeviceSessionRejected):
            await sessions.accept_device_session(ceremony_id, capability, device_handoff())
    else:
        ceremony = await sessions.begin_authentication(
            PROFILE_ID,
            principal(),
            PROVIDER_REF,
            login_url="https://example.org/login",
        )
        ceremony_id = ceremony.id
        await sessions.refresh_authentication(ceremony_id, principal())
    status = await sessions.authentication_status(ceremony_id, principal())
    assert status.status is not BrowserAuthenticationStatus.READY
    assert not writes
