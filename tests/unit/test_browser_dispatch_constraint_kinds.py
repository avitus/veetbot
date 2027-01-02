"""A dispatch constraint cannot carry more than its grant kind allows.

``BrowserDispatchConstraint`` (docs/plan/browser-automation.md, "Task grants
from the approval card" and "Owner continuation and specific Follow consent
(ADR-0172)"): "the grant kind fixes the other fields ... Other field
combinations are invalid and the isolated service answers with 400". The task
and standing kinds are pinned in ``test_browser_task_grant_domain.py`` and the
request kind in ``test_browser_request_grant_coverage.py``; these cases pin
Follow consent, research and the flags that belong to one kind only.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from agent_core.domain.browser import BrowserDispatchConstraint

NOT_AFTER = datetime(2026, 12, 18, 12, 30, tzinfo=UTC)
ORIGIN = "https://www.example.org"
KINDS: dict[str, dict[str, Any]] = {
    "follow": {
        "grant_kind": "follow",
        "origins": ("https://x.com",),
        "path_prefix": "/mitsuhiko",
        "follow_handle": "mitsuhiko",
        "consequence_ceiling": "unknown",
        "max_text_characters": None,
    },
    "research": {
        "grant_kind": "research",
        "origins": (ORIGIN,),
        "path_prefix": None,
        "consequence_ceiling": "unknown",
        "max_text_characters": 256,
    },
    "task": {
        "grant_kind": "task",
        "origins": (ORIGIN,),
        "path_prefix": "/lesson",
        "consequence_ceiling": "unknown",
        "max_text_characters": 256,
    },
    "request": {
        "grant_kind": "request",
        "origins": (ORIGIN,),
        "path_prefix": None,
        "consequence_ceiling": "unknown",
        "max_text_characters": 256,
    },
    "standing": {
        "grant_kind": "standing",
        "origins": (ORIGIN,),
        "path_prefix": None,
        "consequence_ceiling": "routine",
        "max_text_characters": None,
    },
}


def constraint(kind: str, **update: Any) -> BrowserDispatchConstraint:
    return BrowserDispatchConstraint.model_validate(KINDS[kind] | {"not_after": NOT_AFTER} | update)


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_each_kind_has_one_valid_shape_and_sends_no_unset_flag(kind: str) -> None:
    sent = constraint(kind).model_dump(mode="json")

    assert sent["grant_kind"] == kind
    assert {"navigation_only", "card_activity_only", "free_text"}.isdisjoint(sent)


WIDENED: dict[str, tuple[str, dict[str, Any]]] = {
    "follow_on_another_site": ("follow", {"origins": ("https://example.org",)}),
    "follow_on_two_sites": ("follow", {"origins": ("https://x.com", "https://example.org")}),
    "follow_on_another_profile_path": ("follow", {"path_prefix": "/someone_else"}),
    "follow_without_a_path": ("follow", {"path_prefix": None}),
    "follow_without_a_handle": ("follow", {"follow_handle": None}),
    "follow_with_typed_text": ("follow", {"max_text_characters": 256}),
    "follow_with_a_routine_ceiling": ("follow", {"consequence_ceiling": "routine"}),
    "follow_handle_in_capitals": (
        "follow",
        {"follow_handle": "Mitsuhiko", "path_prefix": "/Mitsuhiko"},
    ),
    "follow_handle_too_long": (
        "follow",
        {"follow_handle": "a" * 16, "path_prefix": "/" + "a" * 16},
    ),
    "follow_handle_with_a_path": ("follow", {"follow_handle": "a/b", "path_prefix": "/a"}),
    "research_on_two_origins": ("research", {"origins": (ORIGIN, "https://example.org")}),
    "research_with_a_prefix": ("research", {"path_prefix": "/lesson"}),
    "research_with_a_routine_ceiling": ("research", {"consequence_ceiling": "routine"}),
    "research_without_a_text_cap": ("research", {"max_text_characters": None}),
    "research_with_free_text": ("research", {"free_text": True}),
    "research_card_activity_off_the_card_site": ("research", {"card_activity_only": True}),
    "task_with_a_follow_handle": ("task", {"follow_handle": "lesson"}),
    "task_with_free_text": ("task", {"free_text": True}),
    "task_with_navigation_only": ("task", {"navigation_only": True}),
    "task_with_card_activity": (
        "task",
        {"card_activity_only": True, "origins": ("https://secure.chase.com",)},
    ),
    "request_with_navigation_only": ("request", {"navigation_only": True}),
    "request_with_a_follow_handle": ("request", {"follow_handle": "lesson"}),
    "standing_with_free_text": ("standing", {"free_text": True}),
    "standing_with_navigation_only": ("standing", {"navigation_only": True}),
    "standing_with_a_follow_handle": ("standing", {"follow_handle": "lesson"}),
    "an_unknown_kind": ("task", {"grant_kind": "owner"}),
    "a_larger_text_cap": ("task", {"max_text_characters": 4096}),
}


@pytest.mark.parametrize("case", sorted(WIDENED))
def test_a_field_that_widens_the_kind_is_refused(case: str) -> None:
    kind, update = WIDENED[case]

    with pytest.raises(ValidationError):
        constraint(kind, **update)


def test_the_flags_of_one_kind_are_accepted_there_and_sent() -> None:
    card = constraint("research", card_activity_only=True, origins=("https://secure.chase.com",))
    links = constraint("research", navigation_only=True)
    text = constraint("request", free_text=True)
    many = constraint("request", origins=(ORIGIN, "https://example.org"))

    assert card.model_dump(mode="json")["card_activity_only"] is True
    assert links.model_dump(mode="json")["navigation_only"] is True
    assert text.model_dump(mode="json")["free_text"] is True
    assert many.origins == (ORIGIN, "https://example.org")
