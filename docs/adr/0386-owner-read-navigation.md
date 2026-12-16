# ADR-0386. Keep navigation available during an owner's read-only request

- Status: Proposed. The owner authorized implementation on 2026-12-16.
- Amends ADRs 0129, 0209, 0263 and 0363. Section 33.1 keeps the default
  classification of browser actions. No new grant, policy version or gate.

## Context

A request to collect a series of records combined a private table read and
a sandbox script with browser navigation. Every link then asked for approval.
The browser-only rule prevented typing outside data into a page, but also
blocked clicks that supplied no data. Records showed why automatic research
stopped and omitted why the card offered only a single action.

## Decision

Carry the owner's research permission through verified reads on every
selected website. Use the executor's pinned classification of each tool
since the newest owner message. A read requires both read-only idempotency
and a pure, workspace-read or network-read effect. The code-mode script
wrapper can precede navigation because it passes its own policy check and
each nested call passes the ordinary tool pipeline. A script approval
grants no additional tool rights.

Keep the owner, interactive chat, scope, profile, policy and fresh-page
checks from ADR-0363. After mixed reads, allow only clicks on links, tabs
and recognized pagination or expansion buttons. Apply the same restriction
to a single anchor whose written and resolved target are the same literal
no-op (`javascript:void(0)`, its semicolon form or `javascript:;`).
The target retains its outside-origin classification for every other grant.
Opaque or compound targets and executable destinations get no exception.

Both worker and isolated browser check the control. The runtime additionally
blocks non-GET/HEAD routed requests, hyperlink pings and off-site or sensitive
fetch and XHR requests while the click runs and settles. Keep the document
fence and download refusal. No new authority covers typing, forms, sensitive
paths, uploads, payments or other identified consequences. Existing browser
request approvals keep their original scope and lifetime.

This is a conservative classification. A site can assign side effects to a
GET or schedule work after a click settles. No page signal proves server
behavior. Unknown buttons, incomplete evidence and unsupported targets keep
their approval checks. Preserve the reason a website request offer was
unavailable as a closed code on the private approval record.

## Verification and rollback

Exercise a 63-item collection, a tool read between pages, actual dispatch
counts and refusals for writes, private input and unsafe destinations. Check
the live browser against a selector with a POST handler and an executable
link. Setting `BROWSER_RESEARCH_ENABLED=0` disables research permission
and website request offers. Reverting this change restores the previous
browser-only rule.
