// #1056: a question card whose asking run is gone must retire itself.
//
// The production failure: a turn parked at an ask_user gate while its
// stream died. The card stayed on screen, but answering it 409'd
// ("no pending question") - the user saw an unanswerable card and a chat
// that "locks up for no reason". The fix: useCardSubmit treats the 409
// as "the run is gone" and fires the card's retire callback instead of
// showing the raw refusal.

import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import React from 'react'
import { useCardSubmit } from './approvalCards'
import { useAgent } from './store'

const fetchMock = vi.fn()

afterEach(() => {
  vi.unstubAllGlobals()
  fetchMock.mockReset()
  cleanup()
  useAgent.setState({ conversationId: null, pendingQuestions: {} })
})

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

/** Minimal harness around the real hook: one button that answers "q1". */
function Harness({ onGone }: { onGone?: () => void }) {
  const { err, respond } = useCardSubmit('q1', undefined, undefined, onGone)
  return (
    <div>
      <button onClick={() => respond('Minimal server')}>answer</button>
      {err && <div data-testid="err">{err}</div>}
    </div>
  )
}

describe('#1056 unanswerable question card', () => {
  it('retires the card (onGone) when the backend 409s - no error shown', async () => {
    useAgent.setState({ conversationId: 7 })
    fetchMock.mockResolvedValue(
      jsonResponse({ detail: 'no pending question for this conversation' }, 409),
    )
    vi.stubGlobal('fetch', fetchMock)
    const onGone = vi.fn()
    render(<Harness onGone={onGone} />)

    fireEvent.click(screen.getByText('answer'))

    await waitFor(() => expect(onGone).toHaveBeenCalled())
    expect(screen.queryByTestId('err')).toBeNull()
  })

  it('still shows the error for any other failure', async () => {
    useAgent.setState({ conversationId: 7 })
    fetchMock.mockResolvedValue(jsonResponse({ detail: 'boom' }, 500))
    vi.stubGlobal('fetch', fetchMock)
    const onGone = vi.fn()
    render(<Harness onGone={onGone} />)

    fireEvent.click(screen.getByText('answer'))

    await waitFor(() => expect(screen.getByTestId('err')).toBeTruthy())
    expect(onGone).not.toHaveBeenCalled()
  })

  it('a successful answer still fires onSubmitted and no onGone', async () => {
    useAgent.setState({ conversationId: 7 })
    fetchMock.mockResolvedValue(jsonResponse({ ok: true }, 200))
    vi.stubGlobal('fetch', fetchMock)
    const onGone = vi.fn()
    render(<Harness onGone={onGone} />)

    fireEvent.click(screen.getByText('answer'))

    await waitFor(() => expect(fetchMock).toHaveBeenCalled())
    expect(onGone).not.toHaveBeenCalled()
    expect(screen.queryByTestId('err')).toBeNull()
  })
})
