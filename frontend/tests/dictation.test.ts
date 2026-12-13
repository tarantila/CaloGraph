import { mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { useDictation } from '../src/composables/useDictation'

interface ResultEvent { resultIndex: number; results: Array<{ isFinal: boolean; 0: { transcript: string } }> }
class FakeRecognition {
  static instances: FakeRecognition[] = []
  lang = ''
  continuous = false
  interimResults = false
  onresult: ((event: ResultEvent) => void) | null = null
  onerror: ((event: { error: string }) => void) | null = null
  onend: (() => void) | null = null
  start = vi.fn()
  stop = vi.fn()
  abort = vi.fn()
  constructor() { FakeRecognition.instances.push(this) }
}

function makeHarness(update = vi.fn()) {
  const Harness = defineComponent({
    setup() { return useDictation(update) },
    template: '<div />',
  })
  return { wrapper: mount(Harness), update }
}

afterEach(() => {
  FakeRecognition.instances = []
  vi.unstubAllGlobals()
  delete (document as Document & { permissionsPolicy?: unknown }).permissionsPolicy
})

describe('useDictation', () => {
  it('requires a secure browser speech implementation and reports unsupported use', () => {
    vi.stubGlobal('isSecureContext', false)
    vi.stubGlobal('SpeechRecognition', FakeRecognition)
    const { wrapper } = makeHarness()
    expect(wrapper.vm.available).toBe(false)
    wrapper.vm.start('', 'en')
    expect(wrapper.vm.failure).toBe('unsupported')
    expect(FakeRecognition.instances).toHaveLength(0)
    wrapper.unmount()
  })

  it('starts in the selected language, appends recognized words, and aborts on stop', () => {
    vi.stubGlobal('isSecureContext', true)
    vi.stubGlobal('SpeechRecognition', FakeRecognition)
    const { wrapper, update } = makeHarness()
    wrapper.vm.start('Hello', 'de')
    const recognition = FakeRecognition.instances[0]!
    expect(recognition.lang).toBe('de-DE')
    expect(recognition.start).toHaveBeenCalledOnce()
    expect(wrapper.vm.recording).toBe(true)
    recognition.onresult?.({ resultIndex: 0, results: [{ isFinal: true, 0: { transcript: 'Welt' } }] })
    expect(update).toHaveBeenCalledWith('Hello Welt')
    wrapper.vm.stop()
    expect(recognition.abort).toHaveBeenCalledOnce()
    expect(wrapper.vm.recording).toBe(false)
    wrapper.unmount()
  })

  it('ignores late recognition events after stop', () => {
    vi.stubGlobal('isSecureContext', true)
    vi.stubGlobal('SpeechRecognition', FakeRecognition)
    const { wrapper, update } = makeHarness()
    wrapper.vm.start('', 'en')
    const recognition = FakeRecognition.instances[0]!
    const lateResult = recognition.onresult
    wrapper.vm.stop()
    lateResult?.({ resultIndex: 0, results: [{ isFinal: true, 0: { transcript: 'late text' } }] })
    expect(update).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('finishes gracefully, accepts a final result before end, and shares concurrent finish requests', async () => {
    vi.stubGlobal('isSecureContext', true)
    vi.stubGlobal('SpeechRecognition', FakeRecognition)
    const { wrapper, update } = makeHarness()
    wrapper.vm.start('', 'en')
    const recognition = FakeRecognition.instances[0]!
    const first = wrapper.vm.finish()
    expect(wrapper.vm.finishing).toBe(true)
    expect(recognition.stop).toHaveBeenCalledOnce()
    expect(recognition.abort).not.toHaveBeenCalled()
    expect(wrapper.vm.finish()).toBe(first)
    recognition.onresult?.({ resultIndex: 0, results: [{ isFinal: true, 0: { transcript: 'last words' } }] })
    recognition.onend?.()
    await expect(first).resolves.toBe(true)
    expect(update).toHaveBeenCalledWith('last words')
    expect(wrapper.vm.recording).toBe(false)
    expect(wrapper.vm.finishing).toBe(false)
    wrapper.unmount()
  })

  it.each(['end', 'error'] as const)('settles finish even when stop reports %s synchronously', async mode => {
    vi.stubGlobal('isSecureContext', true)
    class ImmediateStop extends FakeRecognition {
      stop = vi.fn(() => {
        if (mode === 'error') throw new Error('synthetic private detail')
        this.onresult?.({ resultIndex: 0, results: [{ isFinal: true, 0: { transcript: 'final words' } }] })
        this.onend?.()
      })
    }
    vi.stubGlobal('SpeechRecognition', ImmediateStop)
    const { wrapper, update } = makeHarness()
    wrapper.vm.start('', 'en')
    const completion = wrapper.vm.finish()
    expect(completion).toBeInstanceOf(Promise)
    await expect(completion).resolves.toBe(mode === 'end')
    expect(wrapper.vm.recording).toBe(false)
    expect(wrapper.vm.finishing).toBe(false)
    if (mode === 'end') expect(update).toHaveBeenCalledWith('final words')
    else expect(wrapper.vm.failure).toBe('unavailable')
    wrapper.unmount()
  })

  it('resolves finish as false on recognition error, timeout, abort, and unmount', async () => {
    vi.stubGlobal('isSecureContext', true)
    vi.stubGlobal('SpeechRecognition', FakeRecognition)
    const errorHarness = makeHarness()
    errorHarness.wrapper.vm.start('', 'en')
    const errorRecognition = FakeRecognition.instances[0]!
    const errored = errorHarness.wrapper.vm.finish()
    errorRecognition.onerror?.({ error: 'network' })
    await expect(errored).resolves.toBe(false)
    errorHarness.wrapper.unmount()

    vi.useFakeTimers()
    const timeoutHarness = makeHarness()
    timeoutHarness.wrapper.vm.start('', 'en')
    const timedOut = timeoutHarness.wrapper.vm.finish()
    await vi.advanceTimersByTimeAsync(3000)
    await expect(timedOut).resolves.toBe(false)
    expect(timeoutHarness.wrapper.vm.failure).toBe('finishTimeout')
    timeoutHarness.wrapper.unmount()
    vi.useRealTimers()

    const abortedHarness = makeHarness()
    abortedHarness.wrapper.vm.start('', 'en')
    const aborted = abortedHarness.wrapper.vm.finish()
    abortedHarness.wrapper.vm.stop()
    await expect(aborted).resolves.toBe(false)
    abortedHarness.wrapper.unmount()

    const unmountedHarness = makeHarness()
    unmountedHarness.wrapper.vm.start('', 'en')
    const unmounted = unmountedHarness.wrapper.vm.finish()
    unmountedHarness.wrapper.unmount()
    await expect(unmounted).resolves.toBe(false)
  })

  it('reports a blocked microphone policy before constructing recognition', () => {
    vi.stubGlobal('isSecureContext', true)
    vi.stubGlobal('SpeechRecognition', FakeRecognition)
    Object.defineProperty(document, 'permissionsPolicy', {
      configurable: true,
      value: { allowsFeature: (feature: string) => feature !== 'microphone' },
    })
    const { wrapper } = makeHarness()
    wrapper.vm.start('', 'en')
    expect(wrapper.vm.failure).toBe('policy')
    expect(FakeRecognition.instances).toHaveLength(0)
    wrapper.unmount()
  })

  it.each([
    ['not-allowed', 'permission'],
    ['audio-capture', 'device'],
    ['service-not-allowed', 'service'],
    ['network', 'network'],
    ['no-speech', 'noSpeech'],
    ['unexpected', 'unavailable'],
    ['constructor', 'unavailable'],
  ])('classifies the %s recognition error', (error, failure) => {
    vi.stubGlobal('isSecureContext', true)
    vi.stubGlobal('SpeechRecognition', FakeRecognition)
    const { wrapper } = makeHarness()
    wrapper.vm.start('', 'en')
    FakeRecognition.instances[0]!.onerror?.({ error })
    expect(wrapper.vm.failure).toBe(failure)
    expect(wrapper.vm.recording).toBe(false)
    wrapper.unmount()
  })

  it('contains recognition constructor and start failures', () => {
    vi.stubGlobal('isSecureContext', true)
    class ThrowingRecognition { constructor() { throw new Error('private detail') } }
    vi.stubGlobal('SpeechRecognition', ThrowingRecognition)
    const { wrapper } = makeHarness()
    expect(() => wrapper.vm.start('', 'en')).not.toThrow()
    expect(wrapper.vm.failure).toBe('unavailable')
    wrapper.unmount()

    class ThrowingStart extends FakeRecognition { start = vi.fn(() => { throw new Error('private detail') }) }
    vi.stubGlobal('SpeechRecognition', ThrowingStart)
    const next = makeHarness()
    expect(() => next.wrapper.vm.start('', 'en')).not.toThrow()
    expect(next.wrapper.vm.failure).toBe('unavailable')
    expect(next.wrapper.vm.recording).toBe(false)
    next.wrapper.unmount()
  })

  it.each([
    ['NotAllowedError', 'permission'],
    ['NotReadableError', 'device'],
  ])('classifies a synchronous %s failure without exposing details', (name, failure) => {
    vi.stubGlobal('isSecureContext', true)
    class ThrowingStart extends FakeRecognition {
      start = vi.fn(() => { throw new DOMException('synthetic private detail', name) })
    }
    vi.stubGlobal('SpeechRecognition', ThrowingStart)
    const { wrapper, update } = makeHarness()
    expect(() => wrapper.vm.start('', 'de')).not.toThrow()
    expect(wrapper.vm.failure).toBe(failure)
    expect(wrapper.vm.recording).toBe(false)
    expect(update).not.toHaveBeenCalled()
    wrapper.unmount()
  })
})
