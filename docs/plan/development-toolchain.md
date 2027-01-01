---
title: Development Toolchain
status: design
canonical: true
---

# Development toolchain

Milestone 0 asks for eleven things and describes two of them. "Makefile"
is one word; the eight commands it must provide are listed in a fence
three subsections later, and not one of them says what it runs. "Docker
Compose with PostgreSQL" names no version, port, volume, or database.
"CI pipeline" names no workflow file, and the only CI shape in the corpus
is four jobs in a specification the milestone does not cite. "Structured
logging bootstrap" appears once in the entire documentation set.

None of this is design work in the sense the nine mechanism
specifications are. It is the part of Milestone 0 that a competent
implementer would guess at, and the cost of guessing is not a wrong
guess — it is nine different guesses across nine sessions, and a
`make check` whose contents drift from what CI runs until the two stop
agreeing about whether the build is green.

This document fixes the toolchain so the guessing stops. It adds no
requirement to any milestone. Every command, target, and job below is
already required somewhere in the corpus; what is new is what each one
contains.

## What this document is responsible for

The governing rule is that **`make check` and CI must be the same
thing**. Section 21 states one Milestone 0 acceptance criterion about
continuous integration — "CI executes `make check`" — and
[evaluation-harness.md](evaluation-harness.md) specifies four jobs with
different needs, one of which requires a database and one of which is
skipped without credentials. Both are satisfiable at once only if
`make check` is defined as the union of the jobs that need neither, and
CI is defined as running that target plus the ones that do.

Three consequences follow.

1.  A developer who runs `make check` and sees it pass has run exactly
    the four CI jobs that gate a pull request without a database. They
    have not run the integration job; the Makefile says so by giving it
    a separate target rather than folding it in silently.
2.  Adding a gate means adding it to one place. A gate registered under
    `static` is picked up by `make check` and by CI job 1 without
    either being edited, because both select by marker rather than by
    listing files.
3.  CI never runs a command that does not exist in the Makefile. The
    workflow file is a schedule and an environment; it is not a second
    definition of what the project checks.

## The project file

`pyproject.toml` pins the stack from Section 2.2 and defines the wheel.
It packages the agent core, the Gmail, Bland, Scale VP and Calendar MCP
adapters, and the Final Cut adapter and Mac worker (ADR-0359).

```text
requires-python      >=3.12
build backend        hatchling, src layout
console script       agent = agent_core.cli.main:app
console script       browser-profile-service = agent_core.browser_control_plane.main:main
dependency groups    dev, test, docs
lockfile             uv.lock, committed
```

The console script is what makes `agent run`, `agent worker`, and
`agent api` the commands Section 17 writes rather than
`python -m agent_core.cli`. Section 25's `uv run agent chat` depends on
it existing from the first commit.

Tool configuration lives in `pyproject.toml` rather than in per-tool
files, so that a reader who wants to know what lint means opens one
file:

```text
[tool.ruff]              line length 100, target py312
[tool.ruff.lint]         E, F, I, N, UP, B, A, C4, SIM, TID, RUF
[tool.mypy]              strict, no implicit Optional, warn unused
                         ignores, disallow untyped defs
[tool.pytest.ini_options] asyncio_mode = auto, markers declared,
                         --strict-markers, --strict-config
```

`--strict-markers` is what turns a typo in `@pytest.mark.liv` from a
silently-skipped test into an error. It matters more here than in most
projects, because Section 20.4's live tests are defined by a marker and
a missing marker means a test that quietly never runs.

The three dependency groups serve the audiences in Section 25, with `dev`
for someone editing the code, `test` for CI, and `docs` for the
documentation build. CI installs the locked project through `make install`.

## Structured logging

Section 19 gives eight structured-log fields and one sentence of
context. It never says what emits them, in what format, or when the
bootstrap runs. Milestone 0 lists "Structured logging bootstrap" as a
deliverable with no elaboration anywhere in the corpus.

**`structlog` over the standard library's `logging`, configured once in
`agent_core/observability/logging.py`, called from phase 1 of the
composition root.** Phase 1 is where it belongs because a settings
validation failure is the first thing that can go wrong and the first
thing worth a structured log line. Nothing before that point may log.

The output format follows the deployment mode, which is one of the eight
fields in `Settings`:

```text
development   console renderer, colours, one line per event
production    JSON lines on stdout, one object per event
```

Two renderers rather than one because a JSON log in a terminal is
unreadable and a console log in a log aggregator is unparseable, and the
deployment mode is already the value that distinguishes the two
audiences.

### The context variables

Section 19's eight fields are not eight arguments passed to every log
call. Five of them are context variables bound once and inherited by
every event emitted inside that scope:

```text
bound at            variable
------------------  -------------------------------------------
request middleware  request_id
run start           run_id, session_id, tenant_id
tool invocation     tool_invocation_id
span entry          trace_id, span_id
```

`timestamp`, `level`, and `message` come from the processor chain.
`trace_id` and `span_id` are read from the active OpenTelemetry span
rather than passed, which is what makes Section 19's stated goal —
"tracing, metrics, and log correlation" — true without every call site
threading a trace id.

### Redaction is a processor, not a convention

Section 19 lists eight things that must not be recorded by default and
Section 22 requires secret redaction as a control. A processor in the
chain enforces both, because a convention that every developer must
remember is a control that fails on the first hurried commit.

The processor drops or replaces:

```text
any key matching  secret|token|password|api_?key|authorization
any value matching the provider key prefixes the profiles declare
any key named     prompt|messages|reasoning|tool_result|content
```

The third family is truncation rather than removal — the first 200
characters and a length — because a log line that says a tool returned
something is useful and a log line carrying 40 KB of tool output is the
thing Section 19 forbids. A call site that genuinely needs full content
writes it to an artifact and logs the artifact id.

The processor is covered by a security test: Section 20.4 already lists
"Secret redaction" as a required security test, and this is the code it
tests.

### What actually runs through the chain

Two things kept the design above from being true until 2026-09-21, and the
repair records them so they do not recur.

**Standard-library loggers are the platform's loggers.** Every module logs
through `logging.getLogger(__name__)` with its fields in `extra`, and none
binds a `structlog` logger. The bootstrap therefore installs one root handler
whose formatter runs the same processor chain over a standard-library record
— its `extra` fields included — so a record and a native `structlog` event
render identically, carry `timestamp` and `level`, inherit the context
variables, and pass the redaction processor. Under ADR-0205, exception records
carry bounded class chains and code locations instead of rendered tracebacks:
exception messages and source lines can contain private mail even when they
contain no recognizable credential. The same safe processor applies to every
service logger, including background cleanup. A handler that prints only the message would
drop every field and skip redaction; that is what ran before.

**A long-running service configures logging at phase 1; a one-shot command
does not.** Each composition root takes `service_logging`, and the service
entry points — the API, every worker role, the call worker and the call
ingress — pass it. Phase 1 then calls the bootstrap before anything else
logs. A one-shot command's standard output is its result, and the test suite
builds compositions by the hundred, so neither opts in and both keep Python's
default: warnings and errors on standard error, as bare messages. The
bootstrap removes only the handler it installed, so a second call, or a test
harness's own capture handler, is left intact.

**First-party lines are recorded from `INFO`; everything else from
`WARNING`.** The root logger stays at `WARNING` and the `agent_core` namespace
is set to `INFO`. HTTP client libraries log each request line at `INFO`, and
at least one integration carries its credential in the URL path; the split
keeps those lines out of the service log without a per-library list.

## The Makefile

Section 21 requires eight targets. Six of them are one command each;
the interesting ones are `check`, `test`, and `migrate`.

```text
target      runs
----------  ---------------------------------------------------
install     uv sync --all-groups
format      uv run ruff format . && uv run ruff check --fix .
lint        uv run ruff format --check . && uv run ruff check .
typecheck   uv run mypy src client tests scripts/build_client.py
test        uv run pytest -m "not live and not browser_image"
check       test-fast test-browser test-website test-cockpit lint typecheck
            test-deploy docs-check
db-up       docker compose up -d postgres && wait-for-healthy
migrate     uv run alembic upgrade head
```

Fourteen targets exist that Section 21 does not list: twelve because CI needs
them and rule 3 above says CI may not invent commands, and two local ones:

```text
target            runs
----------------  -------------------------------------------
test-static       pytest -n 2 --dist loadscope -m static
test-contract     pytest -m "not static and not integration
                  and not live and not browser"
test-fast         test-static then test-contract
browser-install   playwright install --with-deps chromium
test-browser      required Chromium partition with content-free baseline
test-integration  pytest -m "integration and not sandbox
                  and not browser_image"
test-live         three provider smokes and five synthetic recall decisions
test-live-replay  five private local replays with the original captures
test-people-load  controlled People benchmark on disposable PostgreSQL
docs              mkdocs build --strict, then the Pandoc single file
website-install   validated local reuse or npm ci; always npm ci in CI
test-website      website-install, static export tests, and lint
cockpit-install   the same installer for the cockpit/ workspace
test-cockpit      cockpit-install, Chromium and WebKit, kit, builder
                  and realm tests, then ESLint and tsc
```

Twenty-three more serve checks, CI steps, or operators; the Apple lanes and
`env-pull` are described below. `docs-check` runs
`scripts/check_docs.py` and `test-deploy` the release, rollback, and Nginx
deployment script tests; both are inside `make check` and CI's static job,
which also runs `client-build` to build the downloadable client zipapp.
`citations-fix` updates the citation ledger after an edit moves cited lines.
`docs-serve` serves the documentation locally, `sandbox-image` builds the
development sandbox image, `cockpit-builder-image` builds the development
Cockpit builder image, which `test-sandbox` also needs
([cockpit.md](cockpit.md)), `code-sandbox-image` builds the development image
behind `code.test` (ADR-0281), and `production-check` validates a host-native
production deployment. `browser-image` builds the browser-profile service
image, and `test-browser-image` measures what its browser asks for on its own
(ADR-0152); both need Docker and stay outside `make check`.
`cockpit-widgets-worktree` checks out the public `cockpit/widgets` branch under
`.worktrees/` so a person can build widgets against the kit on `main`
([cockpit.md](cockpit.md)).
`cockpit-runtime-build` builds the board's runtime and fails on an empty
manifest; the macOS CI job runs it before its Swift tests. `cockpit-runtime`
runs it and then exports the runtime to the local artifact root, as a
release does, so a local server can serve Cockpit.

`make check` is `test-fast test-browser test-website test-cockpit lint
typecheck test-deploy docs-check`. `test-fast` is `test-static` followed by `test-contract`;
those Python checks plus the independent browser lane and the Node website and
Cockpit lanes are
CI jobs 1, 2, 9, and 11 exactly — everything that needs neither a database nor a
credential, partitioned rather than overlapping. This is the whole of
the reconciliation the governing rule demands. A developer with no Docker
daemon running can still satisfy the criterion in Section 24 that says
"`make check` succeeds"; a developer with one runs `make db-up`, migrates a
scratch database, and runs `make test-integration` against it with the
disposable opt-in described below, and has run the third job as well.

Locally, `make check` schedules two independent Make jobs by default, starting
the Python and browser lanes first. Static tests use two load-scope workers;
contract tests follow static tests and stay serial. `CHECK_JOBS=1` and
`STATIC_TEST_WORKERS=0` provide a serial diagnostic run. `PYTEST_ARGS`, empty
by default, appends pytest arguments to `test-static`, `test-contract`, and
`test-integration`; CI's Smarter Testing suites pass the selected test files
and the report path through it (ADR-0228). All targets remain in
one Make dependency graph, so explicitly naming `docs-check` or `test-static`
beside `check` does not execute them twice. Run the aggregate once on final
inputs; repeat a passed check only after its inputs change. No test-result
cache or reduced test selection replaces a required check.

`website-install` reuses a successful local install only when SHA-256 hashes
match the package manifest, lockfile, Node version/platform/architecture/path,
npm version, and effective npm configuration, and `npm ls --all --json` reports
a healthy dependency tree. The ignored success stamp lives in `node_modules`,
is removed before reinstalling, and is written only after `npm ci` succeeds.
Only the digest of npm configuration is persisted. Missing or unhealthy
dependencies trigger reinstall; `CI` or `WEBSITE_INSTALL_FORCE=1` forces a clean
install. Export builds, rendered-route tests, installer regressions, and lint
still run every time. Dependency reuse assumes local package contents have not
been manually modified; force an install when repairing such modifications.

`make test` selects Python tests other than live and browser-image cases.
It includes database integration and needs the disposable database.
`make test-fast` runs the static and contract partitions. `make check`
adds the required browser partition and the other checks above. Run
`make test-integration` separately for the PostgreSQL partition.

Integration tests use a disposable database, and a run must say so. The
per-test fixture clears prior synthetic application records before migration
round trips too, considering only tables present in an empty or older schema and
retaining `alembic_version`. CI's `DATABASE_URL` is the same as the compose
database's, so no property of the URL can tell a scratch database from the
shared development one. The reset therefore runs only when
`VEETBOT_TEST_DATABASE_DISPOSABLE` is exactly `1`; otherwise every case skips
with a message naming the opt-in and how to create a scratch database. The CI
integration job sets it for its secondary container, which exists only for that
run; no shared local file sets it. `tests/integration/disposable_database.py` is
the only module in that directory that reads `DATABASE_URL` or issues `TRUNCATE`
or `DROP TABLE`, `DROP SCHEMA`, or `DROP DATABASE`, and a module that replaces
the directory's reset fixture runs no destructive statement of its own; a static
test enforces all three.
Production downgrade guards remain enforced; tests of populated migrations
create their own records after isolation and verify that data loss is refused.
Large SQL fixtures refresh planner statistics between related-table insert
stages inside one transaction and bound setup statements with a finite timeout.
This keeps synthetic foreign-key validation from dominating the behavior tested.

`db-up` waits. `docker compose up -d` returns as soon as the container
is created, which is several seconds before PostgreSQL accepts
connections, and a `make db-up migrate` that fails intermittently is
the first thing a new contributor hits. The target polls the compose
healthcheck rather than sleeping a fixed interval.

`migrate` does not start the database and `db-up` does not migrate.
Section 25's documented sequence runs them in order as two commands,
and ADR-0024 already forbids the composition root from migrating on
boot; a Makefile that chained them would make the two-process case
look like a one-command case.

### What `make install` assumes

`uv sync --all-groups` installs the `dev`, `test`, and `docs` groups.
It does not install Docker, and it does not download a browser, a
linter binary, or a schema tool at run time. Section 22 forbids silent
runtime downloads and the same discipline applies to the toolchain: if
a check needs a binary, the binary is a declared dependency or the
check fails with a message naming what to install.

### Where the development secrets come from

Doppler holds them and `.env` is a generated cache. `make env-pull` downloads
the pinned config in env format and replaces `.env` atomically at mode 0600;
a failed fetch leaves the previous file in place rather than truncating it.
The target prints no secret value, and `--no-fallback` keeps the generated
`.env` the only plaintext copy on disk. `doppler.yaml` pins the project and
config, so the target works in any clone or worktree with no prior
`doppler setup`.

`install` does not depend on `env-pull`. A fresh clone and the sidecar have no
Doppler credentials, so `cp .env.example .env` remains a supported path, and
the loader's precedence is unchanged: `.env` first, then the process
environment. Production is unaffected; its units read
`/etc/veetbot/veetbot.env`.

### Local test sandboxes

Development tests run inside a local VM or container. Apple package tests use
`scripts/run_apple_ui_macos_vm.sh make test-apple`. Run
`scripts/run_apple_ui_macos_vm.sh make test-apple-ios-package` to exercise
the iOS-specific Swift package branches on an iPhone simulator. The hosted
iPhone job runs these suites on node zero after its UI shard.
For Apple UI tests, run the
platform targets sequentially inside the guest to avoid nesting Tart runners:

```sh
scripts/run_apple_ui_macos_vm.sh /bin/sh -c 'make test-apple-ui-macos && make test-apple-ui-ios'
```

Linux Python, browser, website and Cockpit tests use
`scripts/run_in_linux_container.sh <command>`. Its image includes the locked
Python dependencies, Chromium/WebKit with Xvfb, Node/npm, FFmpeg, FFprobe,
Pandoc and the Docker CLI.
Use a local Docker context backed by a dedicated test VM for Docker-dependent
tests. Explicitly grant that runner access to the VM's Docker daemon:

```sh
VEETBOT_TEST_DOCKER=1 scripts/run_in_linux_container.sh make test-sandbox
```

That opt-in mounts the selected engine's socket, allowing the test process to
build images and manage containers and volumes in that VM. Use it only for
trusted repository tests in the dedicated test engine.

For PostgreSQL integration tests, create a separate network and disposable
database in that same engine. Supply both the network and the explicit reset
opt-in to the runner. The hostname is the database container's network alias:

```sh
(
set -e
docker build -f deploy/postgres.Dockerfile -t veetbot-postgres:test .
test_network="veetbot-test-$(date +%s)-$$"
docker network create "$test_network"
test_password=$(openssl rand -hex 16)
test_credentials="test:$test_password"
test_database=$(docker run -d --rm --network "$test_network" --network-alias postgres \
  -e POSTGRES_USER=test -e "POSTGRES_PASSWORD=$test_password" -e POSTGRES_DB=test veetbot-postgres:test)
trap 'docker stop "$test_database"; docker network rm "$test_network"' EXIT
until docker exec "$test_database" pg_isready -h 127.0.0.1 -U test -d test; do sleep 1; done
VEETBOT_TEST_NETWORK="$test_network" VEETBOT_TEST_DATABASE_DISPOSABLE=1 \
  DATABASE_URL="postgresql+asyncpg://${test_credentials}@postgres:5432/test" \
  scripts/run_in_linux_container.sh 'uv run alembic upgrade head && make test-integration'
)
```

To measure People recall, replace `make test-integration` in that isolated
run with `make test-people-load`. Keep the VM idle during measurement.
The target sets the load selector. It cannot authorize a database reset.

The runner forwards the database variables only with a requested network and
the exact disposable opt-in. The existing destructive-reset guard still checks
that opt-in inside the container. A shared development or production database
must never be used for this workflow.

### Tests with additional prerequisites

Review `pytest -rs` output alongside the [milestone census](../status/milestones.md#at-a-glance).
A skip is a collected test whose prerequisites were missing. A placeholder
has no executable check yet. A test outside normal discovery may still be
run by a dedicated gate or platform job.

The December 22 audit found no unconditional pytest skips or expected failures.
The eleven source-recovery cases in `tests/contract/source_recovery_cases.py`
run through both repository adapters. The twelve reviewed release cases below
require explicit selection. The nightly and manual live jobs require eight passing cases.
A skip, missing case, empty selection or provider error fails the job.
Private captures are selected separately in the local Linux sandbox.

| Tests | When they run |
| --- | --- |
| Provider and typed-judgment smokes in `tests/live` | `make test-live` sets `RUN_LIVE_MODEL_TESTS=1` and requires all three providers. Five fictional scenarios exercise the same recall assertions as the private captures. See [live test setup](https://github.com/avitus/veetbot/blob/main/tests/live/README.md). |
| Milestone 33 reviewed release (`tests/gates/general_memory_recall_m33.py`) | Select this file explicitly and supply `VEETBOT_M33_GATE_INPUTS`. Its twelve cases verify reviewed release evidence outside routine pytest discovery. |
| Media decoding, camera timing, clip scoring and the PostgreSQL catalog-to-render journey | FFmpeg and FFprobe. Each static and integration node verifies the SHA-256 of the pinned Linux x86-64 FFmpeg 8.1 build and checks for per-stream frame timing and MOV external-reference controls before test discovery. Ubuntu 22.04’s 4.4 package lacks both options. |
| Native stabilization round trip and process ownership | The round trip needs Final Cut Pro and FFmpeg on the editing Mac. The process check requires macOS process birth timestamps. Linux skips both. |
| People representative-first-page load check | Disposable PostgreSQL and `RUN_PEOPLE_LOAD_TESTS=1`. |
| PostgreSQL integration and real-browser tests | A disposable database or installed Chromium in their respective partitions. Skips count as missing browser evidence in the required lane. |
| Native Email, Unsubscribe, Folders, and Cockpit acceptance | Xcode and the target device or VM. Six navigation cases check wide layouts and skip on an iPhone. Two hosted-board Swift tests require the built Cockpit runtime. The macOS CI job runs `make cockpit-runtime-build` before Swift tests, requires a nonempty manifest, and includes `cockpit` and the npm installer in its verification key. |
| SVP credential persistence and deploy-identity calling permission checks | A non-root process that respects directory permissions. |
| iOS-only branches of the Swift package tests | `make test-apple-ios-package` runs the composer, settings layout, device sign-in and Markdown suites on an iPhone. The macOS package suite and both simulator UI suites run separately. |
| Owner procedure TLS floor check | An OpenSSL executable capable of serving the legacy TLS version under test. |
| Duplicate and stale release-evidence fixtures | An artifact in the bundled evidence directory. A separate test requires a nonempty bundle. |

### Optional remote validation on a sidecar

`.chunk/config.json` lets the CircleCI `chunk` CLI run the same gate on a
disposable Linux sidecar. `chunk validate` runs `install` (`make install` and
`make website-install`) and then `check` (`make check`), both marked remote.
Its `environment` records how a sidecar is prepared: uv 0.13.9, Node 22.23.5
and Pandoc, installed and checksum-verified as in CI.
`validation.sidecarImage` names the prepared snapshot that new sidecars boot
from. Active-sidecar and validation-pool files under `.chunk/` are
per-developer and ignored. The sidecar adds no command, so a passing remote
`make check` satisfies the same criterion as a local run. Run `chunk validate` rather than `chunk sidecar sync`
from a git worktree: plain sync copies the worktree's `.git` pointer file,
while validate sends a git bundle into a real repository. Use Chunk only at the owner’s request. For development, run Linux tests via
`scripts/run_in_linux_container.sh` and Apple package and Mac UI tests via `scripts/run_apple_ui_macos_vm.sh` in the local Tart guest.

A change is verified in full once, on the final head proposed for `main`, by
the requested hosted run (ADR-0257); that run's jobs cover everything
`make check` does. While a change is developed or reviewed, and when a small
change is pushed to `dev`, run the focused tests for what changed plus
`make lint`, `make typecheck`, and, for documentation, `make docs-check`. Run
focused browser cases with `make test-browser-cases`, which a Mac sends to a
local container (below); use the sidecar as the fallback for a full
`make check` when hosted CI is unavailable, not as a per-push gate. The workflow section below defines when the hosted jobs run.

## Required real-browser verification

ADR-0156 adds the `browser` partition for the existing real Chromium runtime,
hostile-page, device-handoff, and hosted task-grant modules. Those modules are
excluded from static, contract, and PostgreSQL selections. The same partition
exercises the sign-in surface in Chromium, including frame refresh, pointer
coordinates, typing, and pasting. `make browser-install`
installs the lockfile-matched Chromium and its platform dependencies;
`make test-browser` requires it, runs the partition serially unless
`BROWSER_TEST_WORKERS` names xdist workers (each takes whole files), and writes a
content-free baseline report. Missing browsers, skipped or filtered browser
cases, and an empty partition fail this gate. The normal suite socket guard
remains in force; only each synthetic HTTPS harness opens its bounded local
transport.

Hosted browsers are headed, and only Linux gives each one a private display,
so on a Mac the partition runs on Linux elsewhere (ADR-0236). There
`make test-browser`, and `make test-browser-cases CASES=<paths>` for named
cases, run by default in a local linux/amd64 container through
`scripts/run_in_linux_container.sh`, which builds
`deploy/browser-test.Dockerfile` (Chromium and Xvfb, cached on `uv.lock`),
mounts the checkout so the baseline report lands in it, and spreads the
partition over `CONTAINER_BROWSER_TEST_WORKERS` (8). The report merges each
worker's evidence, so a parallel run meets the same gate. With
`VEETBOT_BROWSER_ROUTE=sidecar` both run serially on the Linux sidecar through
`scripts/run_on_sidecar.sh`; any other route value fails the browser targets.
Linux, CI included, runs them in place. A browser case collected on a Mac host
skips, which this gate counts as unpassed. `test-browser-cases` writes no
baseline report. `VEETBOT_BROWSER_ON_HOST=1` runs either on the Mac deliberately.

The hosted media tools come from the [November 2026 monthly build](https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/tag/autobuild-2026-11-30-12-45).
Refresh the release, filename and digest together before its two-year
retention ends. The binaries stay in the test job's temporary directory.
Client packages and production images do not include them.

In a native ARM64 Linux sandbox, Chromium can crash on the 9,000-level
nested DOM fixture with an 8 MiB process stack. If this happens, run
`(ulimit -s 32768 && make test-browser)` inside the sandbox when its hard
limit allows it. This confines the 32 MiB stack setting to the test run.
Keep the full fixture and the 8,192-node traversal bound.

`make check` includes `test-browser`, which depends on `browser-install`.
Hosted CI runs a separate browser job and packaging depends on
it. The job runs on a four-CPU gen 2 runner with `BROWSER_TEST_WORKERS=4` (ADR-0322, ADR-0385);
the sidecar stays serial. The job publishes JUnit and a JSON runtime baseline with source revision,
dirty status, observed browser builds, outcomes, counts, and durations. Case
identities omit parameter values. This report contains no page text,
URLs, exceptions, or tool output and makes no claim about live model task
completion. ADR-0157 adds a twelve-scenario scripted component task manifest
and model-budget-sized observation drivers. Baseline schema version 2 also
records task identities, operation counts, durations, expected/observed effect
counts, and inline budgets. Independent synthetic server state determines
completion. Missing tasks or mismatched effects fail verification; model calls
are zero and model cost and live task quality remain unmeasured. The browser
job participates in exact-tree verification records.

## The compose file

One service at Milestone 0.

```text
service     postgres
image       veetbot-postgres:16-alpine-vector0.8.7
port        5432 published on 127.0.0.1:5432
database    agent
user        agent
password    agent (development only, in .env.example)
volume      named volume, agent-pgdata:/var/lib/postgresql/data
healthcheck pg_isready -U agent -d agent, 2s interval, 30 retries
```

PostgreSQL 16 is pinned rather than floating on `postgres:latest`
because the plan's persistence layer uses `FOR UPDATE SKIP LOCKED` and
generated columns, and a lock-ordering or planner change between major
versions is exactly the kind of thing that turns a green suite red on
an unrelated Tuesday. The version is a versioned asset in the sense
ADR-0024 uses the term: it is pinned, it is committed, and changing it
is a reviewed change.

ADR-0179 adds pgvector 0.8.7 for the default-off semantic index. Compose builds
`deploy/postgres.Dockerfile`, retaining the PostgreSQL 16 Alpine base and data
volume; its separate build stage verifies the extension archive checksum.
Production builds this versioned image before touching the database service.
The migration requires the extension files even while semantic recall is disabled.

The credentials are `agent/agent` and they are in `.env.example`,
which the secret scanner scans rather than exempts. A scanner that
skips the one file everyone copies is not a scanner. These credentials
pass because they are matched by the allowlist with the prose reason
"local compose default, not reachable from outside the host network",
which is the mechanism ADR-0024 already specifies for a match that is
deliberate.

A second service is not added at Milestone 0. The artifact store is
the filesystem until Section 2.2's S3 step, the queue is PostgreSQL,
and there is nothing else to run. When the sandbox milestone needs a
container runtime it brings its own arrangement; adding a placeholder
now would be a service nobody starts and nobody maintains.

## The CI workflow

One file, `.circleci/config.yml`, using CircleCI configuration version 2.1.
The original four verification jobs match
[evaluation-harness.md](evaluation-harness.md) exactly; the real-runtime
sandbox lane, native Apple lane, and post-gate production delivery jobs extend
that file without changing the meaning of the original partitions or `make
check`. ADR-0048 owns the server delivery mechanics, ADR-0049 owns native-client
verification, ADR-0074 owns native macOS TestFlight delivery, and ADR-0084 owns
the public-site verification and publication lane.

```text
job           target invoked         needs     runs on
------------  ---------------------  --------  ----------------
1 static      make lint typecheck    nothing   main, on request
              test-static test-deploy
              docs-check client-build
2 contract    make test-contract     nothing   main, on request
3 integration make test-integration  postgres  main, on request
4 live        make test-live         secrets   schedule, manual
5 sandbox     make test-sandbox      machine   main, on request
6a apple      make test-apple        Xcode     main, on request
              make test-apple-ui-macos
6b apple-ios  make test-apple-ui-ios Xcode     main, on request
7 apple-      shared archive and     signing   dev, on request
  signing-    package script
  smoke
8 apple-      shared archive and     signing   main, after deploy-app
  testflight  package script, altool API key
9 public-site make test-website      Node 22   main, on request
              make test-cockpit
10 browser-   make test-browser-     machine   main, on request,
   image      image, x86_64 and arm64          when inputs changed
11 browser    make test-browser      Chromium  main, on request
```

Every job on a Docker or Linux VM executor requests a CircleCI gen 2 resource
class (`small.gen2`, `medium.gen2`, `large.gen2` or `arm.medium.gen2`) of the
size it had on the first generation (ADR-0385). The macOS jobs stay on
`m4pro.medium`; CircleCI offers no gen 2 class for macOS.

Jobs 1, 2, 9, and 11 partition `make check`, split so the cheap lanes fail
first. The union of those jobs' `make` targets is exactly
`make check`, including `test-deploy` in both the static lane and the
local aggregate; job 1's reading-lane step below is the one check
outside that equality, because it reads git range state `make check`
does not assume. No check appears in more than one lane, and a developer who
runs `make check` locally has run all four jobs' `make` contents. Job 5 is an additional real-runtime sandbox gate; it
builds the gVisor image and is deliberately outside `make check`.
Job 1 uses the Python 3.12 image's Node variant so the jobs privacy-screen
subprocess tests run in the static lane. Each of its nodes is a two-vCPU CircleCI executor
and runs `test-static` with two
processes and load-scope scheduling, matching the local target's default.
The selected tests and required checks are unchanged. Its Makefile
targets are separate CircleCI steps so timing data identifies the remaining
bottleneck. Jobs 1 through 3, job 5, and job 11 publish their pytest JUnit XML through
CircleCI's test-results collector so failed and slow tests are visible without
searching raw logs.
Jobs 1 through 3 run their test target through CircleCI Smarter Testing
(ADR-0228): `.circleci/test-suites.yml` defines one suite per job, whose
discovery and run both invoke that job's Make target, with test files as the
atoms and reports that name each case's file. Only the free features are
configured, so every run executes the whole partition; rerunning a workflow from
failed runs only the files that failed in the earlier attempt on the same
commit. No credit-charged feature is enabled: test impact analysis would reduce
the selection of a required check. Jobs 1 and 3 run on four executors each
(`parallelism: 4`, ADR-0230, ADR-0323), and the free static splitting divides
their test files by recorded timing, so the four nodes together run the whole
partition. Job 3's nodes each have their own PostgreSQL container and one vCPU.
Job 1 runs its checks before its tests on nodes other than the first, which
discovers the files meanwhile: the type check on node 1, the documentation
check on node 2, and lint, deployment tests and the client build on node 3. The
reading-lane floor runs on every node. Job 3's discovery collects only the
directories that hold integration tests, so it does not import the static tree
only to deselect it.
Job 6 is an additional native-client gate outside `make check`, split across
two macOS executors that run at the same time. Job 6a runs `make test-apple`
under full Xcode because Command Line Tools can compile a Swift Testing bundle
without executing it, then runs the macOS UI cases with
`make test-apple-ui-macos`. Job 6b runs `make test-apple-ui-ios` on available
iPhone and iPad simulators, as two instances of `apple-ios-device`
(`apple-ios-iphone` and `apple-ios-ipad`) on separate executors, and a
step-only `apple-ios` job passes once both have; `IOS_UI_DEVICES` names the
devices a run builds for, boots, and tests, and defaults to both. Each device
job runs on two executors, and `IOS_UI_SHARD=INDEX/TOTAL` makes each run every
second enumerated case (`scripts/ios_ui_shard.py`, ADR-0230). Running both
devices on one executor made two cases fail on hit-testing (ADR-0257). The Apple
jobs include `clients/apple`, `Makefile`, the CI configuration and the shard
script in their verification keys. The macOS job also includes `cockpit` and
`scripts/install_website.mjs` because its hosted-board tests load the built runtime. The macOS cases synthesize real pointer and
keyboard input, so locally `make test-apple-ui` runs them inside a Tart macOS
VM with `make test-apple-ui-macos-vm`, then runs the simulator target, never
both at once. `scripts/run_apple_ui_macos_vm.sh` boots the VM
(`veetbot-macos-ui`, cloned once from
`ghcr.io/cirruslabs/macos-tahoe-xcode:27`, the macOS 26 and Xcode 27 pairing
CircleCI uses) without a window and with the checkout shared read-only. It
switches the guest to a 1728×1117-point display on every boot, because the
guest otherwise starts at 1024×768, where seven Mac cases fail on window
geometry. It then copies the checkout to the guest disk, where the guest's build cache persists,
and runs the unchanged `make test-apple-ui-macos` there, or the command given
to the script as arguments, such as one `xcodebuild test -only-testing:` case. It writes the result
bundle back to `APPLE_TEST_RESULTS_DIR` and stops the VM, and a second run
waits for the first. The native gates under `tests/native/` send their macOS
journeys through the same script (`tests/native_mac_vm.py`) and skip, an
unpassed gate, when the VM is missing. Tart is an optional local tool that no
other target needs. `make test-apple-ui-macos` on the host remains the target CI runs. The
macOS case resizes the
real SwiftUI window, terminates the application, and asserts that its size is
restored after relaunch. Other Mac cases verify Email mode and exact draft
approval, and share a temporary folder through Settings, remove access from
its **Read** menu and check that the selected path disappears.
The simulator cases use a debug-only in-process
fixture to exercise historical-transcript
selection, switching, and new-conversation navigation without a live server or
credential, together with Email mode, editing, learning and compact-trait
journeys. The simulator test products are built once, then the iPhone and
iPad destinations run concurrently without rebuilding, each with
`-collect-test-diagnostics never`: under Xcode 27 the simulator sysdiagnose
that ends a run with a failed or skipped case is silent for its whole
600-second timeout, which is also CircleCI's limit for a step without output.
The Email and Unsubscribe native acceptance tests use the same option on
both simulators. They keep the XCTest bundles and require every selected
case to pass without skips or expected failures.
Both simulators finish booting, concurrently under `xcrun simctl bootstatus -b`,
before either run starts. Xcode 27.0's xcodebuild installs the runner about four
seconds into a boot it starts itself without waiting for SpringBoard; two cold
boots at once bring SpringBoard up after that install, it holds the runner as
still being updated, and refuses the launch as Busy, "Application failed
preflight checks". A boot that does not report Finished, as after a failed data
migration, waits for SpringBoard's own startup state instead, and the target
shuts down only the simulators it booted.
Each UI case sets its
fixture options before one launch; only cases that exercise a relaunch
terminate the application. Each platform writes a distinct result bundle, and
each job packs its bundles into one `apple-test-results-<platform>.tar`
artifact, even after a failure, because uploading thousands of loose bundle
files took about half a minute.
Release packaging depends on all three additional gates.

Job 10 measures what hosted Chromium asks for on its own (ADR-0152). Two
instances run it, `browser-image-x86_64` on a `medium.gen2` machine executor, the
architecture production runs, and `browser-image-arm64` on an `arm.medium.gen2`
one, because Playwright installs a different Chromium build there. Each builds
the browser-profile service image and runs `make test-browser-image`: a probe
in a container from that image, under the production compose limits and on an
internal network with no route out, types into a page with sign-in and
address forms, submits it, clicks into a lone text field on a second page and
types, idles for two minutes and types there again, through a relay that
refuses and records every request but the site's. The job fails if the
browser asked for anything except the page and the one account request
ADR-0146 leaves. Before installing anything, the job reads its inputs with
`python3 -m scripts.browser_image_inputs`: the Dockerfile, the production
compose file, the Playwright version in `uv.lock`, runtime startup/context configuration,
vendor-request launch switches and the check's own code. It writes a CircleCI
cache record keyed by architecture and those inputs after the lane passes, and
a later job that finds its record halts successfully, on any branch. Most
pipelines therefore spend a checkout on each architecture; a change to an
input measures the image again. Release packaging requires both instances.

Job 9 is a credential-free Node lane. It installs the exact
`website/package-lock.json`, builds the static export, runs rendered-route
assertions for the homepage and both OAuth policy pages, and lints the source.
Only the generated `website/out` tree enters the release workspace; the
application and deployment jobs receive no Node runtime or website credential.

Job 7 is a pre-merge signing smoke, not a verification partition and not part of
`make check`. On a requested pipeline for trusted `dev` it installs the CircleCI-managed
`veetbot-app-store` application-signing bundle and receives the separately
restricted `veetbot-apple-signing` installer context. It runs the same
repository-owned archive, application-signature, installer-package, and
package-signature path that production uses. It receives no App Store Connect
context, contains no API key handling or `altool` call, and cannot upload the
package it creates. This job is the live proof that both signing boundaries and
the headless Apple packaging tools work before a release reaches `main`; the
package and isolated installer keychain are discarded with the executor.

For the isolated recall release, ADR-0219 additionally selects only
`codex/recall-production-release`. Its installer context requires temporary
admission of the final reviewed revision, with original project/group and
SSH/API-configuration restrictions preserved and restored after the attempt.
The branch selector alone grants no access to credentials or publication.

ADR-0252 adds `codex/dreaming-candidate-evidence-release` for PR #196 under the
same final-reviewed-commit admission and immediate restoration procedure.
It grants no standing signing access or publication from the dreaming branch.

Job 8 is delivery, not a verification partition and not part of `make check`.
After the production API reports the matching tested revision, it installs the
CircleCI-managed `veetbot-app-store` signing bundle, imports the installer
identity from the restricted `veetbot-apple-signing` context into a fresh
random-password keychain, archives the generic macOS destination with
`pipeline.number` as `CFBundleVersion`, verifies that number, the bundle
identifier, and both signatures, and uploads through Xcode with the restricted
`veetbot-apple-testflight` context. Xcode's independent
build-number management is disabled so the value the job inspects is the value
Apple receives. The archive uses the checked-in Xcode project's Apple team and
export defaults to the team recorded in that archive, avoiding a duplicate
CircleCI setting for the non-secret identifier. The base64-encoded private key
is supplied through the job's
restricted CircleCI context; the decoded `.p8` exists only in a mode-restricted
temporary file that the exit trap deletes. The installer PKCS#12 is likewise
decoded only under the job's mode-restricted temporary directory, imported
into that job-owned keychain with explicit non-interactive signing access, and
deleted on exit. The signed archive is not retained as an artifact. ADR-0074
defines the credential boundaries, serialization, and external App Store
Connect prerequisites.

Job 1 also runs the reading-lane floor first:
`python -m scripts.check_reading_lane` compares each commit's
`Reading-Lane:` git trailer in the pushed range with the minimum that
`reading_lane_errors` derives from the paths that commit changed (ADR-0133).
A merge commit answers only for the paths where its result differs from every
parent; the work it merged answers through its own commits. The range also
passes when its newest trailer covers every path the range changed, so a new
commit declaring the range's floor repairs one that fell short without
rewriting shared history. A failing run lists each path whose floor exceeds
its commit's declaration, names that commit when the range holds several, and
prints the lane a repairing commit must declare. The base
of the range is CircleCI's `pipeline.git.base_revision` when the pipeline
supplies one, then `origin/dev`, then `origin/main`, then the parent commit.
No trailer means lane A, the full reading order, so the check constrains only
work that claims a narrower lane. It is not a `make` target because it reads
git range state that `make check` does not assume; run the same module
locally to preview the verdict before pushing.

Job 3 uses `pgvector/pgvector:0.8.7-pg16-bookworm` as a secondary CircleCI Docker image rather
than the compose file, because the compose file publishes a port on the
developer's host and a secondary container does not need to. The database
name, user, and password are the same three values, which keeps `DATABASE_URL`
construction identical in both places. Because the URLs match, the job also sets
`VEETBOT_TEST_DATABASE_DISPOSABLE=1`: its container starts empty for each run,
and that opt-in, not the URL, is what lets the suite erase it.

Job 4 does not run on a pull request. Live tests cost money and
require a credential that a fork's pull request cannot have, so the
job runs in the nightly workflow or when a manually triggered pipeline sets
`run_live: true`, and its absence from the pull-request path is a fact rather
than an omission — Section 20.4 already gates live tests behind
`RUN_LIVE_MODEL_TESTS=1`. The `live-model` CircleCI context supplies provider
credentials only to this project on `main`, with SSH reruns disabled.
The job publishes JUnit results in `test-results/live`. It never mounts a
private replay directory. For local runs the Linux runner forwards only the
provider variables needed by the exact `make test-live` or
`make test-live-replay` invocation. The latter also mounts the explicitly
selected capture directory read-only.

Three workflow-level facts complete the definition:

1.  **Triggers.** The `verify` workflow runs jobs 1 through 3 plus the additional
    sandbox, Apple, public-site, browser-image and browser jobs 5, 6 and 9 to 11. It
    starts by itself only
    on `main`: the condition reads the pipeline's branch, not what created the
    pipeline, so a push and a requested pipeline both run it there. On every
    other branch, pull-request branches included, a pipeline starts no workflow
    by itself and spends no credits; the workflow runs there only when the
    pipeline is triggered with `run_verify: true` (ADR-0107). Request that run
    once, on the final head of a change proposed for `main`: after CodeRabbit
    reports no findings and after `main` has been merged into the branch, so
    the merge commit's tree matches the verified head and `main` skips
    re-verification (ADR-0114, ADR-0257). A failure there needs a fix, whose
    push is the new final head.
    Name the pull request's own source branch:

    ```text
    circleci api api/v2/project/gh/avitus/veetbot/pipeline \
      -d '{"branch": "<source-branch>", "parameters": {"run_verify": true}}'
    ```

    An ordinary promotion's source branch is `dev`, a feature's is its
    own branch, and the isolated recall release
    uses `codex/recall-production-release` (ADR-0219). CircleCI builds the named branch's
    current head, so a request naming any other branch verifies the wrong
    commit. The requested pipeline reports its job statuses on that commit, so
    the pull request shows them; confirm the commit they sit on is the pull
    request's head. A pipeline with `run_live: true` selects the manual live
    workflow instead, and wins when both parameters are set.
    The fourth job also runs nightly on `main` at 07:17 UTC. The signing smoke
    selects trusted `dev` or the isolated recall release with its exact-revision
    context admission, and only in a requested pipeline; it does not
    receive publication credentials.
    Production packaging requires ten verification statuses: `static`, `contract`,
    `integration`, `sandbox`, `apple`, `apple-ios`, `public-site`, `browser`,
    `browser-image-x86_64`, and `browser-image-arm64`. The `apple-ios` aggregate
    requires both simulator-device jobs. Current `main` branch protection
    requires the same set except `browser`; packaging still enforces that
    additional release gate. On every branch, each verification job
    except `public-site` halts
    successfully right after checkout when it finds its own record for the
    commit's source tree, or for the Apple jobs their inputs, and otherwise
    runs in full (ADR-0114, ADR-0257). A job writes
    that CircleCI cache record, keyed by job and tree hash, only after its last
    step has passed, so a merge commit that reproduces the verified head of its
    pull request is not tested a second time, while any tree nothing verified
    is. Each node of a parallel job writes its own record, and the job halts
    only when every node of the current split has one (ADR-0230). A rerun of
    a requested pipeline therefore repeats only the jobs that have not passed
    that tree. `static` checks the reading-lane floor before it looks for the
    record. On
    `main`, macOS TestFlight delivery follows the successful application deploy
    in its own serial group; it does not run for pull requests or manual
    live-model pipelines. The
    CircleCI project cancels redundant workflows on non-default branches when a
    newer commit arrives; CircleCI leaves `main` workflows running, preserving
    every production-delivery attempt.
2.  **Python version.** A single version, 3.12, not a matrix. The
    project pins `requires-python >=3.12` and runs one deployment; a
    matrix here would test a configuration nothing runs.
3.  **Caching.** The CircleCI `uv` cache is keyed on `uv.lock`, and the website's
    npm download cache is keyed on `website/package-lock.json`. Both lockfiles
    are committed, so a cache miss is a dependency change and never a
    coincidence.

No standalone job is added for the documentation build. `make docs`
exists and `mkdocs build --strict` runs inside job 1, because the docs
check the gate registry requires is a static check with no database
and no fixtures, and giving it a job of its own would put a second
`uv sync` on the critical path to catch a broken link.

### Branches and promotion

Each new feature gets its own branch. Cut it from `origin/main` and name it
with two lowercase words that describe the feature, joined by one hyphen,
such as `owner-records`; rename a generated branch such as `claude/<slug>` or
`codex/<slug>` before its first push. The feature reaches `main` through its
own pull request and the gate in `AGENTS.md`: focused tests while it is
developed, the CodeRabbit loop, `main` merged in before the final push, one
requested `run_verify` pipeline naming the feature branch on that final head,
and production delivery after the merge. The signing smoke runs only on
`dev`, so a feature, like a hotfix, merges without it. A fix to a feature
still under review goes on its branch.

Small changes and bug fixes unrelated to an open feature stack onto `dev` and
reach `main` through the `dev`-to-`main` pull request. That pull request's
head is `dev` itself, so a push to `dev` waits while one is open; an open
feature pull request does not hold `dev`.

## The test tree

Section 4's tree names six directories plus `eval_cases/`. Section 20.4
names five categories, and
[evaluation-harness.md](evaluation-harness.md) already named the sixth
— `resilience` — and gave it the same treatment as the others. What is
still missing is the mapping from directory to selector: which marker
each carries, and therefore which of the four CI jobs runs it.

```text
directory           category        marker      first milestone
------------------  --------------  ----------  ---------------
tests/unit          unit            static      M0
tests/gates         registry gates  static      M0
tests/contract      contract        (none)      M1
tests/integration   integration     integration M2
tests/resilience    interventions   integration M2
tests/security      security        integration M2
tests/live          live            live        M3
tests/eval_cases    case fixtures   n/a         M1
tests/native        Apple journeys  integration M26
tests/corpora       data            n/a         M16
tests/fixtures      data            n/a         M0
```

`tests/gates` holds the registry-bound gate checks and takes `static` from
the same directory routing as `tests/unit`. `tests/native` drives the Apple
journeys through `tests/native_mac_vm.py` or a simulator and skips, an
unpassed gate, when neither is available; `tests/corpora` and
`tests/fixtures` hold data only.

Three of the six carry the `integration` marker because all three need
a database, and the marker exists to answer "can this run without
Docker" rather than to restate the directory name. Structural gates —
the import-boundary walk, transaction hygiene, the secret scanner,
contract-module coverage — live in `tests/unit` and carry `static`,
because they are pure functions over the source tree. The runtime browser
modules explicitly listed in `tests/browser_partition.py` take precedence over
the directory routing: they carry only `browser` and run without PostgreSQL.
New real Chromium modules must join that list before delivery.

`tests/eval_cases/` holds data, not tests. The case files the harness
loads live there; the runner that loads them lives in
`src/agent_core/evals/`, which is where Section 4 puts it.

### Deterministic tests and cases 1 through 11 are one deliverable

Milestone 1 lists "Deterministic tests" and the harness's build order
lists "Case schema, loader, and runner. Milestone 1, with cases 1
through 11." These are the same work under two names, and reading them
as two deliverables is how a milestone acquires a second, informal
test framework beside the one that was specified.

The Milestone 1 test surface is therefore three things, and the third
is the one the plan names:

1.  Unit tests for the domain — state transitions, budget accounting,
    tool schema validation, and the rest of Section 20.4's unit list,
    for the parts that exist at Milestone 1.
2.  The contract suite, run against the in-memory adapters and the
    fake provider, which is what ADR-0024 means when it says the
    in-memory tier is adapters rather than doubles.
3.  Cases 1 through 11, loaded and executed by the harness runner.
    "Deterministic tests" is this, and it is deterministic because the
    `Clock` and `IdFactory` ports are pinned, not because the cases
    avoid randomness by convention.

Milestone 1's acceptance criterion "Direct-answer and calculator
scenarios pass" is satisfied by two of those eleven cases. It is not a
separate script.

### Naming

`test_<subject>.py` inside the directory that matches the category,
one test class per behaviour under test where classes help and plain
functions where they do not. `asyncio_mode = auto` means an `async
def` test needs no decorator, which removes the most common cause of a
test that passes by never awaiting anything.

## The initial ADRs

Milestone 0 implements "Initial ADRs" and Section 26 lists them
seventeenth. Section 4's tree names six files, and a note says version
2.0 "adds these ADRs (create the files as the milestones reach them)"
for ADR-0007 through ADR-0017. Meanwhile this design corpus already
contains twenty-five accepted ADRs, five of which Milestones 0 and 1
cite directly.

The deliverable is satisfied by carrying the accepted set forward, not
by authoring a fresh one. An ADR written new in the agent repository
for a decision this corpus already recorded would be a second and
divergent record of the same decision, and the failure mode is not
hypothetical: the two would be edited independently and the reader
would have no way to tell which one the code follows.

So Milestone 0 copies `docs/adr/` in full, keeps the numbering, keeps
`docs/adr/index.md`, and adds nothing. The tree's six filenames are a
subset of what arrives, and the "create the files as the milestones
reach them" note is already satisfied for ADR-0007 through ADR-0017
because those files exist.

New ADRs are authored in the agent repository from the first decision
the implementation makes that this corpus did not. The definition of
done's "Relevant ADRs are added or updated" is what governs from that
point, and the numbering continues from the highest number carried
over rather than restarting.

## Egress at Milestone 0

The harness's gate 7 requires that the deterministic suite run without
an API key, and observes that "without requiring an API key" is
usually implemented as "we did not configure one" — true until a
fixture falls through to a real client. Blocking egress turns the
claim into a test.

The Milestone 0 form of that block is a pytest fixture, not
infrastructure:

```text
scope       function, autouse; a marker is a property of a test, and a
            session-scoped fixture runs once before any test's markers
            are in scope, so it cannot decide per test
applies to  the static and contract markers; the live marker lifts it
mechanism   socket.socket patched to raise on connect
exempt      AF_UNIX; 127.0.0.1 for the integration marker; and, for the
            browser marker, the loopback port of its own fixture relay
failure     the test that attempted the connection fails, naming
            the host it tried to reach
```

This is what "a small amount of infrastructure work in Milestone 0"
amounts to: about thirty lines in `tests/conftest.py`, no firewall, no
container network policy, and no CI-runner configuration. It costs
nothing at Milestone 0, when nothing makes an outbound call, and that
is precisely why it belongs there — it is installed before the first
adapter that could violate it, so the first violation is a failing
test rather than a surprising invoice.

The `live` marker lifts the block. That is the marker's entire
purpose, and it is why live tests are selected by marker rather than
by an environment variable alone.

## What gets published

Two repositories publish two different things and the distinction has
been implicit.

**The agent repository** publishes a README and `docs/security.md`.
The README's twelve required explanations are listed in Section 25 and
the security document's trust-boundary table and control list are in
Section 22. Neither Milestone 0's implement list nor its acceptance
criteria name `docs/security.md`, but the definition of done requires
"Security implications are documented" for every milestone, and this
is the file that requirement writes to. It exists from the first
milestone that has security implications, which is Milestone 0 — the
secret scanner and the egress block are both security controls.

**This documentation repository** publishes two artifacts from the
same canonical Markdown: the MkDocs site, which is the complete
corpus, and a single self-contained HTML file listed in
`docs-manifest.yaml`. The manifest names nine sources — the index, the
current milestone, the engineering plan, and the changelog, plus the
deployment runbook, the client guide and the three delivery ADRs they
cite — and that is deliberate rather than an oversight. The first four
are the documents that are read start to finish. The forty-three
specifications, the milestone map, the readiness review, and the more
than four hundred ADRs are reference material reached by
cross-reference, and the site is where cross-references work.

Widening the manifest is not free, and the reason is worth recording
because it will be proposed again. Concatenating hundreds of
documents into one file collapses their heading namespaces. The
headings `Decisions`, `Context`, and `Open questions for review`
appear in almost every one of them, and the anchor generator would
silently resolve every link to the first occurrence. Publishing the
full corpus as one file therefore requires per-document anchor
prefixing in
`scripts/build_docs.py`, which is real tooling work with a silent
failure mode. It is recorded below as an open question rather than
done badly.

## Conflicts this document resolves

1.  **One CI criterion, four CI jobs.** Section 21's Milestone 0
    acceptance criterion is "CI executes `make check`."
    [evaluation-harness.md](evaluation-harness.md) specifies four jobs,
    one needing PostgreSQL and one needing credentials. Resolved by
    partition: `make check` is jobs 1 and 2 (and now 9 and 11), CI runs
    those as separate jobs and then the ones that need resources.
    Both statements are true afterward and neither was weakened.
2.  **`make test` cannot be inside `make check`.** Section 21 requires
    both targets, and Section 24 requires `make check` to succeed as a
    definition-of-done item. If `test` includes the integration suite,
    `check` needs a database and stops being runnable on a fresh
    checkout with no Docker. Resolved by making `check` depend on
    `test-fast` rather than `test`, and by keeping `test` as the
    broader local target it reads as.
3.  **Six test directories, no selectors.** Section 20.4 names five
    categories, [evaluation-harness.md](evaluation-harness.md) names
    `resilience` as the sixth, and nothing says how a category is
    selected at the command line. Resolved by assigning each directory
    a marker, so that "can this run without Docker" is answered by the
    marker rather than by remembering which directory needs a
    database. No category was added or removed.
4.  **"Deterministic tests" and "cases 1 through 11".** Milestone 1
    lists the first; the harness's build order lists the second at the
    same milestone. Resolved as one deliverable under two names. The
    alternative reading produces a second test framework beside the
    specified one.
5.  **Three readings of "Initial ADRs".** Section 4's tree names six
    files, a note defers ADR-0007 through ADR-0017 to their
    milestones, and Milestones 0 and 1 cite five ADRs of which three
    are outside the six. Resolved by carrying the accepted set forward
    whole, which satisfies all three readings at once and creates no
    second record of a decision already made.

## Decisions

1.  **`make check` and CI are the same set of checks.** CI runs no
    command that is not a Makefile target, and `make check` is the
    exact union of the four CI jobs that need neither a database nor a
    credential. The Python lanes select by pytest marker, and the independent
    public-site lane runs the pinned Node build through its Make target.
2.  **Twelve targets are added to Section 21's eight.** `test-static`,
    `test-contract`, `test-fast`, `test-integration`, `test-live`, and
    `docs`, plus `website-install`, `test-website`, `browser-install`,
    `test-browser`, `cockpit-install`, and `test-cockpit`. Each exists
    because a CI job invokes it; none exists
    because it seemed useful.
3.  **`test-static` and `test-contract` partition `test-fast`.** The
    contract selector is a negation — not static, not integration, not
    browser, not live — so a test with no marker runs in job 2 rather than nowhere.
    A new unmarked test is visible by default, which is the safe
    direction for the mistake to fall.
4.  **`--strict-markers` and `--strict-config` are on.** A mistyped
    marker is an error rather than a test that silently never runs,
    which matters most for `live`, the one marker whose tests cost
    money when they do run and prove nothing when they do not.
5.  **`make db-up` polls the compose healthcheck.** `docker compose up
    -d` returns before PostgreSQL accepts connections, and a
    `db-up`-then-`migrate` sequence that fails intermittently is the
    first thing a new contributor meets.
6.  **`db-up` and `migrate` stay separate.** Section 25 documents them
    as two commands and ADR-0024 forbids migrating from the
    composition root. Chaining them in the Makefile would make a
    two-process deployment look like a one-command one.
7.  **PostgreSQL 16 is pinned, not floated.** The persistence layer
    depends on `FOR UPDATE SKIP LOCKED` semantics, and a major-version
    change is a reviewed change rather than whatever `latest` resolved
    to that morning.
8.  **The compose credentials are in `.env.example` and the scanner
    scans it.** They pass by allowlist entry with a prose reason, not
    by exemption. A scanner that skips the file everyone copies is not
    a scanner.
9.  **One compose service at Milestone 0.** PostgreSQL and nothing
    else. Artifacts are the filesystem, the queue is PostgreSQL, and a
    placeholder service is one nobody starts and nobody maintains.
10. **One CircleCI configuration file and one Python version.** The four
    original verification jobs retain their specified partitions. The later
    sandbox, native Apple, public-site, pre-merge Apple signing smoke, server
    delivery, and macOS TestFlight delivery jobs share the same file under
    ADR-0048, ADR-0049, ADR-0074, and ADR-0084. No Python matrix is added: the project pins `>=3.12`
    and runs one deployment, so a matrix would test a configuration nothing
    runs. The `uv` cache keys on `uv.lock`, so a cache miss means a dependency
    changed.
11. **Job 4 does not run on pull requests.** Live tests need a
    credential a fork cannot have and cost money per run. Schedule and
    manual dispatch only, which is where `RUN_LIVE_MODEL_TESTS=1` is
    set.
12. **`mkdocs build --strict` runs inside job 1.** The docs check is a
    static check with no database and no fixtures; a standalone job would
    put a second dependency install on the critical path to catch a
    broken link.
13. **Structured logging is structlog, configured in phase 1 of the
    composition root**, with two renderers keyed on deployment mode
    and a redaction processor rather than a redaction convention.
    Section 19's eight fields are bound by context variable at four
    named points, and `trace_id` is read from the active span rather
    than threaded through call sites.
14. **Redaction truncates content keys instead of dropping them.**
    First 200 characters and a length. A log line saying a tool
    returned something is useful; one carrying 40 KB of tool output is
    what Section 19 forbids.
15. **Egress is blocked by an autouse pytest fixture at Milestone 0.**
    Roughly thirty lines in `conftest.py`, exempting `AF_UNIX`,
    loopback for the integration marker and a browser test's own fixture
    relay, lifted by the `live` marker.
    It is installed before the first adapter that could violate it.
16. **The ADR set is carried into the agent repository, not
    reauthored.** Numbering continues from the highest number carried
    over. New ADRs begin at the first decision this corpus did not
    already record.
17. **`docs-manifest.yaml` stays at the nine sources that are read start
    to finish.** The single-file HTML is the plan-of-record bundle; the
    site is the complete corpus. Widening the manifest requires
    per-document anchor prefixing first, and is recorded as an open question rather than
    done with silently colliding anchors.
18. **Doppler is the source of the development secrets and `.env` is a
    generated cache of them.** `make env-pull` replaces `.env` atomically
    at mode 0600 and prints no value; `doppler.yaml` pins the project and
    config so it needs no prior `doppler setup`. `install` does not depend
    on it, because a fresh clone and the sidecar have no Doppler
    credentials and the `.env.example` path still has to work. Production
    is untouched and still reads `/etc/veetbot/veetbot.env`.

## Open questions for review

1.  **Should the combined HTML publication include the specifications
    and ADRs?** Doing it correctly needs per-document anchor prefixing
    in `scripts/build_docs.py`, because more than seventy documents share
    heading names like "Decisions" and the generator resolves
    duplicates to the first occurrence. Cost is perhaps an afternoon;
    reversal cost is near zero, since the manifest and the script are
    both generated-output tooling and no canonical source changes.
2.  **Is a single Python version right, or should CI run a matrix?**
    One version matches one deployment and keeps the pull-request path
    under twelve minutes. A matrix would catch the day a dependency
    drops 3.12 support, at roughly double the CI minutes. Reversal
    cost is low — a matrix is three lines — but the choice sets an
    expectation about what "supported" means.
3.  **Should the nightly live job exist before Milestone 3?** No live
    adapter exists until then, so the job would run an empty
    selection. Defining it at Milestone 0 keeps the workflow file
    complete and costs one skipped job per night; deferring it means
    editing the workflow later. Chosen: define it, skipped.
4.  **Is `postgres:16-alpine` the right pin?** ADR-0179 retains this
    base for the local/production vector image. Alpine images are
    smaller and occasionally differ in locale and collation
    behaviour, which is exactly the surface a sort-order-dependent
    query would hit. The non-Alpine tag is larger and closer to what a
    managed provider runs.
5.  **Where does the eleventh Milestone 0 deliverable live?**
    "Structured logging bootstrap" is specified here, but its code
    sits in `agent_core/observability/logging.py` and is called from
    the composition root, which belongs to
    [bootstrap-and-composition.md](bootstrap-and-composition.md).
    The split is deliberate — configuration shape here, call site
    there — but it is the one place where two specifications describe
    one file.

## Release-managed owner permissions (ADR-0149)

Application deployment reconciles the reviewed `AUTH_SCOPES` in the production
example with the host's explicit grants into the staged `.owner-scopes.env`.
Only the API and owner worker units load it, after their host environment;
restricted service roles keep separate scopes. Promotion and rollback select
permissions with the release. Older rollback targets without the file use
host grants. Scope classification tests require a deployment decision for
every new platform scope. Feature flags, credentials and approval requirements
remain independent. The deployment's authenticated model-settings read must
return HTTP 200 before the release succeeds. See
[ADR-0149](../adr/0149-release-managed-owner-permissions.md) and the
[deployment runbook](../deployment.md) for the mechanism and operator boundary.

ADR-0186 additionally redacts all Cookie and Set-Cookie fields, including nested
headers, because the dreaming review cookie is an authentication credential.

## Safe failure diagnostics (ADR-0205)

Unexpected API, run and tool failures log a diagnostic UUID, a SHA-256 fingerprint,
a bounded exception-class chain and first-party file/function/line locations.
No exception message, source line or local variable enters that record. The
fingerprint excludes per-occurrence identities and private input. Request, run
and tool contexts restore the prior scope on exit, including cancellation and
nested inline runs. Production service records carry the release identifier.
