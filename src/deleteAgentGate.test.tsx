// #1460 review (CodeRabbit, minor): the conversation-delete dialog must
// NAME the pinned agent before Delete can run on an agent chat - the agent
// list starts empty, and a failed /api/agents read must not look like
// "no pinned agent". An ordinary chat's confirm is unaffected.
// Run: npx vitest run src/deleteAgentGate.test.tsx
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const { listConversations, listWorkspaces, listAgents, deleteConversation } = vi.hoisted(() => ({
  listConversations: vi.fn(),
  listWorkspaces: vi.fn(),
  listAgents: vi.fn(),
  deleteConversation: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    listConversations,
    listWorkspaces,
    listAgents,
    deleteConversation,
  }
})

import { ConversationList } from './components'
import { useAgent } from './store'
import type { ConversationRow, WorkspaceRow } from './api'

const WS_PATH = 'C:/ws/demo'
const expandKey = `yaah.group.expanded.${WS_PATH}`

function wsRow(): WorkspaceRow {
  return {
    id: 1,
    path: WS_PATH,
    label: 'demo',
    last_opened_at: null,
    exists: true,
    conversation_count: 2,
    owner_id: null,
  }
}

function conv(id: number, over: Partial<ConversationRow> = {}): ConversationRow {
  return {
    id,
    title: `chat ${id}`,
    workspace: WS_PATH,
    created_at: '2026-01-01 00:00:00',
    updated_at: `2026-01-01 00:0${id % 10}:00`,
    ...over,
  }
}

function agent(id: string, name: string, convId: number) {
  return {
    id,
    name,
    conversation_id: convId,
    running: false,
    enabled: 1,
    last_status: 'ok',
    last_finished_at: null,
    notify_on_success: false,
  } as unknown as import('./api').ScheduledAgent
}

async function mount(rows: ConversationRow[]) {
  listConversations.mockResolvedValue(rows)
  listWorkspaces.mockResolvedValue([wsRow()])
  render(<ConversationList addingDevice={false} setAddingDevice={() => {}} />)
  await screen.findByText('demo')
  await act(async () => {})
}

function openMenuFor(title: string) {
  fireEvent.click(screen.getByLabelText('Conversation actions'))
  fireEvent.click(screen.getByText('Delete conversation'))
  void title
}

beforeEach(() => {
  localStorage.setItem(expandKey, '1')
  deleteConversation.mockResolvedValue(undefined)
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  localStorage.clear()
  useAgent.setState({
    agents: [],
    agentChatByConv: {},
    agentsLoadFailed: false,
    statusByConv: {},
    pendingQuestions: {},
    pendingApprovals: {},
    pendingPlanApprovals: {},
    finishedByConv: {},
    toasts: [],
  })
})

describe('#1460 delete-dialog agent gate', () => {
  it('an agent chat cannot confirm until the pinned agent is named', async () => {
    // The pre-delete refresh is still in flight (the pre-load window):
    // Delete is disabled and the hint names the loading state.
    let settle: (v: boolean) => void = () => {}
    listAgents.mockImplementation(
      () => new Promise((res) => { settle = (v) => res({ agents: v ? [] : [] }) }),
    )
    await mount([conv(11, { chat_type: 'agent', title: 'nightly chat' })])

    fireEvent.click(screen.getByLabelText('Conversation actions'))
    fireEvent.click(screen.getByText('Delete conversation'))

    const del = await screen.findByRole('button', { name: 'Delete' })
    expect((del as HTMLButtonElement).disabled).toBe(true)
    // The hint names the loading state.
    expect(screen.getByText(/Checking the pinned agent/)).toBeTruthy()
    expect(deleteConversation).not.toHaveBeenCalled()
  })

  it('a failed agent-list load keeps Delete disabled with a retry message', async () => {
    listAgents.mockRejectedValue(new Error('boom'))
    await mount([conv(11, { chat_type: 'agent', title: 'nightly chat' })])

    fireEvent.click(screen.getByLabelText('Conversation actions'))
    fireEvent.click(screen.getByText('Delete conversation'))

    const del = await screen.findByRole('button', { name: 'Delete' })
    await waitFor(() => expect((del as HTMLButtonElement).disabled).toBe(true))
    expect(screen.getByText(/Could not load the agent list/)).toBeTruthy()
    expect(deleteConversation).not.toHaveBeenCalled()
  })

  it('once the pinned agent is named, Delete runs and names the agent', async () => {
    listAgents.mockResolvedValue({ agents: [agent('a1', 'nightly', 11)] })
    await mount([conv(11, { chat_type: 'agent', title: 'nightly chat' })])

    fireEvent.click(screen.getByLabelText('Conversation actions'))
    fireEvent.click(screen.getByText('Delete conversation'))

    // The body must NAME the pinned agent (the #1415 ruling).
    expect(await screen.findByText(/pinned agent "nightly"/)).toBeTruthy()
    const del = await screen.findByRole('button', { name: 'Delete' })
    await waitFor(() => expect((del as HTMLButtonElement).disabled).toBe(false))
    fireEvent.click(del)
    await waitFor(() => expect(deleteConversation).toHaveBeenCalledWith(11))
  })

  it('an ordinary chat confirms immediately - the gate is agent-only', async () => {
    listAgents.mockResolvedValue({ agents: [] })
    await mount([conv(12, { chat_type: 'chat' })])

    fireEvent.click(screen.getByLabelText('Conversation actions'))
    fireEvent.click(screen.getByText('Delete conversation'))

    const del = await screen.findByRole('button', { name: 'Delete' })
    expect((del as HTMLButtonElement).disabled).toBe(false)
    expect(screen.queryByText(/Could not load the agent list/)).toBeNull()
    fireEvent.click(del)
    await waitFor(() => expect(deleteConversation).toHaveBeenCalledWith(12))
  })

  it('a successful lookup that names no pinned agent keeps Delete disabled WITH a retry hint', async () => {
    // #1460 review (CodeRabbit, minor): the stale-row case - the list
    // loads fine but carries no agent for this chat_type='agent' row.
    // Delete stays disabled and the hint must explain why.
    listAgents.mockResolvedValue({ agents: [] })
    await mount([conv(13, { chat_type: 'agent', title: 'stale agent row' })])

    fireEvent.click(screen.getByLabelText('Conversation actions'))
    fireEvent.click(screen.getByText('Delete conversation'))

    const del = await screen.findByRole('button', { name: 'Delete' })
    await waitFor(() => expect((del as HTMLButtonElement).disabled).toBe(true))
    expect(screen.getByText(/No pinned agent is listed/)).toBeTruthy()
    expect(deleteConversation).not.toHaveBeenCalled()
  })
})