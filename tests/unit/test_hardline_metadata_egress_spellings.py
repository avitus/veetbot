"""The metadata-egress hardline rule reads a host the way a client resolves it.

policy-and-approvals.md, "Hardline rules": egress to link-local metadata
addresses is never bypassable. sandbox-isolation.md gives the reason the
address form matters: a check that reads an alternate spelling of
`169.254.169.254` as something else "is a check that passes the thing it exists
to stop". A resolver accepts one to four dot-separated numbers, each decimal,
hexadecimal or octal, with the last filling the remaining bytes; a URL parser
also ignores one trailing dot, decodes percent-escapes and folds full-width
digits and ideographic full stops. Every such spelling names the same host.

The layer fails closed: "a decision that cannot be classified is a denial, not
... an exception that some caller might catch". A target whose authority
cannot be parsed is therefore refused by the rule, not raised out of it.
"""

from __future__ import annotations

from uuid import UUID

import pytest

from agent_core.domain.policies import (
    ActionKind,
    ExecutionTarget,
    HardlineRule,
    IdempotencyClass,
    PolicyDecisionType,
    ProposedAction,
    RiskLevel,
    SideEffectClass,
    TrustLevel,
)
from agent_core.policy.engine import evaluate_deterministic
from agent_core.policy.hardline import hardline_matches
from agent_core.policy.loader import DEFAULT_RULESET
from tests.contract.support import NOW, RUN_ID, SESSION_ID, principal, run

METADATA = next(rule for rule in DEFAULT_RULESET.hardline if rule.id == "metadata_egress")
NETWORK_EFFECTS = (SideEffectClass.NETWORK_READ, SideEffectClass.SANDBOX_NETWORK)


def _action(effect: SideEffectClass, arguments: dict[str, object]) -> ProposedAction:
    return ProposedAction(
        kind=ActionKind.TOOL_CALL,
        action_id=UUID(int=44),
        tenant_id="tenant-a",
        session_id=SESSION_ID,
        run_id=RUN_ID,
        step_number=1,
        name="demo.fetch",
        version="1.0.0",
        summary="Evaluate a test action.",
        side_effect=effect,
        risk=RiskLevel.LOW,
        idempotency=IdempotencyClass.READ_ONLY,
        required_scopes=set(),
        arguments=arguments,
        normalized_arguments_hash="hash",
        argument_trust={},
        origin_trust=TrustLevel.USER,
        target=ExecutionTarget(kind="in_process", isolated=False, network_enabled=False),
        evaluated_at=NOW,
    )


def _blocked(rule: HardlineRule, target: str) -> set[bool]:
    return {hardline_matches(rule, _action(effect, {"url": target})) for effect in NETWORK_EFFECTS}


@pytest.mark.parametrize(
    "target",
    [
        # One number holding all four bytes: decimal, hexadecimal, octal.
        "http://2852039166/latest/meta-data",
        "http://0xa9fea9fe/",
        "http://0XA9FEA9FE/",
        "http://025177524776/",
        # Four numbers, each in another base.
        "http://0251.0376.0251.0376/",
        "http://0xa9.0xfe.0xa9.0xfe/",
        "http://169.0xfe.0251.254/",
        # Fewer than four numbers: the last fills the remaining bytes.
        "http://169.254.43518/",
        "http://169.16689662/",
        "http://169.254.1/",
        # The elastic container credential address, the same ways.
        "http://2852039170/",
        "http://169.254.0xaa02/",
        # A trailing dot, a port, and credentials name the same host.
        "http://169.254.169.254./",
        "http://2852039166./",
        "http://user:" + "word@2852039166:8080/x",
        # A leading zero read as decimal by the resolvers that do not read octal.
        "http://0169.0254.0169.0254/",
        # Forms a URL parser folds to digits and dots before resolving.
        "http://%31%36%39.254.169.254/",
        "http://169.254.169.254%2e/",
        "http://\uff11\uff16\uff19.\uff12\uff15\uff14.\uff11\uff16\uff19.\uff12\uff15\uff14/",
        "http://169\u3002254\u3002169\u3002254/",
        "http://169.254.169\u00ad.254/",
        "http://169.254.169.254\u200b/",
        "http://\uff10\uff38a9fea9fe/",
        # A browser reads a backslash as the end of the host.
        "http://169.254.169.254\\@example.com/",
        # No scheme, or a scheme without its slashes.
        "2852039166",
        "0xa9fea9fe",
        "169.254.169.254.",
        "169.254.169.254:80",
        "169.254.169.254/latest/meta-data",
        "//169.254.169.254/latest",
        "http:169.254.169.254",
        "[fe80::1]:8080",
        " http://169.254.169.254/ ",
        # IPv6 spellings of the same hosts.
        "http://[::ffff:a9fe:a9fe]/",
        "http://[0:0:0:0:0:ffff:169.254.169.254]/",
        "http://[fe80::1%25eth0]/",
    ],
)
def test_every_spelling_of_a_link_local_host_is_hardlined(target: str) -> None:
    assert _blocked(METADATA, target) == {True}


@pytest.mark.parametrize(
    "target",
    [
        # Names: a label that is not a number makes the host a DNS name.
        "https://example.com/",
        "https://1password.com/",
        "https://0x.org/",
        "https://123.example.com/",
        "https://deadbeef.io/",
        "https://0xa9fea9fe.example.com/",
        "https://2852039166.example.com/",
        "https://169.254.169.254.example.com/",
        "https://example.com/?next=2852039166",
        "https://example.com/169.254.169.254",
        # The same numeric forms of addresses outside the range.
        "http://167772161/",
        "http://0x7f000001/",
        "http://8.8.8.8./",
        "http://0251.0375.0251.0376/",
        "http://2851995647/",
        "http://2852061184/",
        "http://169.253.65535/",
        "http://[::ffff:10.0.0.1]/",
        "http://[2001:db8::a9fe:a9fe]/",
        # Two numbers: the second fills three bytes, so this is 169.0.0.254.
        "169.254",
        # Ordinary text and numbers an argument may carry.
        "what is the weather in Lisbon",
        "how do link-local addresses such as 169.254.169.254 work",
        "items[0] of the list",
        "2026",
        "42",
        "3.14",
        "v1.2.3",
        "",
    ],
)
def test_a_name_or_an_address_outside_the_range_is_not(target: str) -> None:
    assert _blocked(METADATA, target) == {False}


def test_the_rule_still_governs_only_its_declared_side_effects() -> None:
    for target in ("2852039166", "http://169.254.169.254./", "http://[x"):
        assert not hardline_matches(
            METADATA, _action(SideEffectClass.WORKSPACE_READ, {"path": target})
        )


@pytest.mark.parametrize(
    "target",
    [
        "http://[x",
        "http://a]b/",
        "//[TODO] not an address",
        "http://[::ffff:169.254.169.254",
        "http://169.254.169.254\uff0fx/",
    ],
)
def test_a_target_whose_authority_cannot_be_parsed_is_refused_not_raised(target: str) -> None:
    assert _blocked(METADATA, target) == {True}

    for effect in NETWORK_EFFECTS:
        decision = evaluate_deterministic(
            _action(effect, {"url": target}), principal(), run(), DEFAULT_RULESET
        )
        assert decision.decision is PolicyDecisionType.DENY
        assert decision.reason_code == "policy.hardline.metadata_egress"


def test_a_number_of_any_length_is_read_without_fault() -> None:
    assert _blocked(METADATA, "http://" + "9" * 5000 + "/") == {False}
    assert _blocked(METADATA, "http://" + "0" * 5000 + "2852039166/") == {True}
    assert _blocked(METADATA, "http://0x" + "0" * 5000 + "a9fea9fe/") == {True}
    assert _blocked(METADATA, "http://" + "0" * 5000 + "25177524776/") == {True}
