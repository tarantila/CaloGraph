import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'
const { apiMock } = vi.hoisted(() => ({ apiMock: vi.fn() }))
vi.mock('../src/api', () => ({ api: apiMock, ApiError: class ApiError extends Error {
  constructor(message: string, public status: number, public requestId?: string, public retryAfter?: string, public problemType?: string) { super(message) }
}, ApiTransportError: class ApiTransportError extends Error {} }))
import { ApiError, ApiTransportError } from '../src/api'
import { i18n, setLocale } from '../src/i18n'
import type { AIConsentPut, AttachmentView, ConversationView, ExpertSetup, RunPut, RunView } from '../src/generated/ai-contracts'
import NutritionExpertView from '../src/views/NutritionExpertView.vue'
import { useAuthStore } from '../src/stores/auth'
import { setAuthenticatedIdentity } from '../src/auth-session'

const connection = { id: 'connection-1', provider_kind: 'local' as const, label: 'Synthetic provider', model_id: 'synthetic-model', base_url: 'http://synthetic.invalid/v1', enabled: true, compatible_tools_enabled: false, has_credential: false, configuration_version: 3, timeout_seconds: 30, created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }
let state: ExpertSetup
let activeRun: ExpertSetup['active_run'] = null
let grants: Record<string, object>
let conversations: ConversationView[]
let turns: RunView[]
let delivered: RunPut[]
let lostResponse: boolean
let attachments: AttachmentView[]
let pagedHistory = false
let releaseConversationList: (() => void) | null = null
let conversationListRequestCount = 0
let nextUploadFailure: unknown
let wrappers: ReturnType<typeof mount>[]
function button(wrapper: ReturnType<typeof mount>, name: string) { return wrapper.findAll('button').find(item => item.text() === name)! }
function dispatchTransfer(target: Element, type: string, options: { files?: File[]; types?: string[] } = {}): Event {
  const files = options.files ?? []
  const transfer = {
    types: options.types ?? (files.length ? ['Files'] : []),
    items: files.map(() => ({ kind: 'file' })),
    files,
    dropEffect: 'none',
  } as unknown as DataTransfer
  const event = new Event(type, { bubbles: true, cancelable: true })
  Object.defineProperty(event, 'dataTransfer', { value: transfer })
  target.dispatchEvent(event)
  return event
}
async function mounted(query = '', userId = 'synthetic-owner') {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/nutrition-expert', name: 'nutrition-expert', component: { template: '<div />' } },
    { path: '/konto/ki-anbieter', name: 'account-ai-providers', component: { template: '<div />' } },
    { path: '/settings/expert', name: 'account-nutrition-expert', component: { template: '<div />' } },
  ] })
  await router.push('/nutrition-expert' + query)
  setActivePinia(createPinia())
  useAuthStore().user = { id: userId, username: userId, language: 'en', timezone: 'Europe/Berlin', week_starts_on: 0, raw_payload_retention_days: 30, is_admin: false, is_active: true, deactivated_at: null }
  setAuthenticatedIdentity(userId)
  const wrapper = mount(NutritionExpertView, { global: { plugins: [router, i18n] } })
  wrappers.push(wrapper)
  await flushPromises()
  return { wrapper, router }
}
function writes() { return apiMock.mock.calls.filter(([, options]) => options?.method === 'PUT') }
function savedRun(id: string, payload: RunPut): RunView {
  return { ...payload, id, conversation_id: conversations[0]!.id, state: 'succeeded', error_code: null, provider_kind: 'local', model_id: 'synthetic-model', created_at: '2026-11-14T01:00:00Z', dispatched_at: '2026-11-14T01:00:00Z', finished_at: '2026-11-14T01:00:01Z', coverage_start: '2020-01-01', coverage_end: '2026-11-14', answer: { text: 'Synthetic response <script>unsafe</script>', findings: [{ kind: 'observation', text: 'Grounded finding', evidence_ids: ['nutrition:day:2026-11-14'] }] } }
}
beforeEach(() => {
  window.localStorage.removeItem('calograph.nutrition-expert.dictation-notice.v1.synthetic-owner')
  window.localStorage.removeItem('calograph.nutrition-expert.dictation-notice.v1.other-owner')
  setLocale('en'); wrappers = []; conversations = []; turns = []; activeRun = null; delivered = []; grants = {}; attachments = []; pagedHistory = false; releaseConversationList = null; conversationListRequestCount = 0; nextUploadFailure = undefined; lostResponse = false
  state = { connection, generation_available: true, consent: null, preferences: { data_domains: ['nutrition', 'targets', 'weight', 'activity', 'profile', 'health_context'], include_meal_names: true, configuration_version: 1 } }
  nextUploadFailure = undefined
  apiMock.mockReset()
  apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
    const payload = typeof options?.body === 'string' ? JSON.parse(options.body) : undefined
    if (path.startsWith('/expert/setup?') || path === '/expert/setup') {
      const purpose = new URL(path, 'http://synthetic.invalid').searchParams.get('mode') === 'analysis' ? 'nutrition_check_in' : 'nutrition_chat'
      const requestedAttachments = new URL(path, 'http://synthetic.invalid').searchParams.get('include_attachments') === 'true'
      const saved = grants[purpose] as { include_attachments?: boolean } | undefined
      return { ...state, active_run: activeRun, consent: saved && (!requestedAttachments || saved.include_attachments) ? saved : null }
    }
    if (path.startsWith('/expert/conversations?')) {
      conversationListRequestCount++
      if (releaseConversationList) await new Promise<void>(resolve => { const release = releaseConversationList!; releaseConversationList = () => { release(); resolve() } })
      return { items: conversations, next_before: null }
    }
    if (path.startsWith('/settings/ai/consents/') && options?.method === 'PUT') {
      const consent = { ...payload, id: path.split('/').at(-1), provider_kind: 'local', model_id: 'synthetic-model', state: 'active', revoked_at: null }
      grants[payload.purpose] = consent; return consent
    }
    if (path.startsWith('/settings/ai/consents?')) {
      return { items: Object.values(grants).filter(grant => (grant as { connection_id?: string }).connection_id === connection.id), next_after: null }
    }
    if (path === '/settings/expert' && options?.method === 'PUT') return { ...payload, configuration_version: 2 }
    if (path.endsWith('/consents') && options?.method === 'DELETE') { grants = {}; return undefined }
    if (/\/turns\//.test(path) && options?.method === 'PUT') {
      const id = path.split('/').at(-1)!
      let run = turns.find(item => item.id === id)
      if (!run) { delivered.push(payload); run = savedRun(id, payload); turns.push(run) }
      if (lostResponse) { lostResponse = false; throw new Error('Transport failure') }
      return run
    }
    if (path.startsWith('/expert/runs/')) {
      const run = turns.find(item => item.id === path.split('/').at(-1))
      if (!run) return Promise.reject(new Error('Missing'))
      if (!['queued', 'running'].includes(run.state) && activeRun?.id === run.id) activeRun = null
      return run
    }
    if (/\/attachments\//.test(path)) {
      const id = path.split('/').at(-1)!
      if (options?.method === 'PUT') {
        if (nextUploadFailure) { const cause = nextUploadFailure; nextUploadFailure = undefined; throw cause }
        const file = options.body as File
        const result: AttachmentView = { id, file_name: file.name, byte_size: file.size, media_type: file.type as AttachmentView['media_type'], created_at: '2026-11-14T00:00:00Z' }
        attachments.push(result); return result
      }
      attachments = attachments.filter(item => item.id !== id); return undefined
    }
    if (path.endsWith('/attachments')) return attachments
    if (path.includes('/turns?')) {
      if (pagedHistory && !new URL(path, 'http://synthetic.invalid').searchParams.has('before_id')) {
        const recent = turns.find(item => item.id === 'recent')
        return { items: recent ? [recent] : [], next_before: { created_at: '2026-11-13T00:00:00Z', id: 'older-cursor' } }
      }
      if (pagedHistory) return { items: turns.filter(item => item.id === 'older'), next_before: null }
      const conversationId = path.split('/')[3]
      return { items: turns.filter(item => item.conversation_id === conversationId).reverse(), next_before: null }
    }
    if (path.startsWith('/expert/conversations/')) {
      const id = path.split('/').at(-1)!
      if (options?.method === 'DELETE') { conversations = conversations.filter(item => item.id !== id); return undefined }
      if (options?.method === 'PUT') { const item = { id, mode: payload.mode, created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }; conversations = [item, ...conversations.filter(existing => existing.id !== id)]; return item }
      return conversations.find(item => item.id === id)
    }
    throw new Error('Unexpected test path ' + path)
  })
})
afterEach(() => { wrappers.forEach(wrapper => wrapper.unmount()); setAuthenticatedIdentity(null); vi.restoreAllMocks(); vi.unstubAllGlobals() })

describe('Nutrition Expert chat', () => {
  it('shows live previews, ignores older snapshots, and preserves the next draft', async () => {
    vi.useFakeTimers()
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    const running: RunView = { ...savedRun('active-run', { kind: 'chat', message: 'Synthetic question', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), state: 'running', answer: null, preview_text: 'First', preview_version: 2 }
    turns = [running]
    const implementation = apiMock.getMockImplementation()!
    const snapshots: RunView[] = [
      { ...running, preview_text: 'Stale', preview_version: 1 },
      { ...running, preview_text: 'First **second** <script>unsafe</script>', preview_version: 3 },
      { ...running, state: 'succeeded', preview_text: null, preview_version: 4, answer: { text: 'Validated final answer' } },
    ]
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path === '/expert/runs/active-run') return snapshots.shift()!
      return implementation(path, options)
    })
    const { wrapper } = await mounted('?conversation=conversation-1')
    try {
      expect(wrapper.get('.response-preview').attributes('aria-busy')).toBe('true')
      expect(wrapper.get('.response-preview').text()).toContain('First')
      expect(wrapper.findAll('.response-preview .typing-dot')).toHaveLength(3)
      await wrapper.get('textarea').setValue('Draft for later')
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(wrapper.get('.response-preview').text()).toContain('First')
      expect(wrapper.get('.response-preview').text()).not.toContain('Stale')
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(wrapper.get('.response-preview').text()).toContain('second')
      expect(wrapper.find('.response-preview script').exists()).toBe(false)
      await wrapper.get('textarea').trigger('keydown', { key: 'Enter' })
      expect(delivered).toHaveLength(0)
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(wrapper.find('.response-preview').exists()).toBe(false)
      expect(wrapper.get('.answer-text').text()).toBe('Validated final answer')
      expect(wrapper.get('textarea').element).toHaveProperty('value', 'Draft for later')
      expect(delivered).toHaveLength(0)
    } finally { wrapper.unmount(); vi.useRealTimers() }
  })

  it.each(['failed', 'cancelled', 'interrupted'] as const)('clears provisional text when a run becomes %s', async terminal => {
    vi.useFakeTimers()
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    const running: RunView = { ...savedRun('active-run', { kind: 'chat', message: 'Synthetic question', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), state: 'running', answer: null, preview_text: null, preview_version: 0 }
    turns = [running]
    const implementation = apiMock.getMockImplementation()!
    const snapshots: RunView[] = [
      { ...running, preview_text: 'Provisional answer', preview_version: 1 },
      { ...running, state: terminal, preview_text: null, preview_version: 2 },
    ]
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => path === '/expert/runs/active-run' ? snapshots.shift()! : implementation(path, options))
    const { wrapper } = await mounted('?conversation=conversation-1')
    try {
      expect(wrapper.find('.typing-indicator').exists()).toBe(true)
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(wrapper.get('.response-preview').text()).toContain('Provisional answer')
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(wrapper.find('.response-preview').exists()).toBe(false)
      expect(wrapper.find('.typing-indicator').exists()).toBe(false)
      expect(wrapper.text()).not.toContain('Provisional answer')
      expect(delivered).toHaveLength(0)
    } finally { wrapper.unmount(); vi.useRealTimers() }
  })

  it.each([false, true])('follows growing text only when the reader is near the bottom: %s', async nearBottom => {
    vi.useFakeTimers()
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    const running: RunView = { ...savedRun('active-run', { kind: 'chat', message: 'Synthetic question', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), state: 'running', answer: null, preview_text: 'First', preview_version: 1 }
    turns = [running]
    const implementation = apiMock.getMockImplementation()!
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => path === '/expert/runs/active-run'
      ? { ...running, preview_text: 'First, then more text', preview_version: 2 } : implementation(path, options))
    const { wrapper } = await mounted('?conversation=conversation-1')
    try {
      const transcript = wrapper.get('.expert-transcript').element
      let scrollTop = nearBottom ? 550 : 100
      const move = vi.fn((value: number) => { scrollTop = value })
      Object.defineProperties(transcript, {
        scrollHeight: { configurable: true, get: () => 1000 },
        clientHeight: { configurable: true, get: () => 400 },
        scrollTop: { configurable: true, get: () => scrollTop, set: move },
      })
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(wrapper.get('.response-preview').text()).toContain('more text')
      if (nearBottom) expect(move).toHaveBeenCalledWith(1000)
      else { expect(move).not.toHaveBeenCalled(); expect(scrollTop).toBe(100) }
    } finally { wrapper.unmount(); vi.useRealTimers() }
  })

  it.each(['account switch', 'conversation navigation', 'unmount'] as const)('discards a delayed preview after %s', async scenario => {
    vi.useFakeTimers()
    conversations = [
      { id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' },
      { id: 'conversation-2', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' },
    ]
    const running: RunView = { ...savedRun('active-run', { kind: 'chat', message: 'Synthetic question', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), state: 'running', answer: null, preview_text: 'First', preview_version: 1 }
    turns = [running]
    const implementation = apiMock.getMockImplementation()!
    let resolveStatus: ((value: RunView) => void) | undefined
    apiMock.mockImplementation((path: string, options?: RequestInit) => path === '/expert/runs/active-run'
      ? new Promise<RunView>(resolve => { resolveStatus = resolve }) : implementation(path, options))
    const { wrapper, router } = await mounted('?conversation=conversation-1')
    try {
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(resolveStatus).toBeDefined()
      if (scenario === 'account switch') {
        useAuthStore().user = { ...useAuthStore().user!, id: 'different-owner' }
        setAuthenticatedIdentity('different-owner')
        await flushPromises()
      } else if (scenario === 'conversation navigation') {
        await router.push({ query: { conversation: 'conversation-2' } }); await flushPromises()
      } else wrapper.unmount()
      resolveStatus?.({ ...running, preview_text: 'Private delayed preview', preview_version: 2 })
      await flushPromises()
      expect(wrapper.text()).not.toContain('Private delayed preview')
      expect(delivered).toHaveLength(0)
    } finally { wrapper.unmount(); vi.useRealTimers() }
  })

  it.each([
    ['de', 'Einstellungen', 'Wähle zuerst einen aktiven KI-Anbieter mit einem Modell in deinen Einstellungen.'],
    ['en', 'settings', 'First select an active AI provider and model in your settings.'],
  ] as const)('links the %s provider notice to AI settings', async (locale, linkText, notice) => {
    setLocale(locale)
    state = { ...state, generation_available: false, connection: null }
    const { wrapper } = await mounted()
    const alert = wrapper.get('.expert-notice')
    expect(alert.text()).toBe(notice)
    const links = alert.findAll('a')
    expect(links).toHaveLength(1)
    expect(links[0]!.text()).toBe(linkText)
    expect(links[0]!.attributes('href')).toBe('/konto/ki-anbieter')
    expect(links[0]!.attributes('tabindex')).toBeUndefined()
    expect(links[0]!.element).toHaveProperty('tabIndex', 0)
  })

  it('keeps the draft editable and waits for another conversation without showing its messages or resending', async () => {
    vi.useFakeTimers()
    conversations = [
      { id: 'current-conversation', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' },
      { id: 'other-conversation', mode: 'chat', created_at: '2026-11-13T00:00:00Z', updated_at: '2026-11-13T00:00:00Z' },
    ]
    const otherTurn = { ...savedRun('other-run', { kind: 'chat', message: 'private other message', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), conversation_id: 'other-conversation', state: 'running' as const, answer: null }
    turns = [otherTurn]
    activeRun = { id: otherTurn.id, conversation_id: otherTurn.conversation_id, state: 'running' }
    const { wrapper } = await mounted('?conversation=current-conversation')
    try {
      expect(wrapper.get('.expert-active-run-notice').text()).toContain('another conversation')
      expect(wrapper.find('.expert-active-run-notice a').attributes('href')).toContain('other-conversation')
      expect(wrapper.get('textarea').attributes('disabled')).toBeUndefined()
      expect(wrapper.text()).not.toContain('private other message')
      await wrapper.get('textarea').setValue('Draft while waiting')
      await wrapper.get('form').trigger('submit')
      expect(writes().filter(([path]) => String(path).includes('/turns/'))).toHaveLength(0)

      turns[0] = { ...otherTurn, state: 'succeeded', answer: { text: 'private other answer' } }
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(wrapper.find('.expert-active-run-notice').exists()).toBe(false)
      expect(wrapper.get('textarea').element).toHaveProperty('value', 'Draft while waiting')
      expect(wrapper.get('button.composer-send').attributes('disabled')).toBeUndefined()
      expect(wrapper.text()).not.toContain('private other answer')
      expect(writes().filter(([path]) => String(path).includes('/turns/'))).toHaveLength(0)
    } finally { wrapper.unmount(); vi.useRealTimers() }
  })

  it('treats the exact active-run conflict as an unsent draft and performs no automatic retry', async () => {
    conversations = [{ id: 'current-conversation', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    grants.nutrition_chat = { id: 'grant-1', include_attachments: true, connection_id: connection.id }
    const implementation = apiMock.getMockImplementation()!
    let rejected = false
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (/\/turns\//.test(path) && options?.method === 'PUT' && !rejected) {
        rejected = true
        activeRun = { id: 'active-other-run', conversation_id: 'other-conversation', state: 'running' }
        throw new ApiError('busy', 409, undefined, undefined, 'urn:calograph:problem:expert-run-active')
      }
      return implementation(path, options)
    })
    const { wrapper } = await mounted('?conversation=current-conversation')
    await wrapper.get('textarea').setValue('Keep this unsent')
    await wrapper.get('form').trigger('submit'); await flushPromises()
    expect(wrapper.get('.expert-active-run-notice').text()).toContain('another conversation')
    expect(wrapper.get('textarea').element).toHaveProperty('value', 'Keep this unsent')
    expect(writes().filter(([path]) => String(path).includes('/turns/'))).toHaveLength(1)
    expect(apiMock.mock.calls.some(([path]) => String(path) === '/expert/runs/undefined')).toBe(false)
  })

  it.each(['preflight', 'conflict'] as const)('synchronizes a run started in the same conversation during %s without sending the draft', async stage => {
    vi.useFakeTimers()
    conversations = [{ id: 'current-conversation', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    grants.nutrition_chat = { id: 'grant-1', include_attachments: true, connection_id: connection.id }
    const sameRun: RunView = { ...savedRun('same-tab-race', { kind: 'chat', message: 'Started in the other tab', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), conversation_id: 'current-conversation', state: 'running', answer: null }
    let armed = false
    const implementation = apiMock.getMockImplementation()!
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      const preflight = stage === 'preflight' && path.startsWith('/expert/setup')
      const conflict = stage === 'conflict' && /\/turns\//.test(path) && options?.method === 'PUT'
      if (armed && (preflight || conflict)) {
        armed = false
        activeRun = { id: sameRun.id, conversation_id: sameRun.conversation_id, state: 'running' }
        turns = [sameRun]
        if (conflict) throw new ApiError('busy', 409, undefined, undefined, 'urn:calograph:problem:expert-run-active')
      }
      return implementation(path, options)
    })
    const { wrapper } = await mounted('?conversation=current-conversation')
    try {
      armed = true
      await wrapper.get('textarea').setValue('My unsent draft')
      await wrapper.get('form').trigger('submit'); await flushPromises()
      expect(wrapper.text()).toContain('Started in the other tab')
      expect(wrapper.find('button[aria-label="Cancel response"]').exists()).toBe(true)
      expect(wrapper.find('.expert-active-run-notice').exists()).toBe(false)
      expect(wrapper.get('textarea').element).toHaveProperty('value', 'My unsent draft')
      const expected = stage === 'conflict' ? 1 : 0
      expect(writes().filter(([path]) => String(path).includes('/turns/'))).toHaveLength(expected)
      turns = [{ ...sameRun, state: 'succeeded', answer: { text: 'Completed in the same conversation' } }]
      activeRun = null
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(wrapper.get('.answer-text').text()).toBe('Completed in the same conversation')
      expect(wrapper.get('textarea').element).toHaveProperty('value', 'My unsent draft')
      expect(wrapper.get('.composer-send').attributes('disabled')).toBeUndefined()
      expect(writes().filter(([path]) => String(path).includes('/turns/'))).toHaveLength(expected)
    } finally { wrapper.unmount(); vi.useRealTimers() }
  })

  it.each(['setup', 'send'] as const)('shows a neutral account-busy message for a pre-claim 409 during %s', async stage => {
    conversations = [{ id: 'current-conversation', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    grants.nutrition_chat = { id: 'grant-1', include_attachments: true, connection_id: connection.id }
    const { wrapper } = await mounted('?conversation=current-conversation')
    const implementation = apiMock.getMockImplementation()!
    let rejected = false
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      const shouldReject = stage === 'setup'
        ? path.startsWith('/expert/setup?')
        : /\/turns\//.test(path) && options?.method === 'PUT'
      if (shouldReject && !rejected) {
        rejected = true
        throw new ApiError('busy', 409, undefined, undefined, 'urn:calograph:problem:user-operation-busy')
      }
      return implementation(path, options)
    })
    await wrapper.get('textarea').setValue('Draft survives account busy')
    await wrapper.get('form').trigger('submit'); await flushPromises()
    expect(wrapper.text()).toContain('CaloGraph is busy with another account operation')
    expect(wrapper.text()).not.toContain('Check your settings')
    expect(wrapper.get('textarea').element).toHaveProperty('value', 'Draft survives account busy')
    expect(writes().filter(([path]) => String(path).includes('/turns/'))).toHaveLength(stage === 'setup' ? 0 : 1)
  })

  it('synchronizes a same-conversation active run that was missing from the loaded turn page', async () => {
    conversations = [{ id: 'current-conversation', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    const currentRun = { ...savedRun('same-run', { kind: 'chat', message: 'Current-tab request', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), conversation_id: 'current-conversation', state: 'running' as const, answer: null }
    turns = [currentRun]
    activeRun = { id: currentRun.id, conversation_id: currentRun.conversation_id, state: 'running' }
    const implementation = apiMock.getMockImplementation()!
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path.includes('/turns?')) return { items: [], next_before: null }
      return implementation(path, options)
    })
    const { wrapper } = await mounted('?conversation=current-conversation')
    expect(apiMock.mock.calls.some(([path]) => path === '/expert/runs/same-run')).toBe(true)
    expect(wrapper.text()).toContain('Current-tab request')
    expect(wrapper.find('.expert-active-run-notice').exists()).toBe(false)
    expect(writes().filter(([path]) => String(path).includes('/turns/'))).toHaveLength(0)
  })

  it.each(['account switch', 'conversation navigation', 'unmount'] as const)(
    'ignores a late other-conversation status response after %s', async scenario => {
      vi.useFakeTimers()
      conversations = [
        { id: 'current-conversation', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' },
        { id: 'other-conversation', mode: 'chat', created_at: '2026-11-13T00:00:00Z', updated_at: '2026-11-13T00:00:00Z' },
        { id: 'third-conversation', mode: 'chat', created_at: '2026-11-12T00:00:00Z', updated_at: '2026-11-12T00:00:00Z' },
      ]
      const otherTurn = { ...savedRun('late-other-run', { kind: 'chat', message: 'private other message', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), conversation_id: 'other-conversation', state: 'running' as const, answer: null }
      turns = [otherTurn]
      activeRun = { id: otherTurn.id, conversation_id: otherTurn.conversation_id, state: 'running' }
      let resolveStatus: ((value: RunView) => void) | undefined
      const implementation = apiMock.getMockImplementation()!
      apiMock.mockImplementation((path: string, options?: RequestInit) => {
        if (path === '/expert/runs/late-other-run') return new Promise<RunView>(resolve => { resolveStatus = resolve })
        return implementation(path, options)
      })
      const { wrapper, router } = await mounted('?conversation=current-conversation')
      try {
        vi.advanceTimersByTime(700)
        await flushPromises()
        expect(resolveStatus).toBeDefined()
        if (scenario === 'account switch') {
          useAuthStore().user = { ...useAuthStore().user!, id: 'different-owner' }
          setAuthenticatedIdentity('different-owner')
          await flushPromises()
        } else if (scenario === 'conversation navigation') {
          await router.push({ query: { conversation: 'third-conversation' } })
          await flushPromises()
        } else {
          wrapper.unmount()
        }
        resolveStatus?.(otherTurn)
        await flushPromises()
        expect(wrapper.text()).not.toContain('private other message')
        expect(wrapper.text()).not.toContain('private other answer')
      } finally { wrapper.unmount(); vi.useRealTimers() }
    },
  )

  it('stops external-run status polling at its finite retry budget and offers a manual read retry', async () => {
    vi.useFakeTimers()
    conversations = [
      { id: 'current-conversation', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' },
      { id: 'other-conversation', mode: 'chat', created_at: '2026-11-13T00:00:00Z', updated_at: '2026-11-13T00:00:00Z' },
    ]
    activeRun = { id: 'retry-other-run', conversation_id: 'other-conversation', state: 'running' }
    let reads = 0
    let recover = false
    const implementation = apiMock.getMockImplementation()!
    apiMock.mockImplementation((path: string, options?: RequestInit) => {
      if (path === '/expert/runs/retry-other-run') {
        reads++
        if (!recover) return Promise.reject(new ApiTransportError('offline'))
        activeRun = null
        return { ...savedRun('retry-other-run', { kind: 'chat', message: 'Other request', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), conversation_id: 'other-conversation', state: 'cancelled', answer: null }
      }
      return implementation(path, options)
    })
    const { wrapper } = await mounted('?conversation=current-conversation')
    try {
      await vi.advanceTimersByTimeAsync(60_000); await flushPromises()
      expect(reads).toBe(9)
      expect(wrapper.get('.expert-active-run-notice button').text()).toBe('Try again')
      expect(writes()).toHaveLength(0)
      recover = true
      await wrapper.get('.expert-active-run-notice button').trigger('click')
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(reads).toBe(10)
      expect(wrapper.find('.expert-active-run-notice').exists()).toBe(false)
      expect(writes()).toHaveLength(0)
    } finally { wrapper.unmount(); vi.useRealTimers() }
  })

  it.each([404, 403])('handles an external-run status rejection (%s) without submitting the draft', async status => {
    vi.useFakeTimers()
    conversations = [{ id: 'current-conversation', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    activeRun = { id: 'unavailable-other-run', conversation_id: 'other-conversation', state: 'running' }
    let reads = 0
    const implementation = apiMock.getMockImplementation()!
    apiMock.mockImplementation((path: string, options?: RequestInit) => {
      if (path === '/expert/runs/unavailable-other-run') {
        reads++
        if (status === 404) activeRun = null
        return Promise.reject(new ApiError('Unavailable status', status))
      }
      return implementation(path, options)
    })
    const { wrapper } = await mounted('?conversation=current-conversation')
    try {
      await wrapper.get('textarea').setValue('Draft remains here')
      await vi.advanceTimersByTimeAsync(60_000); await flushPromises()
      expect(reads).toBe(1)
      expect(wrapper.get('textarea').element).toHaveProperty('value', 'Draft remains here')
      expect(wrapper.find('.expert-active-run-notice').exists()).toBe(status === 403)
      expect(wrapper.get('.composer-send').attributes('disabled') !== undefined).toBe(status === 403)
      expect(writes()).toHaveLength(0)
    } finally { wrapper.unmount(); vi.useRealTimers() }
  })

  it('opens with two choices and never offers date or provider selection', async () => {
    const { wrapper } = await mounted()
    expect(wrapper.text()).toContain('Start analysis'); expect(wrapper.text()).toContain('Start chat')
    expect(wrapper.find('input[type="date"]').exists()).toBe(false)
    expect(wrapper.find('select').exists()).toBe(false)
    expect(writes()).toHaveLength(0)
    expect(apiMock.mock.calls.some(([path]) => path.includes('nutrition-days'))).toBe(false)
  })
  it('renders bold assistant emphasis safely across every prose field', async () => {
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    turns = [{
      ...savedRun('formatted-run', { kind: 'chat', message: 'A formatting check', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }),
      answer: {
        text: '**Energy and protein**\n\nSafe <img src=x onerror=alert(1)>; \\*\\*literal\\*\\*; unmatched **marker',
        findings: [{ kind: 'observation', text: '**Observation** stays readable', evidence_ids: [] }],
        limitations: ['**Limitations** stay readable'],
        follow_up: ['**Clarification** stays ordinary prose'],
      },
    }]
    const { wrapper } = await mounted('?conversation=conversation-1')
    expect(wrapper.get('.answer-text strong').text()).toBe('Energy and protein')
    expect(wrapper.get('.answer-text').text()).toContain('**literal**')
    expect(wrapper.get('.answer-text').text()).toContain('unmatched **marker')
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.get('.expert-finding strong').text()).toBe('Observation')
    expect(wrapper.get('.expert-finding').text()).toContain('Observation stays readable')
    expect(wrapper.findAll('.expert-finding')[1]!.text()).toContain('Limitations stay readable')
    expect(wrapper.get('.legacy-follow-up strong').text()).toBe('Clarification')
    expect(wrapper.find('details').exists()).toBe(false)
    expect(wrapper.find('.answer-limitations').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('Supporting data')
    expect(writes()).toHaveLength(0)
  })
  it('shows narrative text once while retaining separate qualifications and reply choices', async () => {
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    turns = [{
      ...savedRun('narrative-run', { kind: 'chat', message: 'A question', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }),
      answer: {
        presentation: 'narrative',
        text: '**Protein** was recorded on three days. <script>unsafe</script>',
        findings: [{ kind: 'observation', text: 'Three days contain protein entries.', evidence_ids: ['nutrition:day:2026-11-14'] }],
        limitations: ['Coverage is incomplete.'],
        follow_up: ['Which period matters to you?'],
        suggested_messages: ['Please compare the weeks.'],
      },
    }]
    const { wrapper } = await mounted('?conversation=conversation-1')
    expect(wrapper.get('.answer-text strong').text()).toBe('Protein')
    expect(wrapper.text()).not.toContain('Three days contain protein entries.')
    expect(wrapper.get('.expert-finding').text()).toBe('Coverage is incomplete.')
    expect(wrapper.get('.legacy-follow-up').text()).toBe('Which period matters to you?')
    expect(wrapper.get('.follow-ups button').text()).toBe('Please compare the weeks.')
    expect(wrapper.find('script').exists()).toBe(false)
  })
  it('renders safe readable Markdown tables and keeps malformed tables as text', async () => {
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    turns = [{
      ...savedRun('formatted-table', { kind: 'chat', message: 'A table check', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }),
      answer: {
        text: '| Nutrient | Amount |\n| --- | ---: |\n| **Protein** | 85 g |\n| Fiber \\| notes | 20 g |\n\n3. First recorded day\n7. Another recorded day\n\n<script>alert(1)</script> [unsafe](javascript:alert(1))\n\n| malformed | row |\n| not a separator |',
        findings: [{ kind: 'observation', text: 'A supported pattern.', evidence_ids: ['nutrition:day:2026-11-14'] }],
      },
    }]
    const { wrapper } = await mounted('?conversation=conversation-1')
    const table = wrapper.get('.assistant-table')
    expect(table.findAll('th').map(cell => cell.text())).toEqual(['Nutrient', 'Amount'])
    expect(table.findAll('tbody td').map(cell => cell.text())).toEqual(['Protein', '85 g', 'Fiber | notes', '20 g'])
    expect(table.get('strong').text()).toBe('Protein')
    expect(wrapper.findAll('.answer-text ol li').map(item => item.attributes('value'))).toEqual(['3', '7'])
    expect(wrapper.find('.assistant-text script, .assistant-text a, .assistant-text img').exists()).toBe(false)
    expect(wrapper.get('.answer-text').text()).toContain('<script>alert(1)</script> [unsafe](javascript:alert(1))')
    expect(wrapper.get('.answer-text').text()).toContain('| malformed | row |')
    expect(wrapper.get('.expert-finding').text()).toContain('A supported pattern.')
    expect(wrapper.find('h3').exists()).toBe(false)
    expect(wrapper.find('details').exists()).toBe(false)
    expect(wrapper.get('.assistant-table-scroll').attributes('aria-label')).toBe('Answer table')
    expect(writes()).toHaveLength(0)
  })
  it('formats assistant attachment references with known filenames or a generic label only', async () => {
    const earlierId = '11111111-1111-4111-8111-111111111111'
    const currentId = '22222222-2222-4222-8222-222222222222'
    const unknownId = '33333333-3333-4333-8333-333333333333'
    const unsafeName = '<img src=x onerror=alert(1)>.pdf'
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    turns = [
      {
        ...savedRun('earlier-run', { kind: 'chat', message: `User mentioned attachment:${earlierId}`, connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }),
        id: 'earlier-run',
        attachments: [{ id: earlierId, file_name: unsafeName, media_type: 'application/pdf', byte_size: 20, created_at: '2026-11-13T00:00:00Z' }],
        answer: { text: `Earlier attachment:${earlierId}; unknown attachment:${unknownId}`, findings: [{ kind: 'observation', text: `Current attachment:${currentId}`, evidence_ids: [`attachment:${currentId}`] }] },
      },
      {
        ...savedRun('current-run', { kind: 'chat', message: 'Current user message', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }),
        id: 'current-run',
        attachments: [{ id: currentId, file_name: 'current-report.pdf', media_type: 'application/pdf', byte_size: 20, created_at: '2026-11-14T00:00:00Z' }],
        answer: { text: `Current attachment:${currentId}`, suggested_messages: [`Continue with attachment:${currentId}`] },
      },
    ]
    const { wrapper } = await mounted('?conversation=conversation-1')
    expect(wrapper.findAll('.answer-text')[0]!.text()).toBe(`Earlier ${unsafeName}; unknown Uploaded attachment`)
    expect(wrapper.findAll('.expert-finding')[0]!.text()).toBe('Current current-report.pdf')
    expect(wrapper.findAll('.answer-text')[1]!.text()).toBe('Current current-report.pdf')
    expect(wrapper.find('.user-message p').text()).toBe(`User mentioned attachment:${earlierId}`)
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.get('.expert-finding').text()).toContain('Current current-report.pdf')
    await wrapper.get('.follow-ups button').trigger('click')
    expect(wrapper.get('textarea').element).toHaveProperty('value', 'Continue with current-report.pdf')
  })
  it('shows only allowlisted friendly failure reasons and never provider error codes', async () => {
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    turns = [
      { ...savedRun('known-failure', { kind: 'chat', message: 'Synthetic known failure', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), state: 'failed', error_code: 'invalid_request', answer: null },
      { ...savedRun('unknown-failure', { kind: 'chat', message: 'Synthetic unknown failure', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), state: 'failed', error_code: 'provider-secret-synthetic', answer: null },
      { ...savedRun('missing-failure-code', { kind: 'chat', message: 'Synthetic missing code', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), state: 'failed', error_code: null, answer: null },
      { ...savedRun('tool-limit-failure', { kind: 'chat', message: 'Synthetic bounded failure', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), state: 'failed', error_code: 'tool_limit', answer: null },
      { ...savedRun('tool-size-failure', { kind: 'chat', message: 'Synthetic bounded failure', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), state: 'failed', error_code: 'tool_output_too_large', answer: null },
      { ...savedRun('unexpected-failure', { kind: 'chat', message: 'Synthetic bounded failure', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), state: 'failed', error_code: 'context_or_response_invalid', answer: null },
      { ...savedRun('authorization-failure', { kind: 'chat', message: 'Synthetic bounded failure', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), state: 'failed', error_code: 'authorization_changed', answer: null },
    ]
    const { wrapper } = await mounted('?conversation=conversation-1')
    expect(wrapper.text()).toContain('The request could not be processed.')
    expect(wrapper.text()).toContain('The request could not be completed. There is no automatic retry.')
    expect(wrapper.text()).toContain('The request needed more data lookups than one response can perform.')
    expect(wrapper.text()).toContain('The retrieved data is too large for one response.')
    expect(wrapper.text()).toContain('The response could not be safely validated.')
    expect(wrapper.text()).toContain('The provider connection or data permission changed.')
    expect(wrapper.text()).toContain('The response could not be safely validated.')
    expect(wrapper.text()).not.toContain('provider-secret-synthetic')
    expect(wrapper.findAll('.run-failure-reason')).toHaveLength(7)
  })
  it('does not auto-send a started analysis after navigation moves to another conversation', async () => {
    conversations = [{ id: 'other-analysis', mode: 'analysis', created_at: '2026-11-13T00:00:00Z', updated_at: '2026-11-13T00:00:00Z' }]
    const { wrapper, router } = await mounted()
    releaseConversationList = () => undefined
    await wrapper.get('.entry-card:first-child').trigger('click')
    await vi.waitFor(() => expect(conversationListRequestCount).toBe(2))
    await router.push({ query: { conversation: 'other-analysis' } })
    await flushPromises()
    const release = releaseConversationList
    releaseConversationList = null
    release?.()
    await flushPromises()
    expect(router.currentRoute.value.query.conversation).toBe('other-analysis')
    expect(apiMock.mock.calls.some(([path]) => /\/turns\/[^?]+$/.test(path))).toBe(false)
    expect(delivered).toHaveLength(0)
  })
  it('opens chat without a generation, asks first-use permission on send and escapes model text', async () => {
    state = { ...state, routing_configuration_version: 7 }
    const { wrapper } = await mounted()
    await wrapper.get('.entry-card:nth-child(2)').trigger('click')
    await flushPromises()
    expect(delivered).toHaveLength(0)
    await wrapper.get('textarea').setValue('How is my protein intake?')
    await wrapper.get('form').trigger('submit'); await flushPromises()
    expect(wrapper.get('[role="dialog"]').text()).toContain('entire available history')
    expect(delivered).toHaveLength(0)
    await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
    expect(delivered).toHaveLength(1)
    expect(delivered[0]).toMatchObject({ kind: 'chat', connection_version: 3, preferences_version: 1, routing_configuration_version: 7 })
    const permissions = writes().filter(([path]) => path.includes('/consents/')).map(([, options]) => JSON.parse(String(options.body)) as AIConsentPut)
    expect(permissions).toHaveLength(2)
    expect(permissions.every(item => item.history.mode === 'all_available' && item.history.start === null && item.data_domains.length === 6)).toBe(true)
    expect(wrapper.text()).toContain('Synthetic response <script>unsafe</script>')
    expect(wrapper.find('script').exists()).toBe(false)
  })
  it('shows the actual provider for a successful fallback without changing the configured provider', async () => {
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-18T00:00:00Z', updated_at: '2026-11-18T00:00:00Z' }]
    turns = [{
      ...savedRun('fallback-run', { kind: 'chat', message: 'Synthetic question', connection_id: connection.id, connection_version: connection.configuration_version, preferences_version: 1, consent_id: 'grant-a' }),
      provider_attempts: [
        { position: 0, connection_id: connection.id, provider_kind: 'local', model_id: 'synthetic-model', state: 'failed', error_code: 'rate_limited', dispatched_at: '2026-11-18T00:00:00Z', finished_at: '2026-11-18T00:00:01Z', winner: false },
        { position: 1, connection_id: 'provider-b', provider_kind: 'anthropic', model_id: 'synthetic-backup-model', state: 'succeeded', error_code: null, dispatched_at: '2026-11-18T00:00:02Z', finished_at: '2026-11-18T00:00:03Z', winner: true },
      ],
    }]
    const { wrapper } = await mounted('?conversation=conversation-1')
    expect(wrapper.get('.fallback-provenance').text()).toBe('Answer from Anthropic (Claude) (fallback)')
    expect(wrapper.get('.assistant-message .message-author').text()).toContain('synthetic-backup-model')
    expect(wrapper.get('.conversation-header').text()).toContain('synthetic-model')
    expect(wrapper.get('.conversation-header').text()).not.toContain('synthetic-backup-model')
    expect(state.connection?.id).toBe(connection.id)
    expect(writes()).toHaveLength(0)
  })
  it('sends once with Enter while preserving shifted and composed newlines', async () => {
    const { wrapper } = await mounted()
    await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    const textarea = wrapper.get('textarea').element
    const keydown = (init: KeyboardEventInit & { keyCode?: number }) => {
      const event = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true, ...init })
      if (init.keyCode !== undefined) Object.defineProperty(event, 'keyCode', { value: init.keyCode })
      textarea.dispatchEvent(event)
      return event
    }

    await wrapper.get('textarea').setValue('A question')
    expect(keydown({ shiftKey: true }).defaultPrevented).toBe(false)
    expect(keydown({ isComposing: true }).defaultPrevented).toBe(false)
    expect(keydown({ keyCode: 229 }).defaultPrevented).toBe(false)
    expect(delivered).toHaveLength(0)
    await wrapper.get('textarea').setValue('First line\nSecond line')

    expect(keydown({ repeat: true }).defaultPrevented).toBe(true)
    expect(keydown({}).defaultPrevented).toBe(true)
    expect(keydown({}).defaultPrevented).toBe(true)
    await flushPromises()
    expect(delivered).toHaveLength(0)
    expect(wrapper.get('[role="dialog"]').text()).toContain('entire available history')

    await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
    expect(delivered).toHaveLength(1)
    expect(delivered[0]!.message).toBe('First line\nSecond line')
    expect(writes().filter(([path]) => /\/turns\//.test(String(path)))).toHaveLength(1)
  })
  it('keeps the transcript keyboard reachable and resizes drafts from text, followups and viewport changes', async () => {
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    turns = [{ ...savedRun('run-1', { kind: 'chat', message: 'Synthetic question', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), answer: { text: 'Synthetic answer', findings: [], suggested_messages: ['Ask a follow-up'] } }]
    const { wrapper } = await mounted('?conversation=conversation-1')
    const log = wrapper.get('[role="log"]')
    expect(log.attributes('tabindex')).toBe('0')
    expect(log.attributes('aria-label')).toBeTruthy()

    const textarea = wrapper.get('textarea')
    let measuredHeight = 56
    Object.defineProperty(textarea.element, 'scrollHeight', { configurable: true, get: () => measuredHeight })
    await textarea.setValue('A question that wraps')
    expect((textarea.element as HTMLTextAreaElement).style.height).toBe('56px')

    measuredHeight = 88
    await button(wrapper, 'Ask a follow-up').trigger('click')
    await flushPromises()
    expect((textarea.element as HTMLTextAreaElement).value).toBe('Ask a follow-up')
    expect((textarea.element as HTMLTextAreaElement).style.height).toBe('88px')

    measuredHeight = 180
    window.dispatchEvent(new Event('resize'))
    await flushPromises()
    expect((textarea.element as HTMLTextAreaElement).style.height).toBe('128px')
    expect((textarea.element as HTMLTextAreaElement).style.overflowY).toBe('auto')

    measuredHeight = 40
    await textarea.setValue('')
    expect((textarea.element as HTMLTextAreaElement).style.height).toBe('40px')
    expect((textarea.element as HTMLTextAreaElement).style.overflowY).toBe('hidden')
  })
  it('renders legacy clarification as text and lets the user edit a suggested reply before manually sending', async () => {
    const clarification = 'Do you mean the data history or previous chat messages?'
    const reply = 'I mean the previous chat messages.'
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    grants.nutrition_chat = { id: 'grant-1', include_attachments: true, connection_id: connection.id }
    turns = [{ ...savedRun('existing-run', { kind: 'chat', message: 'Which history is available?', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), answer: { text: 'We can discuss either history.', follow_up: [clarification], suggested_messages: [reply] } }]
    const { wrapper } = await mounted('?conversation=conversation-1')
    const textarea = wrapper.get('textarea')
    const focus = vi.spyOn(textarea.element, 'focus')
    expect(wrapper.get('.legacy-follow-up').text()).toBe(clarification)
    expect(wrapper.findAll('button').some(item => item.text() === clarification)).toBe(false)
    await button(wrapper, reply).trigger('click'); await flushPromises()
    expect(textarea.element).toHaveProperty('value', reply)
    expect(focus).toHaveBeenCalled()
    expect(writes()).toHaveLength(0)
    const edited = 'I mean the chat messages from yesterday.'
    await textarea.setValue(edited)
    expect(writes()).toHaveLength(0)
    await wrapper.get('form.chat-composer').trigger('submit'); await flushPromises()
    expect(delivered).toHaveLength(1)
    expect(delivered[0]!.message).toBe(edited)
    expect(writes().filter(([path]) => /\/turns\//.test(String(path)))).toHaveLength(1)
  })
  it('updates the open conversation title when a queued first answer completes', async () => {
    vi.useFakeTimers()
    const implementation = apiMock.getMockImplementation()!
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (/\/turns\//.test(path) && options?.method === 'PUT') {
        const result = await implementation(path, options) as RunView
        const queued: RunView = { ...result, state: 'queued', answer: null }
        turns = [queued]
        conversations = [{ ...conversations[0]!, title: 'Opening question' }]
        return queued
      }
      if (path.startsWith('/expert/runs/')) {
        const completed: RunView = {
          ...turns[0]!, state: 'succeeded',
          answer: { text: 'Synthetic completed answer', conversation_title: 'Protein intake over time' },
        }
        turns = [completed]
        conversations = [{ ...conversations[0]!, title: 'Protein intake over time' }]
        return completed
      }
      return implementation(path, options)
    })
    const { wrapper } = await mounted()
    try {
      await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
      await wrapper.get('textarea').setValue('I have a question about my protein intake')
      await wrapper.get('form').trigger('submit'); await flushPromises()
      await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
      expect(wrapper.get('#expert-conversation-title').text()).toBe('Opening question')
      expect(wrapper.get('.typing-indicator[role="status"] .sr-only').text()).toBe('Preparing your data …')
      expect(wrapper.get('.typing-dots').attributes('aria-hidden')).toBe('true')
      const followup = 'A follow-up while the answer is running'
      await wrapper.get('textarea').setValue(followup)
      expect(wrapper.get('textarea').element).toHaveProperty('disabled', false)
      await wrapper.get('textarea').trigger('keydown', { key: 'Enter' })
      await wrapper.get('form').trigger('submit'); await flushPromises()
      expect(delivered).toHaveLength(1)
      expect(writes().filter(([path]) => /\/turns\//.test(String(path)))).toHaveLength(1)
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(wrapper.get('#expert-conversation-title').text()).toBe('Protein intake over time')
      expect(wrapper.get('.answer-text').text()).toBe('Synthetic completed answer')
      expect(wrapper.find('.typing-indicator').exists()).toBe(false)
      expect(wrapper.get('textarea').element).toHaveProperty('value', followup)
      expect(wrapper.get('.composer-send').attributes('disabled')).toBeUndefined()
      expect(delivered).toHaveLength(1)
      await wrapper.get('form').trigger('submit'); await flushPromises()
      expect(delivered).toHaveLength(2)
      expect(delivered[1]!.message).toBe(followup)
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })
  it('recovers from transient busy status reads without resending the run', async () => {
    vi.useFakeTimers()
    const implementation = apiMock.getMockImplementation()!
    let statusReads = 0
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (/\/turns\//.test(path) && options?.method === 'PUT') {
        const result = await implementation(path, options) as RunView
        const queued: RunView = { ...result, state: 'queued', answer: null }
        turns = [queued]
        return queued
      }
      if (path.startsWith('/expert/runs/')) {
        statusReads++
        if (statusReads <= 2) throw new ApiError('busy', 409, undefined, undefined, 'urn:calograph:problem:user-operation-busy')
        const completed: RunView = { ...turns[0]!, state: 'succeeded', answer: { text: 'Recovered answer' } }
        turns = [completed]
        return completed
      }
      return implementation(path, options)
    })
    const { wrapper } = await mounted()
    try {
      await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
      await wrapper.get('textarea').setValue('Ask a question')
      await wrapper.get('form').trigger('submit'); await flushPromises()
      await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(statusReads).toBe(1)
      expect(wrapper.text()).not.toContain('The status could not be loaded')
      await vi.advanceTimersByTimeAsync(500); await flushPromises()
      expect(statusReads).toBe(2)
      await vi.advanceTimersByTimeAsync(1_000); await flushPromises()
      expect(statusReads).toBe(3)
      expect(wrapper.text()).toContain('Recovered answer')
      expect(wrapper.text()).not.toContain('The status could not be loaded')
      expect(delivered).toHaveLength(1)
      expect(writes().filter(([path, options]) => options?.method === 'PUT' && String(path).includes('/turns/'))).toHaveLength(1)
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })
  it('recovers from a transient transport error on the same read-only run status request', async () => {
    vi.useFakeTimers()
    const implementation = apiMock.getMockImplementation()!
    let statusReads = 0
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (/\/turns\//.test(path) && options?.method === 'PUT') {
        const result = await implementation(path, options) as RunView
        const queued: RunView = { ...result, state: 'queued', answer: null }
        turns = [queued]
        return queued
      }
      if (path.startsWith('/expert/runs/')) {
        statusReads++
        if (statusReads === 1) throw new ApiTransportError('offline')
        const completed: RunView = { ...turns[0]!, state: 'succeeded', answer: { text: 'Transport recovered' } }
        turns = [completed]
        return completed
      }
      return implementation(path, options)
    })
    const { wrapper } = await mounted()
    try {
      await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
      await wrapper.get('textarea').setValue('Ask a question')
      await wrapper.get('form').trigger('submit'); await flushPromises()
      await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(statusReads).toBe(1)
      await vi.advanceTimersByTimeAsync(500); await flushPromises()
      expect(statusReads).toBe(2)
      expect(wrapper.text()).toContain('Transport recovered')
      expect(delivered).toHaveLength(1)
      expect(writes().filter(([path, options]) => options?.method === 'PUT' && String(path).includes('/turns/'))).toHaveLength(1)
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })
  it('stops after the bounded retry budget and does not retry permanent authorization errors', async () => {
    const implementation = apiMock.getMockImplementation()!
    for (const permanent of [false, true]) {
      vi.useFakeTimers()
      apiMock.mockClear()
      grants = {}; turns = []; conversations = []; delivered = []
      let statusReads = 0
      apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
        if (/\/turns\//.test(path) && options?.method === 'PUT') {
          const result = await implementation(path, options) as RunView
          const queued: RunView = { ...result, state: 'queued', answer: null }
          turns = [queued]
          return queued
        }
        if (/^\/expert\/runs\/[^/]+$/.test(path)) {
          statusReads++
          if (permanent) throw new ApiError('forbidden', 403)
          throw new ApiTransportError('offline')
        }
        return implementation(path, options)
      })
      const { wrapper } = await mounted()
      try {
        await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
        await wrapper.get('textarea').setValue('Ask a question')
        await wrapper.get('form').trigger('submit'); await flushPromises()
        await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
        await vi.advanceTimersByTimeAsync(30_000); await flushPromises()
        expect(statusReads).toBe(permanent ? 1 : 9)
        expect(wrapper.text()).toContain('The status could not be loaded')
        expect(delivered).toHaveLength(1)
        expect(writes().filter(([path, options]) => options?.method === 'PUT' && String(path).includes('/turns/'))).toHaveLength(1)
      } finally {
        wrapper.unmount()
        vi.useRealTimers()
      }
    }
  })
  it('does not retry a busy status response after auth identity changes in flight', async () => {
    vi.useFakeTimers()
    const implementation = apiMock.getMockImplementation()!
    let statusReads = 0
    const pendingStatus: { reject?: (failure: unknown) => void } = {}
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (/\/turns\//.test(path) && options?.method === 'PUT') {
        const result = await implementation(path, options) as RunView
        const queued: RunView = { ...result, state: 'queued', answer: null }
        turns = [queued]
        return queued
      }
      if (/^\/expert\/runs\/[^/]+$/.test(path)) {
        statusReads++
        return new Promise((_resolve, reject) => { pendingStatus.reject = reject })
      }
      return implementation(path, options)
    })
    const { wrapper } = await mounted()
    try {
      await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
      await wrapper.get('textarea').setValue('Ask a question')
      await wrapper.get('form').trigger('submit'); await flushPromises()
      await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(statusReads).toBe(1)
      const auth = useAuthStore()
      setAuthenticatedIdentity('other-synthetic-owner')
      auth.user = { ...auth.user!, id: 'other-synthetic-owner' }
      await flushPromises()
      pendingStatus.reject?.(new ApiError('busy', 409, undefined, undefined, 'urn:calograph:problem:user-operation-busy'))
      await flushPromises()
      await vi.advanceTimersByTimeAsync(10_000); await flushPromises()
      expect(statusReads).toBe(1)
      expect(wrapper.text()).not.toContain('The status could not be loaded')
      expect(delivered).toHaveLength(1)
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })
  it('does not schedule another status read after a local cancellation wins in flight', async () => {
    vi.useFakeTimers()
    const implementation = apiMock.getMockImplementation()!
    let statusReads = 0
    const pendingStatus: { reject?: (failure: unknown) => void } = {}
    const pendingCancel: { resolve?: (result: RunView) => void } = {}
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (/\/turns\//.test(path) && options?.method === 'PUT') {
        const result = await implementation(path, options) as RunView
        const queued: RunView = { ...result, state: 'queued', answer: null }
        turns = [queued]
        return queued
      }
      if (path.endsWith('/cancel') && options?.method === 'PUT') {
        const cancelled: RunView = { ...turns[0]!, state: 'cancelled', answer: null }
        turns = [cancelled]
        return new Promise(resolve => { pendingCancel.resolve = resolve })
      }
      if (/^\/expert\/runs\/[^/]+$/.test(path)) {
        statusReads++
        return new Promise((_resolve, reject) => { pendingStatus.reject = reject })
      }
      return implementation(path, options)
    })
    const { wrapper } = await mounted()
    try {
      await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
      await wrapper.get('textarea').setValue('Ask a question')
      await wrapper.get('form').trigger('submit'); await flushPromises()
      await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(statusReads).toBe(1)
      await wrapper.get('textarea').setValue('Draft retained during cancellation')
      await wrapper.get('button[aria-label="Cancel response"]').trigger('click'); await flushPromises()
      expect(wrapper.get('textarea').element).toHaveProperty('disabled', true)
      expect(wrapper.get('textarea').element).toHaveProperty('value', 'Draft retained during cancellation')
      expect(delivered).toHaveLength(1)
      pendingCancel.resolve?.({ ...turns[0]!, state: 'cancelled', answer: null })
      await flushPromises()
      expect(wrapper.get('textarea').element).toHaveProperty('disabled', false)
      expect(wrapper.get('textarea').element).toHaveProperty('value', 'Draft retained during cancellation')
      pendingStatus.reject?.(new ApiError('busy', 409, undefined, undefined, 'urn:calograph:problem:user-operation-busy'))
      await flushPromises()
      await vi.advanceTimersByTimeAsync(10_000); await flushPromises()
      expect(statusReads).toBe(1)
      expect(wrapper.text()).not.toContain('The status could not be loaded')
      expect(writes().filter(([path, options]) => options?.method === 'PUT' && String(path).endsWith('/cancel'))).toHaveLength(1)
      expect(delivered).toHaveLength(1)
      expect(wrapper.get('textarea').element).toHaveProperty('value', 'Draft retained during cancellation')
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })
  it('does not retry or display a stale polling error after conversation navigation', async () => {
    vi.useFakeTimers()
    const implementation = apiMock.getMockImplementation()!
    let statusReads = 0
    const pendingStatus: { reject?: (failure: unknown) => void } = {}
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (/\/turns\//.test(path) && options?.method === 'PUT') {
        const result = await implementation(path, options) as RunView
        const queued: RunView = { ...result, state: 'queued', answer: null }
        turns = [queued]
        return queued
      }
      if (/^\/expert\/runs\/[^/]+$/.test(path)) {
        statusReads++
        return new Promise((_resolve, reject) => { pendingStatus.reject = reject })
      }
      return implementation(path, options)
    })
    const { wrapper, router } = await mounted()
    try {
      await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
      await wrapper.get('textarea').setValue('Ask a question')
      await wrapper.get('form').trigger('submit'); await flushPromises()
      await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(statusReads).toBe(1)
      turns = []
      await router.push('/nutrition-expert?conversation=other-conversation'); await flushPromises()
      pendingStatus.reject?.(new ApiError('busy', 409, undefined, undefined, 'urn:calograph:problem:user-operation-busy'))
      await flushPromises()
      await vi.advanceTimersByTimeAsync(10_000); await flushPromises()
      expect(statusReads).toBe(1)
      expect(wrapper.text()).not.toContain('The status could not be loaded')
      expect(wrapper.text()).not.toContain('Ask a question')
      expect(delivered).toHaveLength(1)
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })
  it('does not grant or generate when first-use permission is dismissed', async () => {
    const { wrapper } = await mounted()
    await wrapper.get('.entry-card:first-child').trigger('click'); await flushPromises()
    await button(wrapper, 'Cancel').trigger('click'); await flushPromises()
    expect(delivered).toHaveLength(0)
    expect(writes().filter(([path]) => path.includes('/consents/'))).toHaveLength(0)
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
  })
  it('reuses the immutable run request when both submission and status responses are lost', async () => {
    const { wrapper } = await mounted()
    await wrapper.get('.entry-card:first-child').trigger('click'); await flushPromises()
    const implementation = apiMock.getMockImplementation()!
    let failRead = true
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path.startsWith('/expert/runs/') && failRead) { failRead = false; throw new Error('Unavailable') }
      return implementation(path, options)
    })
    lostResponse = true
    await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
    expect(wrapper.text()).toContain('Delivery status is unknown')
    expect(wrapper.get('textarea').element).toHaveProperty('disabled', true)
    await button(wrapper, 'Check request again').trigger('click'); await flushPromises()
    const requests = writes().filter(([path]) => path.includes('/turns/'))
    expect(requests).toHaveLength(2)
    expect(requests[0]![0]).toBe(requests[1]![0])
    expect(requests[0]![1].body).toBe(requests[1]![1].body)
    expect(delivered).toHaveLength(1)
    expect(wrapper.text()).toContain('Synthetic response')
  })
  it('requires another explicit confirmation with fresh IDs after replaying a revoked grant', async () => {
    const { wrapper } = await mounted()
    await wrapper.get('.entry-card:first-child').trigger('click'); await flushPromises()
    const implementation = apiMock.getMockImplementation()!
    let revokedReplay = true
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path.startsWith('/settings/ai/consents/') && options?.method === 'PUT' && revokedReplay) {
        revokedReplay = false
        return { ...JSON.parse(String(options.body)), id: path.split('/').at(-1), state: 'revoked' }
      }
      return implementation(path, options)
    })
    await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
    expect(delivered).toHaveLength(0)
    expect(wrapper.get('[role="dialog"]').text()).toContain('Permission could not be completed')
    const first = writes().find(([path]) => path.includes('/consents/'))![0]
    await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
    const requests = writes().filter(([path]) => path.includes('/consents/'))
    expect(requests[1]![0]).not.toBe(first)
    expect(delivered).toHaveLength(1)
  })
  it('starts formal analysis with permission and sends followups as chat', async () => {
    const { wrapper } = await mounted()
    await wrapper.get('.entry-card:first-child').trigger('click'); await flushPromises()
    expect(delivered).toHaveLength(0)
    await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
    expect(delivered[0]!.kind).toBe('analysis')
    await wrapper.get('textarea').setValue('What about last week?'); await wrapper.get('form').trigger('submit'); await flushPromises()
    expect(delivered[1]!.kind).toBe('chat')
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
  })
  it('recovers a lost response by reading the same run without a second generation', async () => {
    const { wrapper } = await mounted()
    await wrapper.get('.entry-card:first-child').trigger('click'); await flushPromises()
    lostResponse = true
    await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
    expect(delivered).toHaveLength(1)
    expect(writes().filter(([path]) => path.includes('/turns/'))).toHaveLength(1)
    expect(apiMock.mock.calls.some(([path]) => path.startsWith('/expert/runs/'))).toBe(true)
    expect(wrapper.text()).toContain('Synthetic response')
  })
  it('reopens a conversation via the URL without scheduling a provider request', async () => {
    conversations = [{ id: 'conversation-1', mode: 'analysis', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    turns = [savedRun('run-1', { kind: 'analysis', message: 'Assess my history', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' })]
    const { wrapper, router } = await mounted('?conversation=conversation-1')
    expect(wrapper.text()).toContain('Assess my history'); expect(wrapper.text()).toContain('Grounded finding')
    expect(writes()).toHaveLength(0)
    await router.push({ query: {} }); await flushPromises()
    expect(wrapper.findAll('.entry-card')).toHaveLength(2)
  })
  it('deletes a conversation directly from the history without opening it', async () => {
    conversations = [{ id: 'conversation-1', mode: 'chat', title: 'Fiber intake', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    const { wrapper } = await mounted()
    expect(wrapper.get('.history-item').text()).toContain('Fiber intake')
    await wrapper.get('button[aria-label="Delete conversation “Fiber intake”"]').trigger('click')
    await button(wrapper, 'Delete conversation').trigger('click'); await flushPromises()
    expect(conversations).toHaveLength(0)
    expect(wrapper.find('textarea').exists()).toBe(false)
    expect(apiMock.mock.calls.some(([path]) => path.includes('/turns?'))).toBe(false)
  })
  it('stores an attachment locally, then requests explicit document permission before sending', async () => {
    const { wrapper, router } = await mounted()
    await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    const file = new File(['%PDF-1.4 synthetic'], 'synthetic-report.pdf', { type: 'application/pdf' })
    const input = wrapper.get('input[type="file"]')
    Object.defineProperty(input.element, 'files', { value: [file] })
    await input.trigger('change'); await flushPromises()
    expect(wrapper.get('.draft-attachments').text()).toContain('synthetic-report.pdf')
    expect(delivered).toHaveLength(0)
    await wrapper.get('form.chat-composer').trigger('submit'); await flushPromises()
    expect(wrapper.get('[role="dialog"]').text()).toContain('in full')
    await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
    expect(delivered[0]!.attachment_ids).toEqual([attachments[0]!.id])
    const grants = writes().filter(([path]) => path.includes('/consents/'))
    expect(grants.every(([, options]) => JSON.parse(String(options.body)).include_attachments === true)).toBe(true)

    await router.push({ query: {} }); await flushPromises()
    await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    await wrapper.get('textarea').setValue('A later text-only question')
    await wrapper.get('form.chat-composer').trigger('submit'); await flushPromises()
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    expect(delivered).toHaveLength(2)
    expect(writes().filter(([path]) => path.includes('/consents/'))).toHaveLength(2)
  })
  it.each([
    ['PDF', 'synthetic-drop.pdf', 'application/pdf'],
    ['image', 'synthetic-drop.png', 'image/png'],
  ])('uploads a dropped %s through the attachment flow and waits for explicit send', async (_kind, name, mediaType) => {
    const { wrapper } = await mounted()
    await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    const file = new File(['synthetic file content'], name, { type: mediaType })
    const textarea = wrapper.get('textarea').element
    const entered = dispatchTransfer(textarea, 'dragenter', { files: [file] })
    await flushPromises()
    expect(entered.defaultPrevented).toBe(true)
    expect(wrapper.get('.chat-composer').classes()).toContain('file-drag-active')
    expect(wrapper.get('.file-drop-hint').text()).toContain('Drop files here')
    dispatchTransfer(textarea, 'dragover', { files: [file] })
    const dropped = dispatchTransfer(textarea, 'drop', { files: [file] })
    await flushPromises()
    expect(dropped.defaultPrevented).toBe(true)
    expect(wrapper.get('.chat-composer').classes()).not.toContain('file-drag-active')
    expect(wrapper.get('.draft-attachments').text()).toContain(name)
    expect(writes().filter(([path]) => /\/attachments\//.test(path))).toHaveLength(1)
    expect(delivered).toHaveLength(0)
    expect(writes().filter(([path]) => path.includes('/consents/'))).toHaveLength(0)

    await wrapper.get('form.chat-composer').trigger('submit'); await flushPromises()
    expect(wrapper.get('[role="dialog"]').text()).toContain('in full')
    expect(delivered).toHaveLength(0)
    await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
    expect(delivered).toHaveLength(1)
    expect(delivered[0]!.attachment_ids).toEqual([attachments[0]!.id])
  })
  it('leaves ordinary text drags alone and rejects invalid or excess files without upload', async () => {
    const { wrapper } = await mounted()
    await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    const textarea = wrapper.get('textarea').element
    const textOver = dispatchTransfer(textarea, 'dragover', { types: ['text/plain'] })
    const textDrop = dispatchTransfer(textarea, 'drop', { types: ['text/plain'] })
    expect(textOver.defaultPrevented).toBe(false)
    expect(textDrop.defaultPrevented).toBe(false)
    expect(wrapper.get('.chat-composer').classes()).not.toContain('file-drag-active')

    const invalid = dispatchTransfer(textarea, 'drop', { files: [new File(['plain'], 'notes.txt', { type: 'text/plain' })] })
    await flushPromises()
    expect(invalid.defaultPrevented).toBe(true)
    expect(wrapper.text()).toContain('Choose a PDF, PNG, JPEG or WebP file up to 4 MB.')
    expect(writes().filter(([path]) => /\/attachments\//.test(path))).toHaveLength(0)

    const extra = Array.from({ length: 21 }, (_, index) => new File(['%PDF-1.4'], `extra-${index}.pdf`, { type: 'application/pdf' }))
    dispatchTransfer(textarea, 'drop', { files: extra })
    await flushPromises()
    expect(wrapper.text()).toContain('A conversation can contain at most 20 attachments.')
    expect(writes().filter(([path]) => /\/attachments\//.test(path))).toHaveLength(0)
  })
  it('accepts more than three files over multiple uploads in one conversation', async () => {
    const { wrapper } = await mounted()
    await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    const textarea = wrapper.get('textarea').element
    const first = Array.from({ length: 4 }, (_, index) => new File(['%PDF-1.4'], `first-${index}.pdf`, { type: 'application/pdf' }))
    dispatchTransfer(textarea, 'drop', { files: first })
    await flushPromises()
    expect(writes().filter(([path]) => /\/attachments\//.test(path))).toHaveLength(4)
    expect(wrapper.findAll('.draft-attachments li')).toHaveLength(4)
    const later = new File(['%PDF-1.4'], 'later.pdf', { type: 'application/pdf' })
    dispatchTransfer(textarea, 'drop', { files: [later] })
    await flushPromises()
    expect(writes().filter(([path]) => /\/attachments\//.test(path))).toHaveLength(5)
    expect(wrapper.findAll('.draft-attachments li')).toHaveLength(5)
  })
  it.each([
    ['queued', 'succeeded'], ['running', 'failed'], ['running', 'cancelled'],
  ] as const)('keeps new files separate from a %s run through %s and explicit send', async (initial, terminal) => {
    vi.useFakeTimers()
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    const originalFile: AttachmentView = { id: 'original-file', file_name: 'original.pdf', media_type: 'application/pdf', byte_size: 20, created_at: '2026-11-14T00:00:00Z' }
    const originalRun: RunView = { ...savedRun('active-run', { kind: 'chat', message: 'Active synthetic request', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), state: initial, answer: null, attachments: [originalFile] }
    turns = [originalRun]
    grants.nutrition_chat = { id: 'grant-1', include_attachments: false, connection_id: connection.id }
    const implementation = apiMock.getMockImplementation()!
    const status: { resolve?: (value: RunView) => void } = {}
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path === '/expert/runs/active-run') return new Promise<RunView>(resolve => { status.resolve = resolve })
      if (path === '/expert/runs/active-run/cancel' && options?.method === 'PUT') {
        const cancelled: RunView = { ...originalRun, state: 'cancelled' }
        turns = [cancelled]
        return cancelled
      }
      return implementation(path, options)
    })
    const { wrapper } = await mounted('?conversation=conversation-1')
    try {
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(status.resolve).toBeTypeOf('function')
      expect(wrapper.get('button[aria-label="Attach file"]').element).toHaveProperty('disabled', false)
      expect(wrapper.get('button[aria-label="Dictate message"]').element).toHaveProperty('disabled', true)
      await wrapper.get('textarea').setValue('Next synthetic question')
      const pdf = new File(['%PDF-1.4'], 'next.pdf', { type: 'application/pdf' })
      const input = wrapper.get('input[type="file"]')
      Object.defineProperty(input.element, 'files', { value: [pdf] })
      await input.trigger('change'); await flushPromises()
      const image = new File(['synthetic image'], 'next.png', { type: 'image/png' })
      const discarded = new File(['%PDF-1.4'], 'discard.pdf', { type: 'application/pdf' })
      const textarea = wrapper.get('textarea').element
      expect(dispatchTransfer(textarea, 'dragenter', { files: [image, discarded] }).defaultPrevented).toBe(true)
      expect(dispatchTransfer(textarea, 'drop', { files: [image, discarded] }).defaultPrevented).toBe(true)
      await flushPromises()
      expect(wrapper.findAll('.draft-attachments li')).toHaveLength(3)
      await wrapper.get('button[aria-label="Remove attachment discard.pdf"]').trigger('click'); await flushPromises()
      const [pdfId, imageId] = attachments.map(file => file.id)
      expect(attachments.map(file => file.file_name)).toEqual(['next.pdf', 'next.png'])
      await wrapper.get('textarea').trigger('keydown', { key: 'Enter' })
      await wrapper.get('form.chat-composer').trigger('submit'); await flushPromises()
      expect(delivered).toHaveLength(0)
      expect(writes().filter(([path]) => String(path).includes('/turns/'))).toHaveLength(0)
      expect(turns[0]!.attachments).toEqual([originalFile])
      expect(writes().filter(([path]) => String(path).includes('/consents/'))).toHaveLength(0)

      if (terminal === 'cancelled') {
        await wrapper.get('button[aria-label="Cancel response"]').trigger('click'); await flushPromises()
        status.resolve?.(originalRun)
      } else {
        const result: RunView = { ...originalRun, state: terminal, answer: terminal === 'succeeded' ? { text: 'Completed synthetic response' } : null }
        turns = [result]
        status.resolve?.(result)
      }
      await flushPromises()
      expect(wrapper.get('textarea').element).toHaveProperty('value', 'Next synthetic question')
      expect(wrapper.findAll('.draft-attachments li')).toHaveLength(2)
      expect(delivered).toHaveLength(0)
      expect(wrapper.get('.composer-send').element).toHaveProperty('disabled', false)
      await wrapper.get('form.chat-composer').trigger('submit'); await flushPromises()
      expect(wrapper.get('[role="dialog"]').text()).toContain('in full')
      expect(delivered).toHaveLength(0)
      await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
      expect(delivered).toHaveLength(1)
      expect(delivered[0]!.attachment_ids).toEqual([pdfId, imageId])
      expect(writes().filter(([path]) => String(path).includes('/turns/'))).toHaveLength(1)
      expect(turns[0]!.attachments).toEqual([originalFile])
    } finally { wrapper.unmount(); vi.useRealTimers() }
  })

  it('restores locally saved attachment drafts on reopening an active conversation without sending', async () => {
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    turns = [{ ...savedRun('active-run', { kind: 'chat', message: 'Active synthetic request', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), state: 'running', answer: null }]
    const { wrapper } = await mounted('?conversation=conversation-1')
    dispatchTransfer(wrapper.get('textarea').element, 'drop', { files: [new File(['%PDF-1.4'], 'saved-next.pdf', { type: 'application/pdf' })] })
    await flushPromises()
    expect(wrapper.get('.draft-attachments').text()).toContain('saved-next.pdf')
    wrapper.unmount()
    const reopened = await mounted('?conversation=conversation-1')
    expect(reopened.wrapper.get('.draft-attachments').text()).toContain('saved-next.pdf')
    expect(reopened.wrapper.get('button[aria-label="Attach file"]').element).toHaveProperty('disabled', false)
    expect(delivered).toHaveLength(0)
    expect(writes().filter(([path]) => String(path).includes('/turns/'))).toHaveLength(0)
  })
  it('keeps the poll retry available when a file is added after a status failure', async () => {
    vi.useFakeTimers()
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    const running: RunView = { ...savedRun('active-run', { kind: 'chat', message: 'Active synthetic request', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), state: 'running', answer: null }
    turns = [running]
    const implementation = apiMock.getMockImplementation()!
    let reads = 0
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path === '/expert/runs/active-run') {
        if (++reads === 1) throw new ApiError('forbidden', 403)
        return { ...running, state: 'succeeded', answer: { text: 'Recovered answer' } }
      }
      return implementation(path, options)
    })
    const { wrapper } = await mounted('?conversation=conversation-1')
    try {
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(wrapper.text()).toContain('The status could not be loaded')
      await wrapper.get('textarea').setValue('Keep this draft')
      dispatchTransfer(wrapper.get('textarea').element, 'drop', { files: [new File(['%PDF-1.4'], 'next.pdf', { type: 'application/pdf' })] })
      await flushPromises()
      expect(wrapper.get('.draft-attachments').text()).toContain('next.pdf')
      await button(wrapper, 'Try again').trigger('click')
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(reads).toBe(2)
      expect(wrapper.text()).toContain('Recovered answer')
      expect(wrapper.get('textarea').element).toHaveProperty('value', 'Keep this draft')
      expect(wrapper.get('.draft-attachments').text()).toContain('next.pdf')
      expect(delivered).toHaveLength(0)
    } finally { wrapper.unmount(); vi.useRealTimers() }
  })
  it.each([true, false])('keeps upload retry available after status retry when polling fails first: %s', async pollFirst => {
    vi.useFakeTimers()
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    const running: RunView = { ...savedRun('active-run', { kind: 'chat', message: 'Active synthetic request', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), state: 'running', answer: null }
    turns = [running]
    const implementation = apiMock.getMockImplementation()!
    let reads = 0
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path === '/expert/runs/active-run') {
        if (++reads === 1) throw new ApiError('forbidden', 403)
        return { ...running, state: 'succeeded', answer: { text: 'Recovered answer' } }
      }
      return implementation(path, options)
    })
    const { wrapper } = await mounted('?conversation=conversation-1')
    try {
      if (pollFirst) { await vi.advanceTimersByTimeAsync(700); await flushPromises() }
      nextUploadFailure = new Error('synthetic transport failure')
      dispatchTransfer(wrapper.get('textarea').element, 'drop', { files: [new File(['%PDF-1.4'], 'next.pdf', { type: 'application/pdf' })] })
      await flushPromises()
      if (!pollFirst) { await vi.advanceTimersByTimeAsync(700); await flushPromises() }
      expect(wrapper.text()).toContain('The status could not be loaded')
      expect(wrapper.text()).toContain('The attachment could not be transferred')
      await button(wrapper, 'Try again').trigger('click')
      await vi.advanceTimersByTimeAsync(700); await flushPromises()
      expect(wrapper.text()).toContain('Recovered answer')
      expect(button(wrapper, 'Retry attachment upload')).toBeDefined()
      await button(wrapper, 'Retry attachment upload').trigger('click'); await flushPromises()
      expect(wrapper.get('.draft-attachments').text()).toContain('next.pdf')
      const uploads = writes().filter(([path]) => /\/attachments\//.test(path))
      expect(uploads).toHaveLength(2)
      expect(uploads[0]![0]).toBe(uploads[1]![0])
      expect(delivered).toHaveLength(0)
    } finally { wrapper.unmount(); vi.useRealTimers() }
  })
  it('discards a late dropped-file upload after route navigation', async () => {
    const { wrapper, router } = await mounted()
    await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    const original = apiMock.getMockImplementation()!
    let releaseUpload: (() => void) | undefined
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      const result = await original(path, options)
      if (/\/attachments\//.test(path) && options?.method === 'PUT') await new Promise<void>(resolve => { releaseUpload = resolve })
      return result
    })
    const file = new File(['%PDF-1.4'], 'late.pdf', { type: 'application/pdf' })
    dispatchTransfer(wrapper.get('textarea').element, 'drop', { files: [file] })
    await vi.waitFor(() => expect(releaseUpload).toBeTypeOf('function'))
    await router.push({ query: {} }); await flushPromises()
    releaseUpload!()
    await flushPromises()
    expect(wrapper.find('.draft-attachments').exists()).toBe(false)
    expect(wrapper.findAll('.entry-card')).toHaveLength(2)
  })
  it('clears the drag target when route navigation leaves and reopens the composer', async () => {
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    const { wrapper, router } = await mounted('?conversation=conversation-1')
    dispatchTransfer(wrapper.get('textarea').element, 'dragenter', {
      files: [new File(['%PDF-1.4'], 'route-reset.pdf', { type: 'application/pdf' })],
    })
    await flushPromises()
    expect(wrapper.get('.chat-composer').classes()).toContain('file-drag-active')
    await router.push({ query: {} }); await flushPromises()
    await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    expect(wrapper.get('.chat-composer').classes()).not.toContain('file-drag-active')
    expect(wrapper.find('.file-drop-hint').exists()).toBe(false)
  })
  it('scans every bounded turn page before deciding whether document permission is required', async () => {
    pagedHistory = true
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    turns = [
      { ...savedRun('recent', { kind: 'chat', message: 'Recent question', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), id: 'recent', state: 'succeeded', answer: null },
      { ...savedRun('older', { kind: 'chat', message: 'Earlier question', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'grant-1' }), id: 'older', state: 'succeeded', answer: null, attachments: [{ id: 'old-file', file_name: 'earlier.pdf', media_type: 'application/pdf', byte_size: 20, created_at: '2026-11-13T00:00:00Z' }] },
    ]
    const { wrapper } = await mounted('?conversation=conversation-1')
    await wrapper.get('textarea').setValue('Discuss this history')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(apiMock.mock.calls.some(([path]) => path.includes('before_id=older-cursor'))).toBe(true)
    expect(wrapper.get('[role="dialog"]').text()).toContain('attachments you send')
    await button(wrapper, 'Allow and start').trigger('click')
    await flushPromises()
    expect(writes().filter(([path]) => path.includes('/consents/')).map(([, options]) => JSON.parse(String(options?.body)).include_attachments)).toEqual([true, true])
  })
  it.each([413, 422, 409])('keeps the chat usable after a definitive upload rejection (%s)', async status => {
    const { wrapper } = await mounted()
    await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    await wrapper.get('textarea').setValue('A question without the rejected file')
    nextUploadFailure = new ApiError('synthetic rejection', status, undefined, undefined, 'urn:calograph:problem:expert-attachment-limit')
    const input = wrapper.get('input[type="file"]')
    Object.defineProperty(input.element, 'files', { value: [new File(['%PDF-1.4 synthetic'], 'synthetic.pdf', { type: 'application/pdf' })] })
    await input.trigger('change'); await flushPromises()
    expect(wrapper.text()).toContain('attachment could not be transferred')
    expect(button(wrapper, 'Retry attachment upload')).toBeUndefined()
    expect(button(wrapper, 'Send').element).toHaveProperty('disabled', false)
  })
  it('retries an unknown upload with the same file and immutable UUID', async () => {
    const { wrapper } = await mounted()
    await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    nextUploadFailure = new Error('synthetic transport failure')
    const file = new File(['%PDF-1.4 synthetic'], 'synthetic.pdf', { type: 'application/pdf' })
    const input = wrapper.get('input[type="file"]')
    Object.defineProperty(input.element, 'files', { value: [file] })
    await input.trigger('change'); await flushPromises()
    await button(wrapper, 'Retry attachment upload').trigger('click'); await flushPromises()
    const requests = writes().filter(([path]) => /\/attachments\//.test(path))
    expect(requests).toHaveLength(2)
    expect(requests[0]![0]).toBe(requests[1]![0])
    expect(requests[0]![1].body).toBe(file); expect(requests[1]![1].body).toBe(file)
  })
  it.each(['failed', 'cancelled'] as const)('explicitly reuses a %s turn with its original file IDs without uploading again', async state => {
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    const file: AttachmentView = { id: 'existing-document', file_name: 'synthetic-report.pdf', media_type: 'application/pdf', byte_size: 30, created_at: '2026-11-14T00:00:00Z' }
    turns = [{ ...savedRun('failed-run', { kind: 'chat', message: 'Explain the synthetic report', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'old-grant' }), state, answer: null, attachments: [file] }]
    const { wrapper } = await mounted('?conversation=conversation-1')
    await button(wrapper, 'Reuse message').trigger('click'); await flushPromises()
    expect(delivered).toHaveLength(0)
    expect(wrapper.get('.draft-attachments').text()).toContain('synthetic-report.pdf')
    await wrapper.get('form.chat-composer').trigger('submit'); await flushPromises()
    await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
    expect(delivered[0]!.attachment_ids).toEqual([file.id])
    expect(writes().some(([path]) => /\/attachments\//.test(path))).toBe(false)
  })
  it.each(['setup', 'consent'] as const)('discards a deferred %s response after an account switch', async stage => {
    const { wrapper } = await mounted()
    await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    const original = apiMock.getMockImplementation()!
    let releaseResponse: (() => void) | undefined
    apiMock.mockClear()
    apiMock.mockImplementation(async (path: string, options?: RequestInit) => {
      const result = await original(path, options)
      if ((stage === 'setup' && path.startsWith('/expert/setup')) || (stage === 'consent' && path.startsWith('/settings/ai/consents/') && options?.method === 'PUT')) {
        await new Promise<void>(resolve => { releaseResponse = resolve })
      }
      return result
    })
    await wrapper.get('textarea').setValue('A synthetic private question')
    await wrapper.get('form.chat-composer').trigger('submit')
    await flushPromises()
    if (stage === 'consent') {
      await button(wrapper, 'Allow and start').trigger('click')
    }
    await vi.waitFor(() => expect(releaseResponse).toBeTypeOf('function'))
    const auth = useAuthStore()
    setAuthenticatedIdentity('other-synthetic-owner')
    auth.user = { ...auth.user!, id: 'other-synthetic-owner' }
    await flushPromises()
    releaseResponse!()
    await flushPromises()
    expect(delivered).toHaveLength(0)
    expect(writes()).toHaveLength(stage === 'consent' ? 1 : 0)
    expect(wrapper.text()).toContain('The session changed.')
    expect(wrapper.text()).not.toContain('A synthetic private question')
    expect(wrapper.find('.conversation-header').exists()).toBe(false)
  })
  it.each(['failed', 'cancelled'] as const)('can deselect a reopened %s attachment without deleting retained history', async runState => {
    conversations = [{ id: 'conversation-1', mode: 'chat', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    const file: AttachmentView = { id: 'retained-file', file_name: 'synthetic-report.pdf', media_type: 'application/pdf', byte_size: 30, created_at: '2026-11-14T00:00:00Z' }
    attachments = [file]
    turns = [{ ...savedRun('old-run', { kind: 'chat', message: 'Original synthetic question', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'old-grant' }), state: runState, answer: null, attachments: [file] }]
    const { wrapper } = await mounted('?conversation=conversation-1')
    await wrapper.get('.draft-attachments button').trigger('click'); await flushPromises()
    expect(wrapper.find('.draft-attachments').exists()).toBe(false)
    expect(apiMock.mock.calls.some(([, options]) => options?.method === 'DELETE')).toBe(false)
    await wrapper.get('textarea').setValue('Continue without the previous document')
    await wrapper.get('form.chat-composer').trigger('submit'); await flushPromises()
    await button(wrapper, 'Allow and start').trigger('click'); await flushPromises()
    expect(delivered).toHaveLength(1)
    expect(delivered[0]!.attachment_ids).toEqual([])
    expect(writes().filter(([path]) => path.includes('/consents/')).map(([, options]) => JSON.parse(String(options?.body)).include_attachments)).toEqual([false, false])
  })
  it('asks before dictation, fills the draft and never sends recognized speech automatically', async () => {
    const instances: Array<{ onresult: ((event: { results: { length: number; 0: { isFinal: boolean; 0: { transcript: string } } } }) => void) | null; onerror: ((event: { error: string }) => void) | null; onend: (() => void) | null; start: ReturnType<typeof vi.fn>; stop: ReturnType<typeof vi.fn>; abort: ReturnType<typeof vi.fn> }> = []
    const start = vi.fn(); const stop = vi.fn(); const abort = vi.fn()
    class FakeRecognition {
      lang = ''; continuous = false; interimResults = false
      onresult = null; onerror = null; onend = null
      start = start; stop = stop; abort = abort
      constructor() { instances.push(this) }
    }
    vi.stubGlobal('isSecureContext', true); vi.stubGlobal('SpeechRecognition', FakeRecognition)
    const { wrapper } = await mounted()
    await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    await wrapper.get('button[aria-label="Dictate message"]').trigger('click')
    expect(start).not.toHaveBeenCalled()
    expect(wrapper.get('[role="dialog"]').text()).toContain('external speech service')
    await button(wrapper, 'Allow microphone and dictate').trigger('click')
    expect(start).toHaveBeenCalledOnce()
    expect(window.localStorage.getItem('calograph.nutrition-expert.dictation-notice.v1.synthetic-owner')).toBe('acknowledged')
    instances[0]!.onresult!({ results: { length: 1, 0: { isFinal: true, 0: { transcript: 'How is my fiber intake?' } } } })
    await flushPromises()
    expect(wrapper.get('textarea').element).toHaveProperty('value', 'How is my fiber intake?')
    expect(delivered).toHaveLength(0)
    expect(wrapper.get('button.composer-stop').attributes('aria-label')).toBe('Stop recording')
    expect(wrapper.get('button.composer-stop').attributes('title')).toBe('Stop recording')
    expect(wrapper.get('button.composer-stop').text()).toBe('')
    await wrapper.get('button.composer-stop').trigger('click')
    expect(stop).toHaveBeenCalledOnce()
    expect(abort).not.toHaveBeenCalled()
    instances[0]!.onend!()
    await flushPromises()
    expect(delivered).toHaveLength(0)
  })

  it('remembers the disclosure after remount for the same account and keeps it separate by account', async () => {
    const starts: number[] = []
    class FakeRecognition { lang = ''; continuous = false; interimResults = false; onresult = null; onerror = null; onend = null; start = vi.fn(() => starts.push(1)); stop = vi.fn(); abort = vi.fn() }
    vi.stubGlobal('isSecureContext', true); vi.stubGlobal('SpeechRecognition', FakeRecognition)
    const first = await mounted()
    await first.wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    await first.wrapper.get('button[aria-label="Dictate message"]').trigger('click')
    expect(first.wrapper.find('[role="dialog"]').exists()).toBe(true)
    await button(first.wrapper, 'Allow microphone and dictate').trigger('click')
    expect(starts).toHaveLength(1)
    first.wrapper.unmount()

    const sameAccount = await mounted()
    await sameAccount.wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    await sameAccount.wrapper.get('button[aria-label="Dictate message"]').trigger('click')
    expect(sameAccount.wrapper.find('[role="dialog"]').exists()).toBe(false)
    expect(starts).toHaveLength(2)
    sameAccount.wrapper.unmount()

    const otherAccount = await mounted('', 'other-owner')
    await otherAccount.wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    await otherAccount.wrapper.get('button[aria-label="Dictate message"]').trigger('click')
    expect(otherAccount.wrapper.find('[role="dialog"]').exists()).toBe(true)
    expect(starts).toHaveLength(2)
  })

  it('does not remember a canceled disclosure or persist a stale confirmation', async () => {
    const start = vi.fn()
    class FakeRecognition { lang = ''; continuous = false; interimResults = false; onresult = null; onerror = null; onend = null; start = start; stop = vi.fn(); abort = vi.fn() }
    vi.stubGlobal('isSecureContext', true); vi.stubGlobal('SpeechRecognition', FakeRecognition)
    const canceled = await mounted()
    await canceled.wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    await canceled.wrapper.get('button[aria-label="Dictate message"]').trigger('click')
    await button(canceled.wrapper, 'Cancel').trigger('click')
    expect(window.localStorage.getItem('calograph.nutrition-expert.dictation-notice.v1.synthetic-owner')).toBeNull()
    await canceled.wrapper.get('button[aria-label="Dictate message"]').trigger('click')
    expect(canceled.wrapper.find('[role="dialog"]').exists()).toBe(true)
    canceled.wrapper.unmount()

    const stale = await mounted()
    await stale.wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    await stale.wrapper.get('button[aria-label="Dictate message"]').trigger('click')
    const auth = useAuthStore()
    setAuthenticatedIdentity('other-owner'); auth.user = { ...auth.user!, id: 'other-owner' }
    await button(stale.wrapper, 'Allow microphone and dictate').trigger('click')
    expect(window.localStorage.getItem('calograph.nutrition-expert.dictation-notice.v1.synthetic-owner')).toBeNull()
    expect(window.localStorage.getItem('calograph.nutrition-expert.dictation-notice.v1.other-owner')).toBeNull()
    expect(start).not.toHaveBeenCalled()
  })

  it('continues dictation when browser storage is unavailable', async () => {
    const start = vi.fn()
    class FakeRecognition { lang = ''; continuous = false; interimResults = false; onresult = null; onerror = null; onend = null; start = start; stop = vi.fn(); abort = vi.fn() }
    vi.stubGlobal('isSecureContext', true); vi.stubGlobal('SpeechRecognition', FakeRecognition)
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => { throw new Error('storage unavailable') })
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('storage unavailable') })
    const { wrapper } = await mounted()
    await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    await wrapper.get('button[aria-label="Dictate message"]').trigger('click')
    await button(wrapper, 'Allow microphone and dictate').trigger('click')
    expect(start).toHaveBeenCalledOnce()
    expect(wrapper.find('button.composer-stop').exists()).toBe(true)
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  })

  it('waits for the final recognized words after Send and submits exactly once', async () => {
    const instances: Array<{ onresult: ((event: { results: { length: number; 0: { isFinal: boolean; 0: { transcript: string } } } }) => void) | null; onend: (() => void) | null; start: ReturnType<typeof vi.fn>; stop: ReturnType<typeof vi.fn>; abort: ReturnType<typeof vi.fn> }> = []
    const start = vi.fn(); const stop = vi.fn(); const abort = vi.fn()
    class FakeRecognition {
      lang = ''; continuous = false; interimResults = false
      onresult = null; onerror = null; onend = null
      start = start; stop = stop; abort = abort
      constructor() { instances.push(this) }
    }
    vi.stubGlobal('isSecureContext', true); vi.stubGlobal('SpeechRecognition', FakeRecognition)
    const { wrapper } = await mounted()
    await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    await wrapper.get('button[aria-label="Dictate message"]').trigger('click')
    await button(wrapper, 'Allow microphone and dictate').trigger('click')
    expect(wrapper.get('.composer-send').attributes('disabled')).toBeUndefined()
    await wrapper.get('form.chat-composer').trigger('submit')
    expect(stop).toHaveBeenCalledOnce()
    expect(abort).not.toHaveBeenCalled()
    expect(delivered).toHaveLength(0)
    instances[0]!.onresult!({ results: { length: 1, 0: { isFinal: true, 0: { transcript: 'How is my fiber intake?' } } } })
    instances[0]!.onend!()
    await flushPromises()
    if (wrapper.find('[role="dialog"]').exists()) await button(wrapper, 'Allow and start').trigger('click')
    await flushPromises()
    expect(delivered).toHaveLength(1)
    expect(delivered[0]!.message).toBe('How is my fiber intake?')
    await wrapper.get('.composer-send').trigger('click')
    await wrapper.get('form.chat-composer').trigger('submit')
    await flushPromises()
    expect(delivered).toHaveLength(1)
  })

  it.each(['suggestion', 'reuse'] as const)('locks %s and attachment changes while finishing an explicitly sent dictation', async action => {
    conversations = [{ id: 'locked-conversation', mode: 'analysis', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }]
    const originalFile: AttachmentView = { id: 'original-file', file_name: 'original.pdf', media_type: 'application/pdf', byte_size: 20, created_at: '2026-11-14T00:00:00Z' }
    const olderFile: AttachmentView = { ...originalFile, id: 'older-file', file_name: 'older.pdf' }
    attachments = [originalFile]
    grants.nutrition_chat = { id: 'chat-grant', connection_id: connection.id, include_attachments: true }
    grants.nutrition_check_in = { id: 'analysis-grant', connection_id: connection.id, include_attachments: true }
    const original: RunPut = { kind: 'chat', message: 'Previous message', connection_id: connection.id, connection_version: 3, preferences_version: 1, consent_id: 'chat-grant' }
    turns = [
      { ...savedRun('suggestion-source', original), answer: { text: 'Previous answer', findings: [], limitations: [], follow_up: [], suggested_messages: ['Replace the draft'] } },
      { ...savedRun('reuse-source', { ...original, kind: 'analysis', message: 'Replace with old analysis' }), state: 'failed', answer: null, attachments: [olderFile] },
    ]
    const recognition: { onresult: ((event: { results: { length: number; 0: { isFinal: boolean; 0: { transcript: string } } } }) => void) | null; onend: (() => void) | null }[] = []
    class FakeRecognition {
      lang = ''; continuous = false; interimResults = false
      onresult = null; onerror = null; onend = null
      start = vi.fn(); stop = vi.fn(); abort = vi.fn()
      constructor() { recognition.push(this) }
    }
    vi.stubGlobal('isSecureContext', true); vi.stubGlobal('SpeechRecognition', FakeRecognition)
    const { wrapper } = await mounted('?conversation=locked-conversation')
    await wrapper.get('button[aria-label="Dictate message"]').trigger('click')
    await button(wrapper, 'Allow microphone and dictate').trigger('click')
    recognition[0]!.onresult!({ results: { length: 1, 0: { isFinal: true, 0: { transcript: 'Original dictated message' } } } })
    await wrapper.get('form.chat-composer').trigger('submit')
    const replacement = action === 'suggestion' ? wrapper.get('.follow-ups button') : button(wrapper, 'Reuse message')
    expect(replacement.attributes('disabled')).toBeDefined()
    expect(wrapper.get('.draft-attachments button').attributes('disabled')).toBeDefined()
    expect(wrapper.get('button[aria-label="Attach file"]').attributes('disabled')).toBeDefined()
    dispatchTransfer(wrapper.get('textarea').element, 'drop', { files: [new File(['%PDF-1.4'], 'blocked.pdf', { type: 'application/pdf' })] })
    // Exercise the handlers as well as native disabled-control behavior.
    replacement.element.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    wrapper.get('.draft-attachments button').element.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    recognition[0]!.onend!()
    await flushPromises()
    expect(delivered).toHaveLength(1)
    expect(delivered[0]).toMatchObject({ kind: 'chat', message: 'Original dictated message', attachment_ids: ['original-file'] })
    expect(apiMock.mock.calls.some(([, options]) => options?.method === 'DELETE')).toBe(false)
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
  })

  it.each(['navigation', 'account switch', 'unmount'] as const)('cancels a pending finish after %s', async scenario => {
    const instances: Array<{ onresult: ((event: { results: { length: number; 0: { isFinal: boolean; 0: { transcript: string } } } }) => void) | null; onend: (() => void) | null; start: ReturnType<typeof vi.fn>; stop: ReturnType<typeof vi.fn> }> = []
    const start = vi.fn(); const stop = vi.fn()
    class FakeRecognition {
      lang = ''; continuous = false; interimResults = false
      onresult = null; onerror = null; onend = null
      start = start; stop = stop; abort = vi.fn()
      constructor() { instances.push(this) }
    }
    vi.stubGlobal('isSecureContext', true); vi.stubGlobal('SpeechRecognition', FakeRecognition)
    const { wrapper, router } = await mounted()
    await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    await wrapper.get('button[aria-label="Dictate message"]').trigger('click')
    await button(wrapper, 'Allow microphone and dictate').trigger('click')
    instances[0]!.onresult!({ results: { length: 1, 0: { isFinal: true, 0: { transcript: 'old conversation words' } } } })
    const lateResult = instances[0]!.onresult
    await wrapper.get('form.chat-composer').trigger('submit')
    expect(stop).toHaveBeenCalledOnce()
    if (scenario === 'navigation') await router.push({ query: {} })
    else if (scenario === 'account switch') {
      useAuthStore().user = { ...useAuthStore().user!, id: 'different-owner' }
      setAuthenticatedIdentity('different-owner')
    } else wrapper.unmount()
    await flushPromises()
    lateResult?.({ results: { length: 1, 0: { isFinal: true, 0: { transcript: 'must be ignored' } } } })
    expect(delivered).toHaveLength(0)
    if (scenario !== 'navigation') { wrapper.unmount(); return }
    await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    await wrapper.get('textarea').setValue('new conversation message')
    await wrapper.get('form.chat-composer').trigger('submit'); await flushPromises()
    if (wrapper.find('[role="dialog"]').exists()) await button(wrapper, 'Allow and start').trigger('click')
    await flushPromises()
    expect(delivered).toHaveLength(1)
    expect(delivered[0]!.message).toBe('new conversation message')
  })

  it('keeps a timed-out dictation draft unsent and allows an explicit retry', async () => {
    vi.useFakeTimers()
    const instances: Array<{ onresult: ((event: { results: { length: number; 0: { isFinal: boolean; 0: { transcript: string } } } }) => void) | null; start: ReturnType<typeof vi.fn>; stop: ReturnType<typeof vi.fn> }> = []
    const start = vi.fn(); const stop = vi.fn()
    class FakeRecognition {
      lang = ''; continuous = false; interimResults = false
      onresult = null; onerror = null; onend = null
      start = start; stop = stop; abort = vi.fn()
      constructor() { instances.push(this) }
    }
    vi.stubGlobal('isSecureContext', true); vi.stubGlobal('SpeechRecognition', FakeRecognition)
    const { wrapper } = await mounted()
    await wrapper.get('.entry-card:nth-child(2)').trigger('click'); await flushPromises()
    await wrapper.get('button[aria-label="Dictate message"]').trigger('click')
    await button(wrapper, 'Allow microphone and dictate').trigger('click')
    instances[0]!.onresult!({ results: { length: 1, 0: { isFinal: true, 0: { transcript: 'review before retry' } } } })
    await wrapper.get('form.chat-composer').trigger('submit')
    await vi.advanceTimersByTimeAsync(3000); await flushPromises()
    expect(delivered).toHaveLength(0)
    expect(wrapper.get('textarea').element).toHaveProperty('value', 'review before retry')
    expect(wrapper.get('[role="alert"]').text()).toContain('did not stop in time')
    await wrapper.get('form.chat-composer').trigger('submit'); await flushPromises()
    if (wrapper.find('[role="dialog"]').exists()) await button(wrapper, 'Allow and start').trigger('click')
    await flushPromises()
    expect(delivered).toHaveLength(1)
    expect(delivered[0]!.message).toBe('review before retry')
    vi.useRealTimers()
  })
})
