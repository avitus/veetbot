"""Calendar precision survives source offsets and rejects invented timezone names."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from agent_core.domain.people import PeopleCommitment, PeopleInteraction, RelationshipAssertion
from tests.contract.support import NOW, principal


@pytest.mark.parametrize("kind", ["relationship", "interaction", "commitment"])
@pytest.mark.parametrize("zone", [None, "Asia/Tokyo", "Not/A_Timezone"])
def test_calendar_date_preserves_its_offset_without_inventing_a_named_zone(
    kind: str, zone: str | None
) -> None:
    owner, source, person = principal(), uuid4(), uuid4()
    data: dict[str, object] = {
        "id": uuid4(),
        "tenant_id": owner.tenant_id,
        "principal_id": owner.principal_id,
        "created_at": NOW,
        "updated_at": NOW,
        "support_ids": [source],
        "source_timezone": zone,
    }
    endpoint = {"kind": "person", "id": person}
    date = "2026-08-01T00:00:00+09:00"
    model: type[RelationshipAssertion] | type[PeopleInteraction] | type[PeopleCommitment]
    if kind == "relationship":
        model = RelationshipAssertion
        data.update(
            subject=endpoint,
            object={"kind": "owner"},
            predicate="friend",
            belief_id=uuid4(),
            valid_from=date,
            precision="month",
        )
    elif kind == "interaction":
        model = PeopleInteraction
        data.update(
            channel="chat",
            interaction_kind="meeting",
            attribution="owner_reported",
            direction="reported",
            summary="Met in August",
            occurred_at=date,
            precision="month",
            participants=[{"person_id": person, "role": "participant"}],
        )
    else:
        model = PeopleCommitment
        data.update(
            debtor=endpoint,
            beneficiary={"kind": "owner"},
            state="open",
            belief_id=uuid4(),
            description="Send report in August",
            due_at=date,
            due_precision="month",
            state_source_id=source,
        )
    if zone == "Not/A_Timezone":
        with pytest.raises(ValidationError, match="timezone"):
            model.model_validate(data)
    else:
        value = model.model_validate(data)
        assert value.source_timezone == (zone or "GMT+0900")
        assert model.model_validate_json(value.model_dump_json()) == value


def _relationship(**values: object) -> RelationshipAssertion:
    owner = principal()
    return RelationshipAssertion.model_validate(
        {
            "id": uuid4(),
            "tenant_id": owner.tenant_id,
            "principal_id": owner.principal_id,
            "created_at": NOW,
            "updated_at": NOW,
            "support_ids": [uuid4()],
            "subject": {"kind": "person", "id": uuid4()},
            "object": {"kind": "owner"},
            "predicate": "friend",
            "belief_id": uuid4(),
            "precision": "month",
            **values,
        }
    )


@pytest.mark.parametrize(
    ("date", "retained"),
    [
        ("2026-08-01T00:00:00Z", "UTC"),
        ("2026-08-01T00:00:00+00:00", "UTC"),
        ("2026-08-01T00:00:00-03:30", "GMT-0330"),
        ("2026-08-01T00:00:00+05:45", "GMT+0545"),
        ("2026-08-01T00:00:00-11:00", "GMT-1100"),
    ],
)
def test_an_unnamed_zone_keeps_the_sources_numeric_offset(date: str, retained: str) -> None:
    """The sign and the minutes of the original offset both survive."""
    value = _relationship(valid_from=date)
    assert value.source_timezone == retained
    # The retained offset is itself a value the model accepts back.
    assert _relationship(valid_from=date, source_timezone=retained).source_timezone == retained


def test_an_undated_fact_has_no_source_zone_to_retain() -> None:
    """Unknown dates remain unknown: no zone is invented for them."""
    assert _relationship(precision="unknown").source_timezone is None


@pytest.mark.parametrize(
    "zone",
    [
        "GMT+2400",
        "GMT+0960",
        "GMT+9",
        "GMT 0900",
        "GMT+09:00",
        "+0900",
        "gmt+0900",
        # Full-width digits are digits to Python, but not an offset.
        "GMT+\uff10\uff19\uff10\uff10",
        "",
    ],
)
def test_a_malformed_numeric_offset_is_rejected_like_an_unknown_zone(zone: str) -> None:
    with pytest.raises(ValidationError):
        _relationship(valid_from="2026-08-01T00:00:00+09:00", source_timezone=zone)


def test_an_offset_finer_than_a_minute_needs_its_named_zone() -> None:
    """A historical local mean time cannot be written as hours and minutes."""
    amsterdam_1930 = datetime(1930, 6, 1, tzinfo=timezone(timedelta(minutes=19, seconds=32)))
    with pytest.raises(ValidationError, match="sub-minute"):
        _relationship(valid_from=amsterdam_1930)
    named = _relationship(valid_from=amsterdam_1930, source_timezone="Europe/Amsterdam")
    assert named.source_timezone == "Europe/Amsterdam"
