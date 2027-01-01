"""Shared policy-profile audit repository contract.

The in-memory adapter runs here; the PostgreSQL adapter runs the same
function in ``tests/integration/test_repository_contracts_postgres.py``.
"""

from datetime import timedelta
from uuid import uuid4

import pytest

from agent_core.adapters.persistence.memory import InMemoryPolicyProfileRepository
from agent_core.domain.errors import ConflictError
from agent_core.domain.policies import PolicyProfileRecord
from agent_core.ports.repositories import PolicyProfileRepository
from tests.contract.support import NOW


async def assert_policy_profile_audit_record_is_content_addressed(
    repository: PolicyProfileRepository,
) -> None:
    """One policy version names one rule set, and its first load is the audit record."""

    record = PolicyProfileRecord(
        policy_version=f"default@contract+{uuid4().hex}",
        profile_name="default",
        profile_sha256="a" * 64,
        hardline_sha256="b" * 64,
        rule_count=22,
        loaded_at=NOW,
        loaded_by="contract",
    )
    assert await repository.get(record.policy_version) is None

    assert await repository.record(record) == record
    assert await repository.get(record.policy_version) == record

    # Another process loading the same rules later does not rewrite who loaded
    # them first.
    reloaded = record.model_copy(
        update={"loaded_at": NOW + timedelta(hours=1), "loaded_by": "another-process"}
    )
    assert await repository.record(reloaded) == record
    assert await repository.get(record.policy_version) == record

    for changed in (
        {"profile_sha256": "c" * 64},
        {"hardline_sha256": "c" * 64},
        {"rule_count": 23},
    ):
        with pytest.raises(ConflictError, match="different rules"):
            await repository.record(record.model_copy(update=changed))
    assert await repository.get(record.policy_version) == record


async def test_policy_profile_repository_records_content_addressed_audit_data() -> None:
    await assert_policy_profile_audit_record_is_content_addressed(InMemoryPolicyProfileRepository())
