#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_SCRIPT="$SCRIPT_DIR/deploy.sh"
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf -- "$TEST_ROOT"' EXIT

BIN_DIR="$TEST_ROOT/bin"
DEPLOY_ROOT="$TEST_ROOT/opt/veetbot"
AVAILABLE="$TEST_ROOT/sites-available/veetbot"
ENABLED="$TEST_ROOT/sites-enabled/veetbot"
BACKUPS="$TEST_ROOT/backups"
LOG_FILE="$TEST_ROOT/commands.log"
FAIL_MARKER="$TEST_ROOT/nginx-failed"
SYSTEMCTL_FAIL_MARKER="$TEST_ROOT/systemctl-failed"
INSTALL_FAIL_MARKER="$TEST_ROOT/install-failed"
SYMLINK_FAIL_MARKER="$TEST_ROOT/symlink-failed"
SOURCE_CONFIG="$TEST_ROOT/candidate.conf"
SURFACE_CONFIG="$TEST_ROOT/surface-candidate.conf"
DOCS_ROOT="$DEPLOY_ROOT/shared/docs"
DOCS_SOURCE="$TEST_ROOT/docs-source"
DOCS_ARCHIVE="$TEST_ROOT/veetbot-docs.tar.gz"
DOCS_CHECKSUM="$DOCS_ARCHIVE.sha256"
WEBSITE_ROOT="$DEPLOY_ROOT/shared/website"
WEBSITE_SOURCE="$TEST_ROOT/website-source"
WEBSITE_ARCHIVE="$TEST_ROOT/veetbot-website.tar.gz"
WEBSITE_CHECKSUM="$WEBSITE_ARCHIVE.sha256"
GNU_MV="${VEETBOT_TEST_GNU_MV:-$(command -v gmv || command -v mv || true)}"
GNU_SHA256SUM="${VEETBOT_TEST_GNU_SHA256SUM:-$(
  command -v gsha256sum || command -v sha256sum || true
)}"
GNU_TAR="${VEETBOT_TEST_GNU_TAR:-$(command -v gtar || command -v tar || true)}"
GNU_FIND="${VEETBOT_TEST_GNU_FIND:-$(command -v gfind || command -v find || true)}"
HOMEBREW_PREFIX="${HOMEBREW_PREFIX:-$(brew --prefix 2>/dev/null || true)}"
GNU_FLOCK="${VEETBOT_TEST_GNU_FLOCK:-$(command -v flock || true)}"
if [[ -z "$GNU_FLOCK" && -n "$HOMEBREW_PREFIX" ]]; then
  GNU_FLOCK="$HOMEBREW_PREFIX/opt/util-linux/bin/flock"
fi

require_tool() {
  local path="$1"
  local version_marker="$2"
  local name="$3"
  local version_output=""
  if [[ -x "$path" ]]; then
    version_output="$("$path" --version 2>/dev/null || true)"
  fi
  if [[ ! -x "$path" ]] || ! grep -Fq "$version_marker" <<<"$version_output"; then
    printf 'nginx deployment tests require %s; see docs/deployment.md\n' "$name" >&2
    exit 1
  fi
}

require_tool "$GNU_MV" 'GNU coreutils' 'GNU mv'
require_tool "$GNU_SHA256SUM" 'GNU coreutils' 'GNU sha256sum'
require_tool "$GNU_TAR" 'GNU tar' 'GNU tar'
require_tool "$GNU_FIND" 'GNU findutils' 'GNU find'
require_tool "$GNU_FLOCK" 'util-linux' 'util-linux flock'
export \
  VEETBOT_TEST_GNU_MV="$GNU_MV" \
  VEETBOT_TEST_GNU_SHA256SUM="$GNU_SHA256SUM" \
  VEETBOT_TEST_GNU_TAR="$GNU_TAR" \
  VEETBOT_TEST_GNU_FIND="$GNU_FIND" \
  VEETBOT_TEST_GNU_FLOCK="$GNU_FLOCK"
mkdir -p \
  "$BIN_DIR" \
  "$DEPLOY_ROOT/shared" \
  "$DOCS_SOURCE" \
  "$WEBSITE_SOURCE" \
  "$(dirname "$AVAILABLE")" \
  "$(dirname "$ENABLED")"
: >"$LOG_FILE"
printf '<h1>Veetbot documentation</h1>\n' >"$DOCS_SOURCE/index.html"
printf '20260810-152233-abcdef0\n' >"$DOCS_SOURCE/release.txt"
printf '<h1>Veetbot</h1>\n' >"$WEBSITE_SOURCE/index.html"
printf '<h1>Privacy Policy</h1>\n' >"$WEBSITE_SOURCE/privacy.html"
printf '<h1>Terms of Service</h1>\n' >"$WEBSITE_SOURCE/tos.html"
printf '20260810-152233-abcdef0\n' >"$WEBSITE_SOURCE/release.txt"
"$GNU_TAR" -czf "$DOCS_ARCHIVE" -C "$DOCS_SOURCE" .
"$GNU_TAR" -czf "$WEBSITE_ARCHIVE" -C "$WEBSITE_SOURCE" .
(
  cd "$(dirname "$DOCS_ARCHIVE")"
  "$GNU_SHA256SUM" "$(basename "$DOCS_ARCHIVE")" >"$(basename "$DOCS_CHECKSUM")"
)
(
  cd "$(dirname "$WEBSITE_ARCHIVE")"
  "$GNU_SHA256SUM" "$(basename "$WEBSITE_ARCHIVE")" \
    >"$(basename "$WEBSITE_CHECKSUM")"
)

write_stub() {
  local name="$1"
  shift
  printf '#!/usr/bin/env bash\nset -Eeuo pipefail\n%s\n' "$*" >"$BIN_DIR/$name"
  chmod +x "$BIN_DIR/$name"
}

write_stub sudo '
  printf "sudo %s\n" "$*" >>"$VEETBOT_TEST_LOG"
  if [[ "${VEETBOT_TEST_INSTALL_FAIL_ONCE:-0}" == 1 \
    && "${1:-}" == install && " $* " == *" -m 0644 "* \
    && ! -e "$VEETBOT_TEST_INSTALL_FAIL_MARKER" ]]; then
    touch "$VEETBOT_TEST_INSTALL_FAIL_MARKER"
    exit 1
  fi
  if [[ "${VEETBOT_TEST_SYMLINK_FAIL_ONCE:-0}" == 1 \
    && "${1:-}" == ln && ! -e "$VEETBOT_TEST_SYMLINK_FAIL_MARKER" ]]; then
    touch "$VEETBOT_TEST_SYMLINK_FAIL_MARKER"
    exit 1
  fi
  "$@"
'
write_stub nginx '
  printf "nginx %s\n" "$*" >>"$VEETBOT_TEST_LOG"
  if [[ "${VEETBOT_TEST_NGINX_FAIL_ONCE:-0}" == 1 && ! -e "$VEETBOT_TEST_FAIL_MARKER" ]]; then
    touch "$VEETBOT_TEST_FAIL_MARKER"
    exit 1
  fi
'
write_stub systemctl '
  printf "systemctl %s\n" "$*" >>"$VEETBOT_TEST_LOG"
  if [[ "${VEETBOT_TEST_SYSTEMCTL_FAIL_ONCE:-0}" == 1 && ! -e "$VEETBOT_TEST_SYSTEMCTL_FAIL_MARKER" ]]; then
    touch "$VEETBOT_TEST_SYSTEMCTL_FAIL_MARKER"
    exit 1
  fi
'
write_stub mv '
  "$VEETBOT_TEST_GNU_MV" "$@"
'
write_stub sha256sum '
  "$VEETBOT_TEST_GNU_SHA256SUM" "$@"
'
write_stub tar '
  "$VEETBOT_TEST_GNU_TAR" "$@"
'
write_stub find '
  "$VEETBOT_TEST_GNU_FIND" "$@"
'
write_stub flock '
  "$VEETBOT_TEST_GNU_FLOCK" "$@"
'
export PATH="$BIN_DIR:$PATH"

run_deploy() {
  PATH="$BIN_DIR:$PATH" \
  VEETBOT_ROOT="$DEPLOY_ROOT" \
  VEETBOT_NGINX_AVAILABLE="$AVAILABLE" \
  VEETBOT_NGINX_ENABLED="$ENABLED" \
  VEETBOT_NGINX_BACKUP_DIR="$BACKUPS" \
  VEETBOT_WEBSITE_ROOT="$WEBSITE_ROOT" \
  VEETBOT_TEST_LOG="$LOG_FILE" \
  VEETBOT_TEST_FAIL_MARKER="$FAIL_MARKER" \
  VEETBOT_TEST_SYSTEMCTL_FAIL_MARKER="$SYSTEMCTL_FAIL_MARKER" \
  VEETBOT_TEST_INSTALL_FAIL_MARKER="$INSTALL_FAIL_MARKER" \
  VEETBOT_TEST_SYMLINK_FAIL_MARKER="$SYMLINK_FAIL_MARKER" \
  VEETBOT_TEST_GNU_MV="$GNU_MV" \
  VEETBOT_TEST_GNU_SHA256SUM="$GNU_SHA256SUM" \
  VEETBOT_TEST_GNU_TAR="$GNU_TAR" \
  VEETBOT_TEST_GNU_FIND="$GNU_FIND" \
  VEETBOT_TEST_GNU_FLOCK="$GNU_FLOCK" \
    "$DEPLOY_SCRIPT" \
      "${1:-$SOURCE_CONFIG}" \
      "${2:-}" \
      "${3:-}" \
      "${4:-}" \
      "${5:-}"
}

if run_deploy "$TEST_ROOT/missing.conf" >/dev/null 2>&1; then
  printf 'missing Nginx source unexpectedly succeeded\n' >&2
  exit 1
fi

# What a refused deployment must leave exactly as it found it.
host_state() {
  {
    cat "$AVAILABLE" 2>/dev/null || printf 'no configuration\n'
    readlink "$ENABLED" 2>/dev/null || printf 'not enabled\n'
    readlink "$DOCS_ROOT/current" 2>/dev/null || printf 'no documentation\n'
    readlink "$WEBSITE_ROOT/current" 2>/dev/null || printf 'no website\n'
  } | "$GNU_SHA256SUM"
}

# expect_refused NAME MESSAGE [VARIABLE=value ...] [deploy.sh arguments ...]
# The deployment must fail with exactly this message and change nothing. The
# assignments override the harness's own environment for this one invocation.
expect_refused() {
  local name="$1" message="$2" before
  shift 2
  before="$(host_state)"
  : >"$LOG_FILE"
  if (
    export \
      VEETBOT_ROOT="$DEPLOY_ROOT" \
      VEETBOT_NGINX_AVAILABLE="$AVAILABLE" \
      VEETBOT_NGINX_ENABLED="$ENABLED" \
      VEETBOT_NGINX_BACKUP_DIR="$BACKUPS" \
      VEETBOT_WEBSITE_ROOT="$WEBSITE_ROOT" \
      VEETBOT_TEST_LOG="$LOG_FILE" \
      VEETBOT_TEST_FAIL_MARKER="$FAIL_MARKER" \
      VEETBOT_TEST_SYSTEMCTL_FAIL_MARKER="$SYSTEMCTL_FAIL_MARKER" \
      VEETBOT_TEST_INSTALL_FAIL_MARKER="$INSTALL_FAIL_MARKER" \
      VEETBOT_TEST_SYMLINK_FAIL_MARKER="$SYMLINK_FAIL_MARKER"
    while [[ "${1:-}" == *=* ]]; do
      export "$1"
      shift
    done
    "$DEPLOY_SCRIPT" "$@"
  ) >"$TEST_ROOT/refused.out" 2>&1; then
    printf '%s unexpectedly succeeded\n' "$name" >&2
    exit 1
  fi
  if ! grep -Fqx "nginx deployment failed: $message" "$TEST_ROOT/refused.out"; then
    printf '%s did not report: %s\n' "$name" "$message" >&2
    cat "$TEST_ROOT/refused.out" >&2
    exit 1
  fi
  if [[ "$(host_state)" != "$before" ]]; then
    printf '%s changed the host before refusing\n' "$name" >&2
    exit 1
  fi
}

# A refusal that must come before the first privileged command.
expect_refused_unprivileged() {
  expect_refused "$@"
  if [[ -s "$LOG_FILE" ]]; then
    printf '%s ran a privileged command before refusing:\n' "$1" >&2
    cat "$LOG_FILE" >&2
    exit 1
  fi
}

# pack SOURCE_DIRECTORY ARCHIVE writes the archive and its checksum beside it.
pack() {
  "$GNU_TAR" -czf "$2" -C "$1" .
  (
    cd "$(dirname "$2")"
    "$GNU_SHA256SUM" "$(basename "$2")" >"$(basename "$2").sha256"
  )
}

# The whole invocation is validated before the lock is taken or the host is
# touched: a missing or malformed setting stops the deployment at once.
VALID_CONFIG="$TEST_ROOT/valid.conf"
VALID_RELEASE_ID=20260810-152233-abcdef0
printf 'server { return 204; }\n' >"$VALID_CONFIG"
expect_refused_unprivileged 'deployment without a configuration argument' \
  'pass the repository Nginx configuration as the first argument'
expect_refused_unprivileged 'relative deployment root' \
  'VEETBOT_ROOT must be a non-root absolute path' \
  VEETBOT_ROOT=opt/veetbot "$VALID_CONFIG"
expect_refused_unprivileged 'filesystem root as the deployment root' \
  'VEETBOT_ROOT must be a non-root absolute path' \
  VEETBOT_ROOT=/ "$VALID_CONFIG"
expect_refused_unprivileged 'relative available-site path' \
  'VEETBOT_NGINX_AVAILABLE must be a non-root absolute path' \
  VEETBOT_NGINX_AVAILABLE=sites-available/veetbot "$VALID_CONFIG"
expect_refused_unprivileged 'filesystem root as the enabled-site path' \
  'VEETBOT_NGINX_ENABLED must be a non-root absolute path' \
  VEETBOT_NGINX_ENABLED=/ "$VALID_CONFIG"
expect_refused_unprivileged 'relative backup directory' \
  'VEETBOT_NGINX_BACKUP_DIR must be a non-root absolute path' \
  VEETBOT_NGINX_BACKUP_DIR=backups "$VALID_CONFIG"
expect_refused_unprivileged 'relative documentation root' \
  'VEETBOT_DOCS_ROOT must be a non-root absolute path' \
  VEETBOT_DOCS_ROOT=docs "$VALID_CONFIG"
expect_refused_unprivileged 'documentation root over the deployment root' \
  'VEETBOT_DOCS_ROOT must not replace VEETBOT_ROOT' \
  VEETBOT_DOCS_ROOT="$DEPLOY_ROOT" "$VALID_CONFIG"
expect_refused_unprivileged 'relative website root' \
  'VEETBOT_WEBSITE_ROOT must be a non-root absolute path' \
  VEETBOT_WEBSITE_ROOT=website "$VALID_CONFIG"
expect_refused_unprivileged 'website root over the deployment root' \
  'VEETBOT_WEBSITE_ROOT must not replace VEETBOT_ROOT' \
  VEETBOT_WEBSITE_ROOT="$DEPLOY_ROOT" "$VALID_CONFIG"
expect_refused_unprivileged 'website root over the documentation root' \
  'VEETBOT_WEBSITE_ROOT must differ from VEETBOT_DOCS_ROOT' \
  VEETBOT_WEBSITE_ROOT="$DOCS_ROOT" "$VALID_CONFIG"
for lock_wait in 0 soon 1.5; do
  expect_refused_unprivileged "lock wait of $lock_wait" \
    'VEETBOT_DEPLOY_LOCK_WAIT_SECS must be a positive integer' \
    VEETBOT_DEPLOY_LOCK_WAIT_SECS="$lock_wait" "$VALID_CONFIG"
done
expect_refused_unprivileged 'documentation retention of zero' \
  'VEETBOT_KEEP_DOCS_RELEASES must be a positive integer' \
  VEETBOT_KEEP_DOCS_RELEASES=0 "$VALID_CONFIG"
expect_refused_unprivileged 'negative website retention' \
  'VEETBOT_KEEP_WEBSITE_RELEASES must be a positive integer' \
  VEETBOT_KEEP_WEBSITE_RELEASES=-1 "$VALID_CONFIG"
for malformed_release in latest 20260810-152233 20260810-152233-ABCDEF0 ../20260810-152233-abcdef0; do
  expect_refused_unprivileged "release identity $malformed_release" \
    'VEETBOT_EXPECTED_RELEASE_ID is malformed' \
    VEETBOT_EXPECTED_RELEASE_ID="$malformed_release" "$VALID_CONFIG"
done
expect_refused_unprivileged 'documentation archive without its checksum' \
  'pass the documentation checksum as the third argument' \
  VEETBOT_EXPECTED_RELEASE_ID="$VALID_RELEASE_ID" "$VALID_CONFIG" "$DOCS_ARCHIVE"
expect_refused_unprivileged 'documentation checksum without its archive' \
  'pass the documentation archive as the second argument' \
  VEETBOT_EXPECTED_RELEASE_ID="$VALID_RELEASE_ID" "$VALID_CONFIG" '' "$DOCS_CHECKSUM"
expect_refused_unprivileged 'documentation archive that does not exist' \
  'pass the documentation archive as the second argument' \
  VEETBOT_EXPECTED_RELEASE_ID="$VALID_RELEASE_ID" \
  "$VALID_CONFIG" "$TEST_ROOT/absent-docs.tar.gz" "$DOCS_CHECKSUM"
expect_refused_unprivileged 'documentation without a release identity' \
  'VEETBOT_EXPECTED_RELEASE_ID is required when publishing documentation' \
  "$VALID_CONFIG" "$DOCS_ARCHIVE" "$DOCS_CHECKSUM"
expect_refused_unprivileged 'website archive without its checksum' \
  'pass the website checksum as the fifth argument' \
  VEETBOT_EXPECTED_RELEASE_ID="$VALID_RELEASE_ID" "$VALID_CONFIG" '' '' "$WEBSITE_ARCHIVE"
expect_refused_unprivileged 'website checksum without its archive' \
  'pass the website archive as the fourth argument' \
  VEETBOT_EXPECTED_RELEASE_ID="$VALID_RELEASE_ID" "$VALID_CONFIG" '' '' '' "$WEBSITE_CHECKSUM"
expect_refused_unprivileged 'website without a release identity' \
  'VEETBOT_EXPECTED_RELEASE_ID is required when publishing the website' \
  "$VALID_CONFIG" '' '' "$WEBSITE_ARCHIVE" "$WEBSITE_CHECKSUM"
expect_refused_unprivileged 'deployment root without its shared directory' \
  "deployment shared directory does not exist: $TEST_ROOT/opt/absent/shared" \
  VEETBOT_ROOT="$TEST_ROOT/opt/absent" "$VALID_CONFIG"
[[ ! -e "$TEST_ROOT/opt/absent" ]]

# A deployment that names a release needs the active application release to
# compare with; without one it stops under the lock, before touching Nginx.
expect_refused_unprivileged 'release-bound deployment before any application release' \
  "active release identity is missing: $DEPLOY_ROOT/current/.release.env" \
  VEETBOT_EXPECTED_RELEASE_ID="$VALID_RELEASE_ID" "$VALID_CONFIG"

# Another deployment holds the lock: this one waits its budget and gives up
# without having changed anything.
"$GNU_FLOCK" "$DEPLOY_ROOT/shared/deploy.lock" sleep 4 &
lock_holder=$!
for _ in $(seq 1 100); do
  if ! "$GNU_FLOCK" -n "$DEPLOY_ROOT/shared/deploy.lock" true 2>/dev/null; then
    break
  fi
  sleep 0.05
done
expect_refused_unprivileged 'deployment behind a held lock' \
  'timed out waiting for the deployment lock' \
  VEETBOT_DEPLOY_LOCK_WAIT_SECS=1 "$VALID_CONFIG"
wait "$lock_holder"

printf 'server { return 204; }\n' >"$SOURCE_CONFIG"
run_deploy
cmp -s "$SOURCE_CONFIG" "$AVAILABLE"
[[ "$(readlink "$ENABLED")" == "$AVAILABLE" ]]
grep -Fq 'nginx -t' "$LOG_FILE"
grep -Fq 'systemctl reload nginx' "$LOG_FILE"

# An unchanged configuration is neither reinstalled nor reloaded: the host's
# Nginx also serves other applications, and every reload restarts them.
: >"$LOG_FILE"
run_deploy >"$TEST_ROOT/unchanged.out"
if grep -Eq 'install -m 0644|nginx -t|systemctl reload' "$LOG_FILE"; then
  printf 'unchanged Nginx configuration was reinstalled or reloaded\n' >&2
  exit 1
fi
grep -Fqx 'Nginx configuration unchanged; reload skipped.' "$TEST_ROOT/unchanged.out"

# An identical file that is no longer enabled still needs activation.
rm -f -- "$ENABLED"
: >"$LOG_FILE"
run_deploy >/dev/null
[[ "$(readlink "$ENABLED")" == "$AVAILABLE" ]]
grep -Fq 'systemctl reload nginx' "$LOG_FILE"

# Before the first application release there is no release identity: the
# optional webhook routes are omitted rather than failing the deployment.
printf '%s\n' \
  'server {' \
  '  # VEETBOT_WHATSAPP_ROUTE_BEGIN' \
  '  location = /webhooks/whatsapp { proxy_pass http://127.0.0.1:8002; }' \
  '  # VEETBOT_WHATSAPP_ROUTE_END' \
  '  # VEETBOT_CALL_ROUTE_BEGIN' \
  '  location = /webhooks/bland { proxy_pass http://127.0.0.1:8003; }' \
  '  # VEETBOT_CALL_ROUTE_END' \
  '}' >"$TEST_ROOT/first-host.conf"
[[ ! -e "$DEPLOY_ROOT/current" ]]
run_deploy "$TEST_ROOT/first-host.conf" >"$TEST_ROOT/first-host.out" 2>&1 || {
  cat "$TEST_ROOT/first-host.out" >&2
  printf 'Nginx deployment before the first application release failed\n' >&2
  exit 1
}
if grep -Fq '/webhooks/' "$AVAILABLE"; then
  printf 'Nginx deployment without a release retained a webhook route\n' >&2
  exit 1
fi

mkdir -p "$DEPLOY_ROOT/releases/20260810-152233-abcdef0"
printf '%s\n' \
  'VEETBOT_RELEASE_ID=20260810-152233-abcdef0' \
  'AGENT_SURFACE_WHATSAPP_ENABLED=0' \
  >"$DEPLOY_ROOT/releases/20260810-152233-abcdef0/.release.env"
ln -s "$DEPLOY_ROOT/releases/20260810-152233-abcdef0" "$DEPLOY_ROOT/current"
printf '%s\n' \
  'server {' \
  '  # VEETBOT_WHATSAPP_ROUTE_BEGIN' \
  '  location = /webhooks/whatsapp { proxy_pass http://127.0.0.1:8002; }' \
  '  # VEETBOT_WHATSAPP_ROUTE_END' \
  '}' >"$SURFACE_CONFIG"
VEETBOT_EXPECTED_RELEASE_ID=20260810-152233-abcdef0 run_deploy "$SURFACE_CONFIG"
if grep -Fq 'location = /webhooks/whatsapp' "$AVAILABLE"; then
  printf 'default-off Nginx deployment unexpectedly retained the WhatsApp route\n' >&2
  exit 1
fi
printf '%s\n' \
  'VEETBOT_RELEASE_ID=20260810-152233-abcdef0' \
  'AGENT_SURFACE_WHATSAPP_ENABLED=1' \
  >"$DEPLOY_ROOT/releases/20260810-152233-abcdef0/.release.env"
# The repository file is unchanged, but the rendered route set is not.
: >"$LOG_FILE"
VEETBOT_EXPECTED_RELEASE_ID=20260810-152233-abcdef0 run_deploy "$SURFACE_CONFIG"
grep -Fq 'location = /webhooks/whatsapp' "$AVAILABLE"
grep -Fq 'systemctl reload nginx' "$LOG_FILE"
CALL_CONFIG="$TEST_ROOT/call.conf"
printf '%s\n' 'server {' '  # VEETBOT_CALL_ROUTE_BEGIN' \
  '  location = /webhooks/bland { proxy_pass http://127.0.0.1:8003; }' \
  '  # VEETBOT_CALL_ROUTE_END' '}' >"$CALL_CONFIG"
printf 'AGENT_CALL_INGRESS_ENABLED=0\n' >>"$DEPLOY_ROOT/current/.release.env"
VEETBOT_EXPECTED_RELEASE_ID=20260810-152233-abcdef0 run_deploy "$CALL_CONFIG"
if grep -Fq 'location = /webhooks/bland' "$AVAILABLE"; then
  printf 'default-off Nginx deployment unexpectedly retained the Bland route\n' >&2
  exit 1
fi
sed -i.bak 's/AGENT_CALL_INGRESS_ENABLED=0/AGENT_CALL_INGRESS_ENABLED=1/' "$DEPLOY_ROOT/current/.release.env"
VEETBOT_EXPECTED_RELEASE_ID=20260810-152233-abcdef0 run_deploy "$CALL_CONFIG"
grep -Fq 'location = /webhooks/bland' "$AVAILABLE"

# A release that exists must state each optional route exactly once, as 0 or 1,
# and the repository configuration must mark each route block exactly once.
# Every such refusal precedes the first privileged command and leaves no
# rendered candidate behind.
ACTIVE_RELEASE_ENV="$DEPLOY_ROOT/current/.release.env"
cp "$ACTIVE_RELEASE_ENV" "$TEST_ROOT/admitted-release.env"
BOTH_ROUTES_CONFIG="$TEST_ROOT/both-routes.conf"
cp "$TEST_ROOT/first-host.conf" "$BOTH_ROUTES_CONFIG"
expect_route_refusal() {
  local name="$1" message="$2" config="$3"
  expect_refused_unprivileged "$name" "$message" \
    VEETBOT_EXPECTED_RELEASE_ID=20260810-152233-abcdef0 "$config"
  if compgen -G "$config.*rendered.conf" >/dev/null; then
    printf '%s left a rendered configuration behind\n' "$name" >&2
    exit 1
  fi
  cp "$TEST_ROOT/admitted-release.env" "$ACTIVE_RELEASE_ENV"
}
grep -v '^AGENT_SURFACE_WHATSAPP_ENABLED=' "$TEST_ROOT/admitted-release.env" >"$ACTIVE_RELEASE_ENV"
expect_route_refusal 'release without a WhatsApp routing flag' \
  'active release has no singular WhatsApp routing flag' "$SURFACE_CONFIG"
printf 'AGENT_SURFACE_WHATSAPP_ENABLED=0\n' >>"$ACTIVE_RELEASE_ENV"
expect_route_refusal 'release with two WhatsApp routing flags' \
  'active release has no singular WhatsApp routing flag' "$SURFACE_CONFIG"
sed -i.bak 's/^AGENT_SURFACE_WHATSAPP_ENABLED=.*/AGENT_SURFACE_WHATSAPP_ENABLED=yes/' "$ACTIVE_RELEASE_ENV"
expect_route_refusal 'release with a non-binary WhatsApp routing flag' \
  'active release WhatsApp routing flag must be 0 or 1' "$SURFACE_CONFIG"
TWO_WHATSAPP_BLOCKS="$TEST_ROOT/two-whatsapp-blocks.conf"
cat "$SURFACE_CONFIG" "$SURFACE_CONFIG" >"$TWO_WHATSAPP_BLOCKS"
expect_route_refusal 'configuration with two WhatsApp route blocks' \
  'repository Nginx configuration must contain one WhatsApp route block' "$TWO_WHATSAPP_BLOCKS"
UNCLOSED_WHATSAPP_BLOCK="$TEST_ROOT/unclosed-whatsapp-block.conf"
grep -v 'VEETBOT_WHATSAPP_ROUTE_END' "$SURFACE_CONFIG" >"$UNCLOSED_WHATSAPP_BLOCK"
expect_route_refusal 'configuration with an unclosed WhatsApp route block' \
  'repository Nginx configuration must contain one WhatsApp route block' "$UNCLOSED_WHATSAPP_BLOCK"
grep -v '^AGENT_CALL_INGRESS_ENABLED=' "$TEST_ROOT/admitted-release.env" >"$ACTIVE_RELEASE_ENV"
expect_route_refusal 'release without a calling routing flag' \
  'active release has no singular calling routing flag' "$BOTH_ROUTES_CONFIG"
sed -i.bak 's/^AGENT_CALL_INGRESS_ENABLED=.*/AGENT_CALL_INGRESS_ENABLED=2/' "$ACTIVE_RELEASE_ENV"
expect_route_refusal 'release with a non-binary calling routing flag' \
  'active release calling routing flag must be 0 or 1' "$BOTH_ROUTES_CONFIG"
TWO_CALL_BLOCKS="$TEST_ROOT/two-call-blocks.conf"
cat "$CALL_CONFIG" "$CALL_CONFIG" >"$TWO_CALL_BLOCKS"
expect_route_refusal 'configuration with two calling route blocks' \
  'repository Nginx configuration must contain one calling route block' "$TWO_CALL_BLOCKS"
cmp -s "$TEST_ROOT/admitted-release.env" "$ACTIVE_RELEASE_ENV"

# A hand-made file or directory where a managed symlink belongs is never replaced.
enabled_target="$(readlink "$ENABLED")"
rm -f -- "$ENABLED"
printf 'hand-written site\n' >"$ENABLED"
expect_refused 'enabled site that is a regular file' \
  "refusing to replace a non-symlink enabled site: $ENABLED" "$CALL_CONFIG"
grep -Fqx 'hand-written site' "$ENABLED"
rm -f -- "$ENABLED"
ln -s "$enabled_target" "$ENABLED"
mkdir -p "$DOCS_ROOT/current"
expect_refused 'documentation pointer that is a directory' \
  "refusing to replace a non-symlink documentation release: $DOCS_ROOT/current" \
  VEETBOT_EXPECTED_RELEASE_ID=20260810-152233-abcdef0 \
  "$CALL_CONFIG" "$DOCS_ARCHIVE" "$DOCS_CHECKSUM"
rmdir "$DOCS_ROOT/current"
mkdir -p "$WEBSITE_ROOT/current"
expect_refused 'website pointer that is a directory' \
  "refusing to replace a non-symlink website release: $WEBSITE_ROOT/current" \
  VEETBOT_EXPECTED_RELEASE_ID=20260810-152233-abcdef0 \
  "$CALL_CONFIG" '' '' "$WEBSITE_ARCHIVE" "$WEBSITE_CHECKSUM"
rmdir "$WEBSITE_ROOT/current"
[[ ! -e "$DOCS_ROOT/releases" && ! -e "$WEBSITE_ROOT/releases" ]]

# The very first publication has no earlier release to return to: when Nginx
# rejects the candidate, both new pointers are removed instead of left behind.
printf 'server { return 599; }\n' >"$TEST_ROOT/rejected.conf"
rm -f -- "$FAIL_MARKER"
expect_refused 'first publication with a rejected configuration' \
  'nginx -t rejected the candidate; the previous configuration was restored' \
  VEETBOT_EXPECTED_RELEASE_ID=20260810-152233-abcdef0 VEETBOT_TEST_NGINX_FAIL_ONCE=1 \
  "$TEST_ROOT/rejected.conf" "$DOCS_ARCHIVE" "$DOCS_CHECKSUM" "$WEBSITE_ARCHIVE" "$WEBSITE_CHECKSUM"
rm -f -- "$FAIL_MARKER"
[[ ! -e "$DOCS_ROOT/current" && ! -L "$DOCS_ROOT/current" ]]
[[ ! -e "$WEBSITE_ROOT/current" && ! -L "$WEBSITE_ROOT/current" ]]
grep -Fq 'install -m 0644' "$LOG_FILE"
assert_no_reload() {
  if grep -Fq 'systemctl reload' "$LOG_FILE"; then
    printf '%s reloaded Nginx\n' "$1" >&2
    exit 1
  fi
}
assert_no_reload 'a candidate Nginx rejected'
[[ -z "$(find "$DOCS_ROOT" "$WEBSITE_ROOT" -maxdepth 1 \( -name '.staging-*' -o -name '.current-*' \))" ]]
VEETBOT_EXPECTED_RELEASE_ID=20260810-152233-abcdef0 run_deploy \
  "$SOURCE_CONFIG" "$DOCS_ARCHIVE" "$DOCS_CHECKSUM" \
  "$WEBSITE_ARCHIVE" "$WEBSITE_CHECKSUM"
[[ "$(readlink "$DOCS_ROOT/current")" == \
  "$DOCS_ROOT/releases/20260810-152233-abcdef0" ]]
cmp -s \
  "$DOCS_SOURCE/index.html" \
  "$DOCS_ROOT/releases/20260810-152233-abcdef0/index.html"
grep -Fqx \
  '20260810-152233-abcdef0' \
  "$DOCS_ROOT/releases/20260810-152233-abcdef0/release.txt"
[[ "$(readlink "$WEBSITE_ROOT/current")" == \
  "$WEBSITE_ROOT/releases/20260810-152233-abcdef0" ]]
cmp -s \
  "$WEBSITE_SOURCE/index.html" \
  "$WEBSITE_ROOT/releases/20260810-152233-abcdef0/index.html"
cmp -s \
  "$WEBSITE_SOURCE/privacy.html" \
  "$WEBSITE_ROOT/releases/20260810-152233-abcdef0/privacy.html"
cmp -s \
  "$WEBSITE_SOURCE/tos.html" \
  "$WEBSITE_ROOT/releases/20260810-152233-abcdef0/tos.html"
VEETBOT_EXPECTED_RELEASE_ID=20260810-152233-abcdef0 run_deploy \
  "$SOURCE_CONFIG" "$DOCS_ARCHIVE" "$DOCS_CHECKSUM" \
  "$WEBSITE_ARCHIVE" "$WEBSITE_CHECKSUM" >/dev/null

# A published release is immutable: different content under the same release
# identity is refused, and the release already published is left as it was.
CHANGED_DOCS_SOURCE="$TEST_ROOT/changed-docs-source"
CHANGED_WEBSITE_SOURCE="$TEST_ROOT/changed-website-source"
cp -R "$DOCS_SOURCE" "$CHANGED_DOCS_SOURCE"
cp -R "$WEBSITE_SOURCE" "$CHANGED_WEBSITE_SOURCE"
printf '<h1>Rewritten documentation</h1>\n' >"$CHANGED_DOCS_SOURCE/index.html"
printf '<h1>Rewritten website</h1>\n' >"$CHANGED_WEBSITE_SOURCE/index.html"
pack "$CHANGED_DOCS_SOURCE" "$TEST_ROOT/changed-docs.tar.gz"
pack "$CHANGED_WEBSITE_SOURCE" "$TEST_ROOT/changed-website.tar.gz"
expect_refused 'different documentation under a published release identity' \
  'existing documentation release is incomplete or has a different identity or checksum' \
  VEETBOT_EXPECTED_RELEASE_ID=20260810-152233-abcdef0 \
  "$SOURCE_CONFIG" "$TEST_ROOT/changed-docs.tar.gz" "$TEST_ROOT/changed-docs.tar.gz.sha256"
expect_refused 'a different website under a published release identity' \
  'existing website release is incomplete or has a different identity or checksum' \
  VEETBOT_EXPECTED_RELEASE_ID=20260810-152233-abcdef0 \
  "$SOURCE_CONFIG" '' '' "$TEST_ROOT/changed-website.tar.gz" "$TEST_ROOT/changed-website.tar.gz.sha256"
cmp -s "$DOCS_SOURCE/index.html" "$DOCS_ROOT/releases/20260810-152233-abcdef0/index.html"
cmp -s "$WEBSITE_SOURCE/index.html" "$WEBSITE_ROOT/releases/20260810-152233-abcdef0/index.html"

# The checksum file is one line: a lowercase SHA-256 digest and this archive's name.
digest_of() {
  "$GNU_SHA256SUM" "$1" | awk '{print $1}'
}
strict_checksum() {
  local label="$1" archive="$2" checksum="$TEST_ROOT/strict-$1.sha256"
  local digest name
  shift 2
  digest="$(digest_of "$archive")"
  name="$(basename "$archive")"
  printf '%s  %s\n%s  %s\n' "$digest" "$name" "$digest" "$name" >"$checksum"
  expect_refused "$label checksum with two entries" \
    "$label checksum must contain exactly one entry" \
    VEETBOT_EXPECTED_RELEASE_ID=20260810-152233-abcdef0 "$@" "$checksum"
  printf '%s  %s\n' "$(tr '[:lower:]' '[:upper:]' <<<"$digest")" "$name" >"$checksum"
  expect_refused "$label checksum in upper case" \
    "$label checksum must contain a lowercase SHA-256 digest" \
    VEETBOT_EXPECTED_RELEASE_ID=20260810-152233-abcdef0 "$@" "$checksum"
  printf '%s  %s\n' "${digest:0:40}" "$name" >"$checksum"
  expect_refused "$label checksum with a shorter digest" \
    "$label checksum must contain a lowercase SHA-256 digest" \
    VEETBOT_EXPECTED_RELEASE_ID=20260810-152233-abcdef0 "$@" "$checksum"
  printf '%s  other-%s\n' "$digest" "$name" >"$checksum"
  expect_refused "$label checksum for another archive" \
    "$label checksum must name exactly $name" \
    VEETBOT_EXPECTED_RELEASE_ID=20260810-152233-abcdef0 "$@" "$checksum"
  printf '%s  %s extra\n' "$digest" "$name" >"$checksum"
  expect_refused "$label checksum with a trailing field" \
    "$label checksum must name exactly $name" \
    VEETBOT_EXPECTED_RELEASE_ID=20260810-152233-abcdef0 "$@" "$checksum"
}
strict_checksum documentation "$DOCS_ARCHIVE" "$SOURCE_CONFIG" "$DOCS_ARCHIVE"
strict_checksum website "$WEBSITE_ARCHIVE" "$SOURCE_CONFIG" '' '' "$WEBSITE_ARCHIVE"

printf 'server { return 418; }\n' >"$SOURCE_CONFIG"
if VEETBOT_EXPECTED_RELEASE_ID=20260810-152244-bcdef01 run_deploy \
  "$SOURCE_CONFIG" "$DOCS_ARCHIVE" "$DOCS_CHECKSUM" >"$TEST_ROOT/stale.out"; then
  printf 'stale Nginx deployment unexpectedly reported publication\n' >&2
  exit 1
else
  stale_status=$?
fi
[[ "$stale_status" == 3 ]] || {
  printf 'stale Nginx deployment returned status %s, expected 3\n' \
    "$stale_status" >&2
  exit 1
}
grep -Fq 'Skipping stale Nginx deployment' "$TEST_ROOT/stale.out"
grep -Fq 'return 204' "$AVAILABLE"
[[ "$(readlink "$DOCS_ROOT/current")" == \
  "$DOCS_ROOT/releases/20260810-152233-abcdef0" ]]

next_release_id=20260810-152244-bcdef01
mkdir -p "$DEPLOY_ROOT/releases/$next_release_id"
printf 'VEETBOT_RELEASE_ID=%s\n' "$next_release_id" \
  >"$DEPLOY_ROOT/releases/$next_release_id/.release.env"
ln -sfn "$DEPLOY_ROOT/releases/$next_release_id" "$DEPLOY_ROOT/current"

MISMATCHED_CHECKSUM="$TEST_ROOT/mismatched-checksum.sha256"
printf '%064d  %s\n' 0 "$(basename "$DOCS_ARCHIVE")" >"$MISMATCHED_CHECKSUM"
if VEETBOT_EXPECTED_RELEASE_ID="$next_release_id" run_deploy \
  "$SOURCE_CONFIG" "$DOCS_ARCHIVE" "$MISMATCHED_CHECKSUM" \
  >"$TEST_ROOT/mismatched-checksum.out" 2>&1; then
  printf 'documentation archive with a mismatched checksum unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fqx \
  'nginx deployment failed: documentation archive checksum verification failed' \
  "$TEST_ROOT/mismatched-checksum.out"
[[ "$(readlink "$DOCS_ROOT/current")" == \
  "$DOCS_ROOT/releases/20260810-152233-abcdef0" ]]

MISSING_RELEASE_DOCS_SOURCE="$TEST_ROOT/missing-release-docs-source"
MISSING_RELEASE_DOCS_ARCHIVE="$TEST_ROOT/missing-release-docs.tar.gz"
MISSING_RELEASE_DOCS_CHECKSUM="$MISSING_RELEASE_DOCS_ARCHIVE.sha256"
mkdir -p "$MISSING_RELEASE_DOCS_SOURCE"
printf '<h1>Missing release identity</h1>\n' \
  >"$MISSING_RELEASE_DOCS_SOURCE/index.html"
tar -czf "$MISSING_RELEASE_DOCS_ARCHIVE" -C "$MISSING_RELEASE_DOCS_SOURCE" .
(
  cd "$(dirname "$MISSING_RELEASE_DOCS_ARCHIVE")"
  sha256sum "$(basename "$MISSING_RELEASE_DOCS_ARCHIVE")" \
    >"$(basename "$MISSING_RELEASE_DOCS_CHECKSUM")"
)
if VEETBOT_EXPECTED_RELEASE_ID="$next_release_id" run_deploy \
  "$SOURCE_CONFIG" "$MISSING_RELEASE_DOCS_ARCHIVE" \
  "$MISSING_RELEASE_DOCS_CHECKSUM" >"$TEST_ROOT/missing-release.out" 2>&1; then
  printf 'documentation archive without release.txt unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fqx \
  'nginx deployment failed: documentation archive release.txt does not match expected release' \
  "$TEST_ROOT/missing-release.out"
[[ "$(readlink "$DOCS_ROOT/current")" == \
  "$DOCS_ROOT/releases/20260810-152233-abcdef0" ]]

MISMATCHED_RELEASE_DOCS_SOURCE="$TEST_ROOT/mismatched-release-docs-source"
MISMATCHED_RELEASE_DOCS_ARCHIVE="$TEST_ROOT/mismatched-release-docs.tar.gz"
MISMATCHED_RELEASE_DOCS_CHECKSUM="$MISMATCHED_RELEASE_DOCS_ARCHIVE.sha256"
mkdir -p "$MISMATCHED_RELEASE_DOCS_SOURCE"
printf '<h1>Mismatched release identity</h1>\n' \
  >"$MISMATCHED_RELEASE_DOCS_SOURCE/index.html"
printf '20260810-152255-cdef012\n' \
  >"$MISMATCHED_RELEASE_DOCS_SOURCE/release.txt"
tar -czf "$MISMATCHED_RELEASE_DOCS_ARCHIVE" \
  -C "$MISMATCHED_RELEASE_DOCS_SOURCE" .
(
  cd "$(dirname "$MISMATCHED_RELEASE_DOCS_ARCHIVE")"
  sha256sum "$(basename "$MISMATCHED_RELEASE_DOCS_ARCHIVE")" \
    >"$(basename "$MISMATCHED_RELEASE_DOCS_CHECKSUM")"
)
if VEETBOT_EXPECTED_RELEASE_ID="$next_release_id" run_deploy \
  "$SOURCE_CONFIG" "$MISMATCHED_RELEASE_DOCS_ARCHIVE" \
  "$MISMATCHED_RELEASE_DOCS_CHECKSUM" >"$TEST_ROOT/mismatched-release.out" 2>&1; then
  printf 'documentation archive with mismatched release.txt unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fqx \
  'nginx deployment failed: documentation archive release.txt does not match expected release' \
  "$TEST_ROOT/mismatched-release.out"
[[ "$(readlink "$DOCS_ROOT/current")" == \
  "$DOCS_ROOT/releases/20260810-152233-abcdef0" ]]

UNSAFE_DOCS_SOURCE="$TEST_ROOT/unsafe-docs-source"
UNSAFE_DOCS_ARCHIVE="$TEST_ROOT/unsafe-docs.tar.gz"
UNSAFE_DOCS_CHECKSUM="$UNSAFE_DOCS_ARCHIVE.sha256"
mkdir -p "$UNSAFE_DOCS_SOURCE"
printf '<h1>Unsafe documentation</h1>\n' >"$UNSAFE_DOCS_SOURCE/index.html"
ln -s /etc/passwd "$UNSAFE_DOCS_SOURCE/external-link"
tar -czf "$UNSAFE_DOCS_ARCHIVE" -C "$UNSAFE_DOCS_SOURCE" .
(
  cd "$(dirname "$UNSAFE_DOCS_ARCHIVE")"
  sha256sum "$(basename "$UNSAFE_DOCS_ARCHIVE")" \
    >"$(basename "$UNSAFE_DOCS_CHECKSUM")"
)
if VEETBOT_EXPECTED_RELEASE_ID="$next_release_id" run_deploy \
  "$SOURCE_CONFIG" "$UNSAFE_DOCS_ARCHIVE" "$UNSAFE_DOCS_CHECKSUM" \
  >"$TEST_ROOT/unsafe-docs.out" 2>&1; then
  printf 'documentation archive with a symlink unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fqx \
  'nginx deployment failed: documentation archive contains a non-file entry' \
  "$TEST_ROOT/unsafe-docs.out"
[[ "$(readlink "$DOCS_ROOT/current")" == \
  "$DOCS_ROOT/releases/20260810-152233-abcdef0" ]]

ABSOLUTE_DOCS_SOURCE="$TEST_ROOT/absolute-entry"
ABSOLUTE_DOCS_ARCHIVE="$TEST_ROOT/absolute-docs.tar.gz"
ABSOLUTE_DOCS_CHECKSUM="$ABSOLUTE_DOCS_ARCHIVE.sha256"
printf 'absolute archive entry\n' >"$ABSOLUTE_DOCS_SOURCE"
tar -czPf "$ABSOLUTE_DOCS_ARCHIVE" "$ABSOLUTE_DOCS_SOURCE"
(
  cd "$(dirname "$ABSOLUTE_DOCS_ARCHIVE")"
  sha256sum "$(basename "$ABSOLUTE_DOCS_ARCHIVE")" \
    >"$(basename "$ABSOLUTE_DOCS_CHECKSUM")"
)
if VEETBOT_EXPECTED_RELEASE_ID="$next_release_id" run_deploy \
  "$SOURCE_CONFIG" "$ABSOLUTE_DOCS_ARCHIVE" "$ABSOLUTE_DOCS_CHECKSUM" \
  >"$TEST_ROOT/absolute-docs.out" 2>&1; then
  printf 'documentation archive with an absolute path unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fq \
  'nginx deployment failed: documentation archive contains an unsafe path:' \
  "$TEST_ROOT/absolute-docs.out"
[[ "$(readlink "$DOCS_ROOT/current")" == \
  "$DOCS_ROOT/releases/20260810-152233-abcdef0" ]]

PARENT_DOCS_SOURCE="$TEST_ROOT/parent-entry"
PARENT_DOCS_WORK="$TEST_ROOT/parent-docs-work"
PARENT_DOCS_ARCHIVE="$TEST_ROOT/parent-docs.tar.gz"
PARENT_DOCS_CHECKSUM="$PARENT_DOCS_ARCHIVE.sha256"
printf 'parent archive entry\n' >"$PARENT_DOCS_SOURCE"
mkdir -p "$PARENT_DOCS_WORK"
(
  cd "$PARENT_DOCS_WORK"
  tar -czPf "$PARENT_DOCS_ARCHIVE" ../parent-entry
)
(
  cd "$(dirname "$PARENT_DOCS_ARCHIVE")"
  sha256sum "$(basename "$PARENT_DOCS_ARCHIVE")" \
    >"$(basename "$PARENT_DOCS_CHECKSUM")"
)
if VEETBOT_EXPECTED_RELEASE_ID="$next_release_id" run_deploy \
  "$SOURCE_CONFIG" "$PARENT_DOCS_ARCHIVE" "$PARENT_DOCS_CHECKSUM" \
  >"$TEST_ROOT/parent-docs.out" 2>&1; then
  printf 'documentation archive with a parent path unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fq \
  'nginx deployment failed: documentation archive contains an unsafe path:' \
  "$TEST_ROOT/parent-docs.out"
[[ "$(readlink "$DOCS_ROOT/current")" == \
  "$DOCS_ROOT/releases/20260810-152233-abcdef0" ]]

NEXT_DOCS_SOURCE="$TEST_ROOT/next-docs-source"
NEXT_DOCS_ARCHIVE="$TEST_ROOT/next-docs.tar.gz"
NEXT_DOCS_CHECKSUM="$NEXT_DOCS_ARCHIVE.sha256"
mkdir -p "$NEXT_DOCS_SOURCE"
printf '<h1>Next documentation</h1>\n' >"$NEXT_DOCS_SOURCE/index.html"
printf '%s\n' "$next_release_id" >"$NEXT_DOCS_SOURCE/release.txt"
tar -czf "$NEXT_DOCS_ARCHIVE" -C "$NEXT_DOCS_SOURCE" .
(
  cd "$(dirname "$NEXT_DOCS_ARCHIVE")"
  sha256sum "$(basename "$NEXT_DOCS_ARCHIVE")" \
    >"$(basename "$NEXT_DOCS_CHECKSUM")"
)
NEXT_WEBSITE_SOURCE="$TEST_ROOT/next-website-source"
NEXT_WEBSITE_ARCHIVE="$TEST_ROOT/next-website.tar.gz"
NEXT_WEBSITE_CHECKSUM="$NEXT_WEBSITE_ARCHIVE.sha256"
mkdir -p "$NEXT_WEBSITE_SOURCE"
printf '<h1>Next website</h1>\n' >"$NEXT_WEBSITE_SOURCE/index.html"
printf '<h1>Next privacy policy</h1>\n' >"$NEXT_WEBSITE_SOURCE/privacy.html"
printf '<h1>Next terms</h1>\n' >"$NEXT_WEBSITE_SOURCE/tos.html"
printf '%s\n' "$next_release_id" >"$NEXT_WEBSITE_SOURCE/release.txt"
tar -czf "$NEXT_WEBSITE_ARCHIVE" -C "$NEXT_WEBSITE_SOURCE" .
(
  cd "$(dirname "$NEXT_WEBSITE_ARCHIVE")"
  sha256sum "$(basename "$NEXT_WEBSITE_ARCHIVE")" \
    >"$(basename "$NEXT_WEBSITE_CHECKSUM")"
)

MISSING_PAGE_WEBSITE_SOURCE="$TEST_ROOT/missing-page-website-source"
MISSING_PAGE_WEBSITE_ARCHIVE="$TEST_ROOT/missing-page-website.tar.gz"
MISSING_PAGE_WEBSITE_CHECKSUM="$MISSING_PAGE_WEBSITE_ARCHIVE.sha256"
mkdir -p "$MISSING_PAGE_WEBSITE_SOURCE"
printf '<h1>Incomplete website</h1>\n' >"$MISSING_PAGE_WEBSITE_SOURCE/index.html"
printf '<h1>Privacy policy</h1>\n' >"$MISSING_PAGE_WEBSITE_SOURCE/privacy.html"
printf '%s\n' "$next_release_id" >"$MISSING_PAGE_WEBSITE_SOURCE/release.txt"
tar -czf "$MISSING_PAGE_WEBSITE_ARCHIVE" -C "$MISSING_PAGE_WEBSITE_SOURCE" .
(
  cd "$(dirname "$MISSING_PAGE_WEBSITE_ARCHIVE")"
  sha256sum "$(basename "$MISSING_PAGE_WEBSITE_ARCHIVE")" \
    >"$(basename "$MISSING_PAGE_WEBSITE_CHECKSUM")"
)
if VEETBOT_EXPECTED_RELEASE_ID="$next_release_id" run_deploy \
  "$SOURCE_CONFIG" "" "" "$MISSING_PAGE_WEBSITE_ARCHIVE" \
  "$MISSING_PAGE_WEBSITE_CHECKSUM" >"$TEST_ROOT/missing-page-website.out" 2>&1; then
  printf 'website archive without tos.html unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fqx \
  'nginx deployment failed: website archive does not contain tos.html' \
  "$TEST_ROOT/missing-page-website.out"
[[ "$(readlink "$WEBSITE_ROOT/current")" == \
  "$WEBSITE_ROOT/releases/20260810-152233-abcdef0" ]]

# The website archive is verified as strictly as the documentation archive:
# its checksum, its member paths and types, its pages and its release identity.
refuse_website() {
  local name="$1" message="$2" archive="$3" checksum="${4:-$3.sha256}"
  expect_refused "$name" "$message" VEETBOT_EXPECTED_RELEASE_ID="$next_release_id" \
    "$SOURCE_CONFIG" '' '' "$archive" "$checksum"
  if [[ -e "$WEBSITE_ROOT/releases/$next_release_id" ]]; then
    printf '%s left a website release behind\n' "$name" >&2
    exit 1
  fi
  [[ -z "$(find "$WEBSITE_ROOT" -maxdepth 1 \( -name '.staging-*' -o -name '.current-*' \))" ]]
}
website_variant() {
  local directory="$TEST_ROOT/website-variant-$1"
  rm -rf -- "$directory"
  cp -R "$NEXT_WEBSITE_SOURCE" "$directory"
  printf '%s\n' "$directory"
}
printf '%064d  %s\n' 0 "$(basename "$NEXT_WEBSITE_ARCHIVE")" >"$TEST_ROOT/mismatched-website.sha256"
refuse_website 'website archive with a mismatched checksum' \
  'website archive checksum verification failed' \
  "$NEXT_WEBSITE_ARCHIVE" "$TEST_ROOT/mismatched-website.sha256"
variant="$(website_variant symlink)"
ln -s /etc/passwd "$variant/external-link"
pack "$variant" "$TEST_ROOT/symlink-website.tar.gz"
refuse_website 'website archive with a symlink' \
  'website archive contains a non-file entry' "$TEST_ROOT/symlink-website.tar.gz"
variant="$(website_variant no-index)"
rm -f -- "$variant/index.html"
pack "$variant" "$TEST_ROOT/no-index-website.tar.gz"
refuse_website 'website archive without index.html' \
  'website archive does not contain index.html' "$TEST_ROOT/no-index-website.tar.gz"
variant="$(website_variant no-privacy)"
rm -f -- "$variant/privacy.html"
pack "$variant" "$TEST_ROOT/no-privacy-website.tar.gz"
refuse_website 'website archive without privacy.html' \
  'website archive does not contain privacy.html' "$TEST_ROOT/no-privacy-website.tar.gz"
variant="$(website_variant no-release)"
rm -f -- "$variant/release.txt"
pack "$variant" "$TEST_ROOT/no-release-website.tar.gz"
refuse_website 'website archive without release.txt' \
  'website archive release.txt does not match expected release' "$TEST_ROOT/no-release-website.tar.gz"
variant="$(website_variant other-release)"
printf '20260810-152255-cdef012\n' >"$variant/release.txt"
pack "$variant" "$TEST_ROOT/other-release-website.tar.gz"
refuse_website 'website archive for another release' \
  'website archive release.txt does not match expected release' "$TEST_ROOT/other-release-website.tar.gz"
variant="$(website_variant two-line-release)"
printf '%s\n%s\n' "$next_release_id" "$next_release_id" >"$variant/release.txt"
pack "$variant" "$TEST_ROOT/two-line-release-website.tar.gz"
refuse_website 'website archive whose release.txt has two lines' \
  'website archive release.txt does not match expected release' \
  "$TEST_ROOT/two-line-release-website.tar.gz"
(
  cd "$PARENT_DOCS_WORK"
  tar -czPf "$TEST_ROOT/parent-website.tar.gz" ../parent-entry
)
(
  cd "$TEST_ROOT"
  sha256sum parent-website.tar.gz >parent-website.tar.gz.sha256
)
if VEETBOT_EXPECTED_RELEASE_ID="$next_release_id" run_deploy \
  "$SOURCE_CONFIG" '' '' "$TEST_ROOT/parent-website.tar.gz" \
  "$TEST_ROOT/parent-website.tar.gz.sha256" >"$TEST_ROOT/parent-website.out" 2>&1; then
  printf 'website archive with a parent path unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fq \
  'nginx deployment failed: website archive contains an unsafe path:' \
  "$TEST_ROOT/parent-website.out"
[[ "$(readlink "$WEBSITE_ROOT/current")" == \
  "$WEBSITE_ROOT/releases/20260810-152233-abcdef0" ]]
[[ ! -e "$WEBSITE_ROOT/parent-entry" ]]

printf 'server { return 200; }\n' >"$AVAILABLE"
printf 'server { return 503; }\n' >"$SOURCE_CONFIG"
rm -f -- "$FAIL_MARKER"
if VEETBOT_EXPECTED_RELEASE_ID="$next_release_id" \
  VEETBOT_TEST_NGINX_FAIL_ONCE=1 run_deploy \
    "$SOURCE_CONFIG" "$NEXT_DOCS_ARCHIVE" "$NEXT_DOCS_CHECKSUM" \
    "$NEXT_WEBSITE_ARCHIVE" "$NEXT_WEBSITE_CHECKSUM" \
    >/dev/null 2>&1; then
  printf 'failed Nginx validation published documentation unexpectedly\n' >&2
  exit 1
fi
grep -Fq 'return 200' "$AVAILABLE"
[[ "$(readlink "$DOCS_ROOT/current")" == \
  "$DOCS_ROOT/releases/20260810-152233-abcdef0" ]]
[[ "$(readlink "$WEBSITE_ROOT/current")" == \
  "$WEBSITE_ROOT/releases/20260810-152233-abcdef0" ]]

printf 'server { return 200; }\n' >"$AVAILABLE"
printf 'server { return 503; }\n' >"$SOURCE_CONFIG"
rm -f -- "$SYSTEMCTL_FAIL_MARKER"
if VEETBOT_EXPECTED_RELEASE_ID="$next_release_id" \
  VEETBOT_TEST_SYSTEMCTL_FAIL_ONCE=1 run_deploy \
    "$SOURCE_CONFIG" "$NEXT_DOCS_ARCHIVE" "$NEXT_DOCS_CHECKSUM" \
    "$NEXT_WEBSITE_ARCHIVE" "$NEXT_WEBSITE_CHECKSUM" \
    >/dev/null 2>&1; then
  printf 'failed Nginx reload published documentation unexpectedly\n' >&2
  exit 1
fi
grep -Fq 'return 200' "$AVAILABLE"
[[ "$(readlink "$DOCS_ROOT/current")" == \
  "$DOCS_ROOT/releases/20260810-152233-abcdef0" ]]
[[ "$(readlink "$WEBSITE_ROOT/current")" == \
  "$WEBSITE_ROOT/releases/20260810-152233-abcdef0" ]]

printf 'server { return 200; }\n' >"$AVAILABLE"
printf 'server { return 503; }\n' >"$SOURCE_CONFIG"
rm -f -- "$FAIL_MARKER"
if VEETBOT_TEST_NGINX_FAIL_ONCE=1 run_deploy >/dev/null 2>&1; then
  printf 'invalid Nginx candidate unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fq 'return 200' "$AVAILABLE"
[[ "$(find "$BACKUPS" -type f | wc -l | tr -d ' ')" -ge 1 ]]

printf 'server { return 201; }\n' >"$AVAILABLE"
printf 'server { return 502; }\n' >"$SOURCE_CONFIG"
rm -f -- "$SYSTEMCTL_FAIL_MARKER"
if VEETBOT_TEST_SYSTEMCTL_FAIL_ONCE=1 run_deploy >/dev/null 2>&1; then
  printf 'failed Nginx reload unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fq 'return 201' "$AVAILABLE"

printf 'server { return 202; }\n' >"$AVAILABLE"
printf 'server { return 504; }\n' >"$SOURCE_CONFIG"
rm -f -- "$INSTALL_FAIL_MARKER"
if VEETBOT_TEST_INSTALL_FAIL_ONCE=1 run_deploy >/dev/null 2>&1; then
  printf 'failed Nginx candidate install unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fq 'return 202' "$AVAILABLE"
[[ "$(readlink "$ENABLED")" == "$AVAILABLE" ]]

printf 'server { return 203; }\n' >"$AVAILABLE"
printf 'server { return 505; }\n' >"$SOURCE_CONFIG"
rm -f -- "$SYMLINK_FAIL_MARKER"
if VEETBOT_TEST_SYMLINK_FAIL_ONCE=1 run_deploy >/dev/null 2>&1; then
  printf 'failed Nginx symlink activation unexpectedly succeeded\n' >&2
  exit 1
fi
grep -Fq 'return 203' "$AVAILABLE"
[[ "$(readlink "$ENABLED")" == "$AVAILABLE" ]]

publish_retained_docs_release() {
  local release_id="$1"
  local application_release="$DEPLOY_ROOT/releases/$release_id"
  local docs_source="$TEST_ROOT/retained-$release_id-source"
  local docs_archive="$TEST_ROOT/retained-$release_id.tar.gz"
  local docs_checksum="$docs_archive.sha256"

  mkdir -p "$application_release" "$docs_source"
  printf 'VEETBOT_RELEASE_ID=%s\n' "$release_id" \
    >"$application_release/.release.env"
  ln -sfn "$application_release" "$DEPLOY_ROOT/current"
  printf '<h1>Retained documentation %s</h1>\n' "$release_id" \
    >"$docs_source/index.html"
  printf '%s\n' "$release_id" >"$docs_source/release.txt"
  tar -czf "$docs_archive" -C "$docs_source" .
  (
    cd "$(dirname "$docs_archive")"
    sha256sum "$(basename "$docs_archive")" >"$(basename "$docs_checksum")"
  )
  VEETBOT_EXPECTED_RELEASE_ID="$release_id" \
    VEETBOT_KEEP_DOCS_RELEASES=2 \
    run_deploy "$SOURCE_CONFIG" "$docs_archive" "$docs_checksum" >/dev/null
}

first_retained_release=20260810-152300-1111111
rollback_retained_release=20260810-152301-2222222
current_retained_release=20260810-152302-3333333
publish_retained_docs_release "$first_retained_release"
publish_retained_docs_release "$rollback_retained_release"
# Documentation publishes through its symlink; an unchanged configuration
# needs no reload for Nginx to serve the new release.
: >"$LOG_FILE"
publish_retained_docs_release "$current_retained_release"
if grep -Fq 'systemctl reload' "$LOG_FILE"; then
  printf 'documentation publish reloaded an unchanged Nginx configuration\n' >&2
  exit 1
fi
[[ "$(readlink "$DOCS_ROOT/current")" == \
  "$DOCS_ROOT/releases/$current_retained_release" ]]
[[ -d "$DOCS_ROOT/releases/$current_retained_release" ]]
[[ -d "$DOCS_ROOT/releases/$rollback_retained_release" ]]
[[ ! -e "$DOCS_ROOT/releases/$first_retained_release" ]]
[[ ! -e "$DOCS_ROOT/releases/20260810-152233-abcdef0" ]]
[[ "$(find "$DOCS_ROOT/releases" -mindepth 1 -maxdepth 1 -type d | wc -l | tr -d ' ')" \
  == 2 ]]

# Website releases are retained like documentation releases: the newest, the
# one before it for rollback, and never fewer than the release being served.
publish_retained_website_release() {
  local release_id="$1"
  local application_release="$DEPLOY_ROOT/releases/$release_id"
  local website_source="$TEST_ROOT/retained-website-$release_id-source"
  local website_archive="$TEST_ROOT/retained-website-$release_id.tar.gz"

  mkdir -p "$application_release"
  printf 'VEETBOT_RELEASE_ID=%s\n' "$release_id" >"$application_release/.release.env"
  ln -sfn "$application_release" "$DEPLOY_ROOT/current"
  cp -R "$WEBSITE_SOURCE" "$website_source"
  printf '<h1>Retained website %s</h1>\n' "$release_id" >"$website_source/index.html"
  printf '%s\n' "$release_id" >"$website_source/release.txt"
  pack "$website_source" "$website_archive"
  VEETBOT_EXPECTED_RELEASE_ID="$release_id" \
    VEETBOT_KEEP_WEBSITE_RELEASES=2 \
    run_deploy "$SOURCE_CONFIG" '' '' "$website_archive" "$website_archive.sha256" \
    >"$TEST_ROOT/retained-website.out"
}

first_retained_website=20260810-152400-4444444
rollback_retained_website=20260810-152401-5555555
current_retained_website=20260810-152402-6666666
publish_retained_website_release "$first_retained_website"
publish_retained_website_release "$rollback_retained_website"
: >"$LOG_FILE"
publish_retained_website_release "$current_retained_website"
if grep -Fq 'systemctl reload' "$LOG_FILE"; then
  printf 'website publish reloaded an unchanged Nginx configuration\n' >&2
  exit 1
fi
grep -Fqx "Website release published: $WEBSITE_ROOT/releases/$current_retained_website" \
  "$TEST_ROOT/retained-website.out"
grep -Eq '^Pruned [1-9][0-9]* superseded website release\(s\)\.$' "$TEST_ROOT/retained-website.out"
[[ "$(readlink "$WEBSITE_ROOT/current")" == \
  "$WEBSITE_ROOT/releases/$current_retained_website" ]]
grep -Fqx "<h1>Retained website $current_retained_website</h1>" "$WEBSITE_ROOT/current/index.html"
[[ -d "$WEBSITE_ROOT/releases/$rollback_retained_website" ]]
[[ ! -e "$WEBSITE_ROOT/releases/$first_retained_website" ]]
[[ ! -e "$WEBSITE_ROOT/releases/20260810-152233-abcdef0" ]]
[[ "$(find "$WEBSITE_ROOT/releases" -mindepth 1 -maxdepth 1 -type d | wc -l | tr -d ' ')" \
  == 2 ]]
# Publishing the website alone leaves the documentation releases as they were.
[[ "$(readlink "$DOCS_ROOT/current")" == \
  "$DOCS_ROOT/releases/$current_retained_release" ]]
[[ "$(find "$DOCS_ROOT/releases" -mindepth 1 -maxdepth 1 -type d | wc -l | tr -d ' ')" \
  == 2 ]]

printf 'nginx deployment script tests passed\n'
