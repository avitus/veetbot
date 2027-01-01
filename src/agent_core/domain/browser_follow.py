"""Closed, action-specific owner consent for following one X profile."""

import re
from collections.abc import Sequence
from urllib.parse import urlsplit

from agent_core.domain.browser import BrowserAction, BrowserActionKind, BrowserElementFacts

_HANDLE = r"[A-Za-z0-9_]{1,15}"
_RESERVED = {"home", "explore", "notifications", "messages", "settings", "search", "i"}


def profile_handle(url: str) -> str | None:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != "x.com" or parsed.query or parsed.fragment:
        return None
    match = re.fullmatch(rf"/({_HANDLE})/?", parsed.path)
    value = match.group(1) if match else ""
    if re.fullmatch(_HANDLE, value) and value.lower() not in _RESERVED:
        return value.lower()
    return None


def friday_follow_approval(text: str, answer: str) -> str | None:
    """Candidate only. Admission verifies the scheduler and uninterrupted reply."""
    if text.strip().casefold().rstrip(".! ") not in {"approve", "approved"}:
        return None
    heading = re.match(
        r"^#{1,3} Friday follow recommendation\b[^\n\[]*\s*(?:### |\*\*[^\n\[]+ — )?"
        rf"\[([^\]\n]+)\]\(https://x.com/({_HANDLE})/?\)",
        answer.strip(),
        re.IGNORECASE,
    )
    if not heading or answer.casefold().count("approve or deny") != 1:
        return None
    label, handle = heading[1].casefold(), heading[2].lower()
    if _unique_profile(answer) != handle:
        return None
    targets = {f"@{handle}"}
    if label not in targets:
        suffix = f" (@{handle})"
        name = label.removesuffix(suffix).strip()
        if not name or not label.endswith(suffix):
            return None
        targets.update((name, name.split()[0]))
    question = re.search(
        r"^\**Approve or deny following ([^?,\n]+)"
        r"(?:, subject to confirming you're not already following (?:him|her|them))?\?",
        answer,
        re.I | re.M,
    )
    if not question or question[1].casefold() not in targets:
        return None
    return handle


def follow_request(text: str, previous_answer: str) -> str | None:
    """Only a complete affirmative command; never a substring in prose or a quote."""
    normalized = " ".join(text.lower().split()).rstrip(".! ")
    normalized = re.sub(r"^(?:this is perfect[.!]?|yes[,.!]?|approved[,.!]?)\s+", "", normalized)
    explicit = re.fullmatch(rf"(?:please )?follow @({_HANDLE})", normalized)
    if explicit:
        value = explicit.group(1)
        return None if value in _RESERVED else value
    if normalized not in {
        "follow him",
        "follow her",
        "follow them",
        "please follow him",
        "please follow her",
        "please follow them",
    }:
        return None
    return _unique_profile(previous_answer)


def _unique_profile(previous_answer: str) -> str | None:
    # Only complete profile links. Post permalinks, arbitrary @ mentions, and
    # user information inside a URL are not candidate identities.
    handles = {
        handle
        for url in re.findall(r"https://[^\s<>\[\]()]+", previous_answer)
        if (handle := profile_handle(url)) is not None
    }
    return next(iter(handles)) if len(handles) == 1 else None


def exact_follow_control(
    handle: str,
    *,
    action: BrowserAction,
    page_url: str,
    role: str,
    labels: Sequence[str],
    facts: BrowserElementFacts | None,
    disabled: bool,
) -> bool:
    expected = f"follow @{handle}".casefold()
    names = [" ".join(label.casefold().split()) for label in labels if label.strip()]
    return (
        profile_handle(page_url) == handle
        and action.kind is BrowserActionKind.CLICK
        and role == "button"
        and not disabled
        and bool(names)
        and all(name in {expected, "follow"} for name in names)
        and expected in names
        and facts is not None
        and not facts.labels_truncated
        and not facts.download
        and facts.form_target is None
        and facts.link_target is None
        and not facts.context_name
    )
