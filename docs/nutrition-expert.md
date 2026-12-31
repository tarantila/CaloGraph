# Nutrition Expert (Beta)

Nutrition Expert is a beta feature for asking questions about your nutrition
and requesting an analysis of your available history. It sends data to the AI
provider you choose only after you grant that provider permission. Answer
quality varies by provider, model, and the completeness of your records; a
response may miss context or interpret evidence incorrectly. The feature is
being refined through further quality and capability improvements.

## Set up a provider

Sign in to your account and open **Account → AI providers** at
`/konto/ki-anbieter`. Choose a provider and follow the form:

- **ChatGPT (subscription)** uses a separate browser sign-in. Select
  **Continue with ChatGPT**, open the verification page shown in CaloGraph, and
  enter the displayed code. The page has a copy button for the code; CaloGraph
  checks the sign-in status automatically. Normal setup needs no shell command,
  local helper, or client registration. This is an experimental,
  compatibility-sensitive integration using ChatGPT access for Codex. Provider
  changes may require signing in again; it is not a guarantee of official
  subscription use or compatibility with every plan.
- **OpenAI API, Anthropic (Claude), and Google Gemini** use separate API-key
  connections. Enter a key in the secure field and save access. A saved key is
  encrypted on the server and is never shown again. You can replace or remove
  it; deleting the connection also removes its saved key. ChatGPT-plan access
  does not use an OpenAI API key.
- **Local AI server** and **OpenAI-compatible provider** use a custom base URL;
  an API key is optional. The server operator must approve each custom endpoint
  before CaloGraph can contact it. See [Operator setup](#operator-setup).

For API-key and custom-endpoint connections, loading a model list is a separate
metadata request. The form asks you to acknowledge this request. It sends no
prompt or health data. Choose a discovered model, or enter a model ID manually
when the form offers that option. A successful model-list request confirms only
that the provider returned metadata; it does not prove that the selected model
can generate answers or supports every feature.

For a ChatGPT-plan connection, choose a model from the list returned by the
connected account. Model availability can change, and a missing or unusable list
may require reopening settings later.

Once access is configured, choosing a model saves it automatically; a manual
model ID is saved when you leave its field. Save any pending API-key change
through the access/model-list check first: changing a model does not submit a
key you are still editing. A newly configured connection is enabled in
**Fallback order** after its first successful setup with a model. This happens
once; later edits do not turn an explicitly disabled connection back on.
Existing disabled connections remain disabled after an upgrade. Enable those
connections yourself if you want to use them. The first enabled, ready
connection is preferred. A fallback is attempted only for
eligible failures and only when that connection has its own current permission
for the same use. CaloGraph does not automatically retry after an ambiguous
send or after a tool round has advanced, and not every failure can use fallback.

## Choose an optional nutrition goal

Open **Account → Personal data** at `/konto/persoenliche-daten`. Select your
primary nutrition goal: lose weight, maintain weight, gain weight, build muscle,
or eat a more balanced diet. Save it with the other personal fields. You can
clear the selection at any time; existing accounts start without a goal.
Nutrition Expert uses a shared goal without asking you to repeat it. Replies
may offer a relevant follow-up or end naturally; a closing question is optional.

## Choose Nutrition Expert data

Open **Account → Nutrition Expert** at `/konto/nutrition-expert`.
The page automatically saves the categories Nutrition Expert may use:

- Nutrition, including meal and food names if that separate switch is enabled.
- Budgets and goals, weight, activity, profile, and health context.

Your optional nutrition goal is shared only when you allow profile data. The
Expert can use it to tailor interpretation and next steps; it does not change
your calorie or nutrient targets.

These switches configure possible use; they do not grant permission to send
data. When a needed permission is missing or no longer matches, the dialog asks
you to review the provider, model, data categories, and attachments. It covers
chats and analyses together, while the stored permissions remain purpose- and
provider-specific. Matching, current permissions are reused across new chats;
starting a new conversation alone does not require another approval. The current
interface uses all available history; it does not offer a date-range selector.
Attachments are
included only when you select them and allow them in the permission dialog.

You can revoke Nutrition Expert permissions from its account settings or the
AI providers page. Revocation prevents new transfers covered by those
permissions. It cannot recall information already sent to a provider. Deleting a
provider connection or disconnecting ChatGPT also removes local credentials,
but does not delete conversations or remotely stored provider data.

## Chat and analysis

Open **Nutrition Expert** at `/nutrition-expert`.
Choose **Start chat** to ask a question and continue discussing the result, or
**Start analysis** to request an assessment based on your entire available
history. Later analyses can include check-in windows since an earlier analysis;
ordinary chat does not use those analysis check-ins. There is no analysis date
range menu.

The message box sends with **Enter**; use **Shift+Enter** for a newline. You can
edit the suggested follow-up questions before sending. While a response is
running, you can type the next message and attach files to its draft. The files
are saved in CaloGraph and are included only when you explicitly send the
next message after the response finishes or you cancel it. Responses can appear
as they are written. This text is provisional until the completed
response has been checked and saved. A failed,
interrupted, or cancelled message can be
reused as a draft; review it and explicitly send it again. CaloGraph does not
silently repeat that request.

Saved conversations and the context sent with a new request are different:
the provider receives up to four recent successful exchanges that still match
the current provider and data configuration, within the request-size budget.
Older messages remain visible in CaloGraph, but the provider may need you to
repeat an earlier detail. Nutrition and health records are supplied separately
from this bounded conversation context. Reopening a conversation or reloading
the page reads its saved state and does not send another generation request.

You may attach PDF, PNG, JPEG, or WebP files when the selected model supports
files. Each file can be up to 4 MiB; a conversation can contain up to 20 files
and 8 MiB total, and the account limit is 64 MiB. Attachments are sent in full,
including possible metadata, and the data-category switches do not filter their
contents. Earlier successfully sent documents can be included as context in a
later conversation turn; selecting a file does not mean every model can read it
successfully.

Voice input is available only in browsers that support speech recognition and
when microphone permission is granted; HTTPS or localhost is required. Stop the
recording to review the recognized text, or choose **Send** while recording to
finish recognition and send the completed draft. Speech recognition is
browser-managed, so audio does not enter the CaloGraph backend. Depending on
the browser, it may be sent to an external speech service; CaloGraph does not
store the audio.
The disclosure is acknowledged once per account in this browser. You can start
dictation directly on later visits; browser microphone permission remains under
the browser's control.

## Reading answers carefully

Nutrition Expert reads CaloGraph's canonical daily nutrition data. A day uses
one winning provider as a whole; missing values from that provider are not
filled from a lower-priority source. Missing data remains different from an
explicitly recorded zero. Gaps in the data do not prove that a food was not
eaten, and the Expert should not invent missing facts. Ask it to identify gaps
when they affect an answer.

Answers are written as concise conversation, with a few useful findings rather
than a domain-by-domain report. The Expert looks for relevant patterns and what
they may mean for your stated goal instead of repeating dashboard values, then
suggests practical next steps when the evidence supports them. It distinguishes
possible explanations from causation and answers direct numeric questions
precisely. Important qualifications appear beside the claim they qualify. You
can ask which source, dates, or coverage support an answer; the Expert will
explain from the supplied records in plain language.
Tables and lists in an answer are formatted for reading on narrow screens.

Answers are observations based on the available records, not diagnoses or
medical advice. Profile information is context from your account; a chat does
not silently change your profile or targets. Check important claims against your source
records, especially when data is incomplete or a response seems inconsistent.

## Troubleshooting

- **No provider or model is ready:** return to **Account → AI providers** and
  check that a connection is enabled, credentials are available, and a model is
  selected. Reconnect ChatGPT if it requests sign-in again.
- **Model list loaded but answers fail:** discovery checks metadata, not
  generation capability. For local or gateway providers, ask the operator to
  check the endpoint and model configuration. An optional advanced data-query
  mode also requires function calls and structured output; the settings do not
  probe those capabilities.
- **A permission is requested again:** permissions are tied to the provider,
  purpose, selected data, model, and current configuration. Review the dialog
  and grant the current request only if it matches your intent.
- **A request failed or was interrupted:** use the message's reuse action to
  restore it as an editable draft, then choose whether to send it again. Do not
  assume an ambiguous request was automatically repeated or sent to a fallback.
  Text already visible during generation is provisional: it can be replaced by
  a failure if the response does not complete or pass validation. Visible text
  followed by a failure does not, by itself, identify a timeout. Operators can
  use the diagnostics below to distinguish these cases.
- **ChatGPT disconnect is pending or unclear:** check its status again before
  starting another sign-in. Disconnecting removes local tokens but does not
  remove the conversation or revoke data already held by the provider.

For the detailed application and data-permission contracts, see the
[Nutrition Expert API reference](nutrition-expert-api.md) and
[security guidance](../SECURITY.md).

## Operator setup

The operator must explicitly allow every local or gateway base URL through
`AI_ALLOWED_ENDPOINTS`, a comma-separated list of exact approved base URLs. For
example:

```dotenv
AI_ALLOWED_ENDPOINTS=http://llm.example.internal:11434/v1,https://gateway.example.org/v1
```

The endpoint must be reachable from the CaloGraph backend or its container;
`localhost` means that backend/container, not the user's browser device. Keep
the configured URL consistent with the approved entry. The default allowlist is
empty, so custom destinations are denied until explicitly approved. Public
custom endpoints require HTTPS. HTTP is allowed only for an explicitly
approved private/LAN destination; credentials and health data sent over HTTP
are not encrypted in transit. Use HTTP only on a trusted network where that
risk is acceptable. Do not expose an endpoint publicly just to make it
reachable.

Credential encryption uses the existing `CREDENTIAL_ENCRYPTION_KEY_FILE`
configuration shown in [`.env.example`](../.env.example). Configure that key
through the deployment's established secret-management procedure. Do not put
key contents in this guide, connection labels, logs, or support requests.

The **Advanced data queries** option is available for local and gateway
connections and is off by default. It allows bounded reads from the data domains
you separately permitted. Enable it only when the server and selected model
support function calls and structured output. CaloGraph does not automatically
probe those capabilities or downgrade a rejected request to one-shot mode.
Without this option, local and gateway requests use one-shot generation.

## Diagnose a failed request

Finalized request failures are logged to the backend container output at the
default `APP_LOG_LEVEL=info`. From your deployment directory, read the recent
backend logs using your normal Compose configuration, for example:

```sh
docker compose -f docker-compose.yml logs --since 15m backend
```

Look for `expert_run_failed`. Its controlled fields include `run_ref`,
`provider_kind`, `error_code`, and `duration_ms`. The run reference identifies
the request without including its message. The duration includes the time
since the run was created; it is not just provider generation time.

| Error code | Meaning and next check |
| --- | --- |
| `timeout`, `provider_deadline` | A request exceeded its time budget. Check provider availability and whether a narrower question succeeds. |
| `tool_limit` | The request needed more data-query work than one run permits. Try one topic or a shorter period. |
| `tool_output_too_large` | Retrieved data exceeded a size limit. Try one topic or a shorter period. |
| `context_too_large` | Prepared context exceeded a size limit. Review enabled data categories and selected attachments; a shorter question alone may not reduce the supplied history. |
| `invalid_request` | The provider rejected the request. Check the selected connection's capabilities and configuration. |
| `context_or_response_invalid` | Preparation or response processing failed. This code alone does not identify the underlying cause. |
| `unknown` | No more specific safe diagnostic is available; do not infer a timeout from this value. |

`expert_run_failure_finalization_deferred` and
`expert_run_failure_finalization_failed` describe a different problem: the
backend could not confirm that the failure was saved, for example because
account-operation admission stayed busy or a database operation failed. These
events do not mean that a terminal failed state was committed. Do not retry a
possibly dispatched request automatically.

For more detail, set the following value in the deployment configuration:

```dotenv
APP_LOG_LEVEL=debug
```

Apply the changed environment by recreating the backend through your normal
deployment procedure; restarting an existing container alone does not apply
changed environment variables. Debug mode adds bounded lifecycle events such
as context preparation and provider dispatch/completion. It does not enable
SQL, prompt, response, attachment-content, credential, or provider-payload
logging. `UVICORN_LOG_LEVEL` separately controls the ASGI server's logs; it does
not replace `APP_LOG_LEVEL`. Return to `info` when the investigation is finished.

When reporting a problem, include the application version, approximate time,
and the relevant controlled error code. Do not post complete browser network
captures, responses, health records, cookies, tokens, or unreviewed deployment
logs. Prefer reproducing the request with synthetic data.
