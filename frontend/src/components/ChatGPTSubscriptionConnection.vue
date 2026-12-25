<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { PhCopy } from '@phosphor-icons/vue'
import { api, ApiError } from '../api'
import { captureAuthIdentity, isAuthIdentityCurrent } from '../auth-session'
import type {
  ConnectionCheckView, ProviderConnectionView, SubscriptionAuthorizationView,
  SubscriptionConfigurationPut, SubscriptionStatus,
} from '../generated/ai-contracts'
import { CONNECTION_PRIVACY_VERSION, SUBSCRIPTION_DEVICE_PRIVACY_ACKNOWLEDGEMENT } from '../generated/ai-contracts'
import { i18n } from '../i18n'
import { clientUuid } from '../uuid'
import ConfirmDialog from './ConfirmDialog.vue'

const props = defineProps<{
  connectionId: string
  existing: boolean
  connection: ProviderConnectionView | null
}>()
const emit = defineEmits<{
  busy: [value: boolean]
  changed: [value: ProviderConnectionView]
}>()
const t = i18n.global.t.bind(i18n.global)
const identity = captureAuthIdentity()
let disposed = false
let timer: ReturnType<typeof setTimeout> | undefined
let feedbackTimer: ReturnType<typeof setTimeout> | undefined
let codeFeedbackTimer: ReturnType<typeof setTimeout> | undefined
let generation = 0
let pendingStartId: string | null = null
let polling = false
let busyAttemptId: string | null = null
let busyResponses = 0
let lastCheckVersion: number | null = null
let catalogPromise: Promise<void> | null = null
let completionPromise: Promise<void> | null = null
let saveQueue: Promise<void> = Promise.resolve()
const connection = ref<ProviderConnectionView | null>(props.connection)
const status = ref<SubscriptionStatus | null>(null)
const authorization = ref<SubscriptionAuthorizationView | null>(null)
const models = ref<ConnectionCheckView['model_choices']>([])
const modelId = ref(props.connection?.model_id ?? '')
const error = ref('')
const feedback = ref('')
const codeFeedback = ref('')
const codeCopyFailed = ref(false)
const busy = ref(false)
const checkingModels = ref(false)
const effectiveBusy = computed(() => busy.value || checkingModels.value)
const catalogMessage = ref('')
const disconnectConfirm = ref(false)
const startUnconfirmed = ref(false)
const configurationUnconfirmed = ref(false)
const statusReadRequired = ref(props.existing)
const hasCredential = computed(() => status.value?.has_credential ?? false)
const ready = computed(() => !statusReadRequired.value && hasCredential.value && status.value?.state === 'ready')
const activeAuthorization = computed(() => authorization.value && ['starting', 'pending', 'polling', 'exchanging'].includes(authorization.value.state))
const verificationUrl = 'https://auth.openai.com/codex/device'

function alive(expected = generation): boolean {
  return !disposed && generation === expected && isAuthIdentityCurrent(identity)
}
function setBusy(value: boolean): void { busy.value = value }
function clearTimer(): void { if (timer) clearTimeout(timer); timer = undefined }
function clearFeedback(): void { if (feedbackTimer) clearTimeout(feedbackTimer); feedbackTimer = undefined; feedback.value = '' }
function clearCodeFeedback(): void {
  if (codeFeedbackTimer) clearTimeout(codeFeedbackTimer)
  codeFeedbackTimer = undefined
  codeFeedback.value = ''
  codeCopyFailed.value = false
}
function showCodeFeedback(message: string, failed = false): void {
  clearCodeFeedback()
  codeCopyFailed.value = failed
  codeFeedback.value = message
  codeFeedbackTimer = setTimeout(clearCodeFeedback, 2_500)
}
function showSaved(): void {
  clearFeedback()
  feedback.value = t('accountAISetup.subscription.saved')
  feedbackTimer = setTimeout(clearFeedback, 3_500)
}
function base(): string { return `/settings/ai/connections/${props.connectionId}/subscription` }
function authPath(id: string): string { return `${base()}/authorizations/${id}` }
function isTerminal(value: SubscriptionAuthorizationView | null): boolean {
  return !value || ['completed', 'denied', 'failed', 'cancelled', 'expired', 'interrupted'].includes(value.state)
}
function schedulePoll(value: SubscriptionAuthorizationView, expected = generation): void {
  clearTimer()
  if (!alive(expected) || isTerminal(value)) return
  const expiry = Date.parse(value.expires_at)
  const next = value.next_poll_at ? Date.parse(value.next_poll_at) : Date.now() + value.poll_interval_seconds * 1000
  const delay = Math.max(500, Math.min(60_000, next - Date.now(), Number.isFinite(expiry) ? expiry - Date.now() : 60_000))
  timer = setTimeout(() => { void pollOnce(expected) }, delay)
}
function scheduleBusyPoll(value: SubscriptionAuthorizationView, expected: number): void {
  clearTimer()
  if (!alive(expected)) return
  if (busyAttemptId !== value.id) {
    busyAttemptId = value.id
    busyResponses = 0
  }
  busyResponses = Math.min(busyResponses + 1, 6)
  const interval = Math.max(1, value.poll_interval_seconds) * 1_000
  const backoff = Math.max(interval, Math.min(60_000, interval * 2 ** (busyResponses - 1)))
  const remaining = Date.parse(value.expires_at) - Date.now()
  if (Number.isFinite(remaining) && remaining <= backoff) {
    scheduleRead(value.id, expected, Math.max(1, remaining))
    return
  }
  timer = setTimeout(() => { void pollOnce(expected) }, backoff)
}
function scheduleRead(id: string, expected: number, delay = 2_000): void {
  clearTimer()
  if (!alive(expected)) return
  timer = setTimeout(() => {
    void readAttempt(id, expected).catch(() => {
      if (!alive(expected)) return
      error.value = t('accountAISetup.subscription.statusFailed')
      scheduleRead(id, expected, 5_000)
    })
  }, delay)
}
async function readAttempt(id: string, expected = generation): Promise<SubscriptionAuthorizationView | null> {
  const result = await api<SubscriptionAuthorizationView>(authPath(id))
  if (!alive(expected)) return null
  await applyAuthorization(result, expected)
  return result
}
async function applyAuthorization(result: SubscriptionAuthorizationView, expected: number): Promise<void> {
  if (!alive(expected)) return
  const previousCode = authorization.value?.user_code
  authorization.value = result
  if (!result.user_code || result.user_code !== previousCode || isTerminal(result)) clearCodeFeedback()
  clearTimer()
  if (result.state === 'pending') schedulePoll(result, expected)
  else if (['starting', 'polling', 'exchanging'].includes(result.state)) {
    scheduleRead(result.id, expected)
  } else if (result.state === 'completed') {
    pendingStartId = result.id
    startUnconfirmed.value = true
    if (!completionPromise) {
      completionPromise = (async () => {
        const metadata = await api<SubscriptionStatus>(base())
        if (!alive(expected)) return
        status.value = metadata
        await fetchConnection(expected)
        if (alive(expected)) { statusReadRequired.value = false; await discoverModels(expected) }
      })()
    }
    const request = completionPromise
    try {
      await request
      if (alive(expected)) { startUnconfirmed.value = false; error.value = '' }
    } finally { if (completionPromise === request) completionPromise = null }
  }
}
async function copyDeviceCode(): Promise<void> {
  const expected = generation
  const code = authorization.value?.user_code
  if (!code || !authorization.value || isTerminal(authorization.value) || !alive(expected)) return
  clearCodeFeedback()
  try {
    await navigator.clipboard.writeText(code)
    if (!alive(expected) || authorization.value?.user_code !== code || isTerminal(authorization.value)) return
    showCodeFeedback(t('accountAISetup.subscription.codeCopied'))
  } catch {
    if (!alive(expected) || authorization.value?.user_code !== code || isTerminal(authorization.value)) return
    showCodeFeedback(t('accountAISetup.subscription.codeCopyFailed'), true)
  }
}
async function readCurrent(expected = generation): Promise<SubscriptionAuthorizationView | null> {
  const result = await api<SubscriptionAuthorizationView | null>(`${base()}/authorizations/current`)
  if (!alive(expected)) return null
  if (result) await applyAuthorization(result, expected)
  else { authorization.value = null; clearTimer() }
  return result
}
async function fetchConnection(expected = generation): Promise<ProviderConnectionView | null> {
  const value = await api<ProviderConnectionView>(`/settings/ai/connections/${props.connectionId}`)
  if (!alive(expected)) return null
  connection.value = value
  modelId.value = value.model_id ?? ''
  emit('changed', value)
  return value
}
function parseCheckFresh(value: ConnectionCheckView | null, version: number): boolean {
  if (!value || value.configuration_version !== version || !value.completed_at) return false
  if (!['available', 'model_not_listed'].includes(value.status) || !value.model_choices?.length) return false
  const completed = Date.parse(value.completed_at)
  return Number.isFinite(completed) && completed <= Date.now() && Date.now() - completed < 24 * 60 * 60 * 1000
}
async function discoverModels(expected = generation): Promise<void> {
  const item = connection.value
  if (!item || !ready.value || !alive(expected) || lastCheckVersion === item.configuration_version) return
  if (checkingModels.value && catalogPromise) {
    await catalogPromise
    if (!alive(expected)) return
    if (lastCheckVersion === connection.value?.configuration_version) return
    return discoverModels(expected)
  }
  checkingModels.value = true
  catalogMessage.value = ''
  let request!: Promise<void>
  request = (async () => {
    try {
    let check = await api<ConnectionCheckView | null>(`/settings/ai/connections/${item.id}/checks/latest`)
    if (!alive(expected)) return
    if (!parseCheckFresh(check, item.configuration_version)) {
      const id = clientUuid()
      check = await api<ConnectionCheckView>(`/settings/ai/connections/${item.id}/checks/${id}`, {
        method: 'PUT', body: JSON.stringify({ configuration_version: item.configuration_version, privacy_version: CONNECTION_PRIVACY_VERSION }),
      })
      if (!alive(expected)) return
    }
    // The connection may have advanced while a request was in flight.
    if (connection.value?.configuration_version !== item.configuration_version) return
    if (check && ['available', 'model_not_listed', 'manual_selection'].includes(check.status)) {
      models.value = check.model_choices ?? []
      lastCheckVersion = item.configuration_version
      if (item.model_id) modelId.value = item.model_id
      catalogMessage.value = models.value.length ? '' : t('accountAISetup.subscription.modelsUnavailable')
    } else {
      lastCheckVersion = item.configuration_version
      catalogMessage.value = t('accountAISetup.subscription.modelsUnavailable')
    }
  } catch {
    if (alive(expected)) { lastCheckVersion = item.configuration_version; catalogMessage.value = t('accountAISetup.subscription.modelsFailed') }
    } finally {
      if (catalogPromise === request) catalogPromise = null
      if (alive(expected)) checkingModels.value = false
    }
  })()
  catalogPromise = request
  await request
}
async function syncReady(expected = generation): Promise<void> {
  if (!props.existing || !alive(expected)) return
  try {
    const metadata = await api<SubscriptionStatus>(base())
    if (!alive(expected)) return
    status.value = metadata
    const currentAttempt = await readCurrent(expected)
    if (!alive(expected)) return
    statusReadRequired.value = false
    if (currentAttempt?.state === 'completed') authorization.value = currentAttempt
    if (status.value.state === 'ready') {
      if (!connection.value) await fetchConnection(expected)
      await discoverModels(expected)
    }
  } catch { if (alive(expected)) { statusReadRequired.value = true; error.value = t('accountAISetup.subscription.statusFailed') } }
}
async function begin(): Promise<void> {
  if (busy.value || startUnconfirmed.value || statusReadRequired.value || !alive()) return
  const expected = generation
  // Open only the fixed first-party verification page from the user's click.
  // The visible link remains available when the browser blocks a new tab.
  try { window.open(verificationUrl, '_blank', 'noopener,noreferrer') } catch { /* blocked popups use the explicit link below */ }
  const attemptId = clientUuid()
  pendingStartId = attemptId
  error.value = ''
  setBusy(true)
  try {
    const result = await api<SubscriptionAuthorizationView>(authPath(attemptId), {
      method: 'PUT', body: JSON.stringify({
        privacy_acknowledgement: SUBSCRIPTION_DEVICE_PRIVACY_ACKNOWLEDGEMENT,
        expected_credential_version: status.value?.credential_version ?? 0,
      }),
    })
    if (!alive(expected)) return
    await applyAuthorization(result, expected)
    if (result.state !== 'completed' && alive(expected)) await fetchConnection(expected)
  } catch {
    if (!alive(expected)) return
    // The server may have committed the authorization before the response was lost.
    try {
      let current = await readAttempt(attemptId, expected)
      if (!alive(expected)) return
      if (!current) current = await readCurrent(expected)
      if (!alive(expected)) return
      if (!current) error.value = t('accountAISetup.subscription.startFailed')
      await fetchConnection(expected).catch(() => null)
    } catch {
      if (alive(expected)) { startUnconfirmed.value = true; error.value = t('accountAISetup.subscription.startUnconfirmed') }
    }
  } finally { if (alive(expected)) setBusy(false) }
}
async function reconcileStart(): Promise<void> {
  const id = pendingStartId
  if (!id || busy.value || !alive()) return
  const expected = generation
  setBusy(true)
  try {
    const result = await readAttempt(id, expected)
    if (!alive(expected)) return
    if (result) {
      startUnconfirmed.value = false
      await fetchConnection(expected).catch(() => null)
    } else {
      // Absence is not proof that a delayed start cannot still arrive. Only a
      // confirmed cancellation receipt permits starting with a different ID.
      error.value = t('accountAISetup.subscription.startUnconfirmed')
    }
  } catch { if (alive(expected)) error.value = t('accountAISetup.subscription.startUnconfirmed') }
  finally { if (alive(expected)) setBusy(false) }
}
async function pollOnce(expected = generation): Promise<void> {
  const current = authorization.value
  if (!current || current.state !== 'pending' || polling || !alive(expected)) return
  const due = current.next_poll_at ? Date.parse(current.next_poll_at) : 0
  if (due > Date.now()) { schedulePoll(current, expected); return }
  polling = true
  try {
    const updated = await api<SubscriptionAuthorizationView>(`${authPath(current.id)}/poll`, { method: 'POST' })
    if (!alive(expected)) return
    busyAttemptId = null
    busyResponses = 0
    await applyAuthorization(updated, expected)
    if (alive(expected) && isTerminal(updated) && updated.state !== 'completed') error.value = t(`accountAISetup.subscription.states.${updated.state}`)
  } catch (cause) {
    if (!alive(expected)) return
    if (cause instanceof ApiError && cause.status === 409
      && cause.problemType === 'urn:calograph:problem:user-operation-busy') {
      // The server did not acquire the operation lock. Other failures may
      // have claimed the attempt and must be reconciled before another poll.
      scheduleBusyPoll(current, expected)
      return
    }
    // Poll mutations are once-only; reconcile by reading the same attempt.
    try {
      const reconciled = await readAttempt(current.id, expected)
      if (!alive(expected) || !reconciled) return
      if (isTerminal(reconciled) && reconciled.state !== 'completed') error.value = t(`accountAISetup.subscription.states.${reconciled.state}`)
    } catch {
      if (alive(expected)) { error.value = t('accountAISetup.subscription.statusFailed'); scheduleRead(current.id, expected, 5_000) }
    }
  } finally { polling = false }
}
async function cancelAuthorization(): Promise<void> {
  const id = authorization.value?.id ?? pendingStartId
  if (!id || !alive() || busy.value) return
  const expected = generation
  setBusy(true); error.value = ''
  try {
    await api<void>(authPath(id), { method: 'DELETE' })
    if (!alive(expected)) return
    clearTimer(); clearCodeFeedback()
    authorization.value = null
    pendingStartId = null; startUnconfirmed.value = false
    if (props.existing) {
      const metadata = await api<SubscriptionStatus>(base())
      if (alive(expected)) status.value = metadata
    }
  } catch {
    if (!alive(expected)) return
    try { await readAttempt(id, expected) } catch { if (alive(expected)) error.value = t('accountAISetup.subscription.cancelFailed') }
  } finally { if (alive(expected)) setBusy(false) }
}
function selectModel(value: string): void {
  if (!value) { modelId.value = connection.value?.model_id ?? ''; return }
  modelId.value = value
  clearFeedback()
  if (!value || value === connection.value?.model_id) return
  const wanted = value
  saveQueue = saveQueue.then(() => saveModel(wanted)).catch(() => undefined)
}
async function saveModel(wanted: string): Promise<void> {
  const item = connection.value
  if (!item || !ready.value || !alive() || !wanted || configurationUnconfirmed.value) return
  const expected = generation
  setBusy(true); error.value = ''; feedback.value = ''
  try {
    await discoverModels(expected)
    if (!alive(expected)) return
    if (!models.value?.some(model => model.id === wanted)) throw new Error('model-not-listed')
    const payload: SubscriptionConfigurationPut = { configuration_version: connection.value?.configuration_version ?? item.configuration_version, model_id: wanted, enabled: true }
    const saved = await api<ProviderConnectionView>(`/settings/ai/connections/${props.connectionId}/subscription/configuration`, {
      method: 'PUT', body: JSON.stringify(payload),
    })
    if (!alive(expected)) return
    connection.value = saved
    modelId.value = saved.model_id ?? ''
    emit('changed', saved)
    showSaved()
    // Each changed configuration needs a current metadata check before another model can be saved.
    lastCheckVersion = null
    await discoverModels(expected)
  } catch {
    if (!alive(expected)) return
    // A lost response can have committed the CAS write. Read its current version
    // before accepting any later write; never blindly replay the mutation.
    configurationUnconfirmed.value = true
    try {
      const current = await fetchConnection(expected)
      if (!alive(expected) || !current) return
      configurationUnconfirmed.value = false
      if (current.model_id === wanted && current.enabled) showSaved()
      else { modelId.value = wanted; error.value = t('accountAISetup.subscription.modelSaveFailed') }
    } catch {
      if (alive(expected)) { modelId.value = wanted; error.value = t('accountAISetup.subscription.modelSaveUnconfirmed') }
    }
    lastCheckVersion = null
  } finally { if (alive(expected)) setBusy(false) }
}
async function disconnect(): Promise<void> {
  if (!props.existing || busy.value || !alive()) return
  const expected = generation
  setBusy(true); error.value = ''; disconnectConfirm.value = false; statusReadRequired.value = true
  try {
    await api<void>(base(), { method: 'DELETE' })
    if (!alive(expected)) return
    clearTimer(); authorization.value = null; models.value = []; lastCheckVersion = null
    await reconcileConnection(expected)
  } catch {
    if (!alive(expected)) return
    statusReadRequired.value = true
    try {
      await reconcileConnection(expected)
      if (alive(expected) && ready.value) error.value = t('accountAISetup.subscription.disconnectFailed')
    } catch { if (alive(expected)) error.value = t('accountAISetup.subscription.statusFailed') }
  }
  finally { if (alive(expected)) setBusy(false) }
}
async function reconcileConnection(expected: number): Promise<void> {
  const metadata = await api<SubscriptionStatus>(base())
  if (!alive(expected)) return
  await fetchConnection(expected)
  if (!alive(expected)) return
  status.value = metadata
  statusReadRequired.value = false
  error.value = ''
  if (ready.value) await discoverModels(expected)
  else { clearTimer(); authorization.value = null; models.value = []; lastCheckVersion = null }
}
async function retryStatus(): Promise<void> {
  if (!statusReadRequired.value) { await reconcileStart(); return }
  if (busy.value || !alive()) return
  const expected = generation
  setBusy(true)
  try { await reconcileConnection(expected); if (alive(expected)) await readCurrent(expected) }
  catch { if (alive(expected)) { statusReadRequired.value = true; error.value = t('accountAISetup.subscription.statusFailed') } }
  finally { if (alive(expected)) setBusy(false) }
}
function openConfirm(): void { disconnectConfirm.value = true }
function closeConfirm(): void { disconnectConfirm.value = false }

watch(() => [props.connectionId, props.existing, props.connection?.configuration_version] as const, async (value, old) => {
  if (value[0] === old?.[0] && value[1] === old?.[1] && value[2] === old?.[2]) return
  if (value[0] === old?.[0]) {
    // Parent refresh after starting authorization or autosaving keeps this same lifecycle.
    const previousVersion = connection.value?.configuration_version
    connection.value = props.connection
    modelId.value = props.connection?.model_id ?? modelId.value
    if (value[2] !== previousVersion) {
      lastCheckVersion = null
      if (ready.value) void discoverModels(generation)
    }
    if (props.existing && !activeAuthorization.value && !status.value) void syncReady(generation)
    return
  }
  generation += 1
  clearTimer(); clearFeedback(); clearCodeFeedback(); polling = false; lastCheckVersion = null
  pendingStartId = null; startUnconfirmed.value = false
  configurationUnconfirmed.value = false; completionPromise = null
  statusReadRequired.value = props.existing
  connection.value = props.connection
  modelId.value = props.connection?.model_id ?? ''
  authorization.value = null; status.value = null; models.value = []; error.value = ''
  if (props.existing) await syncReady(generation)
}, { flush: 'sync' })
watch(effectiveBusy, value => emit('busy', value), { immediate: true, flush: 'sync' })
onMounted(() => { if (props.existing) void syncReady(generation) })
onBeforeUnmount(() => { disposed = true; generation += 1; clearTimer(); clearFeedback(); clearCodeFeedback(); emit('busy', false) })
</script>

<template>
  <div class="subscription-connection" :aria-busy="busy">
    <p class="experimental-note"><strong>{{ t('accountAISetup.subscription.experimental') }}</strong> {{ t('accountAISetup.subscription.experimentalHelp') }}</p>
    <p class="help">{{ t('accountAISetup.subscription.planHelp') }}</p>
    <p v-if="ready" class="connection-state" role="status">{{ t('accountAISetup.subscription.connected') }}</p>
    <p v-else-if="status?.state === 'reauth_required'" class="connection-state" role="status">{{ t('accountAISetup.subscription.reauth') }}</p>
    <p v-else-if="status?.state === 'revocation_unconfirmed' || status?.state === 'revocation_pending'" class="connection-state" role="status">{{ t('accountAISetup.subscription.disconnectPending') }}</p>
    <p v-else-if="!props.existing" class="help">{{ t('accountAISetup.subscription.notConnected') }}</p>

    <div v-if="activeAuthorization && authorization" class="device-step" role="status">
      <p>{{ t('accountAISetup.subscription.deviceInstructions') }}</p>
      <div v-if="authorization.user_code" class="device-code-row">
        <p class="device-code" aria-label="ChatGPT device code">{{ authorization.user_code }}</p>
        <button class="button secondary compact-action device-code-copy" type="button" :aria-label="t('accountAISetup.subscription.copyCode')" :title="t('accountAISetup.subscription.copyCode')" @click="copyDeviceCode">
          <PhCopy :size="16" aria-hidden="true" />
        </button>
      </div>
      <p v-if="codeFeedback" class="code-copy-feedback" :class="{ 'copy-error': codeCopyFailed }" role="status" aria-live="polite">{{ codeFeedback }}</p>
      <a :href="verificationUrl" target="_blank" rel="noopener noreferrer">{{ t('accountAISetup.subscription.verifyLink') }}</a>
      <p class="help">{{ t('accountAISetup.subscription.waiting') }}</p>
      <button class="button secondary compact-action" type="button" :disabled="busy" @click="cancelAuthorization">{{ t('accountAISetup.subscription.cancel') }}</button>
    </div>
    <p v-else-if="authorization && ['denied','failed','expired','interrupted','cancelled'].includes(authorization.state)" class="help" role="status">
      {{ t(`accountAISetup.subscription.states.${authorization.state}`) }}
    </p>

    <div v-if="!ready && !activeAuthorization" class="button-row">
      <button v-if="!startUnconfirmed && !statusReadRequired" class="button secondary compact-action" type="button" :disabled="busy" @click="begin">{{ busy ? t('accountAISetup.subscription.connecting') : t('accountAISetup.subscription.continue') }}</button>
      <button v-else class="button secondary compact-action" type="button" :disabled="busy" @click="retryStatus">{{ t('accountAISetup.subscription.checkStatus') }}</button>
      <button v-if="startUnconfirmed" class="button secondary compact-action" type="button" :disabled="busy" @click="cancelAuthorization">{{ t('accountAISetup.subscription.cancel') }}</button>
    </div>
    <div v-if="ready" class="subscription-models">
      <label class="field"><span>{{ t('accountAISetup.model') }}</span>
        <select :value="modelId" name="subscription-model" :disabled="checkingModels || busy || configurationUnconfirmed || !models?.length" @change="selectModel(($event.target as HTMLSelectElement).value)">
          <option value="">{{ checkingModels ? t('accountAISetup.subscription.loadingModels') : t('accountAISetup.subscription.chooseModel') }}</option>
          <option v-if="modelId && !models?.some(model => model.id === modelId)" :value="modelId" disabled>{{ modelId }}</option>
          <option v-for="model in models" :key="model.id" :value="model.id">{{ model.display_name }}</option>
        </select>
      </label>
      <p v-if="checkingModels" class="help" role="status">{{ t('accountAISetup.subscription.loadingModels') }}</p>
      <p v-else-if="catalogMessage" class="help" role="status">{{ catalogMessage }}</p>
      <p v-if="feedback" class="saved-status" role="status">{{ feedback }}</p>
      <button class="text-action" type="button" :disabled="busy" @click="openConfirm">{{ t('accountAISetup.subscription.disconnect') }}</button>
    </div>
    <p v-if="error" class="account-form-error" role="alert">{{ error }}</p>
    <ConfirmDialog v-if="disconnectConfirm" :open="true" :title="t('accountAISetup.subscription.disconnect')" :description="t('accountAISetup.subscription.disconnectHelp')" :confirm-label="t('accountAISetup.subscription.disconnect')" :pending="busy" danger @confirm="disconnect" @close="closeConfirm" />
  </div>
</template>

<style scoped>
.subscription-connection { display: grid; gap: .75rem; font-size: .82rem; }
.help { color: var(--muted-strong); font-size: .8rem; line-height: 1.55; margin: 0; }
.experimental-note { margin: 0; padding: .75rem .9rem; border: 1px solid var(--border); border-radius: .6rem; color: var(--muted-strong); line-height: 1.5; }
.experimental-note strong { color: var(--text); margin-inline-end: .3rem; }
.connection-state { color: var(--success); margin: 0; }
.device-step { display: grid; gap: .75rem; padding: 1rem; background: var(--surface-soft); border-radius: .6rem; }
.device-step p { margin: 0; }
.device-code { font-size: 1.5rem; font-weight: 600; letter-spacing: .16em; overflow-wrap: anywhere; user-select: all; }
.device-code-row { display: flex; align-items: center; gap: .55rem; flex-wrap: wrap; min-width: 0; }
.device-code-row .device-code { margin: 0; }
.device-code-copy { flex: 0 0 auto; width: 2.25rem !important; min-width: 2.25rem; padding-inline: 0 !important; }
.device-code-copy svg { display: block; }
.code-copy-feedback { color: var(--success); font-size: .8rem; }
.code-copy-feedback.copy-error { color: var(--danger); }
.device-step a, .text-action { color: var(--accent); text-decoration: underline; justify-self: start; }
.button-row { display: flex; flex-wrap: wrap; align-items: center; gap: .55rem; }
.subscription-models { display: grid; gap: .65rem; }
.field { display: grid; gap: .35rem; min-width: 0; }
.field select { width: 100%; min-width: 0; }
.saved-status { color: var(--success); font-size: .8rem; margin: 0; }
.text-action { font-size: .8rem; }
@media (max-width: 600px) { .button-row > button { flex: 1 1 auto; } }
</style>
