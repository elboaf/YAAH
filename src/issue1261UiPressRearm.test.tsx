// #1261 review (bot correction on the one-shot thread): the manual-only
// rearm must be proven through BOTH paused-agent UI press paths, not just
// through runAgentNow's options. If a press site stopped passing rearm
// alongside one_shot, the fresh event is eligible immediately (it carries
// no park); without rearm the earlier failed one-shot keeps its retry park
// and manual-only gate and stays gated - the press looks successful but
// nothing ever runs. The existing issue1261RunNowRearm test covers the request
// builder only; this test drives the real UI actions:
//   1. sidebar bolt ("Run once now") on a paused agent row
//   2. AgentsDialog "run now" on a paused agent row
// Both must produce a POST to /api/agents/{id}/run carrying
// one_shot=true AND rearm=true. The enabled-agent press must NOT carry
// either flag (schedule-advancing run now).
// Run: npx vitest run src/issue1261UiPressRearm.test.tsx
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const { listConversations, listWorkspaces } = vi.hoisted(() => ({
  listConversations: vi.fn(),
  listWorkspaces: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    listConversations,
    listWorkspaces,
  }
})

import { ConversationList } from './components'
import { useAgent } from './store'
import type { ConversationRow, ScheduledAgent, WorkspaceRow } from './api'

const WS_PATH = 'C:/ws/demo'
const CONV_ID = 55
const AGENT_ID = 'a55'

const fetchMock = vi.fn()

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

function agent(over: Partial<ScheduledAgent> = {}): ScheduledAgent {
  return {
    id: AGENT_ID,
    workspace: WS_PATH,
    name: 'nightly',
    prompt: 'do the thing',
    schedule_type: 'daily',
    schedule_spec: {},
    schedule_text: 'daily 09:00',
    model: '',
    effort: '',
    subagent_model: '',
    notify_on_success: false,
    enabled: false,
    conversation_id: CONV_ID,
    next_fire_at: '',
    last_fired_at: '',
    last_finished_at: '',
    last_status: 'ok',
    running: false,
    instructions: [],
    chat_title: 'nightly',
    ...over,
  } as ScheduledAgent
}

function wsRow(): WorkspaceRow {
  return {
    id: 1,
    path: WS_PATH,
    label: 'demo',
    last_opened_at: null,
    exists: true,
    conversation_count: 1,
    owner_id: null,
  }
}

function convRow(): ConversationRow {
  return {
    id: CONV_ID,
    title: 'nightly',
    workspace: WS_PATH,
    created_at: '2026-01-01 00:00:00',
    updated_at: '2026-01-01 00:00:01',
    chat_type: 'agent',
  } as ConversationRow
}

async function mountSidebar(a: ScheduledAgent) {
  sidebarAgent = a
  listConversations.mockResolvedValue([convRow()])
  listWorkspaces.mockResolvedValue([wsRow()])
  act(() => {
    useAgent.setState({
      agents: [a],
      agentChatByConv: { [String(CONV_ID)]: AGENT_ID },
    })
  })
  render(<ConversationList addingDevice={false} setAddingDevice={() => {}} />)
  await screen.findByText('nightly')
  await act(async () => {})
}

// Every request URL the fetch mock saw.
function requestedUrls(): string[] {
  return fetchMock.mock.calls.map((c) => String(c[0]))
}

// The run-now POST URL, if any.
function runPostUrl(): string | undefined {
  return requestedUrls().find((u) => u.includes('/api/agents/' + AGENT_ID + '/run'))
}

let sidebarAgent: ScheduledAgent = agent({ enabled: false })

beforeEach(() => {
  localStorage.clear()
  sidebarAgent = agent({ enabled: false })
  fetchMock.mockReset()
  fetchMock.mockImplementation((url: string) => {
    const u = String(url)
    if (u.includes('/api/agents/') && u.includes('/run')) {
      return Promise.resolve(jsonResponse({ ok: true, queued: false }))
    }
    if (u.includes('/api/models/available')) {
      return Promise.resolve(jsonResponse({ providers: {}, active_provider: '', model: '' }))
    }
    if (u.includes('/api/agents')) {
      return Promise.resolve(jsonResponse({ agents: [sidebarAgent], retry: { retry_count: 0, retry_backoff_minutes: 5 } }))
    }
    if (u.includes('/api/remote/devices')) {
      return Promise.resolve(jsonResponse({ devices: [] }))
    }
    return Promise.resolve(jsonResponse({}))
  })
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  localStorage.clear()
  useAgent.setState({
    statusByConv: {},
    pendingQuestions: {},
    pendingApprovals: {},
    pendingPlanApprovals: {},
    finishedByConv: {},
    agents: [],
    agentChatByConv: {},
    toasts: [],
  })
})

describe('#1261 paused-agent UI press re-arms the manual-only gate', () => {
  it('sidebar bolt on a paused agent sends one_shot=true AND rearm=true', async () => {
    await mountSidebar(agent({ enabled: false }))

    fireEvent.click(screen.getByLabelText('Run once now'))

    await waitFor(() => expect(runPostUrl()).toBeTruthy())
    const url = runPostUrl()!
    expect(url).toContain('one_shot=true')
    expect(url).toContain('rearm=true')
  })

  it('sidebar bolt on an ENABLED agent sends no one_shot and no rearm', async () => {
    await mountSidebar(agent({ enabled: true }))

    fireEvent.click(screen.getByLabelText('Run once now'))

    await waitFor(() => expect(runPostUrl()).toBeTruthy())
    const url = runPostUrl()!
    expect(url).not.toContain('one_shot=')
    expect(url).not.toContain('rearm=')
  })

  it('AgentsDialog run now on a paused agent sends one_shot=true AND rearm=true', async () => {
    await mountSidebar(agent({ enabled: false }))

    // Open the workspace's agents dialog (the silhouette button on the
    // workspace header), then press the paused agent's run-now button.
    fireEvent.click(screen.getByLabelText('Agents for demo'))
    await screen.findByText(/Agents/)
    const press = await screen.findByText('run now')
    fireEvent.click(press)

    await waitFor(() => expect(runPostUrl()).toBeTruthy())
    const url = runPostUrl()!
    expect(url).toContain('one_shot=true')
    expect(url).toContain('rearm=true')
  })

  it('AgentsDialog run now on an ENABLED agent sends no one_shot and no rearm', async () => {
    await mountSidebar(agent({ enabled: true }))

    fireEvent.click(screen.getByLabelText('Agents for demo'))
    await screen.findByText(/Agents/)
    fireEvent.click(await screen.findByText('run now'))

    await waitFor(() => expect(runPostUrl()).toBeTruthy())
    const url = runPostUrl()!
    expect(url).not.toContain('one_shot=')
    expect(url).not.toContain('rearm=')
  })
})
