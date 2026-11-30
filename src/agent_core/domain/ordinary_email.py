"""Recognize an explicit, by-value instruction for one ordinary email."""

from typing import Any

from agent_core.domain.ordinary_message import DirectMessage

PLAIN_EMAIL_FIELDS = frozenset(
    {"to", "subject", "body", "cc", "bcc", "thread_id", "in_reply_to", "references"}
)


def email_message(
    arguments: dict[str, Any], account: str, *, primary: bool
) -> DirectMessage | None:
    """Project the ordinary by-value send, including its account and headers."""
    if arguments.keys() - PLAIN_EMAIL_FIELDS or any(
        arguments.get(key) is not None
        for key in ("cc", "bcc", "thread_id", "in_reply_to", "references")
    ):
        return None
    recipient, subject, body = (arguments.get(key) for key in ("to", "subject", "body"))
    if not isinstance(recipient, str) or not isinstance(subject, str) or not isinstance(body, str):
        return None
    return DirectMessage(
        recipient, body, "email", account=account, primary=primary, subject=subject
    )
