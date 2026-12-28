# ADR-0396. Recover a stale MCP client registration on sign-in retry

- Status: Proposed
- Date: 2026-12-27
- Amends decision 5 of [ADR-0255](0255-owner-added-mcp-servers.md).

MagicPath rejected a previously working client ID at its authorization
page. No callback reached Veetbot. Retrying in Settings kept sending the
owner back with the same client ID.

When an owner starts sign-in for an owner-added server with no stored grant
and a previous attempt still awaiting its callback, register a fresh client.
This applies even after the ten-minute window expires. Closing the browser
without finishing looks the same and can also cost an extra registration.
Only an explicit sign-in starts recovery. Keep the existing registration
after an ordinary sign-out and when retrying with a working grant.

Save the replacement and fresh single-use state together under the row lock.
If the signed-out row changed during registration, discard the result. A
failed registration leaves the previous attempt intact. Once replaced, its
callback and any earlier exchange cannot install tokens. The owner must
still authorize access. The server, access setting and chat pins stay in
place. Operator bridges keep their own renewal flow.
