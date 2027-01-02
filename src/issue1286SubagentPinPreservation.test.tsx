/**
 * CodeRabbit review round on PR #1286 (#1264): sub-agent pin preservation.
 *
 * 1. Model/effort edits must NOT clear an editor-created sub-agent pin:
 *    the /model-effort write-through passes the current pin (row selector
 *    and the chat header pickers).
 * 2. ModelOptions' orphan guard matches the COMPLETE provider::model pair:
 *    a stored 'old::shared' pin stays offered even when another provider
 *    lists 'shared'.
 * 3. An untouched AgentForm sub-agent selector saves the LIVE stored pin,
 *    never the mount-time copy (a refresh while the form is open must not
 *    reverse a newer routing decision).
 *
 * Run: npx vitest run src/issue1286SubagentPinPreservation.test.tsx
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'

const {
  getConfig,
  getConversation,
  updateConversation,
  updateAgentModelEffort,
  updateAgent,
  listAvailableModels,
  refreshAgents,
} = vi.hoisted(() => ({
  getConfig: vi.fn(),
  getConversation: vi.fn(),
  updateConversation: vi.fn(),
  updateAgentModelEffort: vi.fn(),
  updateAgent: vi.fn(),
  listAvailableModels: vi.fn(),
  refreshAgents: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    getConfig,
    getConversation,
    updateConversation,
    updateAgentModelEffort,
    updateAgent,
    listAvailableModels,
  }
})

import { AgentsDialog, AgentForm, ChatScopePickers, ModelOptions } from './components'
import { useAgent } from './store'
import type { ScheduledAgent } from './api'

const byProvider = {
  providers: {
    groq: { models: ['llama-3.3-70b'], error: null },
    openai: { models: ['gpt-5.2'], error: null },
  },
}

const agentFixture = {
  id: 'agent-1',
  workspace: '',
  name: 'nightly',
  prompt: 'p',
  schedule_type: 'daily',
  schedule_spec: { time: '09:00' },
  schedule_text: 'daily at 09:00',
  model: '',
  effort: '',
  subagent_model: 'openai::gpt-5.2',
  notify_on_success: false,
  enabled: true,
  token_ceiling: 0,
  running: false,
  pending_fires: 0,
  conversation_id: 91,
  next_fire_at: '',
  last_fired_at: '',
  last_finished_at: '',
  last_status: '',
  instructions: [],
  sentinels: [],
  chat_title: 'nightly agent',
} as ScheduledAgent

beforeEach(() => {
  getConfig.mockResolvedValue({ model: 'groq::llama-3.3-70b', reasoning_effort: '' })
  listAvailableModels.mockResolvedValue(byProvider)
  updateConversation.mockResolvedValue({ ok: true })
  updateAgentModelEffort.mockResolvedValue({ id: 'agent-1' })
  updateAgent.mockResolvedValue(agentFixture)
  useAgent.setState({ refreshAgents: refreshAgents as never })
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  useAgent.setState({ conversationId: null, agents: [], draftScope: null })
})

describe('PR #1286 review: model/effort edits preserve the sub-agent pin', () => {
  it('the row model selector passes the stored pin through', async () => {
    useAgent.setState({ agents: [{ ...agentFixture, model: 'groq::llama-3.3-70b' }] })
    render(<AgentsDialog wsPath={null} editAgentId={null} onClose={() => {}} />)
    const picker = await screen.findByRole('combobox', { name: 'Model for nightly' })
    await waitFor(() => expect(picker).toHaveValue('groq::llama-3.3-70b'))
    fireEvent.change(picker, { target: { value: 'openai::gpt-5.2' } })
    await waitFor(() =>
      expect(updateAgentModelEffort).toHaveBeenCalledWith(
        'agent-1',
        'openai::gpt-5.2',
        '',
        'openai::gpt-5.2',
      ),
    )
  })

  it('an agent-chat model edit passes the owning agent pin through', async () => {
    // The agent-chat picker reads owner.model (write-through source).
    useAgent.setState({ conversationId: 91, agents: [{ ...agentFixture, model: 'groq::llama-3.3-70b' }] })
    getConversation.mockResolvedValue({
      id: 91,
      model: 'groq::llama-3.3-70b',
      effort: '',
      subagent_model: 'openai::gpt-5.2',
    })
    render(<ChatScopePickers />)
    const picker = await screen.findByRole('combobox', { name: 'Chat model' })
    await waitFor(() => expect(picker).toHaveValue('groq::llama-3.3-70b'))
    fireEvent.change(picker, { target: { value: 'openai::gpt-5.2' } })
    await waitFor(() =>
      expect(updateAgentModelEffort).toHaveBeenCalledWith(
        'agent-1',
        'openai::gpt-5.2',
        '',
        'openai::gpt-5.2',
      ),
    )
  })
})

describe('PR #1286 review: ModelOptions orphan guard matches the pair', () => {
  it('keeps a stored pair offered when another provider lists the same model id', () => {
    const { container } = render(
      <ModelOptions
        byProvider={{ new: { models: ['shared'] } }}
        value="old::shared"
      />,
    )
    const options = within(container as HTMLElement)
      .getAllByRole('option')
      .map((o) => o.getAttribute('value'))
    expect(options).toContain('old::shared')
  })

  it('drops the orphan option when the exact pair IS offered', () => {
    const { container } = render(
      <ModelOptions
        byProvider={{ old: { models: ['shared'] } }}
        value="old::shared"
      />,
    )
    const options = within(container as HTMLElement)
      .getAllByRole('option')
      .map((o) => o.getAttribute('value'))
    // Exactly one option for the pair: the catalog's own, not an orphan.
    expect(options.filter((v) => v === 'old::shared')).toHaveLength(1)
  })
})

describe('PR #1286 review: the untouched editor saves the live pin', () => {
  const findSubagentPicker = () =>
    screen.findByRole('combobox', { name: 'Sub-agent model override' })

  it('an untouched selector sends the current stored pin, not the mount-time copy', async () => {
    const stale = { ...agentFixture, subagent_model: 'groq::old-pin' }
    const live = { ...agentFixture, subagent_model: 'openai::gpt-5.2' }
    // The form mounts against the stale record; a refresh replaces it with
    // the live record while the form stays open (no remount: same component).
    useAgent.setState({ agents: [stale] })
    const { rerender } = render(
      <AgentForm agent={stale} wsPath="." onDone={() => {}} onCancel={() => {}} />,
    )
    const picker = await findSubagentPicker()
    await waitFor(() => expect(picker).toHaveValue('groq::old-pin'))
    useAgent.setState({ agents: [live] })
    rerender(<AgentForm agent={live} wsPath="." onDone={() => {}} onCancel={() => {}} />)
    // The selector still shows the mount-time value (draft state), but the
    // user never touched it: save must send the LIVE pin.
    fireEvent.click(screen.getByRole('button', { name: 'Save agent' }))
    await waitFor(() => expect(updateAgent).toHaveBeenCalledTimes(1))
    expect(updateAgent.mock.calls[0][1].subagent_model).toBe('openai::gpt-5.2')
  })

  it('a touched selector still saves the user pick', async () => {
    useAgent.setState({ agents: [agentFixture] })
    render(<AgentForm agent={agentFixture} wsPath="." onDone={() => {}} onCancel={() => {}} />)
    const picker = await findSubagentPicker()
    await waitFor(() => expect(picker).toHaveValue('openai::gpt-5.2'))
    fireEvent.change(picker, { target: { value: 'groq::llama-3.3-70b' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save agent' }))
    await waitFor(() => expect(updateAgent).toHaveBeenCalledTimes(1))
    expect(updateAgent.mock.calls[0][1].subagent_model).toBe('groq::llama-3.3-70b')
  })
})
