// Scheduled-fire spoken briefings (#296) — RETIRED by #1139.
//
// #1139 reduced scheduled agents v1 to a fixed profile: fires never
// speak. The AgentSayWatcher component (arrival/visible say_mode policy,
// the dedupe ledger, the parked-briefing holds) is removed from
// components.tsx, so this file's old speech tests are gone.
//
// What still holds is the readable-text path: a fire's briefing reaches
// the pinned chat as text through the telemetry tape, so the tape renderer
// must still carry say events' text — that lock stays here.

import { describe, expect, it } from 'vitest'

import { tapeChunkForEvent } from './components'

describe('fire briefing text path (#296 relay, #1139 profile)', () => {
  it('renders say text on the telemetry tape — not a bare type tag', () => {
    const chunk = tapeChunkForEvent({ type: 'say', text: 'Tape-visible briefing.' } as never)
    expect(chunk).toContain('Tape-visible briefing.')
  })

  it('no say watcher is mounted for scheduled fires', async () => {
    // The component module no longer exports AgentSayWatcher — a regression
    // (re-mounting the fire-speech watcher) fails here at import time.
    const components = await import('./components')
    expect((components as Record<string, unknown>).AgentSayWatcher).toBeUndefined()
  })
})