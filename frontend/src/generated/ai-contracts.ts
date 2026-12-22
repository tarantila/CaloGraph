// Generated from public backend AI settings and Expert contracts. Do not edit by hand.

export const CONNECTION_PRIVACY_VERSION = "connection-metadata-2026-11-13" as const

export const CONSENT_POLICY_VERSION = "expert-data-2026-11-14" as const

export const SUBSCRIPTION_DEVICE_PRIVACY_ACKNOWLEDGEMENT = "subscription-device-oauth-2026-11-28" as const

export type AIConsentPage = {
  items: ReadonlyArray<AIConsentView>
  next_after: string | null
}

export type AIConsentPut = {
  connection_id: string
  configuration_version: number
  purpose: "nutrition_chat" | "nutrition_check_in"
  data_domains: ReadonlyArray<"nutrition" | "targets" | "weight" | "activity" | "profile" | "health_context">
  include_meal_names: boolean
  include_attachments?: boolean
  history: ConsentHistory
  policy_version: "expert-data-2026-11-14"
}

export type AIConsentView = {
  id: string
  connection_id: string
  configuration_version: number
  provider_kind: ProviderKind
  model_id: string
  base_url?: string | null
  purpose: "nutrition_chat" | "nutrition_check_in"
  data_domains: ReadonlyArray<"nutrition" | "targets" | "weight" | "activity" | "profile" | "health_context">
  include_meal_names: boolean
  include_attachments?: boolean
  history: ConsentHistory
  policy_version: string
  state: "active" | "revoked" | "configuration_changed" | "connection_disabled"
  created_at: string
  revoked_at: string | null
}

export type AIRoutingEntryPut = {
  connection_id: string
  enabled: boolean
}

export type AIRoutingEntryView = {
  connection_id: string
  position: number
  enabled: boolean
  provider_kind: ProviderKind
  label: string
  model_id: string | null
  ready: boolean
}

export type AIRoutingPut = {
  expected_configuration_version: number
  entries: ReadonlyArray<AIRoutingEntryPut>
}

export type AIRoutingView = {
  configuration_version: number
  entries: ReadonlyArray<AIRoutingEntryView>
  primary_connection_id: string | null
}

export type AISettingsPut = {
  active_connection_id: string | null
  configuration_version: number | null
}

export type AISettingsView = {
  active_connection_id: string | null
}

export type AnswerFinding = {
  kind: "observation" | "interpretation" | "guidance"
  text: string
  evidence_ids: ReadonlyArray<string>
}

export type AttachmentView = {
  id: string
  file_name: string
  media_type: "application/pdf" | "image/png" | "image/jpeg" | "image/webp"
  byte_size: number
  created_at: string
}

export type ConnectionCheckPut = {
  configuration_version: number
  privacy_version: "connection-metadata-2026-11-13"
}

export type ConnectionCheckView = {
  id: string
  connection_id: string
  configuration_version: number
  privacy_version: string
  started_at: string
  completed_at: string | null
  status: "checking" | "interrupted" | "available" | "model_not_listed" | "manual_selection" | "authentication" | "rate_limited" | "destination_blocked" | "timeout" | "unavailable" | "invalid_response" | "unsupported" | "credential_unavailable"
  models: ReadonlyArray<string>
  models_truncated: boolean
  selected_model_available: boolean | null
  model_choices?: ReadonlyArray<DiscoveredModelChoice>
  generation_verified?: false
}

export type ConsentHistory = {
  mode: "all_available" | "date_range"
  start: string | null
  end: string | null
}

export type ConversationPage = {
  items: ReadonlyArray<ConversationView>
  next_before: ListCursor | null
}

export type ConversationPut = {
  mode: "chat" | "analysis"
}

export type ConversationView = {
  id: string
  mode: "chat" | "analysis"
  title?: string | null
  created_at: string
  updated_at: string
}

export type DiscoveredModelChoice = {
  id: string
  display_name: string
}

export type ExpertActiveRun = {
  id: string
  conversation_id: string
  state: "queued" | "running"
}

export type ExpertAnswer = {
  presentation?: "sections" | "narrative"
  text: string
  findings?: ReadonlyArray<AnswerFinding>
  limitations?: ReadonlyArray<string>
  follow_up?: ReadonlyArray<string>
  suggested_messages?: ReadonlyArray<string>
  conversation_title?: string | null
}

export type ExpertFallbackCandidate = {
  connection_id: string
  connection_version: number
  provider_kind: string
  model_id: string
  position: number
  enabled: boolean
  ready: boolean
  consent_id: string | null
}

export type ExpertPreferencesPut = {
  data_domains: ReadonlyArray<"nutrition" | "targets" | "weight" | "activity" | "profile" | "health_context">
  include_meal_names: boolean
}

export type ExpertPreferencesView = {
  data_domains: ReadonlyArray<"nutrition" | "targets" | "weight" | "activity" | "profile" | "health_context">
  include_meal_names: boolean
  configuration_version: number
}

export type ExpertProviderAttemptView = {
  position: number
  connection_id: string
  provider_kind: string
  model_id: string
  state: "pending" | "dispatching" | "succeeded" | "failed" | "skipped" | "interrupted"
  error_code: string | null
  dispatched_at: string | null
  finished_at: string | null
  winner: boolean
}

export type ExpertSetup = {
  connection: ProviderConnectionView | null
  preferences: ExpertPreferencesView
  consent: AIConsentView | null
  generation_available: boolean
  attachments_available?: boolean
  routing_configuration_version?: number
  fallback_candidates?: ReadonlyArray<ExpertFallbackCandidate>
  active_run?: ExpertActiveRun | null
}

export type ListCursor = {
  created_at: string
  id: string
}

export type NutritionDay = {
  date: string
  provider_key: string | null
  values: NutritionValues
}

export type NutritionDaysPage = {
  start: string
  end: string
  timezone: string
  days: ReadonlyArray<NutritionDay>
  evidence: ReadonlyArray<NutritionEvidence>
  next_after: string | null
}

export type NutritionDaysQuery = {
  start: string
  end: string
  page_size?: number
  after?: string | null
}

export type NutritionEvidence = {
  id: string
  date: string
  provider_key: string
  metric: "dietary_energy_kcal" | "protein_g" | "carbohydrates_g" | "fat_g" | "fiber_g" | "sugar_g" | "saturated_fat_g"
  value: number | string
  unit: "kcal" | "g"
}

export type NutritionValues = {
  dietary_energy_kcal: number | string | null
  protein_g: number | string | null
  carbohydrates_g: number | string | null
  fat_g: number | string | null
  fiber_g: number | string | null
  sugar_g: number | string | null
  saturated_fat_g: number | string | null
}

export type ProviderCatalog = {
  providers: ReadonlyArray<ProviderDescriptor>
  privacy_version: string
  health_data_transmission_enabled?: false
}

export type ProviderConnectionPage = {
  items: ReadonlyArray<ProviderConnectionView>
  next_after: string | null
}

export type ProviderConnectionPut = {
  label: string
  provider_kind: "openai_api" | "anthropic" | "gemini" | "local" | "gateway"
  model_id?: string | null
  base_url?: string | null
  enabled?: boolean
  compatible_tools_enabled?: boolean | null
  timeout_seconds?: number
  api_key?: string | null
}

export type ProviderConnectionView = {
  id: string
  label: string
  provider_kind: ProviderKind
  model_id: string | null
  base_url: string | null
  enabled: boolean
  compatible_tools_enabled: boolean
  timeout_seconds: number
  configuration_version: number
  has_credential: boolean
  created_at: string
  updated_at: string
}

export type ProviderDescriptor = {
  kind: ProviderKind
  availability: "available" | "planned"
  authentication: "api_key" | "optional_api_key" | "chatgpt_oauth"
  custom_endpoint: boolean
  model_discovery: boolean
  manual_model: boolean
  streaming?: boolean | null
  tool_calls?: boolean | null
  structured_output?: boolean | null
}

export type ProviderKind = "openai_api" | "chatgpt_plan" | "anthropic" | "gemini" | "local" | "gateway"

export type RunEvent = {
  sequence: number
  state: "queued" | "running" | "succeeded" | "failed" | "cancelled" | "interrupted"
  at: string
}

export type RunEvents = {
  run_id: string
  events: ReadonlyArray<RunEvent>
}

export type RunPage = {
  items: ReadonlyArray<RunView>
  next_before: ListCursor | null
}

export type RunPut = {
  attachment_ids?: ReadonlyArray<string>
  kind: "chat" | "analysis"
  message: string
  connection_id: string
  connection_version: number
  preferences_version: number
  consent_id: string
  routing_configuration_version?: number | null
}

export type RunView = {
  attachments?: ReadonlyArray<AttachmentView>
  id: string
  conversation_id: string
  kind: "chat" | "analysis"
  message: string
  state: "queued" | "running" | "succeeded" | "failed" | "cancelled" | "interrupted"
  error_code: string | null
  provider_kind: string
  model_id: string
  connection_id: string
  connection_version: number
  preferences_version: number
  created_at: string
  dispatched_at: string | null
  finished_at: string | null
  coverage_start: string | null
  coverage_end: string | null
  answer: ExpertAnswer | null
  preview_text?: string | null
  preview_version?: number
  provider_attempts?: ReadonlyArray<ExpertProviderAttemptView>
}

export type SubscriptionAuthorizationStart = {
  privacy_acknowledgement: "subscription-device-oauth-2026-11-28"
  expected_credential_version: number
}

export type SubscriptionAuthorizationView = {
  id: string
  state: "starting" | "pending" | "polling" | "exchanging" | "completed" | "denied" | "failed" | "cancelled" | "expired" | "interrupted"
  safe_error_code?: string | null
  oauth_status?: number | null
  created_at: string
  expires_at: string
  next_poll_at: string | null
  poll_interval_seconds: number
  user_code?: string | null
  verification_uri?: "https://auth.openai.com/codex/device" | null
}

export type SubscriptionConfigurationPut = {
  configuration_version: number
  model_id?: string | null
  enabled: boolean
}

export type SubscriptionStatus = {
  state: "not_connected" | "ready" | "refresh_claimed" | "refresh_unconfirmed" | "reauth_required" | "revocation_pending" | "revocation_unconfirmed" | "disconnected"
  credential_version: number
  expires_at: string | null
  has_credential: boolean
}
