"""The auxiliary model stays within the run's original provider pin."""

import pytest

from agent_core.domain.errors import ProviderPinUnavailableError
from agent_core.ports.models import RunModelRouter
from tests.contract.support import RUN_ID
from tests.contract.test_model_router_contract import _router


async def test_compaction_uses_the_least_expensive_fitting_model_on_the_pin() -> None:
    router: RunModelRouter = _router()
    for name in ("astra", "flagship", "local"):
        resolved = await router.resolve(name, tenant_id="owner")
        pin = router.pin(RUN_ID, resolved)
        model = await router.resolve_compaction(pin, input_tokens=1000, output_tokens=512)
        assert model is not None
        assert model.policy_name == "compaction"
        assert model.provider == resolved.provider
        assert model.credential_ref == resolved.credential_ref
        assert model.pricing.input_per_mtok * 1000 + model.pricing.output_per_mtok * 512 <= (
            resolved.pricing.input_per_mtok * 1000 + resolved.pricing.output_per_mtok * 512
        )
        assert await router.resolve_compaction(pin, input_tokens=10**9, output_tokens=512) is None


async def test_compaction_rejects_an_unavailable_pin_without_rerouting() -> None:
    router: RunModelRouter = _router()
    resolved = await router.resolve("astra", tenant_id="owner")
    pin = router.pin(RUN_ID, resolved).model_copy(update={"registry_version": "sha256:retired"})
    with pytest.raises(ProviderPinUnavailableError):
        await router.resolve_compaction(pin, input_tokens=1000, output_tokens=512)
