import { expect, test, type Page } from '@playwright/test'

const username = process.env.E2E_NUTRITION_USERNAME ?? ''
const password = process.env.E2E_PASSWORD ?? 'e2e-password-change-me'
const conversationId = '11111111-1111-4111-8111-111111111111'
const runId = '22222222-2222-4222-8222-222222222222'

async function login(page: Page): Promise<void> {
  if (!username || username === (process.env.E2E_USERNAME ?? 'e2e-admin')) {
    throw new Error('An isolated Nutrition Expert E2E account is required')
  }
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
}

for (const outcome of ['success', 'cancel'] as const) {
  test('shows provisional text and preserves drafts through ' + outcome, async ({ page }) => {
    await login(page)
    let stage = 0
    let sends = 0
    let cancellations = 0
    const conversation = { id: conversationId, mode: 'chat', title: 'Synthetic conversation', created_at: '2026-11-14T00:00:00Z', updated_at: '2026-11-14T00:00:00Z' }
    const run = () => ({
      id: runId, conversation_id: conversationId, kind: 'chat', message: 'Synthetic question',
      state: stage === 2 ? (outcome === 'success' ? 'succeeded' : 'cancelled') : 'running',
      error_code: null, provider_kind: 'chatgpt_plan', model_id: 'synthetic-model',
      connection_id: '33333333-3333-4333-8333-333333333333', connection_version: 1,
      preferences_version: 1, created_at: '2026-11-14T01:00:00Z', dispatched_at: '2026-11-14T01:00:00Z',
      finished_at: stage === 2 ? '2026-11-14T01:00:01Z' : null,
      coverage_start: null, coverage_end: null, provider_attempts: [], attachments: [],
      preview_text: stage === 0 ? 'First synthetic' : stage === 1 ? 'First synthetic **part** <script>unsafe</script>' : null,
      preview_version: stage + 1,
      answer: stage === 2 && outcome === 'success' ? { text: 'Validated final response', presentation: 'narrative' } : null,
    })
    await page.route('**/api/v1/expert/**', async route => {
      const request = route.request()
      const path = new URL(request.url()).pathname
      if (request.method() === 'PUT' && path.includes('/turns/')) {
        sends++
        await route.abort()
      } else if (path.endsWith('/cancel')) {
        cancellations++
        stage = 2
        await route.fulfill({ json: run() })
      } else if (path.endsWith('/runs/' + runId)) {
        await route.fulfill({ json: run() })
      } else if (path.endsWith('/turns')) {
        await route.fulfill({ json: { items: [run()], next_before: null } })
      } else if (path.endsWith('/attachments')) {
        await route.fulfill({ json: [] })
      } else if (path.includes('/attachments/') && request.method() === 'PUT') {
        await route.fulfill({ json: { id: path.split('/').at(-1), file_name: 'next.pdf', media_type: 'application/pdf', byte_size: 10, created_at: '2026-11-14T00:00:00Z' } })
      } else if (path.endsWith('/conversations/' + conversationId)) {
        await route.fulfill({ json: conversation })
      } else if (path.endsWith('/conversations')) {
        await route.fulfill({ json: { items: [conversation], next_before: null } })
      } else if (path.endsWith('/setup')) {
        await route.fulfill({ json: { connection: null, generation_available: true, consent: null,
          preferences: { data_domains: ['nutrition'], include_meal_names: false, configuration_version: 1 } } })
      } else {
        await route.abort()
      }
    })
    await page.goto('/nutrition-expert?conversation=' + conversationId)
    await expect(page.locator('.response-preview')).toContainText('First synthetic')
    await expect(page.locator('.response-preview')).toHaveAttribute('aria-busy', 'true')
    await page.locator('textarea').fill('Draft for later')
    await page.locator('input[type="file"]').setInputFiles({
      name: 'next.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF-1.4'),
    })
    await expect(page.locator('.draft-attachments')).toContainText('next.pdf')
    stage = 1
    await expect(page.locator('.response-preview')).toContainText('part')
    await expect(page.locator('.response-preview script')).toHaveCount(0)
    await page.locator('textarea').press('Enter')
    expect(sends).toBe(0)
    if (outcome === 'cancel') {
      await page.getByRole('button', { name: /Cancel response|Antwort abbrechen/ }).click()
      expect(cancellations).toBe(1)
    } else {
      stage = 2
      await expect(page.locator('.answer-text')).toHaveText('Validated final response')
    }
    await expect(page.locator('.response-preview')).toHaveCount(0)
    await expect(page.locator('textarea')).toHaveValue('Draft for later')
    await expect(page.locator('.draft-attachments')).toContainText('next.pdf')
    expect(sends).toBe(0)
  })
}

// These cases use real HTTP between browser, application worker and fixture.
// The fixture gates chunks until the assertions release them; no run API is mocked.
const fixtureOrigin = 'http://ai-provider-demo:8081'
const streamedText = 'Synthetische Antwort: Äpfel 🍎 und **Protein** werden schrittweise angezeigt.'
type LiveRun = { id: string; conversation_id: string; state: string; preview_text: string | null; answer: { text: string } | null }

async function prepareProvider(page: Page): Promise<void> {
  await page.goto('/konto/allgemeine-einstellungen')
  await page.locator('select[name="language"]').selectOption('de')
  await page.locator('form').filter({ has: page.locator('select[name="language"]') }).getByRole('button').click()
  await expect(page.locator('html')).toHaveAttribute('lang', 'de')
  await page.goto('/konto/ki-anbieter')
  await page.locator('select[name="ai-provider"]').selectOption('local')
  await page.locator('input[name="ai-endpoint"]').fill(fixtureOrigin + '/v1')
  await page.locator('input[name="ai-key"]').fill('synthetic-e2e-provider-key')
  await page.locator('input[name="ai-test-consent"]').check()
  const saved = page.waitForResponse(response => response.request().method() === 'PUT' && /\/settings\/ai\/connections\/[^/]+$/.test(new URL(response.url()).pathname))
  await page.getByRole('button', { name: 'Zugang speichern und Modelle laden', exact: true }).click()
  const access = await saved
  expect([200, 201]).toContain(access.status())
  const connection = await access.json() as { id: string }
  await expect(page.locator('select[name="ai-model"] option[value="synthetic-nutrition-model"]')).toHaveCount(1)
  const modelSaved = page.waitForResponse(response => response.request().method() === 'PUT' && response.url().endsWith(`/settings/ai/connections/${connection.id}`))
  await page.locator('select[name="ai-model"]').selectOption('synthetic-nutrition-model')
  expect((await modelSaved).status()).toBe(200)
  const routing = page.waitForResponse(response => response.request().method() === 'PUT' && response.url().endsWith('/settings/ai/routing'))
  await page.locator(`input[role="switch"][data-connection-id="${connection.id}"]`).check()
  expect((await routing).status()).toBe(200)
  const row = page.locator(`.consent-row[data-connection-id="${connection.id}"]`)
  await row.getByRole('button', { name: 'Freigabe erteilen', exact: true }).click()
  await page.getByRole('dialog').getByRole('button', { name: 'Freigabe erteilen', exact: true }).click()
  await expect(page.getByRole('dialog')).toBeHidden()
  await expect(row).toContainText('Datenfreigabe ist aktiv')
}

const liveCases = [
  { theme: 'dark', width: 1440, height: 1000, outcome: 'success' },
  { theme: 'light', width: 1440, height: 1000, outcome: 'success' },
  { theme: 'dark', width: 390, height: 844, outcome: 'success' },
  { theme: 'light', width: 390, height: 844, outcome: 'success' },
  { theme: 'dark', width: 1440, height: 1000, outcome: 'cancel' },
  { theme: 'light', width: 1440, height: 1000, outcome: 'invalid' },
] as const

for (const scenario of liveCases) {
  test(`real chunked provider: ${scenario.theme} ${scenario.width}px ${scenario.outcome}`, async ({ page }) => {
    test.setTimeout(60_000)
    const controlId = crypto.randomUUID()
    const controls = `${fixtureOrigin}/__stream-test/${controlId}`
    const createdConnections = new Set<string>()
    const createdConversations = new Set<string>()
    page.on('response', response => {
      if (response.status() !== 201 || response.request().method() !== 'PUT') return
      const path = new URL(response.url()).pathname
      const connection = path.match(/^\/api\/v1\/settings\/ai\/connections\/([\da-f-]{36})$/i)
      const conversation = path.match(/^\/api\/v1\/expert\/conversations\/([\da-f-]{36})$/i)
      if (connection) createdConnections.add(connection[1]!)
      if (conversation) createdConversations.add(conversation[1]!)
    })
    const metrics = async (): Promise<{ requests: number; chunks: number; finished: boolean }> => {
      const response = await page.request.get(controls)
      if (response.status() === 404) return { requests: 0, chunks: 0, finished: false }
      expect(response.status()).toBe(200)
      return await response.json() as { requests: number; chunks: number; finished: boolean }
    }
    const advance = async (): Promise<void> => { expect((await page.request.post(controls + '/advance')).status()).toBe(200) }
    let runId: string | undefined
    const readRun = async (): Promise<LiveRun> => {
      const response = await page.request.get(`/api/v1/expert/runs/${runId}`)
      expect(response.status()).toBe(200)
      return await response.json() as LiveRun
    }
    try {
      await page.setViewportSize({ width: scenario.width, height: scenario.height })
      await page.addInitScript(theme => localStorage.setItem('calograph.theme', theme), scenario.theme)
      await login(page)
      await prepareProvider(page)
      await page.goto('/nutrition-expert')
      await expect(page.locator('html')).toHaveAttribute('data-theme', scenario.theme)
      await page.getByRole('button', { name: /Chat starten/ }).click()
      const marker = `synthetic-stream${scenario.outcome === 'invalid' ? '-invalid' : ''}:${controlId}`
      await page.locator('textarea').fill(marker)
      const accepted = page.waitForResponse(response => response.request().method() === 'PUT' && /\/turns\/[\da-f-]{36}$/i.test(new URL(response.url()).pathname))
      await page.locator('textarea').press('Enter')
      const response = await accepted
      expect([200, 201]).toContain(response.status())
      const initial = await response.json() as LiveRun
      runId = initial.id
      await expect.poll(async () => (await metrics()).requests).toBe(1)
      await expect(page.locator('.typing-indicator')).toBeVisible()
      expect(await readRun()).toMatchObject({ state: 'running', preview_text: null, answer: null })
      await advance()
      await expect(page.locator('.response-preview')).toContainText('Synthetische Antwort: Äpfel 🍎')
      expect(await readRun()).toMatchObject({ state: 'running', answer: null })
      await expect(page.locator('.response-preview .typing-dots')).toBeVisible()
      expect(await page.locator('.response-preview .typing-dot').first().evaluate(element =>
        element.getAnimations().some(animation => animation.playState === 'running'),
      )).toBe(true)
      // Reload/reconnect reads the same running request, never starts another one.
      await page.reload()
      await expect(page.locator('.response-preview')).toContainText('Äpfel 🍎')
      expect((await metrics()).requests).toBe(1)
      await page.locator('textarea').fill('Nächste Frage als Entwurf')
      await page.locator('input[type="file"]').setInputFiles({ name: 'next.pdf', mimeType: 'application/pdf', buffer: Buffer.from('%PDF-1.4 synthetic draft') })
      await expect(page.locator('.draft-attachments')).toContainText('next.pdf')
      if (scenario.outcome === 'cancel') {
        await page.getByRole('button', { name: 'Antwort abbrechen', exact: true }).click()
        await expect(page.locator('.response-preview')).toHaveCount(0)
        expect(await readRun()).toMatchObject({ state: 'cancelled', preview_text: null, answer: null })
        await advance(); await advance()
        await expect.poll(async () => (await metrics()).finished).toBe(true)
        expect(await readRun()).toMatchObject({ state: 'cancelled', preview_text: null, answer: null })
      } else {
        await advance()
        await expect(page.locator('.response-preview')).toContainText('werden schrittweise angezeigt.')
        const growing = await readRun()
        expect(growing).toMatchObject({ state: 'running', answer: null })
        expect(growing.preview_text).toBe(streamedText)
        await advance()
        await expect.poll(async () => (await readRun()).state).toBe(scenario.outcome === 'success' ? 'succeeded' : 'failed')
        const final = await readRun()
        expect(final.preview_text).toBeNull()
        if (scenario.outcome === 'success') {
          expect(final.answer?.text).toBe(streamedText)
          await expect(page.locator('.answer-text')).toHaveText(streamedText.replaceAll('**', ''))
        } else expect(final.answer).toBeNull()
        await expect(page.locator('.response-preview')).toHaveCount(0)
      }
      await expect(page.locator('textarea')).toHaveValue('Nächste Frage als Entwurf')
      await expect(page.locator('.draft-attachments')).toContainText('next.pdf')
      expect((await metrics()).requests).toBe(1)
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
    } finally {
      // Release a failed assertion's fixture gates before deleting owned resources.
      for (let index = 0; index < 3; index++) await page.request.post(controls + '/advance').catch(() => undefined)
      const response = await page.request.get('/api/v1/auth/csrf')
      if (response.ok()) {
        const csrf = await response.json() as { csrf_token: string }
        const headers = { 'X-CSRF-Token': csrf.csrf_token }
        for (const id of createdConversations) expect((await page.request.delete(`/api/v1/expert/conversations/${id}`, { headers })).status()).toBe(204)
        for (const id of createdConnections) expect((await page.request.delete(`/api/v1/settings/ai/connections/${id}`, { headers })).status()).toBe(204)
      }
    }
  })
}
