import { expect, test, type Page, type Route } from '@playwright/test'

const username = process.env.E2E_USERNAME ?? 'e2e-admin'
const password = process.env.E2E_PASSWORD ?? 'e2e-password-change-me'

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
  await page.locator('select[name="language"]').selectOption('en')
  await page.locator('form').filter({ has: page.locator('select[name="language"]') }).getByRole('button').click()
  await expect(page.locator('html')).toHaveAttribute('lang', 'en')
}

async function json(route: Route, value: unknown, status = 200): Promise<void> {
  await route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(value) })
}

test('ChatGPT plan connects with a browser device code and saves a discovered model', async ({ page }) => {
  await page.context().route('https://auth.openai.com/**', route => route.abort())
  await login(page)
  let connectionId = ''
  let attemptId = ''
  let version = 1
  let selectedModel: string | null = null
  let consentReads = 0
  const connection = () => ({
    id: connectionId, label: 'ChatGPT (Abonnement)', provider_kind: 'chatgpt_plan', model_id: selectedModel,
    base_url: null, enabled: Boolean(selectedModel), timeout_seconds: 60, configuration_version: version,
    has_credential: true, created_at: '2026-11-30T10:00:00Z', updated_at: '2026-11-30T10:00:00Z',
  })

  await page.route('**/api/v1/settings/ai/**', async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname.replace(/^\/api\/v1/, '')
    const method = request.method()
    if (path === '/settings/ai/providers' && method === 'GET') {
      return json(route, { privacy_version: 'connection-metadata-2026-11-13', providers: [
        { kind: 'chatgpt_plan', availability: 'available', authentication: 'chatgpt_oauth', custom_endpoint: false, model_discovery: true, manual_model: false },
      ] })
    }
    if (path === '/settings/ai/connections' && method === 'GET') return json(route, { items: connectionId ? [connection()] : [], next_after: null })
    if (path === '/settings/ai/preferences' && method === 'GET') return json(route, { active_connection_id: null })
    if (path === '/settings/ai/routing' && method === 'GET') return json(route, {
      configuration_version: version,
      entries: connectionId ? [{ connection_id: connectionId, position: 0, enabled: Boolean(selectedModel), provider_kind: 'chatgpt_plan', label: 'ChatGPT (subscription)', model_id: selectedModel, ready: Boolean(selectedModel) }] : [],
      primary_connection_id: selectedModel ? connectionId : null,
    })
    if (path === '/settings/ai/consents' && method === 'GET') {
      consentReads += 1
      if (consentReads === 1) return json(route, {
        type: 'urn:calograph:problem:user-operation-busy', title: 'Account operation is busy', detail: 'A settings operation is already in progress.', status: 409,
      }, 409)
      return json(route, { items: [], next_after: null })
    }
    if (/^\/settings\/ai\/connections\/[^/]+\/subscription\/authorizations\/[^/]+$/.test(path) && method === 'PUT') {
      const parts = path.split('/')
      connectionId = parts[4]!
      attemptId = parts[7]!
      expect(request.postDataJSON()).toEqual({ privacy_acknowledgement: 'subscription-device-oauth-2026-11-28', expected_credential_version: 0 })
      return json(route, { id: attemptId, state: 'pending', created_at: new Date().toISOString(), expires_at: new Date(Date.now() + 5 * 60_000).toISOString(), next_poll_at: new Date(Date.now() - 1_000).toISOString(), poll_interval_seconds: 1, user_code: 'DEMO-CODE', verification_uri: 'https://auth.openai.com/codex/device' }, 201)
    }
    if (path === `/settings/ai/connections/${connectionId}` && method === 'GET') return json(route, connection())
    if (path === `/settings/ai/connections/${connectionId}/subscription/authorizations/${attemptId}/poll` && method === 'POST') {
      return json(route, { id: attemptId, state: 'completed', created_at: new Date().toISOString(), expires_at: new Date(Date.now() + 5 * 60_000).toISOString(), next_poll_at: null, poll_interval_seconds: 1 })
    }
    if (path === `/settings/ai/connections/${connectionId}/subscription` && method === 'GET') return json(route, { state: 'ready', credential_version: 1, expires_at: null, has_credential: true })
    if (path === `/settings/ai/connections/${connectionId}/subscription/authorizations/current` && method === 'GET') return json(route, null)
    if (path === `/settings/ai/connections/${connectionId}/checks/latest` && method === 'GET') return json(route, null)
    if (/^\/settings\/ai\/connections\/[^/]+\/checks\/[^/]+$/.test(path) && method === 'PUT') {
      await new Promise(resolve => setTimeout(resolve, 1_200))
      const body = request.postDataJSON() as { configuration_version: number; privacy_version: string }
      expect(body).toEqual({ configuration_version: version, privacy_version: 'connection-metadata-2026-11-13' })
      return json(route, {
        id: path.split('/').pop(), connection_id: connectionId, configuration_version: version,
        privacy_version: body.privacy_version, started_at: new Date().toISOString(), completed_at: new Date().toISOString(),
        status: 'available', models: ['gpt-next'], models_truncated: false, selected_model_available: true,
        model_choices: [{ id: 'gpt-next', display_name: 'GPT Next' }], generation_verified: false,
      })
    }
    if (path === `/settings/ai/connections/${connectionId}/subscription/configuration` && method === 'PUT') {
      const body = request.postDataJSON() as { configuration_version: number; model_id: string; enabled: boolean }
      expect(body).toEqual({ configuration_version: version, model_id: 'gpt-next', enabled: true })
      selectedModel = body.model_id
      version += 1
      return json(route, connection())
    }
    throw new Error(`Unexpected AI settings request: ${method} ${path}`)
  })

  await page.goto('/konto/ki-anbieter')
  await expect(page.locator('select[name="ai-provider"]')).toBeVisible()
  await page.locator('select[name="ai-provider"]').selectOption('chatgpt_plan')
  await page.getByRole('button', { name: 'Continue with ChatGPT', exact: true }).click()
  await expect(page.getByText('DEMO-CODE')).toBeVisible()
  await page.evaluate(() => Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: async () => undefined } }))
  await page.getByRole('button', { name: 'Copy sign-in code', exact: true }).click()
  await expect(page.getByText('Sign-in code copied', { exact: true })).toBeVisible()
  await expect(page.locator('.device-step a')).toHaveAttribute('href', 'https://auth.openai.com/codex/device')
  await expect(page.locator('select[name="subscription-model"] option[value="gpt-next"]')).toHaveText('GPT Next', { timeout: 15_000 })
  await page.locator('select[name="subscription-model"]').selectOption('gpt-next')
  await expect(page.getByText('Model saved', { exact: true })).toBeVisible()
  expect(selectedModel).toBe('gpt-next')
  await expect(page.getByText('No active AI permissions.', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Grant permission', exact: true })).toBeVisible()
  await expect(page.getByText('Permissions could not be loaded.', { exact: true })).toHaveCount(0)
  expect(consentReads).toBeGreaterThanOrEqual(2)
  const disconnect = page.getByRole('button', { name: 'Disconnect ChatGPT', exact: true })
  await disconnect.click()
  await expect(page.getByRole('dialog')).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(disconnect).toBeFocused()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
})
