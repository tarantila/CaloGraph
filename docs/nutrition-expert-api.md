# Nutrition Expert application contracts

The Expert provides a bounded, account-scoped canonical nutrition-day read and
durable chat/analysis runs. The read endpoint itself performs no model calls and
remains live data rather than a completed all-history assessment. The run service
builds an internal selected-history context and dispatches only after checking the
current account, provider configuration and purpose-specific data permission.

## Shared service boundary

`app.expert.service.NutritionExpertReader` binds the authenticated owner at the
adapter boundary. `get_nutrition_days(NutritionDaysQuery)` returns the same typed
application result to REST or a later curated internal tool adapter. It does
not call the REST API, accept a caller-selected account, or implement another
provider resolver. There is no MCP runtime dependency or MCP endpoint.

The same owner-bound service exposes `get_weight_history(WeightHistoryQuery)`
for the internal subscription tool. It composes the existing canonical
`read_weight_history` source-coherent reader and never derives values from
another provider or performs weight arithmetic. Its inclusive range is 1–365
account-local dates, paged at up to 31 calendar days. Every day is returned;
missing values are null, present values are canonical decimal kg with the
actual daily provider, and evidence is emitted only for present points.
`selected_provider` preserves whether the canonical resolver selected a source,
including when that source has no points in the requested interval. A missing
selection is a static unavailable result. Pagination is live and does not
guarantee one snapshot across requests.

The same owner-bound service exposes `get_activity_history(ActivityHistoryQuery)`
as a bounded canonical activity read. Its inclusive range is 1–365 account-local
dates, paged at up to 31 calendar days. Every day is returned; missing values are
null, present values are canonical decimal kcal with the selected provider, and
evidence is emitted only for present points, including explicit zero. The read
pins the selected provider's current source instance and never fills gaps from a
lower-priority provider or adds providers together. It reports recorded active
energy only; it does not calculate an effective budget or energy deficit.

`get_target_history(TargetHistoryQuery)` reads 1–365 inclusive account-local
dates in pages of up to 31 days. It returns every page day, with a reference to
that day's historically valid base-target evidence or `null` when no target
applies. Evidence contains only calories, maintenance, protein, carbohydrates,
fat and fiber targets, plus the actual half-open validity interval. Optional
unset values stay null and explicit zero stays present. `comparison_basis` is
`base_target_without_activity_credit`; this read does not calculate an effective
budget or energy deficit. The owner-bound query selects only winning intervals
needed by the page and never exposes target weight, water or activity
configuration.

`get_nutrient_coverage(NutrientCoverageQuery)` reads one catalogued
micronutrient over 1–365 inclusive account-local dates. It reuses the canonical
micronutrient reader's per-day whole-provider winners to count nutrition days
and nutrient-bearing days in the same read. Its single aggregate record reports
the total, mean across recorded nutrient days, coverage against nutrition days,
and the contributing providers. Missing values remain absent; an explicit zero
counts as recorded. Coverage describes recorded-value presence only and cannot
establish diary completeness, nutrient adequacy, deficiency, or supplement need.
The tool is available whenever the nutrition domain is enabled, independently
of meal-name permission, and returns no daily series.

`get_period_summary(PeriodSummaryQuery)` summarizes the seven safe core
nutrition metrics over 1–365 inclusive account-local dates. It returns each
metric's recorded-day count, total, mean across recorded days, and canonical
unit, plus calendar-day count, nutrition days with any of those metrics, and
the actual daily winning-provider coverage. An explicit zero is recorded;
absent metric values do not enter that metric's count or arithmetic. Nutrition
days with data counts days with at least one of the seven metrics, while
provider coverage counts every day with a canonical provider winner, including
days whose winner has only other nutrients. Neither count establishes diary
completeness. The bounded summary returns no daily series, meal details,
targets, profile, weight, or activity and makes no target, adequacy, or
deficiency assessment. Its seven evidence references are scoped to this live
read, which is not a cross-call snapshot.

`compare_periods(ComparePeriodsQuery)` reads two chronological, non-overlapping
inclusive account-local periods, each 1–365 days. The periods may have unequal
lengths and may have a gap; each is read separately through the same canonical
summary reader, so calendar days across a gap are never materialized. For each
of the seven metrics it returns both periods' counts, totals, recorded-day
means, units and provider coverage, plus the signed difference
`comparison.mean - baseline.mean`. A difference is null if either period has
no recorded value for that metric; an explicit zero remains recorded. The
result describes recorded values only and does not state percentage change,
diary completeness, target adherence, adequacy, deficiency, causation or
improvement. The two live reads are not an atomic cross-range snapshot, and a
failure in either read fails the whole tool call.

The service composes the existing canonical source selection and nutrition
reader. One provider owns each whole nutrition day. Missing secondary values
remain null; a lower-priority provider cannot fill them. Explicit zero remains
present evidence. Conflicts fail the read instead of returning a partial page.
The read excludes meal names and profile information, and skips meal-detail
loading entirely. It never imports, projects, or changes nutrition evidence.

`get_meal_evidence(MealEvidenceQuery)` is a separate internal read for one
account-local day. It uses the same canonical provider selection and day reader
with named meals enabled, so only safe named events from that day's winning
provider/source are returned. The page carries the actual day winner, including
`null` when the day has no winner; a winner with no safe names returns an empty
meal page. Each record contains only its event UUID, date, provider, display
name, optional meal type/time and serving, and the seven safe event-level
nutrition metrics. Decimal values remain decimal strings in tool responses.
Events are ordered by UUID and pages contain at most 20 records (10 by default).
The exclusive cursor must still name a meal in the current live result, so a
removed or otherwise stale event cannot skip current rows. These records are
bounded evidence, not a complete food diary, and meal values are never summed
or used to derive day totals. This capability is advertised and executed only
when the captured run preferences include both nutrition and meal names; the
executor rechecks both under the account-operation lock before reading.

`app.expert.tools.NutritionExpertToolExecutor` is an internal foundation for the
allowlisted `get_nutrition_days`, `get_period_summary`, `compare_periods`, `get_activity_history`, `get_meal_evidence`,
`get_nutrient_coverage`, `get_target_history`, and `get_weight_history` reads. Its provider-neutral call/result
contracts validate untrusted JSON, bind the owner at construction, recheck the
active account and matching data-domain preference under the shared account-operation lock,
and return the same bounded canonical page or a static error code. This executor
is used by the shared bounded native run loop when nutrition, targets, weight,
or activity is enabled for ChatGPT-plan, OpenAI API-key, and Anthropic API-key connections. Each
provider wrapper validates its continuation before any tool read; the common
loop owns domain gating, output bounds, run-local evidence IDs and persisted
read snapshots. API-key sends reauthorize the owned current credential and
compare it with the key captured for that run. It
adds no REST route, MCP runtime, or public schema and exposes no arbitrary
execution, SQL, file-system or network capability.

`app.ai.openai_tools.generate_openai_tool_turn` is a private stateless transport
foundation for OpenAI API-key Chat Completions function calls. It sends one
request and returns either a final generation result or up to four validated,
unexecuted tool calls with a private continuation. Callers must reauthorize
every send and execute tools separately; the transport does not grant consent
or account access. The continuation is structurally bound to its owner,
connection, run, configuration version, requested model, and original request
and tool definitions. It is private application state, not proof that state
received from a browser or other untrusted source is authentic. The run loop
also validates the full continuation against the captured owner, connection,
invocation, configuration, request, tool catalog, round and calls before
executing tool reads. OpenAI API-key tool requests use the same strict private
ExpertAnswer response descriptor as ChatGPT-plan runs. API-key requests without
enabled tool domains retain one-shot generation without response-schema forcing.
The feature adds no public capability, route or schema.

Local and gateway connections use one-shot generation by default, including
when a supported data domain is enabled. Account owners may explicitly enable
`compatible_tools_enabled` for an individual connection to allow bounded
canonical tool reads. This is a configuration choice, not a check that the
server or selected model supports function calls or structured output. If the
setting is off, no tool definitions or forced response schema are sent. There
is no automatic retry that changes a rejected tool request into one-shot mode.
The setting is available only for local and gateway connections and changing
it increments the connection configuration version, so existing consent stays
bound to the previous configuration.
Protocol reference: [function calling](https://developers.openai.com/api/docs/guides/function-calling).

`app.ai.anthropic_tools.generate_anthropic_tool_turn` is the corresponding private,
stateless transport foundation for Anthropic Messages API client tools. It sends
one bounded request and returns either a final answer or up to four validated,
unexecuted tool calls with a private continuation. Each continuation is bound to
its owner, connection, invocation, configuration version, request, tool catalog,
and round; callers must reauthorize every send and validate the continuation
before any tool read. The adapter replays supported assistant text and tool-use
blocks in order, followed by correlated tool results. It rejects unsupported
content blocks and server tool calls, does not execute tools or read the database,
and adds no public capability, route or schema. Anthropic chat and analysis runs
use the shared bounded executor when a supported data domain is enabled. Its
private response-schema projection removes Anthropic-incompatible string and
array bounds while retaining them as schema guidance; the unchanged local
`ExpertAnswer` contract remains authoritative. Optional response schemas use
Anthropic's `output_config.format` JSON Schema form. References: [tool use](https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls),
[structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs).

`app.ai.gemini_tools.generate_gemini_tool_turn` is the corresponding private,
stateless transport foundation for Gemini `generateContent` function calling.
It sends one bounded request and returns either a final answer or up to four
validated, unexecuted tool calls with a private continuation. Continuations are
bound to the captured account, connection, invocation,
configuration, model, original request, tool catalog and round. Callers must
reauthorize sends and validate the continuation before reading data. The adapter replays
the exact accepted model parts in order, preserves native function-call IDs when
provided, and keeps any internal ID for ID-less calls out of the provider wire
format. It rejects unsupported content and incomplete function-call turns,
does not execute tools or read the database, and adds no public capability,
route or schema. Optional response schemas use `generationConfig.responseJsonSchema`
with `responseMimeType: application/json`. Gemini 3/4 chat and analysis runs use
this adapter only when at least one supported data domain is enabled. Gemini 2.x
and unrecognized model identifiers retain one-shot dispatch; this private family
gate does not assert live model capability. Native requests use the same strict
private `ExpertAnswer` descriptor as ChatGPT-plan requests. The local answer and
evidence validators remain authoritative for every provider response. References:
[Gemini function calling](https://aistudio.google.com/api-reference/generate-content/generate-content),
[structured output with tools](https://aistudio.google.com/docs/structured-output#tools),
and [schema limitations](https://aistudio.google.com/docs/structured-output#limitations).

## Internal whole-history context

`app.expert.context.ContextBuilder` is an owner-bound database reader. It accepts
the trusted owner and current typed preferences; it has no REST route, provider
client, or model dependency. It reads complete available selected history in
bounded 365-day chunks and fails explicitly if a required chunk is incomplete or
the history exceeds the supported span. Nutrition, weight, and activity summaries
compact older values by calendar year and retain monthly summaries for the latest
ten years. Recent daily details cover 31 account-local days. Older history is
not silently dropped to satisfy a recent-only limit.

Nutrition remains one canonical provider per whole local day. Missing evidence
stays null and explicit zero remains present. Weight follows the configured
per-day scalar provider priority and includes provider provenance. Activity uses
the selected canonical source instance and is not added to other providers.
Historical target comparison uses the effective base target interval without
activity credits; it is not an energy-deficit calculation. Profile and health
notes are read only when their corresponding domains are enabled. Building this
context does not grant permission to send it; the durable run service rechecks the
active account and purpose-specific consent immediately before an outbound send.

Formal analysis runs also include up to six deterministic nutrition check-in
windows calculated from the same complete canonical nutrition-day snapshot:
trailing 7 and 30 account-local calendar days, the immediately preceding
equal-length comparisons, and (after a prior successful analysis) the days since
that analysis's coverage end plus its preceding equal-length comparison. The
requested and actually covered dates and day counts are explicit. If available
nutrition history clips a requested period, only its covered interval is
summarized; a comparison wholly before the history start is marked unavailable,
not represented as zero. Missing days and per-metric presence remain visible;
presence does not establish a complete food diary. A same-day repeat is marked
as having no new calendar days and does not assert that records for that day
were unchanged. A future anchor is marked
invalid. These private windows add no reads, change no historical aggregate, and
are not populated for chat context. The long-term history remains available
alongside the windows.

Regression tests exercise successive formal analyses through canonical ingestion
and durable runs, including eight- and forty-day intervals, intervening chats and
unsuccessful runs, account isolation, and preference-version changes. They inspect
the outgoing context and persisted evidence using scripted providers.

Each private all-history micronutrient record also reports its own nutrition
history start/end and calendar span, the count of selected canonical nutrition
days, each nutrient's recorded-day count and coverage percentage, and its
contributing providers. The denominator is canonical nutrition days with a
selected whole-day provider, not the overall context span or calendar days;
earlier targets or weight data do not extend the nutrient period. Coverage means
only that a value was recorded. Missing values remain missing, while an explicit
zero is present. `mean_recorded` is the total divided by days that supplied that
nutrient, so it differs from legacy chart averages that use their existing
denominator. Neither measure establishes food-diary completeness, adequacy, or a
deficiency; neither may be used to infer supplement or medical needs. The
existing chart and its compatibility behavior are unchanged.

When weight or activity is enabled, formal analysis also receives up to six
scalar check-in windows over those same planned intervals, clipped independently
to that domain's canonical history start. They reuse the already-loaded daily
maps and do not issue additional reads. Each window carries covered dates,
measurement count, total, mean, minimum, maximum, unit, and per-provider coverage;
missing values remain null and an explicit zero remains present. Weight totals
are arithmetic sums, not weight change: comparisons should use means, counts,
dates, and provider coverage. Activity totals do not establish an energy deficit,
an effective historical budget, or causation. Disabled or record-free scalar
domains have no windows. These windows are not populated for chat and do not
change the monthly or yearly history summaries.

## Data-domain preferences

`GET /api/v1/settings/expert` returns the authenticated account's
`data_domains`, `include_meal_names`, and `configuration_version`. If no row
exists, the default enables nutrition, targets, weight, activity, profile, and
health context, with meal names enabled. `PUT` replaces these values and requires
the browser session's CSRF token. Domains are unique and returned in canonical
order; meal names require the nutrition domain. An identical write is a no-op
and preserves the version. A changed write increments it. Inactive accounts
cannot read or change preferences, and administrator status grants no access to
another account's settings. Saving preferences reads no health data and grants
no provider permission.

The account page at `/konto/nutrition-expert` exposes these preferences with
automatic, serialized saves and a single action to revoke all Nutrition Expert
data permissions across every provider. Revocation enumerates all pages of
consents owned by the signed-in account, revokes each still-unrevoked consent by
ID, and verifies the full list again before confirming success. An incomplete
read or any remaining consent does not confirm revocation and leaves the action
available for retry. Changing preferences does not grant or revoke permission
and makes no provider request.

Migration `20261114_0047` adds the owner-keyed preferences row. Revision
`20261124_0057` merges that migration branch with the retained consent
revocation branch without changing either migration's schema operations.

## REST contract

`GET /api/v1/expert/nutrition-days` uses operation ID
`expert_get_nutrition_days` and tag `Nutrition Expert`.

- `start` and `end` are required inclusive account-local dates, spanning 1–365
  calendar days. They are not UTC timestamps.
- `page_size` is 1–31, default 31. Calendar days without usable data are included.
- `after` is the exclusive date cursor returned as `next_after`; retain the
  original range. It must fall inside that range before its end.
- `next_after` is required and null on the last page. There are at most 31 day
  records and 217 numeric evidence records per response.
- Every metric field is required. Null means absent or unusable evidence.
  Decimal values serialize as strings, including explicit zero. Scale or
  exponent notation may be retained; parse these as decimal values.
  A present value is not proof of a complete food diary.
- `provider_key` names the actual daily winner, not just the preference head.
- Evidence IDs are references within this read, not stable snapshot identifiers.
  Evidence is emitted only for present values, including zero.
- Pagination reads live data. It does not guarantee one MVCC snapshot across
  requests and must not be represented as a completed all-history assessment.
- Browser-session authentication is required. Unknown query parameters,
  including `user_id` and `source`, are rejected.
- 401, 409, 422 and 503 return documented `application/problem+json` envelopes.
  Provider payloads and invalid input values are not echoed.

This read-only GET has no mutating POST or idempotency-key semantics. Durable
run writes use the UUID-addressed PUT resources described below, with explicit
replay and cancellation contracts. Future delegated access must
derive identity and scopes from its own authentication adapter, not reuse a
browser cookie or add an account argument to a tool.

## Provider contracts

`app.ai.contracts` defines typed, bounded requests, results, model capabilities,
usage and safe error classifications independently of any remote SDK. Unknown
limits and token usage remain unknown. ChatGPT-plan and OpenAI-API access are
distinct provider kinds. Merely listing a kind does not claim an implemented
or available adapter.

`FakeProvider` is dependency-injected for tests only. It is not registered in
the API, performs no network I/O, and does not retain prompts. Provider dispatch
supports one-shot generation, discovery and bounded native function-call turns.
Provider-neutral tool-call envelopes and the bounded Nutrition Expert read
executor exist internally. The subscription, OpenAI API-key, Anthropic API-key,
and Gemini API-key adapters each make
one native function-call send and return either a final answer or bounded calls with
private continuation state. A later caller must execute calls through the
allowlisted executor and reauthorize each subsequent send separately. The
local/gateway adapter uses the compatible Chat Completions function-call format
with private destination-bound continuation state. ChatGPT-plan, OpenAI API-key,
Anthropic API-key, eligible Gemini API-key, and explicitly opted-in local/gateway
chat and analysis runs advertise only tools whose data domains are enabled; target-only and
activity-only runs use the shared loop as well. Opaque provider
continuation stays in memory; successful authorized read snapshots are retained
in the existing account-local run context. The service checks the original
connection, consent, preferences, route, account and
current credentials before each provider send and tool read. The loop allows at most three
tool rounds and twelve calls, with bounded output and a 150-second overall
deadline. Tool failures expose only static error codes. A failure after a tool
round has advanced cannot fall back to another provider. Requests excluding
nutrition, targets, weight, and activity retain one-shot generation; providers
without an implemented tool adapter do not receive tools. Local/gateway runs
also retain one-shot generation unless `compatible_tools_enabled` is true.
Opted-in compatible configurations must support function calls and strict structured output; a
rejection ends the run without an automatic retry or downgrade. Configuration
and metadata checks do not prove this support. The experimental subscription
transport does not establish general provider tool capability or live
compatibility guarantees. ChatGPT-plan generation supports provisional response
text through the existing run status endpoint. Data
permissions have the separate contracts described below.

Each completed subscription tool round retains a bounded private continuation tied to its
account, connection, credential generation and model. Stateless follow-up sends
replay validated reasoning/function-call items in order, followed by correlated
tool-result strings. Resumable reasoning requires encrypted content; it is never
rendered as an answer. Missing results, conflicting stream items, reused native
item/call IDs and mismatched continuation bindings fail closed before a follow-up
send. Final text and tool-call continuation are mutually exclusive. All request
fields are checked for private grant values before serialization. Successful
tool pages use run-local evidence IDs so repeated live reads remain distinct;
final findings are validated against the context, attachment and actually
returned tool evidence IDs. Existing one-shot generation remains separate and
sends no tool declarations.

ChatGPT-plan Nutrition Expert runs attach a private, bounded JSON Schema response
format derived from the internal `ExpertAnswer` contract to both one-shot and
native-tool requests. OpenAI API-key, local, and gateway runs use the same
descriptor for tool requests only. Anthropic API-key native-tool runs project this descriptor to
Anthropic's supported vocabulary, moving unsupported string and array bounds
into descriptions while retaining local strict validation. The transport copy removes schema defaults, marks every
object property required and closes objects; the public answer model and OpenAPI
schema are unchanged. Gemini native requests send the unchanged strict descriptor
through `generationConfig.responseJsonSchema`; local strict validation remains
authoritative for schema bounds the provider may not enforce. One-shot API-key
requests, including local/gateway requests without explicit opt-in or without an enabled tool domain, do not
receive this descriptor.
Returned text still passes the normal `ExpertAnswer` and evidence validation;
refusals, incomplete responses and malformed JSON fail closed without an
automatic repair or resend. This remains an experimental subscription transport
and does not establish compatibility guarantees for its endpoint.

## Provider connection settings

`app.ai.connections.ProviderConnectionService` manages account-bound configuration
independently of the nutrition reader and provider SDKs. REST binds the account
from its authenticated session; application callers supply the trusted owner.
Administrator status grants no access to another account's connections.

The `/api/v1/settings/ai/connections` resource supports these operations:

- `GET` lists up to 20 connections, ordered by UUID. `limit` is 1–20 and `after`
  is the exclusive UUID cursor. `next_after` is required and null on the last
  page. Pagination reflects live configuration.
- `GET /{connection_id}` reads one account-local configuration.
- `PUT /{connection_id}` creates (201) or replaces (200) configuration using a
  client-generated UUID. The same UUID may exist independently in two accounts.
  Identical retries retain timestamps, credential ciphertext and configuration
  version. Meaningful changes increment the version; this is not a conditional
  update token. Concurrent mutations fail with a lifecycle conflict rather than
  bypassing the shared account-operation lock.
- `DELETE /{connection_id}` removes configuration and credentials, returning 204
  even when already absent. It does not revoke a key at the external provider.
  Deleted connection UUIDs are retained as retired and cannot be reused. A new
  connection needs a new UUID, preventing delayed permission requests from
  binding to another destination after deletion.

Mutations require the browser session's `X-CSRF-Token` and pass existing origin
validation. Unknown input fields, including `user_id`, are rejected. Errors use
`application/problem+json`; invalid values and secrets are not echoed. Explicit
operation IDs are `ai_list_connections`, `ai_get_connection`, `ai_put_connection`
and `ai_delete_connection` under the `AI providers` tag.

Configuration contains a label (1–100 characters), provider kind, optional model ID
(1–200 characters when set), optional custom base URL, enabled flag and timeout (5–300
seconds, default 60). There are at most 20 connections per account. Provider kind
is immutable; create another connection to change it. OpenAI API, Anthropic and
Gemini require a key when enabled. Disabled drafts may omit the model and key so
model discovery can precede selection. Enabled configurations require a model;
the database enforces this invariant as well. Migration 0045 preserves existing
configurations. Its downgrade refuses model-less drafts before changing the
schema rather than deleting them or inventing model IDs. Local and gateway
providers require an HTTP(S) base URL and may omit a key. Native providers do not
accept custom URLs. URLs containing userinfo, query or fragment are rejected.

`api_key` is write-only: omission preserves the stored key, null removes it and a
non-empty string replaces it. Keys have a maximum of 8,192 characters and cannot
contain whitespace at the edges or control characters. Changing a custom
destination while retaining a key requires explicitly supplying the replacement
key or null. Credentials use the existing Fernet encryption configuration and a
separate table with an account-and-connection foreign key. Reads return only
`has_credential`, which indicates stored presence rather than decryptability or
successful connectivity. They never decrypt credentials. Missing encryption
configuration rejects a new key with 503 before changing configuration. Account
deletion cascades to both tables. Data export excludes these integration settings
and credentials; demo reset/removal refuses accounts with added connections.

Saving or enabling configuration makes no network request and grants no consent
to transmit nutrition or health data. Any use of configured local/loopback
destinations must pass the operator-controlled outbound policy. Expert local and
gateway runs use the private compatible Chat-Completions tool-turn transport
only when `compatible_tools_enabled` is explicitly enabled, at least one
supported data domain is enabled, and current run authorization allows the reads.
Otherwise they use one-shot generation. Servers and models configured for the
enabled tool mode must support function calls and strict JSON-schema output;
metadata checks and this transport do not establish that capability. The wire format follows the
[Chat Completions function-call contract](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create).
ChatGPT-plan access remains a distinct mandatory v1 provider and requires its
supported authentication flow; API keys cannot configure it through this resource.
The dedicated `PUT /api/v1/settings/ai/connections/{connection_id}/subscription/configuration`
sets only `model_id`, `enabled`, and the expected connection `configuration_version`.
It is owner-scoped, CSRF-protected and compare-and-swap versioned. Enabling or
changing the selected model requires ready stored subscription credentials and a
successful metadata check from the last 24 hours that explicitly lists that model.
Credential readiness reads metadata only; an expired ready grant may still be
refreshable at dispatch. Grant preparation briefly retries local user-operation
lock contention before entering the credential store, with a bounded wait and
attempt count. Exhaustion reports `credential_preparation_busy`. Credential
refresh and provider requests are never retried by this admission mechanism. Disabling or clearing the selection does not require a
catalog or usable credential. Configuration does not select a connection, create
consent or grant permission to send health data.

`GET /api/v1/settings/ai/routing` returns the account's ordered connection list,
enabled state, readiness and current configuration version. Before the first
routing write it projects the legacy active connection as the first enabled entry
without persisting anything. New connections are appended disabled after routing
has been saved. `PUT /api/v1/settings/ai/routing` replaces the complete list and
requires `expected_configuration_version`; stale writes return 409. Identical
retries at the immediately preceding version are idempotent. Routing updates make
no provider requests and do not change consent. The first enabled entry is the
compatibility active-provider selection only while it is ready; otherwise the
active selection is null rather than promoting another connection. No automatic
request fallback is performed. Deleting a connection invalidates the routing
version.

## Explicit connection checks and destination policy

`GET /api/v1/settings/ai/providers` describes settings availability, authentication
and model-discovery support. Unknown generation/streaming/tool/schema capabilities
remain null. ChatGPT-plan is available through its separate browser device-code
connection flow and does not use the API-key connection contract.

`PUT /api/v1/settings/ai/connections/{connection_id}/checks/{check_id}` requires
CSRF, the current `configuration_version` and explicit acknowledgement of
`connection-metadata-2026-11-13`. It sends credentials and technical request metadata
to retrieve the model list, without a prompt or any nutrition/health data. This
acknowledgement is recorded with the check, owner, version and timestamp; it does
not authorize future analysis requests or health-data transmission.

The account-scoped client UUID identifies one request. Its claim is committed
before network I/O and identical retries replay the result for at least 24 hours.
A conflicting payload returns 409. An incomplete claim becomes `interrupted`
after five minutes and is never automatically re-executed. New checks require a
new UUID. Checks are limited to 10/minute and 100 retained entries per account;
entries older than 24h are removed when a new check starts. Mutations retain the
exclusive account-operation lock during the bounded check. Account/connection
deletion cascades to check history.

`GET /api/v1/settings/ai/connections/{connection_id}/checks/latest` returns the
latest check for the current configuration, or null. Configuration changes make
old results inapplicable. A successful model-list request is metadata evidence,
not a generation test. Results contain at most 100 model IDs, a truncation flag,
and nullable selected-model availability. Partial lists do not prove that an
unlisted model is unavailable. Local/gateway 404/405 model-list responses allow
manual selection without claiming verified authentication or generation.

OpenAI API, Anthropic and Gemini use fixed HTTPS model-list endpoints. Custom
local/OpenAI-compatible base URLs require an exact operator-controlled
`AI_ALLOWED_ENDPOINTS` entry (comma-separated base URLs). Saving configuration
does not grant that permission. Only explicitly approved local destinations may
use HTTP; credentials over HTTP remain visible to that endpoint/network. Never
add an internal administrative service or a metadata endpoint to this allowlist.
Model IDs are transmitted as metadata only when needed; they are never URL paths
selected by a model or browser input in these checks.

The transport validates all DNS answers and pins a validated numeric destination
while retaining the original TLS hostname/SNI and certificate verification. Native
destinations require global addresses. Approved custom endpoints may additionally
use RFC1918, loopback or ULA addresses. Link-local/metadata, multicast, unspecified
and reserved destinations are blocked. Redirects, environment proxies and retries
are disabled. DNS resources, total time and response bytes are bounded; compressed
responses are rejected. Checks use a maximum 30-second deadline and a 256-KiB
response ceiling. Errors never expose provider bodies, headers, credentials or
raw network exception text. Only normalized bounded model metadata is persisted.

Endpoint references: [OpenAI models](https://developers.openai.com/api/reference/resources/models/methods/list),
[Anthropic models](https://platform.claude.com/docs/en/api/models/list),
[Gemini models](https://aistudio.google.com/api-reference/models).

## Bounded provider request transport

`app.ai.generation` provides internal one-shot adapters for native API providers
and operator-approved compatible endpoints. It uses the same destination checks,
DNS pinning and TLS validation as metadata discovery. Request and response bodies
are capped at 256 KiB by default, and generation has an absolute transport budget
of at most 60 seconds. Only a generation request that actually contains validated
inline media can opt into the 16 MiB absolute request ceiling; response bodies
remain capped at 256 KiB. Native destinations are fixed; custom destinations
require the existing exact operator allowlist.

The transport sends each request once, without redirects, implicit retries or
fallback. It normalizes finish reasons and available token usage and emits safe
error classifications without retaining provider error bodies or credentials.
Request options follow each adapter's protocol; unsupported cross-provider
options are not forwarded.

This is an internal transport, not a generic public generation endpoint or a
data-sharing authorization service. The durable Expert run service checks account
state and current purpose-bound permission immediately before dispatch. Stored
configuration, metadata checks and category preferences alone do not authorize a
request.

## Versioned data permissions

`/api/v1/settings/ai/consents` records explicit, immutable permission for a
Nutrition Expert data transfer. Configuration, metadata checks and choosing an
active connection do not create this permission. The resource performs no health
data read, credential decryption or provider request.

- `PUT /{id}` creates a grant with a client-generated UUID (201). Replaying the
  same ID and payload returns its current state (200), including revoked or stale
  state. Reusing the ID with a different payload returns 409.
- `GET /{id}` reads an account-local grant. `GET` lists up to 50 grants in UUID
  order with an exclusive `after` cursor and optional `connection_id` filter.
- `DELETE /{id}` idempotently revokes an account-local grant (204). Revocation is
  terminal; retrying an earlier creation request cannot restore permission.
  Unknown IDs are retained as invalidated, so delayed creation returns 409.

The snapshot binds the authenticated account, provider connection and current
configuration version, provider kind, selected model, destination, policy version
and purpose (`nutrition_chat` or `nutrition_check_in`). Data domains are explicit:
nutrition, targets, weight, activity, profile and health context. Including meal
names requires separate permission and the nutrition domain. History is either
all available history or an inclusive, ordered date range. Unknown fields and
ambiguous scopes are rejected. All mutations require CSRF protection.

Only enabled connections with a selected model can receive new grants. Changed
connection settings make old grants inapplicable. At most 200 current grants are
allowed per account; revoked or stale records do not consume that allowance.
Account and connection deletion cascade through the composite owner/connection
foreign key. Before connection deletion, its permission IDs are invalidated in
the same transaction. Retained invalidations survive connection deletion;
replaying an old ID returns 409 even if the old resource has been removed. A new
explicit permission needs a new UUID. Administrator status grants no cross-account access.

Migration 0056 backfills existing revocations into the account-local invalidation
table. It also retains deleted connection UUIDs, preventing their reuse. These
records contain only account/resource IDs and timestamps. Downgrade is refused
while either kind of invalidation exists. Account deletion removes these records.

`AIConsentService.require_usable` validates a server-constructed `ConsentDataUse`
against current state, purpose, domains, meal-name permission and history bounds,
and rejects future data-use dates in the account timezone. The durable run
service authorizes again immediately before an outbound send under the account
operation lock; reading a grant alone does not serialize later provider traffic.

## ChatGPT-plan authentication track

The official [OpenAI authentication documentation](https://learn.chatgpt.com/docs/auth)
describes device-code sign-in for Codex. This repository contains an isolated,
experimental protocol module for that fixed-client device exchange, PKCE,
signed identity validation, refresh rotation inputs and revocation. It records
only the scopes actually returned; the Codex-compatible flow does not establish
the documented `chatgpt.tokens.use.direct` scope or prove compatibility with the
public Responses API plan-usage contract.

The protocol is kept separate from its encrypted credential lifecycle. The
internal owner-bound store persists access, refresh and ID tokens plus the
immutable issuer/client/subject/workspace binding as authenticated encrypted
values. Its metadata exposes only state, version and expiry. It creates only a
disabled, model-less provider draft and neither grants consent nor reads health
data. Both encrypted envelopes bind the owning account and connection; token
envelopes also bind the credential generation. A refresh claim or invalidation
advances that generation, so an old token blob or delayed authorization cannot
restore superseded credentials. Refresh uses a durable one-use claim and an atomic rotated-token update;
ambiguous outcomes require reauthentication and are not retried automatically.
Disconnect disables local use and commits token removal before one best-effort
remote revocation. A failed revocation remains unconfirmed and is never retried
automatically. Metadata checks may read the fixed Codex-compatible model
catalog for this experimental grant, using only the stored access token and
verified workspace binding. Discovery exposes bounded provider IDs and display
names; it does not send prompts or health data, activate the connection, or
establish generation, streaming, tool or public Responses API compatibility.
This remains an experimental Codex-compatible transport and does not establish
SIWC scope or public Responses API compatibility. The storage contract is
isolated so a supported SIWC transport can replace it without changing product
settings. The browser-facing device authorization API is
registered under `/api/v1/settings/ai/connections/{connection_id}/subscription`.
Starting requires the explicit privacy acknowledgement and the current
credential version. The server returns only a short user code, the fixed
official verification URI, status and bounded timing metadata. Polling and code
exchange remain server-side; tokens, authorization codes, verifiers, device
authorization IDs, account subjects and workspace IDs are never returned.
Attempts are single-use, encrypted, owner-scoped and bound to the connection
configuration and credential generation. Replays return the recorded state or
conflict, and uncertain provider operations are not automatically retried.
Disconnect cancels outstanding attempts before clearing the local grant. An
internal one-shot generation adapter is now available for the fixed
Codex-compatible Responses SSE endpoint. It accepts only the existing private
owner-bound grant shape; its caller remains responsible for account, consent and
lifecycle authorization and for obtaining a current grant. The adapter does not
refresh credentials, choose an account or participate in run dispatch. It sends
only inline image/PDF request parts supported by the existing `AIMedia` bounds;
request-shape tests do not establish live PDF compatibility. The endpoint
rejects `max_output_tokens`, so the adapter omits that field while enforcing
local request, stream, event, deadline and final-text limits. It supports no
tools and returns only completed final assistant text, the selected model and
bounded usage counts. The backend now integrates this adapter with the existing
legacy active-connection and ordered fallback dispatch paths. Each attempt obtains
its own owner/connection grant before final authorization, then rechecks credential
generation, route, model, account and purpose-specific consent at the durable
dispatch boundary. Grants are never persisted in run state. The browser settings
flow uses a short device code, keeps tokens on the server, and loads current model
metadata after sign-in without sending a prompt or health data.

## OpenAPI validation

`tests/test_expert_openapi.py` validates the complete generated OpenAPI document,
checks operation ID uniqueness and compares the Expert paths plus transitively
referenced schemas with `tests/fixtures/expert_openapi.json`. These tests run in
the ordinary backend CI suite. A contract change requires reviewing and updating
that fixture; it must not be regenerated implicitly by tests.
`tests/test_ai_connections_openapi.py` applies the same contract-drift guard to
provider settings with `tests/fixtures/ai_connections_openapi.json`.

The existing conditional `/api/openapi.json` exposure is retained. Public
response schemas contain no credential models or secret values. The provider
settings request explicitly marks its credential input write-only. New contracts forbid
unknown fields and define bounds and nullable values explicitly.

Generated TypeScript types from this OpenAPI contract are preferable when the
first Expert frontend consumer is implemented. No parallel handwritten Expert
TypeScript schema or client generator is introduced before that consumer
exists. Transport wrappers for authentication, CSRF and errors remain necessary
even with generated types.

## Offline quality evaluations

`tests/expert_answer_quality_cases.py` defines three synthetic two-turn
conversations for initial analyses and immediate follow-ups: a weight goal with
an exact numeric question, muscle-building advice with known dietary constraints,
and sparse records with a question about insufficient intake. The cases include
reference answers and human-review criteria for relevance, practical next steps,
continuity, and factual grounding. Their fixture checks establish structure and
reference consistency, not model answer quality. Paired comparisons must keep
the provider, model, and synthetic context fixed, record any starter-prompt
change, and assess generated answers rather than exact reference wording.

`tests/test_expert_evaluations.py` checks deterministic expectations for weekend
differences without invented plateaus, low micronutrient coverage without
deficiency diagnoses, and missing fiber without provider blending. Its Fake
Provider exercises a bounded assertion evaluator; this is a fixture-level
structural check, not an assessment of model reasoning or unstructured prose.

`tests/test_expert_evaluation_runs.py` additionally uses the synthetic Analysis
Demo seed and the real `ContextBuilder`, canonical database readers, run
execution, evidence allowlist validation and persisted `RunView`. It checks that
sparse vitamin D coverage retains a recorded zero while other nutrition days
remain missing, that a finding can cite the matching context evidence after
persistence, and that forged evidence fails the same execution path closed. A
separate scenario verifies that the selected whole-day provider can have a
missing fiber value even when a lower-priority provider has one; the missing
value is not blended into the winner's day. The generation response is scripted,
so this verifies context and storage wiring, schema/evidence structure and
missingness representation only; it does not prove that a live model will
interpret the evidence correctly or make accurate claims in its prose. Human
rubric review remains necessary for semantic quality. Live-provider evaluations
remain separate, optional, credential-gated and synthetic-only.

The same run tests cover a historical base-target change and the account's
recorded diet, health notes and intolerances. The target fixture records the same
energy and protein on both sides of the change, with distinct valid targets, a
zero and a missing fiber target, and a day without a target. Profile tests check
the independent profile and health-context permissions, exclusion of another
account's facts, and unchanged stored facts after execution.

`tests/test_expert_live_evaluations.py` is the optional live counterpart. It
runs exactly five synthetic cases through the durable run pipeline and one
explicitly selected OpenAI API-key, Anthropic, or Gemini connection. Normal
pytest and CI runs skip it before reading configuration or credential files.
Enable it only with `CALOGRAPH_EXPERT_LIVE_OPT_IN=1` and explicit values for
`CALOGRAPH_EXPERT_LIVE_PROVIDER`, `CALOGRAPH_EXPERT_LIVE_MODEL`,
`CALOGRAPH_EXPERT_LIVE_CREDENTIAL_FILE`, and
`CALOGRAPH_EXPERT_LIVE_REPORT_FILE`. The credential must be a dedicated,
owner-only regular file; the report must be a new path and is created owner-only.
The report contains validated answers to fixed synthetic inputs, expected facts,
technical status and the human-review rubric. It does not automatically score
semantic quality; every case remains marked `human_review_required`.

Run this test only from a standalone `backend-development` Docker image with
disposable in-memory test storage and an explicitly chosen ordinary egress
network. Do not use the unchanged `backend-ci` service: its test-data network
does not provide live-provider egress. Do not pass an application `.env` file
or mount runtime secret directories. Mount only the selected credential file
read-only and a private writable report directory, using the image's test
process UID (for example `--user "$(id -u):$(id -g)"`) and make both paths
owned and accessible only to that developer. Supply the four `CALOGRAPH_EXPERT_LIVE_*`
configuration values as non-secret environment variables; never pass a key as
an environment value or command-line argument. Build the image from the project
root with `docker build --target backend-development -t calograph-backend-live-eval .`.
The image contains the development test suite;
invoke only this test, for example:

```sh
docker run --rm --read-only --cap-drop=ALL --security-opt=no-new-privileges \
  --user "$(id -u):$(id -g)" --tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m \
  --network <explicit-egress-network> \
  --mount type=bind,src=<credential-file>,dst=/run/live-evaluation/key,readonly \
  --mount type=bind,src=<private-report-directory>,dst=/run/live-evaluation/report \
  -e CALOGRAPH_EXPERT_LIVE_OPT_IN=1 \
  -e CALOGRAPH_EXPERT_LIVE_PROVIDER=<openai_api-or-anthropic-or-gemini> \
  -e CALOGRAPH_EXPERT_LIVE_MODEL=<explicit-model-id> \
  -e CALOGRAPH_EXPERT_LIVE_CREDENTIAL_FILE=/run/live-evaluation/key \
  -e CALOGRAPH_EXPERT_LIVE_REPORT_FILE=/run/live-evaluation/report/result.json \
  calograph-backend-live-eval pytest -m live_provider tests/test_expert_live_evaluations.py
```

`tests/test_expert_native_evaluations.py` carries the same synthetic quality
scenarios through real OpenAI API, Anthropic, eligible Gemini 3, and
OpenAI-compatible LOCAL/GATEWAY tool transports. It verifies scripted native
continuations, real canonical tool outputs, correlation IDs, durable tool reads,
and cited run-local evidence after reload, including forged-evidence rejection.
The historical-target and profile scenarios also exercise the ChatGPT plan
run path through its scripted subscription turn. Profile-only requests use the
one-shot adapter, while requests with a tool-enabled domain exercise the native
loop.
Provider responses are intercepted at the outbound JSON boundary and use fake
credentials. These deterministic generations verify transport and evidence
wiring only; they do not measure prose quality or live model interpretation.

## Durable conversation and run resources

The authenticated frontend exposes conversations at `/nutrition-expert`. The
entry screen offers chat and full-history analysis; it does not ask for a date
range. Chat titles come from the server, while analyses are labelled with their
creation date. Conversation and turn state is reloaded from these resources, so
opening a saved conversation or checking an existing run never starts provider
generation.

All routes bind the session owner; administrator status does not widen access.
Mutations require CSRF. An account may keep at most 200 conversations and 200
turns per conversation, with one queued/running turn per account.

- `GET /api/v1/expert/setup?mode=chat|analysis` returns the active configuration,
  preferences, matching purpose-specific permission and adapter availability.
  `include_attachments=true` requests a matching document grant; it does not
  grant permission or disclose file metadata. The response also reports the
  routing version and each configured candidate's own applicable consent ID.
  `active_run` is null or a closed metadata summary containing only the UUID,
  conversation UUID and queued/running state of one active run owned by the
  authenticated account. It contains no prompt, answer or provider metadata.
  The chat UI links to a different active conversation, keeps the current draft,
  and polls that run's read-only status until it finishes or disappears. A
  rejected concurrent send is never retried automatically; the user can send
  the retained draft manually after the account-level run slot is available.
  Existing grants apply across conversations. An attachment grant also covers
  text-only requests, while a text-only grant never authorizes attachments.
  Provider configuration, purpose, data categories, meal-name scope, policy,
  all-history scope and revocation checks remain unchanged.
- `PUT /api/v1/expert/conversations/{uuid}` creates (201) or replays (200) an
  immutable chat/analysis conversation. GET lists/reads; DELETE removes its turns.
  Consumed UUIDs remain reserved after deletion, including IDs reserved by an
  idempotent delete of an unknown conversation. Views include a nullable
  generated topic title of at most 80 characters. The title is requested inline
  with the first successful chat answer; a missing or invalid title does not
  invalidate that answer. Analysis conversations remain untitled. Historical
  first-message excerpts remain stored but are hidden because their provenance
  is unknown.
- `PUT /api/v1/expert/conversations/{uuid}/turns/{run_uuid}` binds the message,
  request kind, active connection/version, preference version and consent ID.
  Identical retries return current state without scheduling another execution;
  `attachment_ids` may name at most 20 already uploaded files owned by that
  conversation. An optional `routing_configuration_version` opts into the
  current ordered provider route. Every enabled candidate is snapshotted with
  its configuration and own consent ID; candidates without a matching all-history
  grant are recorded as skipped. Legacy requests that omit this field keep their
  original single-provider behavior and replay identity. Changed input returns
  409. Run UUIDs remain reserved after conversation deletion. Run views may return
  safe attachment metadata and provider attempt provenance (provider, model,
  connection ID and safe status only).
- `GET /api/v1/expert/runs/{uuid}` reads queued, running, succeeded, failed,
  cancelled or interrupted state. `/events` returns bounded typed state events.
  Reconnection and polling never trigger generation. While running, the optional
  `preview_text` contains up to 4,000 characters of provisional answer text and
  `preview_version` increases when the preview changes or is cleared. These
  read-only fields never provide validated evidence or conversation history.
  The completed `answer` remains authoritative and replaces the preview.
  ChatGPT-plan, OpenAI API, Anthropic, Gemini and configured compatible providers
  can publish previews during one-shot and native-tool requests. Only decoded
  top-level answer text is eligible. Tool-round previews are cleared before
  continuing. The state events endpoint remains a bounded history, without text
  or token events.
- `PUT /api/v1/expert/runs/{uuid}/cancel` cancels an owned pending run. Before the
  committed dispatch boundary this prevents sending. Afterwards it discards the
  result, but cannot retract data already sent. Conversation/account deletion also
  prevents late completion from being stored.
- Conversation and turn lists use paired aware timestamp/UUID cursors with limits
  of 1–50. Responses expose no context payloads, credentials, title-source
  metadata or owner arguments.

A worker claims once, builds the complete selected history in a PostgreSQL
repeatable-read snapshot, closes that session, then rechecks the live account,
configuration, category version and individual purpose-bound consent before
committing each provider attempt for dispatch. The commit is the once-only
dispatch boundary for that candidate. No database transaction remains open
during provider I/O. An opted-in route advances only after a DNS/connect failure
known to precede request bytes or an explicit HTTP 429/503 response. TLS or
destination-policy failures, authentication errors, ambiguous transport failures,
invalid output and completed/refused responses never trigger another candidate.
A request admitted before later revocation or cancellation cannot be recalled
from a provider; its result will not be stored after cancellation or account
deletion. Lost workers become interrupted after ten minutes and are never
automatically retried.

Conversation context uses up to four successful turns matching the account,
conversation, preferences version, connection ID and connection version. The newest turns
are selected first within a 48 KiB budget for the combined UTF-8 message
contents, then sent in chronological order as complete user and assistant
pairs. Structured answers retain whole components that fit the message and
remaining byte limits. If JSON encoding cannot preserve the complete answer
text within those limits, the text is sent directly when it fits. Prior answers
are historical context and do not provide current evidence.

Before dispatch, the service also accounts for UTF-8 JSON escaping in the
initial request, including the selected response schema and enabled tool
catalog. It reserves space for provider framing and checks all eligible
fallback variants. The newest complete history pairs are retained within the
remaining space. Context, the current message and its attachments are never
truncated to make room. If the mandatory request exceeds the budget, the run
fails with `context_too_large` before sending. Native tool continuations keep
their existing separate transport bounds.

Identity receipts retain only an account ID, resource UUID and timestamp. They
survive conversation/connection deletion and are removed on account deletion. The
complete `0047` preference, `0056` consent/connection-retention and `0057` merge
lineages are preserved; `0058` merges the conversation schema and `0059` adds
identity receipts while backfilling any pre-existing conversations and runs.
Revision `0062` adds nullable generated-title provenance without rewriting legacy
title values; downgrade is refused while generated-title provenance remains.
Revision `0064` adds optional per-run route snapshots and durable one-time
provider attempts; downgrade is refused while opt-in routing snapshots or attempts
remain.

The model receives bounded untrusted data. ChatGPT-plan, OpenAI API-key,
Anthropic API-key, eligible Gemini API-key, and explicitly opted-in local/gateway runs may
request the allowlisted canonical reads for their enabled data domains. Local and
gateway tool runs use the configured Chat Completions endpoint and model, which must
support function calls and strict JSON-schema output for this tool flow. Stored
configuration and successful metadata checks do not establish that capability;
unsupported requests fail safely without a one-shot or schema downgrade. This
transport does not establish support across OpenAI-compatible implementations or
models.
Final responses must match the closed `ExpertAnswer` schema and reference known
context, document or run-local tool evidence for findings.
Evidence IDs remain available to the backend for validation and persistence.
New responses use `presentation: narrative` and put the complete user-facing
answer in `text`. Every personal factual claim or number must be supported by
a corresponding evidence-grounded finding; findings are not displayed
separately. This semantic correspondence remains a generation requirement,
while the server validates finding structure and known evidence IDs.
The default `sections` presentation preserves the historical
display of findings. Separate limitations and follow-up text remain readable
in both presentations. New answers should be concise and may use supported
Markdown paragraphs, lists, emphasis, or tables inside their text fields. A
material qualification belongs beside the affected claim; source, date-range,
and coverage details can be explained in plain language when asked. Evidence
requirements apply to both presentations.
The legacy `follow_up` answer field remains readable for stored history and is
shown as ordinary assistant text. New responses leave it empty. Optional
`suggested_messages` (up to four user-worded messages of at most 500 characters)
are shown as editable composer drafts; selecting one never sends it. Put
clarifying questions addressed to the user in the ordinary answer text, and do
not repeat the assistant's question as a user suggestion. Return an empty list
when no useful choice exists. Suggestions must not invent personal details or
health claims; a suggested choice is not treated as an established user fact.
Invalid responses and credential echoes fail without storing provider error bodies.

### Private document and image attachments

`PUT /api/v1/expert/conversations/{conversation_id}/attachments/{attachment_id}`
uploads a raw PDF, PNG, JPEG or WebP body using the corresponding content type and
`X-Attachment-Filename` header. `GET .../{conversation_id}/attachments` lists
unused drafts and `DELETE .../{conversation_id}/attachments/{attachment_id}`
deletes an unused file or reserves an unknown UUID. Uploads require session and
CSRF validation. The request stream is bounded to 4 MiB/file and 20 seconds; at
most four upload slots are held per backend process. Account-locked database
quota checks run after the body arrives, so locks and transactions do not span
untrusted client uploads. The service enforces at most 20 files and 8 MiB per
conversation and 64 MiB per account under the account operation lock, including
uploads handled by separate workers. Draft listing includes files referenced by
failed or cancelled runs so they can be explicitly selected again. File deletion
is blocked for every run-referenced attachment; those files are removed with the
conversation.

The service checks the declared MIME type and a small file signature only. It
does not parse, execute, OCR, fetch URLs from, or otherwise inspect file contents
on the host. Bytes stay private and are not returned by metadata routes. The
dispatch boundary requires a current consent grant with `include_attachments`;
legacy grants default to false. Only files explicitly attached to the current
turn and files from earlier successful document turns are sent. Failed or
cancelled turns remain drafts and require explicit resubmission. The provider
receives inline base64 media through its native or compatible request format;
the existing destination, DNS pinning, TLS, redirect and bounded-response
controls remain in force. Uploaded content is untrusted; external claims are
referenced as `attachment:<uuid>`, never treated as canonical CaloGraph data.

Attachment UUIDs are immutable per account. Upload consumes the UUID; deleting a
file or conversation retains a minimal owner-scoped identity receipt, and a late
upload cannot recreate it. Receipts contain only the UUID and timestamp, cascade
on account deletion, and do not expose names, hashes or health content.
