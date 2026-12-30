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

  it('amber dot + count while entries newer than the read mark exist', async () => {
    apiMocks.getBoardCount.mockResolvedValue({
      count: 9,
      new_count: 0,
      latest: entry({ id: 9 }),
    })
    // No read mark stored yet: everything is unread.
    render(<BoardTicker workspace={WS} />)
    await waitFor(() => expect(screen.getAllByText('9').length).toBeGreaterThan(0))
    // No read mark: the newest entry is unread -> amber with the count.
    const btn = screen.getByRole('button', { name: /agent board/i })
    expect(btn.getAttribute('aria-label')).toMatch(/9 new entries/)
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

  it('Back to chat closes the view', async () => {
    apiMocks.getBoard.mockResolvedValue({ entries: [], count: 0 })
    const onClose = vi.fn()
    render(<BoardView workspace={WS} onClose={onClose} />)
    fireEvent.click(screen.getByRole('button', { name: 'Back to chat' }))
    expect(onClose).toHaveBeenCalled()
  })
})
