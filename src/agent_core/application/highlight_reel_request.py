"""Recognize an owner's direct request for a private highlight reel."""

import re

_REQUEST = re.compile(
    r"^(?:(?:can|could|would) you |i(?:'d like| want) you to )?(?:please )?"
    r"(?P<picker>choose footage and |select my footage folder on this mac and )?"
    r"(?:make|create|build|generate|render|put together|continue (?:to build|building)|"
    r"i want|i['\u2019]d like) "
    r"(?:me |us )?(?:(?:a|an|the|my|our) )?(?:(?:new|short|private|draft) )*"
    r"(?:(?P<low>\d{1,4})(?:\s*[-\u2013\u2014]\s*(?P<high>\d{1,4}))?[ -]?"
    r"(?P<unit>seconds?|secs?|s|minutes?|mins?)\s+)?"
    r"(?P<topic>(?:(?:private|test|sample|vacation|travel|family|(?-i:[A-Z][a-z]+)) ){0,4})"
    r"highlight reel\b",
    re.IGNORECASE,
)
# Only one free topic name may accompany the descriptive words. Never interpret
# a negation or timing qualifier in that slot as the subject of the reel.
_TOPIC = re.compile(
    r"(?!(?:no|not|never|without|skip|stop|hold|wait|delay|deferred|delayed|later|"
    r"tomorrow|conditional|pending|after|before|until|once|when|if|only)\b)"
    r"(?:(?-i:[A-Z][a-z]+) )?(?:(?:private|test|sample|vacation|travel|family) ){0,4}",
    re.IGNORECASE,
)
# Recognize the entire instruction. An unfamiliar qualifier goes to ordinary approval.
_SUBJECT = (
    r"(?: (?:of|from|for|using|with) (?:(?:my|our|the|these) )?"
    r"(?:(?-i:[A-Z][a-z]+)(?: (?:trip|vacation|footage|clips))?|"
    r"(?:selected )?(?:clips|footage|trip|vacation)))?"
)
_DETAIL = (
    r"(?:start by )?(?:read|reading) the existing clip catalog, cuts, and reel from postgres|"
    r"save a new draft(?: alongside the existing reel)?|"
    r"(?:if you can access the footage, )?(?:render|queue) a (?:private )?preview|"
    r"open with the best moment|keep the natural sound|skip repeated takes|"
    r"show me the rough cut|(?:do not|don['\u2019]t) share it"
)
_REMAINDER = re.compile(
    _SUBJECT + rf"(?:(?:[.,!?]\s*(?:and )?| and )(?:{_DETAIL}))*[.!?]?",
    re.IGNORECASE,
)


def begins_highlight_reel_request(instruction: str) -> bool:
    """Identify a reel instruction even when its qualifiers require approval."""
    return _REQUEST.match(" ".join(instruction.split())) is not None


def requested_highlight_reel(
    instruction: str, *, seconds: int | None = None, opens_picker: bool = False
) -> bool:
    """Authorize only a complete request covering this duration and folder selection."""
    text = " ".join(instruction.split())
    match = _REQUEST.match(text)
    if match is None or (opens_picker and match["picker"] is None):
        return False
    if not _TOPIC.fullmatch(match["topic"]) or not _REMAINDER.fullmatch(text, match.end()):
        return False
    if seconds is None or match["low"] is None:
        return True
    scale = 60 if match["unit"].lower().startswith("m") else 1
    return int(match["low"]) * scale <= seconds <= int(match["high"] or match["low"]) * scale
