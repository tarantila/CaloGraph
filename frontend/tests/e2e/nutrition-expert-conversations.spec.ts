import { expect, test as base, type Page, type Response } from '@playwright/test'

const sharedUsername = process.env.E2E_USERNAME ?? 'e2e-admin'
const username = process.env.E2E_NUTRITION_USERNAME ?? ''
if (!username) {
  throw new Error('E2E_NUTRITION_USERNAME must be provisioned by scripts/e2e.sh')
}
if (username === sharedUsername) {
  throw new Error('Nutrition Expert conversations require an isolated E2E user')
}
const password = process.env.E2E_PASSWORD ?? 'e2e-password-change-me'
const endpoint = 'http://ai-provider-demo:8081/v1'

const test = base.extend<{ ownedResources: void }>({
  ownedResources: [async ({ page }, use) => {
    const connectionIds = new Set<string>()
    const conversationIds = new Set<string>()
    const recordCreatedResource = (response: Response): void => {
      if (response.request().method() !== 'PUT' || response.status() !== 201) return
      const path = new URL(response.url()).pathname
      const conversation = path.match(/^\/api\/v1\/expert\/conversations\/([\da-f-]{36})$/i)
      const connection = path.match(/^\/api\/v1\/settings\/ai\/connections\/([\da-f-]{36})$/i)
      if (conversation) conversationIds.add(conversation[1]!)
      if (connection) connectionIds.add(connection[1]!)
    }
    page.on('response', recordCreatedResource)
    await use()
    page.off('response', recordCreatedResource)

    if (conversationIds.size === 0 && connectionIds.size === 0) return

    const csrfResponse = await page.request.get(new URL('/api/v1/auth/csrf', page.url()).toString())
    expect(csrfResponse.status()).toBe(200)
    const csrf = await csrfResponse.json() as { csrf_token: string }
    const headers = { 'X-CSRF-Token': csrf.csrf_token }
    for (const id of conversationIds) {
      const deleted = await page.request.delete(
        new URL(`/api/v1/expert/conversations/${id}`, page.url()).toString(),
        { headers },
      )
      expect(deleted.status()).toBe(204)
    }
    for (const id of connectionIds) {
      const deleted = await page.request.delete(
        new URL(`/api/v1/settings/ai/connections/${id}`, page.url()).toString(),
        { headers },
      )
      expect(deleted.status()).toBe(204)
    }
  }, { auto: true }],
})

async function login(page: Page): Promise<void> {
  await page.goto('/login')
  await page.getByRole('button', { name: /^(Sign in with password|Mit Passwort anmelden)$/ }).click()
  await page.locator('input[autocomplete="username"]').fill(username)
  await page.locator('input[autocomplete="current-password"]').fill(password)
  await page.getByRole('button', { name: /^(Sign in|Anmelden)$/ }).click()
  await expect(page).toHaveURL(url => ['/', '/einrichtung'].includes(url.pathname))
  if (new URL(page.url()).pathname === '/einrichtung') {
    await page.locator('input[name="calories-kcal"]').fill('2100')
    await page.locator('input[name="protein-g"]').fill('135')
    await page.locator('form.setup-form button[type="submit"]').click()
  }
  await page.goto('/konto/allgemeine-einstellungen')
  await page.locator('select[name="language"]').selectOption('de')
  await page.locator('form').filter({ has: page.locator('select[name="language"]') }).getByRole('button').click()
  await expect(page.locator('html')).toHaveAttribute('lang', 'de')
}

async function configureSyntheticProvider(page: Page, kind: 'local' | 'gateway', key = 'synthetic-e2e-provider-key'): Promise<string> {
  await page.locator('select[name="ai-provider"]').selectOption(kind)
  await page.locator('input[name="ai-endpoint"]').fill(endpoint)
  await page.locator('input[name="ai-key"]').fill(key)
  await page.locator('input[name="ai-test-consent"]').check()
  const response = page.waitForResponse(result => result.request().method() === 'PUT' && /\/settings\/ai\/connections\/[^/]+$/.test(new URL(result.url()).pathname))
  await page.getByRole('button', { name: 'Zugang speichern und Modelle laden', exact: true }).click()
  const saved = await response
  expect([200, 201]).toContain(saved.status())
  const connection = await saved.json() as { id: string }
  await expect(page.locator('select[name="ai-model"] option[value="synthetic-nutrition-model"]')).toHaveCount(1)
  const modelSaved = page.waitForResponse(result => result.request().method() === 'PUT' && result.url().includes(`/settings/ai/connections/${connection.id}`))
  const routingReloaded = page.waitForResponse(async result => {
    if (result.request().method() !== 'GET' || !result.url().endsWith('/settings/ai/routing') || result.status() !== 200) return false
    const routing = await result.json() as { entries: Array<{ connection_id: string; model_id: string | null; ready: boolean }> }
    return routing.entries.some(item => item.connection_id === connection.id && item.model_id === 'synthetic-nutrition-model' && item.ready)
  })
  await page.locator('select[name="ai-model"]').selectOption('synthetic-nutrition-model')
  expect((await modelSaved).status()).toBe(200)
  await routingReloaded
  await expect(page.locator('.routing-settings')).toHaveAttribute('aria-busy', 'false')
  return connection.id
}

async function enableRouting(page: Page, connectionId: string): Promise<void> {
  const control = page.locator(`input[role="switch"][data-connection-id="${connectionId}"]`)
  await expect(control).toBeVisible()
  await expect(control).toBeEnabled()
  if (await control.isChecked()) return
  const saved = page.waitForResponse(response => response.request().method() === 'PUT' && response.url().endsWith('/settings/ai/routing'))
  await control.check()
  expect((await saved).status()).toBe(200)
  await expect(control).toBeChecked()
}

async function grantProviderPermission(page: Page, connectionId: string): Promise<void> {
  const row = page.locator(`.consent-row[data-connection-id="${connectionId}"]`)
  await row.getByRole('button', { name: 'Freigabe erteilen', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('button', { name: 'Freigabe erteilen', exact: true }).click()
  await expect(dialog).toBeHidden()
  await expect(row).toContainText('Datenfreigabe ist aktiv')
}

async function sendSyntheticQuestion(page: Page, message: string): Promise<string> {
  await page.goto('/nutrition-expert')
  await page.getByRole('button', { name: /Chat starten/ }).click()
  await page.locator('textarea').fill(message)
  const turn = page.waitForResponse(response => response.request().method() === 'PUT' && /\/turns\/[\da-f-]{36}$/i.test(new URL(response.url()).pathname))
  await page.locator('textarea').press('Enter')
  const created = await turn
  expect([200, 201]).toContain(created.status())
  const run = await created.json() as { id: string }
  return run.id
}

type RunView = {
  state: string
  answer: unknown
  attachments?: Array<{ id: string; file_name: string }>
  provider_attempts: Array<{
    position: number
    provider_kind: string
    state: string
    error_code: string | null
    dispatched_at: string | null
    winner: boolean
  }>
}

async function readRun(page: Page, runId: string): Promise<RunView> {
  const response = await page.request.get(`/api/v1/expert/runs/${runId}`)
  expect(response.status()).toBe(200)
  return await response.json() as RunView
}

async function expectRunTerminal(page: Page, runId: string, state: 'failed' | 'succeeded'): Promise<RunView> {
  let run: RunView = { state: '', answer: null, provider_attempts: [] }
  await expect.poll(async () => {
    run = await readRun(page, runId)
    return run.state
  }, { timeout: 15_000 }).toBe(state)
  return run
}

test('scripted dictation stops for review or sends the final recognized words once', async ({ page }) => {
  // Scripted recognition exercises the UI without using audio or a speech service.
  await page.addInitScript(() => {
    Object.defineProperty(window, 'isSecureContext', { configurable: true, value: true })
    const control: { result(text: string): void; end(): void } = { result: () => {}, end: () => {} }
    class ScriptedRecognition {
      lang = ''; continuous = false; interimResults = false
      onresult: ((event: { resultIndex: number; results: Array<{ isFinal: boolean; 0: { transcript: string } }> }) => void) | null = null
      onend: (() => void) | null = null
      onerror: ((event: { error: string }) => void) | null = null
      constructor() {
        control.result = text => this.onresult?.({ resultIndex: 0, results: [{ isFinal: true, 0: { transcript: text } }] })
        control.end = () => this.onend?.()
      }
      start() {}
      stop() {}
      abort() {}
    }
    Object.assign(window, { SpeechRecognition: ScriptedRecognition, scriptedDictation: control })
  })
  const finish = async (text: string): Promise<void> => {
    await page.evaluate(value => {
      const control = (window as unknown as Window & { scriptedDictation: { result(text: string): void; end(): void } }).scriptedDictation
      control.result(value)
      control.end()
    }, text)
  }
  await login(page)
  await page.goto('/konto/ki-anbieter')
  const connectionId = await configureSyntheticProvider(page, 'local')
  await enableRouting(page, connectionId)
  await grantProviderPermission(page, connectionId)
  await page.goto('/nutrition-expert')
  await page.getByRole('button', { name: /Chat starten/ }).click()
  const turnMessages: string[] = []
  page.on('request', request => {
    if (request.method() === 'PUT' && /\/turns\/[\da-f-]{36}$/i.test(new URL(request.url()).pathname)) {
      turnMessages.push((request.postDataJSON() as { message: string }).message)
    }
  })
  await page.getByRole('button', { name: 'Nachricht diktieren', exact: true }).click()
  await page.getByRole('dialog').getByRole('button', { name: 'Mikrofon freigeben und diktieren', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Aufnahme stoppen', exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Aufnahme stoppen', exact: true }).click()
  await finish('Synthetischer Entwurf zum Prüfen')
  await expect(page.locator('textarea')).toHaveValue('Synthetischer Entwurf zum Prüfen')
  expect(turnMessages).toHaveLength(0)

  await page.reload()
  await page.getByRole('button', { name: 'Nachricht diktieren', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Aufnahme stoppen', exact: true })).toBeVisible()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await page.getByRole('button', { name: 'Aufnahme stoppen', exact: true }).click()
  await finish('Erneut diktierter synthetischer Entwurf')
  await expect(page.locator('textarea')).toHaveValue('Erneut diktierter synthetischer Entwurf')
  expect(turnMessages).toHaveLength(0)

  await page.locator('textarea').fill('')
  await page.getByRole('button', { name: 'Nachricht diktieren', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Senden', exact: true })).toBeEnabled()
  const createdTurn = page.waitForResponse(response => response.request().method() === 'PUT' && /\/turns\/[\da-f-]{36}$/i.test(new URL(response.url()).pathname))
  await page.getByRole('button', { name: 'Senden', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Aufnahme stoppen', exact: true })).toBeDisabled()
  await page.locator('form.chat-composer').dispatchEvent('submit')
  expect(turnMessages).toHaveLength(0)
  await finish('Synthetischer Diktiertest mit letzten Wörtern')
  const response = await createdTurn
  expect([200, 201]).toContain(response.status())
  const run = await response.json() as { id: string }
  await expectRunTerminal(page, run.id, 'succeeded')
  expect(turnMessages).toEqual(['Synthetischer Diktiertest mit letzten Wörtern'])
  await expect(page.locator('.answer-text')).toContainText('Synthetische Testantwort zur Ernährung.')
})

test('Nutrition Expert conversations preserve permission, history and durable run state', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1000 })
  await login(page)
  const actorResponse = await page.request.get('/api/v1/auth/me')
  expect(actorResponse.status()).toBe(200)
  expect((await actorResponse.json() as { is_admin: boolean }).is_admin).toBe(false)
  await page.goto('/konto/ki-anbieter')
  const connectionId = await configureSyntheticProvider(page, 'local')
  await expect(page.locator(`input[role="switch"][data-connection-id="${connectionId}"]`)).toBeChecked()

  const runRequests: { url: string; payload: Record<string, unknown> }[] = []
  let apiRequests = 0
  page.on('request', request => { if (new URL(request.url()).pathname.startsWith('/api/v1/')) apiRequests++ })
  page.on('request', request => {
    if (request.method() === 'PUT' && /\/turns\/[^/]+$/.test(new URL(request.url()).pathname)) runRequests.push({ url: request.url(), payload: request.postDataJSON() })
  })
  await page.goto('/nutrition-expert')
  await expect(page.locator('.entry-card')).toHaveCount(2)
  expect(runRequests).toHaveLength(0)
  await page.getByRole('button', { name: /Chat starten/ }).click()
  await expect(page.locator('textarea')).toBeVisible()
  expect(runRequests).toHaveLength(0)
  const chatUrl = page.url()

  await page.locator('textarea').fill('Wie ist meine Zufuhr von Ballaststoffen?')
  await page.locator('textarea').press('Enter')
  await expect(page.getByRole('dialog')).toContainText('Lokaler KI-Server')
  expect(runRequests).toHaveLength(0)
  await page.getByRole('dialog').getByRole('button', { name: 'Abbrechen', exact: true }).click()
  expect(runRequests).toHaveLength(0)
  await page.locator('textarea').press('Enter')
  await page.getByRole('dialog').getByRole('button', { name: 'Freigeben und starten', exact: true }).click()
  await expect(page.locator('.answer-text')).toContainText('Synthetische Testantwort zur Ernährung.')
  await expect(page.locator('.assistant-table th')).toHaveText(['Bereich', 'Darstellung'])
  await expect(page.locator('.expert-finding')).toHaveCount(0)
  await expect(page.locator('.assistant-message details, .answer-limitations, .assistant-message h3')).toHaveCount(0)
  await expect(page.locator('.legacy-follow-up')).toHaveCount(0)
  await expect(page.locator('.follow-ups button')).toHaveText(['Ich möchte mein Gewicht halten.'])
  await expect(page.locator('.conversation-header h2')).toHaveText('Ballaststoffzufuhr')
  expect(runRequests).toHaveLength(1)
  expect(runRequests[0]!.payload.routing_configuration_version).toBeGreaterThan(0)
  expect(runRequests[0]!.payload).not.toHaveProperty('start')
  expect(runRequests[0]!.payload).not.toHaveProperty('user_id')
  const requestsBeforeSuggestion = apiRequests
  await page.getByRole('button', { name: 'Ich möchte mein Gewicht halten.' }).click()
  await expect(page.locator('textarea')).toHaveValue('Ich möchte mein Gewicht halten.')
  expect(apiRequests).toBe(requestsBeforeSuggestion)
  await page.locator('textarea').fill('Ich möchte mein Gewicht halten und meine Routine stabilisieren.')
  expect(apiRequests).toBe(requestsBeforeSuggestion)
  await page.locator('textarea').press('Enter')
  await expect(page.locator('.answer-text')).toHaveCount(2)
  expect(runRequests).toHaveLength(2)
  await page.reload()
  await expect(page.locator('.answer-text')).toHaveCount(2)
  expect(runRequests).toHaveLength(2)

  // Hold only the displayed read state pending; never dispatch another request.
  const pendingHistory = '**/api/v1/expert/conversations/*/turns?**'
  const pendingRun = '**/api/v1/expert/runs/*'
  const historyResponse = await page.request.get(runRequests[0]!.url.replace(/\/turns\/[^/]+$/, '/turns?limit=20'))
  expect(historyResponse.status()).toBe(200)
  const historySnapshot = await historyResponse.json() as { items: Array<Record<string, unknown>> }
  expect(historySnapshot.items).toHaveLength(2)
  const runSnapshots = new Map(historySnapshot.items.map(item => [String(item.id), item]))
  // Snapshot before interception so unroute cannot race an upstream fetch.
  await page.route(pendingHistory, route => route.fulfill({ json: {
    ...historySnapshot,
    items: historySnapshot.items.map((item, index) => index === 0 ? { ...item, state: 'running', answer: null } : item),
  } }))
  await page.route(pendingRun, route => {
    const snapshot = runSnapshots.get(new URL(route.request().url()).pathname.split('/').pop()!)
    expect(snapshot).toBeTruthy()
    return route.fulfill({ json: { ...snapshot, state: 'running', answer: null } })
  })
  try {
    await page.reload()
    const indicator = page.locator('.typing-indicator[role="status"]')
    await expect(indicator.locator('.sr-only')).toHaveText('Die Antwort wird erstellt …')
    await expect(indicator.locator('.typing-dots')).toHaveAttribute('aria-hidden', 'true')
    const dot = indicator.locator('.typing-dot').first()
    for (const reducedMotion of ['no-preference', 'reduce'] as const) {
      await page.emulateMedia({ reducedMotion })
      await expect.poll(() => dot.evaluate(element => element.getAnimations().length)).toBe(1)
      const initial = await dot.evaluate(element => ({ time: Number(element.getAnimations()[0]!.currentTime), opacity: getComputedStyle(element).opacity }))
      await expect.poll(() => dot.evaluate(element => Number(element.getAnimations()[0]!.currentTime))).toBeGreaterThan(initial.time)
      await expect.poll(() => dot.evaluate(element => getComputedStyle(element).opacity), { intervals: [50, 100, 150] }).not.toBe(initial.opacity)
      if (reducedMotion === 'reduce') expect(await dot.evaluate(element => getComputedStyle(element).transform)).toBe('none')
    }
    const followup = 'Eine Rückfrage während die Antwort läuft'
    await page.locator('textarea').fill(followup)
    await page.locator('textarea').press('Enter')
    await expect(page.locator('textarea')).toHaveValue(followup)
    expect(runRequests).toHaveLength(2)
  } finally {
    await page.unroute(pendingHistory)
    await page.unroute(pendingRun)
    await page.emulateMedia({ reducedMotion: 'no-preference' })
  }
  await expect(page.locator('.typing-indicator')).toHaveCount(0)
  await expect(page.locator('.answer-text')).toHaveCount(2)
  await expect(page.locator('textarea')).toHaveValue('Eine Rückfrage während die Antwort läuft')
  await expect(page.locator('.composer-send')).toBeEnabled()
  expect(runRequests).toHaveLength(2)

  await page.locator('textarea').fill('synthetische Zeile')
  await page.locator('textarea').press('Shift+Enter')
  await expect(page.locator('textarea')).toHaveValue('synthetische Zeile\n')
  expect(runRequests).toHaveLength(2)
  await page.locator('textarea').fill('Bitte besprich dieses synthetische Dokument.')
  const uploaded = page.waitForRequest(request => request.method() === 'PUT' && /\/attachments\/[^/]+$/.test(new URL(request.url()).pathname))
  await page.locator('textarea').evaluate(target => {
    const transfer = new DataTransfer()
    for (let index = 0; index < 4; index++) {
      transfer.items.add(new File([`%PDF-1.7\n% Synthetic test document ${index + 1} without health data.\n%%EOF`], `synthetischer-bericht-${index + 1}.pdf`, { type: 'application/pdf' }))
    }
    for (const type of ['dragenter', 'dragover', 'drop']) {
      target.dispatchEvent(new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer: transfer }))
    }
  })
  expect((await uploaded).headers()['content-type']).toBe('application/pdf')
  await uploaded
  await expect(page.locator('.draft-attachments li')).toHaveCount(4)
  await expect(page.locator('.draft-attachments')).toContainText('synthetischer-bericht-4.pdf')
  await page.locator('textarea').press('Enter')
  await expect(page.getByRole('dialog')).toContainText('Anhänge')
  await page.getByRole('dialog').getByRole('button', { name: 'Freigeben und starten', exact: true }).click()
  await expect(page.locator('.answer-text')).toHaveCount(3)
  expect(runRequests).toHaveLength(3)
  expect(runRequests[2]!.payload.attachment_ids).toHaveLength(4)
  await page.reload()
  await expect(page.locator('.sent-attachments')).toContainText('synthetischer-bericht-4.pdf')
  expect(runRequests).toHaveLength(3)

  await page.getByRole('link', { name: 'Neues Gespräch', exact: true }).click()
  await page.getByRole('button', { name: /Chat starten/ }).click()
  await page.locator('textarea').fill('Eine neue Textfrage nach der Dokumentfreigabe')
  await page.locator('textarea').press('Enter')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.locator('.answer-text')).toHaveCount(1)
  expect(runRequests).toHaveLength(4)

  await page.locator('textarea').fill('synthetic-cancel')
  const activeResponse = page.waitForResponse(response => response.request().method() === 'PUT' && /\/turns\/[\da-f-]{36}$/i.test(new URL(response.url()).pathname))
  await page.locator('textarea').press('Enter')
  const active = await (await activeResponse).json() as { id: string }
  await expect.poll(async () => (await readRun(page, active.id)).state, { intervals: [100], timeout: 2_500 }).toBe('running')
  const attachButton = page.locator('button[aria-label="Datei anhängen"]')
  await expect(attachButton).toBeEnabled()
  const picker = page.waitForEvent('filechooser')
  await attachButton.click()
  await (await picker).setFiles({
    name: 'naechster-entwurf.pdf', mimeType: 'application/pdf',
    buffer: Buffer.from('%PDF-1.7\n% Synthetic draft only.\n%%EOF'),
  })
  await expect(page.locator('.draft-attachments')).toContainText('naechster-entwurf.pdf')
  await page.locator('textarea').evaluate(target => {
    const transfer = new DataTransfer()
    transfer.items.add(new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10]), 'synthetic image'], 'naechster-entwurf.png', { type: 'image/png' }))
    for (const type of ['dragenter', 'dragover', 'drop']) {
      target.dispatchEvent(new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer: transfer }))
    }
  })
  await expect(page.locator('.draft-attachments li')).toHaveCount(2)
  await page.locator('textarea').fill('Eine nächste Frage mit Entwürfen')
  await page.locator('textarea').press('Enter')
  await page.locator('form.chat-composer').dispatchEvent('submit')
  expect(runRequests).toHaveLength(5)
  const activeRun = await readRun(page, active.id)
  expect(['queued', 'running']).toContain(activeRun.state)
  expect(activeRun.attachments ?? []).toHaveLength(0)
  const currentConversation = new URL(page.url()).searchParams.get('conversation')!
  const draftResponse = await page.request.get(`/api/v1/expert/conversations/${currentConversation}/attachments`)
  expect(draftResponse.status()).toBe(200)
  const drafts = await draftResponse.json() as Array<{ id: string; file_name: string }>
  expect(drafts.map(file => file.file_name)).toEqual(['naechster-entwurf.pdf', 'naechster-entwurf.png'])
  await page.getByRole('button', { name: 'Antwort abbrechen', exact: true }).click()
  await expect(page.locator('.expert-transcript')).toContainText('Antwort abgebrochen')
  await page.reload()
  await expect(page.locator('.expert-transcript')).toContainText('Antwort abgebrochen')
  await expect(page.locator('.draft-attachments li')).toHaveCount(2)
  expect(runRequests).toHaveLength(5)
  await page.locator('textarea').fill('Eine nächste Frage mit Entwürfen')
  await page.locator('textarea').press('Enter')
  await expect(page.locator('.sent-attachments li')).toHaveText(['naechster-entwurf.pdf', 'naechster-entwurf.png'])
  await expect(page.locator('.answer-text')).toHaveCount(2)
  await expect.poll(() => runRequests.length).toBe(6)
  expect(runRequests[5]!.payload.attachment_ids).toEqual(drafts.map(file => file.id))
  expect(new Set(runRequests.map(request => request.url)).size).toBe(6)

  await page.getByRole('link', { name: 'Neues Gespräch', exact: true }).click()
  await expect(page.locator('.expert-history')).toContainText('Ballaststoffzufuhr')
  await page.getByRole('button', { name: /Analyse starten/ }).click()
  await expect(page.locator('.answer-text')).toHaveCount(1)
  await expect(page.locator('.conversation-header h2')).toContainText('Analyse -- ')
  expect(runRequests).toHaveLength(7)
  expect(runRequests[6]!.payload.kind).toBe('analysis')
  const analysisUrl = page.url()
  await page.reload()
  await expect(page.locator('.answer-text')).toHaveCount(1)
  expect(page.url()).toBe(analysisUrl)
  expect(runRequests).toHaveLength(7)

  await page.locator('textarea').fill('Vergleiche die letzten beiden erfassten Wochen und nenne Datenlücken.')
  await page.locator('textarea').press('Enter')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.locator('.answer-text')).toHaveCount(2)
  expect(runRequests).toHaveLength(8)

  await page.locator('input[type="file"]').setInputFiles({
    name: 'nutrition-expert-test.pdf', mimeType: 'application/pdf',
    buffer: Buffer.from('%PDF-1.7\n% Synthetic nutrition document without personal data.\n%%EOF'),
  })
  await expect(page.locator('.draft-attachments')).toContainText('nutrition-expert-test.pdf')
  await page.locator('textarea').fill('Besprich das synthetische Dokument mit mir.')
  await page.locator('textarea').press('Enter')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.locator('.answer-text')).toHaveCount(3)
  expect(runRequests).toHaveLength(9)
  expect(runRequests[8]!.payload.attachment_ids).toHaveLength(1)
  await page.reload()
  await expect(page.locator('.sent-attachments')).toContainText('nutrition-expert-test.pdf')
  await expect(page.locator('.answer-text')).toHaveCount(3)
  expect(runRequests).toHaveLength(9)

  await page.locator('textarea').fill('Welche Angaben fehlen in diesem Dokument?')
  await page.locator('textarea').press('Enter')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.locator('.answer-text')).toHaveCount(4)
  expect(runRequests).toHaveLength(10)
  expect(new Set(runRequests.map(request => request.url)).size).toBe(10)
  await page.getByRole('link', { name: 'Neues Gespräch', exact: true }).click()
  await expect(page.locator('.history-item')).toHaveCount(3)
  const chatId = new URL(chatUrl).searchParams.get('conversation')
  const chatRow = page.locator('.history-item').filter({ has: page.locator(`a[href*="conversation=${chatId}"]`) })
  await chatRow.getByRole('button', { name: /löschen/ }).click()
  await page.getByRole('dialog').getByRole('button', { name: 'Gespräch löschen', exact: true }).click()
  await expect(chatRow).toHaveCount(0)
  await expect(page.locator('.history-item')).toHaveCount(2)
  await page.goto(chatUrl)
  await expect(page.getByRole('alert')).toBeVisible()
  expect(runRequests).toHaveLength(10)
})

test('Nutrition Expert falls back only to a separately authorized provider', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1000 })
  await login(page)
  await page.goto('/konto/ki-anbieter')

  const primaryId = await configureSyntheticProvider(page, 'local', 'synthetic-unavailable-primary-key')
  const backupId = await configureSyntheticProvider(page, 'gateway')
  await enableRouting(page, primaryId)
  await enableRouting(page, backupId)

  const primaryRoute = page.locator('.routing-row').filter({ has: page.locator(`input[data-connection-id="${primaryId}"]`) })
  if ((await primaryRoute.locator('.routing-position').innerText()).trim() !== '1.') {
    const reordered = page.waitForResponse(response => response.request().method() === 'PUT' && response.url().endsWith('/settings/ai/routing'))
    await primaryRoute.getByRole('button', { name: 'Lokaler KI-Server nach oben', exact: true }).click()
    expect((await reordered).status()).toBe(200)
  }
  await expect(primaryRoute).toContainText('Bevorzugter Anbieter')

  await grantProviderPermission(page, primaryId)

  const turnPuts: string[] = []
  page.on('request', request => {
    if (request.method() === 'PUT' && /\/turns\/[\da-f-]{36}$/i.test(new URL(request.url()).pathname)) turnPuts.push(request.url())
  })

  const deniedBackupRunId = await sendSyntheticQuestion(page, 'Eine synthetische Frage vor der Backup-Freigabe')
  const deniedBackupRun = await expectRunTerminal(page, deniedBackupRunId, 'failed')
  expect(deniedBackupRun.answer).toBeNull()
  expect(deniedBackupRun.provider_attempts).toMatchObject([
    { position: 0, provider_kind: 'local', state: 'failed', error_code: 'unavailable', winner: false },
    { position: 1, provider_kind: 'gateway', state: 'skipped', error_code: 'consent_missing', dispatched_at: null, winner: false },
  ])
  expect(deniedBackupRun.provider_attempts[0]!.dispatched_at).not.toBeNull()
  await expect(page.locator('.answer-text')).toHaveCount(0)
  expect(turnPuts).toHaveLength(1)

  await page.goto('/konto/ki-anbieter')
  await grantProviderPermission(page, backupId)
  const successfulRunId = await sendSyntheticQuestion(page, 'Eine synthetische Frage mit autorisiertem Ersatzanbieter')
  const successfulRun = await expectRunTerminal(page, successfulRunId, 'succeeded')
  expect(successfulRun.answer).not.toBeNull()
  expect(successfulRun.provider_attempts).toMatchObject([
    { position: 0, provider_kind: 'local', state: 'failed', error_code: 'unavailable', winner: false },
    { position: 1, provider_kind: 'gateway', state: 'succeeded', winner: true },
  ])
  expect(successfulRun.provider_attempts.every(attempt => attempt.dispatched_at !== null)).toBe(true)
  await expect(page.locator('.answer-text')).toContainText('Synthetische Testantwort zur Ernährung.')
  await expect(page.locator('.fallback-provenance')).toHaveText('Antwort von OpenAI-kompatibler Anbieter (Ersatzanbieter)')
  expect(turnPuts).toHaveLength(2)
  await page.reload()
  await expect(page.locator('.answer-text')).toContainText('Synthetische Testantwort zur Ernährung.')
  await expect(page.locator('.fallback-provenance')).toHaveText('Antwort von OpenAI-kompatibler Anbieter (Ersatzanbieter)')
  expect(turnPuts).toHaveLength(2)

  await page.goto('/konto/ki-anbieter')
  const backupConsentRow = page.locator(`.consent-row[data-connection-id="${backupId}"]`)
  await backupConsentRow.getByRole('button', { name: 'Freigaben widerrufen', exact: true }).click()
  await expect(page.locator('.consent-settings p[role="status"]').filter({ hasText: 'Freigaben widerrufen. Neue Anfragen benötigen deine Zustimmung.' })).toBeVisible()
  await expect(backupConsentRow).toContainText('Noch keine Datenfreigabe.')

  const revokedBackupRunId = await sendSyntheticQuestion(page, 'Eine synthetische Frage nach dem Widerruf')
  const revokedBackupRun = await expectRunTerminal(page, revokedBackupRunId, 'failed')
  expect(revokedBackupRun.answer).toBeNull()
  expect(revokedBackupRun.provider_attempts).toMatchObject([
    { position: 0, provider_kind: 'local', state: 'failed', error_code: 'unavailable', winner: false },
    { position: 1, provider_kind: 'gateway', state: 'skipped', error_code: 'consent_missing', dispatched_at: null, winner: false },
  ])
  expect(revokedBackupRun.provider_attempts[0]!.dispatched_at).not.toBeNull()
  await expect(page.locator('.answer-text')).toHaveCount(0)
  expect(turnPuts).toHaveLength(3)
  expect(new Set(turnPuts).size).toBe(3)
})
