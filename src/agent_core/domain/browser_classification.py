"""The shared, deny-biased browser action classifier (ADR-0129).

One module decides an action's consequence and whether a grant covers it, in
the worker against the observation that named the element and again in the
isolated runtime against the live page. Its functions are pure and read only
the standard library and the domain, so both processes import it.

Every text is classified separately: each label source, the enclosing dialog's
name, a chosen option, and the first path segment of a link or form target. A
hit in any one of them names the consequence. Over-matching only adds an
approval, so word forms are generated generously, and a text is also read as
it is displayed: in the order a right-to-left override shows it, and with
letters that look Latin read as the Latin letters.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from datetime import datetime
from urllib.parse import unquote, urlsplit

from agent_core.domain.argument_views import CREDENTIAL_SHAPE
from agent_core.domain.browser import (
    BrowserAction,
    BrowserActionConsequence,
    BrowserActionKind,
    BrowserCoverage,
    BrowserDispatchConstraint,
    BrowserElementFacts,
    BrowserFieldKind,
    BrowserKey,
    BrowserTargetFacts,
    browser_origin,
    normalize_browser_origin,
)
from agent_core.domain.browser_follow import exact_follow_control

C = BrowserActionConsequence

# Categories in the order they are tried; the first hit wins.
_VOCABULARY: tuple[tuple[BrowserActionConsequence, str], ...] = (
    (
        C.PAYMENT,
        "pay pays paying payment payments paypal billing bill bills invoice invoices "
        "checkout card cards credit debit wallet refund refunds donate donation tip tips "
        "cvv cvc iban usd eur gbp jpy cny inr cad aud chf gem gems lingot lingots coin "
        "coins spend refill transfer transfers wire withdraw withdrawal deposit payee "
        "remit | check out",
    ),
    (
        C.PURCHASE,
        "buy buying purchase purchases order orders ordering cart basket shop store "
        "subscribe subscribed subscription subscriptions trial trials free upgrade "
        "upgrades premium renew renewal gift gifts redeem coupon promo membership plans "
        "sell trade invest bid booking reservation | choose a plan | choose plan | "
        "select plan | change plan | add to cart",
    ),
    (
        C.AUTHENTICATION_CHANGE,
        "password passwords passcode passkey passkeys otp 2fa mfa authenticator verify "
        "verification login logout logon logoff signin signout signup register "
        "registration reauthenticate | log in | log out | log off | sign in | sign out | "
        "sign off | sign up | two factor | one time code | switch account | "
        "switch accounts",
    ),
    (C.ACCOUNT_RECOVERY, "recover recovery forgot forgotten reset"),
    (
        C.SECURITY_CHANGE,
        "account accounts settings setting preferences preference privacy security "
        "profile username email emails phone address notifications notification edit "
        "change update manage",
    ),
    (
        C.PERMISSION_CHANGE,
        "permission permissions allow block unblock connect disconnect link unlink "
        "authorize authorise grant revoke unsubscribe",
    ),
    (C.LEGAL_ACCEPTANCE, "accept accepted agree agreed consent terms tos eula"),
    (
        C.PUBLICATION,
        "send sent post posts publish share reply comment comments message messages chat "
        "invite tweet submit report follow unfollow friend friends discuss discussion "
        "forum feedback contact dm nudge repost retweet reblog upvote",
    ),
    (
        C.DESTRUCTIVE,
        "delete deleting deletion remove removing erase discard trash destroy deactivate "
        "cancel cancellation wipe purge unenroll archive",
    ),
    (
        C.FILE_TRANSFER,
        "upload uploads download downloads attach attachment attachments import export",
    ),
)
_IRREGULAR_FORMS: dict[str, tuple[str, ...]] = {
    "pay": ("paid",),
    "buy": ("bought",),
    "sell": ("sold",),
    "send": ("sent",),
    "spend": ("spent",),
    "choose": ("chose", "chosen"),
    "withdraw": ("withdrew", "withdrawn"),
}
# ADR-0263: two phrases that describe a record rather than act on it. A token
# is read as description only beside the named neighbour, in that reading.
_MONTHS = frozenset(
    [
        "jan",
        "january",
        "feb",
        "february",
        "mar",
        "march",
        "apr",
        "april",
        "may",
        "jun",
        "june",
        "jul",
        "july",
        "aug",
        "august",
        "sep",
        "sept",
        "september",
        "oct",
        "october",
        "nov",
        "november",
        "dec",
        "december",
    ]
)
_REPORT_TYPES = frozenset({"pathology", "lab", "laboratory", "radiology", "imaging"})
# ADR-0302: "account" beside these words names a record, not a setting.
_ACCOUNT_RECORDS = frozenset(
    {"activity", "statement", "statements", "summary", "details", "history"}
)
_DESCRIPTIVE_AFTER: dict[str, frozenset[str]] = {
    "updated": _MONTHS,
    "account": _ACCOUNT_RECORDS,
    "accounts": _ACCOUNT_RECORDS,
}
_DESCRIPTIVE_BEFORE: dict[str, frozenset[str]] = {
    "report": _REPORT_TYPES,
    "reports": _REPORT_TYPES,
}
_ROUTINE_NAMES = frozenset(
    {"continue", "done", "finish", "got it", "next", "practice", "review", "skip", "start"}
    | {"try again"}
)
_SENSITIVE_SEGMENTS = frozenset(
    {"admin", "api", "auth", "oauth", "sso", "pricing", "plus", "inbox", "compose"}
)
_FIELD_CONSEQUENCES: dict[BrowserFieldKind, BrowserActionConsequence] = {
    BrowserFieldKind.PASSWORD: C.AUTHENTICATION_CHANGE,
    BrowserFieldKind.ONE_TIME_CODE: C.AUTHENTICATION_CHANGE,
    BrowserFieldKind.PAYMENT: C.PAYMENT,
    BrowserFieldKind.IDENTITY: C.SECURITY_CHANGE,
    BrowserFieldKind.EMAIL: C.SECURITY_CHANGE,
    BrowserFieldKind.TELEPHONE: C.SECURITY_CHANGE,
    BrowserFieldKind.FILE: C.FILE_TRANSFER,
}
# The runtime types only into an input or a text area, so never EDITABLE.
_TYPED_FIELDS = frozenset(
    {BrowserFieldKind.TEXT, BrowserFieldKind.SEARCH, BrowserFieldKind.MULTILINE}
)
# Never a choice or a select: an arrow key checks another radio in the group,
# or chooses another option, whose labels nobody classified. Select and check
# cover them instead.
_PRESSED_FIELDS = _TYPED_FIELDS | {BrowserFieldKind.NONE, BrowserFieldKind.EDITABLE}
# The one field kind each of select and check covers: the runtime selects only
# in a select, and checks only a native check box or radio.
_CHOSEN_FIELDS = {
    BrowserActionKind.SELECT: BrowserFieldKind.SELECT,
    BrowserActionKind.CHECK: BrowserFieldKind.CHOICE,
}
_UNCLICKABLE_FIELDS = frozenset(
    {
        BrowserFieldKind.PASSWORD,
        BrowserFieldKind.ONE_TIME_CODE,
        BrowserFieldKind.PAYMENT,
        BrowserFieldKind.IDENTITY,
        BrowserFieldKind.EMAIL,
        BrowserFieldKind.TELEPHONE,
        BrowserFieldKind.FILE,
        BrowserFieldKind.URL,
        BrowserFieldKind.OTHER,
    }
)
_NAVIGATING_KINDS = frozenset({BrowserActionKind.CLICK, BrowserActionKind.PRESS})
# Enter submits a form from a field or a button; Space activates a focused button.
_SUBMITTING_KEYS = frozenset({BrowserKey.ENTER, BrowserKey.SPACE})
# Coverage rule 8's per-action cap; a task grant's constraint carries the same.
MAXIMUM_COVERED_TEXT_CHARACTERS = 256
_CONSONANTS = frozenset("bcdfghjklmnpqrstvwxyz")


def _word_forms(word: str) -> frozenset[str]:
    """``word`` and its generated inflections (security review G4)."""

    forms = {word, *_IRREGULAR_FORMS.get(word, ())}
    if not word.isascii() or not word.isalpha():
        return frozenset(forms)
    forms.update(word + suffix for suffix in ("s", "es", "d", "ed", "ing", "er", "ers"))
    stem, last = word[:-1], word[-1]
    if last == "e":
        forms.update(stem + suffix for suffix in ("ing", "ed", "er"))
    if last == "y":
        forms.update(stem + suffix for suffix in ("ied", "ies"))
    if last in _CONSONANTS:
        forms.update(word + last + suffix for suffix in ("ed", "ing", "er"))
    return frozenset(forms)


_Phrase = tuple[frozenset[str], tuple[str, ...]]
_Category = tuple[BrowserActionConsequence, frozenset[str], tuple[_Phrase, ...]]


def _compile() -> tuple[_Category, ...]:
    categories = []
    for consequence, spec in _VOCABULARY:
        words: set[str] = set()
        phrases: list[_Phrase] = []
        entries = [entry.split() for entry in spec.split("|")]
        for tokens in entries[0:1]:
            for word in tokens:
                words.update(_word_forms(word))
        for tokens in entries[1:]:
            phrases.append((_word_forms(tokens[0]), tuple(tokens[1:])))
        categories.append((consequence, frozenset(words), tuple(phrases)))
    return tuple(categories)


# Generated once, at import, into a frozen lookup.
_CATEGORIES = _compile()
_CATEGORY_ORDER = tuple(consequence for consequence, _words, _phrases in _CATEGORIES)


# Letters that display like a Latin letter once case-folded and stripped of
# marks: Cyrillic, Greek and Armenian lookalikes, and Latin small capitals and
# IPA letters NFKC leaves alone, abridged from Unicode TR39's confusables, with
# the digits it confuses with letters. A capital that looks Latin can case-fold
# to a letter that looks like another one, so an ambiguous letter has a second
# reading.
_LOOKALIKES = str.maketrans(
    {
        # Cyrillic.
        "\u0430": "a",
        "\u0432": "b",
        "\u0441": "c",
        "\u0501": "d",
        "\u0435": "e",
        "\u04bb": "h",
        "\u043d": "h",
        "\u0456": "i",
        "\u0458": "j",
        "\u043a": "k",
        "\u04cf": "l",
        "\u043c": "m",
        "\u043f": "n",
        "\u043e": "o",
        "\u0440": "p",
        "\u051b": "q",
        "\u0455": "s",
        "\u0442": "t",
        "\u051d": "w",
        "\u0445": "x",
        "\u0443": "y",
        "\u04af": "y",
        "\u044c": "b",
        # Greek.
        "\u03b1": "a",
        "\u03b2": "b",
        "\u03b5": "e",
        "\u03b6": "z",
        "\u03b7": "h",
        "\u03b9": "i",
        "\u03ba": "k",
        "\u03bc": "m",
        "\u03bd": "n",
        "\u03bf": "o",
        "\u03c1": "p",
        "\u03c4": "t",
        "\u03c5": "y",
        "\u03c7": "x",
        "\u03b3": "y",
        "\u03c9": "w",
        "\u03f2": "c",
        "\u03f3": "j",
        # Armenian.
        "\u0585": "o",
        "\u057d": "u",
        "\u0578": "n",
        "\u0570": "h",
        "\u0581": "g",
        "\u0566": "q",
        # Latin small capitals and IPA letters.
        "\u1d00": "a",
        "\u0299": "b",
        "\u1d04": "c",
        "\u1d05": "d",
        "\u1d07": "e",
        "\ua730": "f",
        "\u0262": "g",
        "\u029c": "h",
        "\u026a": "i",
        "\u1d0a": "j",
        "\u1d0b": "k",
        "\u029f": "l",
        "\u1d0d": "m",
        "\u0274": "n",
        "\u1d0f": "o",
        "\u1d18": "p",
        "\u0280": "r",
        "\ua731": "s",
        "\u1d1b": "t",
        "\u1d1c": "u",
        "\u1d20": "v",
        "\u1d21": "w",
        "\u028f": "y",
        "\u1d22": "z",
        "\u0251": "a",
        "\u0261": "g",
        "\u0131": "i",
        "\u0237": "j",
        "\u0269": "i",
        "\u01c0": "l",
        # Digits.
        "0": "o",
        "1": "l",
    }
)
_LOOKALIKES_SECOND = str.maketrans(
    {"\u03b7": "n", "\u03bd": "v", "\u03bc": "u", "\u03c5": "u", "\u043f": "n"}
)
# The right-to-left override, and the controls that open and close an
# embedding or override, which it nests with.
_RIGHT_TO_LEFT_OVERRIDE = "\u202e"
_EMBEDDING_OPENERS = frozenset("\u202a\u202b\u202d\u202e")
_EMBEDDING_CLOSER = "\u202c"
_PARAGRAPH_ENDS = frozenset("\u000a\u000d\u2029\u0085")


def normalize_text(value: str) -> str:
    """The design's ``N(s)``: fold compatibility, case, format and marks away.

    NFKC; drop format characters (zero-width, soft hyphen, bidi marks) and
    turn controls into spaces; casefold; NFKD and drop combining marks; turn
    everything that is not a letter or a number into a space; collapse spaces.
    """

    text = unicodedata.normalize("NFKC", value)
    kept = []
    for character in text:
        category = unicodedata.category(character)
        if category == "Cf":
            continue
        kept.append(" " if category == "Cc" else character)
    text = unicodedata.normalize("NFKD", "".join(kept).casefold())
    text = "".join(character for character in text if unicodedata.category(character) != "Mn")
    text = "".join(
        character if unicodedata.category(character)[0] in "LN" else " " for character in text
    )
    return " ".join(text.split())


def _displayed_order(value: str) -> str:
    """``value`` with each right-to-left override shown as it displays.

    An override reverses everything after it, nested controls included, up
    to its closing control or the end of the paragraph; bidirectional controls
    themselves are dropped later by normalization.
    """

    shown: list[str] = []
    index = 0
    while index < len(value):
        if value[index] != _RIGHT_TO_LEFT_OVERRIDE:
            shown.append(value[index])
            index += 1
            continue
        depth, end = 1, index + 1
        while end < len(value) and value[end] not in _PARAGRAPH_ENDS:
            if value[end] in _EMBEDDING_OPENERS:
                depth += 1
            elif value[end] == _EMBEDDING_CLOSER:
                depth -= 1
                if depth == 0:
                    break
            end += 1
        shown.extend(reversed(value[index + 1 : end]))
        index = end + 1 if end < len(value) and depth == 0 else end
    return "".join(shown)


def _readings(value: str) -> frozenset[str]:
    """Every normalized way ``value`` can read: as written, as a right-to-left
    override displays it, and with lookalike letters read as Latin ones."""

    orders = {value}
    if _RIGHT_TO_LEFT_OVERRIDE in value:
        orders.add(_displayed_order(value))
    readings = set()
    for order in orders:
        text = normalize_text(order)
        readings.update(
            {
                text,
                text.translate(_LOOKALIKES),
                text.translate(_LOOKALIKES_SECOND).translate(_LOOKALIKES),
            }
        )
    return frozenset(readings - {""})


def _has_currency_symbol(value: str) -> bool:
    return any(
        unicodedata.category(character) == "Sc"
        for character in unicodedata.normalize("NFKC", value)
    )


def label_reads_as(text: str, other: str) -> bool:
    """Whether the classifier reads ``text`` exactly as it reads ``other``.

    It reads a label for its currency symbols, its normalized text and every
    reading of it, so a label that agrees on all three adds nothing beside the
    other: a consequence, the routine check and the unnamed check come out the
    same without it. Normalized text alone is not enough, since it drops a
    currency symbol and the order a right-to-left override displays.
    """

    if text == other:
        return True
    return (_has_currency_symbol(text), normalize_text(text), _readings(text)) == (
        _has_currency_symbol(other),
        normalize_text(other),
        _readings(other),
    )


def _descriptive(tokens: Sequence[str], index: int) -> bool:
    """Whether ``tokens[index]`` describes a record (ADR-0263): "updated"
    immediately before a month, or "report" immediately after a report type."""

    token = tokens[index]
    after = _DESCRIPTIVE_AFTER.get(token)
    if after is not None and index + 1 < len(tokens) and tokens[index + 1] in after:
        return True
    before = _DESCRIPTIVE_BEFORE.get(token)
    return before is not None and index > 0 and tokens[index - 1] in before


def _named_consequence(text: str) -> BrowserActionConsequence | None:
    """The first category whose vocabulary ``text`` hits, or a currency symbol."""

    if _has_currency_symbol(text):
        return C.PAYMENT
    readings = [reading.split() for reading in _readings(text)]
    for consequence, words, phrases in _CATEGORIES:
        for tokens in readings:
            if any(
                token in words and not _descriptive(tokens, index)
                for index, token in enumerate(tokens)
            ):
                return consequence
            for first_forms, rest in phrases:
                width = len(rest)
                for index, token in enumerate(tokens):
                    if (
                        token in first_forms
                        and tuple(tokens[index + 1 : index + 1 + width]) == rest
                    ):
                        return consequence
    return None


def path_is_within_prefix(path: str, path_prefix: str) -> bool:
    """Whether ``path`` is ``path_prefix`` or below it, on segment boundaries.

    The comparison is case-sensitive, and a path with a dot segment, written
    plainly or percent-encoded, is never within any prefix.
    """

    if any(unquote(segment) in {".", ".."} for segment in path.split("/")):
        return False
    return path == path_prefix or path.startswith(path_prefix + "/")


def segment_is_sensitive(segment: str) -> bool:
    """A path segment is sensitive when it hits the exclusion vocabulary, holds
    a currency symbol, or names an administrative, authentication, pricing or
    messaging area."""

    decoded = unquote(segment, errors="replace")
    if not _SENSITIVE_SEGMENTS.isdisjoint({decoded.casefold(), *_readings(decoded)}):
        return True
    return _named_consequence(decoded) is not None


def path_is_sensitive(path: str) -> bool:
    """Whether any non-empty segment of ``path`` is sensitive."""

    return any(segment_is_sensitive(segment) for segment in path.split("/") if segment)


def typed_text_allowed(value: str) -> bool:
    """Coverage rule 9: no address, URL, web host, four-digit run or credential shape."""

    text = unicodedata.normalize("NFKC", value)
    if "@" in text or "://" in text or "www." in text.casefold():
        return False
    run = 0
    for character in text:
        run = run + 1 if unicodedata.category(character) == "Nd" else 0
        if run >= 4:
            return False
    return CREDENTIAL_SHAPE.search(text) is None


def _label_texts(labels: Sequence[str], facts: BrowserElementFacts | None) -> list[str]:
    texts = list(labels)
    if facts is not None:
        texts.extend(facts.labels.values())
    return texts


def _targets(
    kind: BrowserActionKind, facts: BrowserElementFacts | None
) -> list[BrowserTargetFacts]:
    if facts is None or kind not in _NAVIGATING_KINDS:
        return []
    return [target for target in (facts.link_target, facts.form_target) if target is not None]


def classify_browser_action(
    *,
    kind: BrowserActionKind,
    role: str,
    labels: Sequence[str],
    facts: BrowserElementFacts | None,
    option_texts: Sequence[str],
) -> BrowserActionConsequence:
    """One action's consequence; the first matching rule wins.

    ``labels`` is every label text the caller has, and ``facts.labels`` joins
    it. The texts classified are those labels, the dialog name, every option
    text and, for a click or key press, each target's first path segment.
    """

    label_texts = _label_texts(labels, facts)
    texts: list[str] = [*label_texts, *option_texts]
    targets = _targets(kind, facts)
    if facts is not None:
        texts.append(facts.context_name)
        texts.extend(target.first_segment for target in targets if target.first_segment)
        field_consequence = _FIELD_CONSEQUENCES.get(facts.field_kind)
        if field_consequence is not None:
            return field_consequence
        if facts.download:
            return C.FILE_TRANSFER
    if role.strip().casefold() == "switch":
        return C.SECURITY_CHANGE
    if any(_has_currency_symbol(text) for text in texts):
        return C.PAYMENT
    named = [consequence for text in texts if (consequence := _named_consequence(text))]
    if named:
        return min(named, key=_CATEGORY_ORDER.index)
    if kind is BrowserActionKind.SCROLL:
        return C.ROUTINE
    if kind is BrowserActionKind.CLICK and role in {"button", "link"}:
        normalized = {normalize_text(text) for text in label_texts} - {""}
        if (
            len(normalized) == 1
            and normalized <= _ROUTINE_NAMES
            and not any(target.sensitive_path for target in targets)
        ):
            return C.ROUTINE
    return C.UNKNOWN


def _refused(consequence: BrowserActionConsequence, reason: str) -> BrowserCoverage:
    return BrowserCoverage(covered=False, consequence=consequence, reason=reason)


def _origin_of(url: str) -> str | None:
    try:
        return browser_origin(url)
    except ValueError:
        return None


def _target_inside(target: BrowserTargetFacts, path_prefix: str | None) -> bool:
    """Check a target against the origin fence and optional task-path restriction."""
    return (
        target.same_origin
        and (path_prefix is None or target.first_segment == path_prefix[1:])
        and not target.sensitive_path
    )


# These are views of card activity inside one authenticated SPA, not an
# exception for arbitrary /auth paths. The bank puts the view in its fragment.
def chase_card_activity(url: str) -> bool:
    parsed = urlsplit(url)
    return (
        _origin_of(url) == "https://secure.chase.com"
        and not parsed.query
        and parsed.path == "/web/auth/dashboard"
        and re.fullmatch(
            r"/dashboard/(?:summary(?:/details)?|transactions(?:/downloads)?)(?:/[0-9]+/CARD/BAC)?",
            parsed.fragment,
        )
        is not None
    )


_ACTIVITY_CONTROLS = {
    "see all transactions",
    "showing activity since last statement",
    "specific date range specific date range",
    "search",
    "activity previous selection including filters",
    "choose a date range choose a date range",
    "all transactions all transactions",
    "next",
    "previous",
}


def _activity_control(action: BrowserAction, role: str, labels: Sequence[str]) -> bool:
    if not labels:
        return False
    name = normalize_text(labels[0])
    if action.kind is BrowserActionKind.CLICK:
        return role in {"button", "link", "option"} and name in _ACTIVITY_CONTROLS
    if action.kind is not BrowserActionKind.TYPE or role != "textbox" or name not in {"from", "to"}:
        return False
    value = action.value or ""
    if not re.fullmatch(r"[0-9]{2}/[0-9]{2}/[0-9]{4}", value):
        return False
    try:
        datetime.strptime(value, "%m/%d/%Y")
    except ValueError:
        return False
    return True


_PAGE_BUTTONS = frozenset(
    {
        "next",
        "previous",
        "back",
        "first",
        "last",
        "next page",
        "previous page",
        "load more",
        "show more",
        "see more",
        "view more",
        "show all",
        "view all",
    }
)


def _read_navigation(
    kind: BrowserActionKind, role: str, *, label_texts: Sequence[str], facts: BrowserElementFacts
) -> bool:
    """A page-selected destination with no supplied text or form submission."""
    if (
        kind is not BrowserActionKind.CLICK
        or facts.field_kind is not BrowserFieldKind.NONE
        or facts.form_target is not None
        or facts.download
    ):
        return False
    if role in {"link", "tab"}:
        return True
    if role != "button":
        return False
    names = {normalize_text(label) for label in label_texts} - {""}
    return bool(names) and all(
        name in _PAGE_BUTTONS or re.fullmatch(r"(?:page )?[0-9]{1,6}", name) for name in names
    )


def _notebook_label(label: str) -> str:
    """Disambiguate nouns in a book selector, preserving the rest for classification."""
    title, byline, author = label.partition("By:")
    if not byline or not author.strip() or not title.strip() or "By:" in author:
        return label
    # An edition description cannot be an instruction to authorize something.
    # Keep the rest of the title, including any separate command, under review.
    title = re.sub(r"\bAuthori[zs]ed(?=\s+Edition\b)", "", title, flags=re.IGNORECASE)
    title = re.sub(r"(\S:\s+A\s+)Report(?=\s+on\s+\S)", r"\1", title)
    title = re.sub(r"(\S:\s+A\s+(?:[A-Za-z]+\s+)?)Account(?=\s+of\s+\S)", r"\1", title)
    title = re.sub(r"(\bAmong\s+)Friends(?=:)", r"\1", title)
    title = re.sub(r"(\([A-Za-z ]+ )Publishing(?=\)\s*$)", r"\1", title)
    author = re.sub(r"(^\s*|\band\s+)Bill(?=\s+[A-Z][a-z])", r"\1", author)
    return title + byline + author


def task_grant_coverage(
    *,
    action: BrowserAction,
    page_url: str,
    role: str,
    labels: Sequence[str],
    facts: BrowserElementFacts | None,
    option_texts: Sequence[str],
    origin: str,
    path_prefix: str | None,
    disabled: bool,
    card_activity: bool = False,
    navigation_only: bool = False,
) -> BrowserCoverage:
    """Whether a task grant for ``origin`` and ``path_prefix`` covers ``action``.

    Research authorization uses ``None`` for the prefix, retaining the same
    origin, sensitive-path and consequence exclusions across ordinary pages.
    ``card_activity`` is whether the approval itself was for the card activity
    page; only then do its read controls pass, so a page that moves there after
    an ordinary approval gains nothing.

    Rules run in the design's order and the first that fails names the reason.
    The worker and the isolated runtime run the same rules. ``disabled`` is
    whether the element is disabled, natively or through ARIA, which the
    runtime never acts on. On a page that has not changed, the worker covers
    nothing the runtime then refuses, so no grant use is spent on a refusal.
    """

    # ADR-0386. Only the navigation-only click on a Notebook selector can
    # use the book reading. Keep dialog and target facts intact.
    if (
        navigation_only
        and path_prefix is None
        and action.kind is BrowserActionKind.CLICK
        and role == "link"
        and page_url == "https://read.amazon.com/notebook"
        and facts is not None
        and facts.inert_link
    ):
        labels = [_notebook_label(label) for label in labels]
        facts = facts.model_copy(
            update={"labels": {key: _notebook_label(text) for key, text in facts.labels.items()}}
        )
    consequence = classify_browser_action(
        kind=action.kind, role=role, labels=labels, facts=facts, option_texts=option_texts
    )
    # A label source the facts could not carry whole may hide an excluded
    # word, so the worker refuses it before consuming a use (ADR-0129).
    if facts is None or facts.labels_truncated:
        return _refused(consequence, "facts_unavailable")
    if _origin_of(page_url) != origin:
        return _refused(consequence, "outside_origin")
    path = urlsplit(page_url).path
    if path_prefix is not None and not path_is_within_prefix(path, path_prefix):
        return _refused(consequence, "outside_prefix")
    activity = (
        card_activity
        and path_prefix is None
        and chase_card_activity(page_url)
        and _activity_control(action, role, labels)
    )
    if path_is_sensitive(path) and not activity:
        return _refused(consequence, "sensitive_path")
    kind = action.kind
    if kind is not BrowserActionKind.SCROLL and not any(
        normalize_text(text) for text in _label_texts(labels, facts)
    ):
        return _refused(consequence, "unnamed_element")
    if consequence not in {C.ROUTINE, C.UNKNOWN}:
        return _refused(consequence, f"excluded.{consequence.value}")
    if disabled:
        return _refused(consequence, "element_disabled")
    if navigation_only and not _read_navigation(
        kind, role, label_texts=_label_texts(labels, facts), facts=facts
    ):
        return _refused(consequence, "not_navigation")
    field = facts.field_kind
    field_covered = (
        (kind is BrowserActionKind.TYPE and field in _TYPED_FIELDS)
        or (kind in _CHOSEN_FIELDS and field is _CHOSEN_FIELDS[kind])
        or (kind is BrowserActionKind.PRESS and field in _PRESSED_FIELDS)
        or (kind is BrowserActionKind.CLICK and field not in _UNCLICKABLE_FIELDS)
        or kind is BrowserActionKind.SCROLL
    )
    if not field_covered:
        return _refused(consequence, "field_not_covered")
    if kind is BrowserActionKind.TYPE:
        value = action.value or ""
        if len(value) > MAXIMUM_COVERED_TEXT_CHARACTERS:
            return _refused(consequence, "text_too_long")
        if not (typed_text_allowed(value) or activity):
            return _refused(consequence, "text_not_covered")
    link = facts.link_target
    if (
        kind in _NAVIGATING_KINDS
        and link is not None
        and not (
            _target_inside(link, path_prefix)
            or (navigation_only and path_prefix is None and role == "link" and facts.inert_link)
            or (activity and link.same_origin and link.same_document_activity_link)
        )
    ):
        return _refused(consequence, "link_outside_prefix")
    # Any click may land on a submit button, whatever its role or its field
    # kind, so every click on an element with a form counts as a submission.
    form = facts.form_target
    submits = kind is BrowserActionKind.CLICK or (
        kind is BrowserActionKind.PRESS and action.key in _SUBMITTING_KEYS
    )
    if submits and form is not None and not _target_inside(form, path_prefix):
        return _refused(consequence, "form_outside_prefix")
    return BrowserCoverage(covered=True, consequence=consequence)


def standing_ceiling_coverage(
    *,
    action: BrowserAction,
    page_url: str,
    role: str,
    labels: Sequence[str],
    facts: BrowserElementFacts | None,
    option_texts: Sequence[str],
    origins: Sequence[str],
) -> BrowserCoverage:
    """A standing grant's ceiling: one of its origins, and a routine action.

    ``facts`` may be absent, because standing grants predate facts; every
    label the caller has must still read as the same routine word.
    """

    consequence = classify_browser_action(
        kind=action.kind, role=role, labels=labels, facts=facts, option_texts=option_texts
    )
    if _origin_of(page_url) not in set(origins):
        return _refused(consequence, "outside_origin")
    if (
        action.kind in _NAVIGATING_KINDS
        and facts is not None
        and facts.link_target is not None
        and not facts.link_target.same_origin
    ):
        # A link the runtime read leaves the origin, or an element it could
        # not bound may: the ceiling covers neither (ADR-0263).
        return _refused(consequence, "link_outside_origin")
    if consequence is not C.ROUTINE:
        return _refused(consequence, f"excluded.{consequence.value}")
    return BrowserCoverage(covered=True, consequence=consequence)


def _normalized_origins(origins: Iterable[str]) -> set[str]:
    normalized = set()
    for origin in origins:
        try:
            normalized.add(normalize_browser_origin(origin))
        except ValueError:
            continue
    return normalized


def dispatch_constraint_coverage(
    constraint: BrowserDispatchConstraint,
    *,
    action: BrowserAction,
    page_url: str,
    role: str,
    labels: Sequence[str],
    facts: BrowserElementFacts | None,
    option_texts: Sequence[str],
    runtime_origins: Sequence[str],
    now: datetime,
    disabled: bool,
) -> BrowserCoverage:
    """The isolated runtime's check of a grant-authorized act against the live page.

    The constraint only narrows: it must not have expired, its origins must be
    ones the runtime already allows, and the live page and element must pass
    the grant kind's coverage rules.
    """

    if now >= constraint.not_after:
        consequence = classify_browser_action(
            kind=action.kind, role=role, labels=labels, facts=facts, option_texts=option_texts
        )
        return _refused(consequence, "expired")
    if not set(constraint.origins) <= _normalized_origins(runtime_origins):
        consequence = classify_browser_action(
            kind=action.kind, role=role, labels=labels, facts=facts, option_texts=option_texts
        )
        return _refused(consequence, "outside_origin")
    if constraint.grant_kind == "follow" and constraint.follow_handle is not None:
        covered = exact_follow_control(
            constraint.follow_handle,
            action=action,
            page_url=page_url,
            role=role,
            labels=labels,
            facts=facts,
            disabled=disabled,
        )
        return BrowserCoverage(
            covered=covered,
            consequence=C.PUBLICATION,
            reason=None if covered else "different_follow_target",
        )
    if (
        constraint.grant_kind == "research"
        and constraint.card_activity_only
        and not chase_card_activity(page_url)
    ):
        return _refused(C.UNKNOWN, "sensitive_path")
    if constraint.grant_kind == "research" or (
        constraint.grant_kind == "task" and constraint.path_prefix is not None
    ):
        return task_grant_coverage(
            action=action,
            page_url=page_url,
            role=role,
            labels=labels,
            facts=facts,
            option_texts=option_texts,
            origin=constraint.origins[0],
            path_prefix=constraint.path_prefix,
            disabled=disabled,
            card_activity=constraint.card_activity_only,
            navigation_only=constraint.navigation_only,
        )
    if constraint.grant_kind == "request":
        return request_grant_coverage(
            action=action,
            page_url=page_url,
            role=role,
            labels=labels,
            facts=facts,
            option_texts=option_texts,
            origins=constraint.origins,
            disabled=disabled,
            free_text=constraint.free_text,
        )
    if constraint.grant_kind == "standing":
        return standing_ceiling_coverage(
            action=action,
            page_url=page_url,
            role=role,
            labels=labels,
            facts=facts,
            option_texts=option_texts,
            origins=constraint.origins,
        )
    consequence = classify_browser_action(
        kind=action.kind, role=role, labels=labels, facts=facts, option_texts=option_texts
    )
    return _refused(consequence, "outside_prefix")


# ADR-0302 decision 3: what a request grant may type after an outside read.
_SHORT_VALUE_CHARACTERS = 40
_SHORT_SEARCH_DIGITS = 4
_DATE_FORMATS = (
    "%m/%d/%Y",
    "%m/%d/%y",
    "%m-%d-%Y",
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%d.%m.%Y",
    "%b %d, %Y",
    "%B %d, %Y",
    "%b %d %Y",
    "%B %d %Y",
    "%d %b %Y",
    "%d %B %Y",
)
_AMOUNT = re.compile(
    r"[$\u20ac\u00a3]?-?(?:[0-9]{1,3}(?:,[0-9]{3}){0,2}|[0-9]{1,7})(?:\.[0-9]{1,2})?"
)
_SEARCH_PUNCTUATION = frozenset(" .,'-&")


def _calendar_date(text: str) -> bool:
    """Whether ``text`` is a real date in one of the accepted formats."""

    for pattern in _DATE_FORMATS:
        try:
            datetime.strptime(text, pattern)
        except ValueError:
            continue
        return True
    return False


def short_typed_value(value: str) -> bool:
    """A calendar date, an amount up to 9,999,999.99, or a short search.

    A search is at most 40 characters of letters, digits, spaces and
    ``.,'-&``, with at least one letter and at most four digits in all, so
    neither an address, a link, an account or card number nor a credential
    fits. Such values carry no more than a word of what a turn read.
    """

    text = unicodedata.normalize("NFKC", value).strip()
    if not text or len(text) > _SHORT_VALUE_CHARACTERS or text != " ".join(text.split()):
        return False
    if _calendar_date(text) or _AMOUNT.fullmatch(text) is not None:
        return True
    if not all(character.isalnum() or character in _SEARCH_PUNCTUATION for character in text):
        return False
    digits = sum(unicodedata.category(character) == "Nd" for character in text)
    return (
        digits <= _SHORT_SEARCH_DIGITS
        and any(character.isalpha() for character in text)
        and typed_text_allowed(re.sub(r"[0-9]", "", text))
        and CREDENTIAL_SHAPE.search(text) is None
    )


_UPLOAD_FORMS = frozenset(
    {
        "upload",
        "uploads",
        "uploaded",
        "uploading",
        "attach",
        "attaches",
        "attached",
        "attaching",
        "attachment",
        "attachments",
        "import",
        "imports",
        "imported",
        "importing",
    }
)


def _names_upload(texts: Sequence[str]) -> bool:
    """Whether any reading of any text names sending a file to the site."""

    return any(
        token in _UPLOAD_FORMS
        for text in texts
        for reading in _readings(text)
        for token in reading.split()
    )


def request_grant_coverage(
    *,
    action: BrowserAction,
    page_url: str,
    role: str,
    labels: Sequence[str],
    facts: BrowserElementFacts | None,
    option_texts: Sequence[str],
    origins: Sequence[str],
    disabled: bool,
    free_text: bool,
) -> BrowserCoverage:
    """Whether one request approval (ADR-0302) covers ``action``.

    Any page of the login's origins qualifies, whatever its path: a signed-in
    site keeps every view under one authenticated path, so the page path says
    nothing about the control. Routine and unknown controls and inbound
    downloads are covered; every other named consequence, a file input, any
    upload wording, a sensitive field and a link or form leaving the origin
    still ask. ``free_text`` is whether the turn made no outside read; without
    it only :func:`short_typed_value` text is covered. The worker and the
    isolated runtime run the same rules.
    """

    consequence = classify_browser_action(
        kind=action.kind, role=role, labels=labels, facts=facts, option_texts=option_texts
    )
    if facts is None or facts.labels_truncated:
        return _refused(consequence, "facts_unavailable")
    if _origin_of(page_url) not in _normalized_origins(origins):
        return _refused(consequence, "outside_origin")
    kind = action.kind
    label_texts = _label_texts(labels, facts)
    if kind is not BrowserActionKind.SCROLL and not any(
        normalize_text(text) for text in label_texts
    ):
        return _refused(consequence, "unnamed_element")
    if consequence not in {C.ROUTINE, C.UNKNOWN, C.FILE_TRANSFER}:
        return _refused(consequence, f"excluded.{consequence.value}")
    if consequence is C.FILE_TRANSFER and (
        facts.field_kind is BrowserFieldKind.FILE
        or _names_upload([*label_texts, *option_texts, facts.context_name])
    ):
        return _refused(consequence, "excluded.file_transfer")
    if disabled:
        return _refused(consequence, "element_disabled")
    field = facts.field_kind
    field_covered = (
        (kind is BrowserActionKind.TYPE and field in _TYPED_FIELDS)
        or (kind in _CHOSEN_FIELDS and field is _CHOSEN_FIELDS[kind])
        or (kind is BrowserActionKind.PRESS and field in _PRESSED_FIELDS)
        or (kind is BrowserActionKind.CLICK and field not in _UNCLICKABLE_FIELDS)
        or kind is BrowserActionKind.SCROLL
    )
    if not field_covered:
        return _refused(consequence, "field_not_covered")
    if kind is BrowserActionKind.TYPE:
        value = action.value or ""
        if len(value) > MAXIMUM_COVERED_TEXT_CHARACTERS:
            return _refused(consequence, "text_too_long")
        if not (short_typed_value(value) or (free_text and typed_text_allowed(value))):
            return _refused(consequence, "text_not_covered")
    link = facts.link_target
    if kind in _NAVIGATING_KINDS and link is not None and not link.same_origin:
        return _refused(consequence, "link_outside_origin")
    form = facts.form_target
    submits = kind is BrowserActionKind.CLICK or (
        kind is BrowserActionKind.PRESS and action.key in _SUBMITTING_KEYS
    )
    if submits and form is not None and not form.same_origin:
        return _refused(consequence, "form_outside_origin")
    return BrowserCoverage(covered=True, consequence=consequence)
