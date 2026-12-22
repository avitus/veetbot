"""A portal's root signs out, while its verified dashboard accepts the saved session."""

import asyncio
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from agent_core.browser_control_plane.verification import BrowserVerificationCatalog
from tests.real_browser_support import local_https_site, require_real_browser
from tests.unit.test_device_handoff_real_chromium import (
    OWNER,
    PROFILE_ID,
    PROVIDER_REF,
    RUN_ID,
    MembersSite,
    hand_off,
    profile_service,
    signed_in_cookie,
)


class PatientPortal(MembersSite):
    def __init__(self) -> None:
        """Expose a protected dashboard and count visits to the logout-prone root."""

        super().__init__()
        self.root_visits = 0
        self.app.routes.append(Route("/MHO/Home", self.dashboard))
        self.app.routes.append(Route("/live", self.live))
        # Once set, the dashboard keeps one ordinary request open (ADR-0388).
        self.keeps_a_request_open = False
        self.live_requests = 0
        self.live_release = asyncio.Event()

    async def home(self, request: Request) -> Response:
        """Simulate a bare-origin route that clears the saved session cookie."""

        del request
        self.root_visits += 1
        response = RedirectResponse("/log-in?action=logout", status_code=302)
        response.delete_cookie("session", secure=True, httponly=True)
        return response

    async def dashboard(self, request: Request) -> Response:
        """Serve account evidence only when the synthetic session is authenticated."""

        if request.cookies.get("session") != self.token:
            return RedirectResponse("/log-in", status_code=302)
        return HTMLResponse(
            "<h1>Welcome, Fixture Patient!</h1><h2>Quick Actions</h2>"
            "<a href='/records'>View Test Results</a>"
            + ("<script>fetch('/live')</script>" if self.keeps_a_request_open else "")
        )

    async def live(self, request: Request) -> Response:
        """Hold an ordinary request open, as a feed that waits for news does."""

        del request
        self.live_requests += 1
        await self.live_release.wait()
        return Response("{}", media_type="application/json")


def portal_catalog(origin: str) -> BrowserVerificationCatalog:
    """Name the portal's protected page and the account it shows."""

    return BrowserVerificationCatalog.model_validate(
        {
            "sites": [
                {
                    "id": "fixture-patient",
                    "version": 1,
                    "profile_id": str(PROFILE_ID),
                    "origin": origin,
                    "protected_path": "/MHO/Home",
                    "ready": {"kind": "text", "text": "Quick Actions"},
                    "account": {
                        "kind": "region",
                        "region_kind": "heading",
                        "text": "Welcome, Fixture Patient!",
                    },
                }
            ]
        }
    )


async def test_verified_dashboard_avoids_logout_across_fresh_browsers(tmp_path: Path) -> None:
    """Reuse saved login state without visiting the destructive root route."""

    require_real_browser()
    portal = PatientPortal()
    async with local_https_site(portal.app) as site:
        catalog = portal_catalog(site.origin)
        async with profile_service(site, tmp_path / "profiles", verification=catalog) as service:
            response, _ = await hand_off(
                service, cookie=await signed_in_cookie(portal), confirmed_path="/MHO/Home"
            )
            assert response.status_code == 200, response.text
            for attempt in (1, 2):
                lease = await service.sessions.acquire(
                    PROFILE_ID,
                    OWNER,
                    PROVIDER_REF,
                    run_id=RUN_ID,
                    attempt_number=attempt,
                    deadline_at=datetime.now(UTC) + timedelta(minutes=2),
                    acquisition_id=secrets.token_urlsafe(32),
                )
                try:
                    page = await service.sessions.navigate(lease.lease_ref, site.origin)
                    assert page.url == site.url("/MHO/Home")
                    assert "Welcome, Fixture Patient!" in page.text
                    assert page.interruption is None
                    repeated = await service.sessions.navigate(lease.lease_ref, site.origin)
                    assert repeated.url == site.url("/MHO/Home")
                    assert repeated.interruption is None
                finally:
                    await service.sessions.close(lease.lease_ref)
            assert portal.root_visits == 0


async def test_a_dashboard_that_keeps_a_request_open_signs_in_and_leases(
    tmp_path: Path,
) -> None:
    """ADR-0388: the account on show decides both, though the page never goes quiet."""

    require_real_browser()
    portal = PatientPortal()
    async with (
        local_https_site(portal.app) as site,
        profile_service(
            site, tmp_path / "profiles", verification=portal_catalog(site.origin)
        ) as service,
    ):
        portal.keeps_a_request_open = True
        try:
            response, _ = await hand_off(
                service, cookie=await signed_in_cookie(portal), confirmed_path="/MHO/Home"
            )
            assert response.status_code == 200, response.text
            async with asyncio.timeout(25):
                lease = await service.sessions.acquire(
                    PROFILE_ID,
                    OWNER,
                    PROVIDER_REF,
                    run_id=RUN_ID,
                    attempt_number=1,
                    deadline_at=datetime.now(UTC) + timedelta(minutes=2),
                    acquisition_id=secrets.token_urlsafe(32),
                )
            assert portal.live_requests == 2
            page = await service.sessions.navigate(lease.lease_ref, site.origin)
            assert "Welcome, Fixture Patient!" in page.text
            await service.sessions.close(lease.lease_ref)
        finally:
            portal.live_release.set()
