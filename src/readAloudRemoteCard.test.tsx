// Read-aloud remote fields card (issue #889): the remote narration fields
// (dialect radio, endpoint, key+model for openai, language+voice for moss,
// explanatory copy) rendered from saved values and edited through
// `onChange` (never a callback prop).
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import { ReadAloudRemoteCard } from './components'

afterEach(() => {
  cleanup()
})

describe('Read-aloud remote fields card (#889)', () => {
  it('renders the saved openai remote values', () => {
    render(
      <ReadAloudRemoteCard
        endpoint="http://herp.local:8081"
        remoteApi="openai"
        apiKey="sk-test"
        apiKeySaved={false}
        model="kokoro"
        mossLang="en"
        mossRef=""
        probing={false}
        remoteModelList={[]}
        remoteVoiceList={[]}
        onChange={vi.fn()}
      />,
    )
    expect(screen.getByLabelText('Remote narration endpoint')).toHaveValue(
      'http://herp.local:8081',
    )
    expect(screen.getByLabelText('Remote narration API key')).toHaveValue(
      'sk-test',
    )
  })

  it('renders the saved moss remote values', () => {
    render(
      <ReadAloudRemoteCard
        endpoint="http://herp.local"
        remoteApi="moss"
        apiKey=""
        apiKeySaved={false}
        model="kokoro"
        mossLang="zh"
        mossRef="ref-123"
        probing={false}
        remoteModelList={[]}
        remoteVoiceList={[]}
        onChange={vi.fn()}
      />,
    )
    expect(screen.getByLabelText('Remote narration endpoint')).toHaveValue(
      'http://herp.local',
    )
    expect(screen.getByLabelText('MOSS language')).toHaveValue('zh')
  })

  it('edits the endpoint through onChange, not a callback prop', () => {
    const onChange = vi.fn()
    render(
      <ReadAloudRemoteCard
        endpoint=""
        remoteApi="openai"
        apiKey=""
        apiKeySaved={false}
        model=""
        mossLang="en"
        mossRef=""
        probing={false}
        remoteModelList={[]}
        remoteVoiceList={[]}
        onChange={onChange}
      />,
    )
    fireEvent.change(screen.getByLabelText('Remote narration endpoint'), {
      target: { value: 'http://new.local' },
    })
    expect(onChange).toHaveBeenCalledWith({ endpoint: 'http://new.local' })
  })

  it('edits the dialect radio through onChange', () => {
    const onChange = vi.fn()
    render(
      <ReadAloudRemoteCard
        endpoint=""
        remoteApi="openai"
        apiKey=""
        apiKeySaved={false}
        model=""
        mossLang="en"
        mossRef=""
        probing={false}
        remoteModelList={[]}
        remoteVoiceList={[]}
        onChange={onChange}
      />,
    )
    fireEvent.click(screen.getByRole('radio', { name: 'MOSS' }))
    expect(onChange).toHaveBeenCalledWith({ remote_api: 'moss' })
  })

  it('shows the explanatory copy', () => {
    render(
      <ReadAloudRemoteCard
        endpoint=""
        remoteApi="openai"
        apiKey=""
        apiKeySaved={false}
        model=""
        mossLang="en"
        mossRef=""
        probing={false}
        remoteModelList={[]}
        remoteVoiceList={[]}
        onChange={vi.fn()}
      />,
    )
    expect(
      screen.getByText(/Standard OpenAI-compatible \/v1\/audio\/speech endpoint/),
    ).toBeTruthy()
  })
})
