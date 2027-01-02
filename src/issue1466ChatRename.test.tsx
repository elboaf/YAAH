// Issue #1466: user-set chat rename. The row gets a "Rename" item in the
// … menu (normal chats only - the prop is simply absent for agent rows);
// picking it turns the title slot into an inline input. Enter saves,
// Esc cancels, blur commits; empty or unchanged input is a cancel (no
// silent empty string). The committed name reaches the parent through
// onRename - the optimistic row update and the cosmetic PATCH live there.

import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'

import { ConversationRow } from './components'
import { useAgent } from './store'

const baseConv = { id: 7, title: 'Chat seven', updated_at: '2026-01-01T00:00:00Z' }

const renderRow = (props: Partial<React.ComponentProps<typeof ConversationRow>> = {}) => {
  const onRename = vi.fn()
  render(
    <ConversationRow
      conv={baseConv}
      active={false}
      running={false}
      blocked={false}
      finished={null}
      menuOpen={false}
      setMenuOpen={vi.fn()}
      onOpen={() => {}}
      onExport={() => {}}
      onSys={() => {}}
      onDelete={() => {}}
      onRename={onRename}
      {...props}
    />,
  )
  return { onRename, ...props }
}

const openMenuAndClickRename = (onOpen: () => void = () => {}) => {
  const onRename = vi.fn()
  const setMenuOpen = vi.fn()
  render(
    <ConversationRow
      conv={baseConv}
      active={false}
      running={false}
      blocked={false}
      finished={null}
      menuOpen={true}
      setMenuOpen={setMenuOpen}
      onOpen={onOpen}
      onExport={() => {}}
      onSys={() => {}}
      onDelete={() => {}}
      onRename={onRename}
    />,
  )
  fireEvent.click(screen.getByText('Rename'))
  return { onRename, setMenuOpen }
}

afterEach(() => cleanup())

describe('chat rename (#1466)', () => {
  it('the … menu carries a Rename item; picking it starts the inline edit', () => {
    const { setMenuOpen } = openMenuAndClickRename()
    expect(setMenuOpen).toHaveBeenCalledWith(false)
    expect(screen.getByRole('textbox', { name: 'Rename conversation' })).toBeTruthy()
  })

  it('no Rename item without onRename (agent rows stay named by their agent)', () => {
    render(
      <ConversationRow
        conv={baseConv}
        active={false}
        running={false}
        blocked={false}
        finished={null}
        menuOpen={true}
        setMenuOpen={vi.fn()}
        onOpen={() => {}}
        onExport={() => {}}
        onSys={() => {}}
        onDelete={() => {}}
      />,
    )
    expect(screen.queryByText('Rename')).toBeNull()
  })

  it('Enter commits the trimmed new name through onRename', () => {
    const { onRename } = openMenuAndClickRename()
    const input = screen.getByRole('textbox', { name: 'Rename conversation' })
    fireEvent.change(input, { target: { value: '  Deploy notes  ' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(onRename).toHaveBeenCalledWith('Deploy notes')
    expect(screen.queryByRole('textbox', { name: 'Rename conversation' })).toBeNull()
  })

  it('blur commits the edited name', () => {
    const { onRename } = openMenuAndClickRename()
    const input = screen.getByRole('textbox', { name: 'Rename conversation' })
    fireEvent.change(input, { target: { value: 'Renamed by blur' } })
    fireEvent.blur(input)
    expect(onRename).toHaveBeenCalledWith('Renamed by blur')
  })

  it('Esc cancels - no write', () => {
    const { onRename } = openMenuAndClickRename()
    const input = screen.getByRole('textbox', { name: 'Rename conversation' })
    fireEvent.change(input, { target: { value: 'Throwaway' } })
    fireEvent.keyDown(input, { key: 'Escape' })
    expect(onRename).not.toHaveBeenCalled()
    expect(screen.queryByRole('textbox', { name: 'Rename conversation' })).toBeNull()
  })

  it('empty input is a cancel - never a silent empty title', () => {
    const { onRename } = openMenuAndClickRename()
    const input = screen.getByRole('textbox', { name: 'Rename conversation' })
    fireEvent.change(input, { target: { value: '   ' } })
    fireEvent.blur(input)
    expect(onRename).not.toHaveBeenCalled()
  })

  it('unchanged input is a cancel', () => {
    const { onRename } = openMenuAndClickRename()
    const input = screen.getByRole('textbox', { name: 'Rename conversation' })
    fireEvent.blur(input) // untouched defaultValue = the current title
    expect(onRename).not.toHaveBeenCalled()
  })

  it('the input never opens the chat (row click does not fire from inside)', () => {
    const onOpen = vi.fn()
    // #1466 review: the spy rides the rendered row - without this wiring the
    // assertion could never observe a propagation regression.
    const { onRename } = openMenuAndClickRename(onOpen)
    const input = screen.getByRole('textbox', { name: 'Rename conversation' })
    fireEvent.click(input)
    expect(onOpen).not.toHaveBeenCalled()
    expect(onRename).not.toHaveBeenCalled()
  })

  it('Enter during an IME composition does not commit (isComposing)', () => {
    const { onRename } = openMenuAndClickRename()
    const input = screen.getByRole('textbox', { name: 'Rename conversation' })
    fireEvent.change(input, { target: { value: 'IME name' } })
    // #1466 review: a composition-confirmation Enter must not commit -
    // the user is still picking characters.
    fireEvent.keyDown(input, { key: 'Enter', code: 'Enter', isComposing: true })
    expect(onRename).not.toHaveBeenCalled()
    expect(screen.getByRole('textbox', { name: 'Rename conversation' })).toBeTruthy()
    // The ordinary Enter after composition ends still commits.
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(onRename).toHaveBeenCalledWith('IME name')
  })

  // #1466 review round: the bot's re-check demanded the snapshot survive a
  // live title update that re-renders the row mid-edit.
  it('a live title update mid-edit does not turn an untouched blur into a rename', () => {
    const { onRename } = openMenuAndClickRename()
    const input = screen.getByRole('textbox', { name: 'Rename conversation' })
    // A live title update arrives while the untouched editor is open - the
    // row re-renders with the new store value.
    act(() => {
      useAgent.getState().setTitle(7, 'Renamed mid-edit')
    })
    expect(screen.getByRole('textbox', { name: 'Rename conversation' })).toBeTruthy()
    // Blur WITHOUT typing: the input still holds the title from edit start,
    // and the unchanged-check must compare against that snapshot - so this
    // is a cancel, never an unintended rename restoring the older title.
    fireEvent.blur(input)
    expect(onRename).not.toHaveBeenCalled()
  })
})