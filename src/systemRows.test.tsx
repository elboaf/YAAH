// The system-row renderer must not paint every role='system' line red.
// Red is reserved for failures; structured rows (file changes) and genuine
// failure markers render distinctly.

import { describe, expect, it, afterEach } from 'vitest'
import { render, screen, cleanup, fireEvent } from '@testing-library/react'
import { MessageView } from './components'
import type { ChatMessage } from './store'

const sys = (content: string): ChatMessage => ({ id: 's1', role: 'system', content })

afterEach(() => cleanup())

describe('persisted system rows', () => {
  it('renders a collapsed run summary that expands to per-file line changes', () => {
    render(
      <MessageView
        msg={sys(
          JSON.stringify({
            file_changes: {
              files: [
                { path: 'src/App.tsx', added: 3, deleted: 1 },
                { path: 'package.json', added: 1, deleted: 1 },
              ],
              added: 4,
              deleted: 2,
            },
          }),
        )}
      />,
    )
    const chip = screen.getByRole('button', { name: /2 files changed\+4-2/ })
    expect(chip.getAttribute('aria-expanded')).toBe('false')
    expect(screen.queryByText('package.json')).toBeNull()
    fireEvent.click(chip)
    expect(chip.getAttribute('aria-expanded')).toBe('true')
    expect(screen.getByText('package.json')).toBeTruthy()
    expect(screen.getByText('src/App.tsx')).toBeTruthy()
  })

  it('renders no location segment - the direct world has ONE tree (#361)', () => {
    render(
      <MessageView
        msg={sys(
          JSON.stringify({
            file_changes: {
              files: [{ path: 'src/App.tsx', added: 3, deleted: 1 }],
              added: 3,
              deleted: 1,
              commit: '821438d',
              extra_commits: 0,
            },
          }),
        )}
      />,
    )
    expect(screen.queryByText(/worktree/)).toBeNull()
  })

  it('legacy summaries without location fields still render', () => {
    render(
      <MessageView
        msg={sys(
          JSON.stringify({
            file_changes: {
              files: [{ path: 'src/App.tsx', added: 3, deleted: 1 }],
              added: 3,
              deleted: 1,
            },
          }),
        )}
      />,
    )
    expect(screen.getByRole('button', { name: /1 file changed\+3-1/ })).toBeTruthy()
    expect(screen.queryByText(/worktree/)).toBeNull()
  })

  it('shows the short commit sha when the run was committed', () => {
    render(
      <MessageView
        msg={sys(
          JSON.stringify({
            file_changes: {
              files: [{ path: 'src/App.tsx', added: 3, deleted: 1 }],
              added: 3,
              deleted: 1,
              commit: '821438d',
              extra_commits: 2,
            },
          }),
        )}
      />,
    )
    const chip = screen.getByRole('button', { name: /821438d/ })
    expect(chip.textContent).toMatch(/\+2 more/)
  })

  // #1362: the live-writer collision marker on the file-change row.
  it('shows the live-writer collision marker when another chat is in flight', () => {
    render(
      <MessageView
        msg={sys(
          JSON.stringify({
            file_changes: {
              files: [{ path: 'src/App.tsx', added: 3, deleted: 1 }],
              added: 3,
              deleted: 1,
              collisions: [{ conversation_id: 481, title: 'refactor the parser' }],
            },
          }),
        )}
      />,
    )
    const chip = screen.getByRole('button', { name: /1 file changed\+3-1/ })
    expect(chip.textContent).toMatch(/live writer/)
    const marker = screen.getByText(/live writer/)
    expect(marker.getAttribute('title')).toMatch(/shell-made changes are not journaled/)
    // #1362 review round: the marker names the colliding chat by title.
    expect(marker.textContent).toMatch(/refactor the parser/)
  })

  it('falls back to the chat id when the colliding chat has no title', () => {
    render(
      <MessageView
        msg={sys(
          JSON.stringify({
            file_changes: {
              files: [{ path: 'src/App.tsx', added: 3, deleted: 1 }],
              added: 3,
              deleted: 1,
              collisions: [{ conversation_id: 481 }],
            },
          }),
        )}
      />,
    )
    const marker = screen.getByText(/live writer/)
    expect(marker.textContent).toMatch(/chat 481/)
  })

  it('shows no collision marker for a quiet run', () => {
    render(
      <MessageView
        msg={sys(
          JSON.stringify({
            file_changes: {
              files: [{ path: 'src/App.tsx', added: 3, deleted: 1 }],
              added: 3,
              deleted: 1,
            },
          }),
        )}
      />,
    )
    const chip = screen.getByRole('button', { name: /1 file changed\+3-1/ })
    expect(chip.textContent).not.toMatch(/live writer/)
  })

  it('shows "not committed" when changes stayed uncommitted', () => {
    render(
      <MessageView
        msg={sys(
          JSON.stringify({
            file_changes: {
              files: [{ path: 'src/App.tsx', added: 3, deleted: 1 }],
              added: 3,
              deleted: 1,
              commit: null,
              extra_commits: 0,
            },
          }),
        )}
      />,
    )
    expect(screen.getByRole('button', { name: /not committed/ })).toBeTruthy()
  })

  it('legacy summaries without commit fields still render', () => {
    render(
      <MessageView
        msg={sys(
          JSON.stringify({
            file_changes: {
              files: [{ path: 'src/App.tsx', added: 3, deleted: 1 }],
              added: 3,
              deleted: 1,
            },
          }),
        )}
      />,
    )
    expect(screen.getByRole('button', { name: /1 file changed\+3-1/ })).toBeTruthy()
    expect(screen.queryByText(/not committed/)).toBeNull()
  })

  it('keeps genuine failure markers red (\u26a0 + turn failed)', () => {
    render(<MessageView msg={sys('turn failed: RuntimeError: provider down')} />)
    expect(screen.getByText(/turn failed/)).toBeTruthy()
    expect(screen.getByText('\u26a0')).toBeTruthy()
  })

  it('a malformed system row falls back to the failure-marker rendering', () => {
    render(<MessageView msg={sys('{not json')} />)
    expect(screen.getByText('\u26a0')).toBeTruthy()
  })
})