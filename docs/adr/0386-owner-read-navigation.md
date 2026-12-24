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
selected website, whatever other tools ran since the newest owner message.
Each of those tools, and each call nested in a script, passes its own policy
check. Neither a script approval nor this permission grants another tool any
right.

The first version, released on 2026-12-17, admitted only tools the executor
had pinned as reads, and the script wrapper. On 2026-12-22 the owner asked for
a collection to be read and saved. One `records.write_table` call, refused for
its arguments before it ran, then made every later link ask. Reading and
saving in turns is the ordinary shape of that request. The click needs no such
test: the page names the destination and the agent supplies no text, so an
earlier write adds nothing to what an earlier read already allowed. The
restriction on the click carries the protection.

Keep the owner, interactive chat, scope, profile, policy and fresh-page
checks from ADR-0363. After any other tool, allow only clicks on links, tabs
and recognized pagination or expansion buttons. Apply the same restriction
to a single anchor whose written and resolved target are the same literal
no-op (`javascript:void(0)`, its semicolon form or `javascript:;`).
The target retains its outside-origin classification for every other grant.
Opaque or compound targets and executable destinations get no exception.

Both worker and isolated browser check the control. The runtime additionally
blocks non-GET/HEAD routed requests, hyperlink pings and off-site or sensitive
fetch and XHR requests while the click runs and settles. It checks fetch and
XHR at the first URL and again at every redirect hop, because a route handler
never sees a hop: a hop inside the fence continues and any other is refused.
A cross-site or sandboxed frame can run in a process that check cannot reach,
so fetch and XHR from every embedded frame are refused during the click. An
embedded viewer that loads its content by script may stay empty after one.
A request keeps the fence it started under for all its hops, including one
answered after the click, and a request from before the click never meets that
click's fence. One browser remembers up to 4,096 such requests and refuses new
ones past that. The hop check starts with a browser's first such click, so
other browsing never depends on it; a click is refused if it cannot start. ADR-0300 card activity stays closed after an outside read and
never combines with this rule.
Keep the document fence and download refusal. No new authority covers typing, forms, sensitive
paths, uploads, payments or other identified consequences. Existing browser
request approvals keep their original scope and lifetime.

This is a conservative classification. A site can assign side effects to a
GET or schedule work after a click settles. No page signal proves server
behavior. Unknown buttons, incomplete evidence and unsupported targets keep
their approval checks. Preserve the reason a website request offer was
unavailable as a closed code on the private approval record. A research
refusal under the navigation-only rule keeps the code the previous release
gave the same action, `turn_not_browser_only` after a mixed read and
`link_outside_prefix` for an inert placeholder. That release rejects a record
whose reason it does not know, so a new code would leave pending approvals
unreadable and unexpired after a rollback. It ignores the new field.
The browser service sends the two new facts only to a worker that advertises
them, since an older worker discards every fact on a page that names one it
does not know. One of them says that the browser enforces this rule. Without it
the worker never sends the navigation-only constraint, which an older service
would reject, and the click keeps its ordinary approval.

## Verification and rollback

Exercise a 63-item collection, a tool read and a save between pages, actual dispatch
counts and refusals for writes, private input and unsafe destinations. Check
the live browser against a selector with a POST handler, an executable link
and fetch, XHR and embedded-frame requests that redirect to a sensitive path
or another site. Setting `BROWSER_RESEARCH_ENABLED=0` disables research permission
and website request offers. Reverting this change restores the previous
browser-only rule.
