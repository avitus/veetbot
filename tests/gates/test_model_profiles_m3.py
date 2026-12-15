"""Strict provider-profile corpus and pinning gates."""

from __future__ import annotations

import copy
import shutil
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import yaml

from agent_core.adapters.determinism import FixedClock
from agent_core.adapters.models.registry import ADAPTER_DEFINITIONS
from agent_core.bootstrap import _effective_model_policy
from agent_core.config import DeploymentMode
from agent_core.domain.messages import ReasoningEffort
from agent_core.model.registry import (
    PROFILE_VALIDATION_RULES,
    ProfileValidationError,
    ProviderRegistry,
    StaticModelRouter,
)
from tests.contract.support import NOW

ROOT = Path(__file__).resolve().parents[2]
MODELS = ROOT / "src/agent_core/models"
CORPUS = ROOT / "tests/fixtures/models/invalid-profiles.yaml"


@pytest.mark.parametrize(
    ("deployment_mode", "requested_policy", "expected"),
    [
        (DeploymentMode.DEVELOPMENT, None, "fake-balanced"),
        (DeploymentMode.PRODUCTION, None, "astra"),
        (DeploymentMode.DEVELOPMENT, "local", "local"),
        (DeploymentMode.PRODUCTION, "flagship", "flagship"),
    ],
)
def test_effective_model_policy_never_defaults_production_to_fake(
    deployment_mode: DeploymentMode,
    requested_policy: str | None,
    expected: str,
) -> None:
    assert _effective_model_policy(deployment_mode, requested_policy) == expected


def load_yaml(path: Path) -> dict[str, Any]:
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def write_yaml(path: Path, value: object) -> None:
    path.write_text(yaml.safe_dump(value, sort_keys=False), encoding="utf-8")


def mutate(root: Path, name: str) -> None:
    openai_path = root / "providers/openai.yaml"
    profile = load_yaml(openai_path)
    model = profile["models"][0]
    pricing = model["pricing"]
    if name == "schema_version":
        profile["schema_version"] = 2
    elif name == "profile_grammar":
        profile["profile"] = "OpenAI!"
    elif name == "profile_file_stem":
        profile["profile"] = "renamed"
    elif name == "adapter_unknown":
        profile["adapter"] = "missing"
    elif name == "api_unknown":
        profile["api"] = "completions"
    elif name == "api_wrong_adapter":
        profile["api"] = "messages"
    elif name == "base_url_remote_http":
        profile["base_url"] = "http://models.example.test/v1"
    elif name == "credential_missing":
        profile.pop("credential_ref")
    elif name == "capability_missing":
        profile["capabilities"].pop("streaming")
    elif name == "capability_widened":
        profile["capabilities"]["audio"] = True
    elif name == "limit_missing":
        profile["limits"].pop("max_tool_count")
    elif name == "in_band_unexpected":
        profile["in_band_reasoning"] = {"open": "<r>", "close": "</r>"}
    elif name == "models_empty":
        profile["models"] = []
    elif name == "model_id_duplicate":
        profile["models"].append(copy.deepcopy(model))
    elif name == "catalog_missing":
        model.pop("limits")
        model.pop("pricing")
        model["catalog"] = "missing-entry"
    elif name == "pricing_and_catalog":
        model["catalog"] = "open-local-8b"
    elif name == "pricing_float":
        pricing["input_per_mtok"] = 5.0
    elif name == "pricing_none":
        pricing["input_per_mtok"] = None
    elif name == "effective_without_offset":
        pricing["effective_at"] = "2026-08-03T00:00:00"
    elif name == "unknown_key":
        profile["unknown"] = True
    elif name == "effort_duplicate":
        model["reasoning_efforts"] = ["low", "low"]
    elif name in {
        "duplicate_enabled",
        "alias_duplicate",
        "efforts_without_native_reasoning",
        "selectable_undeclared",
    }:
        pass
    else:
        raise AssertionError(f"unknown corpus mutation {name}")
    write_yaml(openai_path, profile)

    if name == "duplicate_enabled":
        policies_path = root / "policies.yaml"
        policies = load_yaml(policies_path)
        policies["enabled_profiles"].append("openai")
        write_yaml(policies_path, policies)
    elif name == "alias_duplicate":
        anthropic_path = root / "providers/anthropic.yaml"
        anthropic = load_yaml(anthropic_path)
        anthropic["models"][0]["aliases"].append("default")
        write_yaml(anthropic_path, anthropic)
    elif name == "efforts_without_native_reasoning":
        ollama_path = root / "providers/ollama.yaml"
        ollama = load_yaml(ollama_path)
        ollama["models"][0]["reasoning_efforts"] = ["medium"]
        write_yaml(ollama_path, ollama)
    elif name == "selectable_undeclared":
        policies_path = root / "policies.yaml"
        policies = load_yaml(policies_path)
        policies["selectable_chat_policies"].append("missing")
        write_yaml(policies_path, policies)


def test_all_shipped_provider_profiles_load_as_one_total_registry() -> None:
    registry = ProviderRegistry.load(MODELS, adapters=ADAPTER_DEFINITIONS)
    assert set(registry.profiles) == {"openai", "anthropic", "ollama"}
    assert all("@" in profile.registry_version for profile in registry.profiles.values())
    assert all("+r" in profile.registry_version for profile in registry.profiles.values())


def test_every_invalid_profile_corpus_member_names_the_rule_it_broke(tmp_path: Path) -> None:
    members = yaml.safe_load(CORPUS.read_text(encoding="utf-8"))
    assert isinstance(members, list)
    assert {str(member["rule"]) for member in members} == PROFILE_VALIDATION_RULES
    for member in members:
        assert isinstance(member, dict)
        case_root = tmp_path / str(member["rule"])
        shutil.copytree(MODELS, case_root)
        mutate(case_root, str(member["mutation"]))
        with pytest.raises(ProfileValidationError) as captured:
            ProviderRegistry.load(case_root, adapters=ADAPTER_DEFINITIONS)
        assert str(member["expected"]) in str(captured.value)


async def test_shipped_models_declare_the_efforts_and_names_the_owner_chooses_from() -> None:
    registry = ProviderRegistry.load(MODELS, adapters=ADAPTER_DEFINITIONS)
    router = StaticModelRouter(registry, FixedClock(NOW))
    every_effort = tuple(ReasoningEffort)

    astra = await router.resolve("astra", tenant_id="tenant-a")
    retired = await router.resolve("astra-6-2", tenant_id="tenant-a")
    opus = await router.resolve("opus", tenant_id="tenant-a")
    fable = await router.resolve("fable", tenant_id="tenant-a")
    sol = await router.resolve("balanced", tenant_id="tenant-a")
    local = await router.resolve("local", tenant_id="tenant-a")

    assert registry.policies.selectable_chat_policies == [
        "astra",
        "fable",
        "balanced",
    ]
    assert astra.capabilities.explicit_cache_control
    assert astra.limits.max_cache_breakpoints == 3
    assert (astra.display_name, astra.reasoning_efforts) == ("GPT-6.3 Astra", every_effort)
    # A chat created on GPT-6.2 keeps its policy name and moves to the same model.
    assert (retired.provider, retired.model) == (astra.provider, astra.model)
    assert (opus.display_name, opus.reasoning_efforts) == ("Claude Opus 5.5", every_effort)
    assert (fable.display_name, fable.reasoning_efforts) == ("Claude Fable 5.1", every_effort)
    assert (sol.display_name, sol.reasoning_efforts) == ("GPT-5.6 Sol", every_effort)
    assert local.reasoning_efforts == ()
    pinned = await router.resolve_pinned(router.pin(UUID(int=1), astra))
    assert pinned.reasoning_efforts == every_effort


def test_unquoted_yaml_dates_fail_as_profile_validation_not_hashing_type_errors(
    tmp_path: Path,
) -> None:
    case_root = tmp_path / "unquoted-date"
    shutil.copytree(MODELS, case_root)
    openai_path = case_root / "providers/openai.yaml"
    source = openai_path.read_text(encoding="utf-8")
    openai_path.write_text(
        source.replace('effective_at: "2026-08-03T00:00:00Z"', "effective_at: 2026-08-03"),
        encoding="utf-8",
    )
    with pytest.raises(ProfileValidationError, match="effective_at"):
        ProviderRegistry.load(case_root, adapters=ADAPTER_DEFINITIONS)


def test_duplicate_adapter_and_model_identity_is_rejected(tmp_path: Path) -> None:
    case_root = tmp_path / "duplicate-adapter-model"
    shutil.copytree(MODELS, case_root)
    duplicate_path = case_root / "providers/duplicate-local.yaml"
    duplicate = load_yaml(case_root / "providers/ollama.yaml")
    duplicate["profile"] = "duplicate-local"
    write_yaml(duplicate_path, duplicate)
    policies_path = case_root / "policies.yaml"
    policies = load_yaml(policies_path)
    policies["enabled_profiles"].append("duplicate-local")
    write_yaml(policies_path, policies)

    with pytest.raises(ProfileValidationError, match="adapter and model id pair"):
        ProviderRegistry.load(case_root, adapters=ADAPTER_DEFINITIONS)


def test_alias_cannot_collide_with_a_model_id(tmp_path: Path) -> None:
    case_root = tmp_path / "alias-model-collision"
    shutil.copytree(MODELS, case_root)
    anthropic_path = case_root / "providers/anthropic.yaml"
    anthropic = load_yaml(anthropic_path)
    anthropic["models"][0]["aliases"].append("qwen3:8b")
    write_yaml(anthropic_path, anthropic)

    with pytest.raises(ProfileValidationError, match="model id or alias"):
        ProviderRegistry.load(case_root, adapters=ADAPTER_DEFINITIONS)


def test_catalog_change_updates_the_registry_version(tmp_path: Path) -> None:
    baseline = ProviderRegistry.load(MODELS, adapters=ADAPTER_DEFINITIONS)
    case_root = tmp_path / "catalog-version"
    shutil.copytree(MODELS, case_root)
    catalog_path = case_root / "catalog.yaml"
    catalog = load_yaml(catalog_path)
    catalog["entries"]["open-local-8b"]["limits"]["context_window_tokens"] = 65536
    write_yaml(catalog_path, catalog)

    changed = ProviderRegistry.load(case_root, adapters=ADAPTER_DEFINITIONS)
    assert (
        changed.profiles["ollama"].registry_version != baseline.profiles["ollama"].registry_version
    )


async def test_provider_pin_resolves_identically_after_router_reconstruction() -> None:
    registry = ProviderRegistry.load(MODELS, adapters=ADAPTER_DEFINITIONS)
    first = StaticModelRouter(registry, FixedClock(NOW))
    resolved = await first.resolve("balanced", tenant_id="tenant-a")
    pin = first.pin(UUID("00000000-0000-0000-0000-000000000399"), resolved)

    reconstructed = StaticModelRouter(
        ProviderRegistry.load(MODELS, adapters=ADAPTER_DEFINITIONS), FixedClock(NOW)
    )
    resumed = await reconstructed.resolve_pinned(pin)
    assert (resumed.provider, resumed.model) == (resolved.provider, resolved.model)
    assert pin.registry_version.startswith("openai@")
