/**
 * CodeRabbit review round on PR #1291 (#1265): stale-goal hazards.
 *
 * 1. The pause/resume row buttons send an ENABLED-only payload - the
 *    goal key is absent entirely, so the backend (model_fields_set,
 *    d9542dfa) never treats the row's cached goal as an edit. A stale
 *    row can no longer roll a concurrently-changed goal back.
 * 2. An untouched AgentForm goal field saves the LIVE stored goal,
 *    never the mount-time copy (the subagentTouched rule applied to
 *    the goal); an edited or cleared draft is submitted as written.
 *
 * Backend side: backend/tests/test_issue_1265_goal_mode.py covers the
 * enabled-only PATCH (goal + completion + timers untouched).
 *
 * Run: npx vitest run src/issue1291StaleGoal.test.tsx
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const {
  getConfig,
  updateAgent,
  listAvailableModels,
  refreshAgents,
} = vi.hoisted(() => ({
  getConfig: vi.fn(),
  updateAgent: vi.fn(),
  listAvailableModels: vi.fn(),
  refreshAgents: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    getConfig,
    updateAgent,
    listAvailableModels,
  }
})

import { AgentsDialog, AgentForm } from './components'
import { useAgent } from './store'
import type { ScheduledAgent } from './api'

const agentFixture = {
  id: 'agent-1',
  workspace: '',
  name: 'nightly',
  prompt: 'p',
  goal: 'Keep the demo tidy',
  goal_completed: false,
  schedule_type: 'daily',
  schedule_spec: { time: '09:00' },
  schedule_text: 'daily at 09:00',
  model: '',
  effort: '',
  subagent_model: '',
  notify_on_success: false,
  enabled: true,
  running: false,
  conversation_id: 91,
  next_fire_at: '',
  last_fired_at: '',
  last_finished_at: '',
  last_status: '',
  instructions: [],
  chat_title: 'nightly agent',
} as ScheduledAgent

beforeEach(() => {
  getConfig.mockResolvedValue({ model: 'groq::llama-3.3-70b', reasoning_effort: '' })
  listAvailableModels.mockResolvedValue({ providers: {}, active_provider: null })
  updateAgent.mockResolvedValue(agentFixture)
  useAgent.setState({ refreshAgents: refreshAgents as never })
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  useAgent.setState({ conversationId: null, agents: [] })
})

describe('PR #1291 review: the pause/resume buttons omit the goal', () => {
  it('the dialog row pause button sends an enabled-only body', async () => {
    useAgent.setState({ agents: [agentFixture] })
    render(<AgentsDialog wsPath={null} editAgentId={null} onClose={() => {}} />)
    fireEvent.click(await screen.findByRole('button', { name: 'pause' }))
    await waitFor(() => expect(updateAgent).toHaveBeenCalledTimes(1))
    const body = updateAgent.mock.calls[0][1] as Record<string, unknown>
    expect(body.enabled).toBe(false)
    expect('goal' in body).toBe(false)
  })
})

describe('PR #1291 review: the untouched editor saves the live goal', () => {
  it('an untouched goal field sends the current stored goal, not the mount-time copy', async () => {
    const stale = { ...agentFixture, goal: 'old goal' }
    const live = { ...agentFixture, goal: 'new goal' }
    // The form mounts against the stale record; a refresh replaces it
    // with the live record while the form stays open (no remount).
    useAgent.setState({ agents: [stale] })
    const { rerender } = render(
      <AgentForm agent={stale} wsPath="." onDone={() => {}} onCancel={() => {}} />,
    )
    await waitFor(() => expect(screen.getByDisplayValue('old goal')).toBeTruthy())
    useAgent.setState({ agents: [live] })
    rerender(<AgentForm agent={live} wsPath="." onDone={() => {}} onCancel={() => {}} />)
    // The textarea still shows the mount-time value (draft state), but the
    // user never touched it: save must send the LIVE goal.
    fireEvent.click(screen.getByRole('button', { name: 'Save agent' }))
    await waitFor(() => expect(updateAgent).toHaveBeenCalledTimes(1))
    expect(updateAgent.mock.calls[0][1].goal).toBe('new goal')
  })

  it('a touched goal field still saves the user edit', async () => {
    useAgent.setState({ agents: [agentFixture] })
    render(<AgentForm agent={agentFixture} wsPath="." onDone={() => {}} onCancel={() => {}} />)
    const ta = await screen.findByDisplayValue('Keep the demo tidy')
    fireEvent.change(ta, { target: { value: 'my new goal' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save agent' }))
    await waitFor(() => expect(updateAgent).toHaveBeenCalledTimes(1))
    expect(updateAgent.mock.calls[0][1].goal).toBe('my new goal')
  })

  it('a cleared goal field still submits the empty draft', async () => {
    useAgent.setState({ agents: [agentFixture] })
    render(<AgentForm agent={agentFixture} wsPath="." onDone={() => {}} onCancel={() => {}} />)
    const ta = await screen.findByDisplayValue('Keep the demo tidy')
    fireEvent.change(ta, { target: { value: '' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save agent' }))
    await waitFor(() => expect(updateAgent).toHaveBeenCalledTimes(1))
    expect(updateAgent.mock.calls[0][1].goal).toBe('')
  })
})
