// Peer-note chip tests (#1333): a note that crossed between chats lands
// in the transcript as a labeled peer-note chip - the sender named in the
// chip line, the note body visible by default (a note is short by
// contract: the 4,000-character cap). Ordinary user messages render as
// normal bubbles; a scheduled fire's agent_prompt row keeps its own chip.
// Run: npx vitest run src/peerNoteChip.test.tsx
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { MessageView } from './components'

afterEach(() => {
  cleanup()
})

describe('peer note chip (#1333)', () => {
  const note = {
    id: 'db1',
    role: 'user' as const,
    content: "[peer note from 'chat A' (conversation 3)]\nschema changed: orders.amount is now minor units",
    meta: {
      peer_note: { sender_conv_id: 3, sender_name: 'chat A' },
    },
  }

  it('renders a labeled chip naming the sender, body visible', () => {
    const { container } = render(<MessageView msg={note} />)
    expect(screen.getByText(/Peer note/)).toBeTruthy()
    // The sender is named in the chip line; the note body is short by
    // contract - shown, not collapsed.
    expect(container.textContent).toContain('chat A')
    expect(container.textContent).toContain('orders.amount is now minor units')
    expect(container.querySelector('[data-peer-note-chip]')).toBeTruthy()
  })

  it('falls back to a neutral label when the sender name is missing', () => {
    const anon = {
      ...note,
      id: 'db2',
      meta: { peer_note: { sender_conv_id: null, sender_name: '' } },
    }
    const { container } = render(<MessageView msg={anon} />)
    expect(container.textContent).toContain('another chat')
  })

  it('an ordinary user message renders as a bubble, no peer chip', () => {
    const typed = { id: 'db3', role: 'user' as const, content: 'hello there' }
    const { container } = render(<MessageView msg={typed} />)
    expect(screen.queryByText(/Peer note/)).toBeNull()
    expect(container.textContent).toContain('hello there')
  })
})