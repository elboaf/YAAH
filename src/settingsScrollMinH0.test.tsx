// #952: the settings middle column must carry min-h-0 — a flex column item
// floors at its content height (min-height:auto), so without the class the
// column and its scroll child grow past the page and nothing scrolls.
// jsdom does no layout, so this only guards the class string; the real gate
// is the browser probe. Run: npx vitest run src/settingsScrollMinH0.test.tsx
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render } from '@testing-library/react'

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    getConfig: vi.fn(() => Promise.resolve({ providers: {}, active_provider: '' })),
    updateConfig: vi.fn(() => Promise.resolve({ ok: true })),
    listAvailableModels: vi.fn(() => Promise.resolve({ providers: {}, active_provider: '' })),
    getProviders: vi.fn(() => Promise.resolve({})),
    transcribeStatus: vi.fn(() => Promise.resolve({ local_available: false, local_model: null })),
    ttsStatus: vi.fn(() => Promise.resolve({ model_available: false, downloading: false })),
  }
})

import { SettingsView } from './SettingsView'

afterEach(() => cleanup())

describe('settings scroll column keeps min-h-0 (#952)', () => {
  it('the middle column and its scroll child carry min-h-0', () => {
    const { container } = render(<SettingsView onClose={() => {}} />)
    const column = container.querySelector('div.flex.min-h-0.min-w-0.flex-1.flex-col')
    expect(column).toBeTruthy()
    const scroll = column!.querySelector('div.min-h-0.flex-1.overflow-y-auto')
    expect(scroll).toBeTruthy()
  })
})
