"""Frozen, non-substitutable hardline policy evaluation."""

from __future__ import annotations

import ipaddress
import itertools
import posixpath
import re
import unicodedata
from collections.abc import Iterable, Iterator
from typing import Any
from urllib.parse import unquote, urlparse

from agent_core.domain.policies import HardlineRule, HardlineRuleKind, ProposedAction


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, nested in value.items():
            yield str(key)
            yield from _strings(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _strings(nested)


def _canonical_path(value: str) -> str:
    normalized = posixpath.normpath(value.replace("\\", "/"))
    if normalized.startswith("~/"):
        normalized = f"/home/{normalized.removeprefix('~/')}"
    if not normalized.startswith("/"):
        normalized = f"/{normalized}"
    return posixpath.normpath(normalized)


def _is_within(candidate: str, protected: str) -> bool:
    normalized = _canonical_path(candidate)
    target = _canonical_path(protected)
    return normalized == target or normalized.startswith(f"{target}/")


# One label of a numeric IPv4 host: hexadecimal after ``0x``, otherwise digits.
_NUMBER = re.compile(r"0[xX][0-9a-fA-F]*|[0-9]+")
_OCTAL = re.compile(r"0[0-7]+")
# A scheme and the slashes after it; a client may be handed a target without either.
_TARGET_PREFIX = re.compile(r"(?:[a-zA-Z][a-zA-Z0-9+.-]*:)?[/\\]*")
# No four-byte value has more significant digits than this in any base read here.
_MAX_DIGITS = 11
# What IDNA mapping does to a host beyond NFKC: the ideographic full stop is a
# label separator, and these characters (soft hyphen, zero-width space and
# joiners, word joiner, variation selectors) are dropped.
_IDNA_MAPPING = {
    0x3002: ".",
    **dict.fromkeys(
        (
            0x00AD,
            0x034F,
            *range(0x180B, 0x1810),
            *range(0x200B, 0x200E),
            *range(0x2060, 0x2065),
            *range(0xFE00, 0xFE10),
            0xFEFF,
            *range(0x1BCA0, 0x1BCA4),
            *range(0xE0100, 0xE01F0),
        )
    ),
}


def _label_readings(label: str) -> tuple[int, ...]:
    """Every number a resolver may read from one label of a numeric host."""
    if _NUMBER.fullmatch(label) is None:
        return ()
    hexadecimal = label[:2] in {"0x", "0X"}
    digits = (label[2:] if hexadecimal else label).lstrip("0") or "0"
    if len(digits) > _MAX_DIGITS:
        return ()
    if hexadecimal:
        return (int(digits, 16),)
    # ``inet_aton`` reads a leading zero as octal; other parsers ignore it.
    if _OCTAL.fullmatch(label) is not None:
        return (int(digits, 8), int(digits, 10))
    return (int(digits, 10),)


def _numeric_ipv4(host: str) -> Iterator[ipaddress.IPv4Address]:
    """Every IPv4 address a numeric host may resolve to; none for a DNS name.

    A resolver reads one to four dot-separated numbers, each decimal,
    hexadecimal or octal, the last filling the bytes the others leave, and a
    URL parser ignores one trailing dot: ``2852039166``, ``0xa9fea9fe``,
    ``169.254.43518`` and ``169.254.169.254.`` all name ``169.254.169.254``.
    A host with any label that is not a number is a name and yields nothing.
    """
    labels = host.split(".")
    if len(labels) > 1 and not labels[-1]:
        labels.pop()
    if len(labels) > 4:
        return
    for *leading, last in itertools.product(*map(_label_readings, labels)):
        if all(part <= 0xFF for part in leading) and last < 1 << 8 * (4 - len(leading)):
            packed = sum(part << 8 * (3 - index) for index, part in enumerate(leading))
            yield ipaddress.IPv4Address(packed + last)


def _addresses(host: str) -> Iterator[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Every address a client may reach for a host written as a literal."""
    # A URL parser decodes percent-escapes and folds full-width digits and
    # ideographic full stops before it decides whether a host is a number.
    folded = unicodedata.normalize("NFKC", unquote(host)).translate(_IDNA_MAPPING).strip()
    for spelling in dict.fromkeys((host, folded)):
        try:
            address = ipaddress.ip_address(spelling)
        except ValueError:
            yield from _numeric_ipv4(spelling)
            continue
        # An IPv4-mapped address reaches its IPv4 host, so it is checked as one.
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        yield address


def _hosts(value: str) -> Iterator[str]:
    """Each reading of the host an argument names.

    Raises ``ValueError`` when the argument carries an authority no parser can
    read, which leaves its destination unknown.
    """
    yield urlparse(value).hostname or value
    # A target may arrive without its scheme or slashes, and a browser ends the
    # host at a backslash, so the authority is read that way as well. Ordinary
    # text fails this reading without meaning anything.
    authority = _TARGET_PREFIX.sub("", value.strip(), count=1).replace("\\", "/")
    try:
        host = urlparse(f"//{authority}").hostname
    except ValueError:
        return
    if host:
        yield host


def hardline_matches(rule: HardlineRule, action: ProposedAction) -> bool:
    if action.side_effect not in rule.applies_to:
        return False
    values = tuple(_strings(action.arguments))
    if rule.kind is HardlineRuleKind.SIDE_EFFECT:
        return True
    if rule.kind is HardlineRuleKind.COMMAND_REGEX:
        return any(re.search(rule.pattern or r"(?!x)x", value) is not None for value in values)
    if rule.kind is HardlineRuleKind.PROTECTED_PATH:
        for value in values:
            normalized = _canonical_path(value)
            components = tuple(part for part in normalized.split("/") if part)
            for protected in rule.paths:
                if protected == ".env":
                    basename = components[-1] if components else ""
                    if basename == ".env" or (
                        basename.startswith(".env.") and basename != ".env.example"
                    ):
                        return True
                if _is_within(normalized, protected):
                    return True
                if protected == "~/.ssh" and ".ssh" in components:
                    return True
        return False
    if rule.kind is HardlineRuleKind.NETWORK_RANGE:
        networks = tuple(ipaddress.ip_network(cidr) for cidr in rule.cidrs)
        for value in values:
            try:
                hosts = tuple(_hosts(value))
            except ValueError:
                # A destination that cannot be read cannot be cleared: fail closed.
                return True
            for host in hosts:
                if any(address in network for address in _addresses(host) for network in networks):
                    return True
        return False
    if rule.kind is HardlineRuleKind.TRUST_FLOW:
        credential_shape = re.compile(
            r"(?:api[_-]?key|secret|password|token|bearer)\s*[:=]\s*\S+", re.I
        )
        return any(credential_shape.search(value) is not None for value in values)
    raise ValueError(f"unknown hardline rule kind {rule.kind!r}")
