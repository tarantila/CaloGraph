# Upgrade to v0.8.0

In v0.8.0, production has three default services: PostgreSQL,
backend, and frontend. Automatic YAZIO and Withings synchronization and hourly
security cleanup now run in the regular backend. PostgreSQL elects one scheduler
across workers/instances; provider threads run independently of the ASGI loop.
No broker, Redis, extra scheduler service, or new host port is required.

## Before updating

Use the reviewed target source/Compose files and matching backend/frontend images.
Keep tested encrypted database and secret backups. The existing update entrypoint
needs Docker Compose, Python 3 (standard library only), and the documented backup
tools. Do not start the new backend manually while an old scheduler is active.
Do not run one-off imports during the cutover. For replicas on multiple hosts,
quiesce every old backend/scheduler writer before the first schema migration;
the script intentionally controls only the current host's Compose project.

## Environment changes

| Setting | v0.8.0 behavior | Upgrade action |
| --- | --- | --- |
| `AI_ALLOWED_ENDPOINTS` | New; defaults to empty, denying all custom AI destinations. Built-in providers are unaffected. | Add exact approved custom base URLs only if you use local or gateway AI providers. |
| `APP_LOG_LEVEL` | New; defaults to `info`. Supported values are `debug`, `info`, `warning`, and `error`; debug adds controlled application diagnostics without SQL or provider-payload logging. | Set only when a different application diagnostic level is needed. |
| `YAZIO_PROXY_URL` | New; defaults to empty (ordinary direct routing). When set, only YAZIO uses the HTTP(S) CONNECT proxy, and proxy failure has no direct fallback. | For deployments requiring VPN egress, configure and verify the selective proxy before enabling YAZIO. |
| `WITHINGS_SCHEDULER_ENABLED` | Default changes from `false` to `true`; `WITHINGS_ENABLED` remains `false`. | No Withings sync occurs until the integration itself is enabled. Set this to `false` to disable automatic sync. |
| `YAZIO_SCHEDULER_MEMORY_LIMIT`, `YAZIO_SCHEDULER_CPU_LIMIT`, `YAZIO_SCHEDULER_PIDS_LIMIT` | Removed; the separate scheduler service is removed and provider work now shares backend capacity. | Remove these obsolete settings from operator configuration and review backend capacity. |

The retained Withings settings are `WITHINGS_SYNC_INTERVAL_HOURS=24`,
`WITHINGS_SYNC_DAYS=7`, and `WITHINGS_SCHEDULER_POLL_SECONDS=60`: a 24-hour
interval, seven-day rolling window, and 60-second polling interval.
Existing YAZIO scheduler behavior
settings remain available, including enablement, interval, rolling days,
polling, jitter, SDK identity, timeouts/deadlines, rate limits, circuit breaker,
request workers, and operation capacity. Backend Compose forwards them.
Account intervals, `next_sync_at`, user timezones, historical cursors, retry
state, and import deduplication are retained. Startup does not reset due times.
Backend stop grace is 35 minutes to cover the maximum supported 30-minute
operation deadline plus database finalization.

## Provider scheduler cutover

The updater migrates only legacy scheduler containers belonging to the current
Compose project, using exact project and service labels. It disables restart
policies, stops and verifies those containers before backend startup, and removes
only the identified stopped containers without removing volumes. Do not start a
new backend manually while an old scheduler is active. For replicas on multiple
hosts, quiesce every old backend/scheduler writer before the first schema
migration; the update script controls only the current host's Compose project.

## Local Compose overlays and Gluetun

Review your own `COMPOSE_FILE`, for example
`docker-compose.yml:compose.io.vpn-overwrite.yml`. The updater never rewrites local
overlays. It resolves all profiles and refuses an overlay that still defines
`yazio-scheduler`, even if that service is inactive. Remove only the obsolete
service definition; retain Gluetun, backup agents, persistent data, and secrets.

Previously an overlay could place the scheduler in `network_mode: service:gluetun`.
The backend also makes database, Withings, OAuth, and other connections; routing its
entire network namespace through the YAZIO VPN would change those boundaries.
Instead, use Gluetun's existing HTTP CONNECT proxy and a dedicated private Docker
network shared only by backend and Gluetun. Keep the backend's existing `edge` and
`data` attachments, Gluetun's existing VPN configuration/firewall and external
network, and PostgreSQL's internal-only network. Do not publish the proxy port to
the host, disable the firewall, or broadly allow outbound subnets.

Merge this fragment into your **operator-owned** overlay, retaining its current
Gluetun service/image, VPN settings, and networks:

```yaml
services:
  backend:
    environment:
      YAZIO_PROXY_URL: http://gluetun:8888
    networks:
      yazio-proxy: {}
  gluetun:
    environment:
      HTTPPROXY: "on"
      HTTPPROXY_LOG: "off"
    networks:
      yazio-proxy: {}
networks:
  yazio-proxy:
    internal: true
```

This is an additive fragment, not a complete Gluetun deployment. For separately
managed Gluetun, use the existing private external proxy network and its actual
DNS alias. Restrict access to that network and use proxy authentication where
required. Review the resolved network attachments locally without sharing rendered
configuration or proxy credentials. Gluetun's
[HTTP proxy options](https://github.com/qdm12/gluetun-wiki/blob/main/setup/options/http-proxy.md)
document enablement, authentication, and listener settings. Keep any necessary
listener firewall rule narrowly scoped to the private proxy network; consult its
[firewall options](https://github.com/qdm12/gluetun-wiki/blob/main/setup/options/firewall.md).

`YAZIO_PROXY_URL` is used explicitly for login, manual, historical, and automatic
YAZIO calls. It does not configure other providers or database traffic. The proxy
resolves the destination hostname for HTTPS CONNECT; TLS validation and bounded
responses remain enabled. Proxy failure fails the operation with no direct
fallback, and generic `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` do not override it.
An empty value uses the backend's ordinary direct route. Therefore configure it
**before** enabling YAZIO in an installation that requires VPN egress. The updater
also rejects an old container using a shared VPN/container namespace when the
target backend has no YAZIO proxy. Host policy routing or custom bridge routing
cannot be inferred automatically: review those operator-managed paths explicitly.

## Controlled update

Run `./scripts/update-containers.sh` with the intended project/environment and
`COMPOSE_FILE`. The script:

1. Validates the target configuration, overlays, project identity, and recipients.
2. Creates the mandatory encrypted backup and prepares PostgreSQL/backend/frontend images,
   plus the image of an existing running backup agent.
3. Finds all running **and stopped** legacy scheduler containers using exact Compose
   project and service labels; it rechecks ownership before mutations.
4. Disables their restart policies, stops them with a deadline-aware grace period,
   and verifies both stopped state and disabled restart policy.
5. Stops the old backend, then starts the new PostgreSQL/backend/frontend graph,
   including migrations, and waits for service health.
6. Removes only those identified stopped scheduler containers, without volumes,
   and verifies backend readiness again.
7. Updates an existing running backup agent with its retained archive mode and
   source mounts, without restarting dependencies or installing an absent agent.

The sequence is idempotent. Unrelated orphans, other Compose projects, VPN
containers, volumes, databases, and secrets are never removed. Only an existing
running backup agent is deliberately recreated for its image update; its retained
configuration is described in [backup operations](backup-restore.md).
No broad `--remove-orphans`, force removal, or volume removal is used. Do not run
multiple updaters or external container controllers concurrently for one project.
If a stop fails, no new backend starts. If startup fails, old schedulers stay
non-restarting and are retained for diagnosis. There is no automatic rollback
that could reactivate an old scheduler.

## Verify and recover

Check `docker compose ps`, backend readiness, backend logs for
`provider_scheduler_leader_acquired`, and the account integration status/next sync.
One scheduler leader is normal with multiple backend workers. Maintenance runs
even when both providers are disabled, and its committed hourly schedule survives
leader changes. No provider request is needed just to verify backend health.

For VPN installations, perform an operator-controlled test using the selected
proxy and verify its egress/firewall behavior before permitting real YAZIO work.
Disabling the proxy listener or VPN must cause YAZIO operations to fail, while
backend health/database and Withings routes remain unchanged. Automated repository
tests use synthetic/loopback transports and never contact live providers.

If a cutover fails, repair the target version while keeping old schedulers
stopped. Do not restart an older writer against a migrated database. A rollback
requires a tested schema-compatible restore and a stopped new backend (including
all replicas) **before** re-enabling any old scheduler. Never reverse that order.
The retired `run-yazio-scheduler` CLI, including `--once`, refuses to run; use
`sync-yazio` for an explicitly requested manual account sync.
