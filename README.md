<p align="center">
  <img src="assets/brand/veetbot-icon.svg" width="112" alt="Veetbot">
</p>

<h1 align="center">Veetbot</h1>

<p align="center">
  <strong>An AI agent that can do useful work, remember what matters, and show its work.</strong>
</p>

## Meet Veetbot

Veetbot is a self-hostable AI agent for work that takes more than a single
prompt. Give it a goal and it can use tools, keep track of context, remember
useful information, pause when it needs your approval, and continue after a
process restart.

It is designed for people who want a capable assistant without giving up
control. Every run leaves a durable record, important actions pass through
explicit policy, and you can inspect what happened instead of trusting a black
box.

### What it can do

- **Carry work through to completion.** Runs, tool calls, checkpoints, and
  results survive crashes and can be resumed safely.
- **Use the model you prefer.** OpenAI, Anthropic, and OpenAI-compatible local
  models share one provider-neutral interface.
- **Work with tools and the web.** Built-in tools, MCP servers, skills, public
  web search, page extraction, and browser automation use the same governed
  execution path.
- **Remember with context.** Long-term memory records where information came
  from, supports corrections and deletion, and makes retrieval decisions
  inspectable. The app lets you browse what it remembers and shape its
  persona.
- **Keep you in control.** Deterministic policy rules, scoped credentials,
  isolated execution, and approval prompts guard consequential actions.
- **Work with your mail and the people in it.** The optional Gmail integration
  searches and triages messages, prepares replies with matching files, and
  sends the message and attachments you approve. Save incoming files in the
  email conversation or ask to unsubscribe from bulk senders; People memory keeps track of who you know and
  write to, with the evidence behind each fact.
- **Handle work while you are away.** Durable schedules, offline results, and
  notifications let useful work continue beyond an open chat window.
- **See what matters at a glance.** The optional Cockpit is a board of live
  widgets in the Apple client. Ask in chat and Veetbot writes one, builds it in
  an isolated sandbox, and publishes it only after you approve the change.
- **Keep your own records and files in reach.** Optional owner records hold
  numeric series and small tables you ask it to track, chats file into
  folders, and on a Mac you choose it can read or change files only in the
  folders you share, at the access level you set.
- **Meet you where you work.** Use the command line, the versioned HTTP API and
  event stream, the downloadable terminal client, the native Apple client, or
  an optional paired Telegram chat. Phone calls, texting through your own
  iPhone and a WhatsApp business number are optional channels whose live
  acceptance is still in progress.
- **Make behavior testable.** Reproducible evaluations and named release gates
  turn agent quality, safety, and recovery into things a team can verify.

[Milestones](docs/status/milestones.md) lists all 36 workstreams and their
remaining acceptance checks. Milestones 0 through 14 and seven parallel
milestones are complete. The other fourteen, among them Gmail, People,
Cockpit, owner records, calling, SMS and WhatsApp, have shipped code and open
acceptance checks. Operational hardening is next. The production
application monitor tracks failures and queue health. Independent outage
alerts and verified backup restoration remain open.

Public product and policy pages are available at
[www.veetbot.com](https://www.veetbot.com/), with technical documentation at
[docs.veetbot.com](https://docs.veetbot.com/). The website source and its local
verification commands live under [`website/`](website/README.md).

## Developer guide

The quickest way to understand Veetbot is to run its deterministic local demo.
It exercises PostgreSQL persistence, the worker queue, a real built-in tool, and
the event log without requiring a model API key.

### Prerequisites

- Python 3.12 or newer
- Node.js 22.13 or newer
- [uv](https://docs.astral.sh/uv/)
- Docker with the Compose plugin
- `make`
- [Pandoc](https://pandoc.org/), required by `make docs` and by the
  documentation gate that `make check` runs

The commands below assume a macOS or Linux shell and start from the repository
root.

### 1. Install the project

Doppler holds the development secrets and `.env` is a generated cache of
them. Fetch them, then install the locked development dependencies:

```bash
make env-pull
make install
```

`make env-pull` needs the [Doppler CLI](https://docs.doppler.com/docs/install-cli)
and access to the `veetbot` project. [`doppler.yaml`](doppler.yaml) pins the
project and config, so no `doppler setup` is required; rerun the target after
changing a secret and once in each new worktree. Without Doppler access, run
`cp .env.example .env` instead.

Either way the default environment uses development authentication and a
scripted fake model, so the first run is local, deterministic, and free. Use
`localhost`, `127.0.0.1`, or `[::1]` (with the API port if needed) to connect
to the development API. Development authentication requires both a loopback
connection and one of these local request hosts.

### 2. Start PostgreSQL

Start the pinned PostgreSQL 16 container and apply the migrations:

```bash
make db-up
make migrate
```

The development database listens on `127.0.0.1:5432`. Veetbot never applies
migrations during application startup, so run `make migrate` whenever you pull
new migrations.

### 3. Start a worker

Keep this command running in its own terminal:

```bash
uv run agent worker --role worker
```

The worker leases queued runs, executes model and tool steps, and writes their
events back to PostgreSQL.

### 4. Submit your first run

In a second terminal, run the built-in calculator demo:

```bash
uv run agent run "What is 17 multiplied by 23?"
```

You should see progress on stderr and `391` on stdout. That result travels
through the same durable run and tool lifecycle used by real model providers.

### 5. Connect a real model (optional)

Add the credential for the provider you want to use to Doppler, which prompts
for the value so it stays out of your shell history, then regenerate `.env`:

```bash
doppler secrets set VEETBOT_OPENAI_KEY
make env-pull
```

Without Doppler, set `VEETBOT_OPENAI_KEY` or `ANTHROPIC_API_KEY` in `.env`
directly.

Restart the worker after changing `.env`, then create a run with a declared
model policy:

```bash
uv run agent run --model-policy balanced "Summarize this repository"
uv run agent run --model-policy flagship "Review the architecture"
```

`balanced` uses OpenAI and `flagship` uses Anthropic. For a credential-free
local model, start Ollama with the configured `qwen3:8b` model and use:

```bash
uv run agent run --model-policy local "Explain the event-driven run loop"
```

Model policies, provider profiles, pricing snapshots, and capability limits
live in reviewed YAML under `src/agent_core/models/`.

### Run the API and terminal client

With the database and worker already running, start the local API in another
terminal:

```bash
uv run agent api
```

It listens on `http://127.0.0.1:8000`. Build and open the dependency-free
terminal client with:

```bash
make client-build
python build/veetbot-client.pyz
```

The [client guide](docs/client.md) covers remote URLs, authentication, session
resume, approvals, and reconnect behavior. The native iOS and macOS client has
its own [setup guide](clients/apple/README.md).

### Everyday development commands

| Command | What it does |
| --- | --- |
| `make check` | Run formatting, lint, types, fast tests, the real-browser partition, deployment, documentation, website, and Cockpit checks with two concurrent jobs |
| `make format` | Apply Ruff formatting and safe lint fixes |
| `make test` | Run every Python test except the live and browser-image ones |
| `make test-static` | Run unit and structural tests with two workers |
| `make test-contract` | Run shared contracts against in-memory and fake adapters |
| `make test-integration` | Run tests that need PostgreSQL or another local service, against a scratch database (below) |
| `make docs` | Build the MkDocs site and standalone HTML documentation |
| `make docs-serve` | Serve the documentation locally with live reload |
| `make test-website` | Reuse matching local dependencies, build, test, and lint the public static website |

`make check` does not require a database or provider credential. Static and
contract tests block network access; only explicitly enabled live tests may
contact model providers and incur cost. The provider-assisted memory evaluator
currently makes 25 bounded provider calls (at most USD 1.25 under its per-call
ceiling). `make check` does not run the integration suite; hosted CI does, and
the recipe below runs it locally.

### Running the checks safely

Run tests in the [local sandboxes](docs/plan/development-toolchain.md#local-test-sandboxes).
The Linux container keeps browser windows off the desktop. For example, to
check the browser routing and CI configuration:

```sh
scripts/run_in_linux_container.sh 'uv run pytest -q tests/unit/test_browser_host_guard.py tests/unit/test_toolchain.py'
```

For end-to-end work, follow the disposable PostgreSQL recipe in that guide.
After migrations, select `tests/integration/test_api_runtime_m5.py` to exercise
a lost response, a worker restart, replay and deletion. Add
`tests/integration/test_golden_journeys.py` for approval, scheduling, memory
and file delivery. Run the full integration partition before relying on the
result. **The fixture clears application tables.** Only the test database gets
`VEETBOT_TEST_DATABASE_DISPOSABLE=1`.

The [prerequisite table](docs/plan/development-toolchain.md#tests-with-additional-prerequisites)
covers Apple, media, live providers and reviewed release checks. Use
`make check` in the appropriate sandbox as a fallback. For serial debugging,
use `make check CHECK_JOBS=1 STATIC_TEST_WORKERS=0`. CI installs website
dependencies cleanly. Force a clean local install with
`WEBSITE_INSTALL_FORCE=1 make website-install`.

### Configuration and project conventions

Secrets, addresses, and deployment identity belong in Doppler, from which
`make env-pull` generates `.env`; reviewed tuning values belong in the YAML
file owned by the relevant package. Optional web, browser, typed-judgment,
scheduling, notification, email, calendar, trajectory-export, memory API,
Scale VP, owner-added MCP server, integration-key, records, and Cockpit
features are disabled by default. Their available environment switches are
documented in [`.env.example`](.env.example). The switches for calling,
agent-written jobs, code mode, Mac folder access, and SMS are described in the
[deployment runbook](docs/deployment.md), and those for messaging surfaces in
the [Telegram](docs/telegram-surface-runbook.md) and
[WhatsApp](docs/whatsapp-integration-runbook.md) runbooks.

The initial public-web comparison keeps the incumbent provider for half of each
capability and routes the other half to Keenable:

```bash
WEB_SEARCH_PROVIDERS=tavily:50,keenable:50
WEB_FETCH_PROVIDERS=firecrawl:50,keenable:50
TAVILY_API_KEY=...
FIRECRAWL_API_KEY=...
KEENABLE_API_KEY=...
```

Weighted entries must be unique positive integer percentages summing to 100.
The backward-compatible singular selectors may instead name `firecrawl`,
`tavily`, `keenable`, or `disabled`. Provider keys are resolved by the
credential broker at call time and are never exposed to the model.

For image and video generation, add `TENSORSCALE_API_KEY` to Doppler and run
`make env-pull`, then restart the API and workers. New chats offer
`image.generate` (SenseNova U1.5, PNG) and `video.generate` (LTX-2.5 Fast,
5- or 10-second MP4 with audio). Both take a text prompt, require approval,
and attach the generated file to the reply. Token-authenticated owners need
`media.generate` and `artifact.write` in `AUTH_SCOPES`; the TensorScale key
must permit both models, including the `ltx2-5-fast` scope. Existing chats keep
their tool roster. To prompt with pictures, enable the existing attachment
uploads (`AGENT_ATTACHMENT_UPLOADS_ENABLED=1`) and grant `artifact.read`.
Attach PNG/JPEG/WebP images and ask for an edit, combination, or animation.
`image.generate` accepts up to eight ordered references (20 MiB each, 64 MiB
total); `video.generate` takes a first frame and optionally a last frame
(10 MiB each). Both use `reference_image_ids` from the chat's attachments or
previously generated images; omit them for text-only generation. For example:
"Put the subject from image 1 in the scene from image 2" or "Animate this
photo for five seconds." Provider charges are separate from model-token accounting;
a failed or timed-out request is never retried automatically. See
[ADR-0140](docs/adr/0140-tensorscale-media-generation.md).

Before changing the codebase, read [AGENTS.md](AGENTS.md). It explains the
authorized milestone, required reading lane, test-driven workflow, and
completion-report requirements. The main technical references are:

- [Engineering plan](docs/plan/engineering-plan.md) — normative requirements
- [Current milestone](docs/plan/current-milestone.md) — authorized work
- [Architecture decisions](docs/adr/) — decisions and tradeoffs
- [Security model](docs/security.md) — trust boundaries and controls
- [Deployment runbook](docs/deployment.md) — production installation,
  validation, rollback, and recovery

Markdown and YAML are canonical. Do not edit generated files under `site/` or
`dist/`.
