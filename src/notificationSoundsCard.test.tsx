// Notification sounds Settings card (issue #889): a single checkbox that
// renders the saved flag and edits through `onChange`, never a callback prop.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import { NotificationSoundsCard } from './components'

afterEach(() => {
  cleanup()
})

describe('Notification sounds settings card (#889)', () => {
  it('renders the saved enabled state', () => {
    render(
      <NotificationSoundsCard enabled={true} onChange={vi.fn()} />,
    )
    expect(screen.getByLabelText(/Chime when a run finishes/)).toBeChecked()
  })

  it('renders the disabled state', () => {
    render(
      <NotificationSoundsCard enabled={false} onChange={vi.fn()} />,
    )
    expect(screen.getByLabelText(/Chime when a run finishes/)).not.toBeChecked()
  })

  it('edits through onChange, not a callback prop', () => {
    const onChange = vi.fn()
    render(<NotificationSoundsCard enabled={true} onChange={onChange} />)
    fireEvent.click(screen.getByLabelText(/Chime when a run finishes/))
    expect(onChange).toHaveBeenCalledWith(false)
  })

  it('shows the explanatory copy', () => {
    render(<NotificationSoundsCard enabled={false} onChange={vi.fn()} />)
    expect(screen.getByText(/question chime only plays while the window is unfocused/)).toBeTruthy()
  })
})
