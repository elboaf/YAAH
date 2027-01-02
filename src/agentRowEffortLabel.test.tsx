/**
 * Issue #1264 (grill ruling 5): the agent row label gains the effort pick
 * alongside schedule · model. Empty effort shows nothing extra (it
 * inherits the global default); 'off' renders as "Off".
 * Run: npx vitest run src/agentRowEffortLabel.test.tsx
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'

const { listAvailableModels, refreshAgents } = vi.hoisted(() => ({
  listAvailableModels: vi.fn(),
  refreshAgents: vi.fn(),
}))

import { useAgent } from './store'

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return { ...actual, listAvailableModels }
})

import { AgentsDialog } from './components'
import type { ScheduledAgent } from './api'

const base = {
  id: 'agent-1',
  workspace: '',
  name: 'nightly',
  prompt: 'do the thing',
  schedule_type: 'daily',
  schedule_spec: { time: '09:00' },
  schedule_text: 'daily at 09:00',
  model: 'groq::mystery-model',
  effort: '',
  subagent_model: '',
  notify_on_success: false,
  enabled: true,
  token_ceiling: 0,
  conversation_id: 1,
  next_fire_at: '',
  last_fired_at: '',
  last_finished_at: '',
  last_status: '',
  running: false,
  pending_fires: 0,
  instructions: [],
  sentinels: [],
  chat_title: '',
} as ScheduledAgent

beforeEach(() => {
  listAvailableModels.mockResolvedValue({ providers: {}, active_provider: '' })
  useAgent.setState({ agents: [], refreshAgents: refreshAgents as never })
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  useAgent.setState({ agents: [] })
})

describe('#1264: the agent row label carries the effort pick', () => {
  it('a stored effort renders alongside schedule and model', () => {
    useAgent.setState({ agents: [{ ...base, effort: 'high' }] })
    render(<AgentsDialog wsPath={null} editAgentId={null} onClose={() => {}} />)
    const label = screen.getByText(/daily at 09:00/).closest('span')
    expect(label?.textContent).toContain('daily at 09:00 · mystery-model · High')
  })

  it("'off' renders as Off, not off", () => {
    useAgent.setState({ agents: [{ ...base, effort: 'off' }] })
    render(<AgentsDialog wsPath={null} editAgentId={null} onClose={() => {}} />)
    const label = screen.getByText(/daily at 09:00/).closest('span')
    expect(label?.textContent).toContain('Off')
  })

  it('empty effort shows nothing extra (inherits the global default)', () => {
    useAgent.setState({ agents: [{ ...base, effort: '' }] })
    render(<AgentsDialog wsPath={null} editAgentId={null} onClose={() => {}} />)
    const label = screen.getByText(/daily at 09:00/).closest('span')
    expect(label?.textContent).toBe('daily at 09:00 · mystery-model')
  })
})
