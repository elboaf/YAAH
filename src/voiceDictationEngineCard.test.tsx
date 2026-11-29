// Voice dictation engine Settings card (issue #889): a "local whisper" /
// "cloud (BYOK)" radio toggle that renders the saved engine and edits
// through `onEngine`, never a callback prop.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import { VoiceDictationEngineCard } from './components'

afterEach(() => {
  cleanup()
})

describe('Voice dictation engine settings card (#889)', () => {
  it('renders the local engine as selected', () => {
    render(
      <VoiceDictationEngineCard
        engine="local"
        localReady={false}
        localModel={null}
        onEngine={vi.fn()}
      />,
    )
    expect(screen.getByRole('radio', { name: 'local whisper' })).toHaveAttribute(
      'aria-checked',
      'true',
    )
    expect(screen.getByRole('radio', { name: 'cloud (BYOK)' })).toHaveAttribute(
      'aria-checked',
      'false',
    )
  })

  it('renders the cloud engine as selected', () => {
    render(
      <VoiceDictationEngineCard
        engine="cloud"
        localReady={false}
        localModel={null}
        onEngine={vi.fn()}
      />,
    )
    expect(screen.getByRole('radio', { name: 'cloud (BYOK)' })).toHaveAttribute(
      'aria-checked',
      'true',
    )
  })

  it('edits through onEngine, not a callback prop', () => {
    const onEngine = vi.fn()
    render(
      <VoiceDictationEngineCard
        engine="local"
        localReady={false}
        localModel={null}
        onEngine={onEngine}
      />,
    )
    fireEvent.click(screen.getByRole('radio', { name: 'cloud (BYOK)' }))
    expect(onEngine).toHaveBeenCalledWith('cloud')
  })
})
