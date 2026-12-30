#!/usr/bin/env sh
set -eu
umask 077

project_root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
backup_dir=${BACKUP_DIR:-"$project_root/backups"}

cd "$project_root"
if ! docker compose config --quiet; then
  printf 'Invalid target Compose configuration. A legacy yazio-scheduler overlay may now lack its removed base service/image: remove that obsolete service definition, retain Gluetun, and configure selective backend YAZIO_PROXY_URL. See docs/upgrade-v0.8.0.md. No containers were changed.\n' >&2
  exit 1
fi
command -v python3 >/dev/null 2>&1 || {
  printf 'Python 3 is required for the scheduler migration preflight.\n' >&2
  exit 1
}
# Resolve every profile and the effective .env/COMPOSE_FILE/project name without
# printing the rendered environment or touching operator-owned overlay files.
target_config=$(docker compose --profile '*' config --format json) || exit 1
preflight=$(printf '%s\n' "$target_config" | python3 -c '
import json, sys
config = json.load(sys.stdin)
services = config.get("services", {})
if "yazio-scheduler" in services:
    sys.exit("Obsolete yazio-scheduler in resolved Compose overlay. Remove only that "
             "service from your local overlay; keep Gluetun and its firewall. Configure "
             "backend YAZIO_PROXY_URL=http://gluetun:8888 on a dedicated shared network "
             "and enable Gluetun HTTP proxy. Do not move backend into the VPN network "
             "namespace. See docs/upgrade-v0.8.0.md. No containers were changed.")
backend = services.get("backend", {})
if backend.get("network_mode", "").startswith(("service:", "container:")):
    sys.exit("Backend network_mode would route all backend traffic through another "
             "container. Use the selective YAZIO_PROXY_URL migration in "
             "docs/upgrade-v0.8.0.md; preserve existing network boundaries.")
name = config.get("name", "")
if not name or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for c in name):
    sys.exit("Cannot safely determine the current Compose project name.")
print(name)
print("proxy" if backend.get("environment", {}).get("YAZIO_PROXY_URL") else "direct")
') || exit 1
project_name=$(printf '%s\n' "$preflight" | sed -n '1p')
egress_mode=$(printf '%s\n' "$preflight" | sed -n '2p')
legacy_ids=$(docker ps -aq \
  --filter "label=com.docker.compose.project=$project_name" \
  --filter 'label=com.docker.compose.service=yazio-scheduler')

legacy_state() {
  docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}|{{index .Config.Labels "com.docker.compose.service"}}|{{.State.Running}}|{{.State.Restarting}}|{{.HostConfig.RestartPolicy.Name}}|{{.HostConfig.NetworkMode}}' "$1"
}
assert_owned_scheduler() {
  case "$1" in ''|*[!0-9a-f]*) printf 'Invalid legacy container ID.\n' >&2; exit 1 ;; esac
  state=$(legacy_state "$1") || exit 1
  case "$state" in
    "$project_name|yazio-scheduler|"*) ;;
    *) printf 'Legacy container ownership changed; aborting safely.\n' >&2; exit 1 ;;
  esac
}
for legacy_id in $legacy_ids; do
  assert_owned_scheduler "$legacy_id"
  case "$state" in
    *'|container:'*)
      if [ "$egress_mode" != proxy ]; then
        printf 'Legacy scheduler uses a container/VPN namespace. Configure selective backend YAZIO_PROXY_URL before updating; see docs/upgrade-v0.8.0.md. No containers were changed.\n' >&2
        exit 1
      fi ;;
  esac
done
update_temp=$(mktemp -d "${TMPDIR:-/tmp}/calograph-update.XXXXXX")
cleanup_update() { rm -rf -- "$update_temp"; }
trap cleanup_update EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
printf '%s\n' "$target_config" | python3 scripts/update-backup-agent.py prepare "$update_temp" --project "$project_name"
unset target_config
recipients_file=${BACKUP_AGE_RECIPIENTS_FILE:-}
if [ -z "$recipients_file" ] && [ -f "$project_root/.env" ] && [ -r "$project_root/.env" ]; then
  recipients_file=$(
    awk '
      function trim_left(value) {
        sub(/^[[:space:]]+/, "", value)
        return value
      }
      function trim(value) {
        sub(/^[[:space:]]+/, "", value)
        sub(/[[:space:]]+$/, "", value)
        return value
      }
      function closing_quote(text, delimiter, position, character, escaped) {
        escaped = 0
        for (position = 1; position <= length(text); position++) {
          character = substr(text, position, 1)
          if (escaped) {
            escaped = 0
            continue
          }
          if (character == "\\") {
            escaped = 1
            continue
          }
          if (character == delimiter) return position
        }
        return 0
      }
      function decode_quoted(text, delimiter, position, character, next_character, result) {
        result = ""
        for (position = 1; position <= length(text); position++) {
          character = substr(text, position, 1)
          if (character == "\\" && position < length(text)) {
            next_character = substr(text, position + 1, 1)
            if (next_character == delimiter ||
                (delimiter == "\"" &&
                  (next_character == "\\" || next_character == "$"))) {
              result = result next_character
              position++
              continue
            }
          }
          result = result character
        }
        return result
      }
      function is_assignment(text, candidate) {
        candidate = trim_left(text)
        if (candidate ~ /^export[[:space:]]+/)
          sub(/^export[[:space:]]+/, "", candidate)
        return candidate ~ /^[^[:space:]=:]+[[:space:]]*[:=]/
      }
      function parse_assignments(text, line, candidate, key, after_key, separator,
                                 remainder, delimiter, closing, quoted_value,
                                 suffix, exported, target) {
        line = trim(text)
        while (line != "") {
          if (line ~ /^#/) return
          exported = 0
          if (line ~ /^export[[:space:]]+/) {
            sub(/^export[[:space:]]+/, "", line)
            exported = 1
          }
          if (line !~ /^[^[:space:]=:]+[[:space:]]*[:=]/) return

          key = line
          sub(/[[:space:]]*[:=].*$/, "", key)
          after_key = line
          sub(/^[^[:space:]=:]+[[:space:]]*/, "", after_key)
          separator = substr(after_key, 1, 1)
          remainder = line
          sub(/^[^[:space:]=:]+[[:space:]]*[:=]/, "", remainder)
          remainder = trim_left(remainder)
          target = !exported && key == "BACKUP_AGE_RECIPIENTS_FILE" &&
            separator == "="
          delimiter = substr(remainder, 1, 1)

          if (delimiter == "\"" || delimiter == single_quote) {
            closing = closing_quote(substr(remainder, 2), delimiter)
            if (closing == 0) {
              if (target) {
                value = ""
                found = 1
              }
              multiline_quote = delimiter
              return
            }
            quoted_value = substr(remainder, 2, closing - 1)
            suffix = trim_left(substr(remainder, closing + 2))
            if (target) {
              if (suffix == "" || substr(suffix, 1, 1) == "#" ||
                  is_assignment(suffix))
                value = decode_quoted(quoted_value, delimiter)
              else
                value = ""
              found = 1
            }
            if (suffix == "" || substr(suffix, 1, 1) == "#") return
            line = suffix
            continue
          }

          if (target) {
            sub(/[[:space:]]+#.*$/, "", remainder)
            value = trim(remainder)
            found = 1
          }
          return
        }
      }
      BEGIN { single_quote = sprintf("%c", 39) }
      {
        line = $0
        if (multiline_quote != "") {
          closing = closing_quote(line, multiline_quote)
          if (closing == 0) next
          line = substr(line, closing + 1)
          multiline_quote = ""
        }
        line = trim_left(line)
        if (line == "" || line ~ /^#/) next
        parse_assignments(line)
      }
      END {
        if (found) print value
        else exit 1
      }
    ' "$project_root/.env"
  ) || recipients_file=
fi

if [ -z "$recipients_file" ] || [ ! -f "$recipients_file" ] \
  || [ ! -r "$recipients_file" ] || [ -L "$recipients_file" ]; then
  printf 'BACKUP_AGE_RECIPIENTS_FILE must name a readable regular non-symlink public age recipients file.\n' >&2
  exit 1
fi
BACKUP_DIR="$backup_dir" BACKUP_AGE_RECIPIENTS_FILE="$recipients_file" scripts/backup-postgres.sh
if [ "${BACKUP_SECRETS:-0}" = "1" ]; then
  BACKUP_DIR="$backup_dir" BACKUP_AGE_RECIPIENTS_FILE="$recipients_file" scripts/backup-secrets.sh
else
  printf 'Secret backup skipped. Set BACKUP_SECRETS=1 to create an age-encrypted copy.\n'
fi

docker compose pull postgres backend frontend
python3 scripts/update-backup-agent.py pull "$update_temp"
# Disable daemon restart before stopping every matching container, including
# already stopped instances. Never use global orphan/volume removal.
for legacy_id in $legacy_ids; do
  assert_owned_scheduler "$legacy_id"
  docker update --restart=no "$legacy_id" >/dev/null
  docker stop --time 2100 "$legacy_id" >/dev/null
  assert_owned_scheduler "$legacy_id"
  case "$state" in
    "$project_name|yazio-scheduler|false|false|no|"*) ;;
    *) printf 'Legacy scheduler is still running or restartable; update aborted.\n' >&2; exit 1 ;;
  esac
done
printf 'Stopping old backend before applying backend migrations.\n'
docker compose stop --timeout 2100 backend
# All old writers have stopped before migrations/new automatic scheduling.
docker compose up -d --no-build --wait postgres backend frontend
docker compose exec -T backend python -m app.scheduler_healthcheck
for legacy_id in $legacy_ids; do
  assert_owned_scheduler "$legacy_id"
  case "$state" in
    "$project_name|yazio-scheduler|false|false|no|"*) docker rm "$legacy_id" >/dev/null ;;
    *) printf 'Legacy scheduler state changed; refusing removal.\n' >&2; exit 1 ;;
  esac
done
docker compose exec -T backend python -m app.healthcheck
python3 scripts/update-backup-agent.py update "$update_temp"
docker compose ps
printf 'Container-Update abgeschlossen. Backend-Scheduler und Provider-Status jetzt prüfen.\n'
