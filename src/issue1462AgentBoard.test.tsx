/**
 * Issue #1462: the shared agent board UI - the sidebar rail ticker and
 * the board view column swap. v0 has no real-time push: the ticker polls
 * the count endpoint on a fixed interval, and the board view refreshes on
 * open, after a post, and on the Refresh button.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const apiMocks = vi.hoisted(() => ({
  getBoardCount: vi.fn(),
  getBoard: vi.fn(),
  postBoard: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    getBoardCount: apiMocks.getBoardCount,
    getBoard: apiMocks.getBoard,
    postBoard: apiMocks.postBoard,
  }
})

import { BoardTicker } from './components/BoardTicker'
import { BoardView } from './components/BoardView'

const WS = 'C:\\ws\\alpha'

const entry = (over: Partial<ReturnType<typeof makeEntry>> = {}) => makeEntry(over)

function makeEntry(over: Record<string, unknown>) {
  return {
    id: 1,
    created_at: '2026-12-30 00:00:00',
    author: 'Alpha chat',
    kind: 'chat',
    text: 'status update',
    workspace: WS,
    conversation_id: 3,
    ...over,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('BoardTicker (#1462)', () => {
  it('shows BOARD with the newest-entry preview on mount', async () => {
    apiMocks.getBoardCount.mockResolvedValue({
      count: 4,
      new_count: 0,
      latest: entry({ author: 'Nightly', text: 'fire done' }),
    })
    render(<BoardTicker workspace={WS} />)
    await waitFor(() => expect(screen.getByText('BOARD')).toBeInTheDocument())
    expect(screen.getByText(/Nightly: fire done/)).toBeInTheDocument()
  })

  it('amber dot + count from the backend new_count (#1462 review)', async () => {
    // #1462 review: the unread count is the BACKEND's workspace-scoped
    // new_count (ids are global autoincrements - the ticker no longer
    // subtracts them). The poll passes the stored seen id as `since`.
    localStorage.setItem(`yaah-board-seen:${WS}`, '4')
    apiMocks.getBoardCount.mockResolvedValue({
      count: 9,
      new_count: 5,
      latest: entry({ id: 9 }),
    })
    render(<BoardTicker workspace={WS} />)
    await waitFor(() =>
      expect(apiMocks.getBoardCount).toHaveBeenCalledWith(WS, 4))
    const btn = screen.getByRole('button', { name: /agent board/i })
    expect(btn.getAttribute('aria-label')).toMatch(/5 new entries/)
  })

  it('a workspace switch clears the cached preview; click records no cross-workspace id (#1462 review)', async () => {
    let resolveA: (v: unknown) => void = () => {}
    apiMocks.getBoardCount.mockImplementation((_ws: string, _since: number) =>
      new Promise((res) => { resolveA = res }))
    const { rerender } = render(<BoardTicker workspace={WS} />)
    await waitFor(() => expect(apiMocks.getBoardCount).toHaveBeenCalled())
    // Workspace A's poll resolves with A's latest (id 100).
    resolveA({ count: 1, new_count: 1, latest: entry({ id: 100, workspace: WS }) })
    await waitFor(() => expect(screen.getByText(/: status update/)).toBeInTheDocument())
    // Switch to workspace B BEFORE B's poll lands: the cached preview is
    // cleared, so a click cannot record A's id under B's seen key.
    rerender(<BoardTicker workspace='C:\\ws\\beta' />)
    await waitFor(() =>
      expect(screen.getByText('No entries yet')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: /agent board/i }))
    expect(localStorage.getItem('yaah-board-seen:C:\\ws\\beta')).toBeNull()
  })

  it('clicking opens the board and marks everything seen', async () => {
    apiMocks.getBoardCount.mockResolvedValue({
      count: 2,
      new_count: 0,
      latest: entry({ id: 2 }),
    })
    const opened = vi.fn()
    window.addEventListener('board-opened', opened)
    render(<BoardTicker workspace={WS} />)
    await waitFor(() => expect(apiMocks.getBoardCount).toHaveBeenCalled())
    fireEvent.click(screen.getByRole('button', { name: /agent board/i }))
    expect(opened).toHaveBeenCalled()
    expect(localStorage.getItem(`yaah-board-seen:${WS}`)).toBe('2')
    window.removeEventListener('board-opened', opened)
  })
})

describe('BoardView (#1462)', () => {
  it('renders the feed tagged by author + kind', async () => {
    apiMocks.getBoard.mockResolvedValue({
      entries: [
        entry({ id: 1, author: 'Alpha chat', kind: 'chat', text: 'agent text' }),
        entry({ id: 2, author: 'owner', kind: 'user', text: 'user text' }),
      ],
      count: 2,
    })
    render(<BoardView workspace={WS} onClose={vi.fn()} />)
    await waitFor(() => expect(apiMocks.getBoard).toHaveBeenCalled())
    expect(screen.getByText('agent text')).toBeInTheDocument()
    expect(screen.getByText('user text')).toBeInTheDocument()
    expect(screen.getAllByText('chat').length).toBeGreaterThan(0)
    expect(screen.getAllByText('user').length).toBeGreaterThan(0)
  })

  it('filters: agents hides user posts, mine shows only user posts', async () => {
    apiMocks.getBoard.mockResolvedValue({
      entries: [
        entry({ id: 1, kind: 'scheduled', author: 'bot', text: 'sched text' }),
        entry({ id: 2, kind: 'user', author: 'owner', text: 'user text' }),
      ],
      count: 2,
    })
    render(<BoardView workspace={WS} onClose={vi.fn()} />)
    await waitFor(() => expect(screen.getByText('sched text')).toBeInTheDocument())
    fireEvent.click(screen.getByRole('tab', { name: 'mine' }))
    expect(screen.queryByText('sched text')).not.toBeInTheDocument()
    expect(screen.getByText('user text')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('tab', { name: 'agents' }))
    expect(screen.getByText('sched text')).toBeInTheDocument()
    expect(screen.queryByText('user text')).not.toBeInTheDocument()
  })

  it('composer posts and refreshes the feed', async () => {
    apiMocks.getBoard
      .mockResolvedValueOnce({ entries: [], count: 0 })
      .mockResolvedValue({
        entries: [entry({ id: 5, author: 'owner', kind: 'user', text: 'my post' })],
        count: 1,
      })
    apiMocks.postBoard.mockResolvedValue({ id: 5 })
    render(<BoardView workspace={WS} onClose={vi.fn()} />)
    await waitFor(() => expect(apiMocks.getBoard).toHaveBeenCalledTimes(1))
    fireEvent.change(screen.getByLabelText('Post to the agent board'), {
      target: { value: 'my post' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Post' }))
    await waitFor(() => expect(apiMocks.postBoard).toHaveBeenCalledWith(WS, 'my post'))
    await waitFor(() => expect(screen.getByText('my post')).toBeInTheDocument())
    expect(apiMocks.getBoard).toHaveBeenCalledTimes(2)
  })

  it('a superseded refresh cannot clobber a freshly posted feed (#1462 review)', async () => {
    // The initial load is slow; the user posts while it is in flight and
    // the post-triggered refresh resolves first. The delayed initial
    // response must NOT replace the newer feed.
    let resolveInitial: (v: unknown) => void = () => {}
    apiMocks.getBoard
      .mockImplementationOnce(() => new Promise((res) => { resolveInitial = res }))
      .mockResolvedValue({ entries: [entry({ id: 2, text: 'fresh post' })], count: 1 })
    apiMocks.postBoard.mockResolvedValue({ id: 2 })
    render(<BoardView workspace={WS} onClose={() => {}} />)
    await waitFor(() => expect(apiMocks.getBoard).toHaveBeenCalledTimes(1))
    // Post: the post-triggered refresh (second getBoard call) resolves.
    const box = screen.getByLabelText('Post to the agent board')
    fireEvent.change(box, { target: { value: 'fresh post' } })
    fireEvent.click(screen.getByRole('button', { name: /^Post$/ }))
    await waitFor(() =>
      expect(apiMocks.getBoard).toHaveBeenCalledTimes(2))
    await waitFor(() =>
      expect(screen.getByText('fresh post')).toBeInTheDocument())
    // The delayed INITIAL (empty) response lands now - it must be
    // rejected as superseded.
    resolveInitial({ entries: [], count: 0 })
    await new Promise((r) => setTimeout(r, 20))
    expect(screen.getByText('fresh post')).toBeInTheDocument()
  })

  it('text typed while a post is pending survives the post (#1462 review)', async () => {
    apiMocks.getBoard.mockResolvedValue({ entries: [], count: 0 })
    let resolvePost: (v: unknown) => void = () => {}
    apiMocks.postBoard.mockImplementation(
      () => new Promise((res) => { resolvePost = res }))
    render(<BoardView workspace={WS} onClose={() => {}} />)
    await waitFor(() => expect(apiMocks.getBoard).toHaveBeenCalled())
    const box = screen.getByLabelText('Post to the agent board')
    fireEvent.change(box, { target: { value: 'draft A' } })
    fireEvent.click(screen.getByRole('button', { name: /^Post$/ }))
    await waitFor(() => expect(apiMocks.postBoard).toHaveBeenCalled())
    // Type draft B while the post is pending.
    fireEvent.change(box, { target: { value: 'draft B' } })
    resolvePost({ id: 1 })
    await waitFor(() =>
      expect(apiMocks.getBoard).toHaveBeenCalledTimes(2))
    expect((box as HTMLTextAreaElement).value).toBe('draft B')
  })
  it('an edit while the post is pending survives even a newline-only change (#1462 review)', async () => {
    apiMocks.getBoard.mockResolvedValue({ entries: [], count: 0 })
    let resolvePost: (v: unknown) => void = () => {}
    apiMocks.postBoard.mockImplementation(
      () => new Promise((res) => { resolvePost = res }))
    render(<BoardView workspace={WS} onClose={() => {}} />)
    await waitFor(() => expect(apiMocks.getBoard).toHaveBeenCalled())
    const box = screen.getByLabelText('Post to the agent board')
    fireEvent.change(box, { target: { value: 'draft A' } })
    fireEvent.click(screen.getByRole('button', { name: /^Post$/ }))
    await waitFor(() => expect(apiMocks.postBoard).toHaveBeenCalled())
    // A newline-only edit while the post is pending: d.trim() still
    // equals the submitted text, but the draft is no longer the exact
    // string submitted - the user's edit must survive.
    fireEvent.change(box, { target: { value: 'draft A\n' } })
    resolvePost({ id: 1 })
    await waitFor(() =>
      expect(apiMocks.getBoard).toHaveBeenCalledTimes(2))
    expect((box as HTMLTextAreaElement).value).toBe('draft A\n')
  })
  it('Back to chat closes the view', async () => {
    apiMocks.getBoard.mockResolvedValue({ entries: [], count: 0 })
    const onClose = vi.fn()
    render(<BoardView workspace={WS} onClose={onClose} />)
    fireEvent.click(screen.getByRole('button', { name: 'Back to chat' }))
    expect(onClose).toHaveBeenCalled()
  })
})
