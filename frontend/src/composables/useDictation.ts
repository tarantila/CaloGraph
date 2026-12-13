import { computed, onBeforeUnmount, ref } from 'vue'

interface SpeechResult { isFinal: boolean; 0: { transcript: string } }
interface SpeechEvent { resultIndex: number; results: { length: number; [index: number]: SpeechResult } }
interface Recognition {
  lang: string; continuous: boolean; interimResults: boolean
  onresult: ((event: SpeechEvent) => void) | null
  onerror: ((event: { error: string }) => void) | null
  onend: (() => void) | null
  start(): void; stop(): void; abort(): void
}
type RecognitionConstructor = new () => Recognition
type DictationFailure = 'unsupported' | 'policy' | 'permission' | 'device' | 'service' | 'network' | 'noSpeech' | 'unavailable' | 'finishTimeout'

interface FeaturePolicy {
  allowsFeature(feature: string): boolean
}

function recognitionFailure(code: string): DictationFailure {
  switch (code) {
    case 'not-allowed': case 'NotAllowedError': case 'SecurityError': return 'permission'
    case 'audio-capture': case 'NotFoundError': case 'NotReadableError': return 'device'
    case 'service-not-allowed': return 'service'
    case 'network': case 'NetworkError': return 'network'
    case 'no-speech': return 'noSpeech'
    default: return 'unavailable'
  }
}

function thrownFailure(error: unknown): DictationFailure {
  return error instanceof DOMException ? recognitionFailure(error.name) : 'unavailable'
}

function microphonePolicyAllows(): boolean {
  const documentWithPolicy = document as Document & {
    permissionsPolicy?: FeaturePolicy
    featurePolicy?: FeaturePolicy
  }
  const policy = documentWithPolicy.permissionsPolicy ?? documentWithPolicy.featurePolicy
  return !policy || policy.allowsFeature('microphone')
}

function constructor(): RecognitionConstructor | undefined {
  const surface = window as Window & { SpeechRecognition?: RecognitionConstructor; webkitSpeechRecognition?: RecognitionConstructor }
  return surface.SpeechRecognition ?? surface.webkitSpeechRecognition
}

/** Browser-managed speech recognition; audio never enters CaloGraph's backend. */
export function useDictation(update: (text: string) => void) {
  const recording = ref(false)
  const finishing = ref(false)
  const failure = ref<DictationFailure | ''>('')
  const available = computed(() => window.isSecureContext && Boolean(constructor()))
  let recognition: Recognition | null = null
  let epoch = 0
  let finishTimer: ReturnType<typeof setTimeout> | undefined
  let finishResolve: ((finished: boolean) => void) | null = null
  let finishPromise: Promise<boolean> | null = null
  function resolveFinish(result: boolean): void {
    if (!finishResolve) return
    const resolve = finishResolve
    finishResolve = null
    if (finishTimer !== undefined) clearTimeout(finishTimer)
    finishTimer = undefined
    finishing.value = false
    finishPromise = null
    resolve(result)
  }
  function stop(): void {
    epoch++
    resolveFinish(false)
    finishing.value = false
    if (recognition) {
      recognition.onresult = null; recognition.onerror = null; recognition.onend = null
      try { recognition.abort() } catch { /* Recognition may already have ended. */ }
      recognition = null
    }
    recording.value = false
  }
  function finish(): Promise<boolean> {
    if (finishPromise) return finishPromise
    if (!recognition || !recording.value) return Promise.resolve(false)
    const instance = recognition
    const token = epoch
    finishing.value = true
    const completion = new Promise<boolean>(resolve => { finishResolve = resolve })
    finishPromise = completion
    finishTimer = setTimeout(() => {
      if (token !== epoch) return
      failure.value = 'finishTimeout'
      stop()
    }, 3000)
    try { instance.stop() }
    catch (error) {
      failure.value = thrownFailure(error)
      stop()
    }
    return completion
  }
  function start(initial: string, language: string): void {
    stop(); failure.value = ''
    const Factory = constructor()
    if (!available.value || !Factory) { failure.value = 'unsupported'; return }
    if (!microphonePolicyAllows()) { failure.value = 'policy'; return }
    const token = epoch
    let instance: Recognition
    try { instance = new Factory() }
    catch (error) { failure.value = thrownFailure(error); return }
    recognition = instance
    instance.lang = language === 'de' ? 'de-DE' : 'en-US'
    instance.continuous = true; instance.interimResults = true
    instance.onresult = event => {
      if (token !== epoch) return
      let text = ''
      for (let index = 0; index < event.results.length; index++) text += event.results[index]![0].transcript + ' '
      update((initial.trimEnd() + (initial.trim() ? ' ' : '') + text.trim()).slice(0, 8000))
    }
    instance.onerror = event => {
      if (token !== epoch) return
      failure.value = recognitionFailure(event.error)
      resolveFinish(false)
      stop()
    }
    instance.onend = () => {
      if (token !== epoch) return
      resolveFinish(true)
      recognition = null
      recording.value = false
      finishing.value = false
      epoch++
    }
    try { instance.start(); recording.value = true }
    catch (error) { failure.value = thrownFailure(error); stop() }
  }
  onBeforeUnmount(stop)
  return { recording, finishing, available, failure, start, finish, stop }
}
