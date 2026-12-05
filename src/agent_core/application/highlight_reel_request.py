"""Recognize an owner's direct request for a private highlight reel."""

import re

_REQUEST = re.compile(
    r"^(?:(?:can|could|would) you |i(?:'d like| want) you to )?(?:please )?"
    r"(?:choose footage and |select my footage folder on this mac and )?"
    r"(?:make|create|build|generate|render|put together|continue (?:to build|building)|"
    r"i want|i['\u2019]d like) "
    r"(?:me |us )?(?:(?:a|an|the|my|our) )?(?:(?:new|short|private|draft) )*"
    r"(?:(?P<low>\d{1,4})(?:\s*[-\u2013\u2014]\s*(?P<high>\d{1,4}))?[ -]?"
    r"(?P<unit>seconds?|secs?|s|minutes?|mins?)\s+)?"
    r"(?:(?:private|test|sample|vacation|travel|family|(?-i:[A-Z][a-z]+)) ){0,4}"
    r"highlight reel(?=$|[.?!,]| (?:of|from|for|using|with|on|in|and|but|please)\b)",
    re.IGNORECASE,
)
_HOLD = re.compile(
    r"\b(?:(?:do not|don['\u2019]t|never|without) (?:yet |actually )?"
    r"(?:creat\w*|build\w*|mak\w*|generat\w*|render\w*|sav\w*|writ\w*|a preview)|"
    r"hold off|before you|before (?:saving|rendering)|(?:after|once|when) I (?:approve|confirm)|"
    r"(?:only if|if I (?:approve|confirm)|no (?:preview|render|draft)|"
    r"ask (?:me )?(?:first|before)|wait (?:for|until)|only (?:plan|describe))|"
    r"(?:draft|plan|metadata|storyboard) only)\b",
    re.IGNORECASE,
)


def requested_highlight_reel(instruction: str, *, seconds: int | None = None) -> bool:
    """Match an affirmative request and respect an explicitly requested duration."""
    text = " ".join(instruction.split())
    match = _REQUEST.match(text)
    if match is None or _HOLD.search(text):
        return False
    if seconds is None or match["low"] is None:
        return True
    scale = 60 if match["unit"].lower().startswith("m") else 1
    return int(match["low"]) * scale <= seconds <= int(match["high"] or match["low"]) * scale
