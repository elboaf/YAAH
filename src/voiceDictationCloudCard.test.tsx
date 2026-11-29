// Voice dictation cloud (BYOK) fields card (issue #889): the endpoint / key /
// model inputs and explanatory copy, rendered from saved values and edited
// through `onChange` (never a callback prop).
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import { VoiceDictationCloudCard } from './components'

afterEach(() => {
  cleanup()
})

describe('Voice dictation cloud fields card (#889)', () => {
  it('renders the saved endpoint, key, key-saved and model', () => {
    render(
      <VoiceDictationCloudCard
        cloudEndpoint="https://api.openai.com/v1"
        cloudKey="sk-saved-key"
        cloudKeySaved
        cloudModel="whisper-1"
        onChange={vi.fn()}
      />,
    )
    expect(screen.getByLabelText('Cloud transcription endpoint')).toHaveValue(
      'https://api.openai.com/v1',
    )
    expect(screen.getByLabelText('Cloud transcription API key')).toHaveValue(
      'sk-saved-key',
    )
    expect(
      screen.getByLabelText('Cloud transcription model'),
    ).toHaveValue('whisper-1')
  })

  it('edits the endpoint through onChange, not a callback prop', () => {
    const onChange = vi.fn()
    render(
      <VoiceDictationCloudCard
        cloudEndpoint=""
        cloudKey=""
        cloudKeySaved={false}
        cloudModel=""
        onChange={onChange}
      />,
    )
    fireEvent.change(screen.getByLabelText('Cloud transcription endpoint'), {
      target: { value: 'http://192.168.1.10:8080/inference' },
    })
    expect(onChange).toHaveBeenCalledWith({
      cloud_endpoint: 'http://192.168.1.10:8080/inference',
    })
  })

  it('edits the key and model through onChange', () => {
    const onChange = vi.fn()
    render(
      <VoiceDictationCloudCard
        cloudEndpoint=""
        cloudKey=""
        cloudKeySaved={false}
        cloudModel=""
        onChange={onChange}
      />,
    )
    fireEvent.change(screen.getByLabelText('Cloud transcription API key'), {
      target: { value: 'sk-test' },
    })
    expect(onChange).toHaveBeenCalledWith({ cloud_key: 'sk-test' })
    fireEvent.change(screen.getByLabelText('Cloud transcription model'), {
      target: { value: 'whisper-1' },
    })
    expect(onChange).toHaveBeenCalledWith({ cloud_model: 'whisper-1' })
  })

  it('shows the explanatory copy', () => {
    render(
      <VoiceDictationCloudCard
        cloudEndpoint=""
        cloudKey=""
        cloudKeySaved={false}
        cloudModel=""
        onChange={vi.fn()}
      />,
    )
    expect(
      screen.getByText(/OpenAI-compatible \/audio\/transcriptions endpoint/),
    ).toBeTruthy()
  })
})
