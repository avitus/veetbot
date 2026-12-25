#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RELEASE_SCRIPT="$SCRIPT_DIR/release.sh"
TEST_ROOT="$(cd "$(mktemp -d)" && pwd -P)"
# Permission fixtures below close directories, so reopen them before removal.
trap 'chmod -R u+rwX "$TEST_ROOT" 2>/dev/null || true; rm -rf -- "$TEST_ROOT"' EXIT

# Exercise the fixed privileged verifier path in a disposable release-script copy.
# Production has no caller-controlled privileged helper path.
sed "s|/usr/local/sbin/veetbot-recall-handoff|$TEST_ROOT/recall-handoff|g" \
  "$RELEASE_SCRIPT" >"$TEST_ROOT/release.sh"
chmod +x "$TEST_ROOT/release.sh"
RELEASE_SCRIPT="$TEST_ROOT/release.sh"
cat >"$TEST_ROOT/recall-handoff" <<'SH'
#!/usr/bin/env bash
set -eu
test -s "$VEETBOT_ROOT/releases/$1/.venv/recall-handoff-attempt"
printf 'recall-handoff %s\n' "$1" >>"$VEETBOT_TEST_LOG"
if [[ "${VEETBOT_TEST_STALE_RECALL:-0}" == 1 && "$2" == --commit && ! -e "$VEETBOT_ROOT/.expired-attempt" ]]; then
  cp "$VEETBOT_ROOT/releases/$1/.venv/recall-handoff-attempt" "$VEETBOT_ROOT/.expired-attempt"
  exit 75
fi
test "${VEETBOT_TEST_REFUSE_RECALL:-0}" != 1
SH
chmod +x "$TEST_ROOT/recall-handoff"
BIN_DIR="$TEST_ROOT/bin"
DEPLOY_ROOT="$TEST_ROOT/opt/veetbot"
SYSTEMD_DIR="$TEST_ROOT/systemd"
PROCESS_ROOT="$TEST_ROOT/proc"
ENV_FILE="$TEST_ROOT/veetbot.env"
PROFILE_AUTH_FILE="$TEST_ROOT/browser-profile-auth"
PROFILE_SESSION_FILE="$TEST_ROOT/browser-profile-session-secret"
PROFILE_KEY_DIR="$TEST_ROOT/browser-profile-keys"
SURFACE_ENV_FILE="$TEST_ROOT/veetbot-surface.env"
SURFACE_TELEGRAM_FILE="$TEST_ROOT/telegram-bot-token"
SURFACE_WA_ACCESS_FILE="$TEST_ROOT/whatsapp-access-token"
SURFACE_WA_APP_FILE="$TEST_ROOT/whatsapp-app-secret"
SURFACE_WA_HOOK_FILE="$TEST_ROOT/whatsapp-verify-token"
LOG_FILE="$TEST_ROOT/commands.log"
DOCKER_IMAGES="$TEST_ROOT/docker-images"
mkdir -p "$BIN_DIR" "$DEPLOY_ROOT/releases" "$SYSTEMD_DIR" "$PROCESS_ROOT/4242"
mkdir -m 0700 "$PROFILE_KEY_DIR"
printf '%s\n' 'synthetic-browser-profile-auth-value' >"$PROFILE_AUTH_FILE"
printf '%s\n' 'synthetic-browser-profile-session-secret-value' >"$PROFILE_SESSION_FILE"
printf '%s\n' 'key-v1' >"$PROFILE_KEY_DIR/current"
printf '%s\n' 'c3ludGhldGljLWtleS1ub3QtdXNlZC1ieS1zdHVi' >"$PROFILE_KEY_DIR/key-v1.key"
chmod 0600 "$PROFILE_AUTH_FILE" "$PROFILE_SESSION_FILE" \
  "$PROFILE_KEY_DIR/current" "$PROFILE_KEY_DIR/key-v1.key"
printf '%s%s\n' 'telegram-test-' 'value-1234' >"$SURFACE_TELEGRAM_FILE"
printf '%s%s\n' 'whatsapp-token-' 'value-1234' >"$SURFACE_WA_ACCESS_FILE"
printf '%s%s\n' 'whatsapp-app-' 'value-1234' >"$SURFACE_WA_APP_FILE"
printf '%s%s\n' 'whatsapp-hook-' 'value-1234' >"$SURFACE_WA_HOOK_FILE"
chmod 0600 \
  "$SURFACE_TELEGRAM_FILE" \
  "$SURFACE_WA_ACCESS_FILE" \
  "$SURFACE_WA_APP_FILE" \
  "$SURFACE_WA_HOOK_FILE"
printf '%s\n' \
  "DATABASE_URL=postgresql+asyncpg://agent:test"\
"@127.0.0.1:5432/agent" \
  'DEPLOYMENT_MODE=production' \
  'AUTH_MODE=token' \
  'AUTH_TENANT_ID=test' \
  'AUTH_PRINCIPAL_ID=surface' \
  'AUTH_ROLES=surface' \
  'AUTH_SCOPES=run.read,run.write,surface.read,surface.write' \
  'AGENT_SURFACE_API_ENABLED=0' \
  'AGENT_SURFACE_WORKER_ENABLED=0' \
  'AGENT_SURFACE_WHATSAPP_ENABLED=0' >"$SURFACE_ENV_FILE"
: >"$LOG_FILE"
test_database_url='postgresql+asyncpg://agent:'
test_database_url+='test@127.0.0.1:5432/agent'
printf '%s\n' \
  "DATABASE_URL=$test_database_url" \
  'DEPLOYMENT_MODE=production' \
  'AUTH_MODE=token' \
  'AUTH_TOKEN=synthetic-test-token' \
  'AUTH_TENANT_ID=test' \
  'AUTH_PRINCIPAL_ID=test' \
  'AGENT_RECORDS_ENABLED=1' \
  'AUTH_SCOPES=notification.read' \
  'SANDBOX_MECHANISM=gvisor' \
  "AGENT_ARTIFACT_ROOT=$TEST_ROOT/artifacts" \
  'VEETBOT_OPENAI_KEY=synthetic-test-provider-key' \
  "BROWSER_PROFILE_SERVICE_AUTH_FILE=$PROFILE_AUTH_FILE" \
  "BROWSER_PROFILE_SESSION_SECRET_FILE=$PROFILE_SESSION_FILE" \
  'BROWSER_PROFILE_CEREMONY_BASE_URL=https://browser.example.test' \
  "BROWSER_PROFILE_KEY_DIR=$PROFILE_KEY_DIR" >"$ENV_FILE"

# A negated pipeline never trips errexit, so a forbidden log line must fail
# through an explicit exit.
assert_log_lacks() {
  if grep -Fq -- "$1" "$LOG_FILE"; then
    printf 'forbidden command was run: %s\n' "$1" >&2
    exit 1
  fi
}

write_stub() {
  local name="$1"
  shift
  printf '#!/usr/bin/env bash\nset -Eeuo pipefail\n%s\n' "$*" >"$BIN_DIR/$name"
  chmod +x "$BIN_DIR/$name"
}

write_stub uv '
  printf "uv %s\n" "$*" >>"$VEETBOT_TEST_LOG"
  [[ "${VEETBOT_TEST_FAIL_UV:-0}" != 1 ]]
'
if [[ "$(uname -s)" == Darwin ]]; then
  # The Linux release reads a fresh handoff nonce from procfs on each attempt.
  write_stub cat '
    if [[ "$#" == 1 && "$1" == /proc/sys/kernel/random/uuid ]]; then
      /usr/bin/uuidgen | tr A-F a-f
    else
      exec /bin/cat "$@"
    fi
  '
  for tool in sha256sum timeout; do
    if ! command -v "$tool" >/dev/null; then ln -s "$(command -v "g$tool")" "$BIN_DIR/$tool"; fi
  done
fi
write_stub flock 'exit 0'
VEETBOT_TEST_GNU_STAT="$(command -v gstat || command -v stat)"
export VEETBOT_TEST_GNU_STAT
write_stub stat '
  if [[ "$1" == -L ]]; then exec "$VEETBOT_TEST_GNU_STAT" "$@"; fi
  file="${!#}"
  owner=veetbot
  if [[ "$file" == *browser-profile-verification.json ]]; then owner=65532; fi
  if [[ "${VEETBOT_TEST_BAD_VERIFICATION_OWNER:-0}" == 1 && "$file" == *browser-profile-verification.json ]]; then owner=1; fi
  if [[ "$file" == *bland-signing ]]; then owner=veetbot-call-ingress; fi
  if [[ "${VEETBOT_TEST_BAD_CALL_OWNER:-}" == "$file" ]]; then owner=unrelated; fi
  mode="$(/usr/bin/stat -c %a "$file" 2>/dev/null || /usr/bin/stat -f %Lp "$file")"
  if [[ -n "${VEETBOT_TEST_PERMISSIONS:-}" ]]; then
    while read -r prescribed_owner _ prescribed_mode prescribed_path; do
      if [[ "$prescribed_path" == "$file" ]]; then
        owner="$prescribed_owner"
        mode="${prescribed_mode#0}"
      fi
    done <"$VEETBOT_TEST_PERMISSIONS"
  fi
  printf "%s:%s\n" "$owner" "$mode"
'
write_stub getfacl '
  file="${!#}"
  [[ -e "$file" ]] || { printf "getfacl: %s: Permission denied\n" "$file" >&2; exit 1; }
  if [[ "${VEETBOT_TEST_BAD_CALL_ACL:-}" == "$file" ]]; then
    printf "user::rw-\nuser:unrelated:r--\ngroup::---\nmask::r--\nother::---\n"
  else
    printf "user::rw-\ngroup::---\nother::---\n"
  fi
'
write_stub mv '
  if [[ "${1:-}" == -Tf ]]; then
    shift
    source="$1"
    target="$2"
    /bin/rm -f -- "$target"
    /bin/mv "$source" "$target"
    if [[ "${VEETBOT_TEST_KILL_AFTER_SELECTION:-0}" == 1 && "$target" == "$VEETBOT_ROOT/current" ]]; then
      kill -KILL "$PPID"
    fi
  else
    /bin/mv "$@"
  fi
'
write_stub readlink '
  if [[ "${1:-}" == -f ]]; then
    shift
    target="$(/usr/bin/readlink "$1")" || exit 1
    if [[ "$target" = /* ]]; then printf "%s\n" "$target"; else
      printf "%s/%s\n" "$(cd "$(dirname "$1")" && pwd)" "$target"
    fi
  else
    /usr/bin/readlink "$@"
  fi
'
write_stub docker '
  printf "docker %s\n" "$*" >>"$VEETBOT_TEST_LOG"
  if [[ "${1:-}" == compose && " $* " == *" up "* && "${!#}" == browser-profile-service ]]; then
    printf "profile deployment %s %s\n" "$PWD" "$BROWSER_PROFILE_SERVICE_IMAGE" >>"$VEETBOT_TEST_LOG"
    if [[ "${VEETBOT_TEST_KILL_AFTER_PROFILE:-0}" == 1 ]]; then kill -KILL "$PPID"; fi
  fi
  image_state() { printf "%s/%s" "$VEETBOT_TEST_DOCKER_IMAGES" "$1"; }
  add_tag() {
    local reference="$1" state
    mkdir -p "$VEETBOT_TEST_DOCKER_IMAGES"
    state="$(image_state "${reference%%:*}")"
    grep -Fxq -- "${reference#*:}" "$state" 2>/dev/null \
      || printf "%s\n" "${reference#*:}" >>"$state"
  }
  if [[ "${1:-}" == run && " $* " == *" --runtime runsc "* ]]; then
    [[ "${VEETBOT_TEST_CANARY_FAILS:-0}" != 1 ]] || exit 1
  elif [[ "${1:-}" == run && " $* " == *" --entrypoint /bin/rm "* ]]; then
    target="${!#}"
    [[ "$target" == /releases/* ]]
    [[ "${VEETBOT_TEST_CONTAINER_PRUNE_FAILS:-0}" != 1 ]] || exit 1
    /bin/rm -rf -- "$VEETBOT_ROOT/releases/${target##*/}"
  elif [[ "${1:-}" == build ]]; then
    while (($#)); do
      if [[ "$1" == -t ]]; then add_tag "$2"; shift 2; else shift; fi
    done
  elif [[ "${1:-}" == tag ]]; then
    add_tag "$3"
  elif [[ "${1:-}" == image && "${2:-}" == ls ]]; then
    state="$(image_state "${!#}")"
    [[ -f "$state" ]] && cat "$state"
    exit 0
  elif [[ "${1:-}" == image && "${2:-}" == rm ]]; then
    reference="$3"
    state="$(image_state "${reference%%:*}")"
    if [[ "$reference" == "${VEETBOT_TEST_UNREMOVABLE_IMAGE:-}" ]]; then
      printf "Error response from daemon: conflict: unable to remove %s\n" "$reference" >&2
      exit 1
    fi
    if ! grep -Fxq -- "${reference#*:}" "$state" 2>/dev/null; then
      printf "Error response from daemon: No such image: %s\n" "$reference" >&2
      exit 1
    fi
    grep -Fxv -- "${reference#*:}" "$state" >"$state.next" || true
    /bin/mv "$state.next" "$state"
  elif [[ "${1:-}" == create ]]; then
    printf "cockpit-runtime-container\n"
  elif [[ "${1:-}" == cp && "${2:-}" == cockpit-runtime-container:/opt/cockpit/dist/runtime/. ]]; then
    # The builder image holds its content-addressed runtime and its manifest.
    mkdir -p "$3"
    printf "<host>" >"$3/$(printf a%.0s {1..64}).html"
    printf "(()=>{})();" >"$3/$(printf b%.0s {1..64}).js"
    html="$(printf a%.0s {1..64})"; js="$(printf b%.0s {1..64})"
    printf "{\"kit_api\":1,\"entry\":\"%s.html\",\"assets\":{\"host.html\":{\"name\":\"%s.html\",\"sha256\":\"%s\"},\"host.js\":{\"name\":\"%s.js\",\"sha256\":\"%s\"}},\"release\":\"%s\"}\n" \
      "$html" "$html" "$html" "$js" "$js" "$VEETBOT_TEST_RELEASE" >"$3/manifest.json"
  elif [[ "${1:-}" == rm && "${2:-}" == cockpit-runtime-container ]]; then
    exit 0
  elif [[ "${1:-}" == ps ]]; then
    printf "%s\n" "${VEETBOT_TEST_RUNNING_IMAGES:-}"
  elif [[ "${1:-}" == system && "${2:-}" == df ]]; then
    printf "TYPE   TOTAL  ACTIVE  SIZE  RECLAIMABLE\n"
  fi
'
write_stub rm '
  target="${!#}"
  if [[ -n "${VEETBOT_TEST_UNPRUNABLE_RELEASE:-}" \
    && "$target" == "$VEETBOT_ROOT/releases/$VEETBOT_TEST_UNPRUNABLE_RELEASE" ]]; then
    printf "rm: cannot remove %s: Permission denied\n" "$target" >&2
    exit 1
  fi
  /bin/rm "$@"
'
write_stub sudo '
  printf "sudo %s\n" "$*" >>"$VEETBOT_TEST_LOG"
  if [[ "${1:-}" == -n ]]; then shift; fi
  "$@"
'
write_stub systemctl '
  printf "systemctl %s\n" "$*" >>"$VEETBOT_TEST_LOG"
  unit="${!#}"
  if [[ "${1:-}" == is-active && "$unit" == "${VEETBOT_TEST_INACTIVE_UNIT:-}" ]]; then
    exit 3
  fi
  if [[ "${1:-}" == show ]]; then
    if [[ " $* " == *" NRestarts "* ]]; then
      if [[ "$unit" == "${VEETBOT_TEST_RESTARTED_UNIT:-}" ]]; then printf "2\n"; else printf "0\n"; fi
    elif [[ " $* " == *" veetbot-execution "* ]]; then
      printf "4343\n"
    else
      printf "4242\n"
    fi
  fi
'
write_stub setfacl '
  printf "setfacl %s\n" "$*" >>"$VEETBOT_TEST_LOG"
'
write_stub sleep '
  printf "sleep %s\n" "$*" >>"$VEETBOT_TEST_LOG"
'
write_stub curl '
  headers=""
  request_url=""
  while (($#)); do
    if [[ "$1" == --dump-header ]]; then
      headers="$2"
      shift 2
    else
      request_url="$1"
      shift
    fi
  done
  if [[ -n "$headers" ]]; then
    printf "curl health\n" >>"$VEETBOT_TEST_LOG"
    if [[ "${VEETBOT_TEST_FAIL_HEALTH:-0}" == 1 ]]; then exit 1; fi
    probes="$(grep -cFx "curl health" "$VEETBOT_TEST_LOG")"
    if (( probes <= ${VEETBOT_TEST_HEALTH_REFUSALS:-0} )); then exit 7; fi
    printf "HTTP/1.1 200 OK\r\nX-Veetbot-Release: %s\r\n\r\n" \
      "$VEETBOT_TEST_READY_RELEASE" >"$headers"
  else
    cat >"$VEETBOT_TEST_AUTH_HEADERS"
    # Standard input is spent on each attempt, so a retry must send the token again.
    if ! grep -Fq "Authorization: Bearer " "$VEETBOT_TEST_AUTH_HEADERS"; then
      printf "401"
      exit 0
    fi
    if [[ "$request_url" == */v1/settings/models ]]; then
      printf "curl model-settings\n" >>"$VEETBOT_TEST_LOG"
      attempt="$(grep -cFx "curl model-settings" "$VEETBOT_TEST_LOG")"
      if (( attempt <= ${VEETBOT_TEST_SETTINGS_TIMEOUTS:-0} )); then
        printf "000"
        exit 28
      fi
      printf "%s" "${VEETBOT_TEST_SETTINGS_STATUS:-200}"
      exit 0
    fi
    printf "curl session-index %s\n" "$request_url" >>"$VEETBOT_TEST_LOG"
    if [[ "${VEETBOT_TEST_FAIL_SESSION_INDEX:-0}" == 1 ]]; then exit 1; fi
    attempt="$(grep -cF "curl session-index" "$VEETBOT_TEST_LOG")"
    if (( attempt <= ${VEETBOT_TEST_SESSION_TIMEOUTS:-0} )); then
      printf "000"
      exit 28
    fi
    if (( attempt <= ${VEETBOT_TEST_SESSION_UNAVAILABLE:-0} )); then
      printf "503"
      exit 0
    fi
    printf "%s" "${VEETBOT_TEST_SESSION_STATUS:-200}"
  fi
'

make_stage() {
  local release_id="$1"
  local stage="$DEPLOY_ROOT/releases/$release_id"
  mkdir -p \
    "$stage/deploy/systemd" \
    "$stage/deploy/app" \
    "$stage/deploy" \
    "$stage/execution" \
    "$stage/scripts" \
    "$stage/.venv/bin"
  cp "$SCRIPT_DIR/owner-scopes.sh" "$SCRIPT_DIR/verify_runtime_assets.py" "$stage/deploy/app/"
  cp "$SCRIPT_DIR/../veetbot.env.example" "$stage/deploy/veetbot.env.example"
  touch \
    "$stage/pyproject.toml" \
    "$stage/uv.lock" \
    "$stage/alembic.ini" \
    "$stage/docker-compose.yml" \
    "$stage/deploy/docker-compose.production.yml" \
    "$stage/deploy/docker-compose.browser-verification.yml" \
    "$stage/deploy/browser-profile-service.Dockerfile" \
    "$stage/deploy/postgres.Dockerfile" \
    "$stage/deploy/veetbot-schedule.env.example" \
    "$stage/deploy/veetbot-notify.env.example" \
    "$stage/deploy/veetbot-surface.env.example" \
    "$stage/deploy/veetbot-call.env.example" \
    "$stage/deploy/veetbot-call-ingress.env.example" \
    "$stage/execution/sandbox.Dockerfile" \
    "$stage/execution/cockpit-builder.Dockerfile" \
    "$stage/execution/code-sandbox.Dockerfile" \
    "$stage/scripts/check_schedule_database_permissions.py" \
    "$stage/scripts/check_surface_database_permissions.py" \
    "$stage/scripts/database_role_permissions.py" \
    "$stage/scripts/check_provider_pins.py" \
    "$stage/scripts/check_production_deployment.py"
  for unit in \
    veetbot-api \
    veetbot-worker \
    veetbot-async-worker \
    veetbot-execution \
    veetbot-maintenance \
    veetbot-schedule \
    veetbot-notify \
    veetbot-surface \
    veetbot-call \
    veetbot-call-ingress; do
    printf '[Service]\nWorkingDirectory=/opt/veetbot/current\n' \
      >"$stage/deploy/systemd/$unit.service"
  done
  printf '%s\n' \
    '[Service]' \
    'WorkingDirectory=/opt/veetbot/current' \
    'EnvironmentFile=/etc/veetbot/veetbot-schedule.env' \
    >"$stage/deploy/systemd/veetbot-schedule.service"
  printf '%s\n' \
    '[Service]' \
    'WorkingDirectory=/opt/veetbot/current' \
    'EnvironmentFile=/etc/veetbot/veetbot-notify.env' \
    >"$stage/deploy/systemd/veetbot-notify.service"
  printf '%s\n' \
    '[Service]' \
    'WorkingDirectory=/opt/veetbot/current' \
    'EnvironmentFile=/etc/veetbot/veetbot-surface.env' \
    >"$stage/deploy/systemd/veetbot-surface.service"
  printf '#!/usr/bin/env bash\nprintf "alembic %%s\\n" "$*" >>"$VEETBOT_TEST_LOG"\n' \
    >"$stage/.venv/bin/alembic"
  printf '#!/usr/bin/env bash\nprintf "python %%s\\n" "$*" >>"$VEETBOT_TEST_LOG"\nprintf "execution socket %%s\\n" "${AGENT_EXECUTION_SERVICE_SOCKET:-missing}" >>"$VEETBOT_TEST_LOG"\nprintf "cockpit builder image %%s\\n" "${AGENT_COCKPIT_BUILDER_IMAGE:-missing}" >>"$VEETBOT_TEST_LOG"\nprintf "code sandbox image %%s\\n" "${AGENT_CODE_SANDBOX_IMAGE:-missing}" >>"$VEETBOT_TEST_LOG"\nif [[ "${VEETBOT_TEST_FAIL_SCHEDULE_PERMISSION:-0}" == 1 && "$*" == "-m scripts.check_schedule_database_permissions" ]]; then exit 1; fi\n' \
    >"$stage/.venv/bin/python"
  cat >>"$stage/.venv/bin/alembic" <<'ALEMBIC_STUB'
if [[ "${VEETBOT_TEST_KILL_AT_MIGRATION:-0}" == 1 && "$*" == *'upgrade head' ]]; then
  kill -KILL "$PPID"
  exit 1
fi
if [[ "${VEETBOT_TEST_CATALOG_REFUSAL:-}" == preserved && "$*" == *project_catalogs* ]]; then
  echo "Unusable preserved catalog" >&2
  exit 1
fi
if [[ "${VEETBOT_TEST_CATALOG_REFUSAL:-}" == late && "$*" == *"upgrade head" ]]; then
  exit 1
fi
if [[ "${VEETBOT_TEST_OUTGOING_REVISION_MISMATCH:-0}" == 1 && "$*" == "current --check-heads" \
  && "$0" != "$VEETBOT_ROOT/releases/$VEETBOT_TEST_RELEASE/.venv/bin/alembic" ]]; then exit 1; fi
ALEMBIC_STUB
  chmod +x "$stage/.venv/bin/alembic" "$stage/.venv/bin/python"
  cat >>"$stage/.venv/bin/python" <<'PYTHON_STUB'
if [[ "$*" == "-m scripts.check_surface_database_permissions" ]]; then
  database_login="${DATABASE_URL:-}"
  database_login="${database_login#*://}"
  printf 'surface permission check as %s\n' "${database_login%%:*}" >>"$VEETBOT_TEST_LOG"
  if [[ "${VEETBOT_TEST_FAIL_SURFACE_PERMISSION:-0}" == 1 ]]; then exit 1; fi
fi
if [[ "${1:-}" == scripts/check_provider_pins.py ]]; then
  if [[ "${VEETBOT_TEST_PIN_FAILURE:-}" == early ]] || \
    { [[ "${VEETBOT_TEST_PIN_FAILURE:-}" == final ]] && \
      grep -Fxq 'sudo systemctl stop veetbot-worker veetbot-async-worker' "$VEETBOT_TEST_LOG"; }; then
    printf 'FAIL: active run requires an unavailable provider registry; finish or cancel it first\n' >&2
    exit 1
  fi
fi
PYTHON_STUB
}

run_release() {
  local release_id="$1"
  # CircleCI's BASH_ENV prepends the real uv path in each stub subprocess.
  PATH="$BIN_DIR:$PATH" \
  BASH_ENV=/dev/null \
  VEETBOT_ROOT="$DEPLOY_ROOT" \
  VEETBOT_ENV_FILE="${VEETBOT_TEST_ENV_FILE:-$ENV_FILE}" \
  VEETBOT_SCHEDULE_ENV_FILE="${VEETBOT_TEST_SCHEDULE_ENV_FILE:-$TEST_ROOT/veetbot-schedule.env}" \
  VEETBOT_NOTIFY_ENV_FILE="${VEETBOT_TEST_NOTIFY_ENV_FILE:-$TEST_ROOT/veetbot-notify.env}" \
  VEETBOT_SURFACE_ENV_FILE="${VEETBOT_TEST_SURFACE_ENV_FILE:-$SURFACE_ENV_FILE}" \
  VEETBOT_CALL_ENV_FILE="${VEETBOT_TEST_CALL_ENV_FILE:-$TEST_ROOT/call-worker.env}" \
  VEETBOT_CALL_INGRESS_ENV_FILE="${VEETBOT_TEST_CALL_INGRESS_ENV_FILE:-$TEST_ROOT/call-ingress.env}" \
  VEETBOT_BROWSER_CONTROL_PLANE_CREDENTIAL_FILE="$PROFILE_AUTH_FILE" \
  VEETBOT_SYSTEMD_DIR="$SYSTEMD_DIR" \
  VEETBOT_PROCESS_ROOT="$PROCESS_ROOT" \
  VEETBOT_KEEP_RELEASES=2 \
  VEETBOT_HEALTH_TIMEOUT_SECS="${VEETBOT_TEST_HEALTH_TIMEOUT_SECS-2}" \
  VEETBOT_CALL_SETTLE_SECS="${VEETBOT_TEST_CALL_SETTLE_SECS:-0}" \
  VEETBOT_TEST_LOG="$LOG_FILE" \
  VEETBOT_TEST_AUTH_HEADERS="$TEST_ROOT/session-index-headers" \
  VEETBOT_TEST_RELEASE="$release_id" \
  VEETBOT_TEST_READY_RELEASE="${VEETBOT_TEST_READY_RELEASE:-$release_id}" \
  VEETBOT_TEST_UNPRUNABLE_RELEASE="${VEETBOT_TEST_UNPRUNABLE_RELEASE:-}" \
  VEETBOT_TEST_DOCKER_IMAGES="$DOCKER_IMAGES" \
  VEETBOT_TEST_RUNNING_IMAGES="${VEETBOT_TEST_RUNNING_IMAGES:-}" \
  VEETBOT_TEST_UNREMOVABLE_IMAGE="${VEETBOT_TEST_UNREMOVABLE_IMAGE:-}" \
  VEETBOT_TEST_FAIL_SCHEDULE_PERMISSION="${VEETBOT_TEST_FAIL_SCHEDULE_PERMISSION:-0}" \
  VEETBOT_API_BASE_URL="${VEETBOT_TEST_API_BASE_URL:-http://127.0.0.1:8000/}" \
    "$RELEASE_SCRIPT" "$release_id"
}

if run_release invalid-release >/dev/null 2>&1; then
  printf 'invalid release id unexpectedly succeeded\n' >&2
  exit 1
fi

invalid_base_id="20260810-152230-abcde00"
if VEETBOT_TEST_API_BASE_URL='https://api.example.test/v1?tenant=test' \
  run_release "$invalid_base_id" >"$TEST_ROOT/invalid-base.out" 2>&1; then
  printf 'release with a query-bearing API base URL unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fq 'VEETBOT_API_BASE_URL must be an HTTP(S) URL without a query or fragment' \
  "$TEST_ROOT/invalid-base.out"

for old_revision in 0000001 0000002 0000003; do
  mkdir -p "$DEPLOY_ROOT/releases/20260809-12000${old_revision: -1}-$old_revision"
done

release_id="20260810-152233-abcdef0"
make_stage "$release_id"
mkdir -p "$TEST_ROOT/artifacts/cockpit-runtime"
printf "<kept>" >"$TEST_ROOT/artifacts/cockpit-runtime/$(printf a%.0s {1..64}).html"
ln -s "$DEPLOY_ROOT/releases/$release_id" "$PROCESS_ROOT/4242/cwd"
legacy_unprunable_id="20260809-120001-0000001"
mkdir -p "$DOCKER_IMAGES"
# The oldest sandbox tag has no release directory left, so only tag-based
# retention can remove it.
printf '%s\n' \
  production \
  20260808-000000-0000000 \
  20260809-120001-0000001 \
  20260809-120002-0000002 \
  20260809-120003-0000003 >"$DOCKER_IMAGES/agent-core-sandbox"
printf '%s\n' \
  local \
  20260809-120001-0000001 \
  20260809-120002-0000002 \
  20260809-120003-0000003 >"$DOCKER_IMAGES/veetbot-browser-profile-service"
printf '%s\n' \
  production \
  20260809-120001-0000001 \
  20260809-120002-0000002 \
  20260809-120003-0000003 >"$DOCKER_IMAGES/veetbot-cockpit-builder"
printf '%s\n' \
  production \
  20260809-120001-0000001 \
  20260809-120002-0000002 \
  20260809-120003-0000003 >"$DOCKER_IMAGES/veetbot-code-sandbox"
running_images="$(printf '%s\n' \
  'veetbot-browser-profile-service:20260809-120001-0000001' \
  'agent-core-sandbox:production')"
VEETBOT_TEST_UNPRUNABLE_RELEASE="$legacy_unprunable_id" \
  VEETBOT_TEST_RUNNING_IMAGES="$running_images" \
  VEETBOT_TEST_UNREMOVABLE_IMAGE="agent-core-sandbox:20260809-120002-0000002" \
  VEETBOT_TEST_STALE_RECALL=1 run_release "$release_id" >"$TEST_ROOT/first.out" 2>&1
cat "$TEST_ROOT/first.out"

# An old host must gain the shipped settings scopes without editing its file.
owner_scopes="$DEPLOY_ROOT/releases/$release_id/.owner-scopes.env"
[[ -f "$owner_scopes" ]] || { printf 'release did not provision owner scopes\n' >&2; exit 1; }
grep -Eq '(^|,)settings.read(,|$)' "$owner_scopes"
grep -Eq '(^|,)settings.write(,|$)' "$owner_scopes"
grep -Fxq 'AUTH_SCOPES=notification.read' "$ENV_FILE"
grep -Fxq 'curl model-settings' "$LOG_FILE"
grep -Fxq "recall-handoff $release_id" "$LOG_FILE"
test -s "$DEPLOY_ROOT/releases/$release_id/.venv/recall-handoff-attempt"
test -s "$DEPLOY_ROOT/.expired-attempt"
comparison=0
cmp -s "$DEPLOY_ROOT/.expired-attempt" "$DEPLOY_ROOT/releases/$release_id/.venv/recall-handoff-attempt" || comparison=$?
if (( comparison != 1 )); then
  printf 'Expected a different retry nonce; cmp returned %s.\n' "$comparison" >&2
  exit 1
fi

[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$DEPLOY_ROOT/releases/$release_id" ]]
[[ -f "$DEPLOY_ROOT/releases/$release_id/.release.env" ]]
grep -Fxq 'AGENT_EXECUTION_SERVICE_SOCKET=/run/veetbot/execution.sock' \
  "$DEPLOY_ROOT/releases/$release_id/.release.env"
grep -Fxq 'AGENT_CODE_SANDBOX_IMAGE=veetbot-code-sandbox:production' \
  "$DEPLOY_ROOT/releases/$release_id/.release.env"
grep -Fq 'alembic -x verify_project_catalogs=1 upgrade head' "$LOG_FILE"
# Services cannot write bytecode under ProtectSystem=strict, so the release
# compiles it before promotion or every process start recompiles its imports.
grep -Fxq 'uv sync --frozen --no-dev --compile-bytecode' "$LOG_FILE"
grep -Fxq 'python -m compileall -q src' "$LOG_FILE"
[[ "$(grep -Fnx 'python -m compileall -q src' "$LOG_FILE" | cut -d: -f1)" -lt \
  "$(grep -Fn 'systemctl restart' "$LOG_FILE" | head -1 | cut -d: -f1)" ]]
grep -Fxq 'execution socket /run/veetbot/execution.sock' "$LOG_FILE"
grep -Fq 'docker build -f execution/sandbox.Dockerfile' "$LOG_FILE"
grep -Fq 'docker build -f deploy/browser-profile-service.Dockerfile' "$LOG_FILE"
grep -Fxq \
  "docker build -f execution/cockpit-builder.Dockerfile -t veetbot-cockpit-builder:$release_id ." \
  "$LOG_FILE"
grep -Fxq \
  "docker build -f execution/code-sandbox.Dockerfile -t veetbot-code-sandbox:$release_id ." \
  "$LOG_FILE"
[[ "$(grep -Fnx "docker build -f execution/code-sandbox.Dockerfile -t veetbot-code-sandbox:$release_id ." \
  "$LOG_FILE" | cut -d: -f1)" -lt \
  "$(grep -Fn 'alembic -x verify_project_catalogs=1 upgrade head' "$LOG_FILE" | head -1 | cut -d: -f1)" ]]
# The Cockpit builder canary builds a reference widget offline under gVisor,
# with the sandbox's isolation flags, before anything is migrated or promoted.
builder_canary="docker run --rm --pull=never --runtime runsc --network none --read-only"
builder_canary+=" --tmpfs /tmp:rw,noexec,nosuid,size=67108864 --user 65534:65534 --cap-drop ALL"
builder_canary+=" --security-opt no-new-privileges veetbot-cockpit-builder:$release_id"
builder_canary+=" node /opt/cockpit/builder/worker.mjs build /opt/cockpit/examples/widgets/weather"
grep -Fxq "$builder_canary" "$LOG_FILE"
[[ "$(grep -Fnx "$builder_canary" "$LOG_FILE" | cut -d: -f1)" -lt \
  "$(grep -Fn 'alembic -x verify_project_catalogs=1 upgrade head' "$LOG_FILE" | head -1 | cut -d: -f1)" ]]
grep -Fxq "cockpit builder image veetbot-cockpit-builder:$release_id" "$LOG_FILE"
grep -Fxq "code sandbox image veetbot-code-sandbox:$release_id" "$LOG_FILE"
# The board's runtime leaves the builder image for the artifact root, where the
# API serves it by hash; a content-addressed asset already there is never
# rewritten, and the manifest names this release's runtime.
runtime_dir="$TEST_ROOT/artifacts/cockpit-runtime"
grep -Fxq "docker create veetbot-cockpit-builder:$release_id" "$LOG_FILE"
grep -Fxq "docker rm cockpit-runtime-container" "$LOG_FILE"
grep -Fq "\"release\":\"$release_id\"" "$runtime_dir/manifest.json"
[[ "$(cat "$runtime_dir/$(printf b%.0s {1..64}).js")" == "(()=>{})();" ]]
[[ "$(cat "$runtime_dir/$(printf a%.0s {1..64}).html")" == "<kept>" ]] || {
  printf 'an existing content-addressed runtime asset was rewritten\n' >&2
  exit 1
}
[[ ! -e "$runtime_dir/.manifest.json.next" ]]
grep -Fxq \
  "docker tag veetbot-cockpit-builder:$release_id veetbot-cockpit-builder:production" \
  "$LOG_FILE"
[[ "$(grep -Fnx "docker tag veetbot-cockpit-builder:$release_id veetbot-cockpit-builder:production" \
  "$LOG_FILE" | cut -d: -f1)" -lt \
  "$(grep -Fn 'systemctl restart veetbot-execution' "$LOG_FILE" | head -1 | cut -d: -f1)" ]]
grep -Fxq \
  "docker tag veetbot-code-sandbox:$release_id veetbot-code-sandbox:production" \
  "$LOG_FILE"
[[ "$(grep -Fnx "docker tag veetbot-code-sandbox:$release_id veetbot-code-sandbox:production" \
  "$LOG_FILE" | cut -d: -f1)" -lt \
  "$(grep -Fn 'systemctl restart veetbot-execution' "$LOG_FILE" | head -1 | cut -d: -f1)" ]]
grep -Fq 'docker compose --env-file' "$LOG_FILE"
assert_log_lacks '-f deploy/docker-compose.browser-verification.yml'
grep -Fq -- '--project-name veetbot' "$LOG_FILE"
grep -Fq \
  'systemctl restart veetbot-execution veetbot-maintenance veetbot-worker veetbot-async-worker veetbot-api' \
  "$LOG_FILE"
grep -Fq 'systemctl disable --now veetbot-schedule' "$LOG_FILE"
grep -Fq 'systemctl disable --now veetbot-notify' "$LOG_FILE"
grep -Fq 'curl session-index' "$LOG_FILE"
grep -Fq 'curl session-index http://127.0.0.1:8000/v1/sessions?limit=1' "$LOG_FILE"
auth_scheme='Bearer'
grep -Fxq "Authorization: $auth_scheme synthetic-test-token" \
  "$TEST_ROOT/session-index-headers"
[[ ! -d "$DEPLOY_ROOT/releases/20260809-120001-0000001" ]]
grep -Fq \
  "docker run --rm --pull=never --network none --read-only --user 0:0 --volume $DEPLOY_ROOT/releases:/releases --entrypoint /bin/rm agent-core-sandbox:$release_id -rf -- /releases/$legacy_unprunable_id" \
  "$LOG_FILE"

# Image retention keeps the newest two timestamped tags per repository, the
# tag any running container uses, and every non-timestamp tag; a removal that
# fails is reported without failing the release.
expected_sandbox_tags="$(printf '%s\n' \
  production 20260809-120002-0000002 20260809-120003-0000003 "$release_id")"
[[ "$(cat "$DOCKER_IMAGES/agent-core-sandbox")" == "$expected_sandbox_tags" ]] || {
  printf 'unexpected sandbox tags after retention:\n' >&2
  cat "$DOCKER_IMAGES/agent-core-sandbox" >&2
  exit 1
}
expected_builder_tags="$(printf '%s\n' production 20260809-120003-0000003 "$release_id")"
[[ "$(cat "$DOCKER_IMAGES/veetbot-cockpit-builder")" == "$expected_builder_tags" ]] || {
  printf 'unexpected Cockpit builder tags after retention:\n' >&2
  cat "$DOCKER_IMAGES/veetbot-cockpit-builder" >&2
  exit 1
}
expected_code_tags="$(printf '%s\n' production 20260809-120003-0000003 "$release_id")"
[[ "$(cat "$DOCKER_IMAGES/veetbot-code-sandbox")" == "$expected_code_tags" ]] || {
  printf 'unexpected code sandbox tags after retention:\n' >&2
  cat "$DOCKER_IMAGES/veetbot-code-sandbox" >&2
  exit 1
}
expected_profile_tags="$(printf '%s\n' \
  local 20260809-120001-0000001 20260809-120003-0000003 "$release_id")"
[[ "$(cat "$DOCKER_IMAGES/veetbot-browser-profile-service")" == "$expected_profile_tags" ]] || {
  printf 'unexpected browser-profile tags after retention:\n' >&2
  cat "$DOCKER_IMAGES/veetbot-browser-profile-service" >&2
  exit 1
}
grep -Fq 'docker image rm agent-core-sandbox:20260808-000000-0000000' "$LOG_FILE"
grep -Fq 'docker image rm agent-core-sandbox:20260809-120001-0000001' "$LOG_FILE"
grep -Fq 'docker image rm veetbot-browser-profile-service:20260809-120002-0000002' "$LOG_FILE"
assert_log_lacks 'docker image rm agent-core-sandbox:production'
assert_log_lacks 'docker image rm veetbot-cockpit-builder:production'
assert_log_lacks 'docker image rm veetbot-code-sandbox:production'
assert_log_lacks 'docker image rm veetbot-browser-profile-service:local'
assert_log_lacks 'docker image rm veetbot-browser-profile-service:20260809-120001-0000001'
grep -Fq 'could not remove stale image agent-core-sandbox:20260809-120002-0000002' \
  "$TEST_ROOT/first.out"
grep -Fq 'Released 20260810-152233-abcdef0 successfully.' "$TEST_ROOT/first.out"
grep -Fxq 'docker builder prune --all --force --filter until=48h' "$LOG_FILE"
[[ "$(grep -Fxc 'docker system df' "$LOG_FILE")" == 2 ]]

if run_release "$release_id" >"$TEST_ROOT/active.out" 2>&1; then
  printf 'active release mutation unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fq 'refusing to modify the active release in place' "$TEST_ROOT/active.out"
[[ -d "$DEPLOY_ROOT/releases/$release_id" ]]

# A provider-registry change must fail before promotion, including a run
# pinned between the live preflight and the final check with workers stopped.
for pin_failure in early final; do
  pin_release_id="20260810-152234-0000001"
  make_stage "$pin_release_id"
  rm -f -- "$PROCESS_ROOT/4242/cwd"
  ln -s "$DEPLOY_ROOT/releases/$pin_release_id" "$PROCESS_ROOT/4242/cwd"
  : >"$LOG_FILE"
  if VEETBOT_TEST_PIN_FAILURE="$pin_failure" run_release "$pin_release_id" \
    >"$TEST_ROOT/pin-$pin_failure.out" 2>&1; then
    printf 'release with incompatible active provider pins unexpectedly succeeded\n' >&2
    exit 1
  fi
  grep -Fq 'active run requires an unavailable provider registry' "$TEST_ROOT/pin-$pin_failure.out"
  [[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$DEPLOY_ROOT/releases/$release_id" ]]
  [[ ! -e "$DEPLOY_ROOT/releases/$pin_release_id" ]]
  assert_log_lacks "docker tag agent-core-sandbox:$pin_release_id"
  assert_log_lacks 'sudo install'
  if [[ "$pin_failure" == early ]]; then
    assert_log_lacks 'systemctl stop'
    assert_log_lacks 'upgrade head'
  else
    grep -Fxq 'sudo systemctl stop veetbot-worker veetbot-async-worker' "$LOG_FILE"
    grep -Fxq 'sudo systemctl restart veetbot-worker veetbot-async-worker' "$LOG_FILE"
  fi
done
rm -f -- "$PROCESS_ROOT/4242/cwd"
ln -s "$DEPLOY_ROOT/releases/$release_id" "$PROCESS_ROOT/4242/cwd"

# A bad preserved catalog must leave the outgoing browser profile service running.
catalog_refusal_id="20260810-152235-00000ca"
make_stage "$catalog_refusal_id"
: >"$LOG_FILE"
if VEETBOT_TEST_CATALOG_REFUSAL=preserved run_release "$catalog_refusal_id" \
  >"$TEST_ROOT/catalog-refusal.out" 2>&1; then
  echo "Release accepted an unusable preserved catalog" >&2
  exit 1
fi
grep -Fq 'Unusable preserved catalog' "$TEST_ROOT/catalog-refusal.out"
if grep -E '^docker compose .* up .*browser-profile-service' "$LOG_FILE"; then
  echo "A catalog refusal replaced the outgoing browser service" >&2
  exit 1
fi
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$DEPLOY_ROOT/releases/$release_id" ]]

make_stage "$catalog_refusal_id"
: >"$LOG_FILE"
if VEETBOT_TEST_CATALOG_REFUSAL=late run_release "$catalog_refusal_id" \
  >"$TEST_ROOT/late-catalog.out" 2>&1; then
  echo "Release continued after a failed migration" >&2
  exit 1
fi
if grep -Fq "profile deployment " "$LOG_FILE"; then
  echo "A late catalog refusal interrupted the outgoing browser profile service" >&2
  exit 1
fi
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$DEPLOY_ROOT/releases/$release_id" ]]

assert_other_release_refused() {
  local pending_id="$1" other_id="20260810-152300-0badcab"
  make_stage "$other_id"
  : >"$LOG_FILE"
  if VEETBOT_TEST_PIN_FAILURE=final run_release "$other_id" >"$TEST_ROOT/other-release.out" 2>&1; then
    echo "A new release superseded an unfinished release" >&2
    exit 1
  fi
  grep -Fq "retry unfinished release $pending_id" "$TEST_ROOT/other-release.out" || {
    echo "A different release proceeded before recovering $pending_id" >&2
    exit 1
  }
  assert_log_lacks 'uv sync'
  assert_log_lacks 'systemctl restart'
  rm -rf -- "$DEPLOY_ROOT/releases/$other_id"
}

# A post-commit failure cannot restart workers pinned to the previous schema.
make_stage "$catalog_refusal_id"
: >"$LOG_FILE"
if VEETBOT_TEST_OUTGOING_REVISION_MISMATCH=1 VEETBOT_TEST_PIN_FAILURE=final \
    run_release "$catalog_refusal_id" >"$TEST_ROOT/recover-migration.out" 2>&1; then
  echo "The post-migration failure unexpectedly succeeded" >&2
  exit 1
fi
assert_log_lacks 'sudo systemctl restart veetbot-worker veetbot-async-worker'
assert_log_lacks 'profile deployment '
grep -Fq 'roll forward' "$TEST_ROOT/recover-migration.out"
[[ -d "$DEPLOY_ROOT/releases/$catalog_refusal_id" ]]
grep -Fxq "$release_id" "$DEPLOY_ROOT/releases/$catalog_refusal_id/.migration-attempt"
# Only a failed browser probe can hand control back to this exact candidate.
for surface in docs website; do
  mkdir -p "$DEPLOY_ROOT/shared/$surface/releases/$release_id"
  ln -s "$DEPLOY_ROOT/shared/$surface/releases/$release_id" "$DEPLOY_ROOT/shared/$surface/current"
done
receipt="$DEPLOY_ROOT/shared/rollback-pending"
printf '%s %s\nready %064d\n' "$catalog_refusal_id" "$release_id" 0 >"$receipt"
if VEETBOT_RETRY_CATALOG_CANDIDATE=1 run_release "$catalog_refusal_id"; then exit 1; fi
[[ -f "$receipt" ]]
printf '%s %s\nprobing %s %s %s\n' "$catalog_refusal_id" "$release_id" "$release_id" "$release_id" "$release_id" >"$receipt"
if VEETBOT_RETRY_CATALOG_CANDIDATE=1 VEETBOT_TEST_CATALOG_REFUSAL=preserved run_release "$catalog_refusal_id"; then exit 1; fi
[[ -f "$receipt" ]]
printf '%s %s\nready %064d %s %s %s\n' "$catalog_refusal_id" "$release_id" 0 "$release_id" "$release_id" "$release_id" >"$receipt"
if VEETBOT_RETRY_CATALOG_CANDIDATE=1 VEETBOT_TEST_CATALOG_REFUSAL=preserved run_release "$catalog_refusal_id"; then exit 1; fi
[[ -f "$receipt" ]]
if VEETBOT_RETRY_CATALOG_CANDIDATE=1 VEETBOT_TEST_CANARY_FAILS=1 VEETBOT_TEST_OUTGOING_REVISION_MISMATCH=1 \
    run_release "$catalog_refusal_id" >"$TEST_ROOT/browser-handoff.out" 2>&1; then exit 1; fi
if [[ -f "$receipt" || ! -f "$DEPLOY_ROOT/releases/$catalog_refusal_id/.migration-attempt" ]]; then
  echo "Failed browser preparation could not return ownership to the verified candidate" >&2
  exit 1
fi
assert_other_release_refused "$catalog_refusal_id"
: >"$LOG_FILE"
if VEETBOT_TEST_OUTGOING_REVISION_MISMATCH=1 VEETBOT_TEST_CATALOG_REFUSAL=preserved \
    run_release "$catalog_refusal_id" >"$TEST_ROOT/recovery-retry.out" 2>&1; then
  echo "The early retry refusal unexpectedly succeeded" >&2
  exit 1
fi
[[ -d "$DEPLOY_ROOT/releases/$catalog_refusal_id" ]] || {
  echo "A retry discarded the only staged migration recovery candidate" >&2
  exit 1
}
assert_log_lacks 'sudo systemctl restart veetbot-worker veetbot-async-worker'
rm -rf -- "$DEPLOY_ROOT/releases/$catalog_refusal_id"

# Losing the deploy process bypasses its EXIT trap. The next attempt still
# consults the outgoing revision, including before a failing build canary.
make_stage "$catalog_refusal_id"
if VEETBOT_TEST_KILL_AT_MIGRATION=1 run_release "$catalog_refusal_id" \
    >"$TEST_ROOT/interrupted.out" 2>&1; then
  echo "The interrupted release unexpectedly succeeded" >&2
  exit 1
fi
: >"$LOG_FILE"
if VEETBOT_TEST_OUTGOING_REVISION_MISMATCH=1 VEETBOT_TEST_CANARY_FAILS=1 \
    run_release "$catalog_refusal_id" >"$TEST_ROOT/interrupted-retry.out" 2>&1; then
  echo "The interrupted release unexpectedly passed the canary" >&2
  exit 1
fi
[[ -d "$DEPLOY_ROOT/releases/$catalog_refusal_id" ]]
grep -Fq 'sudo systemctl stop veetbot-worker veetbot-async-worker' "$LOG_FILE"
assert_log_lacks 'sudo systemctl restart veetbot-worker veetbot-async-worker'
rm -rf -- "$DEPLOY_ROOT/releases/$catalog_refusal_id"

# A killed Compose switch leaves the predecessor selected. An early retry
# restores its browser dependency before restarting compatible workers.
make_stage "$catalog_refusal_id"
if VEETBOT_TEST_KILL_AFTER_PROFILE=1 run_release "$catalog_refusal_id" >"$TEST_ROOT/profile-kill.out" 2>&1; then
  echo "The interrupted browser switch unexpectedly succeeded" >&2
  exit 1
fi
[[ ! -e "$DEPLOY_ROOT/releases/$catalog_refusal_id/.browser-mounts" ]]
cp "$PROFILE_AUTH_FILE" "$PROFILE_AUTH_FILE.rotated"
mv "$PROFILE_AUTH_FILE.rotated" "$PROFILE_AUTH_FILE"
: >"$LOG_FILE"
if VEETBOT_TEST_KILL_AFTER_PROFILE=1 run_release "$catalog_refusal_id" >"$TEST_ROOT/profile-rotated.out" 2>&1; then
  echo "The interrupted browser reconciliation unexpectedly succeeded" >&2
  exit 1
fi
grep -Fq -- '--no-build --force-recreate browser-profile-service' "$LOG_FILE"
[[ ! -e "$DEPLOY_ROOT/releases/$catalog_refusal_id/.browser-mounts" ]]
: >"$LOG_FILE"
if VEETBOT_TEST_FAIL_UV=1 run_release "$catalog_refusal_id" >"$TEST_ROOT/profile-retry.out" 2>&1; then
  echo "The early browser recovery failure unexpectedly succeeded" >&2
  exit 1
fi
grep -Fq "profile deployment $DEPLOY_ROOT/releases/$release_id veetbot-browser-profile-service:$release_id" "$LOG_FILE" || {
  echo "The retry lost the outgoing browser profile switch" >&2
  exit 1
}
[[ ! -e "$DEPLOY_ROOT/releases/$catalog_refusal_id" ]]

# Reject an unusable shared artifact while the outgoing release still serves.
asset_defect_id="20260810-152235-00000cb"
make_stage "$asset_defect_id"
shared_host="$(printf a%.0s {1..64}).html"
mv "$runtime_dir/$shared_host" "$TEST_ROOT/original-host"
ln -s "$TEST_ROOT/original-host" "$runtime_dir/$shared_host"
: >"$LOG_FILE"
if run_release "$asset_defect_id" >"$TEST_ROOT/asset-defect.out" 2>&1; then
  echo "Release accepted an invalid shared Cockpit asset" >&2
  exit 1
fi
grep -Fq 'Cockpit runtime asset' "$TEST_ROOT/asset-defect.out"
assert_log_lacks 'upgrade head'
assert_log_lacks 'profile deployment'
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$DEPLOY_ROOT/releases/$release_id" ]]
rm "$runtime_dir/$shared_host"
mv "$TEST_ROOT/original-host" "$runtime_dir/$shared_host"

# A builder image that cannot build offline under gVisor fails the release
# before migrations, worker interruption or promotion.
canary_id="20260810-152235-0000002"
make_stage "$canary_id"
: >"$LOG_FILE"
if VEETBOT_TEST_CANARY_FAILS=1 run_release "$canary_id" >"$TEST_ROOT/canary.out" 2>&1; then
  printf 'release with a failing Cockpit builder canary unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fq 'the Cockpit builder could not build its canary offline under runsc' \
  "$TEST_ROOT/canary.out"
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$DEPLOY_ROOT/releases/$release_id" ]]
[[ ! -e "$DEPLOY_ROOT/releases/$canary_id" ]]
assert_log_lacks 'upgrade head'
assert_log_lacks 'systemctl stop'
assert_log_lacks "docker tag veetbot-cockpit-builder:$canary_id"
assert_log_lacks "docker tag veetbot-code-sandbox:$canary_id"

stale_id="20260809-010101-1234567"
make_stage "$stale_id"
if run_release "$stale_id" >"$TEST_ROOT/stale.out" 2>&1; then
  printf 'stale release unexpectedly succeeded\n' >&2
  exit 1
fi
[[ ! -e "$DEPLOY_ROOT/releases/$stale_id" ]]
grep -Fq 'refusing stale release' "$TEST_ROOT/stale.out"
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$DEPLOY_ROOT/releases/$release_id" ]]

no_auth_env="$TEST_ROOT/no-auth.env"
grep -v '^AUTH_TOKEN=' "$ENV_FILE" >"$no_auth_env"
no_auth_id="20260810-152238-0000000"
make_stage "$no_auth_id"
if VEETBOT_TEST_ENV_FILE="$no_auth_env" run_release "$no_auth_id" \
  >"$TEST_ROOT/no-auth.out" 2>&1; then
  printf 'release without an API probe token unexpectedly succeeded\n' >&2
  exit 1
fi
[[ ! -e "$DEPLOY_ROOT/releases/$no_auth_id" ]]
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$DEPLOY_ROOT/releases/$release_id" ]]
grep -Fq 'AUTH_TOKEN is required for the API contract probe' "$TEST_ROOT/no-auth.out"

# ADR-0128: the device sign-in switch is true, false or unset; anything else
# fails the release before any service changes.
for device_switch in yes 1 TRUE; do
  device_env="$TEST_ROOT/device-switch-$device_switch.env"
  cp "$ENV_FILE" "$device_env"
  printf 'BROWSER_PROFILE_DEVICE_SIGN_IN_ENABLED=%s\n' "$device_switch" >>"$device_env"
  device_id="20260810-152238-000000${#device_switch}"
  make_stage "$device_id"
  : >"$LOG_FILE"
  if VEETBOT_TEST_ENV_FILE="$device_env" run_release "$device_id" \
    >"$TEST_ROOT/device-switch.out" 2>&1; then
    printf 'release with device sign-in switch %s unexpectedly succeeded\n' \
      "$device_switch" >&2
    exit 1
  fi
  [[ ! -e "$DEPLOY_ROOT/releases/$device_id" ]]
  [[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$DEPLOY_ROOT/releases/$release_id" ]]
  grep -Fq 'BROWSER_PROFILE_DEVICE_SIGN_IN_ENABLED must be true or false' \
    "$TEST_ROOT/device-switch.out"
  assert_log_lacks 'systemctl restart'
  assert_log_lacks 'docker compose'
done

# A configured verification catalog must never be silently omitted.
verification_env="$TEST_ROOT/verification.env"
cp "$ENV_FILE" "$verification_env"
printf 'BROWSER_PROFILE_VERIFICATION_FILE=relative-catalog.json\n' >>"$verification_env"
verification_id="20260810-152238-0000010"
make_stage "$verification_id"
: >"$LOG_FILE"
if VEETBOT_TEST_ENV_FILE="$verification_env" run_release "$verification_id" \
  >"$TEST_ROOT/verification.out" 2>&1; then
  printf 'release with invalid verification catalog unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fq 'BROWSER_PROFILE_VERIFICATION_FILE must be an absolute path' \
  "$TEST_ROOT/verification.out"
assert_log_lacks 'docker compose'
assert_log_lacks 'systemctl restart'

verification_file="$TEST_ROOT/browser-profile-verification.json"
printf '{"version":1,"sites":[]}\n' >"$verification_file"
chmod 0600 "$verification_file"
for fault in missing symlink mode owner; do
  verification_path="$verification_file"
  expected='BROWSER_PROFILE_VERIFICATION_FILE must be owned by uid 65532 with mode 0600'
  case "$fault" in
    missing)
      verification_path="$TEST_ROOT/missing.json"
      expected='BROWSER_PROFILE_VERIFICATION_FILE must name an existing non-symlink regular file'
      ;;
    symlink)
      verification_path="$TEST_ROOT/verification-link.json"
      ln -s "$verification_file" "$verification_path"
      expected='BROWSER_PROFILE_VERIFICATION_FILE must name an existing non-symlink regular file'
      ;;
    mode) chmod 0644 "$verification_file" ;;
  esac
  cp "$ENV_FILE" "$verification_env"
  printf 'BROWSER_PROFILE_VERIFICATION_FILE=%s\n' "$verification_path" >>"$verification_env"
  make_stage "$verification_id"
  : >"$LOG_FILE"
  if VEETBOT_TEST_ENV_FILE="$verification_env" \
    VEETBOT_TEST_BAD_VERIFICATION_OWNER="$([[ "$fault" == owner ]] && echo 1 || echo 0)" \
    run_release "$verification_id" >"$TEST_ROOT/verification.out" 2>&1; then
    printf 'release accepted invalid verification catalog: %s\n' "$fault" >&2
    exit 1
  fi
  grep -Fq "$expected" "$TEST_ROOT/verification.out"
  assert_log_lacks 'docker compose'
  assert_log_lacks 'systemctl restart'
  chmod 0600 "$verification_file"
done

unsupported_id="20260810-152239-bcdef00"
make_stage "$unsupported_id"
rm -f -- "$PROCESS_ROOT/4242/cwd"
ln -s "$DEPLOY_ROOT/releases/$unsupported_id" "$PROCESS_ROOT/4242/cwd"
if VEETBOT_TEST_FAIL_SESSION_INDEX=1 run_release "$unsupported_id" \
  >"$TEST_ROOT/unsupported.out" 2>&1; then
  printf 'release without the session index unexpectedly succeeded\n' >&2
  exit 1
fi
[[ -d "$DEPLOY_ROOT/releases/$unsupported_id" ]]
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$DEPLOY_ROOT/releases/$unsupported_id" ]]
grep -Fq 'promoted API does not expose the authoritative session index' \
  "$TEST_ROOT/unsupported.out"
assert_other_release_refused "$unsupported_id"
mkdir -p "$DEPLOY_ROOT/releases/$legacy_unprunable_id"
if ! VEETBOT_TEST_UNPRUNABLE_RELEASE="$legacy_unprunable_id" VEETBOT_TEST_CONTAINER_PRUNE_FAILS=1 \
    run_release "$unsupported_id" >"$TEST_ROOT/prune-refused.out" 2>&1; then
  echo "A failed retention operation blocked a verified activation" >&2
  exit 1
fi
grep -Fq 'retrying with the trusted deployment container' "$TEST_ROOT/prune-refused.out"
grep -Fxq "$legacy_unprunable_id" "$DEPLOY_ROOT/shared/release-prune-pending"
[[ ! -e "$DEPLOY_ROOT/releases/$unsupported_id/.activation-pending" ]]
[[ -d "$DEPLOY_ROOT/releases/$legacy_unprunable_id" ]]
: >"$LOG_FILE"
if run_release "$unsupported_id" >"$TEST_ROOT/retention-rerun.out" 2>&1; then exit 1; fi
grep -Fq 'refusing to modify the active release in place' "$TEST_ROOT/retention-rerun.out"
assert_log_lacks 'systemctl restart'

redirect_id="20260810-152241-bcdef02"
make_stage "$redirect_id"
rm -f -- "$PROCESS_ROOT/4242/cwd"
ln -s "$DEPLOY_ROOT/releases/$redirect_id" "$PROCESS_ROOT/4242/cwd"
: >"$LOG_FILE"
if VEETBOT_TEST_KILL_AFTER_SELECTION=1 run_release "$redirect_id" >"$TEST_ROOT/switch.out" 2>&1; then
  echo "The interrupted switch unexpectedly succeeded" >&2
  exit 1
fi
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$DEPLOY_ROOT/releases/$redirect_id" ]]
assert_log_lacks "docker tag agent-core-sandbox:$redirect_id"
if VEETBOT_TEST_SESSION_STATUS=302 run_release "$redirect_id" \
  >"$TEST_ROOT/redirect.out" 2>&1; then
  printf 'release with a redirecting session index unexpectedly succeeded\n' >&2
  exit 1
fi
[[ -d "$DEPLOY_ROOT/releases/$redirect_id" ]]
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$DEPLOY_ROOT/releases/$redirect_id" ]]
grep -Fq 'promoted API session index returned HTTP 302' "$TEST_ROOT/redirect.out"

: >"$LOG_FILE"
run_release "$redirect_id" >"$TEST_ROOT/redirect-recovered.out" 2>&1
grep -Fq -- '--no-build browser-profile-service' "$LOG_FILE"
assert_log_lacks '--force-recreate'
[[ ! -e "$DEPLOY_ROOT/releases/$legacy_unprunable_id" ]]
[[ ! -e "$DEPLOY_ROOT/shared/release-prune-pending" ]]
failed_id="20260810-152244-bcdef01"
make_stage "$failed_id"
if VEETBOT_TEST_FAIL_UV=1 run_release "$failed_id" >/dev/null 2>&1; then
  printf 'failed staged release unexpectedly succeeded\n' >&2
  exit 1
fi
[[ ! -e "$DEPLOY_ROOT/releases/$failed_id" ]]
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$DEPLOY_ROOT/releases/$redirect_id" ]]

unhealthy_id="20260810-152255-cdef012"
make_stage "$unhealthy_id"
rm -f -- "$PROCESS_ROOT/4242/cwd"
ln -s "$DEPLOY_ROOT/releases/$unhealthy_id" "$PROCESS_ROOT/4242/cwd"
: >"$LOG_FILE"
if VEETBOT_TEST_FAIL_HEALTH=1 run_release "$unhealthy_id" \
  >"$TEST_ROOT/unhealthy.out" 2>&1; then
  printf 'unhealthy promoted release unexpectedly succeeded\n' >&2
  exit 1
fi
[[ -d "$DEPLOY_ROOT/releases/$unhealthy_id" ]]
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$DEPLOY_ROOT/releases/$unhealthy_id" ]]
grep -Fq "manual rollback target: $DEPLOY_ROOT/releases/$redirect_id" \
  "$TEST_ROOT/unhealthy.out"
grep -Fq 'systemctl --no-pager --full status veetbot-execution' "$LOG_FILE"

# Selection preceded the failed readiness check. A same-release retry must
# finish the admitted activation without rebuilding or migrating live files.
cp "$ENV_FILE" "$TEST_ROOT/admitted-records.env"
runtime_js="$(basename "$runtime_dir/"*.js)"
for fault in records_flag selected_schema artifact_root missing_credential missing_asset; do
  : >"$LOG_FILE"
  refusal=""
  case "$fault" in
    records_flag)
      sed 's/^AGENT_RECORDS_ENABLED=1$/AGENT_RECORDS_ENABLED=0/' "$TEST_ROOT/admitted-records.env" >"$ENV_FILE"
      expected="activation settings changed"
      ;;
    selected_schema) refusal=preserved; expected="could not verify the selected database schema" ;;
    artifact_root) echo "AGENT_ARTIFACT_ROOT=$TEST_ROOT/other-root" >>"$ENV_FILE"; expected="activation settings changed" ;;
    missing_credential) mv "$PROFILE_AUTH_FILE" "$PROFILE_AUTH_FILE.saved"; expected="must name an existing regular file" ;;
    missing_asset) mv "$runtime_dir/$runtime_js" "$TEST_ROOT/asset.saved"; expected="Cockpit runtime asset" ;;
  esac
  if VEETBOT_TEST_CATALOG_REFUSAL="$refusal" \
      run_release "$unhealthy_id" >"$TEST_ROOT/$fault.out" 2>&1; then
    echo "A selected release resumed with an invalid database admission: $fault" >&2
    exit 1
  fi
  grep -Fq "$expected" "$TEST_ROOT/$fault.out"
  if [[ "$fault" == selected_schema ]]; then
    grep -Fxq 'alembic -x verify_project_catalogs=1 current --check-heads' "$LOG_FILE"
  fi
  if [[ "$fault" == missing_credential ]]; then mv "$PROFILE_AUTH_FILE.saved" "$PROFILE_AUTH_FILE"; fi
  if [[ "$fault" == missing_asset ]]; then mv "$TEST_ROOT/asset.saved" "$runtime_dir/$runtime_js"; fi
  [[ -f "$DEPLOY_ROOT/releases/$unhealthy_id/.activation-pending" ]]
  grep -Fq 'sudo systemctl stop veetbot-worker veetbot-async-worker' "$LOG_FILE"
  assert_log_lacks 'sudo systemctl restart'
  assert_log_lacks 'docker tag'
  cp "$TEST_ROOT/admitted-records.env" "$ENV_FILE"
done
: >"$LOG_FILE"
# Rotate a bind-mounted file through an atomic replacement at the same path.
cp "$PROFILE_AUTH_FILE" "$PROFILE_AUTH_FILE.new"
mv "$PROFILE_AUTH_FILE.new" "$PROFILE_AUTH_FILE"
if ! run_release "$unhealthy_id" >"$TEST_ROOT/resume-activation.out" 2>&1; then
  echo "Could not finish activation of the selected release" >&2
  exit 1
fi
grep -Fq -- '--no-build --force-recreate browser-profile-service' "$LOG_FILE"
grep -Fq "docker tag agent-core-sandbox:$unhealthy_id agent-core-sandbox:production" "$LOG_FILE"
grep -Fq 'sudo systemctl restart' "$LOG_FILE"
assert_log_lacks 'uv sync'
assert_log_lacks 'upgrade head'

equal_timestamp_id="20260810-152255-0000000"
make_stage "$equal_timestamp_id"
rm -f -- "$PROCESS_ROOT/4242/cwd"
ln -s "$DEPLOY_ROOT/releases/$equal_timestamp_id" "$PROCESS_ROOT/4242/cwd"
printf '%s\n' production "$unhealthy_id" >"$DOCKER_IMAGES/agent-core-sandbox"
printf '%s\n' "$unhealthy_id" >"$DOCKER_IMAGES/veetbot-browser-profile-service"
printf '%s\n' production "$unhealthy_id" >"$DOCKER_IMAGES/veetbot-cockpit-builder"
printf '%s\n' production "$unhealthy_id" >"$DOCKER_IMAGES/veetbot-code-sandbox"
: >"$LOG_FILE"
# A release may switch device sign-in off (ADR-0128); compose reads the value.
device_off_env="$TEST_ROOT/device-off.env"
cp "$ENV_FILE" "$device_off_env"
printf '%s\n' 'BROWSER_PROFILE_DEVICE_SIGN_IN_ENABLED=false' >>"$device_off_env"
printf 'BROWSER_PROFILE_VERIFICATION_FILE=%s\n' "$verification_file" >>"$device_off_env"
VEETBOT_TEST_ENV_FILE="$device_off_env" run_release "$equal_timestamp_id"
grep -Fq -- '-f deploy/docker-compose.browser-verification.yml up' "$LOG_FILE"
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == \
  "$DEPLOY_ROOT/releases/$equal_timestamp_id" ]]
# The store already satisfied the retention rule, so the step removes nothing.
assert_log_lacks 'docker image rm'
grep -Fxq 'docker builder prune --all --force --filter until=48h' "$LOG_FILE"
[[ "$(cat "$DOCKER_IMAGES/agent-core-sandbox")" == \
  "$(printf '%s\n' production "$unhealthy_id" "$equal_timestamp_id")" ]]

schedule_env="$TEST_ROOT/schedule.env"
schedule_worker_env="$TEST_ROOT/veetbot-schedule.env"
cp "$ENV_FILE" "$schedule_env"
printf '%s\n' \
  "DATABASE_URL=$test_database_url" \
  'DEPLOYMENT_MODE=production' \
  'AUTH_MODE=token' \
  'AUTH_TENANT_ID=test' \
  'AUTH_PRINCIPAL_ID=test' \
  'AUTH_SCOPES=session.read,schedule.read,schedule.write,schedule.cancel' \
  'AGENT_SCHEDULE_API_ENABLED=1' \
  'AGENT_SCHEDULE_WORKER_ENABLED=1' \
  'AGENT_NOTIFICATION_API_ENABLED=0' \
  'AGENT_NOTIFICATION_DISPATCH_ENABLED=0' >"$schedule_worker_env"
printf '%s\n' \
  'AGENT_SCHEDULE_API_ENABLED=1' \
  'AGENT_SCHEDULE_WORKER_ENABLED=1' >>"$schedule_env"
schedule_permission_id="20260810-152256-0000000"
make_stage "$schedule_permission_id"
if VEETBOT_TEST_FAIL_SCHEDULE_PERMISSION=1 \
  VEETBOT_TEST_ENV_FILE="$schedule_env" \
  VEETBOT_TEST_SCHEDULE_ENV_FILE="$schedule_worker_env" \
  run_release "$schedule_permission_id" \
  >"$TEST_ROOT/schedule-permission.out" 2>&1; then
  printf 'release with an under-privileged schedule role unexpectedly succeeded\n' >&2
  exit 1
fi
[[ ! -e "$DEPLOY_ROOT/releases/$schedule_permission_id" ]]
grep -Fq \
  'schedule database role does not satisfy the materialization contract' \
  "$TEST_ROOT/schedule-permission.out"
schedule_id="20260810-152256-0000001"
make_stage "$schedule_id"
rm -f -- "$PROCESS_ROOT/4242/cwd"
ln -s "$DEPLOY_ROOT/releases/$schedule_id" "$PROCESS_ROOT/4242/cwd"
VEETBOT_TEST_ENV_FILE="$schedule_env" \
  VEETBOT_TEST_SCHEDULE_ENV_FILE="$schedule_worker_env" \
  run_release "$schedule_id"
grep -Fxq "EnvironmentFile=$schedule_worker_env" \
  "$SYSTEMD_DIR/veetbot-schedule.service"
grep -Fq \
  'systemctl restart veetbot-schedule veetbot-execution veetbot-maintenance veetbot-worker veetbot-async-worker veetbot-api' \
  "$LOG_FILE"
grep -Fq 'python -m scripts.check_schedule_database_permissions' "$LOG_FILE"

schedule_notification_mismatch_env="$TEST_ROOT/schedule-notification-mismatch.env"
schedule_notification_mismatch_worker_env="$TEST_ROOT/schedule-notification-mismatch-worker.env"
schedule_notification_mismatch_notify_env="$TEST_ROOT/schedule-notification-mismatch-notify.env"
cp "$schedule_env" "$schedule_notification_mismatch_env"
cp "$schedule_worker_env" "$schedule_notification_mismatch_worker_env"
: >"$schedule_notification_mismatch_notify_env"
printf '%s\n' \
  'AGENT_NOTIFICATION_API_ENABLED=1' \
  'AGENT_NOTIFICATION_DISPATCH_ENABLED=1' >>"$schedule_notification_mismatch_env"
schedule_notification_mismatch_id="20260810-152257-0000002"
make_stage "$schedule_notification_mismatch_id"
if VEETBOT_TEST_ENV_FILE="$schedule_notification_mismatch_env" \
  VEETBOT_TEST_SCHEDULE_ENV_FILE="$schedule_notification_mismatch_worker_env" \
  VEETBOT_TEST_NOTIFY_ENV_FILE="$schedule_notification_mismatch_notify_env" \
  run_release "$schedule_notification_mismatch_id" \
  >"$TEST_ROOT/schedule-notification-mismatch.out" 2>&1; then
  printf 'release with mismatched schedule notification flags unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fq \
  'schedule worker notification flags must match the application notification flags' \
  "$TEST_ROOT/schedule-notification-mismatch.out"

# The scheduler vouches for a feed schedule's Cockpit scopes only where it
# mirrors the application's Cockpit flag (docs/plan/scheduling.md).
schedule_cockpit_mismatch_env="$TEST_ROOT/schedule-cockpit-mismatch.env"
cp "$schedule_env" "$schedule_cockpit_mismatch_env"
printf '%s\n' 'AGENT_COCKPIT_ENABLED=1' >>"$schedule_cockpit_mismatch_env"
schedule_cockpit_mismatch_id="20260810-152257-0000004"
make_stage "$schedule_cockpit_mismatch_id"
if VEETBOT_TEST_ENV_FILE="$schedule_cockpit_mismatch_env" \
  VEETBOT_TEST_SCHEDULE_ENV_FILE="$schedule_worker_env" \
  run_release "$schedule_cockpit_mismatch_id" \
  >"$TEST_ROOT/schedule-cockpit-mismatch.out" 2>&1; then
  printf 'release with a mismatched schedule Cockpit flag unexpectedly succeeded\n' >&2
  exit 1
fi
[[ ! -e "$DEPLOY_ROOT/releases/$schedule_cockpit_mismatch_id" ]]
grep -Fq \
  'schedule worker AGENT_COCKPIT_ENABLED must match the application environment' \
  "$TEST_ROOT/schedule-cockpit-mismatch.out"

# Likewise a schedule that names Scale VP keeps its scope only under this flag.
schedule_svp_mismatch_env="$TEST_ROOT/schedule-svp-mismatch.env"
cp "$schedule_env" "$schedule_svp_mismatch_env"
printf '%s\n' 'AGENT_SVP_ENABLED=1' >>"$schedule_svp_mismatch_env"
schedule_svp_mismatch_id="20260810-152258-0000004"
make_stage "$schedule_svp_mismatch_id"
if VEETBOT_TEST_ENV_FILE="$schedule_svp_mismatch_env" \
  VEETBOT_TEST_SCHEDULE_ENV_FILE="$schedule_worker_env" \
  run_release "$schedule_svp_mismatch_id" \
  >"$TEST_ROOT/schedule-svp-mismatch.out" 2>&1; then
  printf 'release with a mismatched schedule Scale VP flag unexpectedly succeeded\n' >&2
  exit 1
fi
[[ ! -e "$DEPLOY_ROOT/releases/$schedule_svp_mismatch_id" ]]
grep -Fq \
  'schedule worker AGENT_SVP_ENABLED must match the application environment' \
  "$TEST_ROOT/schedule-svp-mismatch.out"

# Likewise a schedule that names Calendar keeps its scope only under this flag.
schedule_calendar_mismatch_env="$TEST_ROOT/schedule-calendar-mismatch.env"
cp "$schedule_env" "$schedule_calendar_mismatch_env"
printf '%s\n' 'AGENT_CALENDAR_ENABLED=1' >>"$schedule_calendar_mismatch_env"
schedule_calendar_mismatch_id="20260810-152259-0000004"
make_stage "$schedule_calendar_mismatch_id"
if VEETBOT_TEST_ENV_FILE="$schedule_calendar_mismatch_env" \
  VEETBOT_TEST_SCHEDULE_ENV_FILE="$schedule_worker_env" \
  run_release "$schedule_calendar_mismatch_id" \
  >"$TEST_ROOT/schedule-calendar-mismatch.out" 2>&1; then
  printf 'release with a mismatched schedule Calendar flag unexpectedly succeeded\n' >&2
  exit 1
fi
[[ ! -e "$DEPLOY_ROOT/releases/$schedule_calendar_mismatch_id" ]]
grep -Fq \
  'schedule worker AGENT_CALENDAR_ENABLED must match the application environment' \
  "$TEST_ROOT/schedule-calendar-mismatch.out"

surface_env="$TEST_ROOT/surface-enabled.env"
surface_worker_env="$TEST_ROOT/veetbot-surface-enabled.env"
cp "$ENV_FILE" "$surface_env"
printf '%s\n' \
  'AGENT_SURFACE_API_ENABLED=1' \
  'AGENT_SURFACE_WORKER_ENABLED=1' \
  'AGENT_SURFACE_WHATSAPP_ENABLED=1' >>"$surface_env"
surface_database_url='postgresql+asyncpg://veetbot_surface:'
surface_database_url+='test@127.0.0.1:5432/agent'
printf '%s\n' \
  "DATABASE_URL=$surface_database_url" \
  'DEPLOYMENT_MODE=production' \
  'AUTH_MODE=token' \
  'AUTH_TENANT_ID=test' \
  'AUTH_PRINCIPAL_ID=surface' \
  'AUTH_ROLES=surface' \
  'AUTH_SCOPES=run.read,run.write,run.cancel,surface.read,surface.write,approval.read,approval.resolve' \
  'AGENT_SURFACE_API_ENABLED=1' \
  'AGENT_SURFACE_WORKER_ENABLED=1' \
  'AGENT_SURFACE_WHATSAPP_ENABLED=1' \
  "AGENT_SURFACE_TELEGRAM_TOKEN_FILE=$SURFACE_TELEGRAM_FILE" \
  "AGENT_SURFACE_WHATSAPP_TOKEN_FILE=$SURFACE_WA_ACCESS_FILE" \
  "AGENT_SURFACE_WHATSAPP_APP_SECRET_FILE=$SURFACE_WA_APP_FILE" \
  "AGENT_SURFACE_WHATSAPP_VERIFY_TOKEN_FILE=$SURFACE_WA_HOOK_FILE" \
  'AGENT_SURFACE_WHATSAPP_PHONE_NUMBER_ID=1234567890' \
  'AGENT_SURFACE_WHATSAPP_GRAPH_API_VERSION=v23.0' >"$surface_worker_env"
surface_permission_id="20260810-152257-000000f"
make_stage "$surface_permission_id"
if VEETBOT_TEST_FAIL_SURFACE_PERMISSION=1 \
  VEETBOT_TEST_ENV_FILE="$surface_env" \
  VEETBOT_TEST_SURFACE_ENV_FILE="$surface_worker_env" \
  run_release "$surface_permission_id" \
  >"$TEST_ROOT/surface-permission.out" 2>&1; then
  printf 'release with an over- or under-privileged surface role unexpectedly succeeded\n' >&2
  exit 1
fi
[[ ! -e "$DEPLOY_ROOT/releases/$surface_permission_id" ]]
grep -Fq \
  'surface database role does not satisfy its least-privilege allowlist' \
  "$TEST_ROOT/surface-permission.out"
surface_id="20260810-152257-0000003"
make_stage "$surface_id"
rm -f -- "$PROCESS_ROOT/4242/cwd"
ln -s "$DEPLOY_ROOT/releases/$surface_id" "$PROCESS_ROOT/4242/cwd"
VEETBOT_TEST_ENV_FILE="$surface_env" \
  VEETBOT_TEST_SURFACE_ENV_FILE="$surface_worker_env" \
  run_release "$surface_id"
grep -Fxq "EnvironmentFile=$surface_worker_env" \
  "$SYSTEMD_DIR/veetbot-surface.service"
grep -Fq \
  'systemctl restart veetbot-surface veetbot-execution veetbot-maintenance veetbot-worker veetbot-async-worker veetbot-api' \
  "$LOG_FILE"
grep -Fxq 'AGENT_SURFACE_WHATSAPP_ENABLED=1' \
  "$DEPLOY_ROOT/releases/$surface_id/.release.env"
grep -Fq 'python -m scripts.check_surface_database_permissions' "$LOG_FILE"
grep -Fxq 'surface permission check as veetbot_surface' "$LOG_FILE"

notify_env="$TEST_ROOT/notify.env"
notify_worker_env="$TEST_ROOT/veetbot-notify.env"
cp "$ENV_FILE" "$notify_env"
printf '%s\n' \
  "DATABASE_URL=$test_database_url" \
  'DEPLOYMENT_MODE=production' \
  'AUTH_MODE=token' \
  'AUTH_TENANT_ID=test' \
  'AUTH_PRINCIPAL_ID=notify' \
  'AUTH_ROLES=notify' \
  'AUTH_SCOPES=notification.read' \
  'AGENT_NOTIFICATION_API_ENABLED=1' \
  'AGENT_NOTIFICATION_DISPATCH_ENABLED=1' \
  'PUSH_PROVIDER=apns' \
  'APNS_KEY_FILE=/etc/veetbot/secrets/AuthKey_TEST.p8' \
  'APNS_KEY_ID=KEYID' \
  'APNS_TEAM_ID=TEAMID' \
  'APNS_TOPIC=com.veetbot.app' >"$notify_worker_env"
printf '%s\n' \
  'AGENT_NOTIFICATION_API_ENABLED=1' \
  'AGENT_NOTIFICATION_DISPATCH_ENABLED=1' >>"$notify_env"
notify_id="20260810-152258-0000002"
make_stage "$notify_id"
rm -f -- "$PROCESS_ROOT/4242/cwd"
ln -s "$DEPLOY_ROOT/releases/$notify_id" "$PROCESS_ROOT/4242/cwd"
VEETBOT_TEST_ENV_FILE="$notify_env" \
  VEETBOT_TEST_NOTIFY_ENV_FILE="$notify_worker_env" \
  run_release "$notify_id"
grep -Fxq "EnvironmentFile=$notify_worker_env" \
  "$SYSTEMD_DIR/veetbot-notify.service"
grep -Fq \
  'systemctl restart veetbot-notify veetbot-execution veetbot-maintenance veetbot-worker veetbot-async-worker veetbot-api' \
  "$LOG_FILE"

case_mismatch_id="20260810-152259-abcdef0"
make_stage "$case_mismatch_id"
rm -f -- "$PROCESS_ROOT/4242/cwd"
ln -s "$DEPLOY_ROOT/releases/$case_mismatch_id" "$PROCESS_ROOT/4242/cwd"
if VEETBOT_TEST_READY_RELEASE=20260810-152259-ABCDEF0 run_release "$case_mismatch_id" \
  >"$TEST_ROOT/case-mismatch.out" 2>&1; then
  printf 'release with a case-mismatched readiness identity unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fq "local readiness probe did not report $case_mismatch_id" \
  "$TEST_ROOT/case-mismatch.out"

run_release "$case_mismatch_id" >"$TEST_ROOT/case-recovered.out" 2>&1
call_env="$TEST_ROOT/call-enabled.env"
cp "$ENV_FILE" "$call_env"
printf '%s\n' 'AGENT_CALL_ENABLED=1' 'AGENT_CALL_INGRESS_ENABLED=1' 'AGENT_CALL_NOTIFICATIONS_ENABLED=0' \
  "BLAND_CONFIGURATION_FILE=$TEST_ROOT/calls.json" >>"$call_env"
touch "$TEST_ROOT/calls.json" "$TEST_ROOT/bland-key" "$TEST_ROOT/bland-signing"
chmod 0600 "$TEST_ROOT/bland-key" "$TEST_ROOT/bland-signing"
for role in worker ingress; do
  printf '%s\n' 'AGENT_CALL_ENABLED=1' 'AGENT_CALL_INGRESS_ENABLED=1' \
    'AGENT_CALL_NOTIFICATIONS_ENABLED=0' "BLAND_CONFIGURATION_FILE=$TEST_ROOT/calls.json" \
    "AUTH_TENANT_ID=$(sed -n 's/^AUTH_TENANT_ID=//p' "$ENV_FILE")" \
    "AUTH_PRINCIPAL_ID=$(sed -n 's/^AUTH_PRINCIPAL_ID=//p' "$ENV_FILE")" \
    >"$TEST_ROOT/call-$role.env"
done
printf 'BLAND_API_KEY_FILE=%s\n' "$TEST_ROOT/bland-key" >>"$TEST_ROOT/call-worker.env"
printf 'BLAND_WEBHOOK_SECRET_FILE=%s\n' "$TEST_ROOT/bland-signing" >>"$TEST_ROOT/call-ingress.env"
# Refuse exposed credentials before starting services or promoting a release.
invalid_index=0
for private_file in "$TEST_ROOT/bland-key" "$TEST_ROOT/bland-signing"; do
  for fault in mode owner acl; do
    invalid_index=$((invalid_index + 1))
    invalid_call_id="20260810-152300-000003$invalid_index"
    make_stage "$invalid_call_id"
    rm -f -- "$PROCESS_ROOT/4242/cwd"
    ln -s "$DEPLOY_ROOT/releases/$invalid_call_id" "$PROCESS_ROOT/4242/cwd"
    export VEETBOT_TEST_BAD_CALL_OWNER="" VEETBOT_TEST_BAD_CALL_ACL=""
    case "$fault" in
      mode) chmod 0644 "$private_file" ;;
      owner) export VEETBOT_TEST_BAD_CALL_OWNER="$private_file" ;;
      acl) export VEETBOT_TEST_BAD_CALL_ACL="$private_file" ;;
    esac
    : >"$LOG_FILE"
    if VEETBOT_TEST_ENV_FILE="$call_env" run_release "$invalid_call_id" >"$TEST_ROOT/call-invalid.out" 2>&1; then
      printf 'calling release accepted invalid credential %s\n' "$fault" >&2
      exit 1
    fi
    grep -Fq 'calling role private credential file is missing or invalid' "$TEST_ROOT/call-invalid.out"
    assert_log_lacks 'systemctl restart'
    chmod 0600 "$private_file"
    unset VEETBOT_TEST_BAD_CALL_OWNER VEETBOT_TEST_BAD_CALL_ACL
  done
done

# The ingress user is deliberately outside the application group, so a release
# that starts it must grant that one user read access to the staged tree before
# promotion. A calling unit has no readiness probe, so the release must not
# report success while one is down or crash-looping.
stage_calling_release() {
  make_stage "$1"
  rm -f -- "$PROCESS_ROOT/4242/cwd"
  ln -s "$DEPLOY_ROOT/releases/$1" "$PROCESS_ROOT/4242/cwd"
  : >"$LOG_FILE"
}
log_line_number() {
  { grep -nFx -- "$1" "$LOG_FILE" || true; } | head -n 1 | cut -d: -f1
}

grant_id="20260810-152300-00000a1"
stage_calling_release "$grant_id"
VEETBOT_TEST_ENV_FILE="$call_env" VEETBOT_TEST_CALL_SETTLE_SECS=30 \
  run_release "$grant_id" >/dev/null
grant_line="$(log_line_number "setfacl -R -P -m u:veetbot-call-ingress:rX $DEPLOY_ROOT/releases/$grant_id")"
promotion_line="$(log_line_number "docker tag agent-core-sandbox:$grant_id agent-core-sandbox:production")"
if [[ -z "$grant_line" || -z "$promotion_line" ]] || (( grant_line > promotion_line )); then
  printf 'calling release did not grant the ingress user its staged release before promotion\n' >&2
  exit 1
fi
# Grant access after the candidate's final staged deployment checks.
deployment_check_line="$(log_line_number 'alembic -x verify_project_catalogs=1 upgrade head')"
if [[ -z "$deployment_check_line" ]] || (( grant_line < deployment_check_line )); then
  printf 'calling release granted the ingress user before its last staged-tree writes\n' >&2
  exit 1
fi
settle_entry="$(grep -n '^sleep ' "$LOG_FILE" | head -n 1 || true)"
settle_seconds="${settle_entry#*:sleep }"
probe_line="$(log_line_number 'sudo systemctl is-active --quiet veetbot-call')"
if [[ -z "$settle_entry" || -z "$probe_line" ]] \
  || (( ${settle_entry%%:*} > probe_line || settle_seconds < 1 || settle_seconds > 30 )); then
  printf 'calling release did not let its units settle before checking them\n' >&2
  exit 1
fi
for unit in veetbot-call veetbot-call-ingress; do
  for probe in "is-active --quiet $unit" \
    "show --property NRestarts --value $unit" \
    "show --property MainPID --value $unit"; do
    if ! grep -Fxq "sudo systemctl $probe" "$LOG_FILE"; then
      printf 'calling release did not run: sudo systemctl %s\n' "$probe" >&2
      exit 1
    fi
  done
done

worker_only_id="20260810-152300-00000a2"
stage_calling_release "$worker_only_id"
sed 's/^AGENT_CALL_INGRESS_ENABLED=1$/AGENT_CALL_INGRESS_ENABLED=0/' "$call_env" \
  >"$TEST_ROOT/call-worker-only.env"
sed 's/^AGENT_CALL_INGRESS_ENABLED=1$/AGENT_CALL_INGRESS_ENABLED=0/' "$TEST_ROOT/call-worker.env" \
  >"$TEST_ROOT/call-worker-only-role.env"
VEETBOT_TEST_ENV_FILE="$TEST_ROOT/call-worker-only.env" \
  VEETBOT_TEST_CALL_ENV_FILE="$TEST_ROOT/call-worker-only-role.env" \
  VEETBOT_TEST_REFUSE_RECALL=1 run_release "$worker_only_id" >"$TEST_ROOT/recall-refused.out" 2>&1
grep -Fq "Recall handoff refused for $worker_only_id" "$TEST_ROOT/recall-refused.out"
test ! -e "$DEPLOY_ROOT/releases/$worker_only_id/.venv/recall-handoff-attempt"
assert_log_lacks 'setfacl'
assert_log_lacks 'systemctl restart veetbot-call-ingress'
grep -Fxq 'sudo systemctl is-active --quiet veetbot-call' "$LOG_FILE"

unit_fault_index=0
for unit_fault in inactive:veetbot-call-ingress restarted:veetbot-call; do
  unit_fault_index=$((unit_fault_index + 1))
  unit_fault_id="20260810-152300-00000b$unit_fault_index"
  faulty_unit="${unit_fault#*:}"
  stage_calling_release "$unit_fault_id"
  export VEETBOT_TEST_INACTIVE_UNIT="" VEETBOT_TEST_RESTARTED_UNIT=""
  case "${unit_fault%%:*}" in
    inactive)
      export VEETBOT_TEST_INACTIVE_UNIT="$faulty_unit"
      expected_failure="release failed: $faulty_unit is not active"
      ;;
    restarted)
      export VEETBOT_TEST_RESTARTED_UNIT="$faulty_unit"
      expected_failure="release failed: $faulty_unit restarted after promotion"
      ;;
  esac
  if VEETBOT_TEST_ENV_FILE="$call_env" run_release "$unit_fault_id" \
    >"$TEST_ROOT/call-unit.out" 2>&1; then
    printf 'calling release reported success although %s was %s\n' \
      "$faulty_unit" "${unit_fault%%:*}" >&2
    exit 1
  fi
  grep -Fq "$expected_failure" "$TEST_ROOT/call-unit.out"
  grep -Fxq "systemctl --no-pager --full status $faulty_unit" "$LOG_FILE"
  unset VEETBOT_TEST_INACTIVE_UNIT VEETBOT_TEST_RESTARTED_UNIT
  if [[ "$unit_fault_index" == 1 ]]; then
    VEETBOT_TEST_ENV_FILE="$call_env" run_release "$unit_fault_id" >"$TEST_ROOT/inactive-recovered.out" 2>&1
  fi
done

# A failed calling release remains selected. The units reread these role
# environments on restart, so changed credentials must pass admission again.
cp "$TEST_ROOT/call-worker.env" "$TEST_ROOT/admitted-call-worker.env"
for drift in bearer credential redirected_role; do
  retry_call_env="$TEST_ROOT/call-worker.env"
  case "$drift" in
    bearer)
      printf 'AUTH_TOKEN=fixture-owner-token\n' >>"$TEST_ROOT/call-worker.env"
      expected="calling roles must not contain an owner bearer"
      ;;
    credential)
      chmod 0644 "$TEST_ROOT/bland-signing"
      expected="calling role private credential file is missing or invalid"
      ;;
    redirected_role)
      retry_call_env="$TEST_ROOT/admitted-call-worker.env"
      expected="the selected release's activation settings changed"
      ;;
  esac
  : >"$LOG_FILE"
  if VEETBOT_TEST_ENV_FILE="$call_env" VEETBOT_TEST_CALL_ENV_FILE="$retry_call_env" run_release "$unit_fault_id" \
      >"$TEST_ROOT/resume-calling-$drift.out" 2>&1; then
    echo "A selected release restarted calling with invalid credentials: $drift" >&2
    exit 1
  fi
  grep -Fq "$expected" "$TEST_ROOT/resume-calling-$drift.out"
  [[ -f "$DEPLOY_ROOT/releases/$unit_fault_id/.activation-pending" ]]
  assert_log_lacks 'systemctl restart'
  cp "$TEST_ROOT/admitted-call-worker.env" "$TEST_ROOT/call-worker.env"
  chmod 0600 "$TEST_ROOT/bland-signing"
done
VEETBOT_TEST_ENV_FILE="$call_env" run_release "$unit_fault_id" >"$TEST_ROOT/resume-calling.out" 2>&1
grep -Fqx 'sudo systemctl restart veetbot-call-ingress' "$LOG_FILE"

call_id="20260810-152300-0000027"
make_stage "$call_id"
for unit in call call-ingress; do
  printf 'EnvironmentFile=/etc/veetbot/veetbot-%s.env\n' "$unit" >>"$DEPLOY_ROOT/releases/$call_id/deploy/systemd/veetbot-$unit.service"
done
rm -f -- "$PROCESS_ROOT/4242/cwd"
ln -s "$DEPLOY_ROOT/releases/$call_id" "$PROCESS_ROOT/4242/cwd"
VEETBOT_TEST_ENV_FILE="$call_env" run_release "$call_id"
grep -Fxq "EnvironmentFile=$TEST_ROOT/call-worker.env" "$SYSTEMD_DIR/veetbot-call.service"
grep -Fxq "EnvironmentFile=$TEST_ROOT/call-ingress.env" "$SYSTEMD_DIR/veetbot-call-ingress.service"
grep -Fxq 'AGENT_CALL_INGRESS_ENABLED=1' "$DEPLOY_ROOT/releases/$call_id/.release.env"

# The calling preflight runs as the unprivileged deploy identity, without sudo.
# Replay the permission commands docs/bland-setup.md prescribes against a
# private copy of /etc, then release as each documented deploy identity: the
# target veetbot-deploy account, a veetbot group member, and the veetbot
# account CircleCI uses on the current host. The suite runs unprivileged and
# owns every fixture, so the kernel consults only owner permission bits. Each
# path therefore receives, in the owner class, exactly the bits its prescribed
# owner, group and mode grant that identity, and the stat stub reports the
# prescribed owner and mode.
HOST_ROOT="$TEST_ROOT/host"
BLAND_GUIDE="$SCRIPT_DIR/../../docs/bland-setup.md"
prescribed_permissions="$TEST_ROOT/prescribed-permissions"
guide_permissions="$TEST_ROOT/guide-permissions"
effective_permissions="$TEST_ROOT/effective-permissions"
DEPLOY_IDENTITY="veetbot-deploy"
DEPLOY_IDENTITY_GROUPS="veetbot-deploy veetbot docker"
HOST_IDENTITY="veetbot"
HOST_IDENTITY_GROUPS="veetbot docker"

guide_failure() {
  printf 'docs/bland-setup.md calling permissions: %s\n' "$*" >&2
  exit 1
}

prescribe() {
  local owner="$1" group="$2" mode="$3" path="$4"
  [[ "$path" == /etc || "$path" == /etc/* ]] || guide_failure "path outside /etc: $path"
  [[ -e "$HOST_ROOT$path" ]] || guide_failure "no fixture for $path"
  [[ "$mode" =~ ^0[0-7]{3}$ ]] || guide_failure "mode must be four octal digits: $mode"
  printf '%s %s %s %s\n' "$owner" "$group" "$mode" "$HOST_ROOT$path" >>"$prescribed_permissions"
}

# Print "owner group mode" for the latest prescription of a path.
prescription_of() {
  awk -v path="$HOST_ROOT$1" '$4 == path { entry = $1 " " $2 " " $3 } END { print entry }' \
    "$prescribed_permissions"
}

replay_guide_command() {
  local command="$1" owner="root" group="root" mode="" target current
  local -a words
  read -r -a words <<<"$command"
  [[ "${words[0]:-}" == sudo ]] || guide_failure "unsupported command: $command"
  case "${words[1]:-}" in
    install)
      [[ "${words[2]:-}" == -d ]] || guide_failure "unsupported command: $command"
      set -- "${words[@]:3}"
      while (($# > 1)); do
        case "$1" in
          -m) mode="$2" ;;
          -o) owner="$2" ;;
          -g) group="$2" ;;
          *) guide_failure "unsupported command: $command" ;;
        esac
        shift 2
      done
      (($# == 1)) || guide_failure "unsupported command: $command"
      prescribe "$owner" "$group" "$mode" "$1"
      ;;
    chown)
      [[ "${words[2]:-}" == *:* ]] || guide_failure "chown must name owner:group: $command"
      for target in "${words[@]:3}"; do
        read -r _ _ mode <<<"$(prescription_of "$target")"
        prescribe "${words[2]%%:*}" "${words[2]#*:}" "$mode" "$target"
      done
      ;;
    chmod)
      for target in "${words[@]:3}"; do
        read -r owner group _ <<<"$(prescription_of "$target")"
        prescribe "$owner" "$group" "${words[2]}" "$target"
      done
      ;;
    setfacl)
      # Removing extended entries leaves the base ACL the stub reports.
      [[ "${words[2]:-}" == -b ]] || guide_failure "unsupported command: $command"
      for target in "${words[@]:3}"; do
        current="$(prescription_of "$target")"
        [[ -n "$current" ]] || guide_failure "no fixture for $target"
      done
      ;;
    *) guide_failure "unsupported command: $command" ;;
  esac
}

# Grant each path, in the owner class, the bits its latest prescription gives
# the identity. Descendants sort first, so closing a directory never blocks a
# later change beneath it.
apply_permissions_as() {
  local identity="$1" groups=" $2 " owner group mode path bits
  chmod -R u+rwX "$HOST_ROOT"
  awk '{ entry[$4] = $0 } END { for (path in entry) print entry[path] }' \
    "$prescribed_permissions" | LC_ALL=C sort -r -k4,4 >"$effective_permissions"
  while read -r owner group mode path; do
    if [[ "$owner" == "$identity" ]]; then
      bits="${mode:1:1}"
    elif [[ "$groups" == *" $group "* ]]; then
      bits="${mode:2:1}"
    else
      bits="${mode:3:1}"
    fi
    chmod "0${bits}00" "$path"
  done <"$effective_permissions"
}

release_as() {
  local release_id="$1" identity="$2" groups="$3" unit
  apply_permissions_as "$identity" "$groups"
  make_stage "$release_id"
  for unit in call call-ingress; do
    printf 'EnvironmentFile=/etc/veetbot/veetbot-%s.env\n' "$unit" \
      >>"$DEPLOY_ROOT/releases/$release_id/deploy/systemd/veetbot-$unit.service"
  done
  rm -f -- "$PROCESS_ROOT/4242/cwd"
  ln -s "$DEPLOY_ROOT/releases/$release_id" "$PROCESS_ROOT/4242/cwd"
  : >"$LOG_FILE"
  VEETBOT_TEST_PERMISSIONS="$effective_permissions" \
    VEETBOT_TEST_ENV_FILE="$HOST_ROOT/etc/veetbot/veetbot.env" \
    VEETBOT_TEST_CALL_ENV_FILE="$HOST_ROOT/etc/veetbot/veetbot-call.env" \
    VEETBOT_TEST_CALL_INGRESS_ENV_FILE="$HOST_ROOT/etc/veetbot/veetbot-call-ingress.env" \
    run_release "$release_id" </dev/null >"$TEST_ROOT/release-as.out" 2>&1
}

mkdir -p "$HOST_ROOT/etc/veetbot/secrets" "$HOST_ROOT/etc/veetbot-call-ingress"
host_key="$HOST_ROOT/etc/veetbot/secrets/bland-api-key"
host_signing="$HOST_ROOT/etc/veetbot-call-ingress/bland-webhook-secret"
touch "$host_key" "$host_signing"
cp "$call_env" "$HOST_ROOT/etc/veetbot/veetbot.env"
grep -v '^BLAND_API_KEY_FILE=' "$TEST_ROOT/call-worker.env" \
  >"$HOST_ROOT/etc/veetbot/veetbot-call.env"
printf 'BLAND_API_KEY_FILE=%s\n' "$host_key" >>"$HOST_ROOT/etc/veetbot/veetbot-call.env"
grep -v '^BLAND_WEBHOOK_SECRET_FILE=' "$TEST_ROOT/call-ingress.env" \
  >"$HOST_ROOT/etc/veetbot/veetbot-call-ingress.env"
printf 'BLAND_WEBHOOK_SECRET_FILE=%s\n' "$host_signing" \
  >>"$HOST_ROOT/etc/veetbot/veetbot-call-ingress.env"
# docs/deployment.md prescribes the application environment and the shared
# secret directory. Every other path starts root-owned and private, as sudo
# creates it, so the guide must grant any access the preflight needs.
: >"$prescribed_permissions"
prescribe root root 0755 /etc
prescribe root root 0755 /etc/veetbot
prescribe root veetbot 0640 /etc/veetbot/veetbot.env
prescribe root root 0711 /etc/veetbot/secrets
prescribe root root 0600 /etc/veetbot/secrets/bland-api-key
prescribe root root 0600 /etc/veetbot/veetbot-call.env
prescribe root root 0600 /etc/veetbot/veetbot-call-ingress.env
prescribe root root 0700 /etc/veetbot-call-ingress
prescribe root root 0600 /etc/veetbot-call-ingress/bland-webhook-secret

guide_commands="$(awk '
  /^## / { section = $0 }
  section == "## Separate the two service roles" && /^```bash$/ { block = 1; next }
  block && /^```$/ { exit }
  block { print }
' "$BLAND_GUIDE")"
[[ -n "$guide_commands" ]] || guide_failure "no bash block in 'Separate the two service roles'"
while IFS= read -r guide_line; do
  while [[ "$guide_line" == *\\ ]] && IFS= read -r continuation; do
    guide_line="${guide_line%\\}$continuation"
  done
  [[ -z "$guide_line" ]] || replay_guide_command "$guide_line"
done <<<"$guide_commands"
cp "$prescribed_permissions" "$guide_permissions"

permission_probe="$TEST_ROOT/permission-probe"
: >"$permission_probe"
chmod 0000 "$permission_probe"
if [[ -r "$permission_probe" ]]; then
  printf 'skipping deploy-identity calling permission cases: this user bypasses file permissions\n' >&2
else
  identity_index=0
  for identity in "$HOST_IDENTITY:$HOST_IDENTITY_GROUPS" "$DEPLOY_IDENTITY:$DEPLOY_IDENTITY_GROUPS"; do
    identity_index=$((identity_index + 1))
    identity_release_id="20260810-152301-000000$identity_index"
    if ! release_as "$identity_release_id" "${identity%%:*}" "${identity#*:}"; then
      cat "$TEST_ROOT/release-as.out" >&2
      printf 'calling release failed for deploy identity %s with the guide permissions\n' \
        "${identity%%:*}" >&2
      exit 1
    fi
    grep -Fxq "EnvironmentFile=$HOST_ROOT/etc/veetbot/veetbot-call-ingress.env" \
      "$SYSTEMD_DIR/veetbot-call-ingress.service"
    grep -Fxq 'systemctl restart veetbot-call-ingress' "$LOG_FILE"
  done

  # Layouts from the earlier guide fail before any service change and name the
  # path the deploy identity cannot reach.
  legacy_index=0
  while IFS='|' read -r identity legacy_permission expected; do
    legacy_index=$((legacy_index + 1))
    cp "$guide_permissions" "$prescribed_permissions"
    read -r -a legacy_words <<<"$legacy_permission"
    prescribe "${legacy_words[@]}"
    legacy_release_id="20260810-152302-000000$legacy_index"
    if release_as "$legacy_release_id" "${identity%%:*}" "${identity#*:}"; then
      printf 'calling release accepted legacy permissions: %s\n' "$legacy_permission" >&2
      exit 1
    fi
    if ! grep -Fxq "release failed: $expected" "$TEST_ROOT/release-as.out"; then
      cat "$TEST_ROOT/release-as.out" >&2
      printf 'missing diagnostic: %s\n' "$expected" >&2
      exit 1
    fi
    assert_log_lacks 'systemctl restart'
  done <<EOF
$HOST_IDENTITY:$HOST_IDENTITY_GROUPS|veetbot-call-ingress veetbot-call-ingress 0600 /etc/veetbot/veetbot-call-ingress.env|calling role environment is not readable by the deploy user: $HOST_ROOT/etc/veetbot/veetbot-call-ingress.env
$HOST_IDENTITY:$HOST_IDENTITY_GROUPS|veetbot-call-ingress veetbot-call-ingress 0700 /etc/veetbot-call-ingress|calling role credential directory is not traversable by the deploy user: $HOST_ROOT/etc/veetbot-call-ingress
$DEPLOY_IDENTITY:$DEPLOY_IDENTITY_GROUPS|veetbot veetbot 0600 /etc/veetbot/veetbot-call.env|calling role environment is not readable by the deploy user: $HOST_ROOT/etc/veetbot/veetbot-call.env
$DEPLOY_IDENTITY:$DEPLOY_IDENTITY_GROUPS|veetbot veetbot 0700 /etc/veetbot/secrets|calling role credential directory is not traversable by the deploy user: $HOST_ROOT/etc/veetbot/secrets
EOF
  cp "$guide_permissions" "$prescribed_permissions"
  chmod -R u+rwX "$HOST_ROOT"
fi

# Every unit restarts at once, and on the two-vCPU production host the API has
# needed more than a minute to bind. On the default budget, an API that refuses
# connections for two minutes is still promoted. An empty test budget leaves
# release.sh on its default.
slow_start_id="20260810-152303-0000001"
make_stage "$slow_start_id"
rm -f -- "$PROCESS_ROOT/4242/cwd"
ln -s "$DEPLOY_ROOT/releases/$slow_start_id" "$PROCESS_ROOT/4242/cwd"
: >"$LOG_FILE"
if ! VEETBOT_TEST_HEALTH_TIMEOUT_SECS='' VEETBOT_TEST_HEALTH_REFUSALS=120 \
  run_release "$slow_start_id" >"$TEST_ROOT/slow-start.out" 2>&1; then
  tail -n 5 "$TEST_ROOT/slow-start.out" >&2
  printf 'release failed while the promoted API was still starting\n' >&2
  exit 1
fi
[[ "$(readlink -f "$DEPLOY_ROOT/current")" == "$DEPLOY_ROOT/releases/$slow_start_id" ]]
[[ "$(grep -cFx 'curl health' "$LOG_FILE")" == 121 ]]
[[ "$(grep -cFx 'sleep 1' "$LOG_FILE")" == 120 ]]

# Healthy readiness and sessions cannot mask an unauthorized Settings screen.
settings_failure_id="20260812-152233-abcdef1"
make_stage "$settings_failure_id"
rm -f -- "$PROCESS_ROOT/4242/cwd"
ln -s "$DEPLOY_ROOT/releases/$settings_failure_id" "$PROCESS_ROOT/4242/cwd"
if VEETBOT_TEST_SETTINGS_STATUS=403 run_release "$settings_failure_id" \
  >"$TEST_ROOT/settings-failure.out" 2>&1; then
  printf 'release with forbidden model settings unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fq 'model settings returned HTTP 403' "$TEST_ROOT/settings-failure.out"
run_release "$settings_failure_id" >"$TEST_ROOT/settings-recovered.out" 2>&1

# Readiness can pass before the API's first database request answers in time. A
# slow or unavailable answer gets a short retry; a release that stays that way,
# or answers anything else, still fails.
route_check_release() {
  local release_id="$1"
  make_stage "$release_id"
  rm -f -- "$PROCESS_ROOT/4242/cwd"
  ln -s "$DEPLOY_ROOT/releases/$release_id" "$PROCESS_ROOT/4242/cwd"
  : >"$LOG_FILE"
  run_release "$release_id"
}
route_attempts() {
  grep -cF "curl $1" "$LOG_FILE" || true
}
expect_refused() {
  local name="$1"
  local release_id="$2"
  local message="$3"
  if route_check_release "$release_id" >"$TEST_ROOT/$name.out" 2>&1; then
    printf 'release unexpectedly succeeded: %s\n' "$name" >&2
    exit 1
  fi
  grep -Fq "$message" "$TEST_ROOT/$name.out"
}

if ! VEETBOT_TEST_SESSION_TIMEOUTS=4 route_check_release 20260813-152233-abcdef2 \
  >"$TEST_ROOT/slow-index.out" 2>&1; then
  tail -n 5 "$TEST_ROOT/slow-index.out" >&2
  printf 'release failed on a session index that answered in time on the last attempt\n' >&2
  exit 1
fi
[[ "$(route_attempts session-index)" == 5 ]]
[[ "$(grep -cFx 'sleep 2' "$LOG_FILE")" == 4 ]]

if ! VEETBOT_TEST_SESSION_UNAVAILABLE=2 route_check_release 20260813-152234-abcdef3 \
  >"$TEST_ROOT/unavailable-index.out" 2>&1; then
  tail -n 5 "$TEST_ROOT/unavailable-index.out" >&2
  printf 'release failed on a session index that recovered from HTTP 503\n' >&2
  exit 1
fi
[[ "$(route_attempts session-index)" == 3 ]]

if ! VEETBOT_TEST_SETTINGS_TIMEOUTS=2 route_check_release 20260813-152235-abcdef4 \
  >"$TEST_ROOT/slow-settings.out" 2>&1; then
  tail -n 5 "$TEST_ROOT/slow-settings.out" >&2
  printf 'release failed on model settings that recovered from a slow answer\n' >&2
  exit 1
fi
[[ "$(route_attempts model-settings)" == 3 ]]

VEETBOT_TEST_FAIL_SESSION_INDEX=1 expect_refused timed-out-index \
  20260813-152236-abcdef5 'promoted API does not expose the authoritative session index'
[[ "$(route_attempts session-index)" == 5 ]]
run_release 20260813-152236-abcdef5 >"$TEST_ROOT/route-recovered.out" 2>&1

VEETBOT_TEST_SESSION_TIMEOUTS=5 expect_refused always-slow-index \
  20260813-152237-abcdef6 'promoted API does not expose the authoritative session index'
[[ "$(route_attempts session-index)" == 5 ]]
run_release 20260813-152237-abcdef6 >"$TEST_ROOT/route-recovered.out" 2>&1

VEETBOT_TEST_SESSION_STATUS=503 expect_refused unavailable-index-stays \
  20260813-152238-abcdef7 'promoted API session index returned HTTP 503'
[[ "$(route_attempts session-index)" == 5 ]]
run_release 20260813-152238-abcdef7 >"$TEST_ROOT/route-recovered.out" 2>&1

VEETBOT_TEST_SETTINGS_TIMEOUTS=5 expect_refused always-slow-settings \
  20260813-152239-abcdef8 'promoted API does not expose model settings'
[[ "$(route_attempts model-settings)" == 5 ]]
run_release 20260813-152239-abcdef8 >"$TEST_ROOT/route-recovered.out" 2>&1

# An answer that will not change is not retried.
VEETBOT_TEST_SESSION_STATUS=401 expect_refused unauthorized-index \
  20260813-152240-abcdef9 'promoted API session index returned HTTP 401'
[[ "$(route_attempts session-index)" == 1 ]]
run_release 20260813-152240-abcdef9 >"$TEST_ROOT/route-recovered.out" 2>&1

VEETBOT_TEST_SETTINGS_STATUS=403 expect_refused forbidden-settings \
  20260813-152241-abcdefa 'model settings returned HTTP 403'
[[ "$(route_attempts model-settings)" == 1 ]]
run_release 20260813-152241-abcdefa >"$TEST_ROOT/route-recovered.out" 2>&1

printf 'release script tests passed\n'
