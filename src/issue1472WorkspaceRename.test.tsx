/**
 * Issue #1472: workspace rename — inline label editor on the sidebar.
 *
 * The workspace group header gets a pencil button on local, non-Default rows.
 * Clicking it opens an inline text input: Enter saves (calls the API),
 * Esc cancels, the input trims whitespace, rejects empty, and caps at 64 chars.
 *
 * Run: npx vitest run src/issue1472WorkspaceRename.test.tsx
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const { listConversations, listWorkspaces, setWorkspaceLabel, getMessages, deleteWorkspace } = vi.hoisted(() => ({
  listConversations: vi.fn(),
  listWorkspaces: vi.fn(),
  setWorkspaceLabel: vi.fn(),
  getMessages: vi.fn(),
  deleteWorkspace: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    listConversations,
    listWorkspaces,
    setWorkspaceLabel,
    getMessages,
    deleteWorkspace,
  }
})

import { ConversationList } from './components'
import { useAgent } from './store'
import type { ConversationRow, WorkspaceRow } from './api'

const WS_PATH = 'C:/ws/demo'

function wsRow(over: Partial<WorkspaceRow> = {}): WorkspaceRow {
  return {
    id: 1,
    path: WS_PATH,
    label: 'demo',
    last_opened_at: null,
    exists: true,
    conversation_count: 0,
    owner_id: null,
    ...over,
  }
}

function conv(id: number, over: Partial<ConversationRow> = {}): ConversationRow {
  return {
    id,
    title: `chat ${id}`,
    workspace: WS_PATH,
    created_at: '2026-01-01 00:00:00',
    updated_at: '2026-01-01 00:00:00',
    ...over,
  }
}

async function mountSidebar(workspaces: WorkspaceRow[] = [wsRow()], convs: ConversationRow[] = []) {
  let resolveConvs: (rows: ConversationRow[]) => void
  let resolveWorkspaces: (rows: WorkspaceRow[]) => void
  listConversations.mockImplementation(
    () => new Promise<ConversationRow[]>((res) => { resolveConvs = res }),
  )
  listWorkspaces.mockImplementation(
    () => new Promise<WorkspaceRow[]>((res) => { resolveWorkspaces = res }),
  )
  setWorkspaceLabel.mockResolvedValue({ ok: true, id: 1, label: 'New' })
  render(<ConversationList addingDevice={false} setAddingDevice={() => {}} />)
  // Resolve both AFTER mount so rows land in one committed render (the #310 pattern).
  resolveConvs!(convs)
  resolveWorkspaces!(workspaces)
  await act(async () => {})
}

beforeEach(() => {
  localStorage.clear()
  listConversations.mockResolvedValue([])
  listWorkspaces.mockResolvedValue([])
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  localStorage.clear()
  useAgent.setState({
    statusByConv: {},
    pendingQuestions: {},
    pendingApprovals: {},
    pendingPlanApprovals: {},
    finishedByConv: {},
    agents: [],
  })
})

describe('#1472 workspace rename inline editor', () => {
  it('pencil button is visible for a local workspace row', async () => {
    await mountSidebar([wsRow()], [conv(1)])
    const pencil = screen.getByLabelText('Rename workspace demo')
    expect(pencil).toBeInTheDocument()
  })

  it('pencil button is NOT rendered for the Default workspace (NULL path)', async () => {
    const defaultWs = wsRow({ id: 0, path: null, label: 'Default' })
    await mountSidebar([defaultWs], [conv(1, { workspace: null })])
    expect(screen.queryByLabelText(/Rename workspace/)).not.toBeInTheDocument()
  })

  it('pencil button is NOT rendered for a remote workspace row', async () => {
    const remoteWs = wsRow({ id: 2, owner_id: 'remote-1', label: 'remote-ws' })
    await mountSidebar([remoteWs], [conv(1, { workspace: WS_PATH })])
    expect(screen.queryByLabelText(/Rename workspace/)).not.toBeInTheDocument()
  })

  it('clicking the pencil opens an inline input pre-filled with the current label', async () => {
    await mountSidebar([wsRow()], [conv(1)])
    const pencil = screen.getByLabelText('Rename workspace demo')
    fireEvent.click(pencil)
    const input = screen.getByDisplayValue('demo')
    expect(input).toBeInTheDocument()
  })

  it('Enter saves the trimmed label and calls the API', async () => {
    await mountSidebar([wsRow()], [conv(1)])
    const pencil = screen.getByLabelText('Rename workspace demo')
    fireEvent.click(pencil)
    const input = screen.getByDisplayValue('demo')
    fireEvent.change(input, { target: { value: '  My New Label  ' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => {
      expect(setWorkspaceLabel).toHaveBeenCalledWith(1, 'My New Label')
    })
  })

  it('Escape cancels without calling the API', async () => {
    await mountSidebar([wsRow()], [conv(1)])
    const pencil = screen.getByLabelText('Rename workspace demo')
    fireEvent.click(pencil)
    const input = screen.getByDisplayValue('demo')
    fireEvent.change(input, { target: { value: 'Should Not Save' } })
    fireEvent.keyDown(input, { key: 'Escape' })
    await waitFor(() => {
      expect(screen.queryByDisplayValue('Should Not Save')).not.toBeInTheDocument()
    })
    expect(setWorkspaceLabel).not.toHaveBeenCalled()
  })

  it('empty/whitespace-only label does not call the API', async () => {
    await mountSidebar([wsRow()], [conv(1)])
    const pencil = screen.getByLabelText('Rename workspace demo')
    fireEvent.click(pencil)
    const input = screen.getByDisplayValue('demo')
    fireEvent.change(input, { target: { value: '   ' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await act(async () => {})
    expect(setWorkspaceLabel).not.toHaveBeenCalled()
  })

  it('input has maxLength=64', async () => {
    await mountSidebar([wsRow()], [conv(1)])
    const pencil = screen.getByLabelText('Rename workspace demo')
    fireEvent.click(pencil)
    const input = screen.getByDisplayValue('demo')
    expect(input).toHaveAttribute('maxLength', '64')
  })
})