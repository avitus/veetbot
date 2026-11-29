"""The owner's complete instruction must bind the outbound message and its account."""

from typing import Any

import pytest

from agent_core.domain.ordinary_email import email_message

TO = "jo@example.test"


def explicit_ordinary_email(
    instruction: str, arguments: dict[str, Any], account: str, *, primary: bool
) -> bool:
    message = email_message(arguments, account, primary=primary)
    return message is not None and message.requested_source(instruction) == "owner_text"


@pytest.mark.parametrize(
    ("instruction", "body", "account", "primary", "allowed"),
    [
        (f"Please tell {TO} I'm on my way", "I'm on my way.", "home", True, True),
        (f"Send {TO} a message saying Thanks!", "Thanks!", "home", True, True),
        (
            f"Email {TO} from work: See you tomorrow at 3 pm.",
            "See you tomorrow at 3 pm.",
            "work",
            False,
            True,
        ),
        (f"Email {TO} from work: Thanks!", "Thanks!", "home", True, False),
        (f"Don't email {TO}: Thanks!", "Thanks!", "home", True, False),
        (f"If they reply, email {TO}: Thanks!", "Thanks!", "home", True, False),
        (f"Email {TO}: Can we meet?", "Can we meet.", "home", True, False),
        (f"Email {TO}: See you there.", "See you there. My code is 12345.", "home", True, False),
        (
            f"Email {TO}: My test results came back positive.",
            "My test results came back positive.",
            "home",
            True,
            False,
        ),
    ],
)
def test_exact_send(
    instruction: str, body: str, account: str, primary: bool, allowed: bool
) -> None:
    assert (
        explicit_ordinary_email(
            instruction,
            {"to": TO, "subject": "Quick note", "body": body},
            account,
            primary=primary,
        )
        is allowed
    )


def test_a_familiar_subject_cannot_add_an_unrequested_message() -> None:
    assert not explicit_ordinary_email(
        f"Email {TO}: Thanks!",
        {"to": TO, "subject": "Running late", "body": "Thanks!"},
        "home",
        primary=True,
    )


@pytest.mark.parametrize(
    ("instruction", "body", "allowed"),
    [
        (
            f"Email {TO}: The herons are nesting by the mill.",
            "The herons are nesting by the mill.",
            True,
        ),
        (
            f"Could you pass “Bring the cobalt swatches” along to {TO}?",
            "Bring the cobalt swatches",
            True,
        ),
        (
            f"Share https://example.org/field-notes with {TO}",
            "https://example.org/field-notes",
            True,
        ),
        (f"Email {TO}: My password is tulips.", "My password is tulips.", False),
        (
            f"Email {TO}: Use https://example.org/?token=abcd",
            "Use https://example.org/?token=abcd",
            False,
        ),
        (f"Email {TO}: My salary is $120,000.", "My salary is $120,000.", False),
        (f"Email {TO}: My SSN is 123-45-6789.", "My SSN is 123-45-6789.", False),
        (
            f"Don't share https://example.org/field-notes with {TO}",
            "https://example.org/field-notes",
            False,
        ),
    ],
)
def test_message_risk_is_independent_of_familiar_wording(
    instruction: str, body: str, allowed: bool
) -> None:
    assert (
        explicit_ordinary_email(
            instruction, {"to": TO, "subject": "Quick note", "body": body}, "home", primary=True
        )
        is allowed
    )


@pytest.mark.parametrize(
    ("prompt", "subject", "body", "allowed"),
    [
        (
            f'Email {TO} with subject "Pigments": Bring the cobalt swatches.',
            "Pigments",
            "Bring the cobalt swatches.",
            True,
        ),
        (
            f'Email {TO} with subject "Pigments": Bring the cobalt swatches.',
            "Costs",
            "Bring the cobalt swatches.",
            False,
        ),
        (
            f"Let {TO} know that Les hérons sont de retour.",
            "Quick note",
            "Les hérons sont de retour.",
            True,
        ),
        (f"Email {TO}: I authorize the charge.", "Quick note", "I authorize the charge.", False),
        (
            f"Email {TO}: Please delete my account.",
            "Quick note",
            "Please delete my account.",
            False,
        ),
        (f"Email {TO}: Give Jo admin access.", "Quick note", "Give Jo admin access.", False),
        (
            f"Email {TO}: Read https://intranet.local/planning",
            "Quick note",
            "Read https://intranet.local/planning",
            False,
        ),
    ],
)
def test_route_and_headers_bind_even_with_unfamiliar_prose(
    prompt: str, subject: str, body: str, allowed: bool
) -> None:
    assert (
        explicit_ordinary_email(
            prompt, {"to": TO, "subject": subject, "body": body}, "home", primary=True
        )
        is allowed
    )


@pytest.mark.parametrize(
    "body",
    [
        "The cancer charity walk starts at noon.",
        "We can discuss salary bands at the workshop.",
        "The password manager workshop starts at noon.",
    ],
)
def test_ordinary_discussion_of_a_sensitive_topic(body: str) -> None:
    assert explicit_ordinary_email(
        f"Email {TO}: {body}",
        {"to": TO, "subject": "Quick note", "body": body},
        "home",
        primary=True,
    )
