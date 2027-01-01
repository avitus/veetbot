#!/usr/bin/env bash
set -Eeuo pipefail
export LC_ALL=C

RELEASE_ID="${1:-}"
DEPLOY_ROOT="${VEETBOT_ROOT:-/opt/veetbot}"
ENV_FILE="${VEETBOT_ENV_FILE:-/etc/veetbot/veetbot.env}"
SCHEDULE_ENV_FILE="${VEETBOT_SCHEDULE_ENV_FILE:-/etc/veetbot/veetbot-schedule.env}"
NOTIFY_ENV_FILE="${VEETBOT_NOTIFY_ENV_FILE:-/etc/veetbot/veetbot-notify.env}"
SURFACE_ENV_FILE="${VEETBOT_SURFACE_ENV_FILE:-/etc/veetbot/veetbot-surface.env}"
CALL_ENV_FILE="${VEETBOT_CALL_ENV_FILE:-/etc/veetbot/veetbot-call.env}"
CALL_INGRESS_ENV_FILE="${VEETBOT_CALL_INGRESS_ENV_FILE:-/etc/veetbot/veetbot-call-ingress.env}"
CALL_UNITS=()
BROWSER_CONTROL_CREDENTIAL_FILE="${VEETBOT_BROWSER_CONTROL_PLANE_CREDENTIAL_FILE:-/etc/veetbot/secrets/browser-control-plane-credential}"
SYSTEMD_DIR="${VEETBOT_SYSTEMD_DIR:-/etc/systemd/system}"
PROCESS_ROOT="${VEETBOT_PROCESS_ROOT:-/proc}"
KEEP_RELEASES="${VEETBOT_KEEP_RELEASES:-5}"
KEEP_IMAGES="${VEETBOT_KEEP_IMAGES:-2}"
LOCK_WAIT_SECS="${VEETBOT_DEPLOY_LOCK_WAIT_SECS:-900}"
HEALTH_URL="${VEETBOT_HEALTH_URL:-http://127.0.0.1:8000/health/ready}"
API_BASE_URL="${VEETBOT_API_BASE_URL:-http://127.0.0.1:8000}"
# Every unit restarts at once; on the production host the API has needed more
# than a minute of contended CPU before it binds.
HEALTH_TIMEOUT_SECS="${VEETBOT_HEALTH_TIMEOUT_SECS:-180}"
ROUTE_CHECK_ATTEMPTS=5
ROUTE_CHECK_PAUSE_SECS=2
CALL_SETTLE_SECS="${VEETBOT_CALL_SETTLE_SECS:-90}"
RELEASE_PATTERN='^[0-9]{8}-[0-9]{6}-[0-9a-f]{7,40}$'
EXECUTION_SERVICE_SOCKET=/run/veetbot/execution.sock
UNITS=(veetbot-execution veetbot-maintenance veetbot-worker veetbot-async-worker veetbot-api)

fail() {
  printf 'release failed: %s\n' "$*" >&2
  exit 1
}

environment_flag() {
  local file="$1"
  local name="$2"
  awk -v key="$name" '
    index($0, key "=") == 1 {
      value = substr($0, length(key) + 2)
      found = 1
    }
    END { print found ? value : "0" }
  ' "$file"
}

# Remove a repository's timestamped tags beyond the newest KEEP_IMAGES. The
# tag just released, any tag a running container uses, and every
# non-timestamp tag such as production survive. Failures are reported and
# never propagate, so the step is safe to repeat and cannot fail a release.
prune_release_images() {
  local repository="$1"
  local running="$2"
  local kept=0
  local tag
  while IFS= read -r tag; do
    [[ "$tag" =~ $RELEASE_PATTERN ]] || continue
    kept=$((kept + 1))
    (( kept > KEEP_IMAGES )) || continue
    [[ "$tag" != "$RELEASE_ID" ]] || continue
    if grep -Fxq -- "$repository:$tag" <<<"$running"; then
      printf 'Keeping %s:%s because a container is running it.\n' "$repository" "$tag"
      continue
    fi
    if docker image rm "$repository:$tag" >/dev/null; then
      printf 'Removed stale image %s:%s.\n' "$repository" "$tag"
    else
      printf 'warning: could not remove stale image %s:%s; continuing.\n' \
        "$repository" "$tag" >&2
    fi
  done < <(docker image ls --format '{{.Tag}}' "$repository" 2>/dev/null | sort -r || true)
}

prune_old_releases() {
  local kept=0 candidate candidate_path inventory pending="" receipt
  inventory="$(find "$RELEASES_DIR" -mindepth 1 -maxdepth 1 -type d -exec basename {} \; | sort -r)" || return 1
  while IFS= read -r candidate; do
    [[ "$candidate" =~ $RELEASE_PATTERN ]] || continue
    candidate_path="$RELEASES_DIR/$candidate"
    [[ -d "$candidate_path" ]] || continue
    kept=$((kept + 1))
    if (( kept > KEEP_RELEASES )) && [[ "$candidate_path" != "$STAGE" ]]; then
      if ! rm -rf -- "$candidate_path"; then
        printf 'Direct pruning of %s failed; retrying with the trusted deployment container.\n' \
          "$candidate" >&2
        if ! docker run --rm --pull=never --network none --read-only --user 0:0 \
          --volume "$RELEASES_DIR:/releases" \
          --entrypoint /bin/rm "$RELEASE_IMAGE" \
          -rf -- "/releases/$candidate" || [[ -e "$candidate_path" || -L "$candidate_path" ]]; then
          printf 'warning: retained stale release %s. The next deployment will retry pruning.\n' "$candidate" >&2
          pending+="$candidate"$'\n'
        fi
      fi
    fi
  done <<<"$inventory"

  if [[ -z "$pending" ]]; then
    rm -f -- "$SHARED_DIR/release-prune-pending"
    return
  fi
  receipt="$(mktemp "$SHARED_DIR/.release-prune-pending.XXXXXXXX")" || return 1
  if ! printf '%s' "$pending" >"$receipt" || ! mv -f -- "$receipt" "$SHARED_DIR/release-prune-pending"; then
    rm -f -- "$receipt"
    return 1
  fi
}

reclaim_image_storage() {
  local running
  printf 'Docker storage before image retention:\n'
  docker system df || true
  if ! running="$(docker ps --format '{{.Image}}')"; then
    printf 'warning: could not list running containers; skipping image retention.\n' >&2
    return 0
  fi
  prune_release_images "$SANDBOX_REPOSITORY" "$running"
  prune_release_images "$BUILDER_REPOSITORY" "$running"
  prune_release_images "$CODE_SANDBOX_REPOSITORY" "$running"
  prune_release_images "$PROFILE_REPOSITORY" "$running"
  docker builder prune --all --force --filter until=48h >/dev/null || \
    printf 'warning: could not prune the build cache; continuing.\n' >&2
  printf 'Docker storage after image retention:\n'
  docker system df || true
}

[[ "$RELEASE_ID" =~ $RELEASE_PATTERN ]] || fail \
  "release id must be YYYYMMDD-HHMMSS plus a 7-40 character lowercase hex revision"
[[ "$DEPLOY_ROOT" = /* && "$DEPLOY_ROOT" != / ]] || fail \
  "VEETBOT_ROOT must be a non-root absolute path"
[[ "$KEEP_RELEASES" =~ ^[1-9][0-9]*$ ]] || fail \
  "VEETBOT_KEEP_RELEASES must be a positive integer"
[[ "$KEEP_IMAGES" =~ ^[1-9][0-9]*$ ]] || fail \
  "VEETBOT_KEEP_IMAGES must be a positive integer"
[[ "$LOCK_WAIT_SECS" =~ ^[1-9][0-9]*$ ]] || fail \
  "VEETBOT_DEPLOY_LOCK_WAIT_SECS must be a positive integer"
[[ "$HEALTH_TIMEOUT_SECS" =~ ^[1-9][0-9]*$ ]] || fail \
  "VEETBOT_HEALTH_TIMEOUT_SECS must be a positive integer"
[[ "$CALL_SETTLE_SECS" =~ ^[0-9]+$ ]] || fail \
  "VEETBOT_CALL_SETTLE_SECS must be a non-negative integer"
[[ "$API_BASE_URL" =~ ^https?://[^/?#[:space:]]+(/[^?#[:space:]]*)?$ ]] || fail \
  "VEETBOT_API_BASE_URL must be an HTTP(S) URL without a query or fragment"
while [[ "$API_BASE_URL" == */ ]]; do
  API_BASE_URL="${API_BASE_URL%/}"
done

RELEASES_DIR="$DEPLOY_ROOT/releases"
SHARED_DIR="$DEPLOY_ROOT/shared"
STAGE="$RELEASES_DIR/$RELEASE_ID"
CURRENT="$DEPLOY_ROOT/current"
SANDBOX_REPOSITORY="agent-core-sandbox"
PROFILE_REPOSITORY="veetbot-browser-profile-service"
RELEASE_IMAGE="$SANDBOX_REPOSITORY:$RELEASE_ID"
PRODUCTION_IMAGE="$SANDBOX_REPOSITORY:production"
BUILDER_REPOSITORY="veetbot-cockpit-builder"
BUILDER_RELEASE_IMAGE="$BUILDER_REPOSITORY:$RELEASE_ID"
BUILDER_PRODUCTION_IMAGE="$BUILDER_REPOSITORY:production"
CODE_SANDBOX_REPOSITORY="veetbot-code-sandbox"
CODE_SANDBOX_RELEASE_IMAGE="$CODE_SANDBOX_REPOSITORY:$RELEASE_ID"
CODE_SANDBOX_PRODUCTION_IMAGE="$CODE_SANDBOX_REPOSITORY:production"
PROFILE_RELEASE_IMAGE="$PROFILE_REPOSITORY:$RELEASE_ID"
PREVIOUS_RELEASE=""
PROMOTED=0
WORKER_MARKER="$STAGE/.workers-stopped"
MIGRATION_MARKER="$STAGE/.migration-attempt"
ACTIVATION_MARKER="$STAGE/.activation-pending"
HEALTH_HEADERS=""

mkdir -p "$RELEASES_DIR" "$SHARED_DIR/uv-cache"
[[ -d "$STAGE" ]] || fail "staged release does not exist: $STAGE"

outgoing_schema_ready() (
  [[ -n "$PREVIOUS_RELEASE" && -d "$PREVIOUS_RELEASE" ]] || return 1
  cd "$PREVIOUS_RELEASE" || return 1
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE" || return 1
  set +a
  timeout --kill-after=5s 30s "$PREVIOUS_RELEASE/.venv/bin/alembic" current --check-heads
)

stop_run_workers() {
  touch "$WORKER_MARKER" && sudo systemctl stop veetbot-worker veetbot-async-worker
}

refuse_activation() {
  stop_run_workers || printf 'Could not stop the run workers. Inspect systemd immediately.\n' >&2
  fail "$1"
}

profile_overlays() {
  PROFILE_COMPOSE_OVERLAYS=()
  if [[ -n "${BROWSER_PROFILE_VERIFICATION_FILE:-}" ]]; then
    [[ "$BROWSER_PROFILE_VERIFICATION_FILE" = /* ]] || fail \
      "BROWSER_PROFILE_VERIFICATION_FILE must be an absolute path"
    [[ -f "$BROWSER_PROFILE_VERIFICATION_FILE" && ! -L "$BROWSER_PROFILE_VERIFICATION_FILE" ]] || fail \
      "BROWSER_PROFILE_VERIFICATION_FILE must name an existing non-symlink regular file"
    [[ "$(stat -c '%u:%a' -- "$BROWSER_PROFILE_VERIFICATION_FILE" 2>/dev/null)" == "65532:600" ]] || fail \
      "BROWSER_PROFILE_VERIFICATION_FILE must be owned by uid 65532 with mode 0600"
    PROFILE_COMPOSE_OVERLAYS+=(-f deploy/docker-compose.browser-verification.yml)
  fi
}

compose_up() {
  local COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-veetbot}"
  docker compose --env-file "$ENV_FILE" \
    --project-name "$COMPOSE_PROJECT_NAME" \
    -f docker-compose.yml -f deploy/docker-compose.production.yml \
    ${PROFILE_COMPOSE_OVERLAYS[@]+"${PROFILE_COMPOSE_OVERLAYS[@]}"} \
    up -d --wait --wait-timeout "$HEALTH_TIMEOUT_SECS" "$@"
}

restore_outgoing_profile() (
  cd "$PREVIOUS_RELEASE" || return 1
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE" || return 1
  set +a
  profile_overlays
  export BROWSER_PROFILE_SERVICE_IMAGE="$PROFILE_REPOSITORY:${PREVIOUS_RELEASE##*/}"
  export BROWSER_PROFILE_CONTROL_PLANE_CREDENTIAL_FILE="$BROWSER_CONTROL_CREDENTIAL_FILE"
  compose_up --no-build --force-recreate browser-profile-service
)

cleanup() {
  local status=$? keep_stage=0
  trap - EXIT
  if [[ -f "$ACTIVATION_MARKER" && "$(readlink -f "$CURRENT" 2>/dev/null || true)" == "$STAGE" ]]; then
    PROMOTED=1
  fi
  if (( status != 0 )) && [[ -n "${HANDOFF_ATTEMPT:-}" ]]; then
    rm -f -- "$HANDOFF_ATTEMPT"
  fi
  if [[ -n "$HEALTH_HEADERS" ]]; then
    rm -f -- "$HEALTH_HEADERS"
  fi
  if (( status != 0 && PROMOTED == 0 )) && [[ -f "$MIGRATION_MARKER" ]]; then
    if ! outgoing_schema_ready; then
      keep_stage=1
      if [[ -n "$PREVIOUS_RELEASE" ]]; then
        stop_run_workers || printf 'Could not stop the run workers. Inspect systemd immediately.\n' >&2
      fi
      printf 'Outgoing database revision is incompatible or unverifiable. Candidate retained at %s.\n' "$STAGE" >&2
      printf 'Keep writers quiescent, restore connectivity, and retry deploy-app to roll forward.\n' >&2
    fi
    if [[ -f "$ACTIVATION_MARKER" && -n "$PREVIOUS_RELEASE" ]]; then
      if restore_outgoing_profile; then
        rm -f -- "$ACTIVATION_MARKER"
      else
        keep_stage=1
        stop_run_workers || printf 'Could not stop the run workers. Inspect systemd immediately.\n' >&2
        printf 'Outgoing browser profile service requires recovery. Candidate retained at %s.\n' "$STAGE" >&2
      fi
    fi
  fi
  if (( status != 0 && PROMOTED == 0 && keep_stage == 0 )) && [[ -f "$WORKER_MARKER" ]]; then
    if ! sudo systemctl restart veetbot-worker veetbot-async-worker; then
      keep_stage=1
      printf 'Could not restart the previous run workers. Candidate retained at %s.\n' "$STAGE" >&2
    fi
  fi
  if (( status != 0 && PROMOTED == 0 && keep_stage == 0 )) && [[ -d "$STAGE" ]]; then
    local active=""
    active="$(readlink -f "$CURRENT" 2>/dev/null || true)"
    if [[ "$active" != "$STAGE" && "$(basename "$STAGE")" =~ $RELEASE_PATTERN ]]; then
      rm -rf -- "$STAGE"
    fi
  fi
  if (( status != 0 && PROMOTED == 1 )); then
    printf 'post-promotion unit status follows:\n' >&2
    for unit in "${UNITS[@]}" ${CALL_UNITS[@]+"${CALL_UNITS[@]}"}; do
      systemctl --no-pager --full status "$unit" >&2 || true
    done
  fi
  if (( status != 0 && PROMOTED == 1 )) && [[ -n "$PREVIOUS_RELEASE" ]]; then
    printf 'release failed after promotion; current still points at %s\n' "$STAGE" >&2
    printf 'release was promoted but did not verify; manual rollback target: %s\n' \
      "$PREVIOUS_RELEASE" >&2
  elif (( status != 0 && PROMOTED == 1 )); then
    printf 'release failed after promotion; current still points at %s\n' "$STAGE" >&2
    printf 'no previous release is available for rollback\n' >&2
  fi
  exit "$status"
}
# Both the initial switch and its recovery use exactly the admitted service set.
activation_identity() {
  {
    printf '%s\0' "${AGENT_SCHEDULE_WORKER_ENABLED:-0}" "${AGENT_NOTIFICATION_DISPATCH_ENABLED:-0}" \
      "${AGENT_SURFACE_WORKER_ENABLED:-0}" "${AGENT_SURFACE_WHATSAPP_ENABLED:-0}" "${AGENT_CALL_ENABLED:-0}" \
      "${AGENT_CALL_INGRESS_ENABLED:-0}" "${AGENT_RECORDS_ENABLED:-0}" "$ENV_FILE" \
      "${AGENT_ARTIFACT_ROOT:-/var/lib/veetbot/artifacts}" "${COMPOSE_PROJECT_NAME:-veetbot}"
    if [[ "${AGENT_SCHEDULE_WORKER_ENABLED:-0}" == 1 ]]; then printf '%s\0' "$SCHEDULE_ENV_FILE"; fi
    if [[ "${AGENT_NOTIFICATION_DISPATCH_ENABLED:-0}" == 1 ]]; then printf '%s\0' "$NOTIFY_ENV_FILE"; fi
    if [[ "${AGENT_SURFACE_WORKER_ENABLED:-0}" == 1 ]]; then printf '%s\0' "$SURFACE_ENV_FILE"; fi
    if [[ "${AGENT_CALL_ENABLED:-0}" == 1 ]]; then printf '%s\0' "$CALL_ENV_FILE"; fi
    if [[ "${AGENT_CALL_INGRESS_ENABLED:-0}" == 1 ]]; then printf '%s\0' "$CALL_INGRESS_ENV_FILE"; fi
  } | sha256sum | cut -d' ' -f1
}

# Bind mounts can keep the old inode after an atomic credential rotation.
# Record only file metadata, never credential contents. Compose itself compares
# the service configuration when the mount identities are unchanged.
browser_mount_identity() (
  local file
  for file in "$BROWSER_PROFILE_SERVICE_AUTH_FILE" "$BROWSER_PROFILE_SESSION_SECRET_FILE" \
      "$BROWSER_CONTROL_CREDENTIAL_FILE" "${BROWSER_PROFILE_VERIFICATION_FILE:-}"; do
    [[ -n "$file" ]] || continue
    printf '%s\0' "$file"
    stat -L -c '%d:%i:%s:%y:%z' -- "$file" || exit 1
  done
  printf '%s\0' "$BROWSER_PROFILE_KEY_DIR"
  stat -L -c '%d:%i' -- "$BROWSER_PROFILE_KEY_DIR"
)

reconcile_browser_profile() {
  export BROWSER_PROFILE_SERVICE_IMAGE="$PROFILE_RELEASE_IMAGE"
  local browser_digest
  local -a profile_options
  browser_digest="$(browser_mount_identity | sha256sum | cut -d' ' -f1)"
  profile_options=(--no-build)
  if [[ ! -f "$STAGE/.browser-mounts" || "$(<"$STAGE/.browser-mounts")" != "$browser_digest" ]]; then
    profile_options+=(--force-recreate)
  fi
  compose_up "${profile_options[@]}" browser-profile-service
  printf '%s\n' "$browser_digest" >"$STAGE/.browser-mounts.next"
  mv -f -- "$STAGE/.browser-mounts.next" "$STAGE/.browser-mounts"
}

select_enabled_units() {
  if [[ "${AGENT_SCHEDULE_WORKER_ENABLED:-0}" == 1 ]]; then UNITS=(veetbot-schedule "${UNITS[@]}"); fi
  if [[ "${AGENT_NOTIFICATION_DISPATCH_ENABLED:-0}" == 1 ]]; then UNITS=(veetbot-notify "${UNITS[@]}"); fi
  if [[ "${AGENT_SURFACE_WORKER_ENABLED:-0}" == 1 ]]; then UNITS=(veetbot-surface "${UNITS[@]}"); fi
  if [[ "${AGENT_CALL_ENABLED:-0}" == 1 ]]; then
    CALL_UNITS=(veetbot-call)
    if [[ "${AGENT_CALL_INGRESS_ENABLED:-0}" == 1 ]]; then CALL_UNITS+=(veetbot-call-ingress); fi
  fi
}

# These inputs are reread by systemd. Use the same checks when resuming
# activation, before restarting any unit with current host configuration.
validate_live_environment() {
  # shellcheck disable=SC1090
  . "$STAGE/.owner-scopes.env"
  export AUTH_SCOPES
  export AGENT_EXECUTION_SERVICE_SOCKET="$EXECUTION_SERVICE_SOCKET"
  export BROWSER_PROFILE_CONTROL_PLANE_CREDENTIAL_FILE="$BROWSER_CONTROL_CREDENTIAL_FILE"
  [[ -n "${AUTH_TOKEN:-}" ]] || fail "AUTH_TOKEN is required for the API contract probe"
  [[ "${BROWSER_PROFILE_SERVICE_AUTH_FILE:-}" = /* ]] || fail \
    "BROWSER_PROFILE_SERVICE_AUTH_FILE must be an absolute path"
  [[ -f "$BROWSER_PROFILE_SERVICE_AUTH_FILE" ]] || fail \
    "BROWSER_PROFILE_SERVICE_AUTH_FILE must name an existing regular file"
  [[ ! -L "$BROWSER_PROFILE_SERVICE_AUTH_FILE" ]] || fail \
    "BROWSER_PROFILE_SERVICE_AUTH_FILE must not be a symlink"
  [[ "${BROWSER_PROFILE_SESSION_SECRET_FILE:-}" = /* ]] || fail \
    "BROWSER_PROFILE_SESSION_SECRET_FILE must be an absolute path"
  [[ -f "$BROWSER_PROFILE_SESSION_SECRET_FILE" ]] || fail \
    "BROWSER_PROFILE_SESSION_SECRET_FILE must name an existing regular file"
  [[ ! -L "$BROWSER_PROFILE_SESSION_SECRET_FILE" ]] || fail \
    "BROWSER_PROFILE_SESSION_SECRET_FILE must not be a symlink"
  [[ "$BROWSER_CONTROL_CREDENTIAL_FILE" = /* ]] || fail \
    "VEETBOT_BROWSER_CONTROL_PLANE_CREDENTIAL_FILE must be an absolute path: $BROWSER_CONTROL_CREDENTIAL_FILE"
  [[ -f "$BROWSER_CONTROL_CREDENTIAL_FILE" ]] || fail \
    "VEETBOT_BROWSER_CONTROL_PLANE_CREDENTIAL_FILE must name an existing regular file: $BROWSER_CONTROL_CREDENTIAL_FILE"
  [[ ! -L "$BROWSER_CONTROL_CREDENTIAL_FILE" ]] || fail \
    "VEETBOT_BROWSER_CONTROL_PLANE_CREDENTIAL_FILE must not be a symlink: $BROWSER_CONTROL_CREDENTIAL_FILE"
  [[ "${BROWSER_PROFILE_CEREMONY_BASE_URL:-}" =~ ^https://[^/?#[:space:]]+/?$ ]] || fail \
    "BROWSER_PROFILE_CEREMONY_BASE_URL must be one HTTPS origin"
  [[ "${BROWSER_PROFILE_DEVICE_SIGN_IN_ENABLED:-true}" =~ ^(true|false)$ ]] || fail \
    "BROWSER_PROFILE_DEVICE_SIGN_IN_ENABLED must be true or false"
  [[ "${BROWSER_PROFILE_KEY_DIR:-}" = /* ]] || fail \
    "BROWSER_PROFILE_KEY_DIR must be an absolute path"
  [[ -d "$BROWSER_PROFILE_KEY_DIR" ]] || fail \
    "BROWSER_PROFILE_KEY_DIR must name an existing directory"
  [[ ! -L "$BROWSER_PROFILE_KEY_DIR" ]] || fail \
    "BROWSER_PROFILE_KEY_DIR must not be a symlink"
  profile_overlays
  [[ "${AGENT_SCHEDULE_API_ENABLED:-0}" =~ ^[01]$ ]] || fail \
    "AGENT_SCHEDULE_API_ENABLED must be 0 or 1"
  [[ "${AGENT_SCHEDULE_WORKER_ENABLED:-0}" =~ ^[01]$ ]] || fail \
    "AGENT_SCHEDULE_WORKER_ENABLED must be 0 or 1"
  [[ "${AGENT_SCHEDULE_API_ENABLED:-0}" == "${AGENT_SCHEDULE_WORKER_ENABLED:-0}" ]] || fail \
    "schedule API and worker flags must be enabled or disabled together"
  if [[ "${AGENT_SCHEDULE_WORKER_ENABLED:-0}" == "1" ]]; then
    [[ "$SCHEDULE_ENV_FILE" =~ ^/[^[:space:]]+$ ]] || fail \
      "VEETBOT_SCHEDULE_ENV_FILE must be an absolute path without whitespace"
    [[ -f "$SCHEDULE_ENV_FILE" ]] || fail \
      "schedule worker environment does not exist: $SCHEDULE_ENV_FILE"
    [[ ! -L "$SCHEDULE_ENV_FILE" ]] || fail \
      "schedule worker environment must not be a symlink"
  fi
  [[ "${AGENT_NOTIFICATION_API_ENABLED:-0}" =~ ^[01]$ ]] || fail \
    "AGENT_NOTIFICATION_API_ENABLED must be 0 or 1"
  [[ "${AGENT_NOTIFICATION_DISPATCH_ENABLED:-0}" =~ ^[01]$ ]] || fail \
    "AGENT_NOTIFICATION_DISPATCH_ENABLED must be 0 or 1"
  [[ "${AGENT_NOTIFICATION_API_ENABLED:-0}" == \
    "${AGENT_NOTIFICATION_DISPATCH_ENABLED:-0}" ]] || fail \
    "notification API and dispatch flags must be enabled or disabled together"
  if [[ "${AGENT_SCHEDULE_WORKER_ENABLED:-0}" == "1" ]]; then
    SCHEDULE_NOTIFICATION_API_FLAG="$(
      environment_flag "$SCHEDULE_ENV_FILE" AGENT_NOTIFICATION_API_ENABLED
    )"
    SCHEDULE_NOTIFICATION_DISPATCH_FLAG="$(
      environment_flag "$SCHEDULE_ENV_FILE" AGENT_NOTIFICATION_DISPATCH_ENABLED
    )"
    [[ "$SCHEDULE_NOTIFICATION_API_FLAG" =~ ^[01]$ ]] || fail \
      "schedule worker AGENT_NOTIFICATION_API_ENABLED must be 0 or 1"
    [[ "$SCHEDULE_NOTIFICATION_DISPATCH_FLAG" =~ ^[01]$ ]] || fail \
      "schedule worker AGENT_NOTIFICATION_DISPATCH_ENABLED must be 0 or 1"
    [[ "$SCHEDULE_NOTIFICATION_API_FLAG" == \
      "$SCHEDULE_NOTIFICATION_DISPATCH_FLAG" ]] || fail \
      "schedule worker notification API and dispatch flags must change together"
    [[ "$SCHEDULE_NOTIFICATION_API_FLAG" == \
      "${AGENT_NOTIFICATION_API_ENABLED:-0}" ]] || fail \
      "schedule worker notification flags must match the application notification flags"
    # The scheduler vouches for a feed schedule's Cockpit scopes only under the
    # application's Cockpit flag (docs/plan/scheduling.md).
    [[ "$(environment_flag "$SCHEDULE_ENV_FILE" AGENT_COCKPIT_ENABLED)" == \
      "${AGENT_COCKPIT_ENABLED:-0}" ]] || fail \
      "schedule worker AGENT_COCKPIT_ENABLED must match the application environment"
    # Likewise a schedule that names Scale VP keeps its scope only under this flag.
    [[ "$(environment_flag "$SCHEDULE_ENV_FILE" AGENT_SVP_ENABLED)" == \
      "${AGENT_SVP_ENABLED:-0}" ]] || fail \
      "schedule worker AGENT_SVP_ENABLED must match the application environment"
    [[ "$(environment_flag "$SCHEDULE_ENV_FILE" AGENT_CALENDAR_ENABLED)" == \
      "${AGENT_CALENDAR_ENABLED:-0}" ]] || fail \
      "schedule worker AGENT_CALENDAR_ENABLED must match the application environment"
  fi
  if [[ "${AGENT_NOTIFICATION_DISPATCH_ENABLED:-0}" == "1" ]]; then
    [[ "$NOTIFY_ENV_FILE" =~ ^/[^[:space:]]+$ ]] || fail \
      "VEETBOT_NOTIFY_ENV_FILE must be an absolute path without whitespace"
    [[ -f "$NOTIFY_ENV_FILE" ]] || fail \
      "notification worker environment does not exist: $NOTIFY_ENV_FILE"
    [[ ! -L "$NOTIFY_ENV_FILE" ]] || fail \
      "notification worker environment must not be a symlink"
  fi
  [[ "${AGENT_SURFACE_API_ENABLED:-0}" =~ ^[01]$ ]] || fail \
    "AGENT_SURFACE_API_ENABLED must be 0 or 1"
  [[ "${AGENT_SURFACE_WORKER_ENABLED:-0}" =~ ^[01]$ ]] || fail \
    "AGENT_SURFACE_WORKER_ENABLED must be 0 or 1"
  [[ "${AGENT_SURFACE_WHATSAPP_ENABLED:-0}" =~ ^[01]$ ]] || fail \
    "AGENT_SURFACE_WHATSAPP_ENABLED must be 0 or 1"
  [[ "${AGENT_SURFACE_API_ENABLED:-0}" == "${AGENT_SURFACE_WORKER_ENABLED:-0}" ]] || fail \
    "surface API and worker flags must be enabled or disabled together"
  if [[ "${AGENT_SURFACE_WHATSAPP_ENABLED:-0}" == "1" \
    && "${AGENT_SURFACE_WORKER_ENABLED:-0}" != "1" ]]; then
    fail "WhatsApp requires the surface API and worker"
  fi
  if [[ "${AGENT_SURFACE_WORKER_ENABLED:-0}" == "1" ]]; then
    [[ "$SURFACE_ENV_FILE" =~ ^/[^[:space:]]+$ ]] || fail \
      "VEETBOT_SURFACE_ENV_FILE must be an absolute path without whitespace"
    [[ -f "$SURFACE_ENV_FILE" ]] || fail \
      "surface worker environment does not exist: $SURFACE_ENV_FILE"
    [[ ! -L "$SURFACE_ENV_FILE" ]] || fail \
      "surface worker environment must not be a symlink"
    for flag in AGENT_SURFACE_API_ENABLED AGENT_SURFACE_WORKER_ENABLED \
      AGENT_SURFACE_WHATSAPP_ENABLED; do
      surface_flag="$(environment_flag "$SURFACE_ENV_FILE" "$flag")"
      [[ "$surface_flag" == "$(environment_flag "$ENV_FILE" "$flag")" ]] || fail \
        "surface worker $flag must match the application environment"
    done
    for credential_variable in AGENT_SURFACE_TELEGRAM_TOKEN_FILE; do
      credential_file="$(environment_flag "$SURFACE_ENV_FILE" "$credential_variable")"
      [[ "$credential_file" =~ ^/[^[:space:]]+$ ]] || fail \
        "surface worker $credential_variable must be an absolute path"
      [[ -f "$credential_file" && ! -L "$credential_file" ]] || fail \
        "surface worker $credential_variable must name a non-symlink regular file"
    done
    if [[ "${AGENT_SURFACE_WHATSAPP_ENABLED:-0}" == "1" ]]; then
      for credential_variable in AGENT_SURFACE_WHATSAPP_TOKEN_FILE \
        AGENT_SURFACE_WHATSAPP_APP_SECRET_FILE \
        AGENT_SURFACE_WHATSAPP_VERIFY_TOKEN_FILE; do
        credential_file="$(environment_flag "$SURFACE_ENV_FILE" "$credential_variable")"
        [[ "$credential_file" =~ ^/[^[:space:]]+$ ]] || fail \
          "surface worker $credential_variable must be an absolute path"
        [[ -f "$credential_file" && ! -L "$credential_file" ]] || fail \
          "surface worker $credential_variable must name a non-symlink regular file"
      done
      for setting in AGENT_SURFACE_WHATSAPP_PHONE_NUMBER_ID \
        AGENT_SURFACE_WHATSAPP_GRAPH_API_VERSION; do
        [[ -n "$(environment_flag "$SURFACE_ENV_FILE" "$setting")" ]] || fail \
          "surface worker $setting must be configured"
      done
    fi
  fi
  for flag in AGENT_CALL_ENABLED AGENT_CALL_INGRESS_ENABLED AGENT_CALL_NOTIFICATIONS_ENABLED; do
    [[ "${!flag:-0}" =~ ^[01]$ ]] || fail "$flag must be 0 or 1"
  done
  if [[ "${AGENT_CALL_ENABLED:-0}" == "0" && ( "${AGENT_CALL_INGRESS_ENABLED:-0}" == "1" || "${AGENT_CALL_NOTIFICATIONS_ENABLED:-0}" == "1" ) ]]; then
    fail "calling ingress and notifications require calling to be enabled"
  fi
  if [[ "${AGENT_CALL_ENABLED:-0}" == "1" ]]; then
    for calling_unit in "${CALL_UNITS[@]}"; do
      calling_env="$CALL_ENV_FILE"
      if [[ "$calling_unit" == "veetbot-call-ingress" ]]; then calling_env="$CALL_INGRESS_ENV_FILE"; fi
      [[ -f "$calling_env" ]] || fail "calling role environment is missing"
      # The deploy user reads role environments and inspects credentials without
      # sudo; docs/bland-setup.md prescribes the permissions this relies on.
      [[ -r "$calling_env" ]] || fail \
        "calling role environment is not readable by the deploy user: $calling_env"
      for binding in AGENT_CALL_ENABLED AGENT_CALL_INGRESS_ENABLED AGENT_CALL_NOTIFICATIONS_ENABLED \
        AUTH_TENANT_ID AUTH_PRINCIPAL_ID BLAND_CONFIGURATION_FILE; do
        [[ "$(environment_flag "$calling_env" "$binding")" == "$(environment_flag "$ENV_FILE" "$binding")" ]] || fail "calling role $binding must match the application environment"
      done
      [[ "$(environment_flag "$calling_env" AUTH_TOKEN)" == "0" ]] || fail "calling roles must not contain an owner bearer"
      calling_path_setting=BLAND_API_KEY_FILE
      calling_credential_owner=veetbot
      if [[ "$calling_unit" == "veetbot-call-ingress" ]]; then
        calling_path_setting=BLAND_WEBHOOK_SECRET_FILE
        calling_credential_owner=veetbot-call-ingress
        [[ "$(environment_flag "$calling_env" BLAND_API_KEY_FILE)" == "0" ]] || fail "calling ingress must not contain the provider credential path"
      fi
      calling_path="$(environment_flag "$calling_env" "$calling_path_setting")"
      calling_directory="$(dirname -- "$calling_path")"
      if [[ "$calling_path" == /* && -d "$calling_directory" && ! -x "$calling_directory" ]]; then
        fail "calling role credential directory is not traversable by the deploy user: $calling_directory"
      fi
      [[ "$calling_path" == /* && -f "$calling_path" && ! -L "$calling_path" ]] || fail "calling role private credential file is missing or invalid"
      [[ "$(stat -c '%U:%a' -- "$calling_path" 2>/dev/null)" == "$calling_credential_owner:600" ]] || fail "calling role private credential file is missing or invalid"
      [[ "$(getfacl -cp -- "$calling_path" 2>/dev/null)" == $'user::rw-\ngroup::---\nother::---' ]] || fail "calling role private credential file is missing or invalid"
    done
  fi
}

validate_deployment() {
  export VEETBOT_RELEASE_ID="$RELEASE_ID"
  export AGENT_SANDBOX_IMAGE="$RELEASE_IMAGE"
  export AGENT_COCKPIT_BUILDER_IMAGE="$BUILDER_RELEASE_IMAGE"
  export AGENT_CODE_SANDBOX_IMAGE="$CODE_SANDBOX_RELEASE_IMAGE"
  "$STAGE/.venv/bin/python" scripts/check_production_deployment.py --skip-database
}

validate_database_roles() {
  if [[ "${AGENT_SCHEDULE_WORKER_ENABLED:-0}" == "1" ]]; then
    if ! (
      set -a
      # shellcheck disable=SC1090
      . "$SCHEDULE_ENV_FILE"
      set +a
      "$STAGE/.venv/bin/python" -m scripts.check_schedule_database_permissions
    ); then
      fail "schedule database role does not satisfy the materialization contract"
    fi
  fi
  if [[ "${AGENT_SURFACE_WORKER_ENABLED:-0}" == "1" ]]; then
    if ! (
      set -a
      # shellcheck disable=SC1090
      . "$SURFACE_ENV_FILE"
      set +a
      "$STAGE/.venv/bin/python" -m scripts.check_surface_database_permissions
    ); then
      fail "surface database role does not satisfy its least-privilege allowlist"
    fi
  fi
}

verify_runtime_assets() {
  python3 "$STAGE/deploy/app/verify_runtime_assets.py" "$COCKPIT_RUNTIME_STAGE/manifest.json" "$1" || \
    fail "the Cockpit runtime asset set is incomplete"
}

finish_activation() {
  verify_runtime_assets "$COCKPIT_RUNTIME_DIR"
  cp "$COCKPIT_RUNTIME_STAGE/manifest.json" "$COCKPIT_RUNTIME_DIR/.manifest.json.next"
  mv -f "$COCKPIT_RUNTIME_DIR/.manifest.json.next" "$COCKPIT_RUNTIME_DIR/manifest.json"
  docker tag "$RELEASE_IMAGE" "$PRODUCTION_IMAGE"
  docker tag "$BUILDER_RELEASE_IMAGE" "$BUILDER_PRODUCTION_IMAGE"
  docker tag "$CODE_SANDBOX_RELEASE_IMAGE" "$CODE_SANDBOX_PRODUCTION_IMAGE"
  sudo systemctl enable --now "${UNITS[@]}"
  sudo systemctl restart "${UNITS[@]}"
  for calling_unit in ${CALL_UNITS[@]+"${CALL_UNITS[@]}"}; do
    sudo systemctl enable --now "$calling_unit"
    sudo systemctl restart "$calling_unit"
  done
  CALLING_STARTED_AT=$SECONDS

  HEALTH_HEADERS="$(mktemp "$SHARED_DIR/health.XXXXXX")"
  healthy=0
  for ((attempt = 1; attempt <= HEALTH_TIMEOUT_SECS; attempt++)); do
    : >"$HEALTH_HEADERS"
    if curl --fail --silent --show-error \
      --connect-timeout 2 --max-time 5 \
      --dump-header "$HEALTH_HEADERS" --output /dev/null \
      "$HEALTH_URL"; then
      if awk -F ': *' -v expected="$RELEASE_ID" '
        tolower($1) == "x-veetbot-release" {
          sub(/\r$/, "", $2)
          if ($2 == expected) found = 1
        }
        END { exit found ? 0 : 1 }
      ' "$HEALTH_HEADERS"; then
        healthy=1
        break
      fi
    fi
    sleep 1
  done
  rm -f -- "$HEALTH_HEADERS"
  HEALTH_HEADERS=""
  (( healthy == 1 )) || fail "the local readiness probe did not report $RELEASE_ID"

  # Readiness can pass before the API's first database request answers in time.
  # A slow or unavailable answer gets a short retry; any other answer is final.
  route_status=""
  check_route() {
    local attempt
    for ((attempt = 1; attempt <= ROUTE_CHECK_ATTEMPTS; attempt++)); do
      (( attempt == 1 )) || sleep "$ROUTE_CHECK_PAUSE_SECS"
      if route_status="$(
        printf 'Authorization: %s %s\n' Bearer "$AUTH_TOKEN" \
          | curl --silent --show-error \
            --connect-timeout 2 --max-time 5 --header @- --output /dev/null \
            --write-out '%{http_code}' "$API_BASE_URL$1"
      )"; then
        [[ "$route_status" == 5?? ]] || return 0
      else
        route_status=""
      fi
    done
    [[ -n "$route_status" ]]
  }

  check_route "/v1/sessions?limit=1" || fail \
    "the promoted API does not expose the authoritative session index"
  [[ "$route_status" =~ ^2[0-9][0-9]$ ]] || fail \
    "the promoted API session index returned HTTP $route_status"

  check_route "/v1/settings/models" || fail \
    "the promoted API does not expose model settings"
  [[ "$route_status" == 200 ]] || fail \
    "the promoted API model settings returned HTTP $route_status"

  for unit in "${UNITS[@]}"; do
    sudo systemctl is-active --quiet "$unit" || fail "$unit is not active"
    pid="$(sudo systemctl show --property MainPID --value "$unit")"
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] || fail "$unit has no main process"
    if [[ "$unit" == veetbot-execution ]]; then
      # DynamicUser deliberately prevents the deploy identity from dereferencing
      # this process's /proc cwd. The checked-in ExecStart uses current, and the
      # successful restart plus active MainPID proves that systemd re-executed it.
      continue
    fi
    process_cwd="$(readlink -f "$PROCESS_ROOT/$pid/cwd" 2>/dev/null || true)"
    [[ "$process_cwd" == "$STAGE" ]] || fail "$unit is not running from $STAGE"
  done

  # Calling units have no readiness probe. Give one that fails at startup time
  # to exit, then require it to be running without an automatic restart.
  if (( ${#CALL_UNITS[@]} > 0 )); then
    settle_remaining=$((CALL_SETTLE_SECS - (SECONDS - CALLING_STARTED_AT)))
    if (( settle_remaining > 0 )); then sleep "$settle_remaining"; fi
  fi
  for unit in ${CALL_UNITS[@]+"${CALL_UNITS[@]}"}; do
    sudo systemctl is-active --quiet "$unit" || fail "$unit is not active"
    restarts="$(sudo systemctl show --property NRestarts --value "$unit")"
    [[ "$restarts" == 0 ]] || fail \
      "$unit restarted after promotion ($restarts automatic restarts)"
    pid="$(sudo systemctl show --property MainPID --value "$unit")"
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] || fail "$unit has no main process"
  done

  if [[ -f "$HANDOFF_ATTEMPT" ]] && ! sudo -n /usr/local/sbin/veetbot-recall-handoff "$RELEASE_ID" --verify; then
    rm -f -- "$HANDOFF_ATTEMPT"
    printf 'Semantic trial readback failed; retiring attempt %s.\n' "$RELEASE_ID" >&2
  fi
  if [[ -n "$PREVIOUS_RELEASE" ]]; then
    rm -f -- "$PREVIOUS_RELEASE/.venv/recall-handoff-attempt"
  fi

  rm -f -- "$MIGRATION_MARKER" "$WORKER_MARKER" "$ACTIVATION_MARKER"
  prune_old_releases || printf 'warning: could not record release retention status. Inspect the release directories.\n' >&2
  reclaim_image_storage || \
    printf 'warning: image retention did not complete; the release is unaffected.\n' >&2

  trap - EXIT
  printf 'Released %s successfully.\n' "$RELEASE_ID"
  if [[ -n "$PREVIOUS_RELEASE" && "$PREVIOUS_RELEASE" != "$STAGE" ]]; then
    printf 'Manual rollback target: %s\n' "$PREVIOUS_RELEASE"
    printf 'Rollback requires repointing current, retagging the target release images, and restarting all enabled units.\n'
  fi
}

# CI holds this same lock across staging and activation. Direct invocations acquire it here.
if [[ ! /dev/fd/9 -ef "$SHARED_DIR/deploy.lock" ]]; then
  exec 9>"$SHARED_DIR/deploy.lock"
fi
printf 'Waiting up to %ss for the Veetbot deployment lock...\n' "$LOCK_WAIT_SECS"
flock -w "$LOCK_WAIT_SECS" 9 || fail "timed out waiting for the deployment lock"

ACTIVE_RELEASE="$(readlink -f "$CURRENT" 2>/dev/null || true)"
ACTIVE_RELEASE_ID="$(basename "$ACTIVE_RELEASE" 2>/dev/null || true)"
RELEASE_TIMESTAMP="${RELEASE_ID:0:15}"
ACTIVE_RELEASE_TIMESTAMP="${ACTIVE_RELEASE_ID:0:15}"
# Only the release that crossed the migration boundary can finish its recovery.
# Decide under the lock, before another candidate can stop workers or touch images.
for pending in "$RELEASES_DIR"/*/.migration-attempt "$RELEASES_DIR"/*/.activation-pending; do
  [[ -f "$pending" ]] || continue
  pending_stage="${pending%/*}"
  if [[ "${pending_stage##*/}" =~ $RELEASE_PATTERN && "$pending_stage" != "$STAGE" ]]; then
    fail "retry unfinished release ${pending_stage##*/} before deploying $RELEASE_ID"
  fi
done
receipt="$SHARED_DIR/rollback-pending"
if [[ "${VEETBOT_RETRY_CATALOG_CANDIDATE:-0}" == 1 ]]; then
  [[ -f "$receipt" && ! -L "$STAGE" && -f "$MIGRATION_MARKER" ]] || fail "no pending candidate browser handoff"
  {
    read -r source_id destination_id kind
    IFS= read -r browser_state
  } <"$receipt" || fail "missing catalog browser handoff"
  read -r phase rest <<<"$browser_state"
  case "$phase" in
    probing) prefix=probing ;;
    ready)
      read -r fingerprint rest <<<"$rest"
      [[ "$fingerprint" =~ ^[0-9a-f]{64}$ ]] || fail "invalid browser admission fingerprint"
      prefix="ready $fingerprint"
      ;;
    *) fail "the rollback is no longer eligible for candidate handoff" ;;
  esac
  read -r selected docs_id website_id extra <<<"$rest"
  [[ "$source_id" == "$RELEASE_ID" && "$destination_id" =~ $RELEASE_PATTERN && "$destination_id" != "$source_id" \
    && -z "$kind" && -z "$extra" && "$selected" == "$ACTIVE_RELEASE_ID" \
    && ( "$selected" == "$source_id" || "$selected" == "$destination_id" ) \
    && "$ACTIVE_RELEASE" == "$RELEASES_DIR/$selected" && "$docs_id" =~ $RELEASE_PATTERN && "$website_id" =~ $RELEASE_PATTERN ]] \
    || fail "only the recorded unfinished candidate can take over an uncommitted browser probe"
  cmp -s "$receipt" <(printf '%s %s\n%s %s %s %s\n' "$source_id" "$destination_id" "$prefix" "$selected" "$docs_id" "$website_id") \
    || fail "unexpected catalog browser handoff data"
  [[ "$(readlink -f "$SHARED_DIR/docs/current")" == "$SHARED_DIR/docs/releases/$docs_id" \
    && "$(readlink -f "$SHARED_DIR/website/current")" == "$SHARED_DIR/website/releases/$website_id" ]] || fail "public rollback pointers changed"
  grep -Fxq "VEETBOT_RELEASE_ID=$RELEASE_ID" "$STAGE/.release.env" || fail "candidate identity changed"
  predecessor="$(cat "$MIGRATION_MARKER")"
  [[ "$predecessor" =~ $RELEASE_PATTERN ]] || fail "invalid migration predecessor"
  if [[ "$selected" == "$source_id" ]]; then
    [[ -f "$ACTIVATION_MARKER" && "$(head -n 1 "$ACTIVATION_MARKER")" == "$predecessor" ]] || fail "selected activation checkpoint changed"
  else
    [[ "$selected" == "$predecessor" ]] || fail "unselected migration predecessor changed"
  fi
  (
    cd "$STAGE"
    set -a
    . "$ENV_FILE"
    set +a
    timeout --kill-after=5s 30s "$STAGE/.venv/bin/alembic" -x verify_project_catalogs=1 current --check-heads
  )
  stop_run_workers || fail "could not quiesce the candidate before retry"
  rm -f -- "$STAGE/.browser-mounts"
  rm -- "$receipt"
elif [[ -f "$receipt" ]]; then
  fail "finish the manual rollback recorded in $receipt before deploying"
fi
if [[ "$RELEASE_ID" == "$ACTIVE_RELEASE_ID" ]]; then
  [[ -f "$ACTIVATION_MARKER" ]] || fail "refusing to modify the active release in place: $RELEASE_ID"
  PROMOTED=1
  trap cleanup EXIT
  stop_run_workers
  cd "$STAGE"
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
  { IFS= read -r prior_release && IFS= read -r admitted_identity && ! IFS= read -r extra; } \
    <"$ACTIVATION_MARKER" || refuse_activation "invalid activation checkpoint"
  [[ "$admitted_identity" == "$(activation_identity)" ]] || refuse_activation \
    "the selected release's activation settings changed; restore the admitted settings before retrying"
  if [[ -n "$prior_release" ]]; then
    [[ "$prior_release" =~ $RELEASE_PATTERN ]] || fail "invalid predecessor in activation checkpoint"
    PREVIOUS_RELEASE="$RELEASES_DIR/$prior_release"
  fi
  select_enabled_units
  validate_live_environment
  validate_deployment
  HANDOFF_ATTEMPT="$STAGE/.venv/recall-handoff-attempt"
  COCKPIT_RUNTIME_DIR="${AGENT_ARTIFACT_ROOT:-/var/lib/veetbot/artifacts}/cockpit-runtime"
  COCKPIT_RUNTIME_STAGE="$STAGE/.cockpit-runtime"
  timeout --kill-after=5s 30s "$STAGE/.venv/bin/alembic" \
    -x "verify_project_catalogs=${AGENT_RECORDS_ENABLED:-0}" current --check-heads || refuse_activation \
    "could not verify the selected database schema; the activation checkpoint is retained"
  validate_database_roles
  "$STAGE/.venv/bin/python" scripts/check_provider_pins.py || fail \
    "the selected provider registry cannot resume active runs"
  reconcile_browser_profile
  finish_activation
  exit 0
fi
[[ -f "$ENV_FILE" ]] || fail "production environment does not exist: $ENV_FILE"
if [[ -L "$CURRENT" ]]; then
  PREVIOUS_RELEASE="$ACTIVE_RELEASE"
fi
if [[ -f "$MIGRATION_MARKER" ]] && ! cmp -s "$MIGRATION_MARKER" <(printf '%s\n' "${PREVIOUS_RELEASE##*/}"); then
  fail "the selected predecessor changed since this candidate attempted migration"
fi
trap cleanup EXIT
if [[ "$ACTIVE_RELEASE_ID" =~ $RELEASE_PATTERN \
  && "$RELEASE_TIMESTAMP" < "$ACTIVE_RELEASE_TIMESTAMP" ]]; then
  fail "refusing stale release $RELEASE_ID because $ACTIVE_RELEASE_ID is already active"
fi
if [[ -f "$MIGRATION_MARKER" && -n "$PREVIOUS_RELEASE" ]] && ! outgoing_schema_ready; then
  stop_run_workers || fail "could not quiesce the incompatible outgoing workers"
fi

for required in \
  pyproject.toml \
  uv.lock \
  alembic.ini \
  docker-compose.yml \
  deploy/docker-compose.production.yml \
  deploy/docker-compose.browser-verification.yml \
  deploy/veetbot.env.example \
  deploy/app/owner-scopes.sh \
  deploy/app/verify_runtime_assets.py \
  deploy/browser-profile-service.Dockerfile \
  deploy/postgres.Dockerfile \
  deploy/veetbot-schedule.env.example \
  deploy/veetbot-notify.env.example \
  deploy/veetbot-surface.env.example \
  deploy/veetbot-call.env.example \
  deploy/veetbot-call-ingress.env.example \
  deploy/systemd/veetbot-api.service \
  deploy/systemd/veetbot-worker.service \
  deploy/systemd/veetbot-async-worker.service \
  deploy/systemd/veetbot-execution.service \
  deploy/systemd/veetbot-maintenance.service \
  deploy/systemd/veetbot-schedule.service \
  deploy/systemd/veetbot-notify.service \
  deploy/systemd/veetbot-surface.service \
  deploy/systemd/veetbot-call.service \
  deploy/systemd/veetbot-call-ingress.service \
  execution/sandbox.Dockerfile \
  execution/cockpit-builder.Dockerfile \
  execution/code-sandbox.Dockerfile \
  scripts/check_schedule_database_permissions.py \
  scripts/check_surface_database_permissions.py \
  scripts/database_role_permissions.py \
  scripts/check_provider_pins.py \
  scripts/check_production_deployment.py; do
  [[ -f "$STAGE/$required" ]] || fail "staged release is missing $required"
done

umask 027
printf 'VEETBOT_RELEASE_ID=%s\nAGENT_EXECUTION_SERVICE_SOCKET=%s\n' \
  "$RELEASE_ID" "$EXECUTION_SERVICE_SOCKET" >"$STAGE/.release.env"
# The execution service admits only this tag, so a host need not repeat it (ADR-0281).
printf 'AGENT_CODE_SANDBOX_IMAGE=%s\n' "$CODE_SANDBOX_PRODUCTION_IMAGE" >>"$STAGE/.release.env"

cd "$STAGE"
export UV_CACHE_DIR="$SHARED_DIR/uv-cache"
# The units mount the release read-only (ProtectSystem=strict), so Python can
# never cache bytecode at run time. Compile it here, dependencies and the
# editable project alike, or every service start and every MCP server spawn
# recompiles its imports from source.
uv sync --frozen --no-dev --compile-bytecode || fail \
  "could not install the release's locked dependencies"
"$STAGE/.venv/bin/python" -m compileall -q src || fail \
  "could not compile the release's bytecode"
docker build -f deploy/postgres.Dockerfile -t veetbot-postgres:16-alpine-vector0.8.7 . || fail \
  "could not build the PostgreSQL image"
docker build -f execution/sandbox.Dockerfile -t "$RELEASE_IMAGE" . || fail \
  "could not build the sandbox image"
docker build -f execution/cockpit-builder.Dockerfile -t "$BUILDER_RELEASE_IMAGE" . || fail \
  "could not build the Cockpit builder image"
docker build -f execution/code-sandbox.Dockerfile -t "$CODE_SANDBOX_RELEASE_IMAGE" . || fail \
  "could not build the code sandbox image"
docker build -f deploy/browser-profile-service.Dockerfile -t "$PROFILE_RELEASE_IMAGE" . || fail \
  "could not build the browser profile service image"
# The Cockpit builder canary: a reference widget must build under gVisor with
# no network, a read-only root, no credentials and the sandbox's flags, or the
# release stops here (docs/plan/cockpit.md, gate 3).
docker run --rm --pull=never --runtime runsc --network none --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=67108864 --user 65534:65534 --cap-drop ALL \
  --security-opt no-new-privileges "$BUILDER_RELEASE_IMAGE" \
  node /opt/cockpit/builder/worker.mjs build /opt/cockpit/examples/widgets/weather >/dev/null || fail \
  "the Cockpit builder could not build its canary offline under runsc"

set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
select_enabled_units
# The board's runtime (docs/plan/cockpit.md, the runtime): the host page, the
# realm, React and the kit, built inside the builder image and copied out to
# the artifact root the API serves them from by hash. Assets are content
# addressed, so one already there is never rewritten and a runtime stays
# servable after its release rotates out; the manifest switches at promotion.
COCKPIT_RUNTIME_DIR="${AGENT_ARTIFACT_ROOT:-/var/lib/veetbot/artifacts}/cockpit-runtime"
COCKPIT_RUNTIME_STAGE="$STAGE/.cockpit-runtime"
runtime_container="$(docker create "$BUILDER_RELEASE_IMAGE")" || fail \
  "could not open the Cockpit builder image to export its runtime"
# The container exists only to be copied from. Left behind, it would pin this
# release's builder image against every later image retention pass.
if ! docker cp "$runtime_container:/opt/cockpit/dist/runtime/." "$COCKPIT_RUNTIME_STAGE"; then
  docker rm "$runtime_container" >/dev/null || true
  fail "could not copy the Cockpit runtime out of the builder image"
fi
docker rm "$runtime_container" >/dev/null || true
[[ -f "$COCKPIT_RUNTIME_STAGE/manifest.json" ]] || fail \
  "the Cockpit builder image holds no runtime manifest"
verify_runtime_assets "$COCKPIT_RUNTIME_STAGE"
install -d -m 0700 "$COCKPIT_RUNTIME_DIR"
for runtime_asset in "$COCKPIT_RUNTIME_STAGE"/*; do
  runtime_name="${runtime_asset##*/}"
  [[ "$runtime_name" != manifest.json ]] || continue
  [[ -e "$COCKPIT_RUNTIME_DIR/$runtime_name" ]] || cp "$runtime_asset" "$COCKPIT_RUNTIME_DIR/$runtime_name"
done
verify_runtime_assets "$COCKPIT_RUNTIME_DIR"
# Generate before preflight, but activate only with this release's current
# symlink. Restricted role environments never load this owner-only file.
bash deploy/app/owner-scopes.sh deploy/veetbot.env.example >"$STAGE/.owner-scopes.env"
validate_live_environment
printf 'AGENT_SURFACE_WHATSAPP_ENABLED=%s\n' \
  "${AGENT_SURFACE_WHATSAPP_ENABLED:-0}" >>"$STAGE/.release.env"
printf 'AGENT_CALL_INGRESS_ENABLED=%s\n' "${AGENT_CALL_INGRESS_ENABLED:-0}" >>"$STAGE/.release.env"
if [[ -n "$PREVIOUS_RELEASE" ]]; then
  # Most incompatibilities are parked approvals. Reject before migrations,
  # container replacement or service interruption so the owner can finish them.
  "$STAGE/.venv/bin/python" scripts/check_provider_pins.py || fail \
    "the staged provider registry cannot resume active runs"
  # The outgoing database is already serving. A first install can have no
  # project schema yet, so this early check inspects only preserved catalogs.
  "$STAGE/.venv/bin/alembic" -x "verify_project_catalogs=${AGENT_RECORDS_ENABLED:-0}" \
    -x preserved_only current
fi
export BROWSER_PROFILE_SERVICE_IMAGE="$PROFILE_RELEASE_IMAGE"
compose_up postgres

validate_deployment
if [[ ! -f "$MIGRATION_MARKER" ]]; then
  printf '%s\n' "${PREVIOUS_RELEASE##*/}" >"$MIGRATION_MARKER.next"
  mv -f -- "$MIGRATION_MARKER.next" "$MIGRATION_MARKER"
fi
"$STAGE/.venv/bin/alembic" -x "verify_project_catalogs=${AGENT_RECORDS_ENABLED:-0}" upgrade head
validate_database_roles

# The verifier and its interpreter are installed separately by the operator.
# Never execute privileged Python from the candidate release or pass it paths.
HANDOFF_ATTEMPT="$STAGE/.venv/recall-handoff-attempt"
rm -f -- "$HANDOFF_ATTEMPT"
prepare_handoff() {
  { cat /proc/sys/kernel/random/uuid && printf '%s\n' "${VEETBOT_DELIVERY_WORKFLOW_ID:-local}"; } >"$HANDOFF_ATTEMPT" &&
    sudo -n /usr/local/sbin/veetbot-recall-handoff "$RELEASE_ID" --prepare
}
if [[ -x /usr/local/sbin/veetbot-recall-handoff ]] && ! prepare_handoff; then
  rm -f -- "$HANDOFF_ATTEMPT"
  printf 'Recall handoff refused for %s; proceeding with sparse fallback.\n' "$RELEASE_ID" >&2
fi

if [[ -n "$PREVIOUS_RELEASE" ]]; then
  # Only these workers create provider pins. Stop both before checking again:
  # a run may have pinned the old registry since the live preflight above.
  stop_run_workers
fi
"$STAGE/.venv/bin/python" scripts/check_provider_pins.py || fail \
  "the staged provider registry cannot resume active runs"

sudo install -d -m 0755 "$SYSTEMD_DIR"
sudo install -m 0644 "$STAGE/deploy/systemd/"*.service "$SYSTEMD_DIR/"
if [[ "${AGENT_SCHEDULE_WORKER_ENABLED:-0}" == "1" ]]; then
  awk -v environment_file="$SCHEDULE_ENV_FILE" '
    /^EnvironmentFile=/ { print "EnvironmentFile=" environment_file; next }
    { print }
  ' "$STAGE/deploy/systemd/veetbot-schedule.service" \
    >"$STAGE/.veetbot-schedule.service"
  sudo install -m 0644 "$STAGE/.veetbot-schedule.service" \
    "$SYSTEMD_DIR/veetbot-schedule.service"
fi
if [[ "${AGENT_NOTIFICATION_DISPATCH_ENABLED:-0}" == "1" ]]; then
  awk -v environment_file="$NOTIFY_ENV_FILE" '
    /^EnvironmentFile=/ { print "EnvironmentFile=" environment_file; next }
    { print }
  ' "$STAGE/deploy/systemd/veetbot-notify.service" \
    >"$STAGE/.veetbot-notify.service"
  sudo install -m 0644 "$STAGE/.veetbot-notify.service" \
    "$SYSTEMD_DIR/veetbot-notify.service"
fi
if [[ "${AGENT_SURFACE_WORKER_ENABLED:-0}" == "1" ]]; then
  awk -v environment_file="$SURFACE_ENV_FILE" '
    /^EnvironmentFile=/ { print "EnvironmentFile=" environment_file; next }
    { print }
  ' "$STAGE/deploy/systemd/veetbot-surface.service" \
    >"$STAGE/.veetbot-surface.service"
  sudo install -m 0644 "$STAGE/.veetbot-surface.service" \
    "$SYSTEMD_DIR/veetbot-surface.service"
fi
for calling_unit in ${CALL_UNITS[@]+"${CALL_UNITS[@]}"}; do
  calling_env="$CALL_ENV_FILE"
  if [[ "$calling_unit" == "veetbot-call-ingress" ]]; then calling_env="$CALL_INGRESS_ENV_FILE"; fi
  awk -v environment_file="$calling_env" '
    /^EnvironmentFile=/ { print "EnvironmentFile=" environment_file; next }
    { print }
  ' "$STAGE/deploy/systemd/$calling_unit.service" >"$STAGE/.$calling_unit.service"
  sudo install -m 0644 "$STAGE/.$calling_unit.service" "$SYSTEMD_DIR/$calling_unit.service"
done
sudo systemctl daemon-reload
if [[ "${AGENT_SCHEDULE_WORKER_ENABLED:-0}" == "0" ]]; then
  sudo systemctl disable --now veetbot-schedule >/dev/null 2>&1 || true
fi
if [[ "${AGENT_NOTIFICATION_DISPATCH_ENABLED:-0}" == "0" ]]; then
  sudo systemctl disable --now veetbot-notify >/dev/null 2>&1 || true
fi
if [[ "${AGENT_SURFACE_WORKER_ENABLED:-0}" == "0" ]]; then
  sudo systemctl disable --now veetbot-surface >/dev/null 2>&1 || true
fi

if [[ "${AGENT_CALL_ENABLED:-0}" == "0" ]]; then
  sudo systemctl disable --now veetbot-call >/dev/null 2>&1 || true
fi
if [[ "${AGENT_CALL_INGRESS_ENABLED:-0}" == "0" ]]; then
  sudo systemctl disable --now veetbot-call-ingress >/dev/null 2>&1 || true
fi

# The umask above keeps the release tree out of reach of users outside the
# application group, which is where the ingress listener deliberately runs.
# Grant that one user read access to this release only; its credentials and
# the application environment stay closed to it. The grant comes last because
# the deployment check's `uv run` can reinstall the project's entry points.
if [[ "${AGENT_CALL_INGRESS_ENABLED:-0}" == "1" ]]; then
  setfacl -R -P -m u:veetbot-call-ingress:rX "$STAGE" || fail \
    "could not grant veetbot-call-ingress read access to $STAGE"
fi

commit_handoff() {
  local status=0
  sudo -n /usr/local/sbin/veetbot-recall-handoff "$RELEASE_ID" --commit || status=$?
  if (( status == 75 )); then
    # Only an expired preflight is retryable. Keep its receipt and use a fresh nonce.
    prepare_handoff && sudo -n /usr/local/sbin/veetbot-recall-handoff "$RELEASE_ID" --commit
  else
    return "$status"
  fi
}
if [[ -f "$HANDOFF_ATTEMPT" ]] && ! commit_handoff; then
  rm -f -- "$HANDOFF_ATTEMPT"
  printf 'Recall cutover check failed for %s; using sparse retrieval.\n' "$RELEASE_ID" >&2
fi

# Persist the cutover intent before the first dependency switch. The current
# symlink distinguishes recovery of the predecessor from finishing activation.
printf '%s\n' "${PREVIOUS_RELEASE##*/}" "$(activation_identity)" >"$ACTIVATION_MARKER.next"
mv -f -- "$ACTIVATION_MARKER.next" "$ACTIVATION_MARKER"
reconcile_browser_profile
NEXT_CURRENT="$DEPLOY_ROOT/.current-$RELEASE_ID"
rm -f -- "$NEXT_CURRENT"
ln -s "$STAGE" "$NEXT_CURRENT"
mv -Tf "$NEXT_CURRENT" "$CURRENT"
PROMOTED=1
finish_activation
