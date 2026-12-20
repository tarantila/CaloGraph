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
