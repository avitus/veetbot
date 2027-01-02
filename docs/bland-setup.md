# Bland calling setup

The Milestone 27, Bland calling and public reception, implementation is disabled
by default in a new installation. The owner approved public
message-taking, answers from a reviewed public profile, outbound calls the
owner asks for or approves, and owner-visible transcripts and summaries. The
owner's production deployment has had calling active since 2026-09-17; a new
installation still needs its own number, profile, credentials and a live test
recipient.
This guide does not authorize a purchase, account change, publication or test call.

## Save the API key privately

From the repository, run this command with a new absolute path outside Git:

```bash
uv run python -m bland_mcp bootstrap --output-file /absolute/private/bland-api-key
```

The hidden prompt creates a mode-0600 file and refuses to overwrite an existing
file or symlink. Do not put the key in chat, shell arguments, source control or
the public profile. Set `BLAND_API_KEY_FILE` to that path in the application and
call worker environments. Inline `BLAND_API_KEY` is rejected.

On the production host, save the key in the existing traverse-only secret
directory, which is the path in the example environment:

```bash
sudo /opt/veetbot/current/.venv/bin/python -m bland_mcp bootstrap \
  --output-file /etc/veetbot/secrets/bland-api-key
```

The command creates a missing parent directory with mode 0700. The release
preflight cannot traverse such a directory (see
[the service roles](#separate-the-two-service-roles)).

Inspect the account's numbers in the Bland dashboard first. Do not buy a number
automatically. Confirm the selected number belongs to the same account as the
key and supports the required incoming and outgoing destinations. The account
label below is a local binding, not a provider credential or caller identity.

## Review the public configuration

Create `/etc/veetbot/bland-configuration.json` on the server after the owner has
chosen a number and public name. This example contains placeholders:

```json
{
  "version": 1,
  "account_id": "primary",
  "phone_number": "+14155550100",
  "public_name": "OWNER'S APPROVED PUBLIC NAME",
  "assistant_name": "Veetbot",
  "public_profile": "Take messages only. No additional public facts are approved.",
  "voice": "maya",
  "max_duration_minutes": 5,
  "webhook_url": "https://YOUR_API_HOST/webhooks/bland"
}
```

`public_name` names the owner; `assistant_name` names the voice assistant and
defaults to `Veetbot` when omitted. `voice` selects the provider voice independently.
For example, owner `Andy`, assistant `Willow` and voice `Willow` produce
“Hi, this is Willow, Andy's assistant.” Neither direction announces AI identity
or transcription unprompted; asked directly, the assistant confirms both
(ADR-0108). The same identity is included in approved outbound call instructions. Deploy a
release supporting `assistant_name` before adding the field; older releases
reject it. Upgrading to the explicit assistant identity changes the normalized
configuration revision, so obtain fresh approvals for any pending calls.

`max_duration_minutes` is at most 15 and defaults to 5. To run outbound calls
on a Bland V2 agent (ADR-0319), add both `agent_id` and `agent_version`, for
example `"agent_version": "1.0.0"`. Use the minted version number shown after
publishing; `production`, `latest` and other moving selectors are refused.
Before pinning, review that version at the provider: the owner's introduction,
a truthful answer when asked about AI identity or transcription, recipient
speaks first, recording off, and no tools, transfers, memory or knowledge
sources. Refuse a version that references any `{{env.KEY}}` variable: the
provider fills those in outside the version, so a later edit there would
change approved calls. Removing both fields restores the prompt-based outbound call. When the
number is attached to the agent, the generated inbound prompt below no longer
applies; read back the number's callback URL, recording and transfer fields
instead, and keep the callback pointed at Veetbot.

The file is a bounded, closed schema. Keep it writable only by the operator.
Its SHA-256 revision pins the outbound approval; restart the application and
workers after a reviewed change. Existing approvals using an old revision cannot
dispatch against a new profile. Never copy private persona, email, contacts,
memories or previous conversations into this file.

Generate the exact proposed inbound settings without network access:

```bash
uv run python scripts/prepare_bland_profile.py \
  --configuration-file /etc/veetbot/bland-configuration.json
```

Review the generated JSON before applying it through Bland's number settings or
the operator's authenticated `POST /v1/inbound/{phone_number}`. It includes the
owner's introduction, truthful answers when asked about AI identity or
transcription, the approved profile, message-taking instructions,
the configured `max_duration_minutes` ceiling, recording off and no tools,
transfers or dynamic context.
It explicitly clears pathway and memory references. A pathway can override the
prompt, so a prompt update alone is insufficient. Read back the number settings
and verify that every capability was actually cleared; a provider rejecting or
ignoring a clearing field blocks activation. Review any account-level memory or
persona attachment separately. Repeat the comparison after any provider change;
configuration drift must be reconciled before activation.
[Update number](https://docs.bland.ai/api-v1/post/inbound-number-update),
[Read number](https://docs.bland.ai/api-v1/get/inbound-number).

Confirm the actual plan's concurrency, rate, destination, usage and spending
controls. Veetbot reserves at most one outbound call. Inbound concurrency uses
the reviewed provider plan's limits; activation does not require reducing it to
one call at a time. Public incoming calls begin at Bland before any webhook
reaches Veetbot: local throttling cannot cap their spend. Verify provider-side
limits and busy behavior before enabling a public number. Do not assume that
this account has a particular plan or price.
[Agent Phone Plan](https://docs.bland.ai/platform/agent-phone-plan).

## Separate the two service roles

The application holds the private Bland credential for approved outbound tools.
The dedicated `veetbot-call` worker holds it for bounded result reconciliation
and termination. It has no owner API bearer or model credentials. Both calling
roles act for the owner tenant and principal but hold none of the owner's
scopes, so their environments leave `AUTH_SCOPES` empty. The separate
`veetbot-call-ingress` listener has only a webhook signing secret and receipt
database access. It verifies the raw bytes before parsing, queues only a call ID,
and listens at `127.0.0.1:8003`; the public proxy exposes only `/webhooks/bland`.
Neither role starts while its environment sets a model key (any `*_API_KEY`),
`VEETBOT_OPENAI_KEY`, `BROWSER_PROFILE_CONTROL_PLANE_CREDENTIAL_FILE` or
`SVP_CREDENTIAL_FILE`, and the
listener also refuses `BLAND_API_KEY_FILE`; remove the variable rather than
leaving it unread.

Provision the unprivileged Linux user/group `veetbot-call-ingress` before enabling
its unit. Never add it to the `veetbot` group, which can read the application
environment file. The listener must not be able to read that file. The signing
secret belongs to `veetbot-call-ingress` and the Bland API key to the
application's `veetbot` user; no other identity can read either. Keep the
secret in its own directory, `/etc/veetbot-call-ingress/`, rather than in the
application's secret directory. The reviewed public configuration may be
readable by both roles.

Release preflight runs as the unprivileged deploy identity, without sudo:
`veetbot` on the current host and `veetbot-deploy`, a member of the `veetbot`
group, in the [documented host model](deployment.md#one-time-host-preparation).
It reads both calling environment files, and inspects each credential with
`stat` and `getfacl` without opening it. Each calling environment file is
therefore owned by `root:veetbot` with mode 0640, like the application
environment. systemd reads the file as root before starting the unit, so the
listener needs no access to it. Every directory above a credential must let the
deploy identity traverse it: mode 0711 lets it reach the file without listing
the directory.

Install the host's `acl` package before enabling calling. Preflight requires
each credential to be a non-symlink regular file with mode 0600, the exact
service owner above, and only the base owner/group/other ACL entries.
Additional ACL entries are rejected, including currently masked grants.

Create distinct PostgreSQL login roles, with credentials set privately. Neither
role may own the tables, inherit privileged memberships, be a superuser, or have
`BYPASSRLS`, database/schema creation or unrelated table privileges. Apply the
normal migration as the migration operator, then provision these privileges:

| Role | Required access |
| --- | --- |
| `veetbot_call_ingress` | Schema usage; `SELECT` on `alembic_version`; `SELECT, INSERT, UPDATE` on `call_records`, restricted to receipt rows below |
| `veetbot_call` | Schema usage; `SELECT` on `alembic_version`, `memories`; `SELECT, INSERT, UPDATE` on `call_records`; `SELECT, UPDATE` on `sessions`, `events`, `tool_invocations`, `runs`, `session_history_items`, `recall_traces`, `artifacts`; `SELECT, DELETE` on `checkpoints`, `integrated_episodes`, `knowledge_documents`, `memory_revisions`; `SELECT, INSERT` on `notification_outbox` when call notifications are enabled |

The migration forces tenant RLS on call records. In addition, the migration
operator must restrict the ingress role to content-free receipts:

```sql
CREATE POLICY call_ingress_receipts_only ON call_records
  AS RESTRICTIVE FOR ALL TO veetbot_call_ingress
  USING (kind = 'receipt') WITH CHECK (kind = 'receipt');
```

Verify that the ingress role cannot read call rows, sessions, transcripts or
other tables, and that it cannot insert a non-receipt row. Verify the worker can
commit a call and notification atomically and can erase a call's derived copies.
Erasure locks the owner's conversations while it rewrites them, and PostgreSQL
allows that lock only with `UPDATE`, so the worker needs it on `sessions`.
`tests/integration/test_call_role_privileges_m27.py` runs the worker under
exactly these grants. The worker also needs the database `TEMPORARY` privilege
to keep source and dependency identifiers in transaction-local tables. Check
`has_database_privilege('veetbot_call', current_database(), 'TEMPORARY')`
when provisioning a database with hardened defaults.

Grants issued before 2026-10-20 lacked `UPDATE` on `sessions` and both
privileges on `memory_revisions`. Reconciliation on such a host fails once the
first call passes thirty days, and the call service journal repeats
`calling.reconciliation_failed`. Postgres logs `permission denied for table
sessions` at the same time. Add the missing grants as the migration operator:

```sql
GRANT UPDATE ON sessions TO veetbot_call;
GRANT SELECT, DELETE ON memory_revisions TO veetbot_call;
```
No sequence privileges are needed for the UUID/key-addressed calling writes.
Existing general maintenance removes expired artifact bytes; call erasure first
expires their records and removes knowledge derived from those artifacts.

Copy `deploy/veetbot-call.env.example` and
`deploy/veetbot-call-ingress.env.example` to their configured environment paths.
Use role-specific `DATABASE_URL` values. The owner tenant/principal, configuration
path and three calling flags must match the application environment. Do not copy
the full application environment into either role. Use the ingress-specific
secret directory for `BLAND_WEBHOOK_SECRET_FILE`. When scheduled calls are
wanted, also mirror `AGENT_CALL_ENABLED` and the non-secret
`BLAND_CONFIGURATION_FILE` path into `/etc/veetbot/veetbot-schedule.env`
(`deploy/veetbot-schedule.env.example` carries both): the scheduler derives a
call schedule's two calling scopes from `AGENT_CALL_ENABLED` and never reads
the Bland key (ADR-0213).

Write the webhook signing secret to
`/etc/veetbot-call-ingress/bland-webhook-secret` without echoing it or putting
it in a shell argument. Then apply the ownership and modes; the commands are
safe to rerun:

```bash
sudo chown root:veetbot /etc/veetbot/veetbot-call.env \
  /etc/veetbot/veetbot-call-ingress.env
sudo chmod 0640 /etc/veetbot/veetbot-call.env \
  /etc/veetbot/veetbot-call-ingress.env
sudo install -d -m 0711 /etc/veetbot/secrets
sudo install -d -m 0711 -o veetbot-call-ingress -g veetbot-call-ingress \
  /etc/veetbot-call-ingress
sudo chown veetbot:veetbot /etc/veetbot/secrets/bland-api-key
sudo chown veetbot-call-ingress:veetbot-call-ingress \
  /etc/veetbot-call-ingress/bland-webhook-secret
sudo chmod 0600 /etc/veetbot/secrets/bland-api-key \
  /etc/veetbot-call-ingress/bland-webhook-secret
sudo setfacl -b /etc/veetbot/secrets/bland-api-key \
  /etc/veetbot-call-ingress/bland-webhook-secret
```

`deploy/app/release.test.sh` replays these commands and releases as both deploy
identities, so change the two together. A host prepared under earlier
guidance can fail with `calling role environment is not readable by the deploy
user` or `calling role credential directory is not traversable by the deploy
user`. Earlier guidance left the environment files owned by their service with
mode 0600, and the credential directories at mode 0700. Rerun the commands
above. If a credential is kept elsewhere, give each directory above it mode
0711.

## Activate and verify

Keep all flags at zero until the reviewed number configuration, database roles,
secret ownership and provider-side admission limits are verified:

| Setting | Meaning |
| --- | --- |
| `AGENT_CALL_ENABLED=1` | Add the fixed Bland tool rosters, owner call API and reconciliation worker |
| `AGENT_CALL_INGRESS_ENABLED=1` | Add the separate signed callback listener and exact public proxy route |
| `AGENT_CALL_NOTIFICATIONS_ENABLED=1` | Enqueue `call_finished`; requires the existing notification API and delivery setup |
| `AGENT_CALL_RESULT_FOLLOW_UP_ENABLED=0` | Stop Chat from reporting a finished call in the conversation that placed it (default `1`, ADR-0325); the `call_finished` push is unaffected |
| `AGENT_CALL_OWNER_REQUESTS_ENABLED=0` | Require the approval card for the owner's own call requests (default `1`: with calling enabled, a call the owner asks for dials without a second confirmation, ADR-0213) |

Enabling the third flag touches all three environments. Each calling role
validates on its own, so the application environment and both calling role files
need `AGENT_CALL_NOTIFICATIONS_ENABLED=1`, and each calling role file also needs
`AGENT_NOTIFICATION_API_ENABLED=1` with `AGENT_NOTIFICATION_DISPATCH_ENABLED=1`,
which must always match each other. Those roles only enqueue: their push provider
stays disabled and the notification worker still delivers. Grant `veetbot_call`
`SELECT, INSERT` on `notification_outbox` before enabling, or its reconciliation
fails on the first finished call. A role whose environment fails validation exits
and its unit stops, so change the three files together and restart both calling
units with the application and worker units.

`call.read`, `call.cancel` and `call.delete` ship in the owner template
`deploy/veetbot.env.example` and are provisioned by every release (ADR-0149);
nothing to grant by hand. The model's Bland tools use separately installed MCP scopes. Incoming
callers receive none of these scopes. Notifications say only “New call result”
and contain call and notification IDs. Tapping one opens an authenticated result
sheet in Chat. The owner can also ask Chat to list or read retained calls.

Configure the account's separate webhook signing secret without rotating an
existing secret used by other integrations. The listener accepts only the
64-character lowercase hexadecimal SHA-256 HMAC in `X-Webhook-Signature` over
the exact raw HTTP body. Bland's example serializes JSON: prove the actual
delivered bytes against a private real fixture before enabling production
intake. Do not add an unsigned fallback or accept multiple signing conventions
without a reviewed change. Never save that secret or a real transcript in the
repository. [Webhook signing](https://docs.bland.ai/tutorials/webhook-signing).

Use the existing deployment procedure once separately authorized. A host whose
sudo contract predates calling support lacks the calling rules, so reinstall
`deploy/sudoers/veetbot-deploy` as [deployment](deployment.md#one-time-host-preparation)
describes before the first calling release. The release script validates
matching role bindings, grants the ingress user read access to the new release
and installs/restarts the optional units. It then fails unless each enabled
calling unit is still running without an automatic restart, so a unit that
cannot start fails the release. The proxy includes its call route only when the
active release enables ingress. Verify both units, HTTPS routing and release
identity.

### Roll back calling

Stop both calling units before switching releases. If the target predates
the outbound history check, keep `AGENT_CALL_ENABLED`,
`AGENT_CALL_INGRESS_ENABLED` and `AGENT_CALL_NOTIFICATIONS_ENABLED` at zero
in the applicable environments before starting that release. A rollback can
restart services, and the older dispatcher ignores a recorded history denial.

Before restoring calling, independently verify a successful read of outbound
history for the configured account and originating number with the credentials
the application and worker will actually use. Use the read-only list operation
with a one-call limit and require a valid response. A retry timestamp, local
call records and permission to submit calls do not establish read access.
If verification fails or is unavailable, leave calling disabled and follow
[the credential recovery steps](#recover-from-a-rejected-api-key). Never dial
to test access. Keep uncertain reservations until separately reconciled.

After the read succeeds, restore only the target's supported flags, units
and proxy configuration. Confirm the worker advances its outbound scan.

With an explicitly approved test recipient, verify one inbound call and one
outbound call. Confirm the greeting, the truthful answer when asked about AI
identity or transcription, voice quality, duration limit, exact-brief approval,
signed callback, summary, notification, deletion, no-answer behavior (a hang-up,
or the voicemail text the owner approved with the brief as `voicemail_message`)
and post-dispatch termination. A successful dispatch
means accepted, not answered. If its outcome is uncertain, reconciliation reads
provider history and never redials; keep the reservation until resolved.

Local transcripts and summaries expire after thirty days. Owner deletion also
redacts derived chat content, checkpoints, tool results and later generated
content in affected sessions; it preserves original owner messages. Active runs
must settle first. Other devices refresh their presentation on the next fetch.
Provider retention, recordings, external exports and backup retention remain
separate operational controls: local deletion does not claim deletion at Bland.

### Recover from a rejected API key

If Chat reports a rejected Bland key or the call worker logs
`calling.credential_rejected`, check the configured account and number. The
worker logs the first refusal in an outage and retries the read every minute.
Local call reads can still succeed while the provider refuses access.

1. Verify the key has call history and outbound access in the correct account.
   If a replacement is needed, use the hidden prompt above with a fresh path.
   Apply the service ownership, permissions and ACLs above. Update both
   `BLAND_API_KEY_FILE` bindings together and restart the application processes
   that load the key and the call worker during authorized maintenance.
   Leave the separate webhook signing secret alone.
2. Confirm a successful outbound scan. In the owner's `call_records` row with
   kind `cursor` and key `outbound`, the `credential_rejected` flag clears and
   the scan advances. A change to `retry_at` alone only proves an attempt.
3. If an earlier dispatch is still uncertain, check Bland's history and active
   queue for the same account and number. Match the invocation key against
   `metadata.veetbot_request_id` and let the worker reconcile a matching result.
   If nothing matches, obtain provider confirmation that no call is pending
   or active before an operator releases that specific reservation under the
   owner call lock. Preserve the original uncertain outcome. Never infer failure
   from a missing callback or replay the request. A new call needs a new request.

### Recovery after a retention worker OOM

A stopped, enabled worker can start on reboot. The release script also enables
and restarts the configured worker. Coordinate reboot and release activity
during containment. Leave signed ingress running so it can queue callbacks.
Deployment and worker activation each require the operator's approval.

In a disposable PostgreSQL sandbox, run
`VEETBOT_RETENTION_SCALE=1 uv run pytest -qs tests/integration/test_call_retention_bounds.py`
inside the Linux test container. The scale case seeds 19,426 owner sessions and
1,403,944 owner events. It disconnects the worker before the tombstone commits,
checks rollback, and measures expiry in a fresh worker with the restricted
call login. Process peak RSS includes Python startup. Fixture loading and the
separate PostgreSQL process are outside the worker timing.

On November 19, 2026, the Linux sandbox retry took 2.39 seconds and peaked
at 261,244 KiB RSS with 2,048 later paraphrases. The database cache was warm.
After the injected process exit, the original checkpoint, call and paraphrases
remained. The retry removed the derived copies, preserved the owner's message
and both foreign records, and left zero calls eligible on the following pass.
In a separate control using the eraser from release `41d5d29`, fetching just
the event rows increased RSS by 44.9 MiB for 20,000 synthetic 512-byte text
payloads and 182.4 MiB for 80,000. Full production payloads were never copied.

The transaction holds the owner's call advisory lock and session row locks
until the tombstone commits. Callback enqueue and session writers can wait, so
schedule the first production sweep when owner activity is low. PostgreSQL
keeps the affected identifiers. The worker streams typed call-read candidates
and processes derived payloads in pages of 64. A large individual payload can
still raise peak memory. On a shared host, consider a worker-only systemd
drop-in with `MemoryHigh=768M`, `MemoryMax=1G` and `RestartSec=60s` under
`[Service]`, and `StartLimitIntervalSec=1h` and `StartLimitBurst=3` under
`[Unit]`. Check headroom for provider subprocesses and monitor PostgreSQL
separately. A rate-limited worker needs operator attention while receipts queue.

For the approved first sweep, record the release identity, start time, restart
counter, host available memory and neighboring service latency. Check that
the eligible call becomes a content-free tombstone, its receipt becomes
inactive, and reconciliation advances. Watch worker cgroup peak, database
lock waits, Memverse and Mankunku latency, and kernel OOM messages through
the next reconciliation passes. If pressure returns or the worker restarts,
stop only `veetbot-call.service` and verify ingress and the API remain healthy.
Keep the worker held across any release rollback or reboot. The fix requires
no database migration. Preserve committed tombstones and queued receipts.

Milestone 27, Bland calling and public reception, remains in progress. Calling
is active in production and the signed post-call webhook has been verified
against the raw bytes. Still open are the provider-side admission and
account-attachment check in the Bland dashboard, the live approval-denial,
no-answer, post-dispatch cancellation and owner-deletion checks, and exact-head
review evidence. See the [canonical design](plan/bland-calling.md) and
[milestones](status/milestones.md).
