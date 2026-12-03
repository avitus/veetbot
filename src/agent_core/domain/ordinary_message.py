"""Match the owner's instruction to the private message that will leave Veetbot."""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from agent_core.domain.hazards import contains_injection_pattern
from agent_core.domain.security import contains_credential

EMAIL_ADDRESS = r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}"
DIRECT_MESSAGE_METHODS = frozenset({"send_message", "send_direct_message", "share_link"})
PHONE = r"\+[1-9][0-9]{6,14}"
_HANDLE = r"@[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}"
_BROADCAST = {"@all", "@channel", "@everyone", "@here", "@team", "@group"}
# These are disclosure and commitment signals. Message prose has no positive vocabulary.
_CREDENTIAL_LABEL = (
    r"pass(?:word|code|phrase)|pin|verification code|one.time (?:code|password)|"
    r"(?:door|entry|security|login|access|my) code|api[ _-]?key|private key|recovery phrase|"
    r"social security(?: number)?|ssn|passport(?: number)?|tax id|account number|"
    r"routing number|iban|credit card(?: number)?"
)
_PERSONAL_DETAIL = (
    r"salary|net worth|bank balance|income|home address|medication|treatment|"
    r"medical (?:history|records?|results?)|mental health|diagnos\w*|biopsy|test results|"
    r"prescription|pregnan\w*|oncologist|therapist|psychiatrist"
)
_PRIVATE = re.compile(
    rf"\b(?:{_CREDENTIAL_LABEL})\s*(?:[:=#]|(?:is|was)\s+|\s+\d)|"
    rf"\b(?:my|our|your|her|his|their|[\w-]+['\u2019]s)\s+(?:{_CREDENTIAL_LABEL}|{_PERSONAL_DETAIL})\b|"
    rf"\b(?:{_PERSONAL_DETAIL})\s*(?:[:=]|(?:is|was|came back|tested)\b|\s*[$€£\d])|"
    r"\b(?:confidential|under nda|embargoed|internal.only|do not (?:distribute|share)|"
    r"chemotherapy|diagnosed|tested positive|(?:i['\u2019]m|is|was|am) pregnant|"
    r"(?:with|have|has|had|for|treating) (?:hiv|cancer|diabetes|leukemia|depression))\b|"
    r"\b\d{3}-\d{2}-\d{4}\b|(?<!\w)(?:\d[ .()-]?){9,}\d|"
    r"\b\d{1,6} (?:[\w.'-]+ ){1,4}(?:street|st\.|ave(?:nue)?|road|lane|drive)\b|"
    r"\b[\w.+-]{1,64}@[\w.-]{1,255}\.[a-z]{2,}\b",
    re.I,
)
_COMMITMENT = re.compile(
    r"\b(?:i (?:authorize|approve|accept) (?:the |this |your )?"
    r"(?:charge|payment|order|offer|contract)|"
    r"(?:please |go ahead and )?(?:charge my|wire (?:the |me |\$)|transfer \$|buy (?:me |the )|"
    r"delete (?:my|the|all) |grant (?:admin|access)|give .{1,60} (?:admin|edit) access))\b",
    re.I,
)
_URL = re.compile(r"https?://[^\s<>\"“”]+", re.I)
_LINK_RISK = re.compile(
    r"(?:[?&#/](?:access_token|token|key|sig(?:nature)?|auth|invite|reset|private|"
    r"join|login|sign[-_]?in|x-amz-[^=&#]+)(?:[=/&#?]|$)|"
    r"(?=[a-z0-9_-]{24,})(?=[a-z0-9_-]*\d)[a-z0-9_-]{24,}|[?&#][^=&]+=[^&#]{32,})",
    re.I,
)
_POLITE = (
    r"(?:(?:could|can|would|will) you (?:please )?|"
    r"(?:i['\u2019]d like|i want|i need) you to |please |kindly )?"
)
_PREVIOUS = re.compile(
    r"(?:it|that|this|(?:the|that|this|your) (?:last |previous |above )?"
    r"(?:note|message|reply|draft)(?: above)?)",
    re.I,
)
_GENERIC_VERB = r"(?:send|share|forward|pass|message|tell|deliver|relay)"


def message_needs_review(value: str) -> bool:
    content = unicodedata.normalize("NFKC", value)
    if (
        any(len(word) > 512 for word in content.split())
        or "<!--" in content
        or contains_credential(content)
        or contains_injection_pattern(content)
        or _PRIVATE.search(content)
        or _COMMITMENT.search(content)
        or any(unicodedata.category(ch) in {"Cf", "Cc"} and ch not in "\r\n\t" for ch in value)
    ):
        return True
    for match in _URL.finditer(content):
        url = match[0].rstrip(".,!)")
        try:
            parts = urlsplit(url)
            host = parts.hostname or ""
            if "." not in host or host.endswith((".internal", ".local", ".lan", ".localhost")):
                return True
            try:
                if not ipaddress.ip_address(host).is_global:
                    return True
            except ValueError:
                pass
            if parts.username or parts.password or _LINK_RISK.search(unquote(url)):
                return True
        except ValueError:
            return True
    return False


@dataclass(frozen=True)
class DirectMessage:
    recipient: str
    body: str
    medium: Literal["email", "sms", "connector"]
    connector: str = ""
    account: str | None = None
    primary: bool = True
    subject: str = ""

    def requested_source(self, instruction: str) -> Literal["owner_text", "previous_reply"] | None:
        if (
            not self.body.strip()
            or max(len(instruction), len(self.body)) > 16_384
            or len(self.subject) > 255
            or "\r" in self.subject
            or "\n" in self.subject
        ):
            return None
        email = self.medium == "email"
        sms = self.medium == "sms"
        recipient_type = {
            "email": EMAIL_ADDRESS,
            "sms": PHONE,
            "connector": f"(?:{EMAIL_ADDRESS}|{PHONE}|{_HANDLE})",
        }[self.medium]
        if (
            not re.fullmatch(recipient_type, self.recipient, re.ASCII)
            or self.recipient.casefold() in _BROADCAST
            or message_needs_review(self.body)
            or message_needs_review(self.subject)
        ):
            return None
        # Bind the route as well as the addressee. A connector cannot spend an
        # instruction addressed to Gmail, another connector or another mailbox.
        if email:
            verb = rf"(?:email|{_GENERIC_VERB})"
            account = rf" from {re.escape(str(self.account))}"
            route = rf"(?:{account})?" if self.primary else account
        elif sms:
            verb = r"(?:text|sms)"
            route = ""
        else:
            verb = rf"(?:dm|{_GENERIC_VERB})"
            route = rf" (?:on|via|using) {re.escape(self.connector)}"
        target = rf"(?-i:{re.escape(self.recipient)}){route}"
        if email and self.subject:
            header = rf""" (?:with )?(?:the )?subject ["“](?-i:{re.escape(self.subject)})["”]"""
            target += rf"(?P<header>{header})?"
        noun = (
            r"(?:(?:a|an|this|the|the following) )?(?:direct message|message|note|email|link|text)"
        )
        lead = rf"{_POLITE}{verb} "
        # With a known recipient and body, only the connective language is parsed.
        # Full matches exclude negatives, conditional prefixes and trailing instructions.
        forms: tuple[str, ...] = (
            rf"{lead}(?:(?:{noun}|this) )?(?:(?:to|with) )?{target}"
            rf"(?:\s*[:,]\s*|\s+(?:(?:a (?:message|note) )?(?:saying|that says|that)\s+)?)"
            rf"(?P<body>.+)",
            rf"{lead}(?P<body>.+?) (?:along )?(?:to|with) {target}[.?!]?",
            rf"{lead}{target} (?:the following|this)\s*:\s*(?P<body>.+)",
        )
        if email:
            forms += (rf"{_POLITE}let {target} know(?: that|[:,])? (?P<body>.+)",)
        for form in forms:
            match = re.fullmatch(form, instruction.strip(), re.I | re.S | re.ASCII)
            if match and (match.groupdict().get("header") or self._subject_is_grounded()):
                requested = match["body"].strip()
                if not requested:
                    continue
                quoted = (requested[0], requested[-1]) in {('"', '"'), ("“", "”"), ("'", "'")}
                if quoted:
                    requested = requested[1:-1]
                elif _PREVIOUS.fullmatch(requested):
                    return "previous_reply"
                if self.body in (requested, requested + "."):
                    return "owner_text"
        return None

    def _subject_is_grounded(self) -> bool:
        subject = self.subject.casefold()
        body = self.body.casefold()
        return (
            subject in {"", "quick note", "quick update", "update"}
            or re.search(rf"(?<!\w){re.escape(subject)}(?!\w)", body) is not None
            or (subject == "running late" and " late" in body)
            or (subject in {"meeting", "scheduling"} and "meet" in body)
        )


def direct_message_fields(method: str, schema: dict[str, Any]) -> tuple[str, str] | None:
    """Recognize a complete two-field private delivery contract at discovery time."""
    if method not in DIRECT_MESSAGE_METHODS:
        return None
    fields = schema.get("properties")
    if (
        not isinstance(fields, dict)
        or len(fields) != 2
        or schema.get("additionalProperties") is not False
    ):
        return None
    body_fields = {"url"} if method == "share_link" else {"body", "text", "message"}
    recipient = fields.keys() & {"to", "recipient"}
    body = fields.keys() & body_fields
    if (
        len(recipient) != 1
        or len(body) != 1
        or not all(
            isinstance(spec, dict) and spec.get("type") == "string" for spec in fields.values()
        )
    ):
        return None
    required = schema.get("required")
    if (
        not isinstance(required, list)
        or len(required) != 2
        or not all(key in required for key in fields)
    ):
        return None
    return recipient.pop(), body.pop()
