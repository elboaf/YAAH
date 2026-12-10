// PR #1131 review round (#1111): a rejected lazy import (network
// error, or an update removed the asset) escapes Suspense and used
// to reach the ROOT ErrorBoundary — the whole tree unmounts.
//
// Scenario: the chunk load REJECTS — the failure must stay contained
// in the Settings surface (app shell stays mounted) and offer a
// reload: React caches the rejected lazy payload for the session,
// so "back" alone can never restore Settings.
//
// Scenario: the chunk load REJECTS — the failure must stay contained and
// offer a reload.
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

describe('lazy Settings chunk: rejected load containment (PR #1131 review round)', () => {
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

  it('contains a rejected chunk load and offers a reload instead of unmounting the app', async () => {
    const spy = vi.spyOn(console, 'error').mockImplementation(() => {})
    const App = await freshApp()
    render(<App />)
    openSettings()
    // The fallback is on screen (chunk pending); reject it. The gate's
    // no-op catch keeps vitest from seeing an unhandled rejection; React's
    // own subscription (attached when lazy suspended) drives the boundary.
    expect(await screen.findByText('Loading Settings…')).toBeTruthy()
    act(() => holder.current.reject(new Error('chunk load failed (simulated)')))
    // React suspends on the rejected payload and the boundary catches the
    // throw on the resulting re-render; settle microtasks inside act so the
    // failure screen lands before the assertions.
    await act(async () => { await new Promise((r) => setTimeout(r, 100)) })
    // The failure is contained: the app shell (sidebar) stays mounted and
    // the Settings surface shows the recovery with BOTH actions.
    await waitFor(() =>
      expect(screen.getByRole('alert').textContent).toContain('Settings failed to load'),
    )
    expect(screen.getByRole('button', { name: 'Reload' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Back to chat' })).toBeTruthy()
    spy.mockRestore()
  })

  it('Back to chat on the failure screen unmounts the failed boundary and returns to chat', async () => {
    const spy = vi.spyOn(console, 'error').mockImplementation(() => {})
    const App = await freshApp()
    render(<App />)
    openSettings()
    expect(await screen.findByText('Loading Settings…')).toBeTruthy()
    act(() => holder.current.reject(new Error('chunk load failed (simulated)')))
    await act(async () => { await new Promise((r) => setTimeout(r, 100)) })
    await waitFor(() =>
      expect(screen.getByRole('alert').textContent).toContain('Settings failed to load'),
    )
    // The cached rejection cannot restore Settings, but it does NOT block
    // ChatPanel: Back to chat flips the parent's page state, which
    // unmounts the failed boundary entirely and returns to the chat pane.
    act(() => screen.getByRole('button', { name: 'Back to chat' }).click())
    await waitFor(() =>
      expect(screen.queryByRole('alert')).toBeNull(),
    )
    // The chat pane is back (ChatPanel's <main>); the Settings failure
    // surface is gone. No reload happened — returning to chat never needs one.
    expect(document.querySelector('main')).toBeTruthy()
    expect(location.reload).not.toHaveBeenCalled()
    spy.mockRestore()
  })
})