// Issue #838 (follow-up): the per-model max-steps hint hard-coded 200, so a
// user who raised the global cap from config still saw "default 200". The
// hint must name the real configured global. This drives the hint through the
// prop the editor renders from.
//
// Run: npx vitest run src/AgentContextPerProvider.maxSteps.test.tsx
import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import { AgentContextPerProvider, type ModelEntry } from './AgentContextPerProvider'

function entry(model: string): ModelEntry {
  return { model, steps: '', ctxAuto: 128000, onSteps: () => {} }
}

describe('per-model max-steps hint names the configured global (#838)', () => {
  it('shows the prop value, not a hard-coded 200', () => {
    render(
      <AgentContextPerProvider
        name="acme"
        models={['m-alpha']}
        entries={[entry('m-alpha')]}
        onAddModel={() => {}}
        maxStepsDefault={42}
        inputCls=""
      />,
    )
    // The hint reads the real configured global, so it says 42, never 200.
    expect(screen.getByText('42 by default · 0 = unlimited (Stop still works)')).toBeTruthy()
    expect(screen.queryByText('200 by default · 0 = unlimited (Stop still works)')).toBeNull()
  })

  it('shows zero as unlimited when the global is unlimited', () => {
    render(
      <AgentContextPerProvider
        name="acme"
        models={['m-alpha']}
        entries={[entry('m-alpha')]}
        onAddModel={() => {}}
        maxStepsDefault={0}
        inputCls=""
      />,
    )
    expect(screen.getByText('0 by default · 0 = unlimited (Stop still works)')).toBeTruthy()
  })
})
