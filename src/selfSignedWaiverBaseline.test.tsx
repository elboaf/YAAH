// #1257 review (CodeRabbit): the "saved waiver covers a different API base
// URL" hint baselined on the EFFECTIVE url (p.api_base), so an INACTIVE
// provider that loads with api_base=B, self_signed_api_base=A and the grant
// on showed no warning - and saving re-approved B silently. load_config
// clears only the ACTIVE provider's stale grant, so this state is real.
// The baseline is now the approved binding itself; a grant with NO binding
// record counts as unapproved (never approved for any endpoint).
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const configState = vi.hoisted(() => ({ current: {} as Record<string, unknown> }))

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    getConfig: vi.fn(() => Promise.resolve(configState.current)),
    updateConfig: vi.fn(() => Promise.resolve({ ok: true })),
    listAvailableModels: vi.fn(() => Promise.resolve({ providers: {} })),
    getProviders: vi.fn(() => Promise.resolve({})),
    transcribeStatus: vi.fn(() => Promise.resolve({ local_available: false })),
    ttsStatus: vi.fn(() => Promise.resolve({ engine: 'local', available: false })),
    getResolvedContextWindow: vi.fn(() => Promise.resolve({ context_window: 100000 })),
  }
})

import { SettingsView } from './SettingsView'

afterEach(() => cleanup())

const warningText = /saved waiver covers a different API base URL/i

const BASE_CFG = {
  active_provider: '',
  api_base: '',
  api_key: '',
  model: '',
  ui_scale: 1,
  voice: { engine: 'local', cloud_endpoint: '', cloud_api_key: '', cloud_model: '',
    ptt_hotkey: '', say_emissions: true, say_in_chat: true, say_persona: 'neutral',
    tts_engine: 'local', tts_endpoint: '', tts_api_key: '', tts_model: 'kokoro',
    tts_voice: 'af_heart', tts_speed: 1, sounds_enabled: true },
}

function withProviders(providers: Record<string, unknown>, active: string) {
  configState.current = {
    ...BASE_CFG,
    providers,
    active_provider: active,
    api_base: (providers[active] as { api_base?: string } | undefined)?.api_base ?? '',
  }
}

// Provider fields render behind a collapsed summary row; open it first.
async function openProvider(name: string) {
  const toggle = await screen.findByRole('button', { name: new RegExp(`Toggle ${name} settings`) })
  fireEvent.click(toggle)
  await waitFor(() =>
    expect(screen.getByLabelText(new RegExp(`Allow self-signed certificate for ${name}`))).toBeTruthy(),
  )
}

describe('self-signed waiver warning baseline (#1257 review)', () => {
  it('warns when an inactive provider holds a stale binding', async () => {
    // Inactive provider: api_base B, binding A, grant retained.
    withProviders(
      {
        other: {
          api_base: 'https://b.local/v1',
          model: 'm',
          api_key: 'set',
          allow_self_signed: true,
          self_signed_api_base: 'https://a.local/v1',
        },
      },
      'other',
    )
    render(<SettingsView onClose={() => {}} />)
    await openProvider('other')
    expect(screen.getByText(warningText)).toBeTruthy()
  })

  it('warns when a grant has no binding record at all', async () => {
    withProviders(
      {
        lan: {
          api_base: 'https://b.local/v1',
          model: 'm',
          api_key: 'set',
          allow_self_signed: true,
          // no self_signed_api_base: never approved for any endpoint
        },
      },
      'lan',
    )
    render(<SettingsView onClose={() => {}} />)
    await openProvider('lan')
    expect(screen.getByText(warningText)).toBeTruthy()
  })

  it('stays silent when the grant covers the current URL', async () => {
    withProviders(
      {
        lan: {
          api_base: 'https://b.local/v1',
          model: 'm',
          api_key: 'set',
          allow_self_signed: true,
          self_signed_api_base: 'https://b.local/v1',
        },
      },
      'lan',
    )
    render(<SettingsView onClose={() => {}} />)
    await openProvider('lan')
    expect(screen.queryByText(warningText)).toBeNull()
  })
})
