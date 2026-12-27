import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { apiMock, ApiErrorMock } = vi.hoisted(() => {
  class MockApiError extends Error {}
  return { apiMock: vi.fn(), ApiErrorMock: MockApiError }
})

vi.mock('../src/api', () => ({
  api: apiMock,
  ApiError: ApiErrorMock,
  localizeApiError: () => 'The request could not be processed.',
}))

import AccountPersonalDataView from '../src/views/AccountPersonalDataView.vue'
import { isoDateInTimeZone } from '../src/date-format'
import { DEFAULT_LOCALE, setLocale } from '../src/i18n'
import { useAuthStore } from '../src/stores/auth'

const personalProfile = {
  display_name: 'Alex',
  gender: 'non_binary',
  birth_date: '1990-04-12',
  height_cm: 172.5,
  diet_type: 'pescetarian',
  nutrition_goal: 'balanced_nutrition',
  health_notes: 'Prefers evening meals.',
  intolerances: 'Hazelnuts',
} as const

function mockProfileApi() {
  apiMock.mockImplementation((path: string, options?: RequestInit) => {
    if (path === '/settings/personal-profile' && options?.method === 'PUT') {
      return Promise.resolve(JSON.parse(String(options.body)))
    }
    if (path === '/settings/profile') {
      return Promise.resolve({ ...useAuthStore().user, preferred_weight_unit: 'kg' })
    }
    return Promise.resolve({ ...personalProfile })
  })
}

describe('AccountPersonalDataView', () => {
  beforeEach(() => {
    apiMock.mockReset()
    setActivePinia(createPinia())
    useAuthStore().user = {
      id: 'user-1',
      username: 'alex',
      language: 'de',
      timezone: 'Europe/Berlin',
      week_starts_on: 0,
      raw_payload_retention_days: 30,
      is_admin: false,
      is_active: true,
      deactivated_at: null,
    }
    setLocale(DEFAULT_LOCALE)
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it('loads all personal fields, exposes exact enums, and fully replaces empty values with null', async () => {
    mockProfileApi()
    const wrapper = mount(AccountPersonalDataView)
    await flushPromises()

    expect(wrapper.find('input[name="display_name"]').element).toBeTruthy()
    expect(wrapper.find('select[name="gender"]').element).toBeTruthy()
    expect(wrapper.find('input[name="birth_date"]').element).toBeTruthy()
    expect(wrapper.find('input[name="height_cm"]').element).toBeTruthy()
    expect(wrapper.find('select[name="diet_type"]').element).toBeTruthy()
    expect(wrapper.find('select[name="nutrition_goal"]').element).toBeTruthy()
    const introduction = wrapper.get('.account-form-card > p')
    const form = wrapper.get('form.account-form-grid')
    expect(introduction.element.nextElementSibling).toBe(form.element)
    expect(wrapper.find('textarea[name="health_notes"]').element).toBeTruthy()
    expect(wrapper.findAll('form > .field, form > label.field').map((field) => field.find('label, span').text())).toEqual([
      'Name', 'Geschlecht', 'Geburtsdatum', 'Größe (cm)', 'Ernährungsweise',
      'Ernährungsziel', 'Unverträglichkeiten', 'Gesundheitliche Hinweise',
    ])
    expect(wrapper.get('input[name="display_name"]').attributes('placeholder')).toBe('Wie soll CaloGraph dich ansprechen?')
    expect(wrapper.get('textarea[name="intolerances"]').attributes('placeholder')).toBe('z. B. Laktose, Gluten oder Nüsse')
    expect(wrapper.get('textarea[name="health_notes"]').attributes('placeholder')).toBe(
      'z. B. Medikamente oder gesundheitliche Besonderheiten, die bei Auswertungen berücksichtigt werden sollen',
    )
    expect(wrapper.findAll('form > label.field small')).toHaveLength(1)
    expect(wrapper.find('.date-input-picker-button svg').exists()).toBe(true)


    expect(wrapper.findAll<HTMLSelectElement>('select[name="gender"] option').map((option) => option.element.value)).toEqual([
      '', 'female', 'male', 'non_binary',
    ])
    expect(wrapper.findAll<HTMLSelectElement>('select[name="gender"] option').map((option) => option.text())).toEqual([
      'Nicht angegeben', 'Weiblich', 'Männlich', 'Nicht-binär',
    ])
    expect(wrapper.findAll<HTMLSelectElement>('select[name="diet_type"] option').map((option) => option.element.value)).toEqual([
      '', 'no_special_diet', 'pescetarian', 'vegetarian', 'vegan',
    ])
    expect(wrapper.findAll<HTMLSelectElement>('select[name="diet_type"] option').map((option) => option.text())).toEqual([
      'Nicht angegeben', 'Standard (mit Fleisch)', 'Pescetarisch', 'Vegetarisch', 'Vegan',
    ])
    expect(wrapper.findAll<HTMLSelectElement>('select[name="nutrition_goal"] option').map((option) => option.element.value)).toEqual([
      '', 'lose_weight', 'maintain_weight', 'gain_weight', 'build_muscle', 'balanced_nutrition',
    ])
    expect(wrapper.findAll<HTMLSelectElement>('select[name="nutrition_goal"] option').map((option) => option.text())).toEqual([
      'Nicht angegeben', 'Abnehmen', 'Gewicht halten', 'Zunehmen', 'Muskelaufbau', 'Ausgewogener ernähren',
    ])

    await wrapper.get('select[name="nutrition_goal"]').setValue('build_muscle')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(apiMock).toHaveBeenLastCalledWith('/settings/personal-profile', {
      method: 'PUT',
      body: JSON.stringify({ ...personalProfile, nutrition_goal: 'build_muscle' }),
    })
    expect(wrapper.get<HTMLSelectElement>('select[name="nutrition_goal"]').element.value).toBe('build_muscle')
    expect(wrapper.text()).toContain('Persönliche Daten gespeichert.')

    await wrapper.get('input[name="display_name"]').setValue('   ')
    await wrapper.get('select[name="gender"]').setValue('')
    await wrapper.get('input[name="birth_date"]').setValue('')
    await wrapper.get('input[name="height_cm"]').setValue('')
    await wrapper.get('select[name="diet_type"]').setValue('')
    await wrapper.get('select[name="nutrition_goal"]').setValue('')
    await wrapper.get('textarea[name="health_notes"]').setValue('   ')
    await wrapper.get('textarea[name="intolerances"]').setValue('   ')
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    expect(apiMock).toHaveBeenLastCalledWith('/settings/personal-profile', {
      method: 'PUT',
      body: JSON.stringify({
        display_name: null,
        gender: null,
        birth_date: null,
        height_cm: null,
        diet_type: null,
        nutrition_goal: null,
        health_notes: null,
        intolerances: null,
      }),
    })
    wrapper.unmount()
  })

  it('localizes nutrition goals in English', async () => {
    mockProfileApi()
    useAuthStore().user = { ...useAuthStore().user!, language: 'en' }
    setLocale('en')
    const wrapper = mount(AccountPersonalDataView)
    await flushPromises()

    expect(wrapper.findAll<HTMLSelectElement>('select[name="nutrition_goal"] option').map((option) => option.text())).toEqual([
      'Not specified', 'Lose weight', 'Maintain weight', 'Gain weight', 'Build muscle', 'Eat a balanced diet',
    ])
    expect(wrapper.get('[data-testid="nutrition-goal-help-trigger"]').attributes('aria-label')).toBe('Nutrition goal information')
    expect(wrapper.get('[data-testid="nutrition-goal-help-tooltip"]').text()).toContain('only when you allow profile data')
    wrapper.unmount()
  })

  it('keeps goal information visible while focused and supports click, Escape and outside dismissal', async () => {
    mockProfileApi()
    const wrapper = mount(AccountPersonalDataView, { attachTo: document.body })
    await flushPromises()
    const trigger = wrapper.get<HTMLButtonElement>('[data-testid="nutrition-goal-help-trigger"]')
    const tooltip = wrapper.get('[role="tooltip"]')
    const region = wrapper.get('#nutrition-goal-help-region')
    try {
      expect(tooltip.isVisible()).toBe(false)
      trigger.element.focus()
      await wrapper.vm.$nextTick()
      expect(tooltip.isVisible()).toBe(true)
      expect(trigger.attributes('aria-expanded')).toBe('true')

      await region.trigger('pointerleave')
      expect(tooltip.isVisible()).toBe(true)
      wrapper.get<HTMLSelectElement>('select[name="nutrition_goal"]').element.focus()
      await wrapper.vm.$nextTick()
      expect(tooltip.isVisible()).toBe(false)

      await trigger.trigger('click')
      expect(tooltip.isVisible()).toBe(true)
      await trigger.trigger('click')
      expect(tooltip.isVisible()).toBe(false)
      await trigger.trigger('click')
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
      await wrapper.vm.$nextTick()
      expect(tooltip.isVisible()).toBe(false)

      await trigger.trigger('click')
      tooltip.element.dispatchEvent(new Event('pointerdown', { bubbles: true }))
      await wrapper.vm.$nextTick()
      expect(tooltip.isVisible()).toBe(true)
      document.body.dispatchEvent(new Event('pointerdown', { bubbles: true }))
      await wrapper.vm.$nextTick()
      expect(tooltip.isVisible()).toBe(false)
      expect(apiMock.mock.calls.some(([, options]) => options?.method === 'PUT')).toBe(false)
    } finally {
      wrapper.unmount()
    }
  })

  it('delays hover information and cancels pending hover on leave or unmount', async () => {
    mockProfileApi()
    const wrapper = mount(AccountPersonalDataView, { attachTo: document.body })
    await flushPromises()
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const trigger = wrapper.get('[data-testid="nutrition-goal-help-trigger"]')
    const tooltip = wrapper.get('[role="tooltip"]')
    try {
      await trigger.trigger('mouseenter')
      await vi.advanceTimersByTimeAsync(249)
      expect(tooltip.isVisible()).toBe(false)
      await vi.advanceTimersByTimeAsync(1)
      expect(tooltip.isVisible()).toBe(true)
      await wrapper.get('#nutrition-goal-help-region').trigger('pointerleave')
      expect(tooltip.isVisible()).toBe(false)

      await trigger.trigger('mouseenter')
      await wrapper.get('#nutrition-goal-help-region').trigger('pointerleave')
      await vi.advanceTimersByTimeAsync(300)
      expect(tooltip.isVisible()).toBe(false)
      await trigger.trigger('mouseenter')
    } finally {
      wrapper.unmount()
    }
    expect(vi.getTimerCount()).toBe(0)
  })

  it('maps persisted legacy profile values to not specified and clears them on save', async () => {
    apiMock.mockImplementation((path: string, options?: RequestInit) => {
      if (path === '/settings/personal-profile' && options?.method === 'PUT') {
        return Promise.resolve(JSON.parse(String(options.body)))
      }
      if (path === '/settings/profile') {
        return Promise.resolve({ ...useAuthStore().user, preferred_weight_unit: 'kg' })
      }
      return Promise.resolve({
        ...personalProfile,
        gender: 'other',
        diet_type: 'prefer_not_to_say',
      })
    })

    const wrapper = mount(AccountPersonalDataView)
    await flushPromises()
    expect(wrapper.get<HTMLSelectElement>('select[name="gender"]').element.value).toBe('')
    expect(wrapper.get<HTMLSelectElement>('select[name="diet_type"]').element.value).toBe('')

    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(apiMock).toHaveBeenLastCalledWith('/settings/personal-profile', {
      method: 'PUT',
      body: JSON.stringify({
        ...personalProfile,
        gender: null,
        diet_type: null,
      }),
    })
    wrapper.unmount()
  })

  it('sets browser constraints for birthday and height and rejects invalid values before PUT', async () => {
    mockProfileApi()
    const wrapper = mount(AccountPersonalDataView)
    await flushPromises()

    const birthday = wrapper.get<HTMLInputElement>('input[name="birth_date"]')
    const height = wrapper.get<HTMLInputElement>('input[name="height_cm"]')
    expect(birthday.attributes('max')).toBe(isoDateInTimeZone('Europe/Berlin'))
    expect(height.attributes('min')).toBe('0.01')
    expect(height.attributes('max')).toBe('300')

    await birthday.setValue('31.12.2999')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.text()).toContain('Das Geburtsdatum darf nicht in der Zukunft liegen.')

    await birthday.setValue('12.04.1990')
    await height.setValue('0')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.text()).toContain('Die Größe muss über 0 und darf höchstens 300 cm sein.')

    await height.setValue('301')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(apiMock.mock.calls.filter(([path]) => path === '/settings/personal-profile').length).toBe(1)
    wrapper.unmount()
  })

  it('uses the account timezone and refreshes the birthday boundary after midnight', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-01-01T10:59:30Z'))
    useAuthStore().user = { ...useAuthStore().user!, timezone: 'Pacific/Auckland' }
    mockProfileApi()

    const wrapper = mount(AccountPersonalDataView)
    await flushPromises()
    const birthday = wrapper.get<HTMLInputElement>('input[name="birth_date"]')
    expect(birthday.attributes('max')).toBe('2026-01-01')

    await vi.advanceTimersByTimeAsync(60_000)
    expect(birthday.attributes('max')).toBe('2026-01-02')

    wrapper.unmount()
  })
  it('localizes API failures without leaking details and supports retry', async () => {
    const secret = new ApiErrorMock('database password leaked')
    let failed = true
    apiMock.mockImplementation((path: string) => {
      if (path === '/settings/personal-profile' && failed) {
        failed = false
        return Promise.reject(secret)
      }
      if (path === '/settings/profile') {
        return Promise.resolve({ ...useAuthStore().user, preferred_weight_unit: 'kg' })
      }
      return Promise.resolve({ ...personalProfile })
    })

    const wrapper = mount(AccountPersonalDataView)
    await flushPromises()
    expect(wrapper.get('[role="alert"] p').text()).toBe('The request could not be processed.')
    expect(wrapper.text()).not.toContain('database password leaked')
    expect(wrapper.get('button').text()).toBe('Erneut versuchen')

    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.get('input[name="display_name"]').element).toBeTruthy()
    expect(apiMock.mock.calls.filter(([path]) => path === '/settings/personal-profile').length).toBe(2)
    wrapper.unmount()
  })

  it('disables all personal controls while a replacement is pending', async () => {
    let resolveSave!: (value: typeof personalProfile) => void
    mockProfileApi()
    apiMock.mockImplementation((path: string, options?: RequestInit) => {
      if (path === '/settings/personal-profile' && options?.method === 'PUT') {
        return new Promise<typeof personalProfile>((resolve) => { resolveSave = resolve })
      }
      if (path === '/settings/profile') {
        return Promise.resolve({ ...useAuthStore().user, preferred_weight_unit: 'kg' })
      }
      return Promise.resolve({ ...personalProfile })
    })

    const wrapper = mount(AccountPersonalDataView)
    await flushPromises()
    const submit = wrapper.get<HTMLButtonElement>('button[type="submit"]')
    const pending = wrapper.get('form').trigger('submit')
    await Promise.resolve()
    expect(submit.element.disabled).toBe(true)
    expect(wrapper.findAll('input, select, textarea').every((control) => (control.element as HTMLInputElement).disabled)).toBe(true)

    resolveSave(personalProfile)
    await pending
    await flushPromises()
    expect(submit.element.disabled).toBe(false)
    expect(wrapper.text()).toContain('Persönliche Daten gespeichert.')
    wrapper.unmount()
  })

  it('keeps a successful profile save when achievement reconciliation fails', async () => {
    const auth = useAuthStore()
    auth.onboardingStatus = {
      mode: 'legacy',
      required: false,
      completed: true,
      current_step: 'completed',
    }
    apiMock.mockImplementation((path: string, options?: RequestInit) => {
      if (path === '/settings/personal-profile' && options?.method === 'PUT') {
        return Promise.resolve(JSON.parse(String(options.body)))
      }
      if (path === '/achievements/reconcile') {
        return Promise.reject(new Error('reconcile unavailable'))
      }
      if (path === '/settings/profile') {
        return Promise.resolve({ ...useAuthStore().user, preferred_weight_unit: 'kg' })
      }
      return Promise.resolve({ ...personalProfile })
    })

    const wrapper = mount(AccountPersonalDataView)
    await flushPromises()
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    expect(wrapper.text()).toContain('Persönliche Daten gespeichert.')
    expect(apiMock.mock.calls.some(([path]) => path === '/achievements/reconcile')).toBe(true)
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows imperial height fields from the persisted unit system and saves canonical centimeters', async () => {
    apiMock.mockImplementation((path: string, options?: RequestInit) => {
      if (path === '/settings/personal-profile' && options?.method === 'PUT') {
        return Promise.resolve(JSON.parse(String(options.body)))
      }
      if (path === '/settings/profile') {
        return Promise.resolve({ ...useAuthStore().user, preferred_weight_unit: 'lb' })
      }
      return Promise.resolve({ ...personalProfile, height_cm: 172.72 })
    })

    const wrapper = mount(AccountPersonalDataView)
    await flushPromises()

    expect(wrapper.find('input[name="height_cm"]').exists()).toBe(false)
    expect(wrapper.get<HTMLInputElement>('input[name="height_feet"]').element.value).toBe('5')
    expect(wrapper.get<HTMLInputElement>('input[name="height_inches"]').element.value).toBe('8')
    expect(wrapper.get('.height-imperial-fields legend').text()).toBe('Größe')
    expect(wrapper.text()).toContain('Fuß')
    expect(wrapper.text()).toContain('Zoll')

    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(apiMock).toHaveBeenLastCalledWith('/settings/personal-profile', {
      method: 'PUT',
      body: JSON.stringify({ ...personalProfile, height_cm: 172.72 }),
    })

    await wrapper.get('input[name="height_feet"]').setValue('6')
    await wrapper.get('input[name="height_inches"]').setValue('0')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(apiMock).toHaveBeenLastCalledWith('/settings/personal-profile', {
      method: 'PUT',
      body: JSON.stringify({ ...personalProfile, height_cm: 182.88 }),
    })
    wrapper.unmount()
  })
})
