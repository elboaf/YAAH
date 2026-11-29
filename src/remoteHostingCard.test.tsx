// Remote hosting settings card (issue #889): the "let other YAAH instances on
// this network use this machine" control — an enable checkbox plus the
// passphrase and display-name fields, rendered from the draft and edited only
// through `onToggle` / `onPassphrase` / `onDisplayName`, never a callback prop.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import { RemoteHostingCard } from './components'

afterEach(() => {
  cleanup()
})

describe('Remote hosting settings card (#889)', () => {
  it('renders the enable label', () => {
    render(
      <RemoteHostingCard
        hostingEnabled
        passphrase=""
        displayName=""
        onToggle={vi.fn()}
        onPassphrase={vi.fn()}
        onDisplayName={vi.fn()}
      />,
    )
    expect(
      screen.getByText('Let other YAAH instances on this network use this machine'),
    ).toBeTruthy()
  })

  it('renders the passphrase and display-name fields when enabled', () => {
    render(
      <RemoteHostingCard
        hostingEnabled
        passphrase="secret"
        displayName="host-1"
        onToggle={vi.fn()}
        onPassphrase={vi.fn()}
        onDisplayName={vi.fn()}
      />,
    )
    expect(screen.getByLabelText('Hosting passphrase')).toBeTruthy()
    expect(screen.getByLabelText('Host display name')).toBeTruthy()
  })

  it('hides the passphrase and display-name fields when disabled', () => {
    render(
      <RemoteHostingCard
        hostingEnabled={false}
        passphrase=""
        displayName=""
        onToggle={vi.fn()}
        onPassphrase={vi.fn()}
        onDisplayName={vi.fn()}
      />,
    )
    expect(screen.queryByLabelText('Hosting passphrase')).toBeNull()
    expect(screen.queryByLabelText('Host display name')).toBeNull()
  })

  it('calls onToggle when the checkbox is toggled', () => {
    const onToggle = vi.fn()
    render(
      <RemoteHostingCard
        hostingEnabled
        passphrase=""
        displayName=""
        onToggle={onToggle}
        onPassphrase={vi.fn()}
        onDisplayName={vi.fn()}
      />,
    )
    fireEvent.click(screen.getByLabelText('Let other YAAH instances on this network use this machine'))
    expect(onToggle).toHaveBeenCalledTimes(1)
  })

  it('calls onPassphrase when the passphrase field is edited', () => {
    const onPassphrase = vi.fn()
    render(
      <RemoteHostingCard
        hostingEnabled
        passphrase=""
        displayName=""
        onToggle={vi.fn()}
        onPassphrase={onPassphrase}
        onDisplayName={vi.fn()}
      />,
    )
    fireEvent.change(screen.getByLabelText('Hosting passphrase'), {
      target: { value: 'new-pass' },
    })
    expect(onPassphrase).toHaveBeenCalledWith('new-pass')
  })

  it('calls onDisplayName when the display-name field is edited', () => {
    const onDisplayName = vi.fn()
    render(
      <RemoteHostingCard
        hostingEnabled
        passphrase=""
        displayName=""
        onToggle={vi.fn()}
        onPassphrase={vi.fn()}
        onDisplayName={onDisplayName}
      />,
    )
    fireEvent.change(screen.getByLabelText('Host display name'), {
      target: { value: 'my-host' },
    })
    expect(onDisplayName).toHaveBeenCalledWith('my-host')
  })

  it('shows the explanatory copy', () => {
    render(
      <RemoteHostingCard
        hostingEnabled
        passphrase=""
        displayName=""
        onToggle={vi.fn()}
        onPassphrase={vi.fn()}
        onDisplayName={vi.fn()}
      />,
    )
    expect(
      screen.getByText(/Workspace tools \(shell, files, git\) of a connected client/),
    ).toBeTruthy()
  })
})
