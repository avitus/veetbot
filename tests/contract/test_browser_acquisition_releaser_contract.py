"""Contract for the optional ``BrowserAcquisitionReleaser`` port (ADR-0387).

The release-by-name behavior is pinned where it runs: the service cases in
``tests/contract/test_hosted_profile_session_service_contract.py`` and the
wire cases in ``tests/contract/test_profile_service_http_contract.py``. What
this module pins is the capability check itself: the provider tests
``isinstance(sessions, BrowserAcquisitionReleaser)`` to decide whether a lost
acquisition can be released by name, so the hosted client must pass it and a
session control plane without ``release_acquisition`` must not.
"""

from agent_core.adapters.browser.hosted_sessions import HostedBrowserSessionControlPlane
from agent_core.ports.browser_sessions import BrowserAcquisitionReleaser


class _AcquireOnly:
    async def acquire(self, *args: object, **kwargs: object) -> object:
        raise NotImplementedError

    async def close(self, lease_ref: str) -> None:
        raise NotImplementedError


def test_the_hosted_client_offers_release_by_name() -> None:
    assert issubclass(HostedBrowserSessionControlPlane, BrowserAcquisitionReleaser)


def test_a_session_control_plane_without_release_is_not_taken_for_one() -> None:
    assert not isinstance(_AcquireOnly(), BrowserAcquisitionReleaser)
