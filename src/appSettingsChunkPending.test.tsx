// PR #1131 review round (#1111): while the lazy Settings chunk
// loads, the fallback used to be null — a blank pane with no way
// out (no Cancel, no Escape, nothing until SettingsView mounts).
//
// Scenario: the chunk is PENDING — the fallback must show a loading
// status and a "Back to chat" button that returns immediately,
// without waiting for the import.
//
// Scenario: the chunk is PENDING — the fallback must offer a way out.
//
// React.lazy caches its payload at the App module scope, and vitest does
// NOT re-evaluate vi.mock factories across vi.resetModules — so a second
// fresh App in the same file would reuse the FIRST test's already-settled
// lazy payload. Each scenario therefore runs in its own test FILE
// (appSettingsChunkPending.test.tsx, appSettingsChunkRejected.test.tsx)
// with a fresh module registry. A no-op catch is attached to the gate at
// creation so a rejection before React subscribes is never "unhandled"
// (vitest fails runs on those).
//
// Run: npx vitest run src/appSettingsChunkPending.test.tsx src/appSettingsChunkRejected.test.tsx
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, render, screen, waitFor } from '@testing-library/react'

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    getConfig: vi.fn(async () => ({})),
    getGitInfo: vi.fn(async () => ({ info: {} })),
    listAvailableModels: vi.fn(async () => ({ providers: {}, active_provider: '' })),
    ttsStatus: vi.fn(async () => ({ available: false, tts_enabled: false })),
    listAgents: vi.fn(async () => []),
    listWorkspaces: vi.fn(async () => []),
    getConversation: vi.fn(async () => { throw new Error('unused') }),
    getMessages: vi.fn(async () => []),
  }
})

// The shared gate: the SettingsView mock factory (evaluated once per file,
// on the first lazy render) awaits it. installGate builds a fresh pending
// gate per test; the no-op catch keeps vitest from seeing unhandled
// rejections while the gate is still pending at reject() time.
const holder = vi.hoisted(() => ({
  current: null as unknown as {
    gate: Promise<void>
    reject: (e: Error) => void
    resolve: () => void
  },
}))

function installGate() {
  let reject!: (e: Error) => void
  let resolve!: () => void
  const gate = new Promise<void>((res, rej) => {
    resolve = res
    reject = rej
  })
  void gate.catch(() => {})
  holder.current = { gate, reject, resolve }
  return holder.current
}

vi.mock('./SettingsView', async () => {
  await holder.current.gate
  return { SettingsView: () => <h1>Settings</h1> }
})

const openSettings = () =>
  act(() => window.dispatchEvent(new CustomEvent('settings-opened')))

describe('lazy Settings chunk: pending fallback (PR #1131 review round)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    // Same health-poll reload stub as settingsOpenEvent.test.tsx (#912).
    vi.stubGlobal('location', { ...location, reload: vi.fn() })
  })

  afterEach(() => {
    cleanup()
    vi.clearAllMocks()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    vi.resetModules()
  })

  const freshApp = async () => {
    installGate()
    const { default: App } = await import('./App')
    const { useAgent } = await import('./store')
    useAgent.setState({
      conversationId: null,
      statusByConv: {},
      finishedByConv: {},
      activeRemoteKey: null,
      messagesByConv: {},
      objectiveByConv: {},
      todosByConv: {},
      errorByConv: {},
    })
    return App
  }

  it('shows a loading fallback with a Back to chat button while the chunk loads', async () => {
    const App = await freshApp()
    render(<App />)
    openSettings()
    // The gated chunk is pending: the fallback replaces the old null.
    expect(await screen.findByRole('status')).toBeTruthy()
    expect(screen.getByText('Loading Settings…')).toBeTruthy()
    // Back to chat returns immediately — no import resolution needed.
    act(() => screen.getByRole('button', { name: 'Back to chat' }).click())
    await waitFor(() =>
      expect(screen.queryByText('Loading Settings…')).toBeNull(),
    )
    holder.current.resolve()
  })
})
