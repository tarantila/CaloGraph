#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

repo_root=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
test_root=$(mktemp -d)
cleanup() {
  local status=$?
  trap - EXIT
  rm -rf -- "$test_root"
  exit "$status"
}
trap cleanup EXIT

fail() {
  printf 'Update-containers test failed: %s\n' "$1" >&2
  exit 1
}

setup_case() {
  CASE_ROOT="$test_root/$1"
  CASE_PROJECT="$CASE_ROOT/project"
  CASE_BIN="$CASE_ROOT/bin"
  CASE_TRACE="$CASE_ROOT/trace"
  CASE_EXPECTED=
  mkdir -p -- "$CASE_PROJECT/scripts" "$CASE_BIN"
  cp -- "$repo_root/scripts/update-containers.sh" "$CASE_PROJECT/scripts/update-containers.sh"
  cp -- "$repo_root/scripts/update-backup-agent.py" "$CASE_PROJECT/scripts/update-backup-agent.py"
  : >"$CASE_TRACE"

  cat >"$CASE_BIN/docker" <<'EOF'
#!/bin/sh
set -eu
printf 'docker:%s\n' "$*" >>"$TRACE_FILE"
case "$*" in
  "compose config --quiet") [ "${FAKE_INVALID_CONFIG:-0}" != 1 ] ;;
  "compose --profile * config --format json")
    if [ "${FAKE_OVERLAY:-0}" = 1 ]; then
      printf '%s\n' '{"name":"synthetic-project","services":{"backend":{},"yazio-scheduler":{"profiles":["disabled"]}}}'
    elif [ "${FAKE_BACKEND_VPN:-0}" = 1 ]; then
      printf '%s\n' '{"name":"synthetic-project","services":{"backend":{"network_mode":"service:gluetun"}}}'
    else
      printf '%s\n' '{"name":"synthetic-project","services":{"backend":{}}}'
    fi
    [ "${FAKE_CONFIG_FAIL:-0}" != 1 ] ;;
  "ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=yazio-scheduler")
    if [ "${FAKE_LEGACY:-none}" != none ] && [ ! -f "$TRACE_FILE.removed" ]; then
      printf 'abc123\n'
    fi ;;
  inspect*)
    if [ "${FAKE_FOREIGN:-0}" = 1 ]; then
      printf 'foreign-project|yazio-scheduler|false|false|no|bridge\n'
    elif [ "${FAKE_VPN:-0}" = 1 ]; then
      printf 'synthetic-project|yazio-scheduler|false|false|no|container:gluetun\n'
    elif [ -f "$TRACE_FILE.stopped" ] && [ "${FAKE_STILL_RUNNING:-0}" != 1 ]; then
      printf 'synthetic-project|yazio-scheduler|false|false|no|bridge\n'
    elif [ "${FAKE_LEGACY:-none}" = stopped ]; then
      printf 'synthetic-project|yazio-scheduler|false|false|unless-stopped|bridge\n'
    else
      printf 'synthetic-project|yazio-scheduler|true|false|unless-stopped|bridge\n'
    fi ;;
  "update --restart=no abc123") [ "${FAKE_RESTART_FAIL:-0}" != 1 ] ;;
  "stop --time 2100 abc123")
    [ "${FAKE_LEGACY_STOP_FAIL:-0}" != 1 ]
    : >"$TRACE_FILE.stopped" ;;
  "rm abc123") : >"$TRACE_FILE.removed" ;;
  "compose stop --timeout 2100 backend") [ "${FAKE_STOP_RESULT:-success}" = success ] ;;
  "compose pull postgres backend frontend") [ "${FAKE_PULL_FAIL:-0}" != 1 ] ;;
  "compose exec -T backend python -m app.scheduler_healthcheck") [ "${FAKE_TAKEOVER_FAIL:-0}" != 1 ] ;;
  "compose up -d --no-build --wait postgres backend frontend") [ "${FAKE_START_FAIL:-0}" != 1 ] ;;
esac
EOF
  cat >"$CASE_PROJECT/scripts/backup-postgres.sh" <<'EOF'
#!/bin/sh
set -eu
recipients=${BACKUP_AGE_RECIPIENTS_FILE:-}
printf 'backup-postgres:%s\n' "$recipients" >>"$TRACE_FILE"
if [ -z "$recipients" ] || [ ! -f "$recipients" ] || [ ! -r "$recipients" ] || [ -L "$recipients" ]; then
  exit 1
fi
[ "$recipients" = "$EXPECTED_RECIPIENTS" ] || exit 1
[ "${FAKE_BACKUP_FAIL:-0}" != 1 ]
EOF
  cat >"$CASE_PROJECT/scripts/backup-secrets.sh" <<'EOF'
#!/bin/sh
set -eu
recipients=${BACKUP_AGE_RECIPIENTS_FILE:-}
printf 'backup-secrets:%s\n' "$recipients" >>"$TRACE_FILE"
[ "$recipients" = "$EXPECTED_RECIPIENTS" ]
EOF
  chmod 700 "$CASE_BIN/docker" "$CASE_PROJECT/scripts/backup-postgres.sh" \
    "$CASE_PROJECT/scripts/backup-secrets.sh"
  chmod 700 "$CASE_PROJECT/scripts/update-containers.sh"
}

run_update() {
  (
    cd "$CASE_PROJECT"
    unset BACKUP_AGE_RECIPIENTS_FILE BACKUP_SECRETS BACKUP_DIR FAKE_BACKUP_FAIL FAKE_STOP_RESULT
    export PATH="$CASE_BIN:$PATH"
    export TRACE_FILE="$CASE_TRACE"
    export EXPECTED_RECIPIENTS="$CASE_EXPECTED"
    env "$@" ./scripts/update-containers.sh
  )
}

assert_trace() {
  local expected_file="$CASE_ROOT/expected-trace"
  printf '%s\n' "$@" >"$expected_file"
  diff -u "$expected_file" "$CASE_TRACE" || fail 'operation order or recipient path was incorrect.'
}


expect_failure_before_backup() {
  if run_update "$@" >"$CASE_ROOT/stdout" 2>"$CASE_ROOT/stderr"; then
    fail 'invalid recipient configuration unexpectedly succeeded.'
  fi
  assert_trace 'docker:compose config --quiet' \
  'docker:compose --profile * config --format json' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=yazio-scheduler' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=backup-agent'
}

# Explicit process environment must override the project .env value.
setup_case environment_precedence
environment_recipients="$CASE_ROOT/environment recipients.txt"
dotenv_recipients="$CASE_ROOT/dotenv-recipients.txt"
printf '%s\n' 'synthetic public recipient' >"$environment_recipients"
printf '%s\n' 'synthetic public recipient' >"$dotenv_recipients"
printf 'BACKUP_AGE_RECIPIENTS_FILE=%s\n' "$dotenv_recipients" >"$CASE_PROJECT/.env"
CASE_EXPECTED=$environment_recipients
run_update "BACKUP_AGE_RECIPIENTS_FILE=$environment_recipients"
assert_trace \
  'docker:compose config --quiet' \
  'docker:compose --profile * config --format json' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=yazio-scheduler' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=backup-agent' \
  "backup-postgres:$environment_recipients" \
  'docker:compose pull postgres backend frontend' \
  'docker:compose stop --timeout 2100 backend' \
  'docker:compose up -d --no-build --wait postgres backend frontend' \
  'docker:compose exec -T backend python -m app.scheduler_healthcheck' \
  'docker:compose exec -T backend python -m app.healthcheck' \
  'docker:compose ps'

# The parser accepts whitespace and matching quotes, and never executes other dotenv fields.
setup_case dotenv_fallback
fallback_recipients="$CASE_ROOT/recipients with spaces.txt"
marker="$CASE_ROOT/should-not-execute"
printf '%s\n' 'synthetic public recipient' >"$fallback_recipients"
printf 'UNRELATED_VALUE=$(touch %s)\n  BACKUP_AGE_RECIPIENTS_FILE = "%s"  \n' \
  "$marker" "$fallback_recipients" >"$CASE_PROJECT/.env"
CASE_EXPECTED=$fallback_recipients
run_update BACKUP_SECRETS=1
[ ! -e "$marker" ] || fail 'shell-looking dotenv content was executed.'
assert_trace \
  'docker:compose config --quiet' \
  'docker:compose --profile * config --format json' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=yazio-scheduler' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=backup-agent' \
  "backup-postgres:$fallback_recipients" \
  "backup-secrets:$fallback_recipients" \
  'docker:compose pull postgres backend frontend' \
  'docker:compose stop --timeout 2100 backend' \
  'docker:compose up -d --no-build --wait postgres backend frontend' \
  'docker:compose exec -T backend python -m app.scheduler_healthcheck' \
  'docker:compose exec -T backend python -m app.healthcheck' \
  'docker:compose ps'

# Normal single-quoted dotenv values are resolved literally as well.
setup_case single_quoted_dotenv
single_quoted_recipients="$CASE_ROOT/single-quoted-recipients.txt"
printf '%s\n' 'synthetic public recipient' >"$single_quoted_recipients"
printf "  BACKUP_AGE_RECIPIENTS_FILE = '%s'  \n" \
  "$single_quoted_recipients" >"$CASE_PROJECT/.env"
CASE_EXPECTED=$single_quoted_recipients
run_update
assert_trace \
  'docker:compose config --quiet' \
  'docker:compose --profile * config --format json' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=yazio-scheduler' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=backup-agent' \
  "backup-postgres:$single_quoted_recipients" \
  'docker:compose pull postgres backend frontend' \
  'docker:compose stop --timeout 2100 backend' \
  'docker:compose up -d --no-build --wait postgres backend frontend' \
  'docker:compose exec -T backend python -m app.scheduler_healthcheck' \
  'docker:compose exec -T backend python -m app.healthcheck' \
  'docker:compose ps'

# A recipient-looking line inside a multiline unrelated value is not an assignment.
setup_case multiline_unrelated_value
configured_recipients="$CASE_ROOT/configured-recipients.txt"
embedded_recipients="$CASE_ROOT/embedded-recipients.txt"
printf '%s\n' 'synthetic public recipient' >"$configured_recipients"
printf '%s\n' 'synthetic public recipient' >"$embedded_recipients"
cat >"$CASE_PROJECT/.env" <<EOF
BACKUP_AGE_RECIPIENTS_FILE=$configured_recipients
export UNRELATED.VALUE-NAME='first line
BACKUP_AGE_RECIPIENTS_FILE=$embedded_recipients
last line'
EOF
CASE_EXPECTED=$configured_recipients
run_update
assert_trace \
  'docker:compose config --quiet' \
  'docker:compose --profile * config --format json' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=yazio-scheduler' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=backup-agent' \
  "backup-postgres:$configured_recipients" \
  'docker:compose pull postgres backend frontend' \
  'docker:compose stop --timeout 2100 backend' \
  'docker:compose up -d --no-build --wait postgres backend frontend' \
  'docker:compose exec -T backend python -m app.scheduler_healthcheck' \
  'docker:compose exec -T backend python -m app.healthcheck' \
  'docker:compose ps'

# Compose-supported leading punctuation and colon separators also delimit assignments.
setup_case dotenv_punctuation_headers
configured_recipients="$CASE_ROOT/configured-recipients.txt"
embedded_recipients="$CASE_ROOT/embedded-recipients.txt"
printf '%s\n' 'synthetic public recipient' >"$configured_recipients"
printf '%s\n' 'synthetic public recipient' >"$embedded_recipients"
cat >"$CASE_PROJECT/.env" <<EOF
BACKUP_AGE_RECIPIENTS_FILE=$configured_recipients
.UNRELATED='first line
BACKUP_AGE_RECIPIENTS_FILE=$embedded_recipients
last line'
-UNRELATED: 'first line
BACKUP_AGE_RECIPIENTS_FILE=$embedded_recipients
last line'
EOF
CASE_EXPECTED=$configured_recipients
run_update
assert_trace \
  'docker:compose config --quiet' \
  'docker:compose --profile * config --format json' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=yazio-scheduler' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=backup-agent' \
  "backup-postgres:$configured_recipients" \
  'docker:compose pull postgres backend frontend' \
  'docker:compose stop --timeout 2100 backend' \
  'docker:compose up -d --no-build --wait postgres backend frontend' \
  'docker:compose exec -T backend python -m app.scheduler_healthcheck' \
  'docker:compose exec -T backend python -m app.healthcheck' \
  'docker:compose ps'

# Escaped single quotes are decoded as literal path characters, not evaluated.
setup_case escaped_single_quote_path
escaped_recipients="$CASE_ROOT/operator's recipients.txt"
printf '%s\n' 'synthetic public recipient' >"$escaped_recipients"
printf '%s\n' "BACKUP_AGE_RECIPIENTS_FILE='$CASE_ROOT/operator\\'s recipients.txt'" \
  >"$CASE_PROJECT/.env"
CASE_EXPECTED=$escaped_recipients
run_update
assert_trace \
  'docker:compose config --quiet' \
  'docker:compose --profile * config --format json' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=yazio-scheduler' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=backup-agent' \
  "backup-postgres:$escaped_recipients" \
  'docker:compose pull postgres backend frontend' \
  'docker:compose stop --timeout 2100 backend' \
  'docker:compose up -d --no-build --wait postgres backend frontend' \
  'docker:compose exec -T backend python -m app.scheduler_healthcheck' \
  'docker:compose exec -T backend python -m app.healthcheck' \
  'docker:compose ps'

# Assignments after a same-line quoted value must still protect later multiline values.
setup_case same_line_multiline_value
configured_recipients="$CASE_ROOT/configured-recipients.txt"
embedded_recipients="$CASE_ROOT/embedded-recipients.txt"
printf '%s\n' 'synthetic public recipient' >"$configured_recipients"
printf '%s\n' 'synthetic public recipient' >"$embedded_recipients"
cat >"$CASE_PROJECT/.env" <<EOF
BACKUP_AGE_RECIPIENTS_FILE=$configured_recipients
A='one' B='first line
BACKUP_AGE_RECIPIENTS_FILE=$embedded_recipients
last line'
EOF
CASE_EXPECTED=$configured_recipients
run_update
assert_trace \
  'docker:compose config --quiet' \
  'docker:compose --profile * config --format json' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=yazio-scheduler' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=backup-agent' \
  "backup-postgres:$configured_recipients" \
  'docker:compose pull postgres backend frontend' \
  'docker:compose stop --timeout 2100 backend' \
  'docker:compose up -d --no-build --wait postgres backend frontend' \
  'docker:compose exec -T backend python -m app.scheduler_healthcheck' \
  'docker:compose exec -T backend python -m app.healthcheck' \
  'docker:compose ps'

# A comment-looking line can close an unrelated multiline value.
setup_case multiline_comment_closing
configured_recipients="$CASE_ROOT/configured-recipients.txt"
printf '%s\n' 'synthetic public recipient' >"$configured_recipients"
cat >"$CASE_PROJECT/.env" <<EOF
export UNRELATED='first line
# closes the value'
BACKUP_AGE_RECIPIENTS_FILE=$configured_recipients
EOF
CASE_EXPECTED=$configured_recipients
run_update
assert_trace \
  'docker:compose config --quiet' \
  'docker:compose --profile * config --format json' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=yazio-scheduler' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=backup-agent' \
  "backup-postgres:$configured_recipients" \
  'docker:compose pull postgres backend frontend' \
  'docker:compose stop --timeout 2100 backend' \
  'docker:compose up -d --no-build --wait postgres backend frontend' \
  'docker:compose exec -T backend python -m app.scheduler_healthcheck' \
  'docker:compose exec -T backend python -m app.healthcheck' \
  'docker:compose ps'

# Missing configuration fails before the encrypted backup and every container operation.
setup_case missing_configuration
expect_failure_before_backup

# Missing files, directories, and symlinks are rejected before backup starts.
for invalid_kind in missing directory symlink; do
  setup_case "invalid_$invalid_kind"
  valid_recipients="$CASE_ROOT/valid-recipients.txt"
  candidate="$CASE_ROOT/$invalid_kind-recipients"
  printf '%s\n' 'synthetic public recipient' >"$valid_recipients"
  case "$invalid_kind" in
    missing) ;;
    directory) mkdir -- "$candidate" ;;
    symlink) ln -s -- "$valid_recipients" "$candidate" ;;
  esac
  CASE_EXPECTED=$candidate
  expect_failure_before_backup "BACKUP_AGE_RECIPIENTS_FILE=$candidate"
done

# Exercise the unreadable-file branch when the test user can represent it.
setup_case invalid_unreadable
unreadable_recipients="$CASE_ROOT/unreadable-recipients.txt"
printf '%s\n' 'synthetic public recipient' >"$unreadable_recipients"
chmod 000 "$unreadable_recipients"
if [ ! -r "$unreadable_recipients" ]; then
  CASE_EXPECTED=$unreadable_recipients
  expect_failure_before_backup "BACKUP_AGE_RECIPIENTS_FILE=$unreadable_recipients"
else
  printf 'Skipping unreadable-file check because this user can read mode-000 files.\n'
fi

# A command substitution in the target value stays literal and cannot execute.
setup_case executable_target_value
marker="$CASE_ROOT/target-command-ran"
printf 'BACKUP_AGE_RECIPIENTS_FILE=$(touch %s)\n' "$marker" >"$CASE_PROJECT/.env"
expect_failure_before_backup
[ ! -e "$marker" ] || fail 'command substitution in the target value was executed.'

# An encrypted database backup remains mandatory before any image pull or recreation.
setup_case backup_failure
backup_recipients="$CASE_ROOT/recipients.txt"
printf '%s\n' 'synthetic public recipient' >"$backup_recipients"
CASE_EXPECTED=$backup_recipients
if run_update "BACKUP_AGE_RECIPIENTS_FILE=$backup_recipients" FAKE_BACKUP_FAIL=1 \
  >"$CASE_ROOT/stdout" 2>"$CASE_ROOT/stderr"; then
  fail 'container update continued after backup failure.'
fi
assert_trace \
  'docker:compose config --quiet' \
  'docker:compose --profile * config --format json' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=yazio-scheduler' \
  'docker:ps -aq --filter label=com.docker.compose.project=synthetic-project --filter label=com.docker.compose.service=backup-agent' \
  "backup-postgres:$backup_recipients"

printf 'Update-containers recipient tests passed.\n'

# Migration scenarios are fully mocked; no daemon or provider is contacted.
for legacy in running stopped; do
  setup_case "legacy_$legacy"
  recipients="$CASE_ROOT/recipients.txt"
  printf '%s\n' 'synthetic public recipient' >"$recipients"
  CASE_EXPECTED=$recipients
  run_update "BACKUP_AGE_RECIPIENTS_FILE=$recipients" "FAKE_LEGACY=$legacy"
  python3 - "$CASE_TRACE" <<'CHECK'
import sys
from pathlib import Path
trace = Path(sys.argv[1]).read_text()
assert trace.index("docker:update --restart=no abc123") < trace.index("docker:stop --time 2100 abc123")
assert trace.index("docker:stop --time 2100 abc123") < trace.index("docker:compose up ") < trace.index("docker:rm abc123")
assert "--remove-orphans" not in trace and "--volumes" not in trace
assert "docker:rm abc123\n" in trace and "-f" not in trace.split("docker:rm ")[1].splitlines()[0]
CHECK
  # Repeating the update sees no obsolete container, so it cannot remove it twice.
  run_update "BACKUP_AGE_RECIPIENTS_FILE=$recipients" "FAKE_LEGACY=$legacy"
  [ "$(grep -c '^docker:rm abc123$' "$CASE_TRACE")" = 1 ] || fail 'migration not idempotent'
done

for condition in LEGACY_STOP_FAIL RESTART_FAIL STILL_RUNNING FOREIGN VPN OVERLAY BACKEND_VPN STOP_RESULT START_FAIL TAKEOVER_FAIL INVALID_CONFIG CONFIG_FAIL PULL_FAIL; do
  setup_case "migration_failure_$condition"
  recipients="$CASE_ROOT/recipients.txt"
  printf '%s\n' 'synthetic public recipient' >"$recipients"
  CASE_EXPECTED=$recipients
  value=1
  [ "$condition" != STOP_RESULT ] || value=failure
  if run_update "BACKUP_AGE_RECIPIENTS_FILE=$recipients" FAKE_LEGACY=running "FAKE_$condition=$value" \
    >"$CASE_ROOT/stdout" 2>"$CASE_ROOT/stderr"; then
    fail "unsafe migration succeeded for $condition"
  fi
  if [ "$condition" != START_FAIL ] && [ "$condition" != TAKEOVER_FAIL ] && grep -q '^docker:compose up ' "$CASE_TRACE"; then
    fail "new backend started after $condition"
  fi
  ! grep -q '^docker:rm ' "$CASE_TRACE" || fail "removed container after $condition"
  ! grep -q 'Container-Update abgeschlossen' "$CASE_ROOT/stdout" || fail 'failure reported as success'
  if [ "$condition" = OVERLAY ] || [ "$condition" = VPN ] || [ "$condition" = BACKEND_VPN ] || [ "$condition" = INVALID_CONFIG ]; then
    grep -q 'docs/upgrade-v0.8.0.md' "$CASE_ROOT/stderr" || fail 'migration instructions missing'
    ! grep -q '^backup-postgres:' "$CASE_TRACE" || fail 'overlay preflight happened too late'
  fi
done
printf 'Update migration tests passed.\n'
