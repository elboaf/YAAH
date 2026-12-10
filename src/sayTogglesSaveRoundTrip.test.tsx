// #1010 — the spoken-briefing toggles were untoggleable in the REAL
// Settings page: the checkbox flipped in the DOM, then a re-render with a
// STALE ttsDraft clobbered it back. The card tests (sayTogglesSettings)
// passed because they mock the parent; the defect lived in how SettingsView
// wires the draft around the card. Root cause: every handler used a stale-
// closure spread — setTtsDraft({ ...ttsDraft, say_emissions: v }) — instead
// of a functional update. These tests mount the REAL SettingsView (mocked
// API layer, real component tree) and assert the persisted payload, so the
// wiring itself is under test, not a mock's idea of it.
//
// Negative control: with the pre-fix spread handlers restored, the "disable"
// test fails — the second click's spread replays the render-captured draft
// (say_emissions: true), and the saved payload keeps emissions ON.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    getConfig: vi.fn(() =>
      Promise.resolve({
        providers: {},
        active_provider: '',
        ui_scale: 1,
        voice: {
          engine: 'local',
          cloud_endpoint: '',
          cloud_api_key: '',
          cloud_model: '',
          ptt_hotkey: '',
          say_emissions: true,
          say_in_chat: true,
          say_persona: 'neutral',
          tts_engine: 'local',
          tts_endpoint: '',
          tts_api_key: '',
          tts_model: 'kokoro',
          tts_voice: 'af_heart',
          tts_speed: 1,
          sounds_enabled: true,
        },
      }),
    ),
    updateConfig: vi.fn(() => Promise.resolve({ ok: true })),
    listAvailableModels: vi.fn(() => Promise.resolve({ providers: {} })),
    getProviders: vi.fn(() => Promise.resolve({})),
    transcribeStatus: vi.fn(() => Promise.resolve({ local_available: true, local_model: 'x' })),
    ttsStatus: vi.fn(() =>
      Promise.resolve({
        engine: 'local',
        available: true,
        model_available: true,
        model: 'kokoro',
        model_bytes: 0,
        voices: [],
        default_voice: 'af_heart',
        tts_enabled: true,
        tts_voice: 'af_heart',
        tts_speed: 1,
        downloading: false,
      }),
    ),
    getResolvedContextWindow: vi.fn(() => Promise.resolve({ context_window: 100000 })),
  }
})

import { SettingsView } from './SettingsView'
import { updateConfig } from './api'

afterEach(() => cleanup())

const disableBox = () => screen.getByRole('checkbox', { name: /Disable <say> emissions/i })
const showBox = () => screen.getByRole('checkbox', { name: /Show <say> emissions in chat/i })
const personaPicker = () => screen.getByRole('combobox', { name: /Narrator persona/i })

const clickSave = () => {
  fireEvent.click(
    screen
      .getAllByRole('button', { name: /^Save$/ })
      .find((b) => b.className.includes('bg-blue-600'))!,
  )
}

const lastSavedVoice = async () => {
  await waitFor(() => expect(updateConfig).toHaveBeenCalled())
  const calls = (updateConfig as ReturnType<typeof vi.fn>).mock.calls
  return calls[calls.length - 1][0].voice as Record<string, unknown>
}

describe('#1010 spoken-briefing toggles commit through SettingsView', () => {
  it('keeps "Disable <say> emissions" checked after a real click and saves it', async () => {
    render(<SettingsView onClose={() => {}} />)
    await waitFor(() => expect(disableBox()).toBeTruthy())

    fireEvent.click(disableBox())
    // The card's DOM state must hold: React re-rendered, but the functional
    // update survived — no stale-spread clobber reverting the checkbox.
    expect(disableBox()).toBeChecked()
    // The card's contract: disabling emissions clears the in-chat option
    // and greys the rest of the card.
    expect(showBox()).not.toBeChecked()
    expect(showBox()).toBeDisabled()

    clickSave()
    const voice = await lastSavedVoice()
    expect(voice.say_emissions).toBe(false)
    expect(voice.say_in_chat).toBe(false)
  })

  it('saves an in-chat toggle flip (the stale-spread clobber path)', async () => {
    render(<SettingsView onClose={() => {}} />)
    await waitFor(() => expect(showBox()).toBeTruthy())
    // Hydrated with say_in_chat: true from the mocked config.
    expect(showBox()).toBeChecked()

    fireEvent.click(showBox())
    expect(showBox()).not.toBeChecked()

    clickSave()
    const voice = await lastSavedVoice()
    expect(voice.say_in_chat).toBe(false)
    // Untouched fields must ride along unchanged.
    expect(voice.say_emissions).toBe(true)
    expect(voice.say_persona).toBe('neutral')
  })

  it('commits a persona pick without dropping the say toggles', async () => {
    render(<SettingsView onClose={() => {}} />)
    await waitFor(() => expect(personaPicker()).toBeTruthy())

    fireEvent.change(personaPicker(), { target: { value: 'jester' } })
    expect(personaPicker()).toHaveValue('jester')

    clickSave()
    const voice = await lastSavedVoice()
    expect(voice.say_persona).toBe('jester')
    expect(voice.say_emissions).toBe(true)
    expect(voice.say_in_chat).toBe(true)
  })
})