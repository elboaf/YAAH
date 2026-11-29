// Read-aloud engine Settings card (issue #889): a "local (on-device)" /
// "remote (OpenAI-compatible)" radio toggle that renders the saved engine and
// edits through `onEngine`, never a callback prop.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import { ReadAloudEngineCard } from './components'

afterEach(() => {
  cleanup()
})

describe('Read-aloud engine settings card (#889)', () => {
  it('renders the local engine as selected', () => {
    render(
      <ReadAloudEngineCard
        engine="local"
        onEngine={vi.fn()}
      />,
    )
    expect(screen.getByRole('radio', { name: 'local (on-device)' })).toHaveAttribute(
      'aria-checked',
      'true',
    )
    expect(screen.getByRole('radio', { name: 'remote (OpenAI-compatible)' })).toHaveAttribute(
      'aria-checked',
      'false',
    )
  })

  it('renders the remote engine as selected', () => {
    render(
      <ReadAloudEngineCard
        engine="remote"
        onEngine={vi.fn()}
      />,
    )
    expect(screen.getByRole('radio', { name: 'remote (OpenAI-compatible)' })).toHaveAttribute(
      'aria-checked',
      'true',
    )
    expect(screen.getByRole('radio', { name: 'local (on-device)' })).toHaveAttribute(
      'aria-checked',
      'false',
    )
  })

  it('edits through onEngine, not a callback prop', () => {
    const onEngine = vi.fn()
    render(
      <ReadAloudEngineCard
        engine="local"
        onEngine={onEngine}
      />,
    )
    fireEvent.click(screen.getByRole('radio', { name: 'remote (OpenAI-compatible)' }))
    expect(onEngine).toHaveBeenCalledWith('remote')
  })
})
