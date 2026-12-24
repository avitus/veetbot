# ADR-0389. Contained actions follow the owner's request

- Status: Proposed. On 2026-12-22 the owner asked for an end to repeated
  approvals of read-only work they had requested, across the whole
  application, and authorized implementation.
- Amends ADR-0342 decision 14, ADR-0363 and ADR-0386. The policy files, the
  trust overlay, `policy_version` and every gate are unchanged.

## Context

Production records from 2026-11-07 to 2026-12-22 show which cards the owner
had to answer. No tool classified as a read asked. The cards came from tools
that read but are not classified as reads, for three reasons.

- **Sandbox code after an outside read.** ADR-0342 decision 14 removed 60 of
  these cards, for `sandbox.run_code`. The same reason raised 10 cards for
  `sandbox.run_command` and 6 for `artifact.build`. The owner approved all 16.
- **Browser links after another tool had run.** ADR-0386 now covers these.
- **A chat that a schedule started.** Exemptions for the owner's own chat
  tested whether a schedule had started it, so a reply the owner typed in a
  briefing's chat had none. Decision 14 corrected that for scripts. Browser
  links, working files and canvas reads still asked there. On 2026-12-22 a
  reply in the X briefing's chat asked before opening a link on x.com.

Decision 14 also rests on the sandbox having no network, and nothing checked
that. An operator can allow destinations in `sandbox/limits.yaml`. A script
shaped by a page could then have sent what the turn read, without a card.

## Decision

1. **All sandbox code in the owner's own turn starts without a card.**
   Decision 14's authority covers `sandbox.run_command` and `artifact.build`
   as well as `sandbox.run_code`, under the same tests of run, chat and turn.
   All three run in the same kind of sandbox. A file that `artifact.build`
   attaches reaches only the owner's chat, as `artifact.export` already allows
   without a card.
2. **That authority exists only while the sandbox is offline.** It is composed
   when `egress.mode` is `deny`, the shipped value, and when the profile lets
   the owner resolve their own approvals. Otherwise the card remains, for
   scripts too. It no longer depends on `AGENT_CODE_MODE_ENABLED`, because two
   of the three tools do not.
3. **Who wrote the request decides, not who started the chat.** When the
   owner's own message opened the run, read from the run's seed event, a chat a
   schedule started counts as the owner's for browser navigation (ADR-0386),
   working files and MagicPath canvas reads (ADR-0363). For the last two, a
   later message that waits for its own run does not end this one's permission.
   - A run the schedule opened has a scheduler's seed and is not covered.
   - Inbound, device, email, refresh and delegated sessions are not covered.
   - Sends, calls, mailbox changes, record tables and job changes keep their
     earlier tests, including that a schedule did not start the chat.

Each call a script makes is still decided under its own trust. A write, a send
or a delete asks, and hard denials still win.

## Consequences

- A page the turn read can shape a command or a build the owner does not see
  first. Alone it can compute and use its sandbox's limits. Through the bridge
  a command can make the reads the agent could already make directly without a
  card. A web read can carry data in its address. That was already possible
  and this decision does not change it.
- In October 2026 the owner declined a sandbox exemption after web reads
  (ADR-0260). Decision 14 and this request replace that choice for the offline
  sandbox.
- Rollback: revert the change. No stored record changes shape.

## Verification

`tests/unit/test_script_request_grant.py` covers the three tools and who is
eligible. `tests/unit/test_code_mode_approval.py` shows the card returning when
the sandbox has a network, and a write inside a script still asking.
`tests/unit/test_owner_contained_actions.py` and
`tests/unit/test_browser_research_authorizer.py` cover the owner's reply in a
scheduled chat against the schedule's own run. No production run has exercised
it yet.
