---
title: Production Deployment
---

# Atomic DigitalOcean deployment

Veetbot deploys to one Ubuntu Droplet at `api.veetbot.com`. PostgreSQL, the API,
the interactive and asynchronous run workers, the maintenance worker, the
credential-free execution service, the browser-profile service, Docker with
gVisor, and Nginx share that host, with the optional schedule, notification,
surface, and calling roles when they are enabled. CircleCI packages the tested
`main` commit and promotes an immutable release below `/opt/veetbot/releases`.
The same pipeline publishes the complete MkDocs site at `docs.veetbot.com` from
a checksummed artifact tied to that release.

The production deployment scripts require the Ubuntu GNU userland: Bash, GNU
coreutils (including `mv -T` and `sha256sum`), GNU tar and findutils, and
util-linux `flock`. Local macOS deployment-script tests require the matching
Homebrew tools:

```bash
brew install coreutils gnu-tar findutils util-linux
```

The harness maps GNU tools including `gmv`, `gsha256sum`, `gstat`, `gtimeout`,
`gtar`, `gfind`, and the Homebrew
util-linux `flock` into the production command names during both fixture
creation and deployment. Privileged Nginx and systemd operations remain stubbed.

The flow adapts the useful deployment invariants from
[avitus/mankunku](https://github.com/avitus/mankunku) to Veetbot's Python and
systemd runtime. ADR-0048 records the differences and security boundary.

## Public website

The visitor-facing homepage and Google OAuth policy pages are a separate static
site defined under `website/`:

- `https://www.veetbot.com/`
- `https://www.veetbot.com/privacy`
- `https://www.veetbot.com/tos`

The source is a Next.js static export with no account system, analytics,
database, object storage, or Veetbot application credential. Run
`make website-install test-website` locally. CircleCI repeats that build in a
credential-free Node job and passes only the generated `website/out` tree to
release packaging.

The application, documentation, and website artifacts receive the same release
identity. The Nginx deployment validates and atomically promotes the website at
`/opt/veetbot/shared/website/current`; configuration validation or reload
failure restores both static-site pointers and the prior configuration. ADR-0084
records the boundary and rationale. A missing page on the website or the documentation site is answered with that site's own `404.html` and a 404 status.

## Semantic-index database prerequisite

ADR-0179 adds the rebuildable `memory_vectors` table and pgvector 0.8.7. The release
builds `veetbot-postgres:16-alpine-vector0.8.7` from `deploy/postgres.Dockerfile`
before restarting PostgreSQL or migrating. The entrypoint uses Alpine’s packaged
`gosu` to drop privileges to the database user. It retains the existing PostgreSQL 16
Alpine locale environment and volume path; it does not switch an existing volume
to the hosted CI image. Follow the existing backup and migration rehearsal before
production delivery. This schema and image change by itself activates no
provider, backfills no private memory and enables no recall; semantic retrieval
is activated separately, as described in
[Standing owner activation of semantic retrieval](#standing-owner-activation-of-semantic-retrieval-adr-0290).

## Release flow

```text
static + contract + integration + sandbox
                    |
                    v
          package tested commit
                    |
                    v
        SSH stage + checksum verify
                    |
                    v
 lock -> uv sync -> images -> PostgreSQL -> preflight -> migrate
                    |
                    v
 role and provider checks -> browser service -> current symlink + systemd restart
                    |
                    v
 release.sh: local release header + API contract probe
                    |
                    v
 CircleCI: public release header
```

Each release is named `YYYYMMDD-HHMMSS-<7-character-commit>`. The server:

1. takes `/opt/veetbot/shared/deploy.lock`;
2. refuses a timestamped release older than the currently active release;
3. installs a release-local `.venv` from `uv.lock` using a shared download
   cache, and compiles the bytecode of its dependencies and of `src`, because
   the units' read-only filesystem keeps Python from caching it at run time;
4. builds the PostgreSQL image above, `agent-core-sandbox:<release-id>`,
   `veetbot-cockpit-builder:<release-id>`,
   `veetbot-code-sandbox:<release-id>` (ADR-0281; the preflight requires it
   when `AGENT_CODE_TOOLS_ENABLED=1`, and it has no canary) and
   `veetbot-browser-profile-service:<release-id>`, then requires the builder to build
   a reference widget under runsc with no network, a read-only root and the
   sandbox's flags (the Cockpit canary, `docs/plan/cockpit.md`). It copies the
   board's content-addressed runtime out of the builder image into
   `$AGENT_ARTIFACT_ROOT/cockpit-runtime`, never rewriting an asset already
   there;
5. generates the staged owner scopes, validates service environments and checks
   active provider pins and preserved project catalogs on an existing installation;
6. starts PostgreSQL, runs production preflight, migrates to the pinned revision
   and verifies enabled database roles;
7. stops the run workers, rechecks provider pins and records the cutover checkpoint.
   It then reconciles the browser-profile service with the candidate image, switches
   `/opt/veetbot/current`, publishes the board's runtime manifest, tags the sandbox,
   builder and code sandbox images as `production`, and restarts the enabled units.
8. requires the local readiness probe to return
   `X-Veetbot-Release: <release-id>` within 180 one-second attempts
   (`VEETBOT_HEALTH_TIMEOUT_SECS`, since the API has needed more than a
   minute to bind), makes an authenticated request to the
   authoritative session index and model settings (up to five attempts two seconds apart
   when a request times out, cannot connect or returns a 5xx; any other answer is final),
   and requires every process to run from the promoted directory;
9. retains the five newest valid releases; and
10. retains the two newest timestamped `agent-core-sandbox`,
    `veetbot-cockpit-builder`, `veetbot-code-sandbox` and
    `veetbot-browser-profile-service` image
    tags and prunes build cache that
    no build has used for 48 hours.

The provider-pin checks enforce ADR-0119's requirement to drain runs before a
provider-registry change. They include queued, running, approval-waiting and
user-waiting runs across every tenant. A mismatch, malformed pin or failed
probe refuses promotion; the report names only run IDs. Finish or explicitly
cancel the listed runs on the current release, then retry deployment. Terminal
runs and queued runs that have not selected a provider do not block a release.
The second check runs with both pin-writing workers stopped, closing the race
with the first check. After a migration attempt, the previous workers restart
only if their own database-head check passes and any browser recovery succeeds.
Otherwise keep the workers stopped and retry the retained release as described below.
Install the updated `deploy/sudoers/veetbot-deploy` contract before the first
release using this guard; its two additional exact commands stop and restart
`veetbot-worker veetbot-async-worker`.

A run already stranded by an earlier registry change fails as
`model_permanent_error` with `ProviderPinUnavailableError` and asks the owner to
send a new message. It never substitutes the new registry or executes the
pending tool. The provider pin and approval history remain intact; a terminal
failed run is not automatically retried. Terminal checkpoints discard provider
continuation state even when failure precedes entry to the model loop.

Before step 3 compiled bytecode, every service start and every stdio MCP server
spawn compiled its imports from source. On the idle production host, importing
the CLI took 17.5 s of CPU from source and 8.4 s from bytecode, and a Gmail
server's module 4.1 s and 2.2 s. The API gives in-flight requests five seconds
when it is stopped, then cancels them; clients resume a cut run event stream
from `Last-Event-ID`.

Release pruning normally runs as the deployment identity, which also owns the
bytecode each release compiles. Older releases may contain service-owned Python
bytecode from deployments that predate the strict read-only systemd filesystem
policy. If direct removal of such a release fails,
the script retries with the just-built sandbox image as uid 0 in a one-shot,
network-disabled container. The container has a read-only root filesystem, only
the releases directory is mounted writable, and its fixed entrypoint removes
only the validated release name selected by the retention loop. This fallback
uses the deployment identity's existing Docker trust boundary; application
identities still receive no Docker access. Activation completes before retention.
If both removal methods fail, the deploy logs the directory and records its
release ID in `/opt/veetbot/shared/release-prune-pending`. Subsequent deployments
retry eligible directories and clear the list when retention succeeds.

Image retention runs only after every verification above has passed. For each
of the four repositories it sorts the `YYYYMMDD-HHMMSS-<revision>` tags newest
first and removes every tag after the second, which keeps the active release's
image and its predecessor, the manual rollback target. It never removes the tag
just released, a tag that `docker ps` reports a container running, or a tag
outside that pattern such as `production`, `local`, or `dev`. Each removal is
independent: a failure is logged as a warning and the release still succeeds,
so a rerun removes only what remains. The same step runs
`docker builder prune --all --force --filter until=48h`, which discards build
cache no build has touched in two days while keeping the dependency and
Chromium layers that consecutive builds share warm. The step prints
`docker system df` before and after so the CircleCI deployment log records the
reclaimed space. `VEETBOT_KEEP_IMAGES` overrides the tag count. The
`deploy/browser-profile-service.Dockerfile` installs dependencies and Chromium
above the application source so that only the final layers change between
releases; without that order each release snapshot repeats those layers and
the retained tags share nothing.

A successful server release returns control to CircleCI, which polls the public
TLS readiness endpoint until it reports the same release ID. Exhausting that
bounded public-probe budget fails the CircleCI job after promotion; it is not a
failure inside `deploy/app/release.sh`.

The optional Telegram and WhatsApp channels run in the separate surface role.
Use the [Telegram surface runbook](telegram-surface-runbook.md) for the bot,
token file, both environments, activation, pairing, live smoke, and rollback,
and the [WhatsApp integration runbook](whatsapp-integration-runbook.md) for the
Meta owner ceremony that adds the second channel; do not place channel
credentials in the application environment, which refuses to start with one.

A pre-promotion failure removes only its staged directory. A post-promotion
failure remains visible for diagnosis and manual rollback. Database migrations
are never downgraded automatically.

## Async worker slots

`veetbot-async-worker` runs one process per `worker.reserved_async_slots` in
`runtime/limits.yaml`, shipped as two (ADR-0295). The unit's `MainPID` is a small
supervisor: stopping the unit stops every slot, and a slot that exits restarts the
set after up to 55 seconds for the others to finish their runs. `systemctl status veetbot-async-worker` lists them, and each slot's runs carry its own
process ID in `lease_owner`. Lowering the value to 1 in a reviewed overlay under
`AGENT_CONFIG_DIR` and restarting the unit returns to one process, which frees
about 1 GB of memory, but a long scheduled run then holds up email refreshes.

## One-time host preparation

Inventory the shared Droplet before changing it:

```bash
sudo ss -ltnp
sudo systemctl --type=service --state=running
sudo docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Ports}}'
docker --version
docker compose version
nginx -v
uv --version
df -h
free -h
```

Confirm ports 8000 (API) and 8081 (browser-profile service; the committed Nginx
virtual host proxies to 8081, so keep `BROWSER_PROFILE_PORT` at its default) are
free, and 8002 and 8003 if the WhatsApp webhook or call ingress will be enabled.
Choose a free loopback PostgreSQL port, and record all
existing Docker containers. Reuse the existing Docker and Nginx installations;
do not replace services used by other applications on the Droplet.

Create separate deployment, application, and sandbox-execution identities plus
the persistent paths:

!!! warning "Current production host (verified 2026-09-03)"

    The Droplet was not provisioned with the separate `veetbot-deploy`
    identity below. CircleCI logs in as the `veetbot` service account: its key
    is in `/home/veetbot/.ssh/authorized_keys`, `veetbot` owns `/opt/veetbot`
    and `/opt/veetbot/shared/deploy.lock`, and the sudo contract is installed
    for `veetbot`. Because that account is also the `User=` of the API, worker,
    and maintenance units, it carries the deploy identity's Docker-group
    membership into every application process, which is the boundary ADR-0067
    decision 1 draws to keep application services away from the Docker socket.
    Until the host is reconciled, read every `veetbot-deploy` below as
    `veetbot` when operating the current Droplet, and treat "create the
    `veetbot-deploy` account, move the CircleCI key and sudo contract to it,
    and remove `veetbot` from the `docker` group" as the open operations item
    that restores the documented boundary. The account name is not visible to
    CI: `DEPLOY_USER` in the `veetbot-production` context selects it.

```bash
sudo useradd --system --create-home --shell /bin/bash veetbot-deploy
sudo useradd --system --no-create-home --shell /usr/sbin/nologin veetbot
sudo useradd --system --no-create-home --shell /usr/sbin/nologin veetbot-exec
sudo usermod -g veetbot veetbot-exec
sudo usermod -aG veetbot veetbot-deploy
sudo usermod -aG docker veetbot-deploy
sudo usermod -aG docker veetbot-exec
sudo mkdir -p \
  /opt/veetbot/releases \
  /opt/veetbot/shared/docs/releases \
  /opt/veetbot/shared/website/releases \
  /opt/veetbot/shared/uv-cache \
  /etc/veetbot \
  /var/lib/veetbot/artifacts
sudo chown -R veetbot-deploy:veetbot /opt/veetbot
sudo chown -R veetbot:veetbot /var/lib/veetbot
sudo chmod 0700 /var/lib/veetbot/artifacts
```

`veetbot-execution.service` also sets `DynamicUser=yes`. A fully prepared host
uses the static `veetbot-exec` account above; on an older host that does not yet
have it, systemd allocates the same dedicated service identity so the atomic
release can complete without temporarily running the execution service as an
application user.

The `veetbot-deploy` account owns `/opt/veetbot`, including the documentation
releases. Nginx and the application group receive read-only traversal through
the ordinary directory modes. The API and worker identities are not members of
the Docker group and their units expose no Docker socket; application services
have no Docker-socket access. Only the credential-free `veetbot-exec` execution
service receives Docker access at application runtime and owns sandbox
lifecycle. The separate deploy identity retains delivery-time Docker access
because the audited release contract builds and tags the release images, reconciles the
browser-profile service, and prunes stale release images and build cache. That
trusted operator
boundary is the explicit tradeoff in ADR-0067 decision 1; it is never an
application systemd identity. Consequently neither an application process nor
an application-launched container can modify the documentation release. On a
single host, workers reach the service at `/run/veetbot/execution.sock`. On a
multi-host deployment, move the service to the dedicated sandbox host described
by ADR-0008 and replace `/run/veetbot/execution.sock` with an authenticated
network transport while preserving the `ExecutionEnvironment` port.

The deploy key must log in as `veetbot-deploy`, so that account needs an executable
shell. Restrict that key in `authorized_keys` to the CircleCI source and disable
port, agent, and X11 forwarding. Install the committed sudo contract
`deploy/sudoers/veetbot-deploy` as `/etc/sudoers.d/veetbot-deploy` with mode
0440, replacing its placeholder user `deploy` with this account, and validate
with `visudo -c -f /etc/sudoers.d/veetbot-deploy`. The contract is the exact
union of the sudo commands `deploy/app/release.sh` and `deploy/nginx/deploy.sh`
invoke, and a repository test reconciles the scripts against it, so a script
gaining a sudo command without a rule fails CI rather than the production
release. The one exception is the optional recall handoff verifier, whose sudo
rules are installed with it
([recall-production-trial.md](recall-production-trial.md)). That authority is
effectively host administration; do not reuse the key for application clients
or interactive users.

Install stable `runsc` if it is not already registered. Preserve the existing
Docker configuration before the required daemon restart and verify all previous
containers afterward:

```bash
if sudo test -f /etc/docker/daemon.json; then
  sudo cp -a /etc/docker/daemon.json /etc/docker/daemon.json.before-runsc
fi
sudo runsc install
sudo systemctl restart docker
sudo docker info --format '{{json .Runtimes}}'
sudo docker ps
docker run --rm --runtime=runsc hello-world
```

Copy `deploy/veetbot.env.example` to `/etc/veetbot/veetbot.env`, replace every
`REQUIRED_` value, select the free PostgreSQL port in both locations, and add
`VEETBOT_OPENAI_KEY` for the shipped production `astra` policy. A reviewed
model-policy overlay may instead retarget `astra` to another configured
provider.

New production sessions default to `astra`, selecting OpenAI `gpt-6.3-astra`;
`flagship` and `fable` select Anthropic `claude-fable-5-1`, and `opus` selects
`claude-opus-5-5`. Existing sessions retain their recorded agent version and
model policy. `astra-6-2` is a retired chat choice that also selects
`gpt-6.3-astra`, so chats created on it continue (ADR-0379). `balanced`
explicitly selects `gpt-5.6-sol` (`gpt-5.6` alias).
The profiles use standard prices per million tokens. Astra and Opus were
verified on 2026-12-12 in the
[OpenAI model documentation](https://developers.openai.com/api/docs/models/gpt-6.3-astra)
and [Anthropic model documentation](https://platform.claude.com/docs/en/about-claude/pricing),
Fable on 2026-09-11 in its
[model page](https://platform.claude.com/docs/en/models/fable-5-1/overview):

| Model | Input | Cached input | Cache write | Output |
| --- | --- | --- | --- | --- |
| GPT-6.3 Astra | USD 8 | USD 0.40 | USD 10 | USD 40 |
| Claude Opus 5.5 | USD 4 | USD 0.20 | USD 5 | USD 20 |
| Claude Fable 5.1 | USD 10 | USD 0.25 | USD 12.50 | USD 50 |

Anthropic cache writes are priced at the adapter's default five-minute TTL.
Scheduled runs write their prefix for one hour (ADR-0132), priced at USD 8 for
Opus 5.5 and USD 20 for Fable 5.1.
Astra retains the 272,000-token window required by ADR-0039's single-tier
pricing rule, because OpenAI prices a larger request at a higher tier; Opus and
Fable use 1,000,000 tokens. All three allow up to 128,000 output tokens.

Changing these profiles changes the registry version. Drain active and
suspended runs before deploying: existing provider pins fail closed when
their registry version is unavailable. With People enabled (the default) and
no formation pin, provider-assisted memory selects `formation@11` without
reading evaluation evidence, in `auto` and in `required` mode (ADR-0101). The
evidenced policies apply only with People off or with
`AGENT_MEMORY_FORMATION_POLICY_PIN` naming `formation@8`, `formation@9` or
`formation@10`. They require evaluation evidence for the exact selected model
and model-policy name; the GPT-5.6 Sol artifacts do not authorize Astra or
Fable. Without matching evidence there, `auto` uses deterministic formation and
`required` refuses startup.

Memory formation deliberately remains on GPT-5.6 Sol while chat uses the new
defaults (ADR-0093). `formation.model_policy: balanced` in
`memory/profiles.yaml` independently selects that model, so `formation@11`
forms memories on it. For a pinned or People-off deployment the bundled
`formation@9` evidence still activates and `formation@10` remains its
evidenced fallback. An `AGENT_CONFIG_DIR` overlay may change that reference,
but the replacement still needs its own exact evidence. Selection audits name
both `chat_model_policy` and the memory `model_policy`. The memory evaluators'
`--model-policy astra` continues to evaluate Astra explicitly. Memory formation
remains active Milestone 21 work: audit scorer semantics and run a controlled
Sol/Astra comparison before changing this temporary choice.

To enable the initial Keenable comparison, add all three provider credentials
and route half of each capability to Keenable in that same root-owned file:

```text
WEB_SEARCH_PROVIDERS=tavily:50,keenable:50
WEB_FETCH_PROVIDERS=firecrawl:50,keenable:50
TAVILY_API_KEY=<production Tavily key>
FIRECRAWL_API_KEY=<production Firecrawl key>
KEENABLE_API_KEY=<production Keenable key>
```

Do not put the real values in `.env.example`, the production template, CircleCI
configuration, a commit, or a PR. The worker reads this environment when the
release restarts its systemd unit. Plural selector entries must be unique
positive integer percentages summing to 100. The legacy singular selectors
remain valid for one-provider deployments, and both capabilities stay disabled
when neither form enables them.

To enable image and video generation (ADR-0140), provision `TENSORSCALE_API_KEY`
in the API and worker environment. The `media.generate` and `artifact.write`
grants ship in `deploy/veetbot.env.example`, so every release provisions them
(ADR-0149); no host `AUTH_SCOPES` edit is needed. Doppler's development key
cache does not update the production root-owned environment file. Permit
SenseNova U1.5 and LTX-2.5 Fast (the adapter calls the vendor's
`ltx-2.5/fast` endpoint) on the key, restart the API and workers, and open a
new Chat: old sessions retain their pinned tool roster. No additional feature
flag is needed for generation. To upload reference pictures, enable
`AGENT_ATTACHMENT_UPLOADS_ENABLED=1`; `artifact.read` for input reads ships in
the template as well.
Version 1.1.0 accepts PNG/JPEG/WebP references from the same chat: up to eight
for image edits (20 MiB each, 64 MiB total), or first/last frames for video
(10 MiB each). Each approved call creates one PNG or MP4 attachment;
video duration is bounded to 5 or 10 seconds. External provider charges are
separate from language-model usage accounting. There are no automatic retries
for failures or timeouts, since the provider may already have charged. Keep
the credential out of sandbox and scheduler-only environments.

To enable the typed-judgment provider (ADR-0110), add its selector and key to
that same root-owned file:

```text
JUDGMENT_PROVIDER=typesafe
TYPESAFE_API_KEY=<production TypeSafe key>
```

The selector is the only switch: the key alone enables nothing, and the
selector alone enables no consumer. Each consumer has its own default-off knob
in its checked-in profile, such as `proposals.judgment_matching_enabled` in
`folders/profiles.yaml`. With the selector set and the key missing, the
services still start, log one `judgment_credential_missing` warning that names
the two variables, and every judgment call fails without dialing so each
consumer takes its deterministic fallback. Keep both variables out of
`/etc/veetbot/veetbot-schedule.env` and `/etc/veetbot/veetbot-notify.env`: those
workers refuse to start when their environment holds a provider key. The
adapter dials one fixed endpoint, `api.typesafe.ai` on port 443, and needs no
egress-policy entry.

The policy advisory layer (ADR-0111) has two switches, and they are not
equivalent. `AGENT_POLICY_ADVISORY_OBSERVE_ENABLED=1` in that same file consults
the advisor on allowed web searches, page fetches and browser navigations and
records what it would have escalated; no decision changes and `policy_version`
does not move. Enforcing is the policy-profile value `advisory.enabled: true`,
set in an operator overlay at `policy/default.yaml` under `AGENT_CONFIG_DIR`.
That changes `policy_version`: a pending approval whose re-evaluation is not an
allow is voided, and the bundled memory-formation, People and email-People
release evidence no longer matches the running composition. Default formation
(`formation@11`) reads no evidence and is unaffected; a deployment pinned to an
evidenced policy, or with People off, falls back to deterministic formation
until the evidence is regenerated on the new version. Observe first, read the
`policy_advisory_consulted` and `policy_advisory_abstained` log lines described
below (the `agent.policy.advisory.*` metrics carry the same counts where a
metrics exporter is configured), and enforce only when no approval is pending.

The client's model settings (ADR-0119) need `settings.read,settings.write`.
Deployment provisions both automatically and requires an authenticated HTTP
200 from `GET /v1/settings/models` before declaring success (ADR-0149).
The routes are always mounted. A saved chat model applies to new app chats;
the chat effort applies to later agent runs except typed email tasks, which
retain provider-default effort. The memory choice applies to later formation.

The template's `AUTH_SCOPES` is the reviewed owner permission set, including
optional Email, Persona, calling, media and delegation features. Every release
unions that set with the host's explicit grants, sorts and deduplicates it,
and writes only `AUTH_SCOPES` to the staged `.owner-scopes.env`. The API and
owner workers load it after the host environment; restricted service roles
never load it. Deployment does not rewrite `/etc/veetbot/veetbot.env` or copy
its credentials. Promotion activates the file with the release; rollback uses
the target's file, or the host grants for older targets without one.

Delegation (Milestone 13) is off until `AGENT_DELEGATION_ENABLED=1` in the
application environment; the `run.delegate` scope alone enables nothing. The
other default-off switches without a section of their own on this page are
`AGENT_TRAJECTORY_EXPORT_ENABLED` (governed trajectory export,
[events.md](events.md)), `AGENT_RUN_STEERING_ENABLED` (a follow-up joins the
working run, ADR-0324; turn it on once every device runs an Apple client that
supports it), `AGENT_MEMORY_API_ENABLED` (the `/v1/memories`
routes), `AGENT_PERSONA_API_ENABLED` (the persona routes),
`AGENT_THREAD_FOLDERS_API_ENABLED` (the chat-folder routes),
`AGENT_SKILL_AUTHORING_ENABLED` (offers `skill.manage` in general chat for owner-requested skill creation and revision),
`AGENT_SKILL_BACKGROUND_REVIEW_ENABLED` (background skill review, which needs
skill authoring on), `AGENT_CODE_TOOLS_ENABLED` (Veetbot reads the running
release's source, ADR-0281) and `AGENT_CODE_MODE_ENABLED` (code mode, ADR-0342);
`AGENT_SCHEDULE_DRAFTS_ENABLED` (plain-words schedule drafts) defaults to
`1`. Each takes effect for the API and the workers after a restart. Jobs
(`AGENT_JOBS_ENABLED`, [jobs.md](jobs.md)), Calendar (`AGENT_CALENDAR_ENABLED`,
[calendar-setup.md](calendar-setup.md)) and integration keys
(`AGENT_INTEGRATION_SECRETS_ENABLED`, [integration-keys.md](integration-keys.md))
have their own pages. So do the Email switches (`AGENT_EMAIL_MODE_ENABLED`,
`AGENT_EMAIL_UNSUBSCRIBE_ENABLED` and `AGENT_EMAIL_BACKGROUND_CHECKS_ENABLED`,
[Gmail integration runbook](gmail-integration-runbook.md)),
`AGENT_CALL_NOTIFICATIONS_ENABLED` ([bland-setup.md](bland-setup.md)) and
`AGENT_SURFACE_API_ENABLED`
([Telegram surface runbook](telegram-surface-runbook.md)).

With code mode on, the API and workers register `sandbox.run_code`, and new
chats are offered it in place of `sandbox.run_command`: a script in the run's
sandbox calls the chat's tools over the bridge, and each call still passes
policy and approval. Set the flag in `/etc/veetbot/veetbot.env` and restart
the API and the three workers. The schedule, surface, notify and call roles
never read it. Turning it on registers a new default agent version. Chats
and schedules that already exist keep the version they pinned; a schedule or
an inbound-surface chat made afterwards takes the new one. A scheduled run is
still offered no script tool, because it holds only the scopes its schedule
requests. `AGENT_SCHEDULE_SCRIPTS_ENABLED=1` in the same file lets
`schedule.create` request `sandbox.execute` and record the owner's approval
of the schedule's scripts (ADR-0342 decision 13). Before turning it on, add
`sandbox.execute` to `AUTH_SCOPES` in `/etc/veetbot/veetbot-schedule.env` and
restart `veetbot-schedule`: an occurrence whose schedule requests a scope the
schedule role does not hold is skipped. Every
release builds `agent-core-sandbox`, which carries the script runner, so no
image step is needed.

New platform scopes must be classified in `test_deployment_scopes.py` and
added to the template when owner-facing, so adding a feature cannot silently
omit its deployment grants. Feature flags, provider credentials, evidence gates,
policy and approvals still govern activation and use. Scopes are exact strings,
with no wildcard; unknown scopes stop startup. MCP scopes continue to derive
from account configuration. Removing a managed scope only from the host file
does not revoke it: a deliberately restricted owner deployment needs a reviewed
change to the template. When running owner CLI commands directly, source the
current `.owner-scopes.env` after the host environment if the file exists.

The surface role's own environment carries `surface.read` and
`surface.write`.

The host exports no metrics, so the service log answers whether these consumers
are running. Every long-running service writes JSON lines, one object per
event, with first-party events from `INFO` and every other logger from
`WARNING`:

```bash
sudo journalctl -u veetbot-api -u veetbot-worker -u veetbot-async-worker \
  --since '-1 hour' -o cat | grep policy_advisory
sudo journalctl -u veetbot-maintenance --since '-1 hour' -o cat | grep folder_proposal_pass
```

`policy_advisory_consulted` appears once per consultation with `tool`,
`verdict`, `enforced`, `signals` and `seconds`; a `verdict` other than
`abstain` is what enforcing would have sent for approval.
`policy_advisory_abstained` carries the `cause`: `timeout`, or a provider
reason code such as `judgment.auth_failed` or `judgment.payment_required`, the
latter meaning the vendor account has no credits. `folder_proposal_pass`
appears once per pass: `judgment_requests` above zero with
`judgment_fallback_used` false and `judgment_error_class` null is a working
matcher, and `judgment_matched` counts the conversations it proposed to file.
None of these lines carries a query, a URL, a title, or a probability.

Run `docker compose ls` before the first automated release. If an existing
Veetbot PostgreSQL container was created under a Compose project name other than
`veetbot`, set `COMPOSE_PROJECT_NAME` to that exact existing name. Changing it
silently selects a different named volume and therefore an empty database.

```bash
sudo chown root:veetbot /etc/veetbot/veetbot.env
sudo chmod 0640 /etc/veetbot/veetbot.env
```

When scheduled runs are enabled, separately copy
`deploy/veetbot-schedule.env.example` to
`/etc/veetbot/veetbot-schedule.env`, fill its required database and identity
values, and protect it with the same ownership and mode. The schedule unit never
loads the shared environment because that file contains API, model-provider,
web-provider, and browser-profile credentials that the scheduler must not see.
If Gmail is enabled, mirror `AGENT_EMAIL_ENABLED=1` into this schedule
environment. For named accounts also mirror the non-secret
`GMAIL_ACCOUNTS_FILE` path; for legacy single-account configuration leave that
path empty. Do not copy any `GMAIL_*_CREDENTIAL_FILE` variable. The schedule
loader reads the manifest's account ids to derive current Gmail scopes but
never opens the referenced OAuth credential documents.
The schedule environment mirrors these application flags, and the release
preflight refuses a mismatch where it checks one: `AGENT_SCHEDULE_API_ENABLED`
and `AGENT_SCHEDULE_WORKER_ENABLED` (each `0` or `1` in the application
environment, which fails with "schedule API and worker flags must be enabled
or disabled together" when they differ); `AGENT_NOTIFICATION_API_ENABLED` and
`AGENT_NOTIFICATION_DISPATCH_ENABLED` ("schedule worker notification API and
dispatch flags must change together" and "schedule worker notification flags
must match the application notification flags"); `AGENT_COCKPIT_ENABLED`
("schedule worker AGENT_COCKPIT_ENABLED must match the application
environment"); `AGENT_SVP_ENABLED` ("schedule worker AGENT_SVP_ENABLED must
match the application environment", ADR-0291), never with
`SVP_CREDENTIAL_FILE`; `AGENT_CALENDAR_ENABLED` ("schedule worker
AGENT_CALENDAR_ENABLED must match the application environment",
[calendar-setup.md](calendar-setup.md)), never with a Calendar credential;
`AGENT_EMAIL_ENABLED` with `GMAIL_ACCOUNTS_FILE` as above; and
`AGENT_CALL_ENABLED` with the non-secret `BLAND_CONFIGURATION_FILE` path,
because the scheduler derives a schedule's calling scopes from
`AGENT_CALL_ENABLED` (ADR-0213). The template
`deploy/veetbot-schedule.env.example` carries every one of them.
The tenant-scoped database role must not have PostgreSQL `BYPASSRLS` authority:
schedule child-table isolation depends on the forced row-level-security policy
on `schedules` applying inside each child-policy lookup. Reserve `BYPASSRLS`
roles for explicit administration and never use one for API, worker, or
scheduler tenant access.

When notifications are enabled, copy `deploy/veetbot-notify.env.example` to
`/etc/veetbot/veetbot-notify.env`, replace its required database, identity and
APNs values, and protect it with the same ownership and mode. Set
`AGENT_NOTIFICATION_API_ENABLED` and `AGENT_NOTIFICATION_DISPATCH_ENABLED`
together in the application environment. The release refuses them when they
differ ("notification API and dispatch flags must be enabled or disabled
together") and refuses dispatch without that file ("notification worker
environment does not exist").

Provision the `veetbot_schedule` login independently with a generated password,
then grant only the tables its materialization transaction and schema-head check
use. The release runs `scripts/check_schedule_database_permissions.py` through
the protected schedule environment before promotion and refuses a role that is
administrative, inherits authority, can replicate or bypass row-level security,
can switch to any other role, is missing any privilege below, or has any other
effective table or column-level privilege on a table, view, materialized view or
foreign table in the `public` schema. The check is
an exact allowlist, including grants inherited from another role or `PUBLIC`,
rather than a presence-only checklist. Its privilege vocabulary intentionally
matches the deployed PostgreSQL 16 release; PostgreSQL 17's `MAINTAIN`
privilege is not accepted while production remains pinned to version 16. The
checker reads `server_version_num` from the connected server and fails before
the privilege comparison unless that server is PostgreSQL 16.

```sql
ALTER ROLE veetbot_schedule
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
-- Do not grant veetbot_schedule membership in any other role: NOINHERIT does
-- not prevent it from acquiring that role's authority with SET ROLE.
GRANT CONNECT ON DATABASE agent TO veetbot_schedule;
GRANT USAGE ON SCHEMA public TO veetbot_schedule;
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM veetbot_schedule;
GRANT SELECT ON
  agents,
  alembic_version,
  checkpoints,
  derived_event_keys,
  events,
  notification_outbox,
  process_events,
  projection_watermarks,
  runs,
  schedule_occurrences,
  schedule_revisions,
  schedules,
  session_history_items,
  sessions
TO veetbot_schedule;
GRANT INSERT ON
  checkpoints,
  derived_event_keys,
  events,
  notification_outbox,
  process_events,
  projection_watermarks,
  runs,
  schedule_occurrences,
  session_history_items,
  sessions
TO veetbot_schedule;
GRANT UPDATE ON
  projection_watermarks,
  runs,
  schedules,
  sessions
TO veetbot_schedule;
GRANT DELETE ON
  checkpoints,
  projection_watermarks,
  session_history_items
TO veetbot_schedule;
```

Run the revocation before reapplying the allowlist whenever this role is
repaired. If the validator still reports a surplus effective privilege, remove
the grant from the role membership, column grant, ownership, `PUBLIC`, or
default-privilege source that supplies it; revoking a direct table grant cannot
mask authority supplied by a different source.

The projection grants are part of checkpoint seeding, not optional reporting:
without them a due schedule can retry until its misfire window expires without
ever committing the session and run.

```bash
sudo chown root:veetbot /etc/veetbot/veetbot-schedule.env
sudo chmod 0640 /etc/veetbot/veetbot-schedule.env
```

Do not add `VEETBOT_RELEASE_ID` to that shared file. The release script writes
it, the fixed host-native execution-service socket, the code sandbox image
`AGENT_CODE_SANDBOX_IMAGE=veetbot-code-sandbox:production` (ADR-0281), and the two webhook-route
flags `AGENT_SURFACE_WHATSAPP_ENABLED` and `AGENT_CALL_INGRESS_ENABLED` (which
the `deploy-nginx` job reads to decide whether the `/webhooks/whatsapp` and
`/webhooks/bland` locations are rendered) to
`/opt/veetbot/current/.release.env`, which every credential-bearing application
unit loads after the shared environment. This release-local wiring lets an
existing host adopt the execution service without rewriting the protected
shared environment before the first compatible release.

When the Telegram surface is enabled, the surface role connects as its own
`veetbot_surface` login, never as the application login. The
[Telegram surface runbook](telegram-surface-runbook.md) gives the one command
that creates the login with a generated password, applies the allowlist below,
and writes it into `/etc/veetbot/veetbot-surface.env`; rerunning it rotates the
password. Whenever `AGENT_SURFACE_WORKER_ENABLED=1`, the release runs
`scripts/check_surface_database_permissions.py` through that environment before
promotion and applies the same exact-allowlist rules as the schedule login
above: no administrative attribute, no inherited or settable role, and no
effective table or column privilege in `public` beyond this list.

```sql
ALTER ROLE veetbot_surface
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
-- Do not grant veetbot_surface membership in any other role.
GRANT CONNECT ON DATABASE agent TO veetbot_surface;
GRANT USAGE ON SCHEMA public TO veetbot_surface;
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM veetbot_surface;
GRANT SELECT ON
  agents,
  alembic_version,
  approvals,
  checkpoints,
  delegations,
  derived_event_keys,
  devices,
  events,
  export_consent,
  notification_deliveries,
  notification_outbox,
  notification_run_receipts,
  process_events,
  projection_watermarks,
  run_pending_inputs,
  runs,
  session_history_items,
  sessions,
  surface_inbound_receipts,
  surface_pairing_codes,
  surface_pairings,
  surface_replies,
  surface_sender_lockouts,
  surface_sessions,
  tool_invocations
TO veetbot_surface;
GRANT INSERT ON
  checkpoints,
  derived_event_keys,
  devices,
  events,
  notification_deliveries,
  process_events,
  projection_watermarks,
  runs,
  session_history_items,
  sessions,
  surface_inbound_receipts,
  surface_pairings,
  surface_sender_lockouts,
  surface_sessions
TO veetbot_surface;
GRANT UPDATE ON
  approvals,
  delegations,
  devices,
  events,
  notification_outbox,
  projection_watermarks,
  runs,
  sessions,
  surface_inbound_receipts,
  surface_pairing_codes,
  surface_pairings,
  surface_replies,
  surface_sender_lockouts,
  surface_sessions,
  tool_invocations
TO veetbot_surface;
GRANT DELETE ON
  run_pending_inputs,
  surface_sender_lockouts
TO veetbot_surface;
```

The list was derived by running every surface path under a login holding only
these grants and then removing each grant in turn; every one is needed. The
surface integration test runs the same paths under it. Several UPDATE grants
are row locks rather than rewrites: `SELECT ... FOR UPDATE` on `events` and
`runs` serializes a message's history and run writes with People erasure, and
on `approvals`, `surface_pairing_codes`, `surface_replies`,
`notification_outbox`, and `tool_invocations` it takes the row being resolved or
claimed. The history projection grants are part of submitting a message to an
existing conversation, as they are for the scheduler. The role reads no memory,
People, email, knowledge, browser, or schedule table. Repair it as the schedule
login above: revoke, reapply, and remove any surplus the validator still
reports at its source.

### Browser profile service host prerequisites

Reviewed site/account definitions are optional (ADR-0175). Set
`BROWSER_PROFILE_VERIFICATION_FILE` in the host environment to an absolute
private JSON file, owned by uid 65532 with mode 0600 and no symlink. The
release validates that path before replacing containers and adds
`deploy/docker-compose.browser-verification.yml` after the production overlay.
Only the profile service receives this read-only file. The service rejects
oversized or invalid catalogs at startup. Empty or unset host configuration
keeps the existing differential verification; the overlay must then be omitted.
Catalogs contain account identities and profile bindings: keep them outside
Git, use synthetic identities in fixtures, and qualify both the authenticated
and empty-session page before activation. A valid saved session must pass
without a prompt; an expired or wrong-account session must stop before a lease
is issued. Changing a bind-mounted file or this setting requires container
recreation. Preserve the same overlay when manually recreating a configured
service. Rolling application units back does not replace the browser-service
container; an explicit browser-image rollback must preserve a catalog supported
by that image or disable the catalog deliberately before recreation. Workers
and the browser service share one lease contract (ADR-0387) with no
compatibility for an older peer: a rollback past the release that changed that
contract must restore both, since authenticated browsing fails while they
differ.

**Stalled browser saves.** A live checkpoint serializes with page work and
teardown (ADR-0393). Renewal waits up to two seconds for the checkpoint and
close answers within 25 seconds. Neither deadline cancels an admitted write.
If `browser_lease_close_stalled` reports the checkpoint phase, check the
profile service's storage and restore write progress. The profile stays
reserved to prevent an old write from overwriting a successor. Retry the
close after storage recovers. Repeated closes join the same operation.
The filesystem lock covers the entire profile store. A stalled save can
also delay validation and revocation for other logins on that store, even
before the revocation is recorded. Treat a timed-out revocation as
unconfirmed. Restore storage progress, retry revocation and verify the
revoked status. Keep the store lock and staging files intact.

**Apple client downgrade.** Before installing a build that predates
**Remember on this device**, close sign-in windows and use **Forget on this
device** for each remembered Kindle login. In **Settings → Website access**,
wait for confirmation that removal of remembered Kindle data is complete.
If removal is pending, close sign-in windows and relaunch the current
build to retry WebKit cleanup. Keep that build until removal is confirmed.
An older build cannot finish erasing a
detached store or offer Forget. If the device was downgraded with data
intact, run an updated build again to resume cleanup. Server rollback alone
does not clear device data.

The reviewed morning X briefing has a separate default-off application switch,
`BROWSER_FEED_WORKFLOW_ENABLED=1` (ADR-0176). Before enabling it in the application
environment shared by all roles, deploy matching application and browser-service
images and install the qualified private X account definition above. The pinned
observation tool must support version 1.8.0 article extraction; older pinned chats
retain ordinary execution. Confirm the existing schedule's complete instruction
still matches the reviewed catalog digest and its selected profile is the
qualified account. After activation, verify a real scheduled occurrence reports
observed personalized-feed evidence without scroll approvals. A feed that stays
empty must report insufficient evidence. Clearing the switch disables recipe
selection; an already suspended recipe fails closed instead of changing its
definition. No production schedule or profile is rewritten by deployment.

**Changing browser recipes.** Enabling or disabling `recheck_precondition`
([ADR-0390](adr/0390-recheck-browser-action-preconditions.md)) or
`recheck_branch` ([ADR-0391](adr/0391-recheck-browser-branches-before-actions.md))
changes the recipe digest. Runs started under the previous digest cannot
resume under the new one. The shipped catalog omits both fields.

Before enabling either check, changing a definition or rolling back workers,
stop new submissions for affected recipes, including scheduled submissions.
Let outstanding runs finish on the matching version, including runs waiting
for approval or sign-in. If the change cannot wait, cancel those runs and
check the outcome of any dispatched action before starting a replacement.
Upgrade all workers before enabling a check. Older workers reject even an
explicit false value. On rollback restore the target workers and matching
`runtime/browser-workflows.yaml` together. Never edit a checkpoint or
replay a potentially completed action to bypass a binding conflict.
Resume submissions once all workers use the intended catalog.

The browser service mounts `/tmp` as a 512 MiB, memory-backed filesystem with
`noexec,nosuid,nodev`, inside the container memory limit.
Playwright's Chromium places shared-memory files there. Device sign-in verifies
the supplied session against a second, signed-out browser concurrently; the
former 128 MiB mount filled during these loads and crashed the browser drivers.
Keep the two-browser capacity when changing container settings. Every hosted
browser is headed (ADR-0145): one used about 610 MiB and 181 processes and
threads on a light page, and a verification's two about 1.1 GiB and 370. The
service admits at most three browsers at once, and the container allows 3 GiB,
a gibibyte for each, and 1,024 processes; change the two together. The limit
is a ceiling, not a reservation: the host needs that much memory free beside
its other services.
The service still enforces one thirty-second deadline for verification,
including browser startup, page loading and session capture; a page load has
no shorter deadline.

A hosted browser asks the egress proxy for nothing on its own except one
connection to `accounts.google.com` as it starts (ADR-0146). The launch
switches that stop the rest are in the service's code, and the image carries
a Chromium managed policy for the one request no switch reaches. The switches
name Chromium features and repeat a list from Playwright. Hosted CI repeats
ADR-0146's measurement in the built image on x86_64 and arm64 whenever the
image, its limits, the Playwright version or the switches change, and release
packaging waits for it (ADR-0152). To measure locally before pushing, run
`make test-browser-image`.

The release script refuses to run until the browser-profile secrets exist,
even while `BROWSER_PROVIDER=disabled`, because the production compose file
always starts the hardened profile service and bind-mounts these paths
read-only. Provision them once:

```bash
umask 077
sudo install -d -m 0711 /etc/veetbot/secrets

# One token, two source files: the container refuses secrets it does not own
# (uid 65532), while systemd copies the deploy-owned control credential into
# each application unit's private credential directory.
credential="$(openssl rand -hex 32)"
printf '%s\n' "$credential" | sudo tee /etc/veetbot/secrets/browser-profile-service-auth >/dev/null
printf '%s\n' "$credential" | sudo tee /etc/veetbot/secrets/browser-control-plane-credential >/dev/null
unset credential
openssl rand -hex 32 | sudo tee /etc/veetbot/secrets/browser-profile-session-secret >/dev/null

# Keyring: the service does not generate keys; its mount is read-only.
sudo install -d -m 0700 /etc/veetbot/secrets/browser-profile-keys
openssl rand -base64 32 | sudo tee /etc/veetbot/secrets/browser-profile-keys/v1.key >/dev/null
printf 'v1\n' | sudo tee /etc/veetbot/secrets/browser-profile-keys/current >/dev/null

sudo chown 65532:65532 /etc/veetbot/secrets/browser-profile-service-auth \
  /etc/veetbot/secrets/browser-profile-session-secret
sudo chown -R 65532:65532 /etc/veetbot/secrets/browser-profile-keys
sudo chown veetbot-deploy:veetbot-deploy \
  /etc/veetbot/secrets/browser-control-plane-credential
sudo chmod 0600 /etc/veetbot/secrets/browser-profile-service-auth \
  /etc/veetbot/secrets/browser-profile-session-secret \
  /etc/veetbot/secrets/browser-control-plane-credential \
  /etc/veetbot/secrets/browser-profile-keys/v1.key \
  /etc/veetbot/secrets/browser-profile-keys/current
```

The service's fail-closed loader rejects any secret file with group or other
permission bits, a wrong owner, a symlink, or multi-line content; key files
must be base64 of exactly 32 bytes named `<version>.key`, with `current`
naming an existing version. The profile-service mount paths are in
`deploy/veetbot.env.example`. The application control credential is deliberately
absent from that shared environment: the checked-in application units use
systemd `LoadCredential`, while the deployment preflight reads the protected
source as `veetbot-deploy`.

The committed Nginx virtual hosts expect Let's Encrypt certificates at
`/etc/letsencrypt/live/api.veetbot.com/`,
`/etc/letsencrypt/live/browser.veetbot.com/`, and
`/etc/letsencrypt/live/docs.veetbot.com/`. The homepage certificate covering
both `veetbot.com` and `www.veetbot.com` lives under
`/etc/letsencrypt/live/veetbot.com/`. The Nginx installer changes only
Veetbot's `sites-available` and `sites-enabled` entries; it preserves other
virtual hosts.

Before merging a new static-host configuration to `main`:

1. Confirm that `docs.veetbot.com` resolves to the same address as
   `api.veetbot.com`. For the public website, the apex `A` record must target
   that address and `www` must be a CNAME to the apex. Wait for public
   resolution.
2. Provision the dedicated certificate at the exact path above. Prefer
   Certbot's DigitalOcean DNS plugin so issuance and renewal do not depend on a
   temporary HTTP virtual host. Keep its API token in a root-owned `0600`
   credentials file outside the repository and CircleCI.
3. Run `sudo nginx -t` without changing the existing production site.

The deployment deliberately does not bootstrap around a missing certificate:
strict Nginx validation must fail rather than publish a plaintext or
misidentified documentation endpoint.

The API virtual host keeps `client_max_body_size 1m` for every path except
the chat attachment upload (ADR-0120), whose location allows `33m` and
streams the body to the application unbuffered, and the Bland webhook, which
is lowered to `256k`. Activating attachments needs two changes together: set
`AGENT_ATTACHMENT_UPLOADS_ENABLED=1`, and let `deploy-nginx` publish the
location after the release. The `artifact.write` and `knowledge.write` grants
ship in `deploy/veetbot.env.example`, so every release provisions them
(ADR-0149); no host `AUTH_SCOPES` edit is needed.
Until the Nginx job lands, an upload above 1 MiB receives Nginx's own `413`.

The `browser.veetbot.com` virtual host keeps `client_max_body_size 64k`
except on two locations: the ADR-0148 browser-session image upload
(`/v1/browser-sessions:upload`, `7m`, streamed to the service unbuffered) and
the device sign-in handoff (ADR-0128). The handoff location allows `1m`,
streams the body to the browser-profile service unbuffered through an
in-memory buffer, so it is never written to disk, allows ten seconds between
body reads, and waits sixty seconds while the service verifies the session.
Every TLS server block allows only TLS 1.2 and 1.3. Like every Nginx change,
these reach production through `deploy-nginx` after the release. Once it has
run, check the handoff location from any machine:

```sh
head -c 70000 /dev/zero | tr '\0' ' ' | curl -s -o /dev/null -w '%{http_code}\n' -X POST -H 'Content-Type: application/json' --data-binary @- https://browser.veetbot.com/authentication/00000000-0000-0000-0000-000000000000/handoff
```

The 70,000-byte body is over the virtual host's 64 KiB and within the
handoff's 1 MiB, and the service refuses a missing capability before it reads
any body. So `401` means the location is live, `413` means Nginx still lacks
it, and `404` means the browser-profile service predates device sign-in. A
small body cannot tell these apart: both locations pass it and it gets `401`.
Then check the TLS floor:

```sh
openssl s_client -connect browser.veetbot.com:443 -servername browser.veetbot.com -tls1_1 -cipher 'DEFAULT@SECLEVEL=0' </dev/null 2>&1 | grep -Eo 'alert protocol version|Cipher is .*'
```

It should print `alert protocol version` and `Cipher is (NONE)`: the server
refused TLS 1.1. A cipher name after `Cipher is` means the server accepted
TLS 1.1 and the floor is missing. No output means the local `openssl` could
not offer TLS 1.1, so the check did not run. OpenSSL 3 offers it only with
the lowered security level above, and macOS's LibreSSL rejects that option,
so use OpenSSL 1.1 or later, such as Homebrew's `openssl@3`.

When a handoff answers `409 tool.browser.provider_unavailable`, the
browser-profile service's container log holds one line that says where the
verification stopped (ADR-0128, amendment of 2026-10-06), for example:

```text
WARNING agent_core.browser_control_plane.sessions device verification did not finish (with_session=settle) after 30.0 s
```

It names the load that stopped the verification and the stage it was in, then
the seconds since the loads were started; `docs/plan/browser-automation.md`
lists the stages. A time at the thirty-second deadline means the deadline
stopped the named loads, and a shorter one means the named stage failed. Match
the line to a handoff by the time of the `409` in Nginx's access log. The line
holds no identifier and nothing about the website or the session.

`BROWSER_PROFILE_DEVICE_SIGN_IN_ENABLED` (`true` when unset) turns device
sign-in off in the browser-profile service without a release. Remote sign-in
is unaffected. Compose reads it from `/etc/veetbot/veetbot.env` only when it
creates the container, so `docker restart` and `docker compose restart` keep
the old value: the container must be recreated. Run the complete block below
as root on the production host, in one shell. It sets the value, takes the
deployment lock, recreates the service from the current release's image with
the release's own Compose invocation, and confirms the container's value. Set
`value=true` instead to turn device sign-in back on.

```bash
set -euo pipefail
value=false
environment_file=/etc/veetbot/veetbot.env
if grep -q '^BROWSER_PROFILE_DEVICE_SIGN_IN_ENABLED=' "$environment_file"; then
  sed -i "s/^BROWSER_PROFILE_DEVICE_SIGN_IN_ENABLED=.*/BROWSER_PROFILE_DEVICE_SIGN_IN_ENABLED=$value/" \
    "$environment_file"
else
  printf 'BROWSER_PROFILE_DEVICE_SIGN_IN_ENABLED=%s\n' "$value" >>"$environment_file"
fi
exec 9>/opt/veetbot/shared/deploy.lock
flock -w 900 9
cd /opt/veetbot/current
set -a
. "$environment_file"
. ./.release.env
set +a
export BROWSER_PROFILE_SERVICE_IMAGE="veetbot-browser-profile-service:$VEETBOT_RELEASE_ID"
compose=(docker compose --env-file "$environment_file"
  --project-name "${COMPOSE_PROJECT_NAME:-veetbot}"
  -f docker-compose.yml -f deploy/docker-compose.production.yml)
if [[ -n "${BROWSER_PROFILE_VERIFICATION_FILE:-}" ]]; then
  compose+=(-f deploy/docker-compose.browser-verification.yml)
fi
"${compose[@]}" up -d --no-build --wait --wait-timeout 60 browser-profile-service
docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' \
  "$("${compose[@]}" ps -q browser-profile-service)" \
  | grep -Fx "BROWSER_PROFILE_DEVICE_SIGN_IN_ENABLED=$value"
exec 9>&-
```

Browser task grants (ADR-0129) are off until the owner turns them on, and
only after every device the owner uses runs a client build that understands
`approve_for_task`. The `browser.grant.read` and `browser.grant.write` grants
ship in `deploy/veetbot.env.example`, so every release provisions them
(ADR-0149); no host `AUTH_SCOPES` edit is needed. Turning the grants on takes
two changes together in `/etc/veetbot/veetbot.env`: set
`BROWSER_TASK_GRANT_SCOPES` optionally to initial exact site scopes (one
public-HTTPS origin and one path segment each, comma-separated; production
initially used `https://www.duolingo.com/lesson`), and set
`BROWSER_TASK_GRANTS_ENABLED=1`. Then restart the API and the workers. Both
settings require `BROWSER_PROVIDER=hosted`.

After the ADR-0141 migration, the enabled server seeds the owner's persisted
list only when no policy exists. Thereafter use **Settings → Website access →
Task approval websites** on any client to add or remove entries. Changes are
shared across clients and workers immediately; no deployment, environment
edit or restart is needed. Clearing the list persists an empty policy, so
restarts never repopulate it from the seed. Removing an entry ends its active
task permissions. Adding an entry enables a task offer; the owner still
approves each task. Unsetting the feature flag removes both management
routes and task-grant routes and offers.

## CircleCI setup

Generate a Veetbot-only Ed25519 deploy key on a protected operator machine:

```bash
umask 077
ssh-keygen -t ed25519 -N '' -f veetbot-circleci -C veetbot-circleci-production
ssh-keygen -lf veetbot-circleci.pub
```

Install only the public key for the `veetbot-deploy` account, using the restricted
`authorized_keys` options described above. Add the private key to the Veetbot
CircleCI project's SSH keys and do not add the Mankunku key or any personal key
to this project. The `deploy-app` and `deploy-nginx` jobs load one key, by the
SHA-256 fingerprint pinned under `add_ssh_keys` in `.circleci/config.yml`.
After generating or rotating the key, put the fingerprint `ssh-keygen -lf`
printed above into both jobs and into the matching assertion in
`tests/unit/test_toolchain.py`; until then the jobs cannot log in. Store and
rotate it independently from every other application on the Droplet.

Create a restricted CircleCI context named `veetbot-production` with:

| Variable | Value |
| --- | --- |
| `DEPLOY_HOST` | SSH hostname or IP for the Droplet |
| `DEPLOY_USER` | Dedicated deploy account, `veetbot-deploy` once provisioned; `veetbot` on the current host |
| `DEPLOY_KNOWN_HOSTS` | Pinned OpenSSH known-hosts record verified out of band |
| `DEPLOY_PORT` | Optional SSH port; defaults to `22` |
| `PRODUCTION_URL` | Optional public origin; defaults to `https://api.veetbot.com` |
| `DOCS_URL` | Optional docs origin; defaults to `https://docs.veetbot.com` |
| `WEBSITE_URL` | Optional website origin; defaults to `https://www.veetbot.com` |

Obtain the public host-key record from the server or provider console and verify
its fingerprint through a second trusted channel before placing it in the
context. Do not treat an unverified `ssh-keyscan` response as identity proof.

The context does not contain the API bearer token, database password, or model
provider keys. Those stay in the protected server environment. Restrict context
use to the repository and protected `main` branch.

### macOS TestFlight delivery

The `apple-testflight` job uses two Apple credential boundaries that are
deliberately separate from `veetbot-production`.

First, upload an active Apple distribution signing identity and the macOS App
Store provisioning profile for `com.veetbot.apple` to CircleCI's code-signing
store, then create a signing bundle named `veetbot-app-store`. The profile must
carry the production entitlements used by the Release target, including APNs.
CircleCI installs that identity and profile into its temporary managed
keychain. Do not add the installer identity to this bundle: CircleCI exposes
neither the keychain password nor the source PKCS#12, so `productbuild` cannot
receive non-interactive access to its private key.

The archive selects `Apple Distribution` for the app signature. For the
installer package, the job discovers the single installed
`3rd Party Mac Developer Installer` certificate and selects its SHA-1
fingerprint explicitly for `productbuild`. Keep those roles separate: the App
Store provisioning profile contains the app distribution certificate, not the
installer certificate.

Create a second restricted context named `veetbot-apple-signing` with:

| Variable | Value |
| --- | --- |
| `APPLE_INSTALLER_CERTIFICATE_BASE64` | Single-line base64 of a password-protected PKCS#12 containing the Mac Installer Distribution private key, leaf certificate, and Apple WWDR G3 intermediate |
| `APPLE_INSTALLER_CERTIFICATE_PASSWORD` | The strong, unique PKCS#12 password |

Restrict this context to the Veetbot project and the expression
`(pipeline.git.branch == "main" or pipeline.git.branch == "dev") and not
job.ssh.enabled and not (pipeline.config_source starts-with "api")`. The job
decodes the PKCS#12 under a mode-restricted temporary directory, imports it into
a fresh random-password keychain, grants only that imported key the
`apple-tool:`, `apple:`, and `codesign:` partitions, passes the exact keychain to
`productbuild`, and deletes both files on every exit. Keep the original private
key in the owner's protected credential store only if certificate recovery is
required; never place the PKCS#12, password, or decoded key in the repository,
a project variable, cache, workspace, artifact, or log.

The `apple-signing-smoke` job proves this complete signing path in the
requested `dev` pipeline that precedes a `dev`-to-`main` promotion (ADR-0107). It runs the same
repository-owned archive and package script as `apple-testflight`, including
the archived identity checks, application-signature verification,
`productbuild`, and `pkgutil` verification. It receives neither the
`veetbot-apple-testflight` context nor an App Store Connect API key, does not
invoke `altool`, persists no artifact, and therefore cannot publish its package.
It does receive `veetbot-apple-signing`, so access to `dev` and changes to the
CircleCI workflow are nevertheless release-signing security boundaries. Keep
`dev` restricted to trusted maintainers and require the smoke job to pass on the
exact `dev` revision proposed for `main`. Feature and hotfix branches cannot
receive this context, so their pull requests merge without the smoke, and
`apple-testflight` on `main` is the first run of the signing path for them.

ADR-0219 also selects the isolated `codex/recall-production-release` branch.
Before its ordinary requested pipeline, the operator must retain the original
context restrictions and admit only the final CodeRabbit-reviewed revision.
Preserve project/group restrictions and the SSH/API-configuration denials; add
and verify each replacement expression before removing its predecessor. Restore
the original expression after the attempt, including failure or cancellation,
and retain readbacks. The workflow branch selector alone grants no signing
access. This route does not require a push to `dev` or permit publication from
the release branch.

For PR #196, ADR-0252 applies the same temporary exact-commit procedure to
`codex/dreaming-candidate-evidence-release`. Restore the original restrictions
immediately after its signing attempt, including failure or cancellation.

Both one-time releases are finished: the recall release merged as PR #178 on
2026-10-19 and the dreaming evidence release as PR #196 on 2026-10-25. Neither
branch exists any longer, and the original restrictions apply.

Second, create a restricted context named `veetbot-apple-testflight` with:

| Variable | Value |
| --- | --- |
| `APP_STORE_CONNECT_API_KEY_ID` | Ten-character App Store Connect key identifier |
| `APP_STORE_CONNECT_ISSUER_ID` | App Store Connect issuer UUID |
| `APP_STORE_CONNECT_API_KEY_BASE64` | Base64 encoding of the downloaded `.p8` private key |

The non-secret Apple team identifier remains authoritative in the checked-in
Xcode project. The archive uses that Release build setting; do not duplicate
the identifier in the restricted context.

Encode the private key without creating another plaintext copy:

```bash
APP_STORE_CONNECT_API_KEY_ID=REPLACE_WITH_KEY_ID
base64 -i "AuthKey_${APP_STORE_CONNECT_API_KEY_ID}.p8" -o -
```

Paste that output as the context value. Add a CircleCI project restriction for
this repository to the context and restrict it to the protected `main` delivery
path. Treat the managed signing bundle, both Apple contexts, and any CircleCI
role that can reference or replace them as publication authority. The API key
needs only the App Store Connect role and resource access required to upload
Veetbot and manage its signing; it grants no server, model-provider, database,
or Veetbot API authority.
Keep the original `.p8` in the owner's protected credential store because App
Store Connect does not offer it for download a second time.

Before enabling the job, confirm that CircleCI's next `pipeline.number` is
greater than the latest accepted macOS TestFlight build number for the current
marketing version. Then configure the intended TestFlight group for automatic
distribution and enable automatic updates in TestFlight on each Mac. Once CI
owns the build counter, do not make a manual upload with a build number ahead of
that counter.

## Automatic delivery

A pipeline for any branch other than `main` starts no hosted workflow by
itself; such a branch is verified in full once, by a pipeline requested with
`run_verify: true` on the final head proposed for `main` (ADR-0107, ADR-0257,
`docs/plan/development-toolchain.md`). `main` is protected: nine verification
statuses are required checks (`static`, `contract`, `integration`, `sandbox`,
`apple`, `apple-ios`, `public-site`, and both browser-image instances), so a pull request cannot merge
until a requested run reports them green on its head commit; the owner retains
an admin override. Release packaging additionally requires `browser`, for ten
verification statuses in total; its absence from branch protection does not
waive the release gate. A requested `dev` pipeline also
runs the non-publishing Apple signing smoke described above; the isolated recall
release uses the exact-revision context admission in ADR-0219. On `main`, a
verification job other than `public-site` whose source tree already passed it,
normally in that requested run, reports success without rerunning; a merge
commit whose tree nothing verified is verified in full (ADR-0114). After all
ten release verification statuses pass:

- `public-site` installs the locked Node dependencies, builds, tests, and lints
  the static export and the Cockpit kit, builder and realm, and exposes only
  the website output to downstream packaging;
- `package-release` archives the exact tested commit, builds MkDocs in strict
  mode, stamps the website output, and records all three artifacts' SHA-256
  values;
- `deploy-app` stages the archive, verifies the checksum, and executes the
  locked server release; and
- `deploy-nginx` follows a successful application release, takes the same host
  lock, atomically promotes `/opt/veetbot/shared/docs/current` and
  `/opt/veetbot/shared/website/current`, and reconciles the versioned virtual
  hosts. If a newer pipeline has already promoted another
  application release, the older proxy job detects the release-identity
  mismatch, reports a distinct stale outcome, and exits without overwriting the
  newer sites or config. CircleCI skips that older job's documentation and
  website identity probes because the newer release remains authoritative; and
- `apple-testflight` follows a successful application release in a separate
  serial group, archives and verifies the macOS application with
  `pipeline.number` as its build number, creates the signed installer package
  directly with `productbuild`, verifies the package signature, and uploads it
  to App Store Connect with `altool` and progress logging. The upload is bound
  to fifteen minutes: `altool` retries a rejected upload part without limit
  while still logging, so CircleCI's no-output timeout never fires, and on
  2026-09-09 one such loop held the macOS runner for over forty minutes. A
  healthy upload finishes in about a minute; past the bound the step
  terminates `altool` and fails with exit 124, and a rerun is safe because
  Apple rejects a build number it has already accepted. This keeps signing
  and packaging separate from Apple API delivery.

Both deployment jobs use CircleCI's shared production serial group in addition
to the server lock. The release ID is created with the packaged artifact and
reused by failed-job reruns. Before switching the browser service, the deploy records its
predecessor, enabled services and records admission setting. An early failure
restores the selected predecessor’s browser image. Once the candidate is selected,
a change in admission settings or an unverifiable database head stops the run
workers and retains the checkpoint. Another release ID must wait for the named
interrupted release to finish. Before restarting services, a retry rechecks
the admitted artifact root, role environment paths, current credentials and database grants.
It reconciles the selected browser container without rebuilding. A changed
credential mount triggers recreation, including an inode replacement at the same path.
The manifest can switch only when all referenced assets exist in the admitted root.
A successful retry finishes activation, including
the runtime manifest, image tags, service restarts and local readiness checks.
Once those checks pass, a retry verifies the public identity without restarting services.
Rerun the workflow from failed to complete delivery of the documentation, website
and proxy configuration.

If a failure occurs before the application switch after migration has been
attempted, the release checks the outgoing interpreter's database head. The
candidate records migration and worker-stop intent on disk before each operation.
A retry holds the server lock across staging and activation, reuses the
original checksum-identified candidate, and checks the outgoing database head
again before recovery, even if the previous deploy process was interrupted. When
that check fails, the run workers stay stopped and the staged candidate is
retained. Keep other writers quiescent, restore database connectivity, inspect
the actual revision and rerun `deploy-app` for the same release to roll forward.
Restart the outgoing release only after its own `alembic current --check-heads`
succeeds against the serving database.

The Nginx installer stores the prior Veetbot configuration under
`/etc/nginx/veetbot-backups` on every run. It installs the candidate, runs
`nginx -t`, and reloads Nginx only when the rendered site file differs from the
installed one or the site is not enabled. An unchanged configuration is left in
place and Nginx is not reloaded, because the host's Nginx also serves other applications, and a
reload restarts their Passenger processes and drops their in-flight requests.
Documentation and website releases go live through their `current` symlinks
and need no reload. Validation or reload failure restores the prior file. So does a failure while installing the
candidate file or activating its symlink. `deploy/app/release.sh` requires the
local readiness header to identify the staged release and the authenticated
session-index route to respond successfully; after it returns, CircleCI polls
the public readiness endpoint for that exact identity. The Nginx job then
requires both `https://docs.veetbot.com/release.txt` and
`https://www.veetbot.com/release.txt` to return the same identity. A public
probe failure is therefore a post-promotion CircleCI failure boundary.
The release verifies every application process through its `/proc` working
directory. The execution service instead relies on its checked-in `ExecStart`,
the completed restart, and an active main PID because `DynamicUser=yes`
deliberately prevents the deploy identity from dereferencing that process's
`/proc` working directory. A post-promotion failure prints bounded systemd
status for each managed unit before reporting the manual rollback target.

The manual `live_manual` and nightly `live_nightly` workflows, which use the
`live-model` context, remain tests; they do not deploy.
The TestFlight upload job does not claim that Apple's asynchronous processing or
device installation has completed; verify those external states in App Store
Connect after the first automated delivery.

## Verification

After the first successful pipeline, verify the active revision and services.
`DEPLOY_USER` is the account CircleCI logs in as: `veetbot` on the current
host, `veetbot-deploy` once the host is reconciled:

```bash
DEPLOY_USER=veetbot
curl --fail --show-error --dump-header - --output /dev/null \
  https://api.veetbot.com/health/ready
curl --fail --show-error https://docs.veetbot.com/release.txt
curl --fail --show-error https://www.veetbot.com/release.txt
ssh "$DEPLOY_USER@api.veetbot.com" '
  set -eu
  app_release="$(readlink -f /opt/veetbot/current)"
  . "$app_release/.release.env"
  docs_release="$(readlink -f /opt/veetbot/shared/docs/current)"
  website_release="$(readlink -f /opt/veetbot/shared/website/current)"
  test "$(cat "$docs_release/release.txt")" = "$VEETBOT_RELEASE_ID"
  test "$(cat "$website_release/release.txt")" = "$VEETBOT_RELEASE_ID"
  printf "%s\n%s\n" "$docs_release" "$website_release"
'
ssh "$DEPLOY_USER@api.veetbot.com" \
  'systemctl is-active veetbot-execution veetbot-api veetbot-worker veetbot-async-worker veetbot-maintenance'
```

Then make an authenticated API request, submit a run, confirm the worker
completes it with a real provider, and run one generated-code task through
`runsc`. Reboot once and confirm PostgreSQL, Nginx, the execution service, and
all application units return.

## Mac folder access

Apply the database migrations and deploy the Mac client. Enable
`AGENT_DEVICE_FOLDER_ENABLED=1` and `AGENT_DEVICE_CHANNEL_ENABLED=1` in the
API and worker environment with notification API and dispatch enabled. SMS is
optional. Enabling folder support changes the compiled policy version. Verify
any provider-backed memory evidence pinned to that version before activation.

The owner shares up to eight folders on each Mac under **Settings → Folder
access → Choose folder…** (ADR-0406). A new folder starts with Read access; its
menu raises it to Write or Admin, or removes it. Verify Read with a listing,
then set one folder to Write and verify delivery with a new file and a
replacement. **Remove access** revokes that folder's grant on that Mac
immediately. The client keeps the
folder path and security-scoped bookmark on that Mac. Before a manual database
downgrade, remove folder access on each registered Mac and let it sync.
Downgrading the folder-permissions migration (`da730f2b9a41`) refuses while a
stored Mac read response remains ("Export and clear Mac read responses before
downgrade."); downgrading the earlier folder migration (`b4e8c1a7d924`)
refuses while a device still advertises a folder grant.
The previous binary requires the previous schema revision even when folder
access was never enabled. Use the manual rollback procedure below.
A Mac that reaches a server with folder access disabled or unsupported keeps
its local selection and registers for ordinary push notifications. Use **Retry
device registration** in Settings after the server enables folder access.

## The SMS capture ceremony

Milestone 24 ([device-channel-and-sms.md](plan/device-channel-and-sms.md)) lets
the owner's iPhone act as a Veetbot SMS channel: outbound texts ride the
system compose sheet, and inbound texts reach Veetbot only because the owner
wires a Shortcuts personal automation to the app's "Forward Message to
Veetbot" App Intent. Nothing enables this by default: the device channel
routes are mounted only with `AGENT_DEVICE_CHANNEL_ENABLED=1`, and the
`device.sms.send` capability and its tooling only when
`AGENT_DEVICE_SMS_ENABLED=1` is set as well. Set both in the application
environment and restart the API and both run workers before the ceremony;
without both, `POST /v1/devices/{device_id}/messages` and the SMS capability
do not exist. The owner then completes the
following one-time, per-device ceremony after the app is installed and paired
([apple-client.md](apple-client.md)), on the Milestone 18 bootstrap-ceremony
precedent (`plan/email-integration.md`, "Credentials and the bootstrap
ceremony"): a documented, owner-run, one-time setup step with its own
verification, rather than something CI or the server can perform for them.

1. Confirm prerequisites on the owner's iPhone: iOS 27.0 or later, the app's
   minimum (ADR-0211) — the Shortcuts "When I get a message" personal
   automation trigger itself needs only iOS 17;
   the device already paired to Veetbot and push-verified through
   `POST /v1/devices` and the authenticated
   `POST /v1/devices/{device_id}/test-notification` route; and, in the app's
   Settings under **SMS integration**, the **Send texts from this iPhone**
   toggle (`sms-integration.enabled`) turned on. That one toggle both opens the
   compose-sheet send path and adds `device.sms.send` to this device's
   registered capabilities — turning it off later removes the capability and
   the App Intent silently stops forwarding.
2. In the Shortcuts app: Automation tab → the add control → Create Personal
   Automation → "When I get a message" → set the automation to run
   immediately, not "Ask Before Running" (it must fire unattended) → add the
   "Forward Message to Veetbot" action → map the trigger's Sender variable to
   the action's Sender parameter and its Content variable to the action's
   Message parameter → finish and confirm the automation is enabled.
3. Verify end to end: from a second phone, send the owner's number a short,
   distinctive test text, then confirm capture actually happened —
   - In Shortcuts, open the automation's run history and confirm it ran
     without a logged failure. This is what catches iOS having silently
     disabled the automation before the message ever reached the app.
   - In Veetbot, confirm the standing SMS triage session shows the forwarded
     message (device-channel-and-sms.md, "SMS ingest," which routes each
     message into one standing session per device and channel): a new
     conversation is seeded, or the existing standing `(device, sms)` session
     continues, with content matching the test text sent rather than an
     empty or truncated body.

   Only a forwarded message with its real sender and body confirms, on this
   owner's specific iOS version, the design's two open questions: that the
   automation actually delivers both sender and body to the App Intent, and
   that the App Intent's Keychain read succeeds with the app backgrounded,
   which an immediately-run automation leaves it. Treat the ceremony as
   incomplete until this step passes.

Capture is deliberately best-effort, exactly as designed: iOS can silently
disable a personal automation with no notice to the owner or to Veetbot, and
the App Intent swallows every forwarding failure — the integration toggled
off, the device unresolved, a network error — into a silent no-op rather than
surfacing an error on the owner's phone. There is no retry and no alert when
a text is silently dropped; the only signal is the absence of the triage
session update step 3 above confirms. Re-run step 3 after an iOS upgrade, or
whenever inbound capture seems to have gone quiet, to confirm it is still
live. The send side has its own fragility: invocation expiry is judged
against the device's own clock, so a phone whose clock is materially fast
can silently expire a still-live request before the owner ever sees it.
And a result the app could not post to the server survives only in that
process's memory, so a crash or force-quit between the owner's Send tap
and a successful result post can re-present an already-sent message the
next time the app fetches, bounded by the server's five-minute invocation
expiry.

## Preserve project catalogs across a rollback

For a rollback from `f51e92b047c3` to its immediate predecessor
`87c6d4a82195`, a nonempty `veetbot_projects` schema can be parked in the
same database. This preserves imported catalogs and catalogs created in chat,
including their object identities, contents, grants and row policies. The old
release cannot serve project-table requests while the schema is parked.

This procedure applies only while the database is at `f51e92b047c3`. The
current head is `da730f2b9a41` (Mac folder permissions); take a release at
that head back to `f51e92b047c3` first, as
[Mac folder access](#mac-folder-access) describes. The catalog preflight
refuses any other pair of revisions.

1. In a dedicated Bash maintenance shell, acquire the deployment lock before
   stopping application or import writers. Use this same shell for the database
   steps and the manual rollback block below. Keep descriptor 9 open until
   the switch and its verification finish.

   ```bash
   set -euo pipefail
   exec 9>/opt/veetbot/shared/deploy.lock
   flock -w 900 9
   ```

   Save the complete Manual rollback Bash block below as `rollback.sh` in a
   private directory and set its `target_id` once. If migration committed
   before the candidate became current, set `target_id` to the still-selected
   predecessor and export `VEETBOT_ABANDON_RELEASE_ID` with the failed
   candidate's exact release ID. Its migration checkpoint must name the
   selected predecessor. From this locked shell run
   `VEETBOT_CATALOG_ROLLBACK_PREFLIGHT=1 bash ./rollback.sh` before stopping
   writers or changing the database. Continue only after it verifies the target
   release, website and documentation identities, target images, Cockpit runtime and interpreter,
   and the expected source and target revisions. Keep the verified artifacts
   and script in place throughout the operation. Stop independent writers,
   including import jobs, surface and calling services, and timers that can
   launch maintenance jobs. Record which ones to restart after verification.
   In the same locked shell run
   `VEETBOT_CATALOG_ROLLBACK_PREFLIGHT=prepare bash ./rollback.sh`.
   It stops the managed services and checks stored connector access and schedule
   revisions against the target's capabilities. Continue only on success. A
   refusal leaves the database unchanged and managed services stopped. Keep all
   writers stopped through parking, downgrade and the verified switch. Confirm
   `veetbot_projects_parked` is unused. Take and verify a
   current database backup that includes the catalogs. Preparation leaves the
   release pointers, browser container and deployment checkpoints in place.
   If the backup fails, keep writers stopped and repair the backup, or release
   the lock and retry the original unfinished candidate. For a previously
   healthy source, verify its unchanged revision and pointers before restarting
   the services stopped for backup. Record the catalog
   schema OID (`SELECT 'veetbot_projects'::regnamespace::oid`), its relation OIDs and the worker-role preflight from [Owner records](plan/owner-records.md).
2. The catalog release's migration role must own the populated schema and
   have CREATE on the database, or be a suitably privileged administrator.
   Confirm the checks pass as that role.

   ```sql
   SELECT pg_has_role(current_user, nspowner, 'USAGE') AS can_act_as_owner,
          has_database_privilege(current_database(), 'CREATE') AS can_create_schema
   FROM pg_namespace WHERE nspname = 'veetbot_projects';
   ```

   After verifying the backup, OIDs, privileges and recovery artifacts, run
   `VEETBOT_CATALOG_ROLLBACK_PREFLIGHT=quiesced bash ./rollback.sh` under the
   same lock. The runbook confirms that the catalog release supports a
   preserving downgrade, verifies writer quiescence, and admits the destination
   browser. If the browser refuses, repair the destination and retry.
   To return to the unfinished candidate while the original schema and revision
   remain intact, run the following from that candidate's directory in the
   locked shell with `candidate_id` set to its exact release ID.

   ```bash
   VEETBOT_RETRY_CATALOG_CANDIDATE=1 bash deploy/app/release.sh "$candidate_id"
   ```

   The retry checks the original application and public pointers, the migration
   checkpoint, live catalogs and actual database head. This works after browser
   admission and after a rolled-back database transaction.

3. Explicitly request the preserving downgrade when ready. This command
   revalidates the admitted browser, then runs the catalog release's Alembic
   downgrade to `87c6d4a82195`. PostgreSQL parks the original schema and
   changes the revision in the same transaction. A browser refusal leaves
   the database unchanged. A migration failure rolls back both changes.

   ```bash
   VEETBOT_PARK_AND_DOWNGRADE_CATALOGS=1 VEETBOT_CATALOG_ROLLBACK_PREFLIGHT=quiesced bash ./rollback.sh
   ```

   After an interruption, check the actual revision, schema names and recorded
   OIDs before proceeding. At `f51e92b047c3` with the original catalog active
   and no parked schema, rerun admission and the preserving downgrade, or hand
   control back to the original candidate. At `87c6d4a82195` with the original
   OIDs parked, continue with the destination switch.
   Run `bash ./rollback.sh` from the same shell to switch to the verified
   artifacts. Its lock acquisition reuses descriptor 9 and its normal schema
   check requires the committed target revision. If the switch refuses or is
   interrupted after the downgrade, keep all writers stopped, even when
   `current` still points to the outgoing release. Check the database revision,
   both schema names and the three release pointers. At `87c6d4a82195` with
   the catalogs parked, a browser refusal keeps the receipt and managed units
   stopped. Inspect the destination's `browser-profile-service` health and
   logs, confirm its release-tagged image is available, and repair the
   credential or Compose inputs reported by the probe. Keep the parked
   schema in place and rerun `bash ./rollback.sh` with the same target.
   It reconciles the browser before changing image tags or release pointers,
   then checks it again before restarting services. If the late check refused
   after the application pointer moved, the same retry completes that
   destination. Documentation and website publication follow the managed-unit,
   API and served Cockpit checks. A public publication failure leaves the
   verified application serving and records its target, browser identity and
   both original public release IDs.
   A same-target retry checks the running units, API, Cockpit, image tags and
   browser admission before publishing the pages. It leaves serving processes
   alone on failure. Repair the public artifacts and retry. If the application
   or browser itself needs restarting, repeat the same command with
   `VEETBOT_RESTART_PUBLICATION_TARGET=1` to explicitly repeat the cutover.
   Before stopping any unit, that command verifies both recorded public releases
   and retracts any pointer moved by the incomplete publication. A failed
   retraction leaves the application serving and keeps the receipt. Rerun it
   under the deployment lock after repairing the indicated public release.
   If the subsequent restart refuses, the original pages stay selected.
   To withdraw pages independently, keep descriptor 9 locked in the maintenance
   shell, leave `target_id` set to the release being withdrawn and run
   `VEETBOT_RETRACT_PUBLICATION=1 bash ./rollback.sh`. It checks the receipt
   and records the withdrawal before moving either pointer. Each public
   surface returns to its own verified original even if the other needs repair.
   The receipt keeps the withdrawal pending until both pointers verify. Resume
   the withdrawal before restarting the application or publishing pages again.
   On success the application keeps serving and the maintenance
   shell retains the lock. If withdrawal fails, the shell’s `set -e` can exit
   and close descriptor 9. In a new maintenance shell, run
   `exec 9>/opt/veetbot/shared/deploy.lock` and `flock -w 900 9` before
   repairing an original public release or retrying withdrawal. After both
   original pointers verify, retry
   the same target's publication after repair, or restore a previously healthy
   source using the procedure below. The receipt continues to block unrelated
   promotions until the selected recovery completes.
   To return to a previously active source, reacquire the maintenance lock
   and stop independent writers again after any interruption. Set `target_id`
   in a copy of the rollback block to that source ID and run
   `VEETBOT_RESTORE_CATALOG_SOURCE=1 VEETBOT_CATALOG_ROLLBACK_PREFLIGHT=restore-prepare bash ./restore-source.sh`.
   It stops the managed units, checks their state, and refuses active Veetbot
   jobs, timers or other database clients. Keep that shell and lock through the
   reverse transition. The command admits the source browser and records its
   identity. To restore PostgreSQL, repeat that command with
   `VEETBOT_RESTORE_CATALOG_OID` set to the original catalog schema OID
   recorded before downgrade. It revalidates the browser and uses the source
   migration to restore the parked schema and its revision in one transaction.
   Restore applies the target release's runtime catalog validator inside that
   transaction so the restored rows must satisfy the same contract as activation.
   If a command refuses, the maintenance shell's `set -e` can close
   descriptor 9. In a new maintenance shell run
   `exec 9>/opt/veetbot/shared/deploy.lock` and `flock -w 900 9`, stop
   independent writers again, repair the source and repeat preparation. After an interruption, inspect the actual revision
   and schema OID. At the predecessor revision retry the explicit restoration;
   at the source revision verify the active OID, grants and an owner-scoped
   row. Then run
   `VEETBOT_RESTORE_CATALOG_SOURCE=1 bash ./restore-source.sh` under the same
   lock. It verifies the restored catalogs, switches the release pointers and
   clears the receipt after the source is serving. An unselected or unfinished
   candidate must finish recovery through its recorded destination.
   After verifying the switch, close it with `exec 9>&-` in the maintenance
   shell. Keep the parked schema in database backups.
   If the downgrade fails, keep writers stopped, check the actual revision and
   schema names, and resolve the failure before restarting either binary.
4. To roll forward from the prior revision, quiesce writers under the deployment
   lock again. Verify that the original schema name is free and the parked
   relation OIDs match. Run
   `ALTER SCHEMA veetbot_projects_parked RENAME TO veetbot_projects`,
   then confirm the active schema contains the recorded relation OIDs and the
   database still matches the predecessor. Release the maintenance lock at this
   compatible revision and run the normal production promotion. It takes the
   deployment lock and migrates the restored schema. Repeat the worker-role
   preflight and read back known rows through the owner scope before reopening
   chat writes. If the original name is occupied, inspect both schemas before
   proceeding. The project-table migration and the automated release refuse
   to roll forward while `veetbot_projects_parked` exists.

## Manual rollback

Use this runbook even when selecting an older release. After stopping the
writers, it checks whether the selected worker understands both saved script
approval states, including cleanup after an interrupted replay. A worker that
does not understand them cannot take over while a nonterminal run has either
handoff. Let those runs finish on a compatible release and retry. The same
check protects the fallback if publication fails after the switch. If it
refuses the fallback, leave services stopped. The check runs before restoring
any pointer or image, so a reboot cannot select an incompatible fallback.
Check the selected application and both public pointers. Correct the original
failure and rerun the block for the compatible target to finish publication.
Do not clear markers, repeat approved actions, or assume that switching back
can repair decisions an older worker already left unsettled.

Before starting either the target or the fallback, the block also refuses
a worker without the Cockpit collector check and installation recovery
while a dependent widget is queued or an approved installation is unfinished.
Activation removes the publication row before the first refresh and placement
commit. The probe checks pending events without their matching completion
keys separately, including foreground retries. Use a compatible release to
settle those entries first. For a collector host that must stay disabled, see
[Closing a paused installation](#closing-a-paused-installation).
Keep incompatible maintenance workers
stopped during the transition. A matching schema cannot protect a pending
publication, and switching back cannot undo a public branch commit.

For an ordinary code-only rollback this block does not replace or check the
browser-service container. It reconciles that container only when it abandons
an unfinished selection or runs the catalog procedure above. A worker and
a browser service from different sides of the release that dropped older lease
peers (ADR-0387, amended 2026-12-20) cannot work together. When an ordinary
rollback's target is on
the other side, restore the matching browser-service image too, then open a page
with a saved login before calling the rollback complete. A login change whose save
was still outstanding across the switch is unconfirmed, even when cleanup reports
no error, and that site may ask for a new sign-in.

Schema-head equality is not enough for versioned JSONB discriminators: once any
schedule revision has a `definition.cadence.kind` of `MONTHLY` or `YEARLY`, a
release from before Milestone 20 cannot deserialize the database and is not a
valid code-only rollback target. The runbook below detects the target's cadence
support and checks the stored values while all schedule writers are stopped.
If it refuses the target, roll forward instead, or restore a database snapshot
from before the first such revision and then roll the code back. Never run an
automatic Alembic downgrade as part of rollback. The block also refuses a
target whose expected schema revision is not the database's, before any unit
stops, since such a target's startup check would reject the database. The same
care covers a release from before ADR-0291: its schedule model forbids a revision
that names MCP servers, and its schedule role refuses to start with
`AGENT_SVP_ENABLED=1` and no credential. Once every unit is stopped and the stored
revisions pass, the runbook removes that line from the schedule environment. It
puts the line back before restarting the current release if the rollback then
fails. After a successful rollback, add the line back before the next release,
whose parity check otherwise refuses it. Such a target also cannot read a saved
job that declares `mcp.read`, and the runbook does not check for one, so that job
fails until you roll forward. Run the complete block in one
shell. When rolling back an unfinished selection, rerun the block with the same
target after an interruption. The host records both IDs, keeps an unfinished
fallback stopped, and retires the source checkpoint after the destination verifies.
File descriptor 9 holds the same deployment lock from before writer
quiescence through readiness verification. The block retags the target's
Cockpit builder image as `production` when the target has one; a target from
before Milestone 35 has none, and the newer builder tag stays, unused by it. The
code sandbox image (ADR-0281) follows the same rule.

```bash
set -euo pipefail
environment_file="${VEETBOT_ENV_FILE:-/etc/veetbot/veetbot.env}"
schedule_environment_file="${VEETBOT_SCHEDULE_ENV_FILE:-/etc/veetbot/veetbot-schedule.env}"
catalog_preflight="${VEETBOT_CATALOG_ROLLBACK_PREFLIGHT:-0}"
withdraw_publication="${VEETBOT_RETRACT_PUBLICATION:-0}"
[[ "$withdraw_publication" == 0 || ( "$withdraw_publication" == 1 && "$catalog_preflight" == 0 && "${VEETBOT_RESTART_PUBLICATION_TARGET:-0}" == 0 ) ]]
# A catalog downgrade has already taken this lock in the maintenance shell.
if ! [[ /dev/fd/9 -ef /opt/veetbot/shared/deploy.lock ]]; then
  if [[ "$withdraw_publication" == 1 || "$catalog_preflight" == quiesced || "$catalog_preflight" == prepare || "$catalog_preflight" == restore-prepare ]]; then
    echo "Acquire and retain the maintenance shell deployment lock before the quiesced preflight." >&2
    exit 1
  fi
  exec 9>/opt/veetbot/shared/deploy.lock
fi
if ! flock -w 900 9; then
  echo "Could not acquire /opt/veetbot/shared/deploy.lock" >&2
  exit 1
fi

target_id=YYYYMMDD-HHMMSS-abcdef0
target="/opt/veetbot/releases/$target_id"
docs_target="/opt/veetbot/shared/docs/releases/$target_id"
website_target="/opt/veetbot/shared/website/releases/$target_id"
previous_target=""
if [[ "$withdraw_publication" == 0 ]]; then previous_target="$(readlink -f /opt/veetbot/current)"; fi
# Preserve the unfinished source identity even if a prior attempt already
# switched current. The target must verify before its source can be retired.
rollback_receipt=/opt/veetbot/shared/rollback-pending
requested_source="${VEETBOT_ABANDON_RELEASE_ID:-}"
restore_source="${VEETBOT_RESTORE_CATALOG_SOURCE:-0}"
receipt_kind=""
browser_state=""
abandoned_id=""
release_id_expression='[0-9]{8}-[0-9]{6}-[0-9a-f]{7,40}'
release_pattern="^${release_id_expression}$"
[[ ( "$restore_source" == 0 && "$catalog_preflight" != restore-prepare ) \
  || ( "$restore_source" == 1 && ( "$catalog_preflight" == 0 || "$catalog_preflight" == restore-prepare ) && -f "$rollback_receipt" ) ]]
restart_publication="${VEETBOT_RESTART_PUBLICATION_TARGET:-0}"
[[ "$restart_publication" == 0 || ( "$restart_publication" == 1 && "$catalog_preflight" == 0 && -f "$rollback_receipt" ) ]]
park_catalogs="${VEETBOT_PARK_AND_DOWNGRADE_CATALOGS:-0}"
restore_oid="${VEETBOT_RESTORE_CATALOG_OID:-}"
[[ -z "$restore_oid" || ( "$restore_source" == 1 && "$catalog_preflight" == restore-prepare && "$restore_oid" =~ ^[1-9][0-9]{0,9}$ ) ]]
[[ "${VEETBOT_PARK_PROJECT_CATALOGS:-0}" == 0 ]] || { echo "Use the explicit catalog-preserving downgrade command." >&2; exit 1; }
[[ "$park_catalogs" == 0 || ( "$park_catalogs" == 1 && "$catalog_preflight" == quiesced && -f "$rollback_receipt" ) ]]
publication_pattern="^(publishing|withdrawing|withdrawn) (absent|[0-9a-f]{64}) ($release_id_expression)( ($release_id_expression) ($release_id_expression))?$"
publication_target=""
publication_phase=""
publication_docs=""
publication_website=""
if test -f "$rollback_receipt"; then
  read -r abandoned_id intended_id receipt_kind extra <"$rollback_receipt"
  browser_state="$(sed -n '2,$p' "$rollback_receipt")"
  probe_pattern='^probing ([0-9]{8}-[0-9]{6}-[0-9a-f]{7,40} ){2}[0-9]{8}-[0-9]{6}-[0-9a-f]{7,40}$'
  ready_pattern='^ready [0-9a-f]{64}( ([0-9]{8}-[0-9]{6}-[0-9a-f]{7,40} ){2}[0-9]{8}-[0-9]{6}-[0-9a-f]{7,40})?$'
  [[ -z "$browser_state" || "$browser_state" == reconciling || "$browser_state" =~ $ready_pattern \
    || "$browser_state" == absent || "$browser_state" =~ $publication_pattern \
    || "$browser_state" == source-probing || "$browser_state" =~ ^(downgraded|source-ready|source-restored)\ [0-9a-f]{64}$ || "$browser_state" =~ $probe_pattern ]] || {
    echo "Invalid browser admission in the rollback receipt." >&2; exit 1;
  }
  if [[ "$browser_state" =~ $publication_pattern ]]; then
    publication_phase="${BASH_REMATCH[1]}"
    publication_digest="${BASH_REMATCH[2]}"
    publication_target="${BASH_REMATCH[3]}"
    publication_docs="${BASH_REMATCH[5]:-}"
    publication_website="${BASH_REMATCH[6]:-}"
    if [[ "$publication_phase" == withdrawing && "$withdraw_publication" == 0 && "$restart_publication" == 0 ]]; then
      echo "Finish the recorded public withdrawal under the maintenance lock." >&2; exit 1
    fi
    if [[ "$withdraw_publication" == 1 ]]; then
      [[ "$publication_target" == "$target_id" && -n "$publication_docs" && -n "$publication_website" ]]
    elif [[ "$publication_phase" == withdrawn && ( "$publication_target" != "$target_id" || "$catalog_preflight" != 0 ) ]]; then
      publication_target=""
      publication_docs=""
      publication_website=""
    else
      [[ "$catalog_preflight" == 0 && "$publication_target" == "$target_id" && "$previous_target" == "$target" ]] || {
        echo "Complete or retract the pending public release before changing recovery direction." >&2; exit 1;
      }
    fi
  fi
  [[ "$restart_publication" == 0 || ( -n "$publication_docs" && -n "$publication_website" ) ]] || {
    echo "Restart requires both original public release IDs in the publication receipt." >&2; exit 1;
  }
  [[ -z "$restore_oid" || "$browser_state" == source-ready\ * ]] || { echo "Admit the source browser before requesting its database upgrade." >&2; exit 1; }
  [[ "$park_catalogs" == 0 || "$browser_state" == ready\ * ]] || {
    echo "Admit the destination browser before requesting catalog parking." >&2; exit 1;
  }
  if [[ "$browser_state" == probing\ * && "$catalog_preflight" == 0 && "$restore_source" == 0 ]]; then
    echo "Finish browser admission before the catalog downgrade and release switch." >&2
    exit 1
  fi
  [[ "$abandoned_id" =~ $release_pattern && "$intended_id" =~ $release_pattern && "$abandoned_id" != "$intended_id" \
    && -z "$extra" && ( -z "$receipt_kind" || "$receipt_kind" == catalog ) \
    && ( "$withdraw_publication" == 1 || "$previous_target" == "/opt/veetbot/releases/$abandoned_id" || "$previous_target" == "/opt/veetbot/releases/$intended_id" ) \
    && ( ( "$withdraw_publication" == 1 && "$publication_target" == "$target_id" && ( "$intended_id" == "$target_id" || ( "$receipt_kind" == catalog && "$abandoned_id" == "$target_id" ) ) ) \
      || ( "$restore_source" == 0 && "$intended_id" == "$target_id" ) \
      || ( "$restore_source" == 1 && "$receipt_kind" == catalog && "$abandoned_id" == "$target_id" ) ) ]] || {
    echo "Resume the recorded rollback to its original target before starting another." >&2
    exit 1
  }
elif test -f "$previous_target/.activation-pending" || test -f "$previous_target/.migration-attempt"; then
  abandoned_id="${previous_target##*/}"
  [[ "$abandoned_id" =~ $release_pattern && "$previous_target" == "/opt/veetbot/releases/$abandoned_id" ]]
elif [[ "$catalog_preflight" == quiesced && -z "$requested_source" ]]; then
  abandoned_id="${previous_target##*/}"
  [[ "$abandoned_id" =~ $release_pattern && "$previous_target" == "/opt/veetbot/releases/$abandoned_id" && "$previous_target" != "$target" ]]
  grep -Fxq "VEETBOT_RELEASE_ID=$abandoned_id" "$previous_target/.release.env"
  receipt_kind=catalog
fi
docs_restore="/opt/veetbot/shared/docs/.rollback-restore-$$"
website_restore="/opt/veetbot/shared/website/.rollback-restore-$$"
record_rollback() {
  local receipt_next
  if [[ -n "$abandoned_id" && ( ! -f "$rollback_receipt" || -n "${1:-}" ) ]]; then
    receipt_next="$(mktemp /opt/veetbot/shared/.rollback-pending.XXXXXXXX)"
    if [[ -f "$rollback_receipt" ]]; then
      head -n 1 "$rollback_receipt" >"$receipt_next"
    else
      printf '%s %s%s\n' "$abandoned_id" "$target_id" "${receipt_kind:+ $receipt_kind}" >"$receipt_next"
    fi
    if [[ -n "${1:-}" ]]; then printf '%s\n' "$1" >>"$receipt_next"; fi
    mv -f -- "$receipt_next" "$rollback_receipt"
  fi
}
restore_public_origin() {
  local root="/opt/veetbot/shared/$1" original="$2" next="$3" release selected
  release="$root/releases/$original"
  selected="$(readlink -f "$root/current")" || return 1
  [[ -d "$release" && "$(readlink -f "$release")" == "$release" && -f "$release/release.txt" \
    && "$(cat "$release/release.txt")" == "$original" ]] || return 1
  if [[ "$selected" != "$release" ]]; then
    [[ "$selected" == "$root/releases/$target_id" ]] || return 1
    ln -s "$release" "$next" || return 1
    mv -Tf "$next" "$root/current" || return 1
  fi
  [[ "$(readlink -f "$root/current")" == "$release" ]]
}
retract_public_pointers() {
  local failed=0
  record_rollback "withdrawing $publication_digest $publication_target $publication_docs $publication_website"
  restore_public_origin docs "$publication_docs" "$docs_restore" || {
    echo "Repair the recorded documentation release or pointer and retry withdrawal." >&2; failed=1;
  }
  restore_public_origin website "$publication_website" "$website_restore" || {
    echo "Repair the recorded website release or pointer and retry withdrawal." >&2; failed=1;
  }
  [[ "$failed" == 0 ]]
}
if [[ "$withdraw_publication" == 1 ]]; then
  [[ -f "$rollback_receipt" && -n "$publication_target" && -n "$publication_docs" && -n "$publication_website" ]]
  trap 'rm -f -- "$docs_restore" "$website_restore"' EXIT
  retract_public_pointers
  record_rollback "withdrawn $publication_digest $publication_target $publication_docs $publication_website"
  echo "Restored the original public pages and retained rollback ownership."
  exit 0
fi
test -d "$target"
test -f "$target/.release.env"
test -x "$target/.venv/bin/python"
grep -Fqx "VEETBOT_RELEASE_ID=$target_id" "$target/.release.env"
test -d "$docs_target"
test -f "$docs_target/release.txt"
test "$(cat "$docs_target/release.txt")" = "$target_id"
test -d "$website_target"
test -f "$website_target/release.txt"
test "$(cat "$website_target/release.txt")" = "$target_id"
test -L /opt/veetbot/current
test -L /opt/veetbot/shared/docs/current
test -L /opt/veetbot/shared/website/current
if test -f "$target/.activation-pending" || test -f "$target/.migration-attempt"; then
  echo "The target has unfinished release recovery. Retry its deployment before using it for rollback." >&2
  exit 1
fi
schema_source="$previous_target"
if [[ -n "$requested_source" ]]; then
  [[ -z "$receipt_kind" && "$requested_source" =~ $release_pattern && "$requested_source" != "$target_id" \
    && "$previous_target" == "$target" && ( -z "$abandoned_id" || "$requested_source" == "$abandoned_id" ) \
    && ( "$catalog_preflight" != 0 || -f "$rollback_receipt" ) ]] || {
    echo "Verify the unselected candidate from its selected predecessor before abandoning it." >&2
    exit 1
  }
  abandoned_id="$requested_source"
fi
if [[ -n "$abandoned_id" && "$previous_target" == "$target" && "$catalog_preflight" != 0 && "$restore_source" == 0 ]]; then
  schema_source="/opt/veetbot/releases/$abandoned_id"
  [[ -d "$schema_source" && ! -L "$schema_source" && -x "$schema_source/.venv/bin/python" \
    && -x "$schema_source/.venv/bin/alembic" ]]
  grep -Fxq "VEETBOT_RELEASE_ID=$abandoned_id" "$schema_source/.release.env"
  cmp -s "$schema_source/.migration-attempt" <(printf '%s\n' "$target_id") || {
    echo "The candidate migration checkpoint does not identify the selected predecessor." >&2
    exit 1
  }
fi
for marker in /opt/veetbot/releases/*/.migration-attempt /opt/veetbot/releases/*/.activation-pending; do
  [[ ! -f "$marker" || "${marker%/*}" == "/opt/veetbot/releases/$abandoned_id" ]] || {
    echo "Identify the unfinished release at ${marker%/*} before rollback." >&2
    exit 1
  }
done
previous_docs_target="$(readlink -f /opt/veetbot/shared/docs/current)"
previous_website_target="$(readlink -f /opt/veetbot/shared/website/current)"
test -d "$previous_website_target"
test -f "$previous_website_target/release.txt"
test -f "$environment_file"
docker image inspect "agent-core-sandbox:$target_id" >/dev/null
previous_production_image="$(
  docker image inspect --format '{{.Id}}' agent-core-sandbox:production
)"
test -n "$previous_production_image"
# A release from before Milestone 35 has no Cockpit builder image.
target_builder_image=""
if docker image inspect "veetbot-cockpit-builder:$target_id" >/dev/null 2>&1; then
  target_builder_image="veetbot-cockpit-builder:$target_id"
fi
previous_builder_image="$(
  docker image inspect --format '{{.Id}}' veetbot-cockpit-builder:production 2>/dev/null || true
)"
# A release from before ADR-0281 has no code sandbox image.
target_code_sandbox_image=""
if docker image inspect "veetbot-code-sandbox:$target_id" >/dev/null 2>&1; then
  target_code_sandbox_image="veetbot-code-sandbox:$target_id"
fi
previous_code_sandbox_image="$(
  docker image inspect --format '{{.Id}}' veetbot-code-sandbox:production 2>/dev/null || true
)"
if [[ "$receipt_kind" == catalog && ( -z "$target_builder_image" || -z "$target_code_sandbox_image" ) ]]; then
  echo "Catalog recovery requires its builder and code sandbox release images." >&2
  exit 1
fi
# The board's runtime lives under the artifact root the release exported it to.
cockpit_runtime_dir="$({
  set -a
  # shellcheck disable=SC1090
  . "$environment_file"
  set +a
  printf '%s' "${AGENT_ARTIFACT_ROOT:-/var/lib/veetbot/artifacts}"
})/cockpit-runtime"

# Ask the target's own reader to open each digest from the shared serving directory.
verify_rollback_runtime() (
  cd "$target"
  [[ -f "$1/manifest.json" && ! -L "$1/manifest.json" ]]
  "$target/.venv/bin/python" - "$1" "$cockpit_runtime_dir" <<'PY'
import hashlib
import sys
from pathlib import Path

from agent_core.adapters.cockpit.runtime import FileCockpitRuntime

manifest = FileCockpitRuntime(Path(sys.argv[1])).manifest()
if manifest is None or manifest.entry not in manifest.assets.values():
    sys.exit("The destination Cockpit manifest or entry is missing.")
serving = FileCockpitRuntime(Path(sys.argv[2]))
for name, digest in manifest.assets.items():
    asset = serving.asset(digest)
    if asset is None or hashlib.sha256(asset.content).hexdigest() != digest:
        sys.exit(f"The destination Cockpit asset is missing or corrupt: {name}")
PY
)
verify_cockpit=0
if [[ "$catalog_preflight" != 0 || "$receipt_kind" == catalog \
  || -n "$target_builder_image" || -d "$target/cockpit" ]]; then
  verify_cockpit=1
  verify_rollback_runtime "$target/.cockpit-runtime"
fi

managed_units=(
  veetbot-execution
  veetbot-maintenance
  veetbot-worker
  veetbot-async-worker
  veetbot-api
)
for optional_unit in veetbot-schedule veetbot-notify; do
  if sudo systemctl is-enabled --quiet "$optional_unit"; then
    managed_units+=("$optional_unit")
  fi
done

target_calendar_compatibility="$({
  cd "$target"
  "$target/.venv/bin/python" - <<'PY'
from agent_core.domain.schedules import CadenceKind

required = {"MONTHLY", "YEARLY"}
available = {kind.value for kind in CadenceKind}
print("compatible" if required <= available else "incompatible")
PY
})"
case "$target_calendar_compatibility" in
  compatible | incompatible) ;;
  *)
    echo "Could not determine the target's schedule cadence compatibility" >&2
    exit 1
    ;;
esac

target_mcp_compatibility="$({
  cd "$target"
  "$target/.venv/bin/python" - <<'PY'
from agent_core.domain.schedules import ScheduleDefinition

print("compatible" if "mcp_servers" in ScheduleDefinition.model_fields else "incompatible")
PY
})"
case "$target_mcp_compatibility" in
  compatible | incompatible) ;;
  *)
    echo "Could not determine the target's schedule MCP server compatibility" >&2
    exit 1
    ;;
esac

app_next="/opt/veetbot/.rollback-$target_id-$$"
docs_next="/opt/veetbot/shared/docs/.rollback-$target_id-$$"
website_next="/opt/veetbot/shared/website/.rollback-$target_id-$$"
app_restore="/opt/veetbot/.rollback-restore-$$"
health_headers="$(mktemp /opt/veetbot/shared/rollback-health.XXXXXX)"
schedule_environment_backup=""
schedule_backup_path="$schedule_environment_file.rollback-$$"
if test -n "$abandoned_id"; then
  schedule_backup_path="$schedule_environment_file.rollback-$abandoned_id-${intended_id:-$target_id}"
  if test -f "$schedule_backup_path"; then schedule_environment_backup="$schedule_backup_path"; fi
fi

verify_running_release() {
  local release_path="$1" attempt ready=0 unit pid process_cwd
  for ((attempt = 1; attempt <= 180; attempt++)); do
    : >"$health_headers"
    if curl --fail --silent --show-error --connect-timeout 2 --max-time 5 \
      --dump-header "$health_headers" --output /dev/null \
      http://127.0.0.1:8000/health/ready \
      && awk -F ': *' -v expected="${release_path##*/}" '
        tolower($1) == "x-veetbot-release" {
          sub(/\r$/, "", $2)
          if ($2 == expected) found = 1
        }
        END { exit found ? 0 : 1 }
      ' "$health_headers"; then
      ready=1
      break
    fi
    sleep 1
  done
  if test "$ready" -ne 1; then
    echo "The restarted API did not report ${release_path##*/} in 180 attempts" >&2
    return 1
  fi
  for unit in "${managed_units[@]}"; do
    sudo systemctl is-active --quiet "$unit" || return 1
    pid="$(sudo systemctl show --property MainPID --value "$unit")" || return 1
    test "$pid" -gt 0 || return 1
    # DynamicUser hides the execution service's cwd from the deploy identity.
    if test "$unit" = veetbot-execution; then
      continue
    fi
    process_cwd="$(readlink -f "/proc/$pid/cwd")" || return 1
    test "$process_cwd" = "$release_path" || return 1
  done
}

schema_compatibility() (
  local release_path="$1"
  set -a
  # shellcheck disable=SC1090
  . "$environment_file"
  set +a
  cd "$release_path" || return 1
  timeout --kill-after=5s 30s "$release_path/.venv/bin/python" - <<'PY'
import asyncio
import os

from sqlalchemy import text

from agent_core.adapters.persistence.database import create_engine
from agent_core.adapters.persistence.revision import EXPECTED_REVISION


async def main() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    async with engine.connect() as connection:
        stored = (await connection.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
    await engine.dispose()
    print("compatible" if stored == EXPECTED_REVISION else f"incompatible {stored} {EXPECTED_REVISION}")


asyncio.run(main())
PY
)

rollback_pending=0
rollback_on_exit() {
  status=$?
  trap - EXIT
  if test "$status" -ne 0 && test "$rollback_pending" -eq 1; then
    set +e
    if ! sudo systemctl stop "${managed_units[@]}"; then
      echo "Could not quiesce the managed services. Inspect their state before recovery." >&2
      exit 2
    fi
    if test -n "$abandoned_id"; then
      echo "Keep services stopped. Resume the recorded rollback and verify $target_id." >&2
      status=2
    elif ! check_collector_handoffs "$previous_target"; then
      echo "Keep services stopped until a compatible Cockpit worker can take over." >&2
      status=2
    elif ! check_script_handoffs "$previous_target"; then
      # A boot also starts workers from current. Keep the selected release
      # and its matching images in place if the fallback cannot take over.
      echo "Keep services stopped. Verify the selected release before retrying with compatible script handoff support." >&2
      status=2
    else
      rm -f -- "$app_restore" "$docs_restore" "$website_restore"
      ln -s "$previous_target" "$app_restore"
      ln -s "$previous_docs_target" "$docs_restore"
      ln -s "$previous_website_target" "$website_restore"
      mv -Tf "$app_restore" /opt/veetbot/current
      mv -Tf "$docs_restore" /opt/veetbot/shared/docs/current
      mv -Tf "$website_restore" /opt/veetbot/shared/website/current
      docker tag "$previous_production_image" agent-core-sandbox:production
      if test -n "$previous_builder_image"; then
        docker tag "$previous_builder_image" veetbot-cockpit-builder:production
      fi
      if test -n "$previous_code_sandbox_image"; then
        docker tag "$previous_code_sandbox_image" veetbot-code-sandbox:production
      fi
      if test -n "$schedule_environment_backup"; then
        sudo mv -f "$schedule_environment_backup" "$schedule_environment_file"
      fi
      if ! previous_schema_compatibility="$(schema_compatibility "$previous_target")" \
        || test "$previous_schema_compatibility" != compatible; then
        echo "Keep services stopped. Verify the database revision and select a compatible release." >&2
        echo "For parked catalogs, follow the catalog-preserving roll-forward procedure." >&2
        status=2
      elif ! sudo systemctl restart "${managed_units[@]}" || ! verify_running_release "$previous_target"; then
        echo "Failed to restore release ${previous_target##*/}. Inspect the managed units and API readiness." >&2
        status=2
      fi
    fi
  fi
  if test -n "$health_headers"; then
    rm -f -- "$health_headers"
  fi
  rm -f -- "$app_next" "$docs_next" "$website_next" \
    "$app_restore" "$docs_restore" "$website_restore"
  exit "$status"
}
trap rollback_on_exit EXIT

# A target that expects an older schema revision cannot read the database
# (its startup check refuses it), so refuse here, before any unit stops.
target_schema_compatibility="$(schema_compatibility "$target")"
case "$catalog_preflight:$target_schema_compatibility" in
  0:compatible | restore-prepare:compatible | 'restore-prepare:incompatible 87c6d4a82195 f51e92b047c3') ;;
  '1:incompatible f51e92b047c3 87c6d4a82195' | 'prepare:incompatible f51e92b047c3 87c6d4a82195' | 'quiesced:incompatible f51e92b047c3 87c6d4a82195')
    previous_schema_compatibility="$(schema_compatibility "$schema_source")"
    test "$previous_schema_compatibility" = compatible
    test -n "$target_builder_image" && test -n "$target_code_sandbox_image" || {
      echo "The catalog rollback target requires its builder and code sandbox images." >&2
      exit 1
    }
    ;;
  1:* | prepare:* | quiesced:*) echo "Catalog preflight requires the project-table release and its immediate predecessor." >&2; exit 1 ;;
  0:incompatible*)
    echo "The database schema is not the target's expected revision ($target_schema_compatibility);" >&2
    echo "a code-only rollback cannot read it. Roll forward, or restore a snapshot first." >&2
    exit 1
    ;;
  *)
    echo "Could not determine the target's schema compatibility" >&2
    exit 1
    ;;
esac

if [[ "$catalog_preflight" != 0 ]]; then
  migration_release="$schema_source"
  if [[ "$restore_source" == 1 ]]; then migration_release="$target"; fi
  test -x "$migration_release/.venv/bin/alembic"
  (
    cd "$migration_release"
    "$migration_release/.venv/bin/python" - "$restore_source" <<'PY'
import sys
from alembic.config import Config
from alembic.script import ScriptDirectory

option = "restore_project_catalogs" if sys.argv[1] == "1" else "preserve_project_catalogs"
migration = ScriptDirectory.from_config(Config("alembic.ini")).get_revision("f51e92b047c3")
if migration is None or getattr(migration.module, option.upper(), None) != option:
    raise SystemExit(f"The catalog release does not support the required migration option {option}.")
PY
  )
fi
if [[ "$restore_source" == 1 && "$catalog_preflight" == 0 ]]; then
  (
    cd "$target"
    set -a
    . "$environment_file"
    set +a
    timeout --kill-after=5s 30s "$target/.venv/bin/alembic" -x verify_project_catalogs=1 current --check-heads
  )
fi

# The browser container is managed by Compose, independently of the current pointer.
rollback_browser() (
  set -a
  . "$environment_file"
  set +a
  cd "$target"
  export BROWSER_PROFILE_SERVICE_IMAGE="veetbot-browser-profile-service:$target_id"
  export BROWSER_PROFILE_CONTROL_PLANE_CREDENTIAL_FILE="${VEETBOT_BROWSER_CONTROL_PLANE_CREDENTIAL_FILE:-/etc/veetbot/secrets/browser-control-plane-credential}"
  compose=(docker compose --env-file "$environment_file" --project-name "${COMPOSE_PROJECT_NAME:-veetbot}"
    -f docker-compose.yml -f deploy/docker-compose.production.yml)
  if [[ -n "${BROWSER_PROFILE_VERIFICATION_FILE:-}" ]]; then
    compose+=(-f deploy/docker-compose.browser-verification.yml)
  fi
  services="$("${compose[@]}" config --services)" || return 1
  if ! grep -Fxq browser-profile-service <<<"$services"; then
    # A historical code-only target can predate the browser service.
    [[ "$catalog_preflight" == 0 && -z "$receipt_kind" ]] || return 1
    if [[ "$1" != check ]]; then
      filters=(--filter "label=com.docker.compose.project=${COMPOSE_PROJECT_NAME:-veetbot}"
        --filter label=com.docker.compose.service=browser-profile-service)
      running="$(docker ps -q "${filters[@]}")" || return 1
      if [[ "$1" == restore && -n "$running" ]]; then
        while IFS= read -r id; do docker stop "$id"; done <<<"$running"
      fi
      running="$(docker ps -q "${filters[@]}")" || return 1
      [[ -z "$running" ]] || return 1
      if [[ "$1" == restore ]]; then
        record_rollback absent
      else
        case "$(sed -n '2p' "$rollback_receipt")" in
          absent | "publishing absent $target_id" | "publishing absent $target_id "* | "withdrawn absent $target_id "*) printf '%s\n' absent ;;
          *) return 1 ;;
        esac
      fi
    fi
    return
  fi
  expected="$(docker image inspect --format '{{.Id}}' "$BROWSER_PROFILE_SERVICE_IMAGE")"
  [[ -n "$expected" ]]
  browser_inputs() {
    "${compose[@]}" config --format json browser-profile-service | python3 -c '
import hashlib, json, os, sys
service = json.load(sys.stdin)["services"]["browser-profile-service"]
mounts = []
for volume in service.get("volumes", []):
    if volume["type"] == "bind":
        source = volume["source"]
        stat = os.stat(source)
        mounts.append((source, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
data = json.dumps([service, mounts], sort_keys=True).encode()
print(hashlib.sha256(data).hexdigest())
'
  }
  browser_identity() {
    local id="$1" inputs="$2" state
    [[ -n "$id" ]] || return 1
    state="$(docker inspect --format '{{.State.Running}} {{.State.Health.Status}} {{.Image}}' "$id")" || return 1
    [[ "$state" == "true healthy $expected" ]] || return 1
    printf '%s\0' "$target_id" "$id" "$state" "$inputs" | sha256sum | cut -d' ' -f1
  }
  if [[ "$1" != check ]]; then
    # A preceding check in this switch may have refreshed the admission.
    if [[ -f "$rollback_receipt" ]]; then browser_state="$(sed -n '2p' "$rollback_receipt")"; fi
    container="$("${compose[@]}" ps -q browser-profile-service)"
    read -r phase admitted origin <<<"$browser_state"
    if [[ -n "$origin" && "$phase" == ready && "$catalog_preflight" == quiesced ]]; then
      [[ "$origin" == "${previous_target##*/} ${previous_docs_target##*/} ${previous_website_target##*/}" ]] || return 1
    fi
    if [[ "$phase" == ready || "$phase" == downgraded || "$phase" == source-ready || "$phase" == source-restored || ( ( "$phase" == publishing || "$phase" == withdrawn ) && "${origin%% *}" == "$target_id" ) ]] && before="$(browser_inputs)" \
      && identity="$(browser_identity "$container" "$before")" && [[ "$admitted" == "$identity" ]]; then
      if [[ "$1" == verify ]]; then printf '%s\n' "$identity"; fi
      return 0
    fi
    [[ "$1" == restore ]] || { echo "The live browser no longer matches its recorded admission." >&2; return 1; }
    # Remove stale admission before touching a container. Pre-downgrade
    # failures can hand back the candidate; post-downgrade failures resume the switch.
    if [[ "$catalog_preflight" == restore-prepare ]]; then
      record_rollback source-probing
    elif [[ "$catalog_preflight" == quiesced ]]; then
      record_rollback "probing ${previous_target##*/} ${previous_docs_target##*/} ${previous_website_target##*/}"
    else
      record_rollback reconciling
    fi
    before="$(browser_inputs)"
    "${compose[@]}" up -d --no-deps --no-build --force-recreate --wait --wait-timeout 60 browser-profile-service
    container="$("${compose[@]}" ps -q browser-profile-service)"
    after="$(browser_inputs)"
    [[ "$before" == "$after" ]] || { echo "Browser inputs changed during startup. Retry with stable mounts." >&2; return 1; }
    identity="$(browser_identity "$container" "$after")" || { echo "The running browser did not verify for $target_id." >&2; return 1; }
    if [[ "$catalog_preflight" == restore-prepare ]]; then
      record_rollback "source-ready $identity"
    elif [[ "$catalog_preflight" == quiesced ]]; then
      record_rollback "ready $identity ${previous_target##*/} ${previous_docs_target##*/} ${previous_website_target##*/}"
    else
      record_rollback "ready $identity"
    fi
  fi
)
if [[ "$catalog_preflight" != 0 || -n "$abandoned_id" ]]; then
  rollback_browser check
fi

rollback_query() (
  set -a
  # shellcheck disable=SC1090
  . "$environment_file"
  set +a
  : "${POSTGRES_USER:?POSTGRES_USER is required}"
  : "${POSTGRES_DB:?POSTGRES_DB is required}"
  timeout --signal=TERM --kill-after=5s 20s \
    docker compose \
      --env-file "$environment_file" \
      --project-directory "$previous_target" \
      --project-name "${COMPOSE_PROJECT_NAME:-veetbot}" \
      -f "$previous_target/docker-compose.yml" \
      -f "$previous_target/deploy/docker-compose.production.yml" \
      exec -T \
      --env PGCONNECT_TIMEOUT=5 \
      --env 'PGOPTIONS=-c statement_timeout=5000 -c row_security=off' \
      postgres psql \
      --no-psqlrc --tuples-only --no-align \
      --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
      --command "$1" \
    | tr -d '[:space:]'
)

# Run with all writers stopped, including on the failure path where errexit is off.
check_collector_handoffs() {
  local release_path="$1" pending
  pending="$(rollback_query "SELECT (SELECT count(*) FROM cockpit_commit_outbox o
    JOIN process_events e ON e.event_type = 'cockpit.revision'
      AND e.payload->>'tenant_id' = o.tenant_id
      AND e.payload->>'principal_id' = o.principal_id
      AND e.payload->>'revision_id' = o.revision_id::text
    WHERE o.package_kind = 'widget' AND e.payload ? 'collector_revision')
    + (SELECT count(*) FROM process_events p
       WHERE p.event_type = 'cockpit.install.pending' AND NOT EXISTS (
         SELECT 1 FROM process_events f
         WHERE f.derivation_key = p.derivation_key || ':finished'));")" || {
    echo "Cannot check pending widgets and installation handoffs." >&2; return 1;
  }
  case "$pending" in
    0) return 0 ;;
    '' | *[!0-9]*) echo "Unknown widget handoff count." >&2; return 1 ;;
  esac
  (cd "$release_path" && timeout --kill-after=5s 30s "$release_path/.venv/bin/python" -I - <<'PYTHON'
from agent_core.adapters.persistence.code_drafts import ProposalSweepGuard
from agent_core.application import cockpit
from agent_core.application.cockpit_installation import WidgetScheduleCreation
from agent_core.tools.cockpit_installation import CockpitInstallTool

if not (callable(getattr(cockpit, "_can_publish", None))
        and callable(getattr(ProposalSweepGuard, "package_guard", None))
        and callable(getattr(CockpitInstallTool, "resume_pending", None))
        and callable(WidgetScheduleCreation)):
    raise SystemExit("Drain pending widget installations on a compatible release first.")
PYTHON
  ) || { echo "Refusing a worker without verified collector checks and installation recovery." >&2; return 1; }
}

check_script_handoffs() {
  local release_path="$1" support pending
  support="$(cd "$release_path" && timeout --kill-after=5s 30s "$release_path/.venv/bin/python" -I - <<'PYTHON'
from agent_core.tools import executor

supported = (
    getattr(executor, "_BRIDGE_APPROVAL", None) == "bridge_approval"
    and getattr(executor, "_BRIDGE_REPLAY", None) == "bridge_replay"
)
print("compatible" if supported else "incompatible")
PYTHON
  )" || { echo "Cannot verify script handoff support." >&2; return 1; }
  case "$support" in
    compatible) return 0 ;;
    incompatible) ;;
    *) echo "Unknown script handoff support." >&2; return 1 ;;
  esac
  pending="$(rollback_query "SELECT count(*) FROM tool_invocations i JOIN runs r ON r.id = i.run_id
    WHERE r.status NOT IN ('COMPLETED', 'FAILED', 'CANCELLED')
      AND i.status = 'RUNNING' AND i.suspended_kind IN ('bridge_approval', 'bridge_replay');")" || {
    echo "Cannot check active script handoffs." >&2; return 1;
  }
  [[ "$pending" == 0 ]] || {
    echo "Refusing this worker. Verify and drain script handoffs on a compatible release." >&2
    return 1
  }
}

# Test the target mapper before stopping services. Intermediate targets can
# recognize the Direct messages tier while still exposing sends as reads.
delivery_compatibility="$({
  cd "$target"
  "$target/.venv/bin/python" - <<'PYTHON'
from agent_core.domain import mcp


def protects_owner_delivery() -> bool:
    if "owner_managed" not in mcp.MCPServerConfig.model_fields:
        return True  # The preceding schema gate excludes databases with owner rows.
    if not hasattr(mcp.MCPServerAccess, "DIRECT_MESSAGES"):
        return False
    from agent_core.mcp.mapping import map_discovered_tools

    # Use the classifications as persisted by this release. The target must
    # interpret those rows safely even if its own Settings defaults changed.
    read = ("network_read", "low", "read_only")
    delivery = ("external_message", "high", "non_idempotent")
    approval = ("external_write", "high", "non_idempotent")

    def mapped(classification, methods):
        effect, risk, idempotency = classification
        config = mcp.MCPServerConfig(
            tenant_id="rollback", server_id="probe", transport="http",
            endpoint="https://example.com/mcp", owner_managed=True,
            side_effect=effect, risk=risk, idempotency=idempotency,
        )
        return {
            tool.remote_name: (tool.spec.side_effect, tool.spec.risk, tool.spec.idempotency)
            for tool in map_discovered_tools(config, methods).accepted
        }

    def method(name, *fields):
        schema = {
            "type": "object", "properties": {key: {"type": "string"} for key in fields},
            "required": list(fields), "additionalProperties": False,
        }
        return mcp.MCPRemoteTool(name=name, description="Rollback probe.", input_schema=schema)

    deliveries = (
        method("send_message", "to", "text"), method("send_direct_message", "to", "text"),
        method("share_link", "to", "url"),
    )
    methods = (method("get_status", "id"), *deliveries)
    expanded = tuple(method(tool.name, *tool.input_schema["required"], "extra") for tool in deliveries)
    expected = {tool.name: delivery for tool in deliveries}
    return (
        mapped(read, methods) == {"get_status": read}
        and mapped(delivery, methods) == {"get_status": approval, **expected}
        and mapped(delivery, expanded) == {tool.name: approval for tool in expanded}
    )


print("compatible" if protects_owner_delivery() else "incompatible")
PYTHON
})"
case "$delivery_compatibility" in
  compatible | incompatible) ;;
  *) echo "Could not verify Direct messages compatibility." >&2; exit 1 ;;
esac

# Read-only target probes end here.
if test "$catalog_preflight" = 1; then
  echo "Catalog rollback target verified: $target_id"
  exit 0
fi

switch_application() {
  if test "$catalog_preflight" = 0; then
    if [[ "$restart_publication" == 1 ]]; then record_rollback reconciling; else record_rollback; fi
    rollback_pending=1
  fi
  sudo systemctl stop "${managed_units[@]}"
  if [[ "$catalog_preflight" != 0 ]]; then
    for unit in "${managed_units[@]}"; do
      state="$(sudo systemctl show --property ActiveState --value "$unit")"
      [[ "$state" == inactive ]] || { echo "$unit is still $state." >&2; exit 1; }
    done
    remaining="$(sudo systemctl list-units --plain --no-legend --state=active,activating,reloading,deactivating \
      'veetbot-*.service' 'veetbot-*.socket' 'veetbot-*.timer')"
    [[ -z "$remaining" ]] || { echo "Stop the remaining Veetbot services or timers: $remaining" >&2; exit 1; }
    clients="$(rollback_query "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()
      AND (backend_type = 'client backend' OR backend_type IS NULL) AND pid <> pg_backend_pid();")"
    [[ "$clients" == 0 ]] || { echo "Disconnect remaining database clients before changing the catalog schema." >&2; exit 1; }
    if [[ "$catalog_preflight" == restore-prepare ]]; then
      rollback_browser restore
      read -r phase digest _ < <(sed -n '2p' "$rollback_receipt")
      [[ "$digest" =~ ^[0-9a-f]{64}$ ]]
      record_rollback "source-ready $digest"
      if [[ -n "$restore_oid" ]]; then
        [[ "$target_schema_compatibility" == "incompatible 87c6d4a82195 f51e92b047c3" ]] || {
          echo "Inspect the current source revision and catalog OID before completing the switch." >&2; exit 1;
        }
        (
          cd "$target"
          set -a
          . "$environment_file"
          set +a
          "$target/.venv/bin/alembic" -x "restore_project_catalogs=$restore_oid" upgrade f51e92b047c3
        )
        record_rollback "source-restored $digest"
      fi
      echo "Source restoration writers are stopped. Retain the maintenance lock through the database transition."
      exit 0
    fi
  fi
  check_collector_handoffs "$target" || exit 1
  check_script_handoffs "$target" || exit 1
  if test "$delivery_compatibility" = incompatible; then
    # Discovery can change on reconnect. An old mapper cannot safely admit even
    # a Read-only connection whose last recorded catalog showed no send method.
    unsafe_connections="$(rollback_query "SELECT count(*) FROM mcp_servers
      WHERE enabled AND owner_managed AND (side_effect = 'external_message'
        OR (side_effect IN ('none', 'network_read') AND idempotency = 'read_only'));")"
    case "$unsafe_connections" in
      0) ;;
      '' | *[!0-9]*) echo "Could not validate stored connector access." >&2; exit 1 ;;
      *) echo "Refusing this target while Read-only or Direct messages owner connections are enabled." >&2; exit 1 ;;
    esac
  fi
  unreadable_schedule_revision=""
  if test "$target_calendar_compatibility" = incompatible; then
    unreadable_schedule_revision="definition #>> '{cadence,kind}' IN ('MONTHLY','YEARLY')"
  fi
  if test "$target_mcp_compatibility" = incompatible; then
    unreadable_schedule_revision="${unreadable_schedule_revision:+$unreadable_schedule_revision OR }definition -> 'mcp_servers' IS NOT NULL"
  fi
  if test -n "$unreadable_schedule_revision"; then
    incompatible_schedule_revisions="$(rollback_query \
      "SELECT count(*) FROM schedule_revisions WHERE $unreadable_schedule_revision;")"
    case "$incompatible_schedule_revisions" in
      '' | *[!0-9]*)
        echo "Could not validate stored schedule revisions" >&2
        exit 1
        ;;
    esac
    if test "$incompatible_schedule_revisions" -ne 0; then
      echo "Refusing this target: schedule revisions it cannot read exist" >&2
      exit 1
    fi
  fi
  if test "$catalog_preflight" = prepare; then
    echo "Writers are stopped for backup. Verify the backup before committing to rollback."
    exit 0
  fi
  if test "$catalog_preflight" = quiesced; then
    rollback_browser restore
    if [[ "$park_catalogs" == 1 ]]; then
      (
        cd "$schema_source"
        set -a
        . "$environment_file"
        set +a
        "$schema_source/.venv/bin/alembic" -x preserve_project_catalogs=1 downgrade 87c6d4a82195
      )
      read -r phase digest _ < <(sed -n '2p' "$rollback_receipt")
      [[ "$phase" == ready && "$digest" =~ ^[0-9a-f]{64}$ ]]
      record_rollback "downgraded $digest"
      echo "Catalogs parked at the predecessor revision. Verify their OIDs before switching."
      exit 0
    fi
    echo "Stored state verified for $target_id. Keep all writers stopped through the downgrade and switch."
    exit 0
  fi
  if [[ -n "$abandoned_id" ]]; then rollback_browser restore; fi
  # A release from before ADR-0291 refuses this flag without the credential.
  if [[ "$restore_source" == 1 && -n "$schedule_environment_backup" ]]; then
    sudo cp -p "$schedule_environment_backup" "$schedule_environment_file.restore-next"
    sudo mv -f "$schedule_environment_file.restore-next" "$schedule_environment_file"
  fi
  if test "$target_mcp_compatibility" = incompatible \
    && test -f "$schedule_environment_file" \
    && test "$(awk -F= '$1 == "AGENT_SVP_ENABLED" { value = $2 } END { print value }' \
      "$schedule_environment_file")" = 1; then
    if ! test -f "$schedule_backup_path"; then
      sudo cp -p "$schedule_environment_file" "$schedule_backup_path.next"
      sudo mv -f "$schedule_backup_path.next" "$schedule_backup_path"
    fi
    schedule_environment_backup="$schedule_backup_path"
    awk -F= '$1 != "AGENT_SVP_ENABLED"' "$schedule_environment_backup" \
      | sudo tee "$schedule_environment_file" >/dev/null
  fi
  ln -s "$target" "$app_next"
  docker tag "agent-core-sandbox:$target_id" agent-core-sandbox:production
  if test -n "$target_builder_image"; then
    docker tag "$target_builder_image" veetbot-cockpit-builder:production
  fi
  if test -n "$target_code_sandbox_image"; then
    docker tag "$target_code_sandbox_image" veetbot-code-sandbox:production
  fi
  mv -Tf "$app_next" /opt/veetbot/current
  app_next=""
  # The board's runtime manifest follows the application back; its
  # content-addressed assets are never removed, so the target's are still there.
  if test -f "$target/.cockpit-runtime/manifest.json"; then
    cp "$target/.cockpit-runtime/manifest.json" "$cockpit_runtime_dir/.manifest.json.next"
    mv -f "$cockpit_runtime_dir/.manifest.json.next" "$cockpit_runtime_dir/manifest.json"
  fi
  if [[ -n "$abandoned_id" ]]; then rollback_browser restore; fi
  sudo systemctl restart "${managed_units[@]}"
}
if [[ "$restart_publication" == 1 ]]; then retract_public_pointers; fi
if [[ -n "$publication_target" && "$restart_publication" == 0 ]]; then
  # Publication retries only inspect the selected application and its release tags.
  for image in agent-core-sandbox "${target_builder_image%:*}" "${target_code_sandbox_image%:*}"; do
    [[ -n "$image" ]] || continue
    expected_image="$(docker image inspect --format '{{.Id}}' "$image:$target_id")"
    live_image="$(docker image inspect --format '{{.Id}}' "$image:production")"
    [[ -n "$expected_image" && "$live_image" == "$expected_image" ]] || { echo "Restore the runtime image for $image." >&2; exit 1; }
  done
else
  switch_application
fi
verify_running_release "$target"

if [[ "$verify_cockpit" == 1 ]]; then
  cmp "$target/.cockpit-runtime/manifest.json" "$cockpit_runtime_dir/manifest.json"
  verify_rollback_runtime "$cockpit_runtime_dir"
fi
if [[ -n "$abandoned_id" ]]; then
  identity="$(rollback_browser verify)"
  if [[ -z "$publication_target" ]]; then
    publication_docs="${previous_docs_target##*/}"
    publication_website="${previous_website_target##*/}"
    [[ "$publication_docs" =~ $release_pattern && "$publication_website" =~ $release_pattern ]]
  fi
  record_rollback "publishing $identity $target_id${publication_docs:+ $publication_docs $publication_website}"
  rollback_pending=0
fi
ln -s "$docs_target" "$docs_next"
ln -s "$website_target" "$website_next"
mv -Tf "$docs_next" /opt/veetbot/shared/docs/current
docs_next=""
mv -Tf "$website_next" /opt/veetbot/shared/website/current
website_next=""
test "$(cat /opt/veetbot/shared/docs/current/release.txt)" = "$target_id"
test "$(cat /opt/veetbot/shared/website/current/release.txt)" = "$target_id"
rm -f -- "$health_headers"
health_headers=""
rollback_pending=0
trap - EXIT
# Completing rollback retires the failed selection only after the running target verifies.
if [[ -n "$abandoned_id" && -z "$receipt_kind" ]]; then
  abandoned="/opt/veetbot/releases/$abandoned_id"
  rm -f -- "$abandoned/.activation-pending" "$abandoned/.migration-attempt" "$abandoned/.workers-stopped"
fi
if test -n "$schedule_environment_backup"; then
  sudo rm -f -- "$schedule_environment_backup"
  if [[ "$restore_source" == 0 ]]; then
    echo "Add AGENT_SVP_ENABLED=1 back to $schedule_environment_file before the next release" >&2
  fi
fi
if test -n "$abandoned_id"; then rm -f -- "$rollback_receipt"; fi
```

The returned `X-Veetbot-Release` and both public surfaces' `release.txt` files
must equal `target_id`. Every managed unit must be active with a positive main PID,
and each application unit’s working directory must resolve to `target`. The execution
service uses a dynamic user, so the deploy account cannot inspect its working directory. The readiness check waits
up to 180 one-second attempts, the same budget as `release.sh`, because the API
refuses connections until it has started. The matching documentation
releases are preconditions, so a missing or mismatched `release.txt` fails before
any symlink changes. Image validation and tagging also precede all three pointer
switches. For an ordinary code-only rollback, if either public-surface switch,
service restart, or readiness check fails, the exit trap restores all three previous pointers and the previous production image tag,
then checks the previous release's pinned database revision. A compatible release
restarts and must verify its API identity and running units. A mismatched or
unverified revision leaves the managed units stopped for operator recovery.
A failed restart or health check reports the restoration failure separately and exits
with status 2. `deploy/app/rollback.test.sh` failure-injects
the second switch to verify that recovery. Image retention keeps the active
release's image and its predecessor, so the newest rollback target normally
still has its image; if an older release image was pruned, rebuild it from that
retained source tree before switching.

Nginx backups are independent. To recover one, copy the selected file from
`/etc/nginx/veetbot-backups` to `/etc/nginx/sites-available/veetbot`, run
`sudo nginx -t`, and reload Nginx.

### Closing a paused installation

Keep the collector host disabled. On a compatible release let publication
drain and maintenance close superseded attempts. If the owner wants the
installation preserved, stay on that release or roll forward. To abandon
automatic completion of one paused installation before rollback, first
obtain the owner's decision for that approval and confirm its collector
requires the disabled host. This procedure does not unpublish components,
remove grants, change schedules or revoke approval. A later explicit retry
can still use the approval subject to the current policy. Its own pending
attempt can recover from a transient failure even after the earlier
handoff has closed.

Hold the deployment lock on descriptor 9 in the maintenance shell, stop
the managed units listed in the rollback block, and verify no writers,
timers or other database clients remain. Keep the lock through rollback.
Use an authorized administrator's interactive `psql -X` session on the
application database. Identify the exact owner, approval and accepted
revision or foreground invocation from the private audit record. List
outstanding references only.

```sql
\set ON_ERROR_STOP on
SET row_security = off;
CREATE TEMP VIEW pending_installations AS
SELECT p.id, p.derivation_key, p.payload->>'tenant_id' AS tenant,
       p.payload->>'principal_id' AS owner_id, p.payload->>'session_id' AS chat,
       p.payload->>'approval_id' AS approval, p.payload->>'stage' AS stage,
       p.payload->>'revision_id' AS revision, p.payload->>'run_id' AS run_ref,
       p.payload->>'invocation_id' AS invocation,
       p.payload->'arguments'->>'preparation_id' AS preparation
FROM process_events p
WHERE p.event_type = 'cockpit.install.pending'
  AND NOT EXISTS (SELECT FROM process_events f
                  WHERE f.derivation_key = p.derivation_key || ':finished');
SELECT id, tenant, owner_id, approval, stage, revision, invocation FROM pending_installations;
```

In that same session, select one job or widget handoff, or one foreground
attempt whose exact installation call returned `retry_pending` before
acceptance. Enter the selected event and approval UUIDs at the prompts.
The statement appends a terminal audit event for that handoff alone.
When several foreground attempts remain for one approval, verify the
owner's decision separately for each. Leave running calls, superseded
attempts and queued publications to the compatible worker.

```sql
\prompt 'Pending event UUID: ' pending_id
\prompt 'Approved installation UUID: ' approval_id
INSERT INTO process_events
  (id, event_type, payload_schema_version, actor_type, actor_id,
   payload, derivation_key, created_at)
SELECT gen_random_uuid(), 'cockpit.install.finished', 1, 'operator', session_user,
       '{"outcome":"blocked","reason":"host_disabled_rollback"}'::jsonb,
       p.derivation_key || ':finished', now()
FROM pending_installations p
WHERE p.id = :'pending_id'::uuid AND p.approval = :'approval_id'::uuid::text
  AND ((p.stage IN ('job', 'widget') AND p.revision IS NOT NULL)
       OR (p.stage = 'foreground' AND EXISTS (
           SELECT FROM tool_invocations i JOIN sessions s ON s.id = i.session_id
           WHERE i.id::text = p.invocation AND i.run_id::text = p.run_ref
             AND s.id::text = p.chat AND s.tenant_id = p.tenant
             AND s.principal_id = p.owner_id AND i.tool_name = 'cockpit.install'
             AND i.status = 'SUCCEEDED' AND i.structured_result->>'state' = 'retry_pending'
             AND i.arguments->>'preparation_id' = p.preparation)))
  AND NOT EXISTS (SELECT FROM pending_installations other
                  WHERE other.approval = p.approval AND other.id <> p.id
                    AND (p.stage <> 'foreground' OR other.stage <> 'foreground'))
  AND NOT EXISTS (SELECT FROM cockpit_commit_outbox o
                  WHERE o.tenant_id = p.tenant AND o.principal_id = p.owner_id
                    AND (p.stage = 'foreground' OR o.revision_id::text = p.revision))
  AND NOT EXISTS (SELECT FROM runs r WHERE r.session_id::text = p.chat
                  AND r.status NOT IN ('COMPLETED', 'FAILED', 'CANCELLED'))
  AND NOT EXISTS (SELECT FROM process_events done
                  WHERE done.derivation_key = 'cockpit.install:' || p.tenant || ':'
                    || p.owner_id || ':' || p.preparation || ':installed')
ON CONFLICT (derivation_key) DO NOTHING
RETURNING id, derivation_key;
SELECT id, tenant, owner_id, approval, stage, revision, invocation FROM pending_installations;
```

Require exactly one returned completion, the selected entry gone and every
unrelated entry unchanged. On zero rows, errors or ambiguity, stop and
reconcile on a compatible release. Disconnect and rerun the full rollback
block under the lock. Both compatibility checks still apply. Never delete
pending events or mark other installations finished to force a switch.

## Accepted limitations

Milestone 15 ([operational-hardening.md](plan/operational-hardening.md),
ADR-0065) specifies the backup, restore rehearsal, alerting, firewall,
rollback, and watchdog controls that shrink this list to the residual single
failure domain; until that milestone lands, the limitations below stand.

This is still a single-server failure domain with no required cloud firewall,
off-host database, backup, restore rehearsal, monitoring, load balancer, rolling
deployment, or high availability. Loss of the Droplet may mean unrecoverable
data loss. The API binds port 8000 only on loopback, so remote clients must use
the Nginx TLS hostname. A firewall is still recommended to contain any unrelated
service that is accidentally bound to a public interface.


## Optional Scale VP data access

[ADR-0153](adr/0153-scale-vp-api-bridge.md) is off by default. To enable it:

1. On a machine with a browser, from a checkout of the release, run the
   sign-in once and complete the Scale VP page it opens:

   ```bash
   uv run python -m svp_mcp bootstrap --output-file "$HOME/.config/veetbot/svp/credential.json"
   ```

   It prints how many read operations the API published to the new grant. If
   it fails, no file is written.
2. Move that file to the host; do not copy it. The grant has one holder, and a
   second copy in use ends it. Install it in a directory the service user owns:

   ```bash
   sudo install -d -o veetbot -g veetbot -m 0700 /var/lib/veetbot/svp
   sudo install -o veetbot -g veetbot -m 0600 credential.json /var/lib/veetbot/svp/credential.json
   ```

3. Set `AGENT_SVP_ENABLED=1` and
   `SVP_CREDENTIAL_FILE=/var/lib/veetbot/svp/credential.json` in
   `/etc/veetbot/veetbot.env`, set `AGENT_SVP_ENABLED=1` alone in the schedule
   environment (ADR-0291), then restart the API, the three workers and
   `veetbot-schedule`. The API's and workers' units allow writes to that
   directory when it exists; the schedule role never reads the credential.

New chats are then offered `mcp.svp_read.list_operations`,
`describe_operation` and `call_operation`; a scheduled run is offered them only
when its schedule names `svp_read`. On the
production roster the three are entries in the deferred tool index, reached
with `tool.call`, and the production-roster gates include the flag
(ADR-0124).

The service ends each sign-in thirty days after it was made (ADR-0384). With
owner-added MCP servers enabled (the next section), renew it in the app:
Settings → MCP servers → `svp_read` → Sign in again, then Continue on the
data-use notice. Sign in as the same Scale VP account unless you mean to
change which account chats and scheduled runs read as. The owner is alerted
three days before the sign-in ends and again when it has. No file moves and
no restart is needed. A grant made by the sign-in ceremony has no recorded
sign-in time, so it is never warned about: renew it once in Settings after
enabling this, and the alerts start from that renewal. A call that fails with `svp.sign_in_ended` means the
service has ended the sign-in: the row then reads Sign-in required, and renewing it the same way clears that.
A ceremony run instead restores the grant but leaves the row reading Sign-in required until one renewal from Settings. Without owner-added servers, or if
the file itself is lost, repeat steps 1 and 2 with a new file; without them, the failure reaches the model as
`svp.sign_in_ended_ceremony`, which names that ceremony instead of Settings.

The ceremony leaves no record of when its sign-in was made. If you replace the
file that way after a renewal from Settings, Settings still counts from that
earlier renewal: it warns, and then shows `sign_in_required`, on the old
schedule while the new grant works. Renew once more in Settings after the
restore, which records the sign-in actually in use and restarts the alerts.


## Optional owner-added MCP servers

ADR-0255 lets the owner add MCP servers, such as MagicPath, from the
Settings window and sign in to them there. It is off by default. To enable it:

1. Generate the key that seals stored sign-ins once, and keep it. A new key
   signs every server out; losing it loses nothing else.

   ```bash
   python3 -c 'import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())'
   ```

2. Set `AGENT_MCP_SERVERS_ENABLED=1`, `MCP_AUTHORIZATION_KEY=<that key>` and
   `MCP_OAUTH_CALLBACK_URL=https://api.veetbot.com/v1/mcp-oauth/callback` in
   `/etc/veetbot/veetbot.env`, then restart the API and the three workers.
   The callback is served by the API's existing virtual host, with no bearer
   token; its single-use state is the authority.
3. In Settings → MCP servers, add the server by name and URL, or paste its
   JSON configuration, choose its access, and sign in when asked.

Each addition is the owner's egress decision for that server: its traffic and
its sign-in go through the API's or worker's own audited `mcp_https` proxy
(public HTTPS on port 443 only), and the sandbox allowlist is unchanged. New
chats offer a ready server's tools as deferred index entries reached with
`tool.call`; chats already open keep their tools. The owner's principal needs
`settings.read` and `settings.write`, which Model settings already require.

For a release that introduces Direct messages, wait for the application
deployment to verify the API and every worker on the new revision before
selecting the setting. The production cutover stops both run workers before
switching releases. A deployment with additional dispatchers must drain
those processes as well before enabling private delivery.

Before rolling back to a release that exposes send methods as reads, remove
enabled Read-only and Direct messages owner connections or switch them to
**Asks before each call** with the owner's agreement. An older release trusts
the server's current catalog, which can change after its last discovery. The
runbook tests the target's mapper and checks stored access across all tenants
after stopping the writers. It refuses an incompatible target while either
access level is enabled.

For a compatibility preflight while production is serving traffic, use a
dedicated shell. Run the manual rollback block through the comment
`# Read-only target probes end here.` and inspect `$delivery_compatibility`. If it is
`incompatible`, run just the `unsafe_connections="$(rollback_query ...)"`
assignment from the block and inspect `$unsafe_connections`. The query uses
the deployment database role with `row_security=off`. Exit the shell to release
the deployment lock. A nonzero count gives the operator time to arrange a
roll-forward or contact affected owners. A zero count is preliminary because
an owner can still change Settings. Run the complete block for the actual
rollback so the database check repeats after writers stop.

Only an affected owner can authorize changing their connection. Record the
original access level in the incident record before an approved change. If
an owner is unavailable, keep the current release running and roll forward.
After the API and workers verify a compatible release, each owner can restore
their recorded access in Settings or reconnect a removed server and sign in.

## Optional Bland calling services

[Bland setup](bland-setup.md) defines the private configuration, distinct database
roles, separate ingress Linux user and required live verification. The release
script leaves both roles disabled by default. When enabled it validates matching
owner/profile bindings, installs `veetbot-call.service` and optionally
`veetbot-call-ingress.service`, then starts them after promotion. That preflight
runs as the deploy identity without sudo. The guide's file permissions let that
identity read both calling environment files and reach, but not read, their
credentials. The proxy adds only the exact `/webhooks/bland` route when the
active release enables intake.
Verify both units independently alongside the normal public release probes.
Before rolling back across calling support, stop both calling units and restore
the target release's environment and proxy flags; only restart roles that exist
in that release. Do not downgrade the call migration to roll back code: preserve
correspondence and erasure tombstones, following the normal expand-only policy.

The release tree is created with umask 027, and `veetbot-call-ingress` is
deliberately outside the `veetbot` group. When ingress is enabled, the release
therefore grants that user read access to the staged release with a recursive
ACL (`setfacl -R -P -m u:veetbot-call-ingress:rX`) as the last step before
promotion. It runs after the deployment check, whose `uv run` can reinstall the
project's entry points and would leave a reinstalled `agent` unreadable. Calling
units have no readiness probe: after the API checks, the release waits until
`VEETBOT_CALL_SETTLE_SECS` (default 90) have passed since it restarted them,
then requires each enabled calling unit to be active with a main process and
no automatic restart. Otherwise the release fails after promotion, like any
other unit failure. These probes use the calling rules in
`deploy/sudoers/veetbot-deploy`, so reinstall that contract on hosts
provisioned before calling support.


For ADR-0143 notification reconciliation, the `notification.write` grant ships
in `deploy/veetbot.env.example`, so every release provisions it (ADR-0149); no
host `AUTH_SCOPES` edit is needed. Apply the migration before
starting the new API and dispatcher. The API database role needs SELECT and
INSERT on `notification_run_receipts`; the notify and surface dispatcher roles
need SELECT (the surface allowlist above includes it). Check these privileges for the deployed database roles and grant any missing
ones before restarting dispatch. Apple clients from before this change still receive
alerts; cleanup and viewed-result acknowledgement require the updated client.

## Optional owner records (ADR-0239)

`AGENT_RECORDS_ENABLED` (default `0`) registers the six numeric-series
`records.*` tools and, on PostgreSQL, the project-table tools
`records.read_table` and `records.write_table` (ADR-0374). It also
puts the records catalog in the request body
([owner records](plan/owner-records.md)). The migrations that add
`record_series`, `record_entries` and the private `veetbot_projects` schema
apply with every release whether or
not the flag is on. A worker whose database role fails the startup catalog
check logs `project_table_tools_unavailable` and starts without the two
project-table tools. To enable records, set `AGENT_RECORDS_ENABLED=1` in the
application environment file for the API and the workers and restart the
API and the workers. The `records.read` and `records.write` grants ship in
`deploy/veetbot.env.example`, so every release provisions them (ADR-0149);
no host `AUTH_SCOPES` edit is needed. The schedule environment's
`AUTH_SCOPES` may carry
`records.read`, but scheduled records access is not wired in this slice: a
scheduled run carries only its revision's requested scopes and no schedule
requests a records scope, so no scheduled run sees the catalog; wiring it is
a later design note. Enabling or disabling the flag changes every session's
tool selection, so flip it when no run is parked on an approval, or that run
resumes into an ADR-0123 `tool_pin_mismatch`. The policy profile is
unchanged, so enabling records moves no policy version. To turn records off,
set the flag back to `0` and restart the same units; the tables and their
rows stay. Do not downgrade the migration to roll back code: its
`downgrade()` refuses while either table holds a row.


## Cockpit widget publication (ADR-0240)

Cockpit stays off until activation. Nothing below is needed while
`AGENT_COCKPIT_ENABLED=0`, and with it off no `/v1/cockpit` route exists.
Every release still builds the builder image, runs its canary and exports the
board's runtime to `/var/lib/veetbot/artifacts/cockpit-runtime`.

The publication path ([Cockpit](plan/cockpit.md)) commits widgets to the
public `cockpit/widgets` branch through a GitHub App, and only the maintenance
unit holds the App's key. The owner's `cockpit.read` and `cockpit.write`
scopes ship in `deploy/veetbot.env.example`, so a release adds them to an
existing host's owner scopes.

**The App.** Create a GitHub App owned by the repository owner. Grant it one
repository permission, **Contents: Read and write**, and nothing else. Install
it on `avitus/veetbot` only, then note the App id and the installation id.

**Rulesets.** On the repository, add three rulesets:

- outside `cockpit/widgets`, no branch or tag may be created, updated or
  deleted, with the admin and write roles exempt, so only the App is fenced;
- nobody may force-push or delete `cockpit/widgets`;
- no CircleCI workflow and no CodeRabbit review applies to `cockpit/widgets`.

Code proposals (ADR-0281) need two more grants, and only when
`AGENT_CODE_PROPOSALS_ENABLED=1` (which startup accepts only with
`AGENT_CODE_TOOLS_ENABLED=1` and `AGENT_COCKPIT_ENABLED=1`): the App's **Pull requests: Read and write**
permission, and an exception to the first ruleset that lets the App create and
update branches matching `veetbot/**`. The adapter never writes another branch,
and it has no merge or review call.

**The key.** Generate a private key for the App and install it as
`/etc/veetbot/secrets/cockpit-github-app.pem`, owned by root with mode `0400`.
The maintenance unit loads it with `LoadCredential=cockpit-github-app:…` and
points `AGENT_COCKPIT_GITHUB_KEY_FILE` at it. systemd 255 hands the unit a
root-owned copy, mode 0440, with an ACL naming only the unit's user. The
loader accepts exactly that, and refuses a key any other user, group or the
world can read. A whitespace-only `SetCredential`
default (`\n`; systemd 255 rejects an empty value as invalid syntax and then
fails the unit on the missing file) lets the unit start without the file.

**Settings.** In `/etc/veetbot/veetbot.env`, set
`AGENT_COCKPIT_GITHUB_REPOSITORY=avitus/veetbot` and the App and installation
ids in `AGENT_COCKPIT_GITHUB_APP_ID` and
`AGENT_COCKPIT_GITHUB_INSTALLATION_ID`. Keep
`AGENT_COCKPIT_BUILDER_IMAGE=veetbot-cockpit-builder:production`. With the
flag on, the maintenance unit refuses to start until all of these and a
private, non-empty key are present.

**A stuck outbox.** Accepted widgets wait in `cockpit_commit_outbox`. Each row
records its attempts, its next attempt and its last error, and retries back off
to fifteen minutes. Read the rows, then check GitHub's status and the App
installation. A row that recovers needs nothing: each attempt first looks for
its own commit on the branch, so a retry never commits twice.

**A rejected import.** A person's commit that fails the builder is recorded in
`cockpit_import_failures` and leaves the live widget rendering. Fix it with a
corrected commit to `cockpit/widgets`.

**A quarantined widget.** A widget that hangs the board or navigates its realm
is held out of the board on that device and shows as paused in the widget's
details. It returns on its next revision, or when the owner taps Try it again.
A widget that keeps hanging needs a corrected revision: ask Chat to fix it, or
revert it from its details.

**Activation.** In this order:

1. Create the App, the rulesets, the key and the settings above.
2. Add the exact-name `cockpit.widget.write` `tool_rules` entry to
   `policy/default.yaml`, and regenerate the formation release evidence on the
   new policy version (the owner deferred this to activation on 2026-10-24).
   This is a repository change that needs the owner's approval, not a host
   step, and it was still open when production was activated
   ([Milestones](status/milestones.md), Milestone 35, Cockpit). Until it
   lands, every widget write asks the owner first; the steps below do not
   depend on it.
3. Set `AGENT_COCKPIT_ENABLED=1` in the application environment and in
   `/etc/veetbot/veetbot-schedule.env`. Restart the API, both run workers,
   the maintenance unit and `veetbot-schedule`. The scheduler needs the flag
   to vouch for a feed schedule's Cockpit scopes, and the release refuses a
   schedule environment whose flag differs.
4. Check that `GET /v1/cockpit` answers `200` with a non-null `runtime`, and
   that Cockpit in the Apple client shows an empty board.

**Rotating the key.** In the App's settings:

1. Generate a new private key.
2. Install it over the old file with the same owner and mode.
3. Restart `veetbot-maintenance`.
4. Delete the old key in the App's settings.

Installation tokens last an hour and are minted again as needed.

## Owner-reviewed dreaming rollout (ADR-0174)

Deploy the reviewed-dreaming build and run its normal migration to the current
schema head (daily review state was introduced in `ea3210a1b00c`). Apply these
same flags to every enabled application role:

```dotenv
AGENT_MEMORY_API_ENABLED=1
AGENT_MEMORY_RECONSOLIDATION_API_ENABLED=1
AGENT_MEMORY_DREAMING_REVIEW_ENABLED=1
AGENT_MEMORY_RECONSOLIDATION_ENABLED=0
AGENT_MEMORY_RECONSOLIDATION_RESIDENCY_PROVIDER=<configured-memory-provider>
```

The residency provider must match the resolved memory formation provider.
The provider must be configured and available; ordinary privacy/attribution
checks still apply to every source. Retain `memory.read,memory.write` in the
owner's existing token scopes. The API, interactive/asynchronous workers and
maintenance read `/etc/veetbot/veetbot.env`; schedule, notify, surface and call
workers read their own `/etc/veetbot/veetbot-<role>.env` files. Update only the
five flags in each enabled role's file, preserving its credentials and permissions;
do not copy the owner's bearer or database credentials between roles.
Restart the API, interactive and asynchronous run
workers, maintenance, and other enabled application roles so every process uses
the same reviewed-recall mode. Then open `https://api.veetbot.com/dreaming` and connect with the owner token. Do
not place a token in a URL. No additional proxy route or external web service
is needed: the existing API upstream serves the page and all requests.

The next maintenance sweep claims a daily slice; after that, the schedule is
at least 24 hours from its previous claim. Check Run history for proposed,
empty, blocked, failed or interrupted outcomes. No provider call is made by
opening the page or approving an operation. Inspect the exact statement and
supporting originals, select **Approve and apply**, and confirm. Applied
merges can be undone here. Summaries/connections retain the existing memory
browser rejection/deletion controls. The HTTPS review session lasts up to thirty
days (ADR-0186); reloading reads saved server decisions without another token. Pause previews from Review settings to
stop new daily claims; an already running bounded slice may finish.

An empty or blocked run can mean there are no eligible attributed memories;
it does not authorize reconstructing lost source evidence or relaxing privacy.
Unattended dreaming remains off and still needs the unchanged precision,
answer-lift and release-evidence requirements. The review path needs no new
blinded packet. To stop reviewed recall and proposals, disable the review
flag and restart those same roles; retain the operation API for inspection and undo. Do not
downgrade the database after review/scheduling state exists: the migration
refuses to discard that history.


### Forward-only cutover after legacy attribution loss (ADR-0202)

Deploy the current schema head, including migration `ea3210a1b00d`, before
activation. With the existing protected owner operator environment loaded, run:

```sh
agent memory reconsolidations forward-only --owner TENANT/PRINCIPAL --confirm
```

Use the exact configured owner identity. The command refuses an active dreaming
lease; retry after that bounded slice finishes. A successful retry returns the
same cutover, never a later one. It retires queued legacy groups while retaining
their records, excludes existing memories and source messages, and leaves the
next daily opportunity and spend budgets unchanged. It restores no deleted text.

Verify that the authenticated review page shows the cutover date and that its
current legacy blocker is absent. Retained blocked run receipts remain visible.
The next daily run may legitimately report no change until enough suitable new
evidence exists. Keep supervised review enabled and unattended application off;
new proposals still require individual approval. Never remove an activated
boundary or replace unknown legacy attribution with empty metadata to unblock work.
Run the command only for an owner with erased heads of unknown attribution. No
current write leaves such a head, an owner without one needs no cutover, and
since ADR-0411 retired `recover-legacy` no command lifts a cutover again.

### Owner-reviewed bounded recall rollout (ADR-0220)

Three versions of the bounded exception exist, each with its own review
requirement; legacy passing-evidence admission is unchanged.

- `recall-bounded-evidence@1` and `recall-bounded-admission@1` (ADR-0220) need
  the completed human failure review described below.
- `@2` (ADR-0222) binds the owner-approved 37-case scope and needs the scoped
  human findings for exactly those cases, the cost and interruption summaries,
  and the residual-risk statement.
- `@3` (ADR-0223) is the supervised production trial. It carries the owner's
  actual instruction instead of a human review, starts with a 24-hour expiry,
  and renews only on a timely, explicit continue decision, up to seven days.
  Follow the [production trial guide](recall-production-trial.md) for its
  activation and renewal, and do not reuse the version-one assembly helper.
Do not retag the completed failed comparison as a passing M33 release. The
owner's approval of rollout scope is not a completed human failure review.

Before enabling it, retain and byte-verify the complete original collection,
failed attempts and every ledger. Obtain the actual human review of difficult
answers and all interruption/uncertain-cost items, including residual-risk
findings. Recompute the separate comparative criteria and retain every original
quality exception. Record exact measured/target file and dependency differences,
their individual dispositions, and verification receipts on the final target.
The compatibility claim must cover the actual release tree and effective values,
including the PostgreSQL schema, reader, formation and verified local encoder.
Unknown material differences require new matching evidence, not a copied hash.

Retain the previous effective configuration and a schema-compatible application,
documentation and website rollback revision using the rollback procedure above.
Rehearse evidence withdrawal and expiry against the release configuration before
cutover. The manifest must name the final reviewed commit, evidence hash, complete
target-input manifest, configured tenant/owner, rollback revision and a fixed
activation/expiry window no longer than seven days. No wildcard or descendant
inheritance is permitted. Supply the two files through the existing semantic
index evidence/manifest settings, with the local encoder and query preparation
enabled and unattended reconsolidation disabled. Existing request and USD 2 daily
indexing ceilings remain unchanged.

Complete CodeRabbit and exact-head CI before merge. Follow application/docs/
website delivery and verify public revision identities, authenticated owner
recall, and sparse fallback. Expiry or observed file/source mutation withdraws
the current admission handle and its query cache; restoring a file does not
revive that handle. For a confirmed access/lifecycle breach or unacceptable
obsolete answer, immediately disable `AGENT_MEMORY_SEMANTIC_INDEX_ENABLED`,
restore the retained configuration and restart. If an application rollback is
needed, use the compatible retained release without downgrading the database.
Verify readiness and public identities after either action, retain the incident,
and record the rollout outcome before any separately authorized extension.

### Standing owner activation of semantic retrieval (ADR-0290)

Production semantic recall and the knowledge semantic arm run on the owner's
standing decision, not a trial: the admission has no expiry, no check-ins and
no release census, and it is hard-bound only to the local encoder tuple. The
bounded routes above remain available for a future trial.

**Prepare the files** on the host as `veetbot`, from the current release with
the environment sourced, with the owner's exact instruction in a file:

```sh
.venv/bin/agent memory standing-admission --instruction-file /tmp/standing/instruction.txt \
  --reference <reference to the owner's message> \
  --rollback-build-ref <full commit of the retained previous release> \
  --out /tmp/standing
```

The command composes the live configuration exactly as startup does, refuses a
remote profile or a profile without query preparation, writes
`standing-evidence.json` and `standing-admission.json`, and prints their
digests and the embedding space key. It never prints the instruction back.

The standing admission binds no reader (ADR-0343). `reader_sha256` in the
operator's `memory/semantic-index.yaml` is not read under it and none is
required; the line may stay or be removed. Adding a model to the model list,
choosing another chat model or changing the reasoning effort needs no action on
the server. A bounded trial still binds the one reviewed reader named there.

**Install as root.** Move both files to `/etc/veetbot/recall/standing/`
(directory `root:veetbot 0750`, files `0640`), then in `/etc/veetbot/veetbot.env`
set:

```dotenv
AGENT_MEMORY_SEMANTIC_INDEX_ENABLED=1
AGENT_MEMORY_SEMANTIC_INDEX_EVIDENCE=/etc/veetbot/recall/standing/standing-evidence.json
AGENT_MEMORY_SEMANTIC_INDEX_MANIFEST=/etc/veetbot/recall/standing/standing-admission.json
AGENT_KNOWLEDGE_SEMANTIC_ENABLED=1
AGENT_KNOWLEDGE_SEMANTIC_PROVIDER=openai
```

The knowledge arm embeds with OpenAI's `text-embedding-3-small` on the existing
`VEETBOT_OPENAI_KEY` (public and internal text only); the memory index's local
encoder measured no paraphrase lift. Restart the API, the interactive and
asynchronous run workers and maintenance.

**Verify.** After the restart the API journal shows neither
`semantic_recall_unavailable_using_sparse` nor
`knowledge_semantic_unavailable_using_lexical`; a new private chat's
`memory.recalled` event carries the admission's binding digest; the
maintenance journal logs `knowledge_vectors_backfilled` rounds until the
owner's current documents are covered (64 chunks a round; a 403-chunk manual
takes seven rounds, about 2,300 windows) and, after the last round,
`knowledge_vectors_pruned` for a previous space; and `knowledge.search` in a fresh chat
returns a passage that paraphrases the question. Readiness alone still proves
nothing about semantic activation.

**When recall quality drops after a release or a model change,** check that
semantic recall is still running before anything else. A private owner chat's
`memory.recalled` event that carries no binding digest, and a recall trace whose
retrieval policy version has no `+semantic@` part, mean the run answered from
sparse recall. Under a bounded trial the run workers' journal then shows
`semantic_recall_withheld_reader_changed`, with the reviewed reader and the
reader the run selected: the chat model, its effort or the model list is no
longer the one the trial's evidence was measured with. Under the standing
admission no reader is bound, so look at the flag and the two installed files.

**Withdraw.** Set `AGENT_MEMORY_SEMANTIC_INDEX_ENABLED=0` and
`AGENT_KNOWLEDGE_SEMANTIC_ENABLED=0` and restart, or change or remove the
installed files: the knowledge arm reads the index's admission before every
provider call, so the files withdraw its OpenAI calls with memory recall, and
sparse recall and lexical search continue; a restart with the index enabled
but not admitted leaves the arm lexical as well. Only with the index flag off
does the knowledge flag alone govern the arm. A different encoder withdraws the
admission by itself; prepare and install the files again once the owner
decides.

### Application reliability diagnostics and optional alerts (ADR-0205)

Systemd signals the run workers' main processes first so they can finish
active work with their stdio servers. The stop timeout still bounds cleanup.
In the joint restart the scheduler starts after the async worker starts.
This orders process startup without guaranteeing a free worker slot.

After deploying the reliability changes, use the existing protected owner
operator environment to run `agent run reliability --hours 24 --json`.
It reports durable run outcomes, failure groups and current queue health without
selecting prompts, drafts, exception messages or tool result bodies. It does not
count API requests that failed before creating a run. A missing completion rate
means no observed outcomes, and completion latency includes approval waiting.

For a failed task, copy its native diagnostic reference and correlate it with
`diagnostic_id` in the appropriate service journal. API errors retain their
request ID; search journal `request_id` to find their diagnostic. First-party
locations, bounded cause classes, `error_fingerprint`, run/session/tool IDs and
`release_id` identify the failing code without recording exception text or local
variables. Group recurring errors by fingerprint within a release; compare code
locations across releases, since source movement can change fingerprints.
Keep journal access restricted to authorized operators.

To activate the optional application alarm after review and deployment:

1. Verify the PostgreSQL schema is current and the existing notification
   dispatcher and approved delivery destination work. Run the read-only report.
2. For an upgrade of an enabled monitor, stop its timer and let any active
   check finish. Save protected copies of the working unit and dedicated
   environment file. Keep those copies with the previous release's rollback
   instructions. Prepare the new configuration before replacing the unit.
3. Create or update `/etc/veetbot/reliability.env` from
   `deploy/ops/reliability.env.example`, owned by root and mode `0600`.
   Copy the database URL, deployment and authentication modes, owner tenant
   and principal IDs, and notification dispatch flag from the protected
   deployment configuration. Preserve the approved thresholds and verify the
   notification destination. Set `AGENT_RELIABILITY_MONITOR_ENABLED=1` for
   the trial check. Every release installs the `.service` files under
   `deploy/systemd/` itself, and a later release overwrites a hand-edited
   one. Install the matching release's
   `deploy/systemd/veetbot-reliability.timer` in `/etc/systemd/system/` by hand.
   The service process receives host-wide journal read access through
   `systemd-journal`. Enable it only on a host where that access is approved.
   The fixed unit list and owner filtering apply to the report.
4. Run `sudo systemctl daemon-reload`, then
   `sudo systemctl start veetbot-reliability.service`. Inspect the journal and
   outbox delivery. Exit 0 means no current threshold breach, 2 means a degraded
   observation was recorded, and 1 means the check could not complete. The unit
   accepts 2 as a successful measurement; timeouts remain failures.
5. Enable recurrence with
   `sudo systemctl enable --now veetbot-reliability.timer`. If the trial
   fails, keep the timer stopped while correcting the configuration. For a
   rollback, stop the timer and wait for the active check to finish. Restore the
   application release, its matching saved unit and protected environment file. Run `sudo systemctl daemon-reload`,
   then start the service once and verify the database alarms before restarting
   the timer. For a release without a monitor, disable the timer and reset the
   enable flag to `0`.

`agent run reliability --journal-hours 24 --json` performs the incident investigation
read-only in an operator environment with the configured owner and journal access.
The timer adds `--check --notify` to record each initial investigation and its
notification. In a new owner chat, `run.inspect` with operation `incidents` reads
recent findings. A journal read failure exits 1 even if the database alarm check
succeeded. A bounded sample reports `journal_truncated`. The incident scope and
limits are specified in [operational hardening](plan/operational-hardening.md#automatic-journal-investigations-adr-0366).

The optional MCP replay uses the same owner and database settings from
`/etc/veetbot/reliability.env` and the installed release's execution socket and
image tag. Install `deploy/systemd/veetbot-mcp-cleanup-replay.{service,timer}`
in the system unit directory, reload systemd, and enable and start
`veetbot-mcp-cleanup-replay.timer` to opt in. Disable and stop the timer to end
future checks. A tick runs `agent run replay-mcp-cleanup`. It prints `idle`
when no case is pending, `busy` when another tick holds the lock, and otherwise
the replay's verdict: `reproduced`, `not_reproduced` or `inconclusive`.
Infrastructure failure exits unsuccessfully and leaves the
case pending. The owner can inspect the receipt using `run.inspect` with
the `incidents` operation. The service needs the execution socket and a working
release-tagged code image. It runs independently of notification delivery.

The optional automatic repair worker prepares tested fixes for GitHub review. On the
installed release, configure the protected reliability environment with the
owner, enabled monitor and notifications, a nonzero journal window, and
`AGENT_INCIDENT_REPAIR_ENABLED=1`. The release must provide its matching code
image and `AGENT_EXECUTION_SERVICE_SOCKET`. Put only the worker's model
credential (`VEETBOT_OPENAI_KEY`) in root-owned, mode-0600
`/etc/veetbot/incident-repair.env`. Install
`deploy/systemd/veetbot-incident-repair.{service,timer}`, run
`systemctl daemon-reload` and
`systemctl enable --now veetbot-incident-repair.timer`. Confirm both monitoring
and repair timers are active. Check the service journal for the verdict and
confirm outbox delivery separately. To stop new work, clear the flag and
disable and stop the timer. An active oneshot can be stopped separately.

Before enabling repair detection, install the maintenance opt-in from the active
release. Verify `AGENT_COCKPIT_ENABLED=1`, the offline Cockpit builder, and the
repository GitHub App configuration. As root, run:

```sh
cd /opt/veetbot/current
install -m 0600 deploy/ops/incident-repair-publisher-off.env /etc/veetbot/
install -d -m 0755 /etc/systemd/system/veetbot-maintenance.service.d
install -m 0644 deploy/ops/incident-repair-publisher.conf \
  /etc/systemd/system/veetbot-maintenance.service.d/60-incident-repair.conf
systemctl daemon-reload
systemctl restart veetbot-maintenance.service
```

The drop-in starts with publication disabled and reads the active release’s
publisher settings only when present. Rolling back to an older release
automatically disables its proposal sweep on restart, preserving queued and
unconfirmed rows. Returning to a compatible release resumes their processing.

That protection is for a release with no publisher settings. A release that has
them but predates the reviewed exception paths of ADR-0372 keeps publishing
after a code-only rollback, and it cannot publish a repair of the asyncpg
termination replay. That incident has no application frame, so its receipt
carries the reviewed target as `repair_path` and no location. The earlier
publisher derives the target from the location alone and refuses the draft at
its file-set check, before it publishes or looks for an outstanding write. The
refusal writes nothing to `dev-veetbot`. It settles the draft as
`ops.repair.branch_blocked` and returns it, and a later release does not
publish it again by itself. So hold queued repairs with the pause drop-in
described below for the entire rollback to such a release as well, and install
it before the older release starts. Every draft then waits with its retry
budget, including one prepared at any point before the rollback; the older
release has no asyncpg replay and prepares none itself. Returning to a release
with these paths and removing the pause resumes them.

A draft the older publisher refused anyway is not prepared again: its case is
closed, and an incident is detected once per release and fingerprint.
`agent run review-repair CASE_UUID` shows its tested diff and any prepared
commit. Recover a prepared commit as described below, after looking for it in
the `dev-veetbot` history. Otherwise put the tested change through ordinary
review.

Allow the App to
create and fast-forward the exact `dev-veetbot` ref. Apply a separate ruleset
that prohibits force updates and deletion on that ref for every actor, including
the App and administrators. Confirm the maintenance
outbox sweep is running. The repair process itself needs no GitHub key.
Review pushed commits in the repository's `dev-veetbot` branch history. The
owner can look up the tested commit even if someone later changed its files.
Notifications distinguish those edits, a confirmed push, a blocked update and an
unconfirmed remote outcome after retries.

To hold queued repairs, add a later maintenance drop-in that loads
`EnvironmentFile=/etc/veetbot/incident-repair-publisher-off.env`. Run
`systemctl daemon-reload` and restart the maintenance unit. Confirm the worker is healthy with its proposal sweep disabled.
This pauses ordinary proposal publication too. If suspending GitHub access as
well, remove the App’s grant for the review branch after the worker stops processing
proposals. To resume, restore the branch grant first, remove the pause drop-in,
reload systemd and restart maintenance. Queued drafts retain their retry budget during the pause.
The separate repair timer controls preparation of new drafts. Keep the pause
in place for the entire rollback to a release without this publisher. Pending
drafts remain readable there. Its ordinary proposal worker cannot settle a
repair.

If a worker stopped between reserving and sending a ref update, or lost the
reply, the owner can recover the prepared commit on GitHub. Get its full SHA
from the case's `Prepared GitHub commit` line in `agent run review-repair CASE_UUID`.
Open that commit in the configured GitHub repository and verify its two files
and test evidence. To accept it, fetch that SHA in a clean checkout and push
`git push origin <prepared-sha>:refs/heads/dev-veetbot` without force.
A late original request targets the same commit. If the branch has advanced
and the push is rejected, review the intervening changes first. For unrelated
changes, cherry-pick the prepared commit on the current branch, preserving its
case trailer and exact tested files, and push normally. Maintenance recognizes
the matching commit and settles the case on its next reconciliation. A conflict
in a tested file needs a newly tested change. To decline the prepared commit or
retire the case after a conflict, run `agent run review-repair CASE_UUID
--close-unconfirmed` with the protected owner configuration. This releases the
draft, stops further reconciliation, and preserves the prepared SHA and owner
decision in the case history. An earlier request could still land on GitHub.
Inspect the branch there before making a subsequent change. To withdraw a queued
repair before a ref request is outstanding, use `agent run review-repair
CASE_UUID --withdraw`. The receipt records whether the publisher had already authorized uploading
the screened tree and commit to GitHub. If withdrawal wins that version check,
the worker cannot upload repair files. An upload already authorized may finish
after withdrawal and leave unreferenced objects on GitHub. A second version
check prevents an unreserved ref update in either case. A release filesystem or screening outage
leaves an unreserved repair queued for retry or withdrawal.

From the release directory with the protected reliability and release settings,
`agent run review-repair` lists recent cases. Use
`agent run review-repair CASE_UUID` for the outcome, control count and tested
unified diff. If the release or draft has since changed, the command reports it.
The owner can also inspect the incident in chat and open the named code draft.

`--check` alone is read-only. Adding `--notify` requires enabled notification
configuration and records alarm transitions, investigations and enabled repair
work. Concurrent
checks do not duplicate alerts; recovery and a later new episode each produce
one transition. Quiet traffic does not clear an error-rate alarm. Threshold
changes apply at the next observation; review them as operational changes.

This monitor cannot deliver when PostgreSQL, the host or the notification path
is down. Retain an independent external uptime/dead-man channel and complete
Milestone 15's backup/restore and host-hardening work. Deployment and activation
are separate from branch implementation; neither is implied by passing tests.

### Recall health and owner recall probes

`agent memory health --hours 336 --json`, run from the protected owner operator
environment like the reliability report, reads only the database and prints
content-free recall aggregates: runs with delivered recall and with citations,
returned and dropped-for-budget items by class as of each recall, the whole
recall's latency, store composition, lifecycle events by authority, and semantic
index coverage. It reads each trace's stored summary, never the trace document
(ADR-0338); `summarized_traces` below `traces` means the window reaches back
before the summary existed, and those older traces add nothing else. Read it
before and after a retrieval change and after a deploy; a citation rate of zero
with delivered runs above zero means the model is not emitting the citation
form, and a dropped-for-budget share dominated by one class names the ranking
lever to look at.

`agent memory probe --probes PATH --output PATH [--paths automatic,deliberate]
[--model-policy NAME] [--live-model]` replays incident probes through the run loop. It refuses
production and any database not named `veetbot_recall_probe_<name>`: restore an
owner-authorized `pg_dump --no-owner` of production into such a clone first.
The owner-private probe file lives at
`/etc/veetbot/recall/probes/owner-probes.v1.jsonl`, root-owned and mode `0600`,
never in Git; the report it writes holds identifiers, stages, ranks and
latencies only. Without `--live-model` the answer is scripted, so the Used stage
and answer correctness are not judged; with it the configured model answers and
costs apply.

A scripted run is still on a chat model (ADR-0343). It is routed to the policy
`--model-policy` names, or to the default chat model, and takes that model's
limits, provider pin and reader, while the scripted provider answers in its
place. No model is called and no provider key is needed. Name the policy the
owner's chats use, as Settings shows it, when a measurement depends on the
model. For the run to measure semantic recall the clone's environment must also
carry what production's does: the three `AGENT_MEMORY_SEMANTIC_INDEX_*`
settings, `AGENT_CONFIG_DIR`, the operator's configuration directory, the two
admission files and the local encoder's model directory, copied from the host
with the owner's approval and deleted with the clone. Every path of the report
lists the arms that ran; a run that measured semantic recall lists `semantic`.

The owner question set (ADR-0338, ADR-0339) is the standing measure for a recall
change: questions the owner asked, each with the stored facts it should reach,
split once into a development half a change may be tuned against and a held-out
half that is run and read but never tuned against. Before a change to candidate
selection, ranking, packing or the semantic index reaches `dev`, run both halves
on a fresh clone at the base revision and at the change, and keep the two
summaries with the change: expected evidence delivered, facts missed, and the
furthest stage each missed fact reached. An expected text that matches no stored
belief reports `not_stored`, which is a formation finding, not a recall one.
A fact named by text is delivered when any live memory that contains the text
is delivered (ADR-0346); pin a memory when one particular memory is meant.
Reports say which rule scored them: `owner-recall-probes@2` follows every live
memory that holds the text, `@1` followed the newest alone. Compare two runs
only under the same rule, and record an `@2` report on production only once
the release that carries the rule is live there.

The set lives in the database once `AGENT_RECALL_QUESTIONS_ENABLED=1` is set for
the API (and for the operator environment that runs the commands below); the
default is off. The owner keeps it at `https://api.veetbot.com/recall-questions`,
connecting with the owner token, which needs `memory.read` and `memory.write`.
Do not place a token in a URL. No proxy change is needed. The first version was
placed as two probe files beside the incident probes on 2026-11-20; load them
once, naming the half each joins:

```sh
agent memory questions import --probes /etc/veetbot/recall/probes/owner-questions.v1.dev.jsonl --split development
agent memory questions import --probes /etc/veetbot/recall/probes/owner-questions.v1.holdout.jsonl --split holdout
```

An import adds or updates by key, all of the file or none of it, and refuses a
key that already exists in the other half. To measure a change, run the stored
set on a clone and record the outcome on production, where the page then shows
each question as passed or missed:

```sh
agent memory probe --questions all --model-policy <chat model policy> --output /var/tmp/question-run.json   # on the clone
agent memory questions record --report /var/tmp/question-run.json         # on production
```

`record` prints `{"recorded": N, "stale": N, "unknown": N}`. A stale result was
measured against content the question no longer holds, because it was edited
after the clone was taken; run the set again on a fresh clone to replace it.

`agent memory questions export --split holdout --output PATH` writes a half back
out as a probe file readable by its owner alone, also when a file with wider
permissions was already at that path.

### Email memories kept by importance (ADR-0340)

A deploy changes no existing memory. New email memories take their retention
and standing as they form, and those memories follow their thread at each
later assessment and at each piece of owner feedback. A memory that formed
before the change is left as it was until the owner re-rates the live email
memories with one command, run as the operator from the current release:

```sh
agent memory rerate-email --owner TENANT/PRINCIPAL            # preview: counts only
agent memory rerate-email --owner TENANT/PRINCIPAL --confirm  # apply
```

The report is content-free: memories examined and changed, how many became
first-class or returned to a guess, and how many fall in each retention tier.
Run the preview first and keep its output. The command needs People enabled,
revives no expired memory (it puts back only one the owner's own feedback left past due, once that feedback no longer holds), and is safe to repeat; a second run changes
nothing. Run the owner question set on a clone before the first `--confirm`
and again after it, as for any recall change.

### Repeated email facts (ADR-0341)

New mail forms one memory per fact. The copies stored before that are merged
with one command, run as the operator from the current release:

```sh
agent memory merge-email-duplicates --owner TENANT/PRINCIPAL            # preview: counts only
agent memory merge-email-duplicates --owner TENANT/PRINCIPAL --confirm  # apply
```

The report is content-free: memories examined, facts stored more than once,
copies superseded, and copies left because they sit under a different subject.
The earliest memory of each fact stays and each copy is superseded by it, so
nothing is deleted. The memory kept takes its copies' latest evidence date and longest retention. Run the preview first and keep its output. A run can leave a copy for later when a new message renewed it meanwhile, so repeat the command until it reports nothing superseded; from then on a further run
changes nothing while no new mail has arrived. Run it before `agent memory rerate-email --confirm`, so the
re-rating works on one memory per fact.

### Conflict reconciliation (ADR-0248)

`agent memory reconcile-conflicts` re-evaluates every live `conflicts_with`
link under the predicate rule and reports the pairs it would unlink and the
review flags it would clear; `--confirm` writes the repair through the
governed path (one `memory.conflict_cleared` event per pair, fresh store
positions, no SQL). Run the dry run first and keep its output with the
authorization; the owner's affirmed home address and its seven partners are
the first production case.

### Possession merge (ADR-0283)

`agent memory merge-possessions` groups the owner's live direct possessions by
the narrow restatement key and reports the duplicate groups it would fold, the
canonicals it would promote and the single-character placeholders it would
retire; `--confirm` writes the repair through the governed path (the newest
copy becomes the active canonical with the group's corroboration, strongest
authority and durability, the rest are superseded with `memory.superseded`
events, fresh store positions, no SQL). Run the dry run first; the three provisional copies of the owner's car
formed between September and October 2026 are the first production case.

### Chat upload ingestion retry (ADR-0284)

`agent knowledge retry <artifact id>` returns a chat upload or a saved email
attachment (ADR-0296) whose automatic
ingestion failed or was refused to pending with a fresh attempt count, and
refuses a pending or ingested upload or an artifact of another origin; the
maintenance sweep ingests it on its next round and records the outcome on the
upload as usual. A failed attempt is logged as `upload_knowledge_ingest_failed`
with the error class, and the retries back off one minute and then fifteen.
The owner's 424-page car manual, failed three times on 2026-10-23, is the
first production case: run the retry, then read the maintenance journal for
the error class if it fails again.



### Owner-managed skill directory

Create a private directory owned by the service account on persistent storage.
For the packaged systemd units, run the following as an administrator.

```sh
install -d -m 0700 -o veetbot -g veetbot /var/lib/veetbot/skills
```

Set
`AGENT_MANAGED_SKILLS_ROOT=/var/lib/veetbot/skills` in the server environment.
Enable `AGENT_SKILL_AUTHORING_ENABLED=1` under the skill authoring rollout
policy and grant the owner `skill.write` for feedback-driven edits. Reload the
updated units and restart the API and workers with the same directory mounted.
For a custom location, include it in the units' writable paths.

Run the installer as the service account with the same database, owner identity, scopes and
`AGENT_MANAGED_SKILLS_ROOT` as the API. The CLI reads its process environment and local
`.env`. For example, export `AGENT_MANAGED_SKILLS_ROOT=/var/lib/veetbot/skills` in the
configured operator shell and run `agent skill install /path/to/weekly-review --enable`,
or ask Veetbot to create a procedure in chat. Open a new general chat to use
an approved revision. Back up the private directory alongside the database
and skill archive store. See the [skills guide](plan/skills.md#server-managed-skills).
