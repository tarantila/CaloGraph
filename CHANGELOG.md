# Changelog

All notable changes to CaloGraph are documented in this file. The project
follows [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed

- Refine Nutrition Expert's initial analysis and follow-up guidance to prioritize
  goal-relevant next steps, concise explanations, and direct answers to follow-up
  questions.

## [0.8.0] - 2026-12-31

### Highlights

- Adds Nutrition Expert in beta: conversations and whole-history analyses across
  configured providers, with focused findings and practical next steps.
- Adds an optional personal nutrition goal that can inform Nutrition Expert
  guidance when profile data is permitted; it does not change numeric targets.

### Added

- Add beta Nutrition Expert conversations and analyses with opt-in,
  provider- and purpose-specific data permissions, configurable fallback order,
  document attachments, and browser dictation.
- Stream provisional responses where supported as providers generate them;
  users can edit suggested follow-ups before sending. The experimental ChatGPT
  subscription connection uses a browser device-code flow.

### Fixed

- Address newly reported development-tooling vulnerabilities in glob matching
  dependencies.
- Retry an explicitly busy ChatGPT device poll with a bounded delay, while
  reconciling uncertain responses against the original authorization.
- Restore automatic Withings synchronization in the backend with a
  PostgreSQL-elected leader and account operation locks.
- Activate a newly configured provider in the fallback order after its first
  successful setup, preserving subsequent explicit routing choices.
- Show localized explanations for bounded data-query failures and unexpected
  response-processing failures instead of leaving their details blank.
- Apply consistent spacing between integration cards, including Withings.
- Require the provider credential encryption key when Withings alone is enabled
  in production, including validation of the scheduler runtime configuration.
- Recheck scheduled YAZIO connections after acquiring the account lock and keep
  processing other accounts after one account fails, preserving heartbeat callbacks.
- Include the current Compose project's existing running backup agent in container
  updates, retaining archive opt-in and exact read-only secret sources, preserving
  local overlays and volumes, and verifying the prepared image and running state.

### Changed

- Run YAZIO, Withings, and hourly security maintenance in independent backend
  lifespan threads under a PostgreSQL-elected leader; persist maintenance cadence
  across leader changes and retain YAZIO scheduling/import semantics.
- Remove the separate YAZIO scheduler service and competing CLI scheduler starts.
  Migrate only the current Compose project's obsolete scheduler containers during
  updates, with verified shutdown before backend startup and no orphan/volume removal.
- Add selective `YAZIO_PROXY_URL` routing without direct fallback, overlay preflight,
  and explicit Gluetun migration guidance for v0.8.0.

- Prioritize concise interpretation and practical next steps in Nutrition
  Expert conversations, retaining numerical comparisons when they matter or
  are requested.
- Add controlled request-failure diagnostics to backend container output and
  configurable application log levels through `APP_LOG_LEVEL`, without
  recording prompts, responses, credentials, or provider payloads.
- Updated compatible frontend and backend dependency groups, including the
  minimatch security fix, and refreshed pinned Python, Node, uv, Playwright,
  Alpine, and GitHub Actions versions. PostgreSQL remains on major 18.
- Consolidated Compose into the production `docker-compose.yml` and
  standalone `docker-compose-dev.yml`. `make dev` and
  `docker compose -f docker-compose-dev.yml up -d --build` start PostgreSQL and
  locally built `edge` backend/frontend images; provider schedulers run in backend.
- Replaced the tracked backup-secret overlay with `scripts/backup-compose.sh`,
  an explicit opt-in wrapper generating a private temporary JSON override.
  Source validation fails closed, mounts are read-only and never auto-created,
  and restore preserves the running agent's exact mode and source paths.
- Added `AI_ALLOWED_ENDPOINTS` (empty by default) for exact operator-approved
  custom AI endpoints, `YAZIO_PROXY_URL` (empty by default) for optional YAZIO-only
  HTTP(S) CONNECT proxying with no direct fallback, and `APP_LOG_LEVEL=info` for
  controlled application diagnostics (`debug`, `info`, `warning`, or `error`).
- Changed `WITHINGS_SCHEDULER_ENABLED` from `false` to `true`; `WITHINGS_ENABLED`
  remains `false`, so scheduled sync still requires explicitly enabling Withings.
  Removed the obsolete `YAZIO_SCHEDULER_MEMORY_LIMIT`,
  `YAZIO_SCHEDULER_CPU_LIMIT`, and `YAZIO_SCHEDULER_PIDS_LIMIT` settings because
  scheduling now shares backend capacity. Other YAZIO scheduling settings remain.

### Upgrade notes

- Follow the [v0.8.0 upgrade guide](https://github.com/tarantila/CaloGraph/blob/v0.8.0/docs/upgrade-v0.8.0.md)
  before updating. Local overlays must drop the obsolete `yazio-scheduler`
  service; VPN deployments must configure selective `YAZIO_PROXY_URL` routing
  before enabling YAZIO. The updater stops legacy scheduler containers before
  starting the integrated backend and leaves persistent volumes intact.
- Apply the normal Alembic upgrade path through revision `20261229_0072`.
  Migration `0071` adds an optional, nullable personal nutrition goal; existing
  accounts remain unset. Migration `0072` adds persisted hourly maintenance
  scheduling state. The goal is shared with Nutrition Expert only when profile
  data is permitted and does not update calorie or nutrient targets.
- New portable exports use format 4, which includes the optional profile goal.
  This release imports formats 1–4; installations that do not support format 4
  cannot import exports created by this release. Imports of format 2 or 3 set
  the goal to `null`; format 1 preserves any existing personal profile fields.
- Existing disabled provider connections remain disabled after an upgrade.
  A newly configured connection is enabled in the fallback order when its
  first successful setup is completed; subsequent edits preserve explicit
  routing choices.


## [0.7.0] - 2026-11-07

### Highlights

- Introduces the authenticated Analysis workspace at `/analyse`, with a
  personal hub for weight, activity, nutrition, and micronutrient analyses.
- Adds canonical nutrition evidence and daily projections, with per-user
  provider priorities for Nutrition, Activity Energy, and Weight.
- Adds Google Health and Withings account integrations while retaining
  existing Apple Health imports and YAZIO file-import compatibility.

### Analysis

- The Analysis hub combines default domain cards and available metrics in one
  persistent, user-ordered list. Users can add, remove, and reorder cards;
  pointer and keyboard controls remain accessible.
- Adds overview and detail analyses for measured weight, active energy,
  nutrition metrics, micronutrients, and meals. Coverage distinguishes absent
  data from recorded zeroes; charts do not fabricate measurements for missing
  days.
- Adds a shared period picker that respects each reader's supported ranges,
  carries selected periods into detail views, and adapts to narrow screens.
- Improves responsive layouts, focus handling, keyboard operation, and
  accessible card actions throughout the Analysis workspace.
- Calendar reuses shared status presentation, and the sidebar stays stable
  during long-page scrolling.
- The legacy `/trends` route and view remain available but no longer have a
  standalone primary-navigation entry; the Analysis workspace takes that place,
  and visiting `/trends` keeps Analysis active in navigation.

### Nutrition data and source priorities

- Introduces an append-oriented Nutrition Domain for provider observations,
  consumed events, source-scoped identities, revisions, and provenance.
  Provider-aware resolution builds daily projections for canonical readers.
- Provider priorities are downstream of ingestion: connected sources contribute
  evidence independently of selection. Priority chooses later resolution and
  reader winners; it does not decide which providers may be fetched.
- Per-user ordered priority lists define the complete fallback chain for
  Nutrition, Activity Energy, and Weight. Unavailable or no-data sources may
  fall through; invalid, ambiguous, or not-ready evidence fails closed.
  Providers are not merged for the same semantic metric and date.
- Existing preferences are preserved during priority bootstrap. Where more
  than one source is available without an explicit policy, CaloGraph requires
  a selection instead of silently choosing a winner.

### Integrations

#### Google Health

- Adds per-user OAuth and client credentials, encrypted credential/token
  storage, and user-scoped synchronization for Nutrition, Activity, and Weight.
- Nutrition uses canonical evidence and projections; Activity and Weight
  continue to feed compatible measurement readers. OAuth credentials are
  configured per user, not as deployment-wide client secrets. The callback is
  derived from the configured public URL.

#### Withings

- Adds per-user client credentials and encrypted OAuth token handling. Manual
  synchronization imports Weight, Activity Energy, and supported body
  composition measurements into the existing measurement model.
- Withings is not a Nutrition provider. The integration is disabled by default;
  users configure their own credentials under Account → Integrations.

#### YAZIO

- Makes the pinned `yazio-sdk==0.4.0` integration using YAZIO API v22 the sole
  direct-sync implementation. The exporter-backed direct provider, provider
  selector, and persistence rollout branching are removed. The upstream API is
  undocumented and may change.
- Manual, scheduled, and historical synchronization use the same configured,
  encrypted connection and canonical range flow. Compatibility HealthSamples
  retain dietary energy, macros, and optional activity energy and weight;
  ImportBatches and stable source identities remain for existing readers.
- The `sync-yazio` CLI uses that configured connection and range operation; it
  no longer accepts transient email, password, or source-identifier inputs.
- Durable projection-pending replay keeps committed evidence recoverable:
  projection or finalization failures do not mark a sync successful or advance
  a historical cursor. Retrying the same range repairs projections without
  duplicating evidence.
- Meal detail preserves safe simple-product names and provider-local times.
  Meal groups follow breakfast, lunch, dinner, snack, then uncategorized
  ordering. Named simple products remain detail-visible without a supplied
  serving amount; missing quantities are labeled as unspecified, not invented.
- Migration `20261026_0041` repairs record-presence state for qualifying
  historical SDK-v22 simple products. It does not rewrite legacy connector
  provenance or invent amounts.
- Compatible `days.json` and `nutrients.json` imports remain independent of the
  SDK and exporter runtime. The external `yazio-exporter` is only an optional
  producer of compatible files.
- The SDK aggregate does not establish complete daily micronutrient or fiber
  coverage. Successful SDK sync does not advance the legacy micronutrient
  synchronization marker, and missing values are not synthesized.

### Appearance

- Adds System, Light, and Dark appearance choices under Account → General
  settings. The selection is stored in the browser, follows the operating
  system in System mode, and updates chart colors with the active theme.

### Configuration and operations

- `YAZIO_PROVIDER` and `YAZIO_NUTRITION_DOMAIN_WRITE_ENABLED` are no longer
  active settings. `YAZIO_ENABLED` controls the single supported SDK
  integration; `YAZIO_SCHEDULER_ENABLED` defaults to `true`. The production
  template keeps `YAZIO_ENABLED=false`; enabling the scheduler alone does not
  enable YAZIO. `YAZIO_SDK_CLIENT_ID` and `YAZIO_SDK_CLIENT_SECRET` are
  optional maintainer overrides; normal operation uses versioned defaults.
  No new required deployment variable is introduced.
- Adds `GOOGLE_HEALTH_ENABLED=false` and `WITHINGS_ENABLED=false`. Google and
  Withings client credentials are per-user; optional
  `WITHINGS_REDIRECT_URI` can override the callback URL.
- Adds default-off analytics rollout settings:
  `ANALYTICS_DAILY_SHADOW_READ_ENABLED`,
  `ANALYTICS_DAILY_SHADOW_MAX_DAYS` (31),
  `ANALYTICS_MICRONUTRIENTS_SHADOW_READ_ENABLED`,
  `ANALYTICS_MICRONUTRIENTS_SHADOW_MAX_DAYS` (31),
  `ANALYTICS_MICRONUTRIENTS_METADATA_SHADOW_ENABLED`,
  `ANALYTICS_MICRONUTRIENTS_PUBLIC_PROVIDER_METADATA_ENABLED`,
  `ANALYTICS_MICRONUTRIENTS_CANONICAL_READ_ENABLED`,
  `ANALYTICS_DAILY_CANONICAL_READ_ENABLED`,
  `ANALYTICS_CALENDAR_CANONICAL_READ_ENABLED`,
  `ANALYTICS_WEEKLY_CANONICAL_READ_ENABLED`,
  `ANALYTICS_WEEKDAYS_CANONICAL_READ_ENABLED`, and
  `ANALYTICS_TRENDS_CANONICAL_READ_ENABLED`. The micronutrient metadata
  shadow setting is accepted by the backend but is not listed in the example
  environment templates.
- Container updates resolve the public `age` recipient file from the invocation
  environment or `.env` without executing `.env`, validate it and Compose, and
  create an encrypted database backup before pulling images. Optional secrets
  backups remain opt-in. The update then stops the backend and YAZIO scheduler
  before migration/startup; a failed or partial writer stop fails closed.
- CI tests the exact container images, blocks high/critical Trivy findings,
  generates SPDX SBOMs, and publishes image provenance and SBOM attestations
  for eligible public GHCR releases.

### Database upgrades

- Revisions `20260908_0025`–`20260910_0028` establish Nutrition evidence,
  projections, provenance, and source-scoped identities;
  `20260910_0029`–`20260920_0033` add Google Health connections and migrate
  provider priorities; `20260922_0034`–`20260924_0036` add Withings;
  `20260927_0037`–`20261006_0039` persist Analysis preferences. Apply the full
  chain through `20261026_0041` with the normal Alembic upgrade path; no manual
  schema migration is required.
- The source-identity and preference migrations preserve user data and stop
  rather than discard orphaned, ambiguous, or malformed preference records.
  Migration `20260920_0033` requires existing Google Health connections to
  re-authorize with per-user client credentials.
- Migration `20261021_0040` adds durable `projection_pending` acknowledgements
  and marks completed SDK-v22 ranges for replay, rebuilding projections after
  interrupted lifecycle work.
- Migration `20261026_0041` repairs only qualifying SDK-v22 simple-product
  record-presence values. Amounts, nutrient values, serving data, revisions,
  and historical legacy provenance remain unchanged; no YAZIO resync is
  needed for this repair.

### Security and runtime

- Backend and frontend remain version `0.7.0`. The runtime baseline is Python
  3.15.0 on Alpine 3.23 and Node 26.13.0; frontend dependencies include stable
  Vue 3.5.44, `vue-i18n` 11.4.18, Vue Router 5.4.0, and Vitest 5.0.5.
- Updates include `oauthlib` 4.0.1, `pyasn1` 0.6.5, `msgpack` 1.2.4,
  `certifi` 2026.10.19, and the `uv` 0.13.6 build image.
- The current main CI reports no known backend dependency vulnerabilities and
  zero frontend npm audit vulnerabilities.
- Stable Vue 3.5 does not export a type currently referenced by vue-i18n 11
  declarations. TypeScript's `skipLibCheck` is narrowly used for dependency
  declaration compatibility; the normal `vue-tsc --noEmit` application
  typecheck remains enabled.

### Known limitations

- YAZIO's direct API is undocumented and may change; the SDK does not provide
  complete daily micronutrient or fiber aggregates.
- Withings does not provide Nutrition data. Steps and BMI do not yet have
  canonical Analysis readers.

## [0.6.5] - 2026-09-07

### YAZIO synchronization

- Due YAZIO accounts are processed sequentially with a fixed 90-second delay between accounts.
- No delay is added after the final due account.
- Scheduler heartbeat handling remains active around the pacing delay.
- The first authenticated CaloGraph use per user/local day can queue that user's YAZIO synchronization when YAZIO is globally enabled and the connection is enabled.
- Authentication requests only queue database state; they never perform a YAZIO network request themselves.
- A successful sync less than 30 minutes old satisfies the daily trigger without forcing another immediate synchronization.
- Existing pending/running synchronization state is not disturbed.

### Database migration

- Migration `20260906_0024` adds the nullable `YazioConnection.last_daily_sync_trigger_date` marker.
- Existing installations apply it through the normal migration path.
- No manual data migration is required.

### Upgrade notes

- No new required environment variables are introduced.
- YAZIO remains disabled by default unless the operator deliberately enables it.
- Existing `YAZIO_PROVIDER` behavior from v0.6.4 remains unchanged.
- The normal database migration must run during the upgrade.

### Dependencies / maintenance

- Refreshed container base images, including uv 0.12.10, Alpine 3.24, and nginx-unprivileged 1.31.5.
- Updated Playwright to 1.63.0.
- Updated Pinia to 4.0.3.
- Updated Vue to 3.5.42.
- Updated Vue Router to 5.3.1.
- Refreshed the final nginx-unprivileged 1.31.5 image digest.
- Corrected Dependabot Playwright multi-ecosystem cooldown handling so package and image updates can remain synchronized.

## [0.6.4] - 2026-09-06

### Upgrade notes

Existing installations with enabled YAZIO Direct Sync must select a provider
before upgrading to v0.6.4. Set the recommended provider explicitly:

```env
YAZIO_PROVIDER=sdk
```

`sdk` is the recommended provider. For a temporary compatibility or rollback
path, use:

```env
YAZIO_PROVIDER=legacy
```

`legacy` is deprecated but remains functional in v0.6.4 and will be removed no
later than CaloGraph 1.0. If `YAZIO_ENABLED=true` and `YAZIO_PROVIDER` is
missing or empty, CaloGraph deliberately refuses to start and reports the
migration requirement.

New production templates use `YAZIO_ENABLED=false` and `YAZIO_PROVIDER=sdk`.
YAZIO therefore remains disabled by default for new production installations.
The SDK client secret is no longer shipped with CaloGraph. SDK mode requires
an explicit `YAZIO_SDK_CLIENT_SECRET`; disabled YAZIO and the legacy provider
do not require it. The API URL, User-Agent, and SDK client ID retain their
non-secret internal defaults. Personal YAZIO email addresses and passwords
continue to be configured only through the existing CaloGraph web/API flow and
remain encrypted per user.

### YAZIO SDK provider

- Added a YAZIO provider abstraction and the recommended SDK provider using
  `yazio-sdk==0.4.0` and the private YAZIO API v22.
- The deprecated `legacy-v15` provider remains available as a temporary
  fallback.
- Existing source identity and deduplication semantics remain unchanged.
- Direct SDK imports are marked with `connector_variant=sdk-v22`; legacy direct
  synchronization is marked `connector_variant=legacy-v15`.
- Uploaded or historical YAZIO files may retain `connector_variant=NULL`; they
  are not automatically migrated to `legacy-v15`.

### Changed

- kcal presentation now uses `ROUND_HALF_UP`; raw `HealthSample` and
  `Decimal` values remain precise and unchanged.
- YAZIO request concurrency is controlled and bounded.
- YAZIO timeout, rate-limit, and circuit-breaker handling is hardened.
- Explicit `version_blocked` guidance distinguishes an upstream client
  rejection from other synchronization failures.
- Starting with the deprecated legacy provider emits a deprecation warning.

### Database migration

- Alembic migration `ImportBatch.connector_variant` adds a nullable provenance
  column.
- The migration runs normally during upgrade; no manual data migration is
  required.
- Existing import and deduplication identity remains unchanged, and historical
  uploads may keep a `NULL` connector variant.

### Security / runtime hardening

- Backend and scheduler containers now run as the non-root `calograph` user.
- CI verifies the non-root runtime regression.
- Trivy and the existing security gates remain active.

### Known limitations

- The SDK-v22 daily aggregate does not currently provide full micronutrient
  parity with legacy-v15. Fiber is unavailable through the selected daily
  aggregate endpoint, and missing values are not invented as zero.
- YAZIO is a private, unofficial, reverse-engineered interface and may change
  without notice; it is not an official YAZIO integration.
- Food Diary persistence and YAZIO products/recipes persistence are out of
  scope for v0.6.4. Google Health, additional Apple Health nutrition sources,
  and AI nutrition analysis are also out of scope.


## [0.6.3] - 2026-09-04

### Upgrade notes

Normal database-only backups require no extra configuration. The
`backup-agent-secrets` service no longer exists, and a separate `backup-secrets`
profile no longer exists and is no longer used. Database-only operators can keep
`BACKUP_AGENT_ENABLED=true` and `BACKUP_INCLUDE_SECRETS=false` and run
`docker compose --profile backup up -d`.

Environment/secrets backup operators now use the explicit wrapper command:

```bash
./scripts/backup-compose.sh --profile backup up -d backup-agent
```

Exactly one `backup-agent` runs. Existing artifacts and status files remain
compatible; retention and age format are unchanged. There is no new database
migration and no new ENV requirement for database-only backups. Keep private age
identities outside the runtime agent.

### Fixed

- Consolidated database and optional environment/secrets backup into one
  `backup-agent`, so scheduling and status writing run exactly once.
- Added an explicit opt-in for secrets source mounts while keeping the base
  agent disabled for secrets by default; the current invocation uses the
  private temporary override generated by `scripts/backup-compose.sh`.
- No database migration is included; backup artifact and status formats,
  retention behavior, and the age encryption pipeline remain unchanged.

### Dependencies

- Updated the uv container image to 0.12.9, cryptography to 50.0.1, and Ruff to 0.16.6.
- Updated frontend dev-only dependencies `@intlify/devtools-types` to 11.4.10 and `@vue/test-utils` to 2.5.0.
- Updated backend psycopg to 3.3.5, Pydantic to 2.13.5, and Hypothesis to 6.167.1.
- Updated frontend dev-only `typescript-eslint` to 8.69.0.

## [0.6.2] - 2026-09-04

### Added

- Added automated encrypted PostgreSQL backups through an opt-in,
  least-privilege backup agent.
- Streams `pg_dump` directly into `age` encryption; plaintext dumps are never
  written to disk. Backup artifacts and SHA-256 checksums are published
  atomically, with configurable schedule and retention.
- Added an optional encrypted environment/secrets archive. It is disabled by
  default.
- Added sanitized backup-health status and the read-only Admin Backup Status UI.
- Separated backup operation status from recovery checks: external archive
  verification processes an encrypted archive without restoring it, while the
  operator-run restore test performs a real restore in a disposable PostgreSQL
  container and volume. Restore testing is recommended after setup and every
  90 days. Backup creation alone does not prove a restore.
- The backup agent receives no private age identity. Keep private identities
  outside CaloGraph runtime services and the backup agent.

### Upgrade notes

For v0.6.1 operators, production automatic backups remain disabled by default:
`BACKUP_AGENT_ENABLED=false`. Before activation, set
`BACKUP_AGE_RECIPIENTS_FILE` to a readable public age recipients file (for
example `/etc/calograph/backup-recipients.txt`), keep private age identities
outside the production host and never mount them into CaloGraph runtime
services or `backup-agent`, then deliberately enable the Compose `backup`
profile.

Keep `BACKUP_INCLUDE_SECRETS=false`. The production example documents
`BACKUP_SCHEDULE_TIME=02:30`, `BACKUP_RETENTION_DAYS=30`,
`BACKUP_STATUS_MAX_AGE_SECONDS=172800`,
`BACKUP_FRESHNESS_THRESHOLD_SECONDS=172800`, and the
`CALOGRAPH_TIMEZONE=Europe/Berlin` default. It also documents
`BACKUP_RESTORE_TEST_STATUS_FILE=/var/lib/calograph-backups/status/restore-test.json`
and `BACKUP_RESTORE_TEST_INTERVAL_DAYS=90`; the optional
`BACKUP_DATABASE_VERIFICATION_STATUS_FILE=/var/lib/calograph-backups/status/database-verification.json`
and
`BACKUP_SECRETS_VERIFICATION_STATUS_FILE=/var/lib/calograph-backups/status/secrets-verification.json`
are kept in the shared status volume. Optional backup-agent limits are
`BACKUP_AGENT_MEMORY_LIMIT=512m`, `BACKUP_AGENT_CPU_LIMIT=1`, and
`BACKUP_AGENT_PIDS_LIMIT=128`.

v0.6.2 adds no database migration. The existing Alembic head
`20260901_0022` remains current, so no new migration is required.

## [0.6.1] - 2026-09-01

### Added

- Added fail-closed, invitation-preserving browser first-run administrator setup
  at the login entry point, sharing atomic initialization semantics with CLI
  `create-user`.
- Added the per-user `highlight_over_budget` dashboard preference with
  serialized partial profile updates and accessible rollback/retry feedback.
- Kept portable export format version 3 stable; the presentation-only dashboard
  preference is intentionally excluded from portable archives.
- Hardened GHCR cleanup with a 24-hour grace period, exact release-tag/digest
  protection, untagged-referrer skipping and release-promotion concurrency.
- Reworked the README around the multi-user product model, browser-first local
  setup, production deployment, and source-available licensing.
- Clarified Apple Health import, experimental YAZIO synchronization, data
  boundaries, and the operator-facing documentation links.

### Upgrade notes

#### Required configuration changes

Existing installations must run the migration to `20260901_0022` before using
the 0.6.1 application. Keep browser bootstrap disabled for production unless a
controlled first-run window is explicitly intended.

#### New environment variables

`INITIAL_ADMIN_SETUP_ENABLED` defaults to `false`. `.env.example` enables it
for local browser setup; `.env.production.example` keeps it disabled.

#### Database migrations

Migration `20260901_0022` adds the non-null, default-false
`users.highlight_over_budget` preference and the instance bootstrap marker.
Existing users retain the default `false`; existing installations with users
are treated as initialized.

#### Operator action required

Apply migrations, review the environment setting, and verify trusted hosts and
origins before exposing the login page. After the first administrator exists,
leave bootstrap disabled and create later accounts only through invitations.
Review the GHCR cleanup dry-run output before enabling scheduled deletion; the
policy now uses a 24-hour grace period and never deletes untagged records.


## [0.6.0] - 2026-08-31

### Changed

- Refined the Account Center to match the Admin shell with grouped navigation, Phosphor icons, responsive mobile navigation, route-aware focus management, and keyboard-accessible active states.
- Added personal profile data and account-scoped profile settings while preserving legacy profile values during import and normalization.
- Added target-weight goals with no target, a fixed target, or an ordered target range, including target history support.
- Added guided multi-stage onboarding for personal details, required targets, optional security factors, and completion.
- Added Metric/Imperial unit-system selection for height and weight preferences.
- Polished the Account and Settings UX with consistent navigation, forms, responsive layouts, and account actions.
- Renamed the default diet label to `Standard (mit Fleisch)` / `Standard (with meat)` and restored the achievement title `Make a Wish` in German.

### Configuration / Environment

- Bumped application, package, API, and development Compose fallback versions to `0.6.0`.
- Made bind-address and timezone values optional example overrides so Compose defaults remain authoritative.

## [0.5.0] - 2026-08-26

### Added

- Added a documented, machine-readable ZIP export of each user's CaloGraph data under Account.
- Added a dedicated administrator area for users, invitations, sign-in audit events, and safe system status.
- Added administrator App-Logs with filtering and bounded in-memory retention.
- Added persistent security-audit history with bounded retention.
- Added a separate CSV archive export and validated, idempotent CaloGraph backup import with preview.
- Added operational backup/restore documentation for encrypted PostgreSQL backups and isolated recovery checks.
- Added persistent, timezone-aware authenticated usage-day tracking for usage achievements.
- Added new achievements covering authenticated usage, activity credits, long-term history, budget revisions, exports, portable restore, MFA, and passkeys.
- Added visible and hidden achievements: One Week In, Going Steady, Century Club, Long-Term Relationship, More Headroom, Room to Move, The Big Picture, Change of Plans, Ordered Takeout, Spreadsheet Ready, Welcome Back, Double Locked, Password? What Password?, and Déjà Vu.

### Changed

- Large data exports are streamed through the backend and documented reverse-proxy path.
- Added a shared responsive period filter for the Micronutrients, Trends, Weekdays, and Daily analytics views, including URL-preserved All and Individuell state, while preserving the full desktop DateFilter.
- Kept activity-credit budget presentation consistent across dashboard, weekly, calendar, target-history, and trends analytics.
- Made external GitHub release-status checks opt-in to avoid unsolicited outbound metadata requests.

### Configuration / Environment

- The development Compose fallback version is now `0.5.0`; production image tags remain operator-selectable through `CALOGRAPH_VERSION`.
- The Compose fallback for `SESSION_IDLE_TIMEOUT_HOURS` is now 168 hours (seven days) instead of 24 hours. Explicit operator values are unchanged.
- Added optional Security-Audit settings with defaults `SECURITY_AUDIT_RETENTION_DAYS=90`, `SECURITY_AUDIT_GEOIP_PROVIDER=disabled`, `SECURITY_AUDIT_GEOIP_TIMEOUT_SECONDS=2`, and `SECURITY_AUDIT_GEOIP_CACHE_SECONDS=3600`.
- Added `RELEASE_STATUS_ENABLED=false`; external GitHub release checks require explicit opt-in.
- `CALOGRAPH_PUBLIC_URL` remains a required production deployment setting and is not a new E2E-only requirement.

Existing v0.4.2 installations do not need new environment values for the default
behavior. Run the database migrations through the normal upgrade path before
starting the updated application. No proxy rule change is required when the
documented reverse-proxy configuration is already in use.

### Fixed

- Kept deleted-user audit events valid after hard deletion by retaining the pseudonymous target snapshot without a dangling user foreign key.
- Fixed the dashboard All period to respect the analytics range limit and trigger the explicit all-history achievement path.
- Fixed ChartPanel initialization when an initially empty card receives data later, including observer and chart cleanup on disposal.
- Updated Alpine runtime packages during image builds to include current security fixes.

### Database / Migrations

- Added persistent Security-Audit storage through migration `20260824_0017_security_audit_events`.
- Added persistent authenticated Usage Days through migration `20260826_0018_usage_days`.
- The v0.5.0 Alembic head is `20260826_0018`; existing installations must run the normal database upgrade before application startup.

### Upgrade Notes

- **ACTION REQUIRED:** run `alembic upgrade head` using the normal deployment path before serving v0.5.0.
- No new required environment variables are introduced for the default behavior.
- Existing explicit `SESSION_IDLE_TIMEOUT_HOURS` values are preserved; only the Compose fallback changes.
- `RELEASE_STATUS_ENABLED` remains disabled unless an operator explicitly opts in.
- No proxy rule change is required with the documented reverse-proxy configuration.
- No breaking API or database downgrade path is introduced.

## [0.4.2] - 2026-08-23

### Fixed

- Fixed activity-aware calorie labels, tables, and budget series so activity-specific values are shown only when activity calories were actually credited, including historical mixed periods.
- Fixed the sidebar version display by deriving it from the frontend package version and added regression coverage to prevent hardcoded release versions.

### Changed

- Increased the default session idle timeout from 24 hours to seven days while keeping the 30-day absolute session lifetime.
- Updated the development environment's pip to 26.2.1 so the complete dependency audit no longer reports PYSEC-2026-3721.

## [0.4.1] - 2026-08-20

### Changed

- Updated the backend runtime server to Uvicorn 0.52.3.
- Refreshed the backend test, type-checking, and linting toolchain.
- Updated the GitHub Actions uv setup integration to v10.0.1.
- Updated frontend Intlify development types to 11.4.8.

## [0.4.0] - 2026-08-19

### Added

- Added user-scoped, historically versioned activity-energy credit from one
  selected Apple Health, Health Auto Export, or YAZIO source to effective
  calorie budgets, including source-aware analytics, calendar and weekly
  presentation.
- Added an all-time Trends budget balance with tracked, within-budget,
  over-budget, and over-maintenance day counts using historically effective
  budgets.

### Changed

- Finalized activity-credit presentation across overview, target history, daily
  view, calendar, weekly detail, and trends while keeping weekday analysis and
  data-status/import pages focused on their existing aggregations.
- Updated the README and scope documentation; production examples continue to
  default to `latest` with optional `CALOGRAPH_VERSION=vX.Y.Z` pinning.

### Fixed

- Correctly convert small-calorie (`cal`) energy units to kilocalories.
- Clarify that the Daily nutrition-source filter does not override the
  independently versioned activity source.
- Bound all-time Trends budget-balance processing to tracked nutrition days
  instead of materializing every calendar day across the full history.
- Restored `mg`/`µg` to gram conversions while retaining the energy-unit
  normalization.
- Clarified that Trends budget-balance classes are mutually exclusive.

## [0.3.8] - 2026-08-16

### Added

- Added user-scoped achievements with historical reconciliation, progress,
  hidden discoveries, and localized frontend cards.

### Changed

- The production environment template now leaves `CALOGRAPH_VERSION` unset
  by default, so Compose uses the public `latest` image until an operator
  deliberately selects a reviewed release tag.
- Grouped imports, data status, budgets and targets, and account navigation at
  the bottom of the sidebar while keeping analytics and achievements in the
  primary navigation.

### Security

- Hardened achievement reconciliation against stale revoked sessions, hidden
  achievement metadata disclosure, and expensive repeated full-history scans.
  Achievement listing and reconciliation now share user- and IP-based limits.

## [0.3.7] - 2026-08-15

### Changed

- Compatible maintenance dependencies were refreshed without introducing
  deferred major-version upgrades.
- Release tagging and GitHub Release creation now use the scoped repository
  owner release identity while the normal GitHub Actions token remains
  restricted for release metadata operations.

### Fixed

- The daily view shows the newest day first by default and allows every visible
  column to be sorted with deterministic handling of missing values.
- Desktop and mobile CaloGraph branding now link back to the overview.

### Security

- Apple Health ZIP imports process `export.xml` through a single bounded
  decompression stream and roll back failed ZIP imports atomically.
- The expanded ZIP budget is reduced to 512 MiB.
- Large Apple Health uploads are limited to one concurrent connection per
  trusted client IP and two globally, with the backend temporary-storage
  budget validated for that concurrency.

## [0.3.6] - 2026-08-14

### Changed

- CI now builds runtime images once and publishes the exact tested and scanned
  artifacts instead of rebuilding them during publication.
- Releases now use a gated manual promotion workflow that validates the exact
  successful main build, immutable image digests, provenance, and SPDX
  attestations before promoting version and latest tags.

### Fixed

- CSRF tokens now remain stable across browser tabs within the same session,
  preventing one tab from invalidating another tab's authenticated mutations.
- Stale CSRF state can recover once after an explicitly confirmed CSRF
  validation failure without retrying mutations after transport, origin,
  authentication, or server failures.

## [0.3.5] - 2026-08-14

### Added

- Account settings now allow users to change their password securely.
- Budget and target history entries can now be removed with protected history
  relinking and confirmation.

### Changed

- YAZIO initial-import progress and connection feedback are now shown directly
  in the YAZIO account section.
- Mobile form controls use touch-friendly input sizing to avoid unintended
  browser focus zoom.

### Fixed

- Transient network, proxy, and server errors no longer incorrectly invalidate
  authenticated sessions.
- Short transport interruptions on idempotent reads are retried once while
  mutating requests are never automatically repeated.
- Session restore and CSRF refresh handling is more resilient to concurrent and
  stale requests.
- Target history deletion now preserves consistent validity ranges and user
  isolation.

## [0.3.4] - 2026-08-13

### Added

- German and English localization with persistent per-user language preferences.

### Changed

- Public authentication flows now use a consistent English interface; language
  selection is managed from the authenticated account settings.
- Weekly budget charts can highlight over-budget weeks and respect the
  configured week start.
- Mobile navigation and header branding were simplified.
- Initial YAZIO history synchronization now provides clearer background progress
  feedback.
- CI pins the Playwright package and browser image to the same version.

### Fixed

- Authentication, session, CSRF, and profile/locale race conditions can no
  longer let stale responses overwrite newer session state.
- API errors now use stable problem types for localized frontend messages.
- Localized setup E2E selectors correctly handle unit-bearing labels.

## [0.3.3] - 2026-08-12

### Changed

- YAZIO setup now requires an explicit historical start and end date.
- Historical YAZIO backfills are exclusively explicit range jobs; long ranges
  remain resumable and are split into consecutive requests of at most 366 days.
- The import interface automatically refreshes running historical jobs.

### Fixed

- Valid YAZIO days without entries are no longer treated as import failures.
- Migration `20260812_0014` neutralizes legacy full- and initial-history states
  from v0.3.2.
- Import-page polling stops correctly when the view is unmounted.

## [0.3.2] - 2026-08-12

### Added

- Added persistent, resumable YAZIO history synchronization with complete-history
  and user-selected date-range backfills. Long backfills are split into
  consecutive 366-day requests with persisted queue, cursor, completion, and
  retry state.
- Added historical-sync controls and progress/error status to **Importe**, plus
  `sync-yazio-history` CLI support for complete and date-range jobs.
- Added deployment-wide `YAZIO_SYNC_INTERVAL_HOURS=6` and `YAZIO_SYNC_DAYS=7`
  defaults. Connections may retain explicit per-connection overrides.
- Added migration `20260812_0013` for existing v0.3.1 YAZIO connections. They
  inherit the deployment defaults without an automatic full-history job; newly
  configured connections can receive their initial full-history import.

### Changed

- Improved the YAZIO scheduler heartbeat and health checks while historical
  jobs run, without blocking other eligible connections.

### Security

- Protected history queueing with CSRF validation, user-scoped operation locks,
  existing rate and global-concurrency limits, and resumable jobs that do not
  expose credentials.


## [0.3.1] - 2026-08-11

### Changed

- Updated the supported FastAPI, Alembic, pydantic-settings, Uvicorn, Vue,
  Vite, ESLint, typescript-eslint, vue-tsc, Playwright, test-tooling, and
  GitHub artifact-attestation dependencies.
- Moved the five test and E2E services out of production Compose; they now
  live in the explicit profiles of `docker-compose-dev.yml`, with matching
  Make and script consumers.
- Simplified the README header navigation and documented the production/test
  Compose boundary.

### Fixed

- Prevented the pydantic-settings debug mode from emitting raw settings-source
  values, including secrets, through application logging.
- Aligned SQLAlchemy constraint metadata with the existing PostgreSQL schema,
  enabled `alembic check` in CI, and adopted Alembic's current path-separator
  configuration without creating a migration.

## [0.3.0] - 2026-08-11

### Added

- Added atomic administrator APIs for account deactivation, safe reactivation,
  and irreversible deletion of already inactive users, with cross-worker
  operation locks, last-administrator protection, and pseudonymous audit
  events.
- Added administrator-issued, single-use account recovery links with
  policy-checked password replacement, uniform public failures, per-client and
  per-token rate limits, and explicit administrator reactivation.
- Added freshly reauthenticated administrator operations for authenticator
  reset and irreversible account deletion, plus matching CLI recovery and
  authenticator-reset commands.
- Added a German administrator interface for multi-user invitations and account
  lifecycle operations, transient recovery-link handoff through URL fragments,
  and an unauthenticated password-recovery page that never signs in or
  reactivates the account.
- Added a dedicated required first-login setup screen for accounts without a
  nutrition target, using the existing user-scoped target history API.
- Added locale-independent German calendar-date entry with manual
  `TT.MM.JJJJ` input and an optional native calendar picker.

### Changed

- Deactivation now invalidates sessions, API tokens, open invitations, and
  pending WebAuthn challenges while preserving nutrition data and
  authentication factors; YAZIO synchronization remains paused after
  reactivation until explicitly reconfigured.
- User lifecycle serialization now also covers recovery issuance and
  completion, authenticator reset, and destructive reauthentication so those
  operations cannot race across API, CLI, imports, or the YAZIO scheduler.
- New account registration and CLI user creation no longer persist synthetic
  2200 kcal / 140 g nutrition targets.
- The central password policy now rejects obvious repetition and sequence
  patterns across registration, password changes, recovery, and CLI creation
  while retaining long passphrases and password-manager values.

### Fixed

- Allowed calorie budgets below, equal to, or above the optional maintenance
  estimate while retaining budget-first calendar classification.
- Standardized visible German calendar dates as `TT.MM.JJJJ` (or `TT.MM.` on
  compact axes) without changing ISO API values.

### Security

- Hardened Apple Health ZIP imports so malformed archive metadata and integrity
  failures are rejected before any samples are persisted.
- Added pseudonymous security events for YAZIO credential-decryption failures
  and expanded privileged account-operation coverage without logging secrets
  or user-owned nutrition values.
- Hardened encrypted database backups by authenticating and fully processing
  the PostgreSQL archive before publishing the final backup and checksum.
- Resolved known backend and frontend dependency advisories and extended CI
  coverage for account-lifecycle migrations and exact release candidates.
- Reserved login account attempts before password verification and capped
  concurrent Argon2 work across backend workers to prevent parallel
  rate-limit bypasses and authentication-driven resource exhaustion.

## [0.2.2] - 2026-08-03

### Changed

- Disabled generated OpenAPI routes by default while keeping an explicit
  development and restricted-operator opt-in.
- Decoupled HSTS from `includeSubDomains` so descendant-host enforcement is a
  deliberate deployment decision.
- Reduced authentication database writes by persisting session and import-token
  activity at most once every five minutes.
- Added deployment-specific Nginx upload guidance and a JSON-log-compatible
  optional Fail2ban example.
- Made public GHCR `latest` images the Compose default while retaining release
  tag pinning and separate local development image names.
- Switched operational Compose services to the explicit
  `postgres:18.4-alpine` tag instead of a manifest digest.
- Kept private pre-publication image jobs green by deferring GitHub artifact
  attestations until the repository is public; release tags still publish both
  their version and `latest` with provenance and SBOM attestations.
- Added the PolyForm Noncommercial 1.0.0 source-available license, contribution
  terms, container license metadata, and explicit third-party attribution for
  the separately maintained MIT-licensed `yazio-exporter` dependency.
- Added a project-specific community code of conduct and prominent links to
  the conduct, contribution, license, and security policies.
- Included the license and notice files shipped by production dependencies in
  both runtime images.
- Made release publication transactional: immutable commit images are scanned
  and attested before `edge`, version, or `latest` tags are promoted, and a
  release tag must match both application versions.
- Pinned the production environment template to `v0.2.2` while retaining the
  convenient `latest` Compose default for local and first-run setups.
- Made the documented Nginx HTTP redirect use the configured canonical host
  instead of reflecting the request's Host header.

## [0.2.1] - 2026-08-03

### Security

- Restricted forwarded-header trust to the exact frontend proxy address and
  made the bundled Nginx replace inbound forwarding and request identifiers at
  the application trust boundary.
- Added bounded request identifiers and structured, pseudonymous security
  events for authentication, throttling, account administration, YAZIO,
  uploads, and imports, together with monitoring and Fail2ban guidance.
- Replaced deterministic email-derived YAZIO source identifiers with opaque
  per-user identifiers and added a collision-safe migration for existing
  records without exposing the original email address.

## [0.2.0] - 2026-07-29

### Changed

- Consolidated backend and frontend container builds into a central,
  multi-stage Dockerfile with separate development, test, and runtime targets.
- Made backend image metadata, runtime UID/GID, worker count, logging, and
  Uvicorn timeouts configurable through Docker Compose.
- Routed containerized backend checks through a development-only image that
  includes the test, lint, and type-check dependencies.
- Excluded environment-specific `.env` variants from the shared Docker build
  context so frontend values cannot be embedded into production assets.
- Switched the frontend runtime to the purpose-built, unprivileged NGINX image
  and moved all writable PID and temporary paths to its ephemeral `/tmp`.

### Security

- Split login throttling into independent IP and account buckets, normalized
  IPv6 clients to `/64`, and made PostgreSQL counter updates atomic.
- Removed the login timing oracle with a dummy Argon2 verification, added
  temporary password-change throttling, pseudonymous authentication events,
  `Retry-After` responses, and automatic cleanup of expired buckets.
- Bounded historical imports with a 500-MiB upload limit, a single ephemeral
  tmpfs spool, proxy concurrency and application rate limits, streamed XML,
  capped parser diagnostics, and bulk database writes in 500-record batches.
- Preserved completed import checkpoints under the explicit `partial_failed`
  status so interrupted Apple Health imports can be retried idempotently.
- Wrapped the unofficial YAZIO client in a CaloGraph-owned transport with
  explicit network timeouts, rejected redirects, no authentication retries,
  and parent-enforced operation deadlines.
- Added independent per-user and per-IP limits for YAZIO credential setup and
  manual sync, PostgreSQL advisory-lock concurrency control, a temporary
  provider circuit breaker, account-specific credential-failure pauses, and a
  `YAZIO_ENABLED` operational kill switch without introducing Redis.
- Made the runtime environment explicit and added fail-closed production
  validation for HTTPS, secure cookies, HSTS, secrets, database credentials,
  request allowlists, YAZIO encryption, and upload-capacity relationships.
- Replaced the fixed Nginx upload ceiling and backend tmpfs size with validated
  byte settings while preserving the 500-MiB Apple Health and 2-GiB streamed
  ZIP defaults.
- Moved invitation secrets from URL paths into browser-only fragments, exchanged
  them for a signed ten-minute `HttpOnly` registration state, and removed query
  strings plus legacy invitation tokens from the bundled Nginx access log.
- Added typed validation boundaries for every JSON import format, enforced
  database-sized identifiers, IANA timezones, and decimal ranges before
  persistence, and converted malformed authenticated imports into safe `422`
  responses without reflecting submitted values.
- Segmented proxy, database, and scheduler-egress traffic across dedicated
  Docker networks, dropped unnecessary Linux capabilities from every runtime
  container, and added optional per-service memory, CPU, and PID ceilings.
- Replaced runtime secret environment values and password-bearing database
  URLs with service-scoped Compose Secret files, including role-specific
  production validation for the YAZIO scheduler.
- Added directly streamed `age` encryption for database and
  environment/secret-file backups, authenticated verification and restore,
  and non-destructive migration helpers for existing plaintext dumps and
  legacy `.env` secret values.
- Pinned destructive unit-test setup to an in-memory SQLite database even when
  the invoking shell exports a deployable `DATABASE_URL`, with a second
  fail-closed guard immediately before schema reset. PostgreSQL integration
  tests additionally require an explicit destructive-test opt-in, two identical
  URLs, an allowlisted local host, and a database name ending in `_test`.
- Restored one shared rate-limit HMAC secret for backend and scheduler YAZIO
  circuit-breaker buckets without exposing the browser session secret.
- Added an iterative pre-Pydantic limit over every raw YAZIO container entry
  and removed sorted day/micronutrient materialization.
- Raised new single-factor passwords to 15 characters, added a local hashed
  common-password blocklist, switched production sessions to a secure
  `__Host-` cookie, and added server-enforced idle/absolute expiry plus hourly
  session cleanup.
- Added optional TOTP authentication with a dedicated encryption key, strict
  short-lived login challenges, replay protection, one-time recovery codes,
  management rate limits, session revocation, and an explicit administrative
  recovery command.
- Added passwordless passkey authentication with discoverable credentials,
  required user verification, exact RP/origin binding, one-time database-backed
  challenges, sign-counter tracking, per-IP throttling, and account-level
  registration and revocation controls.
- Revalidate cached frontend authentication on every protected navigation and
  clear local user/CSRF state plus return to login when a protected API reports
  an expired or revoked session.
- Added regression coverage proving a successful password change invalidates
  every existing browser session before the new password can sign in.
- Pinned every GitHub Action and container base to immutable revisions, added
  weekly Dependabot maintenance, and forced the affected development-only
  `brace-expansion` tree onto the patched 5.0.8 release.
- Moved the backend build and runtime to pinned Alpine 3.23 after the current
  Debian slim base failed the strict image gate on 23 unfixed high/critical OS
  findings; both final runtime images now pass that gate without exclusions.
- Added production and full-tree npm/Python audits, full-history Gitleaks
  scanning, and blocking high/critical Trivy checks for both runtime images.
- Added exact-image browser and production-smoke gates before GHCR publication,
  SPDX SBOM artifacts, and Sigstore-backed build/SBOM attestations.
- Added conservative GHCR retention that preserves every release-tagged image
  and tagless attestation record while aging out old non-release builds.
- Restored YAZIO synchronization after strict import validation exposed binary
  float artifacts, while retaining range and precision rejection for unsafe
  values and no longer marking fully rejected payloads as successful syncs.

## [0.1.2] - 2026-07-27

### Added

- Added a dashboard screenshot to the README.
- Added an explicit 60-day YAZIO history backfill to the micronutrient
  analysis.
- Added an optional, versioned maintenance-calorie estimate to budget settings.

### Changed

- Standardized public project documentation on English while keeping the
  application interface German.
- Standardized the production and development Compose entrypoints, now named
  `docker-compose.yml` and `docker-compose-dev.yml`.
- Documented the work-in-progress status and planned per-account language
  selection.
- Added a canonical `CALOGRAPH_PUBLIC_URL` for externally shared links,
  including user invitations.
- Restricted Uvicorn forwarded-header handling to configured proxy networks
  instead of trusting every sender.
- Moved the micronutrient explanation below the values and made the EU
  reference bars and coverage requirements explicit.
- Changed the calendar to calendar-month navigation with budget-based
  green/orange/red classifications and clearer summary metrics.
- Added week and custom date ranges to weekday analysis and moved the calendar
  directly below weekday analysis in the sidebar.
- Reworked the public entry screen into a minimal sign-in method selection;
  credentials appear only after choosing password sign-in.

### Fixed

- Corrected YAZIO micronutrient values from their gram source unit to canonical
  milligrams or micrograms, including a migration for existing samples.
- Corrected calendar average calculations for decimal values returned by the
  API.
- Corrected the daily calorie average for decimal values returned by the API.

## [0.1.1] - 2026-07-23

### Added

- Personal user accounts with invitations and strictly isolated nutrition data.
- Manual and scheduled YAZIO sync with encrypted credentials, a six-hour
  interval, and randomized scheduling.
- Micronutrient analysis for vitamins and minerals with data coverage and a
  neutral EU NRV comparison.
- Versioned calorie and macronutrient budgets with accurate daily and weekly
  calculations.
- Operations, backup, restore, and update documentation with supporting
  scripts.

### Changed

- Redesigned the nutrition overview, weekly view, calendar, trends, and data
  quality screens.
- Data status now reports whether nutrition data exists and no longer treats
  low values as incomplete.
- Removed activity, hydration, and weight data from import, analysis, and the
  interface.
- Replaced placeholder branding and application icons with the CaloGraph
  assets.

### Security

- YAZIO credentials are stored encrypted.
- Imports, targets, and analytics are consistently scoped to their user.

[Unreleased]: https://github.com/tarantila/CaloGraph/compare/v0.8.0...HEAD
[0.8.0]: https://github.com/tarantila/CaloGraph/compare/v0.7.2...v0.8.0
[0.7.0]: https://github.com/tarantila/CaloGraph/compare/v0.6.5...v0.7.0
[0.6.5]: https://github.com/tarantila/CaloGraph/compare/v0.6.4...v0.6.5
[0.6.4]: https://github.com/tarantila/CaloGraph/compare/v0.6.3...v0.6.4
[0.6.3]: https://github.com/tarantila/CaloGraph/compare/v0.6.2...v0.6.3
[0.6.2]: https://github.com/tarantila/CaloGraph/compare/v0.6.1...v0.6.2
[0.6.1]: https://github.com/tarantila/CaloGraph/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/tarantila/CaloGraph/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/tarantila/CaloGraph/compare/v0.4.2...v0.5.0
[0.4.2]: https://github.com/tarantila/CaloGraph/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/tarantila/CaloGraph/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/tarantila/CaloGraph/compare/v0.3.8...v0.4.0
[0.3.8]: https://github.com/tarantila/CaloGraph/compare/v0.3.7...v0.3.8
[0.3.7]: https://github.com/tarantila/CaloGraph/compare/v0.3.6...v0.3.7
[0.3.6]: https://github.com/tarantila/CaloGraph/compare/v0.3.5...v0.3.6
[0.3.5]: https://github.com/tarantila/CaloGraph/compare/v0.3.4...v0.3.5
[0.3.4]: https://github.com/tarantila/CaloGraph/compare/v0.3.3...v0.3.4
[0.3.3]: https://github.com/tarantila/CaloGraph/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/tarantila/CaloGraph/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/tarantila/CaloGraph/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/tarantila/CaloGraph/compare/661990b...v0.3.0
[0.2.2]: https://github.com/tarantila/CaloGraph/compare/55fc57d...661990b
[0.2.1]: https://github.com/tarantila/CaloGraph/compare/v0.2.0...55fc57d
[0.2.0]: https://github.com/tarantila/CaloGraph/compare/v0.1.2...v0.2.0
[0.1.2]: https://github.com/tarantila/CaloGraph/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/tarantila/CaloGraph/compare/b4ca2cf...v0.1.1
