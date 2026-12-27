#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPOSITORY_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf -- "$TEST_ROOT"' EXIT

BIN_DIR="$TEST_ROOT/bin"
DEPLOY_ROOT="$TEST_ROOT/opt/veetbot"
DOCS_ROOT="$DEPLOY_ROOT/shared/docs"
WEBSITE_ROOT="$DEPLOY_ROOT/shared/website"
PROCESS_ROOT="$TEST_ROOT/proc"
LOG_FILE="$TEST_ROOT/commands.log"
DOCKER_STATE="$TEST_ROOT/docker-production-image"
BUILDER_STATE="$TEST_ROOT/docker-production-builder-image"
CODE_SANDBOX_STATE="$TEST_ROOT/docker-production-code-sandbox-image"
FAIL_MARKER="$TEST_ROOT/docs-switch-failed"
WEBSITE_FAIL_MARKER="$TEST_ROOT/website-switch-failed"
SERVICES_STOPPED="$TEST_ROOT/services-stopped"
ENV_FILE="$TEST_ROOT/veetbot.env"
SCHEDULE_ENV_FILE="$TEST_ROOT/veetbot-schedule.env"
PLAIN_SCHEDULE_ENV_FILE="$TEST_ROOT/plain-veetbot-schedule.env"
RAW_RUNBOOK="$TEST_ROOT/manual-rollback.raw.sh"
RUNBOOK="$TEST_ROOT/manual-rollback.sh"
PREVIOUS_ID=20260810-152200-1111111
TARGET_ID=20260810-152233-abcdef0

mkdir -p \
  "$BIN_DIR" \
  "$DEPLOY_ROOT/releases/$PREVIOUS_ID/.venv/bin" \
  "$DEPLOY_ROOT/releases/$TARGET_ID/.venv/bin" \
  "$DEPLOY_ROOT/releases/$TARGET_ID" \
  "$DEPLOY_ROOT/shared" \
  "$PROCESS_ROOT/4242" \
  "$DOCS_ROOT/releases/$PREVIOUS_ID" \
  "$DOCS_ROOT/releases/$TARGET_ID" \
  "$WEBSITE_ROOT/releases/$PREVIOUS_ID" \
  "$WEBSITE_ROOT/releases/$TARGET_ID"
printf 'VEETBOT_RELEASE_ID=%s\n' "$PREVIOUS_ID" \
  >"$DEPLOY_ROOT/releases/$PREVIOUS_ID/.release.env"
printf 'VEETBOT_RELEASE_ID=%s\n' "$TARGET_ID" \
  >"$DEPLOY_ROOT/releases/$TARGET_ID/.release.env"
printf '%s\n' \
  'POSTGRES_USER=agent' \
  'POSTGRES_DB=agent' \
  'COMPOSE_PROJECT_NAME=veetbot' >"$ENV_FILE"
runtime="$TEST_ROOT/artifacts/cockpit-runtime"
staged_runtime="$DEPLOY_ROOT/releases/$TARGET_ID/.cockpit-runtime"
mkdir -p "$runtime" "$staged_runtime"
printf 'AGENT_ARTIFACT_ROOT=%s\n' "$TEST_ROOT/artifacts" >>"$ENV_FILE"
export VEETBOT_TEST_OUTGOING_MANIFEST="$TEST_ROOT/outgoing-manifest.json"
runtime_asset="$(python3 - "$runtime" "$staged_runtime/manifest.json" "$VEETBOT_TEST_OUTGOING_MANIFEST" <<'PYTHON'
import hashlib
import json
import sys
from pathlib import Path

for label, manifest in zip(("Target", "Outgoing"), sys.argv[2:], strict=True):
    content = f"<html>{label} Cockpit</html>".encode()
    digest = hashlib.sha256(content).hexdigest()
    name = f"{digest}.html"
    (Path(sys.argv[1]) / name).write_bytes(content)
    Path(manifest).write_text(json.dumps({
        "kit_api": 1, "entry": name, "assets": {"host.html": {"name": name, "sha256": digest}}
    }))
    if label == "Target":
        print(name)
PYTHON
)"
export VEETBOT_TEST_RUNTIME_MANIFEST="$runtime/manifest.json"
export VEETBOT_TEST_RUNTIME_PYTHON="$(command -v python3)"
test_venv="${UV_PROJECT_ENVIRONMENT:-$REPOSITORY_ROOT/.venv}"
if [[ -x "$test_venv/bin/python" ]]; then
  VEETBOT_TEST_RUNTIME_PYTHON="$test_venv/bin/python"
fi
export VEETBOT_TEST_SRC="$REPOSITORY_ROOT/src"
# A target that knows ADR-0291 accepts the flag, so every other case keeps it.
printf '%s\n' 'AGENT_SVP_ENABLED=1' >"$SCHEDULE_ENV_FILE"
printf '%s\n' 'AGENT_SVP_ENABLED=0' >"$PLAIN_SCHEDULE_ENV_FILE"
printf '%s\n' "$PREVIOUS_ID" >"$DOCS_ROOT/releases/$PREVIOUS_ID/release.txt"
printf '%s\n' "$TARGET_ID" >"$DOCS_ROOT/releases/$TARGET_ID/release.txt"
printf '%s\n' "$PREVIOUS_ID" >"$WEBSITE_ROOT/releases/$PREVIOUS_ID/release.txt"
printf '%s\n' "$TARGET_ID" >"$WEBSITE_ROOT/releases/$TARGET_ID/release.txt"
touch \
  "$DOCS_ROOT/releases/$PREVIOUS_ID/index.html" \
  "$DOCS_ROOT/releases/$TARGET_ID/index.html"
touch \
  "$WEBSITE_ROOT/releases/$PREVIOUS_ID/index.html" \
  "$WEBSITE_ROOT/releases/$TARGET_ID/index.html"
ln -s "$DEPLOY_ROOT/releases/$PREVIOUS_ID" "$DEPLOY_ROOT/current"
ln -s "$DOCS_ROOT/releases/$PREVIOUS_ID" "$DOCS_ROOT/current"
ln -s "$WEBSITE_ROOT/releases/$PREVIOUS_ID" "$WEBSITE_ROOT/current"
ln -s "$DEPLOY_ROOT/releases/$TARGET_ID" "$PROCESS_ROOT/4242/cwd"
printf '%s\n' previous-image-id >"$DOCKER_STATE"
printf '%s\n' previous-builder-id >"$BUILDER_STATE"
printf '%s\n' previous-code-sandbox-id >"$CODE_SANDBOX_STATE"
: >"$LOG_FILE"

write_stub() {
  local name="$1"
  shift
  printf '#!/usr/bin/env bash\nset -Eeuo pipefail\n%s\n' "$*" >"$BIN_DIR/$name"
  chmod +x "$BIN_DIR/$name"
}

# Exercise real Linux lock ownership, failing immediately on self-contention.
real_flock="${VEETBOT_TEST_GNU_FLOCK:-$(command -v flock || true)}"
if [[ -z "$real_flock" ]]; then
  brew_prefix="${HOMEBREW_PREFIX:-$(brew --prefix 2>/dev/null || true)}"
  real_flock="$brew_prefix/opt/util-linux/bin/flock"
fi
[[ -x "$real_flock" ]] || { echo "Install util-linux flock to run the rollback tests." >&2; exit 1; }
export VEETBOT_TEST_GNU_FLOCK="$real_flock"
write_stub flock 'exec "$VEETBOT_TEST_GNU_FLOCK" -n "${@: -1}"'
write_stub timeout '
  printf "timeout %s\n" "$*" >>"$VEETBOT_TEST_LOG"
  while (($#)); do
    case "$1" in
      --signal=* | --kill-after=*) shift ;;
      *s) shift; break ;;
      *) exit 1 ;;
    esac
  done
  "$@"
'
write_stub readlink '
  if [[ "${1:-}" == -f ]]; then
    shift
    if [[ -d "$1" && ! -L "$1" ]]; then cd -- "$1" && pwd -P; exit; fi
    target="$(/usr/bin/readlink "$1")" || exit 1
    if [[ "$target" = /* ]]; then printf "%s\n" "$target"; else
      printf "%s/%s\n" "$(cd "$(dirname "$1")" && pwd)" "$target"
    fi
  else
    /usr/bin/readlink "$@"
  fi
'
write_stub mv '
  if [[ "${1:-}" == -Tf ]]; then
    shift
    source="$1"
    target="$2"
    if [[ "${VEETBOT_TEST_ENFORCE_PUBLICATION_ORDER:-0}" == 1 && "$target" == "$VEETBOT_TEST_DOCS_CURRENT" ]]; then
      if [[ -f "$VEETBOT_TEST_SERVICES_STOPPED" ]] || ! grep -Fq "systemctl is-active --quiet veetbot-api" "$VEETBOT_TEST_LOG"; then
        echo "Publishing before the target API was verified" >&2; exit 1
      fi
    fi
    if [[ "${VEETBOT_TEST_FAIL_DOCS_SWITCH_ONCE:-0}" == 1 \
      && "$target" == "$VEETBOT_TEST_DOCS_CURRENT" \
      && ! -e "$VEETBOT_TEST_FAIL_MARKER" ]]; then
      : >"$VEETBOT_TEST_FAIL_MARKER"
      exit 1
    fi
    if [[ "${VEETBOT_TEST_FAIL_WEBSITE_SWITCH_ONCE:-0}" == 1 \
      && "$target" == "$VEETBOT_TEST_WEBSITE_CURRENT" \
      && ! -e "$VEETBOT_TEST_WEBSITE_FAIL_MARKER" ]]; then
      : >"$VEETBOT_TEST_WEBSITE_FAIL_MARKER"
      exit 1
    fi
    /bin/rm -f -- "$target"
    /bin/mv "$source" "$target"
    if [[ "${VEETBOT_TEST_LATE_BROWSER_REFUSAL:-0}" == 1 && "$target" == "$VEETBOT_TEST_APP_CURRENT" ]]; then
      cp "$VEETBOT_TEST_BROWSER_MOUNT" "$VEETBOT_TEST_BROWSER_MOUNT.rotated"
      /bin/mv "$VEETBOT_TEST_BROWSER_MOUNT.rotated" "$VEETBOT_TEST_BROWSER_MOUNT"
      touch "$VEETBOT_TEST_BROWSER_MOUNT.late"
    fi
    if [[ "${VEETBOT_TEST_KILL_AFTER_SWITCH:-0}" == 1 && "$target" == "$VEETBOT_TEST_APP_CURRENT" ]]; then
      kill -KILL "$PPID"
    fi
  else
    /bin/mv "$@"
  fi
'
write_stub docker '
  printf "docker %s\n" "$*" >>"$VEETBOT_TEST_LOG"
  builder=veetbot-cockpit-builder
  if [[ "${1:-}" == image && "${2:-}" == inspect && " $* " == *" $builder:"* ]]; then
    # A release from before Milestone 35 has no builder image to roll back to.
    if [[ "${3:-}" == --format ]]; then
      if [[ "${5:-}" == "$builder:$VEETBOT_TEST_TARGET_ID" ]]; then echo target-builder-id; exit 0; fi
      [[ "${5:-}" == "$builder:production" && -f "$VEETBOT_TEST_BUILDER_STATE" ]]
      cat "$VEETBOT_TEST_BUILDER_STATE"
    else
      [[ "${3:-}" == "$builder:$VEETBOT_TEST_TARGET_ID" ]]
      [[ "${VEETBOT_TEST_TARGET_HAS_BUILDER:-1}" == 1 ]]
    fi
  elif [[ "${1:-}" == tag && "${3:-}" == "$builder:production" ]]; then
    if [[ "$2" == "$builder:$VEETBOT_TEST_TARGET_ID" ]]; then
      printf "%s\n" target-builder-id >"$VEETBOT_TEST_BUILDER_STATE"
    elif [[ "$2" == previous-builder-id ]]; then
      printf "%s\n" previous-builder-id >"$VEETBOT_TEST_BUILDER_STATE"
    else
      exit 1
    fi
  elif [[ "${1:-}" == image && "${2:-}" == inspect && " $* " == *" veetbot-code-sandbox:"* ]]; then
    # A release from before ADR-0281 has no code sandbox image to roll back to.
    if [[ "${3:-}" == --format ]]; then
      if [[ "${5:-}" == "veetbot-code-sandbox:$VEETBOT_TEST_TARGET_ID" ]]; then echo target-code-sandbox-id; exit 0; fi
      [[ "${5:-}" == veetbot-code-sandbox:production && -f "$VEETBOT_TEST_CODE_SANDBOX_STATE" ]]
      cat "$VEETBOT_TEST_CODE_SANDBOX_STATE"
    else
      [[ "${3:-}" == "veetbot-code-sandbox:$VEETBOT_TEST_TARGET_ID" ]]
      [[ "${VEETBOT_TEST_TARGET_HAS_CODE_SANDBOX:-1}" == 1 ]]
    fi
  elif [[ "${1:-}" == tag && "${3:-}" == veetbot-code-sandbox:production ]]; then
    if [[ "$2" == "veetbot-code-sandbox:$VEETBOT_TEST_TARGET_ID" ]]; then
      printf "%s\n" target-code-sandbox-id >"$VEETBOT_TEST_CODE_SANDBOX_STATE"
    elif [[ "$2" == previous-code-sandbox-id ]]; then
      printf "%s\n" previous-code-sandbox-id >"$VEETBOT_TEST_CODE_SANDBOX_STATE"
    else
      exit 1
    fi
  elif [[ "${1:-}" == image && "${2:-}" == inspect && "${*: -1}" == "veetbot-browser-profile-service:$VEETBOT_TEST_TARGET_ID" ]]; then
    printf "%s\n" browser-target-image
  elif [[ "${1:-}" == inspect && "${*: -1}" == rollback-browser ]]; then
    case "$*" in
      *State.Health.Status*) printf "true healthy %s\n" "${VEETBOT_TEST_RUNNING_BROWSER_IMAGE:-browser-target-image}" ;;
      *.Mounts*) printf "%s\n" "$VEETBOT_TEST_BROWSER_MOUNT" ;;
      *) printf "%s\n" "${VEETBOT_TEST_RUNNING_BROWSER_IMAGE:-browser-target-image}" ;;
    esac
  elif [[ "${1:-}" == image && "${2:-}" == inspect ]]; then
    shift 2
    if [[ "${1:-}" == --format ]]; then
      if [[ "${3:-}" == "agent-core-sandbox:$VEETBOT_TEST_TARGET_ID" ]]; then echo target-image-id; exit 0; fi
      [[ "${3:-}" == agent-core-sandbox:production ]]
      cat "$VEETBOT_TEST_DOCKER_STATE"
    else
      [[ "${1:-}" == "agent-core-sandbox:$VEETBOT_TEST_TARGET_ID" ]]
    fi
  elif [[ "${1:-}" == tag ]]; then
    source="$2"
    [[ "$3" == agent-core-sandbox:production ]]
    if [[ "$source" == "agent-core-sandbox:$VEETBOT_TEST_TARGET_ID" ]]; then
      printf "%s\n" target-image-id >"$VEETBOT_TEST_DOCKER_STATE"
    elif [[ "$source" == previous-image-id ]]; then
      printf "%s\n" previous-image-id >"$VEETBOT_TEST_DOCKER_STATE"
    else
      exit 1
    fi
  elif [[ "${1:-}" == compose ]]; then
    if [[ "${*: -2}" == "config --services" ]]; then
      printf "%s\n" postgres browser-profile-service
      exit 0
    fi
    if [[ "${*: -4}" == "config --format json browser-profile-service" ]]; then
      printf "{\"services\":{\"browser-profile-service\":{\"image\":\"%s\",\"volumes\":[{\"type\":\"bind\",\"source\":\"%s\"}]}}}\n" \
        "$BROWSER_PROFILE_SERVICE_IMAGE" "$VEETBOT_TEST_BROWSER_MOUNT"
      exit 0
    fi
    if [[ "${*: -2}" == "config browser-profile-service" ]]; then
      printf "%s\n" "$BROWSER_PROFILE_SERVICE_IMAGE"
      exit 0
    fi
    if [[ "${*: -3}" == "ps -q browser-profile-service" ]]; then
      printf "%s\n" rollback-browser
      exit 0
    fi
    if [[ "${*: -1}" == browser-profile-service ]]; then
      [[ "$BROWSER_PROFILE_SERVICE_IMAGE" == "veetbot-browser-profile-service:$VEETBOT_TEST_TARGET_ID" ]]
      [[ -f "$VEETBOT_TEST_SERVICES_STOPPED" && "${VEETBOT_TEST_BROWSER_REFUSAL:-0}" == 0 ]]
      [[ "${VEETBOT_TEST_LATE_BROWSER_REFUSAL:-0}" == 0 || ! -f "$VEETBOT_TEST_BROWSER_MOUNT.late" ]]
      if [[ "${VEETBOT_TEST_ROTATE_DURING_START:-0}" == 1 ]]; then
        cp "$VEETBOT_TEST_BROWSER_MOUNT" "$VEETBOT_TEST_BROWSER_MOUNT.rotated"
        mv "$VEETBOT_TEST_BROWSER_MOUNT.rotated" "$VEETBOT_TEST_BROWSER_MOUNT"
      fi
      exit
    fi
    if [[ "${VEETBOT_TEST_REQUIRE_QUIESCED_QUERY:-0}" == 1 ]]; then
      [[ -f "$VEETBOT_TEST_SERVICES_STOPPED" ]]
    fi
    if [[ "${*: -1}" == *pg_stat_activity* ]]; then
      printf "%s\n" "${VEETBOT_TEST_OTHER_DB_CLIENTS:-0}"
    elif [[ "${*: -1}" == *"FROM cockpit_commit_outbox"* ]]; then
      [[ -f "$VEETBOT_TEST_SERVICES_STOPPED" ]]
      [[ "${*: -1}" == *collector_revision* && "${*: -1}" == *process_events* ]]
      if [[ "${*: -1}" == *cockpit.install.pending* && "${*: -1}" == *:finished* ]]; then
        printf "%s\n" "$(( ${VEETBOT_TEST_PENDING_WIDGETS:-0} + ${VEETBOT_TEST_PENDING_INSTALLS:-0} ))"
      else
        printf "%s\n" "${VEETBOT_TEST_PENDING_WIDGETS:-0}"
      fi
    elif [[ "${*: -1}" == *"FROM tool_invocations"* ]]; then
      [[ -f "$VEETBOT_TEST_SERVICES_STOPPED" ]]
      [[ "${*: -1}" == *bridge_approval* && "${*: -1}" == *bridge_replay* ]]
      printf "%s\n" "${VEETBOT_TEST_PENDING_SCRIPTS:-0}"
    elif [[ "${*: -1}" == *"FROM mcp_servers"* ]]; then
      [[ -f "$VEETBOT_TEST_SERVICES_STOPPED" ]]
      python3 "$VEETBOT_TEST_OWNER_QUERY" "${*: -1}"
    else
      printf "%s\n" "${VEETBOT_TEST_INCOMPATIBLE_SCHEDULE_REVISIONS:-0}"
    fi
  else
    exit 1
  fi
'
# Execute the runbook's predicate on a representative owner row.
cat >"$TEST_ROOT/owner-query.py" <<'PYTHON'
import os
import sqlite3
import sys

db = sqlite3.connect(":memory:")
db.execute("CREATE TABLE mcp_servers(enabled, owner_managed, side_effect, idempotency)")
db.execute("INSERT INTO mcp_servers VALUES (?, ?, ?, ?)", (
    int(os.getenv("VEETBOT_TEST_OWNER_ENABLED", "1")), 1,
    os.getenv("VEETBOT_TEST_OWNER_EFFECT", "external_message"),
    os.getenv("VEETBOT_TEST_OWNER_IDEMPOTENCY", "non_idempotent"),
))
print(db.execute(sys.argv[1]).fetchone()[0])
PYTHON
write_stub sudo '
  printf "sudo %s\n" "$*" >>"$VEETBOT_TEST_LOG"
  "$@"
'
write_stub systemctl '
  printf "systemctl %s\n" "$*" >>"$VEETBOT_TEST_LOG"
  if [[ "${1:-}" == stop ]]; then
    : >"$VEETBOT_TEST_SERVICES_STOPPED"
  elif [[ "${1:-}" == restart ]]; then
    current="$(/usr/bin/readlink "$VEETBOT_TEST_APP_CURRENT")"
    printf "restarted release %s\n" "${current##*/}" >>"$VEETBOT_TEST_LOG"
    [[ "${VEETBOT_TEST_FAIL_RESTART:-0}" != 1 ]] || exit 1
    ln -sfn "$current" "$VEETBOT_TEST_PROCESS_CWD"
    rm -f -- "$VEETBOT_TEST_SERVICES_STOPPED"
    printf "schedule flag at restart: %s\n" \
      "$(grep -c "^AGENT_SVP_ENABLED=1" "$VEETBOT_SCHEDULE_ENV_FILE" || true)" \
      >>"$VEETBOT_TEST_LOG"
  elif [[ "${1:-}" == show ]]; then
    if [[ "$*" == *ActiveState* ]]; then
      if [[ -f "$VEETBOT_TEST_SERVICES_STOPPED" && "${VEETBOT_TEST_UNSTOPPED_UNIT:-0}" == 0 ]]; then
        echo inactive
      else
        echo active
      fi
      exit 0
    fi
    if [[ "${*: -1}" == veetbot-execution ]]; then
      printf "4243\n"  # DynamicUser prevents the deploy identity from reading this cwd.
    else
      printf "4242\n"
    fi
  fi
'
write_stub sleep '
  printf "sleep %s\n" "$*" >>"$VEETBOT_TEST_LOG"
'
write_stub curl '
  printf "curl %s\n" "$*" >>"$VEETBOT_TEST_LOG"
  headers=""
  while (($#)); do
    if [[ "$1" == --dump-header ]]; then
      headers="$2"
      shift 2
    else
      shift
    fi
  done
  [[ -n "$headers" ]]
  probes="$(grep -c "^curl " "$VEETBOT_TEST_LOG")"
  if (( probes <= ${VEETBOT_TEST_HEALTH_REFUSALS:-0} )); then exit 7; fi
  release="$VEETBOT_TEST_READY_RELEASE"
  if [[ "$(/usr/bin/readlink "$VEETBOT_TEST_PROCESS_CWD")" == */"$VEETBOT_TEST_PREVIOUS_ID" ]]; then
    release="$VEETBOT_TEST_PREVIOUS_ID"
  fi
  printf "HTTP/1.1 200 OK\r\nX-Veetbot-Release: %s\r\n\r\n" \
    "$release" >"$headers"
  if [[ "${VEETBOT_TEST_STALE_MANIFEST:-0}" == 1 ]]; then
    printf "{}\n" >"$VEETBOT_TEST_RUNTIME_MANIFEST"
  elif [[ "${VEETBOT_TEST_STALE_MANIFEST:-0}" == valid ]]; then
    cp "$VEETBOT_TEST_OUTGOING_MANIFEST" "$VEETBOT_TEST_RUNTIME_MANIFEST"
  fi
  if [[ "${VEETBOT_TEST_KILL_DURING_READINESS:-0}" == 1 ]]; then
    [[ ! -e "$VEETBOT_TEST_SERVICES_STOPPED" ]]
    kill -KILL "$PPID"
  fi
'
# The target's interpreter answers the runbook's preflight programs: the schema
# revision check (it reads EXPECTED_REVISION), the schedule MCP server check and
# the schedule cadence check. A schema answer other than "compatible" must refuse
# before any unit stops.
cat >"$DEPLOY_ROOT/releases/$TARGET_ID/.venv/bin/python" <<'STUB'
#!/usr/bin/env bash
set -Eeuo pipefail
program="$(cat)"
if [[ "$program" == *FileCockpitRuntime* ]]; then
  PYTHONPATH="$VEETBOT_TEST_SRC" "$VEETBOT_TEST_RUNTIME_PYTHON" "$@" <<<"$program"
elif [[ "$program" == *ScriptDirectory* ]]; then
  [[ "${VEETBOT_TEST_RESTORING_SUPPORTED:-1}" == 1 ]]
elif [[ "$program" == *EXPECTED_REVISION* ]]; then
  printf '%s\n' "${VEETBOT_TEST_TARGET_SCHEMA_COMPATIBILITY:-compatible}"
elif [[ "$program" == *package_guard* ]]; then
  [[ "${VEETBOT_TEST_WIDGET_SUPPORT:-0}" == 1 ]]
  if [[ "$program" == *resume_pending* ]]; then
    [[ "${VEETBOT_TEST_INSTALL_SUPPORT:-1}" == 1 ]]
  fi
elif [[ "$program" == *bridge_replay* ]]; then
  printf '%s\n' "${VEETBOT_TEST_BRIDGE_COMPATIBILITY:-incompatible}"
elif [[ "$program" == *DIRECT_MESSAGES* ]]; then
  printf '%s\n' "${VEETBOT_TEST_DELIVERY_COMPATIBILITY:-compatible}"
elif [[ "$program" == *mcp_servers* ]]; then
  printf '%s\n' "${VEETBOT_TEST_TARGET_MCP_COMPATIBILITY:-compatible}"
else
  printf '%s\n' "${VEETBOT_TEST_TARGET_CALENDAR_COMPATIBILITY:-incompatible}"
fi
STUB
chmod +x "$DEPLOY_ROOT/releases/$TARGET_ID/.venv/bin/python"
cat >"$DEPLOY_ROOT/releases/$TARGET_ID/.venv/bin/alembic" <<'STUB'
#!/usr/bin/env bash
if [[ "$*" == "-x restore_project_catalogs=42 upgrade f51e92b047c3" ]]; then
  echo "restore catalog revision" >>"$VEETBOT_TEST_LOG"
  exit 0
fi
[[ "$*" == "-x verify_project_catalogs=1 current --check-heads" && "${VEETBOT_TEST_RESTORED_CATALOGS:-0}" == 1 ]]
STUB
chmod +x "$DEPLOY_ROOT/releases/$TARGET_ID/.venv/bin/alembic"

cat >"$DEPLOY_ROOT/releases/$PREVIOUS_ID/.venv/bin/python" <<'STUB'
#!/usr/bin/env bash
program="$(cat)"
if [[ "$program" == *package_guard* ]]; then
  [[ "${VEETBOT_TEST_PREVIOUS_WIDGET_SUPPORT:-1}" == 1 ]]
  exit
fi
if [[ "$program" == *bridge_replay* ]]; then
  printf '%s\n' "${VEETBOT_TEST_PREVIOUS_BRIDGE_COMPATIBILITY:-compatible}"
  exit
fi
if [[ "$program" == *ScriptDirectory* ]]; then
  [[ "${VEETBOT_TEST_PARKING_SUPPORTED:-1}" == 1 ]]
  exit
fi
if [[ "$*" == "-x preserve_project_catalogs=1 downgrade 87c6d4a82195" ]]; then
  echo "park catalogs" >>"$VEETBOT_TEST_LOG"
  exit 0
fi
printf '%s\n' "${VEETBOT_TEST_PREVIOUS_SCHEMA_COMPATIBILITY:-compatible}"
STUB
chmod +x "$DEPLOY_ROOT/releases/$PREVIOUS_ID/.venv/bin/python"
ln -s python "$DEPLOY_ROOT/releases/$PREVIOUS_ID/.venv/bin/alembic"

awk '
  /^## Manual rollback$/ { in_section = 1; next }
  in_section && /^```bash$/ { in_block = 1; next }
  in_block && /^```$/ { exit }
  in_block { print }
' "$REPOSITORY_ROOT/docs/deployment.md" >"$RAW_RUNBOOK"
sed \
  -e "s|^target_id=.*|target_id=$TARGET_ID|" \
  -e "s|/opt/veetbot|$DEPLOY_ROOT|g" \
  -e "s|/proc|$PROCESS_ROOT|g" \
  "$RAW_RUNBOOK" >"$RUNBOOK"
chmod +x "$RUNBOOK"

run_rollback() {
  PATH="$BIN_DIR:$PATH" \
  BASH_ENV=/dev/null \
  VEETBOT_TEST_LOG="$LOG_FILE" \
  VEETBOT_TEST_DOCKER_STATE="$DOCKER_STATE" \
  VEETBOT_TEST_BUILDER_STATE="$BUILDER_STATE" \
  VEETBOT_TEST_CODE_SANDBOX_STATE="$CODE_SANDBOX_STATE" \
  VEETBOT_TEST_SERVICES_STOPPED="$SERVICES_STOPPED" \
  VEETBOT_TEST_BROWSER_MOUNT="$ENV_FILE" \
  VEETBOT_TEST_OWNER_QUERY="$TEST_ROOT/owner-query.py" \
  VEETBOT_TEST_TARGET_ID="$TARGET_ID" \
  VEETBOT_TEST_PREVIOUS_ID="$PREVIOUS_ID" \
  VEETBOT_TEST_APP_CURRENT="$DEPLOY_ROOT/current" \
  VEETBOT_TEST_PROCESS_CWD="$PROCESS_ROOT/4242/cwd" \
  VEETBOT_TEST_READY_RELEASE="${VEETBOT_TEST_READY_RELEASE:-$TARGET_ID}" \
  VEETBOT_TEST_DOCS_CURRENT="$DOCS_ROOT/current" \
  VEETBOT_TEST_FAIL_MARKER="$FAIL_MARKER" \
  VEETBOT_TEST_WEBSITE_CURRENT="$WEBSITE_ROOT/current" \
  VEETBOT_TEST_WEBSITE_FAIL_MARKER="$WEBSITE_FAIL_MARKER" \
  VEETBOT_ENV_FILE="$ENV_FILE" \
  VEETBOT_SCHEDULE_ENV_FILE="${VEETBOT_TEST_SCHEDULE_ENV_FILE:-$SCHEDULE_ENV_FILE}" \
    "$RUNBOOK"
}

# A catalog rollback hands its open descriptor into the release switch.
(
  exec 9>"$DEPLOY_ROOT/shared/deploy.lock"
  "$real_flock" -n 9
  if VEETBOT_TEST_TARGET_SCHEMA_COMPATIBILITY=incompatible run_rollback \
    >"$TEST_ROOT/inherited-lock.out" 2>&1; then
    exit 1
  fi
  grep -Fq "not the target's expected revision" "$TEST_ROOT/inherited-lock.out" || {
    echo "The manual release switch could not reuse the catalog rollback lock" >&2
    exit 1
  }
  if "$real_flock" -n "$DEPLOY_ROOT/shared/deploy.lock" true; then
    echo "The release switch released the outer catalog rollback lock" >&2
    exit 1
  fi
)
# Before any schema change, inspect the same target the switch will use.
catalog_preflight() (
  exec 9>"$DEPLOY_ROOT/shared/deploy.lock"
  "$real_flock" -n 9
  VEETBOT_CATALOG_ROLLBACK_PREFLIGHT="${1:-1}" \
    VEETBOT_TEST_TARGET_SCHEMA_COMPATIBILITY="incompatible f51e92b047c3 87c6d4a82195" run_rollback
)
: >"$LOG_FILE"
catalog_preflight >"$TEST_ROOT/catalog-preflight.out" 2>&1 || {
  echo "The operator could not validate the target before the database downgrade" >&2
  exit 1
}
grep -Fq "Catalog rollback target verified" "$TEST_ROOT/catalog-preflight.out"
if VEETBOT_TEST_PARKING_SUPPORTED=0 catalog_preflight; then
  echo "Quiescence could proceed with a release lacking catalog-preserving downgrade support" >&2
  exit 1
fi
for missing in "$staged_runtime/manifest.json" "$runtime/$runtime_asset"; do
  mv "$missing" "$missing.saved"
  if catalog_preflight >"$TEST_ROOT/missing-runtime.out" 2>&1; then
    echo "Catalog rollback accepted a missing destination Cockpit manifest or asset" >&2
    exit 1
  fi
  mv "$missing.saved" "$missing"
done
cp "$runtime/$runtime_asset" "$TEST_ROOT/expected-runtime"
printf 'corrupt' >"$runtime/$runtime_asset"
if catalog_preflight; then echo "Accepted a corrupt Cockpit asset" >&2; exit 1; fi
cp "$TEST_ROOT/expected-runtime" "$runtime/$runtime_asset"

printf '%s\n' wrong >"$WEBSITE_ROOT/releases/$TARGET_ID/release.txt"
if catalog_preflight >"$TEST_ROOT/missing-target.out" 2>&1; then
  echo "Catalog rollback preflight accepted a mismatched target website" >&2
  exit 1
fi
printf '%s\n' "$TARGET_ID" >"$WEBSITE_ROOT/releases/$TARGET_ID/release.txt"
if grep -Eq '^systemctl (stop|restart)' "$LOG_FILE"; then
  echo "The catalog target preflight affected running services" >&2
  exit 1
fi
if VEETBOT_TEST_BROWSER_REFUSAL=1 catalog_preflight quiesced >"$TEST_ROOT/unhealthy-destination.out" 2>&1; then
  echo "The selected release admitted a downgrade before its destination browser could start" >&2
  exit 1
fi
# The final check before downgrade must query stored owner and schedule rows
# after stopping writers, and must leave both schema and release selection intact.
for fault in connector schedule compatible; do
  : >"$LOG_FILE"
  rm -f -- "$SERVICES_STOPPED"
  delivery=compatible; schedules=0
  case "$fault" in
    connector) delivery=incompatible; expected="owner connections are enabled" ;;
    schedule) schedules=1; expected="schedule revisions it cannot read exist" ;;
    compatible) expected="Stored state verified" ;;
  esac
  if VEETBOT_TEST_REQUIRE_QUIESCED_QUERY=1 VEETBOT_TEST_DELIVERY_COMPATIBILITY="$delivery" \
      VEETBOT_TEST_INCOMPATIBLE_SCHEDULE_REVISIONS="$schedules" catalog_preflight quiesced \
      >"$TEST_ROOT/quiesced-$fault.out" 2>&1; then
    [[ "$fault" == compatible ]]
  else
    [[ "$fault" != compatible ]]
  fi
  grep -Fq "$expected" "$TEST_ROOT/quiesced-$fault.out" || {
    echo "Catalog preflight did not verify stored $fault state before the downgrade" >&2
    exit 1
  }
  [[ -f "$SERVICES_STOPPED" ]]
  [[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$PREVIOUS_ID" ]]
  if grep -q '^systemctl restart ' "$LOG_FILE"; then exit 1; fi
done
receipt="$DEPLOY_ROOT/shared/rollback-pending"
if [[ ! -f "$receipt" || "$(head -n 1 "$receipt")" != "$PREVIOUS_ID $TARGET_ID catalog" ]]; then
  echo "The verified catalog downgrade from a healthy source has no durable rollback record" >&2
  exit 1
fi
cp "$ENV_FILE" "$ENV_FILE.rotated" && mv "$ENV_FILE.rotated" "$ENV_FILE"
: >"$LOG_FILE"
if VEETBOT_TEST_BROWSER_REFUSAL=1 run_rollback; then echo "Accepted a failing cutover browser" >&2; exit 1; fi
for root in "$DEPLOY_ROOT" "$DOCS_ROOT" "$WEBSITE_ROOT"; do
  [[ "$(readlink -f "$root/current")" == "$root/releases/$PREVIOUS_ID" ]] || {
    echo "Published a release pointer before the destination browser verified" >&2; exit 1;
  }
done
if grep -q '^docker tag ' "$LOG_FILE"; then echo "Retagged images before browser verification" >&2; exit 1; fi
[[ -f "$receipt" && -f "$SERVICES_STOPPED" ]]
: >"$LOG_FILE"
if VEETBOT_TEST_LATE_BROWSER_REFUSAL=1 run_rollback; then echo "Restarted services despite late browser drift" >&2; exit 1; fi
if grep -q '^systemctl restart ' "$LOG_FILE"; then echo "Restarted services with an unverified browser" >&2; exit 1; fi
[[ -f "$receipt" && -f "$SERVICES_STOPPED" ]]
for root in "$DOCS_ROOT" "$WEBSITE_ROOT"; do
  [[ "$(readlink -f "$root/current")" == "$root/releases/$PREVIOUS_ID" ]] || {
    echo "Published public surfaces while the destination application was stopped" >&2; exit 1;
  }
done
if VEETBOT_TEST_KILL_DURING_READINESS=1 run_rollback >"$TEST_ROOT/catalog-killed-switch.out" 2>&1; then
  echo "The interrupted catalog switch unexpectedly completed" >&2
  exit 1
fi
[[ -f "$receipt" && "$(readlink -f "$DEPLOY_ROOT/current")" == "$DEPLOY_ROOT/releases/$TARGET_ID" ]]
for manifest_fault in 1 valid; do
  if VEETBOT_TEST_STALE_MANIFEST="$manifest_fault" run_rollback; then
    echo "Cleared rollback recovery while serving an outgoing Cockpit manifest" >&2
    exit 1
  fi
  [[ -f "$receipt" ]]
done
if VEETBOT_TEST_FAIL_DOCS_SWITCH_ONCE=1 run_rollback; then
  echo "Ignored a public documentation publication failure" >&2; exit 1
fi
[[ -f "$receipt" && ! -f "$SERVICES_STOPPED" ]]
for root in "$DOCS_ROOT" "$WEBSITE_ROOT"; do
  [[ "$(readlink -f "$root/current")" == "$root/releases/$PREVIOUS_ID" ]]
done
rm -f -- "$FAIL_MARKER"
cp "$ENV_FILE" "$ENV_FILE.rotated" && mv "$ENV_FILE.rotated" "$ENV_FILE"
: >"$LOG_FILE"
if VEETBOT_TEST_BROWSER_REFUSAL=1 run_rollback; then echo "Published despite changed browser inputs" >&2; exit 1; fi
[[ ! -f "$SERVICES_STOPPED" && -f "$receipt" ]] || { echo "Publication retry stopped the serving application" >&2; exit 1; }
if grep -Eq '^systemctl (stop|restart) ' "$LOG_FILE"; then echo "Disturbed serving units on a publication-only retry" >&2; exit 1; fi
if ! VEETBOT_RESTART_PUBLICATION_TARGET=1 VEETBOT_TEST_FAIL_WEBSITE_SWITCH_ONCE=1 run_rollback; then
  [[ -f "$WEBSITE_FAIL_MARKER" && ! -f "$SERVICES_STOPPED" && -f "$receipt" ]]
else
  echo "Ignored a failed website publication" >&2; exit 1
fi
rm -f -- "$WEBSITE_FAIL_MARKER"
if VEETBOT_TEST_FAIL_WEBSITE_SWITCH_ONCE=1 run_rollback; then exit 1; fi
[[ -f "$WEBSITE_FAIL_MARKER" && ! -f "$SERVICES_STOPPED" ]]
rm -f -- "$WEBSITE_FAIL_MARKER"
[[ "$(readlink -f "$DOCS_ROOT/current")" == "$DOCS_ROOT/releases/$TARGET_ID" ]]
[[ "$(readlink -f "$WEBSITE_ROOT/current")" == "$WEBSITE_ROOT/releases/$PREVIOUS_ID" ]]
: >"$LOG_FILE"
if VEETBOT_RESTART_PUBLICATION_TARGET=1 VEETBOT_TEST_FAIL_DOCS_SWITCH_ONCE=1 VEETBOT_TEST_BROWSER_REFUSAL=1 run_rollback; then exit 1; fi
if [[ -f "$SERVICES_STOPPED" ]] || grep -q '^systemctl stop ' "$LOG_FILE"; then
  echo "Stopped the application before partial publication could be retracted" >&2; exit 1
fi
[[ -f "$receipt" && -f "$FAIL_MARKER" ]]
rm -f -- "$FAIL_MARKER"
mv "$WEBSITE_ROOT/releases/$TARGET_ID" "$WEBSITE_ROOT/releases/$TARGET_ID.missing"
: >"$LOG_FILE"
(
  exec 9>"$DEPLOY_ROOT/shared/deploy.lock"
  "$real_flock" -n 9
  mv "$WEBSITE_ROOT/releases/$PREVIOUS_ID/release.txt" "$WEBSITE_ROOT/original-marker"
  if VEETBOT_RETRACT_PUBLICATION=1 run_rollback; then echo "Accounted for an unverified website" >&2; exit 1; fi
  [[ "$(readlink -f "$DOCS_ROOT/current")" == "$DOCS_ROOT/releases/$PREVIOUS_ID" ]] || {
    echo "An unavailable original website blocked withdrawal of verified documentation" >&2; exit 1;
  }
  grep -q '^withdrawing ' "$receipt"
  mv "$WEBSITE_ROOT/original-marker" "$WEBSITE_ROOT/releases/$PREVIOUS_ID/release.txt"
  # A crash after both public moves can leave the website needing withdrawal too.
  ln -sfn "$WEBSITE_ROOT/releases/$TARGET_ID" "$WEBSITE_ROOT/current"
  mv "$DOCS_ROOT/releases/$PREVIOUS_ID/release.txt" "$DOCS_ROOT/original-marker"
  if VEETBOT_RETRACT_PUBLICATION=1 run_rollback; then echo "Accounted for unverified documentation" >&2; exit 1; fi
  [[ "$(readlink -f "$WEBSITE_ROOT/current")" == "$WEBSITE_ROOT/releases/$PREVIOUS_ID" ]]
  grep -q '^withdrawing ' "$receipt"
  mv "$DOCS_ROOT/original-marker" "$DOCS_ROOT/releases/$PREVIOUS_ID/release.txt"
  VEETBOT_RETRACT_PUBLICATION=1 run_rollback || { echo "Could not retract documentation independently of the missing destination website" >&2; exit 1; }
  VEETBOT_RETRACT_PUBLICATION=1 run_rollback
  if "$real_flock" -n "$DEPLOY_ROOT/shared/deploy.lock" true; then exit 1; fi
)
[[ ! -f "$SERVICES_STOPPED" && -f "$receipt" ]]
if grep -Eq '^(systemctl|docker|curl) ' "$LOG_FILE"; then echo "Withdrawal depended on destination admission" >&2; exit 1; fi
for root in "$DOCS_ROOT" "$WEBSITE_ROOT"; do
  [[ "$(readlink -f "$root/current")" == "$root/releases/$PREVIOUS_ID" ]]
done
mv "$WEBSITE_ROOT/releases/$TARGET_ID.missing" "$WEBSITE_ROOT/releases/$TARGET_ID"
if VEETBOT_RESTART_PUBLICATION_TARGET=1 VEETBOT_TEST_BROWSER_REFUSAL=1 run_rollback; then exit 1; fi
for root in "$DOCS_ROOT" "$WEBSITE_ROOT"; do
  [[ "$(readlink -f "$root/current")" == "$root/releases/$PREVIOUS_ID" ]] || {
    echo "A refused restart exposed the partially published release" >&2; exit 1;
  }
done
[[ -f "$receipt" && -f "$SERVICES_STOPPED" ]]
if VEETBOT_TEST_FAIL_WEBSITE_SWITCH_ONCE=1 run_rollback; then exit 1; fi
[[ -f "$WEBSITE_FAIL_MARKER" && ! -f "$SERVICES_STOPPED" ]]
rm -f -- "$WEBSITE_FAIL_MARKER"
: >"$LOG_FILE"
if ! VEETBOT_TEST_BROWSER_REFUSAL=1 run_rollback; then
  echo "Final cutover recreated the already admitted healthy browser" >&2
  exit 1
fi
if grep -Eq '^systemctl (stop|restart) ' "$LOG_FILE"; then echo "Restarted a verified release to publish the website" >&2; exit 1; fi
cmp "$staged_runtime/manifest.json" "$runtime/manifest.json"
[[ ! -f "$receipt" ]]
# Exercise the explicit restoration of a previously healthy source. The stub
# target now represents the source after its catalog schema has been restored.
printf '%s %s catalog\n' "$TARGET_ID" "$PREVIOUS_ID" >"$receipt"
requiesce_source() (
  exec 9>"$DEPLOY_ROOT/shared/deploy.lock"
  "$real_flock" -n 9
  VEETBOT_CATALOG_ROLLBACK_PREFLIGHT=restore-prepare VEETBOT_RESTORE_CATALOG_SOURCE=1 \
    VEETBOT_TEST_TARGET_SCHEMA_COMPATIBILITY="incompatible 87c6d4a82195 f51e92b047c3" run_rollback
)
rm -f -- "$SERVICES_STOPPED"
for missing in VEETBOT_TEST_TARGET_HAS_BUILDER VEETBOT_TEST_TARGET_HAS_CODE_SANDBOX; do
  if (export "$missing=0"; requiesce_source); then echo "Prepared a source with missing runtime images" >&2; exit 1; fi
  if (export "$missing=0"; VEETBOT_RESTORE_CATALOG_SOURCE=1 VEETBOT_TEST_RESTORED_CATALOGS=1 run_rollback); then
    echo "Restored a source with missing runtime images" >&2; exit 1
  fi
  [[ ! -f "$SERVICES_STOPPED" && -f "$receipt" ]]
done
if VEETBOT_TEST_RESTORING_SUPPORTED=0 requiesce_source; then echo "Admitted a source without atomic catalog restoration" >&2; exit 1; fi
[[ ! -f "$SERVICES_STOPPED" ]]
if VEETBOT_TEST_UNSTOPPED_UNIT=1 requiesce_source; then echo "Accepted a running destination writer" >&2; exit 1; fi
if VEETBOT_TEST_OTHER_DB_CLIENTS=1 requiesce_source; then echo "Accepted an independent database client" >&2; exit 1; fi
if VEETBOT_TEST_BROWSER_REFUSAL=1 requiesce_source; then echo "Source restoration accepted an unavailable browser" >&2; exit 1; fi
grep -Fxq source-probing "$receipt"
if grep -Fxq "restore catalog revision" "$LOG_FILE"; then exit 1; fi
requiesce_source || { echo "Could not verify renewed quiescence before restoring PostgreSQL" >&2; exit 1; }
[[ -f "$SERVICES_STOPPED" && -f "$receipt" ]]
grep -Eq '^source-ready [0-9a-f]{64}$' "$receipt"
VEETBOT_RESTORE_CATALOG_OID=42 requiesce_source
grep -Fxq "restore catalog revision" "$LOG_FILE"
grep -Eq '^source-restored [0-9a-f]{64}$' "$receipt"
if run_rollback; then echo "An ordinary rollback reversed the recorded direction" >&2; exit 1; fi
if VEETBOT_RESTORE_CATALOG_SOURCE=1 VEETBOT_TEST_RESTORED_CATALOGS=0 run_rollback; then
  echo "Resumed a source with unrestored catalogs" >&2
  exit 1
fi
[[ -f "$receipt" ]]
VEETBOT_RESTORE_CATALOG_SOURCE=1 VEETBOT_TEST_RESTORED_CATALOGS=1 run_rollback
[[ ! -f "$receipt" ]]
reset_release_fixture() {
  local pointer
  for pointer in "$DEPLOY_ROOT/current" "$DOCS_ROOT/current" "$WEBSITE_ROOT/current"; do
    /bin/rm -f -- "$pointer"
    ln -s "$(dirname "$pointer")/releases/$PREVIOUS_ID" "$pointer"
  done
  printf '%s\n' previous-image-id >"$DOCKER_STATE"
  printf '%s\n' previous-builder-id >"$BUILDER_STATE"
  printf '%s\n' previous-code-sandbox-id >"$CODE_SANDBOX_STATE"
  rm -f -- "$SERVICES_STOPPED"
}
reset_release_fixture
# A target whose expected schema revision is not the database's is refused
# before any unit stops, and nothing is restored because nothing changed.
: >"$LOG_FILE"
if VEETBOT_TEST_TARGET_SCHEMA_COMPATIBILITY="incompatible b7e1c4a9d2f3 e8a280c10301" \
  run_rollback >"$TEST_ROOT/incompatible-schema.out" 2>&1; then
  printf 'rollback to a target expecting another schema revision unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fq 'not the target'"'"'s expected revision' "$TEST_ROOT/incompatible-schema.out"
if grep -Fq 'systemctl stop' "$LOG_FILE"; then
  printf 'rollback stopped units before refusing an incompatible schema\n' >&2
  exit 1
fi
if grep -Fq 'systemctl restart' "$LOG_FILE"; then
  printf 'rollback restarted units after refusing an incompatible schema\n' >&2
  exit 1
fi
[[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$PREVIOUS_ID" ]]
: >"$LOG_FILE"

# The selected worker can create a handoff before a late publication failure.
if VEETBOT_TEST_BRIDGE_COMPATIBILITY=compatible VEETBOT_TEST_PENDING_SCRIPTS=1 \
  VEETBOT_TEST_PREVIOUS_BRIDGE_COMPATIBILITY=incompatible VEETBOT_TEST_FAIL_DOCS_SWITCH_ONCE=1 \
  run_rollback >"$TEST_ROOT/bridge-fallback.out" 2>&1; then
  echo "Rollback did not report the publication failure" >&2
  exit 1
fi
if [[ ! -f "$SERVICES_STOPPED" ]] || grep -Fxq "restarted release $PREVIOUS_ID" "$LOG_FILE"; then
  echo "Rollback restarted a worker that cannot settle a script handoff" >&2
  exit 1
fi
grep -Fq "script handoff" "$TEST_ROOT/bridge-fallback.out"
grep -Fxq "restarted release $TARGET_ID" "$LOG_FILE"
if [[ "$(readlink -f "$DEPLOY_ROOT/current")" != "$DEPLOY_ROOT/releases/$TARGET_ID" ]]; then
  echo "Host boot would select the incompatible fallback worker" >&2
  exit 1
fi
# Retry the compatible release after fixing the publication fault.
VEETBOT_TEST_BRIDGE_COMPATIBILITY=compatible VEETBOT_TEST_PENDING_SCRIPTS=1 run_rollback
for pointer in "$DEPLOY_ROOT/current" "$DOCS_ROOT/current" "$WEBSITE_ROOT/current"; do
  [[ "$(basename "$(readlink -f "$pointer")")" == "$TARGET_ID" ]]
done
[[ ! -f "$SERVICES_STOPPED" ]]
rm -f -- "$FAIL_MARKER"
reset_release_fixture
: >"$LOG_FILE"

# Activation removed the outbox row, but maintenance still owns a continuation.
if VEETBOT_TEST_PENDING_INSTALLS=1 VEETBOT_TEST_WIDGET_SUPPORT=1 VEETBOT_TEST_INSTALL_SUPPORT=0 \
  run_rollback >"$TEST_ROOT/install.out" 2>&1; then
  echo "Rollback accepted a worker without installation recovery" >&2
  exit 1
fi
grep -Fq "collector checks" "$TEST_ROOT/install.out"
[[ ! -f "$SERVICES_STOPPED" ]]
[[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$PREVIOUS_ID" ]]
: >"$LOG_FILE"

# Neither direction may give a pending widget to a worker without collector checks.
if VEETBOT_TEST_PENDING_WIDGETS=1 run_rollback >"$TEST_ROOT/widgets.out" 2>&1; then
  echo "Rollback accepted a worker without collector checks" >&2
  exit 1
fi
grep -Fq "collector checks" "$TEST_ROOT/widgets.out"
[[ ! -f "$SERVICES_STOPPED" ]]
[[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$PREVIOUS_ID" ]]
: >"$LOG_FILE"
if VEETBOT_TEST_PENDING_WIDGETS=1 VEETBOT_TEST_WIDGET_SUPPORT=1 \
  VEETBOT_TEST_PREVIOUS_WIDGET_SUPPORT=0 VEETBOT_TEST_FAIL_DOCS_SWITCH_ONCE=1 \
  run_rollback >"$TEST_ROOT/widgets-fallback.out" 2>&1; then
  echo "Rollback did not report the publication failure" >&2
  exit 1
fi
grep -Fq "collector checks" "$TEST_ROOT/widgets-fallback.out"
[[ -f "$SERVICES_STOPPED" ]]
[[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$TARGET_ID" ]]
if grep -Fxq "restarted release $PREVIOUS_ID" "$LOG_FILE"; then
  echo "Rollback restarted a worker without collector checks" >&2
  exit 1
fi
VEETBOT_TEST_PENDING_WIDGETS=1 VEETBOT_TEST_WIDGET_SUPPORT=1 run_rollback
[[ ! -f "$SERVICES_STOPPED" ]]
rm -f -- "$FAIL_MARKER"
reset_release_fixture
: >"$LOG_FILE"

# A worker that cannot settle a saved script decision must never take ownership.
for pending in 1 malformed; do
  if VEETBOT_TEST_PENDING_SCRIPTS="$pending" run_rollback >"$TEST_ROOT/bridge.out" 2>&1; then
    echo "Rollback accepted an incompatible worker with script handoffs: $pending" >&2
    exit 1
  fi
  grep -Fq "script handoff" "$TEST_ROOT/bridge.out"
  [[ ! -f "$SERVICES_STOPPED" ]]
  [[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$PREVIOUS_ID" ]]
  grep -Fq "/health/ready" "$LOG_FILE"
  : >"$LOG_FILE"
done

# Older dispatchers must never start with a live Direct messages connection.
if VEETBOT_TEST_DELIVERY_COMPATIBILITY=incompatible run_rollback \
  >"$TEST_ROOT/incompatible-delivery.out" 2>&1; then
  printf 'rollback with an incompatible Direct messages connection unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fq 'Direct messages' "$TEST_ROOT/incompatible-delivery.out"
grep -Fq '/health/ready' "$LOG_FILE" || {
  echo "Rollback refusal did not verify readiness of the restored release" >&2
  exit 1
}
grep -Fq "systemctl is-active --quiet veetbot-api" "$LOG_FILE"
[[ ! -f "$SERVICES_STOPPED" ]]
[[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$PREVIOUS_ID" ]]
: >"$LOG_FILE"

if VEETBOT_TEST_DELIVERY_COMPATIBILITY=incompatible VEETBOT_TEST_FAIL_RESTART=1 \
  run_rollback >"$TEST_ROOT/failed-restore.out" 2>&1; then
  echo "Rollback with a failed restoration unexpectedly succeeded" >&2
  exit 1
else
  [[ "$?" == 2 ]]
fi
grep -Fq 'Direct messages' "$TEST_ROOT/failed-restore.out"
grep -Fq "Failed to restore release $PREVIOUS_ID" "$TEST_ROOT/failed-restore.out"
: >"$LOG_FILE"

# After a catalog-preserving downgrade the outgoing release can no longer serve.
if VEETBOT_TEST_PREVIOUS_SCHEMA_COMPATIBILITY=incompatible VEETBOT_TEST_FAIL_DOCS_SWITCH_ONCE=1 \
  run_rollback >"$TEST_ROOT/downgraded-fallback.out" 2>&1; then
  echo "Rollback unexpectedly restarted a schema-incompatible fallback" >&2
  exit 1
else
  [[ "$?" == 2 ]]
fi
grep -Fq 'Keep services stopped' "$TEST_ROOT/downgraded-fallback.out"
[[ -f "$SERVICES_STOPPED" ]]
if grep -Fxq "restarted release $PREVIOUS_ID" "$LOG_FILE"; then
  echo "The schema-incompatible outgoing release restarted" >&2
  exit 1
fi
rm -f -- "$FAIL_MARKER"
: >"$LOG_FILE"

# A legacy mapper treats delivery as a read even after the owner withdrew it.
if VEETBOT_TEST_DELIVERY_COMPATIBILITY=incompatible VEETBOT_TEST_OWNER_EFFECT=network_read \
  VEETBOT_TEST_OWNER_IDEMPOTENCY=read_only run_rollback >"$TEST_ROOT/legacy-read.out" 2>&1; then
  echo "Rollback reopened delivery on a Read-only connection" >&2
  exit 1
fi
grep -Fq 'Read-only' "$TEST_ROOT/legacy-read.out"
grep -Fq 'FROM mcp_servers' "$LOG_FILE"
grep -Fq 'row_security=off' "$LOG_FILE"
: >"$LOG_FILE"

if VEETBOT_TEST_INCOMPATIBLE_SCHEDULE_REVISIONS=1 \
  VEETBOT_TEST_REQUIRE_QUIESCED_QUERY=1 \
  run_rollback >"$TEST_ROOT/incompatible-schedule.out" 2>&1; then
  printf 'rollback across incompatible schedule revisions unexpectedly succeeded\n' >&2
  exit 1
fi
[[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$PREVIOUS_ID" ]]
[[ "$(basename "$(readlink -f "$DOCS_ROOT/current")")" == "$PREVIOUS_ID" ]]
[[ "$(basename "$(readlink -f "$WEBSITE_ROOT/current")")" == "$PREVIOUS_ID" ]]
grep -Fq "docker compose --env-file $ENV_FILE" "$LOG_FILE"
grep -Fq 'systemctl stop veetbot-execution' "$LOG_FILE"
grep -Fq 'timeout --signal=TERM --kill-after=5s 20s docker compose' "$LOG_FILE"
grep -Fq -- '--env PGCONNECT_TIMEOUT=5' "$LOG_FILE"
grep -Fq -- '--env PGOPTIONS=-c statement_timeout=5000' "$LOG_FILE"
: >"$LOG_FILE"

# ADR-0291: a target from before it refuses to start the schedule role with this
# flag. A refused rollback changes nothing, so the current release keeps the flag.
if VEETBOT_TEST_TARGET_MCP_COMPATIBILITY=incompatible \
  VEETBOT_TEST_TARGET_CALENDAR_COMPATIBILITY=compatible \
  VEETBOT_TEST_INCOMPATIBLE_SCHEDULE_REVISIONS=1 \
  run_rollback >"$TEST_ROOT/schedule-flag-kept.out" 2>&1; then
  printf 'rollback across schedules that name servers unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fxq 'AGENT_SVP_ENABLED=1' "$SCHEDULE_ENV_FILE"
grep -Fxq 'schedule flag at restart: 1' "$LOG_FILE"
[[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$PREVIOUS_ID" ]]
: >"$LOG_FILE"

# A failure after the flag was removed puts it back before the current release restarts.
if VEETBOT_TEST_TARGET_MCP_COMPATIBILITY=incompatible \
  VEETBOT_TEST_TARGET_CALENDAR_COMPATIBILITY=compatible \
  VEETBOT_TEST_FAIL_DOCS_SWITCH_ONCE=1 \
  run_rollback >"$TEST_ROOT/schedule-flag-restored.out" 2>&1; then
  printf 'rollback with a failed switch unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fq 'tee '"$SCHEDULE_ENV_FILE" "$LOG_FILE"
grep -Fxq 'AGENT_SVP_ENABLED=1' "$SCHEDULE_ENV_FILE"
if [[ "$(grep '^schedule flag at restart:' "$LOG_FILE" | tail -n 1)" != "schedule flag at restart: 1" ]]; then
  printf 'the current release restarted without its schedule flag\n' >&2
  exit 1
fi
[[ -z "$(find "$TEST_ROOT" -maxdepth 1 -name 'veetbot-schedule.env.rollback-*')" ]]
[[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$PREVIOUS_ID" ]]
/bin/rm -f -- "$FAIL_MARKER"
: >"$LOG_FILE"

# Nor can it read a stored schedule that names servers, which its model forbids.
if VEETBOT_TEST_TARGET_MCP_COMPATIBILITY=incompatible \
  VEETBOT_TEST_TARGET_CALENDAR_COMPATIBILITY=compatible \
  VEETBOT_TEST_SCHEDULE_ENV_FILE="$PLAIN_SCHEDULE_ENV_FILE" \
  VEETBOT_TEST_INCOMPATIBLE_SCHEDULE_REVISIONS=1 \
  VEETBOT_TEST_REQUIRE_QUIESCED_QUERY=1 \
  run_rollback >"$TEST_ROOT/named-servers.out" 2>&1; then
  printf 'rollback across schedules that name servers unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fq "definition -> 'mcp_servers' IS NOT NULL" "$LOG_FILE"
if grep -Fq 'MONTHLY' "$LOG_FILE"; then
  printf 'a calendar-compatible target was checked for calendar revisions\n' >&2
  exit 1
fi
[[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$PREVIOUS_ID" ]]
: >"$LOG_FILE"

if VEETBOT_TEST_FAIL_DOCS_SWITCH_ONCE=1 run_rollback \
  >"$TEST_ROOT/failed.out" 2>&1; then
  printf 'rollback with a failed documentation switch unexpectedly succeeded\n' >&2
  exit 1
fi
[[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$PREVIOUS_ID" ]] || {
  printf 'application pointer was not restored\n' >&2
  exit 1
}
[[ "$(basename "$(readlink -f "$DOCS_ROOT/current")")" == "$PREVIOUS_ID" ]] || {
  printf 'documentation pointer was not restored\n' >&2
  exit 1
}
[[ "$(cat "$DOCKER_STATE")" == previous-image-id ]] || {
  printf 'production image tag was not restored\n' >&2
  exit 1
}
grep -Fq 'docker tag previous-image-id agent-core-sandbox:production' "$LOG_FILE"
[[ "$(cat "$BUILDER_STATE")" == previous-builder-id ]] || {
  printf 'production builder image tag was not restored\n' >&2
  exit 1
}
grep -Fq 'docker tag previous-builder-id veetbot-cockpit-builder:production' "$LOG_FILE"
[[ "$(cat "$CODE_SANDBOX_STATE")" == previous-code-sandbox-id ]] || {
  printf 'production code sandbox image tag was not restored\n' >&2
  exit 1
}
grep -Fq 'docker tag previous-code-sandbox-id veetbot-code-sandbox:production' "$LOG_FILE"

rm -f -- "$WEBSITE_FAIL_MARKER"
: >"$LOG_FILE"
if VEETBOT_TEST_FAIL_WEBSITE_SWITCH_ONCE=1 run_rollback \
  >"$TEST_ROOT/website-failed.out" 2>&1; then
  printf 'rollback with a failed website switch unexpectedly succeeded\n' >&2
  exit 1
fi
[[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$PREVIOUS_ID" ]] || {
  printf 'application pointer was not restored after website failure\n' >&2
  exit 1
}
[[ "$(basename "$(readlink -f "$DOCS_ROOT/current")")" == "$PREVIOUS_ID" ]] || {
  printf 'documentation pointer was not restored after website failure\n' >&2
  exit 1
}
[[ "$(basename "$(readlink -f "$WEBSITE_ROOT/current")")" == "$PREVIOUS_ID" ]] || {
  printf 'website pointer was not restored\n' >&2
  exit 1
}
[[ "$(cat "$DOCKER_STATE")" == previous-image-id ]]

rm -f -- "$FAIL_MARKER"
: >"$LOG_FILE"
if VEETBOT_TEST_READY_RELEASE=20260810-152244-bbbbbbb run_rollback \
  >"$TEST_ROOT/mismatched.out" 2>&1; then
  printf 'rollback with a mismatched readiness identity unexpectedly succeeded\n' >&2
  exit 1
fi
[[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$PREVIOUS_ID" ]]
[[ "$(basename "$(readlink -f "$DOCS_ROOT/current")")" == "$PREVIOUS_ID" ]]
[[ "$(basename "$(readlink -f "$WEBSITE_ROOT/current")")" == "$PREVIOUS_ID" ]]
[[ "$(cat "$DOCKER_STATE")" == previous-image-id ]]

: >"$LOG_FILE"
if VEETBOT_TEST_READY_RELEASE=20260810-152233-ABCDEF0 run_rollback \
  >"$TEST_ROOT/case-mismatched.out" 2>&1; then
  printf 'rollback with a case-mismatched readiness identity unexpectedly succeeded\n' >&2
  exit 1
fi
[[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$PREVIOUS_ID" ]]
[[ "$(basename "$(readlink -f "$DOCS_ROOT/current")")" == "$PREVIOUS_ID" ]]
[[ "$(basename "$(readlink -f "$WEBSITE_ROOT/current")")" == "$PREVIOUS_ID" ]]
[[ "$(cat "$DOCKER_STATE")" == previous-image-id ]]

# Every unit restarts at once, and on the production host the API has needed
# more than a minute to bind. The runbook waits for it instead of reverting on
# the first refused connection.
: >"$LOG_FILE"
if ! VEETBOT_TEST_ENFORCE_PUBLICATION_ORDER=1 VEETBOT_TEST_HEALTH_REFUSALS=120 run_rollback >"$TEST_ROOT/slow-start.out" 2>&1; then
  tail -n 5 "$TEST_ROOT/slow-start.out" >&2
  printf 'rollback reverted while the restarted API was still starting\n' >&2
  exit 1
fi
[[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$TARGET_ID" ]]
[[ "$(basename "$(readlink -f "$DOCS_ROOT/current")")" == "$TARGET_ID" ]]
[[ "$(basename "$(readlink -f "$WEBSITE_ROOT/current")")" == "$TARGET_ID" ]]
[[ "$(cat "$DOCKER_STATE")" == target-image-id ]]
[[ "$(cat "$BUILDER_STATE")" == target-builder-id ]]
[[ "$(cat "$CODE_SANDBOX_STATE")" == target-code-sandbox-id ]]
grep -Fq \
  'systemctl restart veetbot-execution veetbot-maintenance veetbot-worker veetbot-async-worker veetbot-api' \
  "$LOG_FILE"
[[ "$(grep -c '^curl ' "$LOG_FILE")" == 121 ]]
[[ "$(grep -cFx 'sleep 1' "$LOG_FILE")" == 120 ]]

# A target released before Milestone 35, on a host that never had a builder or
# a code sandbox, rolls back without touching either tag.
for pointer in "$DEPLOY_ROOT/current" "$DOCS_ROOT/current" "$WEBSITE_ROOT/current"; do
  root="$(dirname "$pointer")"
  [[ "$pointer" == "$DEPLOY_ROOT/current" ]] && root="$DEPLOY_ROOT"
  /bin/rm -f -- "$pointer"
  ln -s "$root/releases/$PREVIOUS_ID" "$pointer"
done
printf '%s\n' previous-image-id >"$DOCKER_STATE"
/bin/rm -f -- "$BUILDER_STATE" "$CODE_SANDBOX_STATE"
: >"$LOG_FILE"
if ! VEETBOT_TEST_DELIVERY_COMPATIBILITY=incompatible VEETBOT_TEST_OWNER_EFFECT=external_write \
  VEETBOT_TEST_TARGET_HAS_BUILDER=0 VEETBOT_TEST_TARGET_HAS_CODE_SANDBOX=0 run_rollback >"$TEST_ROOT/pre-cockpit.out" 2>&1; then
  tail -n 5 "$TEST_ROOT/pre-cockpit.out" >&2
  printf 'rollback to a release without a builder image failed\n' >&2
  exit 1
fi
[[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$TARGET_ID" ]]
[[ "$(cat "$DOCKER_STATE")" == target-image-id ]]
[[ ! -e "$BUILDER_STATE" ]]
[[ ! -e "$CODE_SANDBOX_STATE" ]]
if grep -Fq 'veetbot-code-sandbox:production' <(grep '^docker tag' "$LOG_FILE"); then
  printf 'rollback to a release without a code sandbox image retagged one\n' >&2
  exit 1
fi
if grep -Fq 'docker tag veetbot-cockpit-builder' "$LOG_FILE" \
  || grep -Fq 'veetbot-cockpit-builder:production' <(grep '^docker tag' "$LOG_FILE"); then
  printf 'rollback to a release without a builder image retagged a builder\n' >&2
  exit 1
fi

# A rollback below ADR-0291 removes only the flag, before the target's units start.
for pointer in "$DEPLOY_ROOT/current" "$DOCS_ROOT/current" "$WEBSITE_ROOT/current"; do
  root="$(dirname "$pointer")"
  [[ "$pointer" == "$DEPLOY_ROOT/current" ]] && root="$DEPLOY_ROOT"
  /bin/rm -f -- "$pointer"
  ln -s "$root/releases/$PREVIOUS_ID" "$pointer"
done
printf '%s\n' 'AGENT_SVP_ENABLED=1' 'AGENT_COCKPIT_ENABLED=1' >"$SCHEDULE_ENV_FILE"
: >"$LOG_FILE"
if ! VEETBOT_TEST_DELIVERY_COMPATIBILITY=incompatible VEETBOT_TEST_OWNER_ENABLED=0 \
  VEETBOT_TEST_TARGET_MCP_COMPATIBILITY=incompatible \
  VEETBOT_TEST_TARGET_CALENDAR_COMPATIBILITY=compatible \
  run_rollback >"$TEST_ROOT/schedule-flag-removed.out" 2>&1; then
  tail -n 5 "$TEST_ROOT/schedule-flag-removed.out" >&2
  printf 'rollback below ADR-0291 with the schedule flag failed\n' >&2
  exit 1
fi
[[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$TARGET_ID" ]]
[[ "$(cat "$SCHEDULE_ENV_FILE")" == 'AGENT_COCKPIT_ENABLED=1' ]]
grep -Fxq 'schedule flag at restart: 0' "$LOG_FILE"
grep -Fq 'Add AGENT_SVP_ENABLED=1 back' "$TEST_ROOT/schedule-flag-removed.out"
[[ -z "$(find "$TEST_ROOT" -maxdepth 1 -name 'veetbot-schedule.env.rollback-*')" ]]

# A failed selection is never a restartable fallback, even at the same database head.
for pointer in "$DEPLOY_ROOT/current" "$DOCS_ROOT/current" "$WEBSITE_ROOT/current"; do
  /bin/rm -f -- "$pointer"
  ln -s "$(dirname "$pointer")/releases/$PREVIOUS_ID" "$pointer"
done
touch "$DEPLOY_ROOT/releases/$PREVIOUS_ID/.activation-pending" "$DEPLOY_ROOT/releases/$PREVIOUS_ID/.migration-attempt"
: >"$LOG_FILE"
if VEETBOT_TEST_DELIVERY_COMPATIBILITY=incompatible run_rollback >"$TEST_ROOT/pending-fallback.out" 2>&1; then
  echo "Rollback accepted an incompatible destination" >&2
  exit 1
fi
if grep -q '^systemctl restart ' "$LOG_FILE"; then
  echo "Rollback restarted its incompletely activated fallback" >&2
  exit 1
fi
[[ -f "$SERVICES_STOPPED" ]]
if VEETBOT_TEST_RUNNING_BROWSER_IMAGE=abandoned-image run_rollback >"$TEST_ROOT/wrong-browser.out" 2>&1; then
  echo "Rollback retired the selected candidate while its browser image was still serving" >&2
  exit 1
fi
[[ -f "$DEPLOY_ROOT/shared/rollback-pending" && -f "$DEPLOY_ROOT/releases/$PREVIOUS_ID/.activation-pending" ]]
if VEETBOT_TEST_KILL_AFTER_SWITCH=1 run_rollback >"$TEST_ROOT/killed-rollback.out" 2>&1; then
  echo "Interrupted rollback unexpectedly succeeded" >&2
  exit 1
fi
[[ "$(basename "$(readlink -f "$DEPLOY_ROOT/current")")" == "$TARGET_ID" ]]
[[ -f "$DEPLOY_ROOT/releases/$PREVIOUS_ID/.activation-pending" ]]
run_rollback >"$TEST_ROOT/resumed-rollback.out" 2>&1
[[ ! -f "$DEPLOY_ROOT/releases/$PREVIOUS_ID/.activation-pending" ]]
[[ ! -f "$DEPLOY_ROOT/releases/$PREVIOUS_ID/.migration-attempt" ]]
[[ ! -e "$DEPLOY_ROOT/shared/rollback-pending" ]]

# The database advanced while current stayed on the predecessor.
candidate_id=20260810-152300-2222222
candidate="$DEPLOY_ROOT/releases/$candidate_id"
mkdir -p "$candidate/.venv/bin"
cp "$DEPLOY_ROOT/releases/$PREVIOUS_ID/.venv/bin/python" "$candidate/.venv/bin/"
ln -s python "$candidate/.venv/bin/alembic"
touch "$candidate/.activation-pending"
printf 'VEETBOT_RELEASE_ID=%s\n' "$candidate_id" >"$candidate/.release.env"
printf '%s\n' "$TARGET_ID" >"$candidate/.migration-attempt"
export VEETBOT_ABANDON_RELEASE_ID="$candidate_id"
catalog_preflight >"$TEST_ROOT/unselected-preflight.out" 2>&1 || {
  echo "Could not verify an unselected candidate against its serving predecessor and database" >&2
  exit 1
}
[[ ! -e "$DEPLOY_ROOT/shared/rollback-pending" ]]
printf '%s\n' "$PREVIOUS_ID" >"$candidate/.migration-attempt"
if catalog_preflight; then echo "Accepted the wrong predecessor" >&2; exit 1; fi
printf '%s\n' "$TARGET_ID" >"$candidate/.migration-attempt"
if VEETBOT_TEST_PREVIOUS_SCHEMA_COMPATIBILITY=incompatible catalog_preflight; then
  echo "Accepted a candidate incompatible with the committed database" >&2
  exit 1
fi
if run_rollback; then echo "Retired an unverified candidate" >&2; exit 1; fi
if VEETBOT_TEST_INCOMPATIBLE_SCHEDULE_REVISIONS=1 catalog_preflight quiesced; then
  echo "Accepted an unreadable schedule before abandoning a candidate" >&2
  exit 1
fi
[[ ! -e "$DEPLOY_ROOT/shared/rollback-pending" ]]
# A failed backup at this point must leave the original candidate retryable.
catalog_preflight prepare || { echo "Could not quiesce for backup before committing rollback" >&2; exit 1; }
[[ ! -f "$DEPLOY_ROOT/shared/rollback-pending" && -f "$candidate/.migration-attempt" ]]
[[ -f "$SERVICES_STOPPED" && "$(readlink -f "$DEPLOY_ROOT/current")" == "$DEPLOY_ROOT/releases/$TARGET_ID" ]]
if VEETBOT_TEST_BROWSER_REFUSAL=1 catalog_preflight quiesced; then
  echo "Abandoned the candidate without restoring the predecessor browser" >&2
  exit 1
fi
grep -Fxq "probing $TARGET_ID $TARGET_ID $TARGET_ID" "$DEPLOY_ROOT/shared/rollback-pending"
if VEETBOT_TEST_ROTATE_DURING_START=1 catalog_preflight quiesced; then
  echo "Recorded a ready browser after its bind source changed during startup" >&2
  exit 1
fi
grep -Fxq "probing $TARGET_ID $TARGET_ID $TARGET_ID" "$DEPLOY_ROOT/shared/rollback-pending"
catalog_preflight quiesced
grep -Eq "^ready [0-9a-f]{64} $TARGET_ID $TARGET_ID $TARGET_ID$" "$DEPLOY_ROOT/shared/rollback-pending"
cp "$ENV_FILE" "$ENV_FILE.rotated" && mv "$ENV_FILE.rotated" "$ENV_FILE"
if VEETBOT_PARK_AND_DOWNGRADE_CATALOGS=1 VEETBOT_TEST_BROWSER_REFUSAL=1 catalog_preflight quiesced; then
  echo "Parked catalogs despite a browser refusal" >&2
  exit 1
fi
if grep -Fxq "park catalogs" "$LOG_FILE"; then echo "Catalogs were parked before browser admission" >&2; exit 1; fi
grep -Fxq "probing $TARGET_ID $TARGET_ID $TARGET_ID" "$DEPLOY_ROOT/shared/rollback-pending"
catalog_preflight quiesced
VEETBOT_PARK_AND_DOWNGRADE_CATALOGS=1 catalog_preflight quiesced
grep -Fxq "park catalogs" "$LOG_FILE"
cp "$ENV_FILE" "$ENV_FILE.rotated" && mv "$ENV_FILE.rotated" "$ENV_FILE"
if VEETBOT_TEST_BROWSER_REFUSAL=1 run_rollback; then
  echo "Reused the browser after its bound credential changed" >&2
  exit 1
fi
unset VEETBOT_ABANDON_RELEASE_ID
run_rollback
[[ ! -e "$candidate/.migration-attempt" && ! -e "$DEPLOY_ROOT/shared/rollback-pending" ]]

printf 'manual rollback tests passed\n'
