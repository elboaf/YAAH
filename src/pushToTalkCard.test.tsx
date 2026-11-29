// Push-to-talk hotkey Settings card (issue #889): a "set hotkey" / "off"
// control that renders the saved hotkey and edits through `onSetHotkey` /
// `onClearHotkey`, never a callback prop.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import { PushToTalkCard } from './components'

afterEach(() => {
  cleanup()
})

describe('Push-to-talk hotkey settings card (#889)', () => {
  it('renders the saved hotkey', () => {
    render(<PushToTalkCard hotkey="Ctrl+Shift+A" capturing={false} onSetHotkey={vi.fn()} onClearHotkey={vi.fn()} />)
    expect(screen.getByText('Ctrl+Shift+A')).toBeTruthy()
  })

  it('renders the set-hotkey label when no hotkey is saved', () => {
    render(<PushToTalkCard hotkey="" capturing={false} onSetHotkey={vi.fn()} onClearHotkey={vi.fn()} />)
    expect(screen.getByText('set hotkey')).toBeTruthy()
  })

  it('calls onSetHotkey when the record button is pressed', () => {
    const onSetHotkey = vi.fn()
    render(<PushToTalkCard hotkey="" capturing={false} onSetHotkey={onSetHotkey} onClearHotkey={vi.fn()} />)
    fireEvent.click(screen.getByLabelText('Record push-to-talk hotkey'))
    expect(onSetHotkey).toHaveBeenCalledTimes(1)
  })

  it('calls onClearHotkey when the off button is pressed', () => {
    const onClearHotkey = vi.fn()
    render(<PushToTalkCard hotkey="Ctrl+Shift+A" capturing={false} onSetHotkey={vi.fn()} onClearHotkey={onClearHotkey} />)
    fireEvent.click(screen.getByLabelText('Disable push-to-talk hotkey'))
    expect(onClearHotkey).toHaveBeenCalledTimes(1)
  })

  it('shows the explanatory copy', () => {
    render(<PushToTalkCard hotkey="" capturing={false} onSetHotkey={vi.fn()} onClearHotkey={vi.fn()} />)
    expect(screen.getByText(/Hold the key to record, release to transcribe and send/)).toBeTruthy()
  })
})
