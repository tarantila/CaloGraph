import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { apiMock, clipboardWriteMock } = vi.hoisted(() => ({ apiMock: vi.fn(), clipboardWriteMock: vi.fn() }))

vi.mock('../src/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('../src/api')>(),
  api: apiMock,
}))

import { ApiError } from '../src/api'
import AccountAIProvidersView from '../src/views/AccountAIProvidersView.vue'
import ChatGPTSubscriptionConnection from '../src/components/ChatGPTSubscriptionConnection.vue'
import type { ProviderConnectionView } from '../src/generated/ai-contracts'
import { setLocale } from '../src/i18n'
import { useAuthStore } from '../src/stores/auth'

const privacyVersion = 'connection-metadata-2026-11-13'
const connection = {
  id: 'connection-1', label: 'Local AI server', provider_kind: 'local', model_id: 'model-one', base_url: 'http://synthetic-provider:8081/v1',
  enabled: true, compatible_tools_enabled: false, timeout_seconds: 30, configuration_version: 2, has_credential: true,
  created_at: '2026-11-13T00:00:00Z', updated_at: '2026-11-13T00:00:00Z',
} satisfies ProviderConnectionView
const catalog = {
  providers: [
    { kind: 'openai_api', availability: 'available', authentication: 'api_key', custom_endpoint: false, model_discovery: true, manual_model: true },
    { kind: 'local', availability: 'available', authentication: 'optional_api_key', custom_endpoint: true, model_discovery: true, manual_model: true },
    { kind: 'chatgpt_plan', availability: 'available', authentication: 'chatgpt_oauth', custom_endpoint: false, model_discovery: true, manual_model: false },
  ], privacy_version: privacyVersion,
}
const mountedWrappers: Array<{ unmount: () => void }> = []
let mockConnection: ProviderConnectionView
const originalClipboardDescriptor = Object.getOwnPropertyDescriptor(navigator, 'clipboard')

beforeEach(() => {
  mockConnection = { ...connection }
  apiMock.mockReset()
  clipboardWriteMock.mockReset().mockResolvedValue(undefined)
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: clipboardWriteMock } })
  vi.spyOn(window, 'open').mockReturnValue(null)
  setActivePinia(createPinia())
  useAuthStore().user = {
    id: 'owner-1', username: 'owner', language: 'en', timezone: 'UTC', week_starts_on: 0,
    raw_payload_retention_days: 30, is_admin: false, is_active: true, deactivated_at: null,
  }
  setLocale('en')
  apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
    if (path === '/settings/ai/providers') return catalog
    if (path === '/settings/ai/connections' && !options) return { items: [mockConnection], next_after: null }
    if (path === '/settings/ai/preferences' && !options) return { active_connection_id: null }
    if (path.endsWith('/checks/latest')) return { id: 'check-1', configuration_version: 2, models: ['model-one', 'model-two'], status: 'available', models_truncated: false }
    if (path === '/settings/ai/routing' && !options) return { configuration_version: 1, entries: [{ connection_id: connection.id, position: 0, enabled: true, provider_kind: 'local', label: 'Local AI server', model_id: 'model-one', ready: true }], primary_connection_id: connection.id }
    if (path.startsWith('/settings/ai/consents?')) return { items: [], next_after: null }
    if (path === '/settings/ai/routing' && options?.method === 'PUT') {
      const body = JSON.parse(String(options.body)) as { entries: Array<{ connection_id: string; enabled: boolean }> }
      return { configuration_version: 2, entries: body.entries.map((entry, position) => ({ ...entry, position, provider_kind: 'local', label: 'Local AI server', model_id: 'model-one', ready: true })), primary_connection_id: body.entries.find(entry => entry.enabled)?.connection_id ?? null }
    }
    if (path === `/settings/ai/connections/${mockConnection.id}` && options?.method === 'PUT') {
      const body = JSON.parse(String(options.body)) as Record<string, unknown>
      mockConnection = { ...mockConnection, ...body, has_credential: Object.hasOwn(body, 'api_key') ? body.api_key !== null : mockConnection.has_credential, configuration_version: mockConnection.configuration_version + 1 } as ProviderConnectionView
      return mockConnection
    }
    throw new Error(`Unexpected request: ${path}`)
  })
})

async function mountLoaded() {
  const wrapper = mount(AccountAIProvidersView)
  mountedWrappers.push(wrapper)
  await flushPromises()
  return wrapper
}

describe('AI provider account settings', () => {
  it.each([
    { rejects: false, message: 'Sign-in code copied' },
    { rejects: true, message: 'Could not copy the sign-in code.' },
  ])('copies only the visible device code and reports clipboard result (rejects: $rejects)', async ({ rejects, message }) => {
    clipboardWriteMock.mockImplementation(rejects ? async () => { throw new Error('clipboard unavailable') } : async () => undefined)
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (/^\/settings\/ai\/connections\/[^/]+\/subscription\/authorizations\/[^/]+$/.test(path) && options?.method === 'PUT') {
        const parts = path.split('/')
        return {
          id: parts.pop(), state: 'pending', created_at: new Date().toISOString(),
          expires_at: new Date(Date.now() + 600_000).toISOString(), next_poll_at: new Date(Date.now() + 5_000).toISOString(),
          poll_interval_seconds: 5, user_code: 'ABCD-EFGH', verification_uri: 'https://auth.openai.com/codex/device',
        }
      }
      if (/^\/settings\/ai\/connections\/[^/]+$/.test(path)) return {
        ...connection, id: path.split('/')[4], provider_kind: 'chatgpt_plan', label: 'ChatGPT (subscription)',
        model_id: null, base_url: null, enabled: false, has_credential: false,
      }
      throw new Error(`Unexpected request: ${path}`)
    })
    const wrapper = mount(ChatGPTSubscriptionConnection, { props: { connectionId: 'plan-new', existing: false, connection: null } })
    mountedWrappers.push(wrapper)
    await wrapper.get('button').trigger('click')
    await flushPromises()
    const copy = wrapper.get('button[aria-label="Copy sign-in code"]')
    await copy.trigger('click')
    await flushPromises()
    expect(clipboardWriteMock).toHaveBeenCalledExactlyOnceWith('ABCD-EFGH')
    expect(wrapper.text()).toContain(message)
  })

  it('does not offer a copy action for terminal device authorization codes', async () => {
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/subscription')) return { state: 'disconnected', credential_version: 0, expires_at: null, has_credential: false }
      if (path.endsWith('/authorizations/current')) return {
        id: 'attempt-terminal', state: 'expired', created_at: new Date().toISOString(), expires_at: new Date().toISOString(),
        next_poll_at: null, poll_interval_seconds: 5, user_code: 'STALE-CODE', verification_uri: 'https://auth.openai.com/codex/device',
      }
      throw new Error(`Unexpected request: ${path}`)
    })
    const wrapper = mount(ChatGPTSubscriptionConnection, { props: { connectionId: 'plan-old', existing: true, connection: null } })
    mountedWrappers.push(wrapper)
    await flushPromises()
    expect(wrapper.text()).toContain('Continue with ChatGPT')
    expect(wrapper.find('button[aria-label="Copy sign-in code"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('STALE-CODE')
    expect(clipboardWriteMock).not.toHaveBeenCalled()
  })

  it('autosaves a selected model without resubmitting credentials', async () => {
    const wrapper = await mountLoaded()
    expect(wrapper.find('select[name="ai-provider"] option[value="chatgpt_plan"]').exists()).toBe(true)
    expect(wrapper.find('input[name="ai-key"]').exists()).toBe(false)

    await wrapper.get('select[name="ai-model"]').setValue('model-two')
    await flushPromises()
    const write = apiMock.mock.calls.find(([path, options]) => path === `/settings/ai/connections/${connection.id}` && options?.method === 'PUT')
    expect(write).toBeTruthy()
    const payload = JSON.parse(String(write?.[1]?.body)) as Record<string, unknown>
    expect(payload.model_id).toBe('model-two')
    expect(payload).not.toHaveProperty('api_key')
    expect(wrapper.find('button[type="submit"]').exists()).toBe(false)
  })

  it('autosaves compatible tool mode without a credential, reloads it, and rolls back a failed save', async () => {
    const wrapper = await mountLoaded()
    const toggle = wrapper.get('input[role="switch"][aria-label="Advanced data queries"]')
    expect((toggle.element as HTMLInputElement).checked).toBe(false)
    await toggle.setValue(true)
    await flushPromises()
    expect((wrapper.get('input[role="switch"][aria-label="Advanced data queries"]').element as HTMLInputElement).checked).toBe(true)
    const write = apiMock.mock.calls.find(([path, options]) => path === `/settings/ai/connections/${connection.id}` && options?.method === 'PUT')
    expect(write).toBeTruthy()
    const payload = JSON.parse(String(write?.[1]?.body)) as Record<string, unknown>
    expect(payload.compatible_tools_enabled).toBe(true)
    expect(payload).not.toHaveProperty('api_key')
    expect(mockConnection.compatible_tools_enabled).toBe(true)
    wrapper.unmount()

    const reloaded = await mountLoaded()
    expect((reloaded.get('input[role="switch"][aria-label="Advanced data queries"]').element as HTMLInputElement).checked).toBe(true)
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path === '/settings/ai/providers') return catalog
      if (path === '/settings/ai/connections' && !options) return { items: [mockConnection], next_after: null }
      if (path === '/settings/ai/preferences' && !options) return { active_connection_id: null }
      if (path.endsWith('/checks/latest')) return null
      if (path === `/settings/ai/connections/${mockConnection.id}` && options?.method === 'PUT') throw new Error('synthetic save failure')
      if (path === '/settings/ai/routing' && !options) return { configuration_version: 1, entries: [], primary_connection_id: null }
      if (path.startsWith('/settings/ai/consents?')) return { items: [], next_after: null }
      throw new Error(`Unexpected request: ${path}`)
    })
    await reloaded.get('input[role="switch"][aria-label="Advanced data queries"]').setValue(false)
    await flushPromises()
    expect((reloaded.get('input[role="switch"][aria-label="Advanced data queries"]').element as HTMLInputElement).checked).toBe(true)
    expect(reloaded.text()).toContain('Change could not be saved.')
  })

  it('disables the mode control while connection drafts are being edited', async () => {
    const wrapper = await mountLoaded()
    await wrapper.get('input[name="ai-endpoint"]').setValue('http://draft.example/v1')
    expect(wrapper.get('input[role="switch"][aria-label="Advanced data queries"]').attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('Save your server address, model, or key changes first.')
    expect(apiMock.mock.calls.some(([, options]) => options?.method === 'PUT')).toBe(false)
  })

  it('does not save or discard an API key draft when the tool mode control is disabled', async () => {
    const wrapper = await mountLoaded()
    await wrapper.findAll('button').find(button => button.text() === 'Change')!.trigger('click')
    await wrapper.get('input[name="ai-key"]').setValue('synthetic-unsaved-key')
    expect(wrapper.get('input[role="switch"][aria-label="Advanced data queries"]').attributes('disabled')).toBeDefined()
    expect(apiMock.mock.calls.some(([, options]) => options?.method === 'PUT')).toBe(false)
    expect((wrapper.get('input[name="ai-key"]').element as HTMLInputElement).value).toBe('synthetic-unsaved-key')
  })

  it('does not show the compatible mode switch for native providers', async () => {
    const wrapper = await mountLoaded()
    await wrapper.get('select[name="ai-provider"]').setValue('openai_api')
    expect(wrapper.find('input[role="switch"][aria-label="Advanced data queries"]').exists()).toBe(false)
  })

  it('reconciles an uncertain start by reading the same attempt and shows only the safe code', async () => {
    const attempt = {
      id: 'attempt-1', state: 'pending', created_at: new Date().toISOString(), expires_at: new Date(Date.now() + 600_000).toISOString(),
      next_poll_at: new Date(Date.now() + 5_000).toISOString(), poll_interval_seconds: 5, user_code: 'ABCD-EFGH', verification_uri: 'https://auth.openai.com/codex/device',
    }
    let planConnection: ProviderConnectionView = {
      ...connection, id: 'plan-draft', label: 'ChatGPT (Abonnement)', provider_kind: 'chatgpt_plan', model_id: null, base_url: null,
      enabled: false, configuration_version: 1, has_credential: false,
    } as ProviderConnectionView
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path === '/settings/ai/providers') return catalog
      if (path === '/settings/ai/connections' && !options) return { items: [], next_after: null }
      if (path === '/settings/ai/preferences' && !options) return { active_connection_id: null }
      if (path === '/settings/ai/routing' && !options) return { configuration_version: 1, entries: [], primary_connection_id: null }
      if (path.startsWith('/settings/ai/consents?')) return { items: [], next_after: null }
      if (/^\/settings\/ai\/connections\/[^/]+\/subscription\/authorizations\/[^/]+$/.test(path) && options?.method === 'PUT') {
        planConnection = { ...planConnection, id: path.split('/')[4]! }
        attempt.id = path.split('/').pop()!
        throw new Error('synthetic lost response')
      }
      if (path === `/settings/ai/connections/${planConnection.id}/subscription/authorizations/${attempt.id}`) return attempt
      if (path === `/settings/ai/connections/${planConnection.id}` && !options) return planConnection
      throw new Error(`Unexpected request: ${path}`)
    })
    const wrapper = await mountLoaded()
    await wrapper.get('select[name="ai-provider"]').setValue('chatgpt_plan')
    await wrapper.findAll('button').find(button => button.text().trim() === 'Continue with ChatGPT')!.trigger('click')
    await flushPromises()

    const request = apiMock.mock.calls.find(([path, options]) => path.includes('/subscription/authorizations/') && options?.method === 'PUT')
    expect(request).toBeTruthy()
    const body = JSON.parse(String(request?.[1]?.body)) as Record<string, unknown>
    expect(body).toEqual({ privacy_acknowledgement: 'subscription-device-oauth-2026-11-28', expected_credential_version: 0 })
    expect(apiMock.mock.calls.filter(([path, options]) => path.includes('/authorizations/') && options?.method === 'PUT')).toHaveLength(1)
    expect(apiMock.mock.calls.some(([path, options]) => path.endsWith(`/authorizations/${attempt.id}`) && !options)).toBe(true)
    expect(wrapper.text()).toContain('ABCD-EFGH')
    expect(wrapper.get('a').attributes('href')).toBe('https://auth.openai.com/codex/device')
    expect(wrapper.text()).not.toContain('access_token')
    expect(wrapper.text()).not.toContain('refresh_token')
  })

  it('backs off explicit busy polls without starting another authorization', async () => {
    vi.useFakeTimers()
    const expires = new Date(Date.now() + 300_000).toISOString()
    let attemptId = ''
    let polls = 0
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path.endsWith('/poll') && options?.method === 'POST') {
        polls++
        throw new ApiError('busy', 409, undefined, undefined, 'urn:calograph:problem:user-operation-busy')
      }
      if (/\/authorizations\/[^/]+$/.test(path) && options?.method === 'PUT') {
        attemptId = path.split('/').pop()!
        return { id: attemptId, state: 'pending', created_at: new Date().toISOString(), expires_at: expires, next_poll_at: new Date(Date.now() - 1).toISOString(), poll_interval_seconds: 5, user_code: 'DEMO-CODE', verification_uri: 'https://auth.openai.com/codex/device' }
      }
      if (path === '/settings/ai/connections/plan-new') {
        return { ...connection, id: 'plan-new', provider_kind: 'chatgpt_plan', model_id: null, enabled: false }
      }
      if (attemptId && path.endsWith(attemptId) && !options) {
        return { id: attemptId, state: 'expired', created_at: new Date().toISOString(), expires_at: expires, next_poll_at: null, poll_interval_seconds: 5 }
      }
      throw new Error(`Unexpected request: ${path}`)
    })
    const wrapper = mount(ChatGPTSubscriptionConnection, { props: { connectionId: 'plan-new', existing: false, connection: null } })
    mountedWrappers.push(wrapper)
    await wrapper.get('button').trigger('click')
    await flushPromises()
    await vi.advanceTimersByTimeAsync(500)
    expect(polls).toBe(1)
    await vi.advanceTimersByTimeAsync(4_999)
    expect(polls).toBe(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(polls).toBe(2)
    await vi.advanceTimersByTimeAsync(9_999)
    expect(polls).toBe(2)
    await vi.advanceTimersByTimeAsync(1)
    expect(polls).toBe(3)
    await vi.advanceTimersByTimeAsync(20_000)
    expect(polls).toBe(4)
    await vi.advanceTimersByTimeAsync(40_000)
    expect(polls).toBe(5)
    await vi.advanceTimersByTimeAsync(59_999)
    expect(polls).toBe(5)
    await vi.advanceTimersByTimeAsync(1)
    expect(polls).toBe(6)
    await vi.advanceTimersByTimeAsync(120_000)
    expect(polls).toBe(8)
    await vi.advanceTimersByTimeAsync(60_000)
    expect(polls).toBe(8)
    expect(apiMock.mock.calls.filter(([path, options]) => path.endsWith(attemptId) && options?.method === 'PUT')).toHaveLength(1)
    expect(apiMock.mock.calls.filter(([path, options]) => path.endsWith(attemptId) && !options)).toHaveLength(1)
    expect(wrapper.text()).toContain('expired')
  })

  it.each(['immediate', 'recovered'])('polls the same attempt to completion and automatically loads its model catalog (%s)', async (mode) => {
    vi.useFakeTimers()
    const expires = new Date(Date.now() + 5 * 60_000).toISOString()
    const due = new Date(Date.now() - 1_000).toISOString()
    let planId = ''
    let attemptId = ''
    let attemptReads = 0
    const planConnection = {
      ...connection, id: 'unused', label: 'ChatGPT (Abonnement)', provider_kind: 'chatgpt_plan', model_id: null, base_url: null,
      enabled: false, configuration_version: 1, has_credential: false,
    } as ProviderConnectionView
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path === '/settings/ai/providers') return catalog
      if (path === '/settings/ai/connections' && !options) return { items: [], next_after: null }
      if (path === '/settings/ai/preferences' && !options) return { active_connection_id: null }
      if (path === '/settings/ai/routing' && !options) return { configuration_version: 1, entries: [], primary_connection_id: null }
      if (path.startsWith('/settings/ai/consents?')) return { items: [], next_after: null }
      if (/^\/settings\/ai\/connections\/[^/]+\/subscription\/authorizations\/[^/]+$/.test(path) && options?.method === 'PUT') {
        const parts = path.split('/')
        planId = parts[4]!
        attemptId = parts.pop()!
        return { id: attemptId, state: 'pending', created_at: new Date().toISOString(), expires_at: expires, next_poll_at: due, poll_interval_seconds: 1, user_code: 'ABCD-EFGH', verification_uri: 'https://auth.openai.com/codex/device' }
      }
      if (path === `/settings/ai/connections/${planId}` && !options) return { ...planConnection, id: planId }
      if (path === `/settings/ai/connections/${planId}/subscription/authorizations/${attemptId}/poll` && options?.method === 'POST') {
        if (mode === 'recovered') throw new Error('synthetic lost poll response')
        return { id: attemptId, state: 'completed', created_at: new Date().toISOString(), expires_at: expires, next_poll_at: null, poll_interval_seconds: 1 }
      }
      if (path === `/settings/ai/connections/${planId}/subscription/authorizations/${attemptId}` && !options) {
        attemptReads += 1
        if (attemptReads === 2) throw new Error('synthetic transient status failure')
        return { id: attemptId, state: attemptReads === 1 ? 'exchanging' : 'completed', created_at: new Date().toISOString(), expires_at: expires, next_poll_at: null, poll_interval_seconds: 1 }
      }
      if (path === `/settings/ai/connections/${planId}/subscription`) return { state: 'ready', credential_version: 1, expires_at: expires, has_credential: true }
      if (path === `/settings/ai/connections/${planId}/checks/latest`) return null
      if (path === `/settings/ai/connections/${planId}/checks/check-loaded` && options?.method === 'PUT') return {
        id: 'check-loaded', connection_id: planId, configuration_version: 1, privacy_version: privacyVersion,
        started_at: new Date().toISOString(), completed_at: new Date().toISOString(), status: 'available',
        models: ['gpt-next'], models_truncated: false, selected_model_available: true,
        model_choices: [{ id: 'gpt-next', display_name: 'GPT Next' }],
      }
      if (path.includes(`/checks/`) && options?.method === 'PUT') return {
        id: 'check-loaded', connection_id: planId, configuration_version: 1, privacy_version: privacyVersion,
        started_at: new Date().toISOString(), completed_at: new Date().toISOString(), status: 'available',
        models: ['gpt-next'], models_truncated: false, selected_model_available: true,
        model_choices: [{ id: 'gpt-next', display_name: 'GPT Next' }],
      }
      throw new Error(`Unexpected request: ${path}`)
    })
    const wrapper = await mountLoaded()
    await wrapper.get('select[name="ai-provider"]').setValue('chatgpt_plan')
    await wrapper.findAll('button').find(button => button.text().trim() === 'Continue with ChatGPT')!.trigger('click')
    await flushPromises()
    await vi.advanceTimersByTimeAsync(500)
    await flushPromises()
    if (mode === 'recovered') {
      await vi.advanceTimersByTimeAsync(2_000)
      await vi.advanceTimersByTimeAsync(5_000)
      await flushPromises()
      expect(attemptReads).toBe(3)
    }

    expect(apiMock.mock.calls.some(([path, options]) => path.endsWith(`/authorizations/${attemptId}/poll`) && options?.method === 'POST')).toBe(true)
    expect(apiMock.mock.calls.some(([path, options]) => path.includes('/checks/') && options?.method === 'PUT')).toBe(true)
    expect(wrapper.find('select[name="subscription-model"] option[value="gpt-next"]').text()).toBe('GPT Next')
    expect(wrapper.text()).toContain('ChatGPT plan connected')
    expect(wrapper.text()).not.toContain('ABCD-EFGH')
    expect(apiMock.mock.calls.filter(([path, options]) => path.endsWith('/poll') && options?.method === 'POST')).toHaveLength(1)
  })

  it.each([false, true])('loads a returning plan account and reconciles versioned model saves (lost response: %s)', async (loseResponse) => {
    const plan = {
      ...connection, id: 'plan-ready', label: 'ChatGPT (Abonnement)', provider_kind: 'chatgpt_plan', model_id: 'gpt-current', base_url: null,
      enabled: true, configuration_version: 4, has_credential: true,
    } as ProviderConnectionView
    let current = plan
    let lost = false
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path === '/settings/ai/providers') return catalog
      if (path === '/settings/ai/connections' && !options) return { items: [plan], next_after: null }
      if (path === '/settings/ai/preferences' && !options) return { active_connection_id: plan.id }
      if (path.endsWith('/checks/latest')) return {
        id: 'check-current', connection_id: plan.id, configuration_version: current.configuration_version,
        privacy_version: privacyVersion, started_at: new Date().toISOString(), completed_at: new Date().toISOString(), status: 'available',
        models: ['gpt-current', 'gpt-next'], models_truncated: false, selected_model_available: true,
        model_choices: [{ id: 'gpt-current', display_name: 'GPT Current' }, { id: 'gpt-next', display_name: 'GPT Next' }],
      }
      if (path === `/settings/ai/connections/${plan.id}/subscription` && !options) return { state: 'ready', credential_version: 1, expires_at: null, has_credential: true }
      if (path === `/settings/ai/connections/${plan.id}/subscription/authorizations/current`) return null
      if (path === `/settings/ai/connections/${plan.id}` && !options) return current
      if (path.endsWith('/subscription/configuration') && options?.method === 'PUT') {
        const body = JSON.parse(String(options.body)) as { model_id: string; enabled: boolean; configuration_version: number }
        expect(body.configuration_version).toBe(current.configuration_version)
        expect(body.enabled).toBe(true)
        current = { ...current, model_id: body.model_id, configuration_version: current.configuration_version + 1 }
        if (loseResponse && !lost) { lost = true; throw new Error('synthetic lost committed response') }
        return current
      }
      if (path === '/settings/ai/routing' && !options) return { configuration_version: 1, entries: [{ connection_id: plan.id, position: 0, enabled: true, provider_kind: 'chatgpt_plan', label: 'ChatGPT', model_id: 'gpt-current', ready: true }], primary_connection_id: plan.id }
      if (path.startsWith('/settings/ai/consents?')) return { items: [], next_after: null }
      throw new Error(`Unexpected request: ${path}`)
    })
    const wrapper = await mountLoaded()
    await wrapper.get('select[name="ai-provider"]').setValue('chatgpt_plan')
    await flushPromises()
    expect(wrapper.find('select[name="subscription-model"] option[value="gpt-next"]').text()).toBe('GPT Next')
    await wrapper.get('select[name="subscription-model"]').setValue('gpt-next')
    await flushPromises()
    expect(wrapper.text()).toContain('Model saved')
    expect(apiMock.mock.calls.some(([path, options]) => path.endsWith('/subscription/configuration') && options?.method === 'PUT')).toBe(true)
    if (loseResponse) {
      await wrapper.get('select[name="subscription-model"]').setValue('gpt-current')
      await flushPromises()
      expect(current.configuration_version).toBe(6)
      expect(current.model_id).toBe('gpt-current')
      expect(wrapper.text()).toContain('Model saved')
    }
  })

  it('cancels an unconfirmed start before allowing a new authorization', async () => {
    let attemptPath = ''
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (options?.method === 'PUT') { attemptPath = path; throw new Error('synthetic undelivered start') }
      if (options?.method === 'DELETE') { expect(path).toBe(attemptPath); return undefined }
      throw new Error('synthetic authorization not found')
    })
    const wrapper = mount(ChatGPTSubscriptionConnection, { props: { connectionId: 'plan-new', existing: false, connection: null } })
    mountedWrappers.push(wrapper)
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('Check this sign-in status')
    await wrapper.findAll('button').find(button => button.text() === 'Check this sign-in status')!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).not.toContain('Continue with ChatGPT')
    await wrapper.findAll('button').find(button => button.text() === 'Cancel sign-in')!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('Continue with ChatGPT')
    expect(apiMock.mock.calls.filter(([, options]) => options?.method === 'PUT')).toHaveLength(1)
    expect(apiMock.mock.calls.filter(([, options]) => options?.method === 'DELETE')).toHaveLength(1)
  })

  it('refreshes a failed catalog check and preserves the configured model while loading', async () => {
    const plan = { ...connection, id: 'plan-ready', provider_kind: 'chatgpt_plan', base_url: null } as ProviderConnectionView
    let finishCheck!: (value: unknown) => void
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path.endsWith('/subscription')) return { state: 'ready', credential_version: 1, has_credential: true, expires_at: null }
      if (path.endsWith('/authorizations/current')) return null
      if (path.endsWith('/checks/latest')) return { configuration_version: plan.configuration_version, status: 'timeout', completed_at: new Date().toISOString(), model_choices: [] }
      if (path.includes('/checks/') && options?.method === 'PUT') return new Promise(resolve => { finishCheck = resolve })
      throw new Error(`Unexpected request: ${path}`)
    })
    const wrapper = mount(ChatGPTSubscriptionConnection, { props: { connectionId: plan.id, existing: true, connection: plan } })
    mountedWrappers.push(wrapper)
    await flushPromises()
    expect(wrapper.get<HTMLSelectElement>('select').element.value).toBe('model-one')
    expect(apiMock.mock.calls.filter(([, options]) => options?.method === 'PUT')).toHaveLength(1)
    finishCheck({ configuration_version: plan.configuration_version, status: 'available', model_choices: [{ id: 'model-one', display_name: 'Current model' }] })
    await flushPromises()
    expect(wrapper.get<HTMLSelectElement>('select').element.disabled).toBe(false)
    expect(wrapper.get('option[value="model-one"]').text()).toBe('Current model')
  })

  it('blocks further configuration writes while a lost save cannot be reconciled', async () => {
    const plan = { ...connection, id: 'plan-ready', provider_kind: 'chatgpt_plan', base_url: null } as ProviderConnectionView
    apiMock.mockImplementation(async (path: string) => {
      if (path.endsWith('/subscription')) return { state: 'ready', credential_version: 1, has_credential: true, expires_at: null }
      if (path.endsWith('/authorizations/current')) return null
      if (path.endsWith('/checks/latest')) return { configuration_version: plan.configuration_version, status: 'available', completed_at: new Date().toISOString(), model_choices: [{ id: 'model-one', display_name: 'One' }, { id: 'model-two', display_name: 'Two' }] }
      throw new Error('synthetic network failure')
    })
    const wrapper = mount(ChatGPTSubscriptionConnection, { props: { connectionId: plan.id, existing: true, connection: plan } })
    mountedWrappers.push(wrapper)
    await flushPromises()
    await wrapper.get('select').setValue('model-two')
    await flushPromises()
    expect(wrapper.get<HTMLSelectElement>('select').element.disabled).toBe(true)
    expect(wrapper.text()).toContain('The save status is unknown')
    await wrapper.get('select').setValue('model-one')
    await flushPromises()
    expect(apiMock.mock.calls.filter(([path, options]) => path.endsWith('/configuration') && options?.method === 'PUT')).toHaveLength(1)
  })

  it.each([false, true])('reconciles a lost disconnect response without repeating deletion (status unavailable: %s)', async (readFails) => {
    const plan = { ...connection, id: 'plan-ready', provider_kind: 'chatgpt_plan', base_url: null } as ProviderConnectionView
    let disconnected = false
    let deletes = 0
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path.endsWith('/subscription') && options?.method === 'DELETE') { disconnected = true; deletes += 1; throw new Error('synthetic lost deletion response') }
      if (path.endsWith('/subscription')) {
        if (disconnected && readFails) throw new Error('synthetic unavailable status')
        return { state: disconnected ? 'disconnected' : 'ready', credential_version: disconnected ? 2 : 1, has_credential: !disconnected, expires_at: null }
      }
      if (path === `/settings/ai/connections/${plan.id}`) return { ...plan, enabled: !disconnected, configuration_version: disconnected ? 3 : 2 }
      if (path.endsWith('/authorizations/current')) return null
      if (path.endsWith('/checks/latest')) return { configuration_version: plan.configuration_version, status: 'available', completed_at: new Date().toISOString(), model_choices: [{ id: 'model-one', display_name: 'One' }] }
      throw new Error(`Unexpected request: ${path}`)
    })
    const wrapper = mount(ChatGPTSubscriptionConnection, { props: { connectionId: plan.id, existing: true, connection: plan } })
    mountedWrappers.push(wrapper)
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === 'Disconnect ChatGPT')!.trigger('click')
    await flushPromises()
    await wrapper.get('[role="dialog"] .dialog-actions button.danger').trigger('click')
    await flushPromises()
    expect(deletes).toBe(1)
    expect(wrapper.text()).not.toContain('ChatGPT plan connected')
    expect(wrapper.find('select[name="subscription-model"]').exists()).toBe(false)
    expect(wrapper.text()).toContain(readFails ? 'Check this sign-in status' : 'Continue with ChatGPT')
  })

  it('does not submit a pending replacement key when the model changes', async () => {
    const wrapper = await mountLoaded()
    const changeKey = wrapper.findAll('button').find(button => button.text().trim() === 'Change')
    expect(changeKey).toBeTruthy()
    await changeKey!.trigger('click')
    await wrapper.get('input[name="ai-key"]').setValue('synthetic-replacement-key')
    await wrapper.get('select[name="ai-model"]').setValue('__manual__')
    await wrapper.get('input[name="ai-manual-model"]').setValue('model-two')
    await flushPromises()
    expect(apiMock.mock.calls.filter(([path, options]) => path === `/settings/ai/connections/${connection.id}` && options?.method === 'PUT')).toHaveLength(0)
    expect(wrapper.get<HTMLInputElement>('input[name="ai-key"]').element.value).toBe('synthetic-replacement-key')
  })

  it('clears a credential draft when the authenticated account changes', async () => {
    const wrapper = await mountLoaded()
    await wrapper.findAll('button').find(button => button.text().trim() === 'Change')!.trigger('click')
    await wrapper.get('input[name="ai-key"]').setValue('synthetic-key')
    useAuthStore().user = { ...useAuthStore().user!, id: 'owner-2' }
    await flushPromises()
    expect(wrapper.find('input[name="ai-key"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('The session changed. Please reload this page.')
  })

  it('does not start model discovery when the account changes during a connection save', async () => {
    let resolveWrite: ((value: ProviderConnectionView) => void) | undefined
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path === '/settings/ai/providers') return catalog
      if (path === '/settings/ai/connections' && !options) return { items: [connection], next_after: null }
      if (path === '/settings/ai/preferences' && !options) return { active_connection_id: null }
      if (path.endsWith('/checks/latest')) return { id: 'check-1', configuration_version: 2, models: ['model-one'], status: 'available', models_truncated: false }
      if (path === '/settings/ai/routing' && !options) return { configuration_version: 1, entries: [], primary_connection_id: null }
      if (path.startsWith('/settings/ai/consents?')) return { items: [], next_after: null }
      if (path === `/settings/ai/connections/${connection.id}` && options?.method === 'PUT') return new Promise<ProviderConnectionView>(resolve => { resolveWrite = resolve })
      throw new Error(`Unexpected API request: ${path}`)
    })
    const wrapper = await mountLoaded()
    await wrapper.get('input[name="ai-test-consent"]').setValue(true)
    const connect = wrapper.findAll('button').find(button => button.text().trim() === 'Save access and load models')
    await connect?.trigger('click')
    await flushPromises()
    expect(resolveWrite).toBeTruthy()
    useAuthStore().user = { ...useAuthStore().user!, id: 'owner-2' }
    resolveWrite?.(connection)
    await flushPromises()
    expect(apiMock.mock.calls.some(([path, options]) => /\/checks\/[^/]+$/.test(path) && options?.method === 'PUT')).toBe(false)
    expect(wrapper.text()).toContain('The session changed. Please reload this page.')
  })

  it('requires a replacement key before changing a credential-bound endpoint', async () => {
    const wrapper = await mountLoaded()
    await wrapper.get('input[name="ai-endpoint"]').setValue('http://another-synthetic-provider:8081/v1')
    expect(wrapper.text()).toContain('Replace or remove the saved key before using another server.')
    await wrapper.get('input[name="ai-test-consent"]').setValue(true)
    const connectButton = wrapper.findAll('button').find(button => button.text().trim() === 'Save access and load models')
    await connectButton?.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('Replace or remove the saved key before using another server.')
    expect(apiMock.mock.calls.filter(([path, options]) => path === `/settings/ai/connections/${connection.id}` && options?.method === 'PUT')).toHaveLength(0)
  })

  it('removes a saved key only after the explicit action and disables the connection', async () => {
    const wrapper = await mountLoaded()
    await wrapper.findAll('button').find(button => button.text().trim() === 'Remove')!.trigger('click')
    const removeButton = wrapper.findAll('button').find(button => button.text().trim() === 'Remove key and disable connection')
    expect(removeButton).toBeTruthy()
    await removeButton!.trigger('click')
    await flushPromises()
    const write = apiMock.mock.calls.find(([path, options]) => path === `/settings/ai/connections/${connection.id}` && options?.method === 'PUT')
    expect(write).toBeTruthy()
    const payload = JSON.parse(String(write?.[1]?.body)) as Record<string, unknown>
    expect(payload.api_key).toBeNull()
    expect(payload.enabled).toBe(false)
    expect(wrapper.get<HTMLInputElement>('input[name="ai-key"]').element.value).toBe('')
  })
})
afterEach(() => {
  for (const wrapper of mountedWrappers.splice(0)) wrapper.unmount()
  vi.restoreAllMocks()
  vi.useRealTimers()
  if (originalClipboardDescriptor) Object.defineProperty(navigator, 'clipboard', originalClipboardDescriptor)
  else Reflect.deleteProperty(navigator, 'clipboard')
})
