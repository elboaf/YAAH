// #1456 (ez-grill, Variation C): the ask_round card - a whole grilling
// round on one card. Pins: recommended-only rows, click-to-expand inline
// options, the amber `picked` badge on swaps, the changed-count footer,
// one approve submitting every answer as a JSON payload, and the tape
// ingestion of an ask_round tool_start.

import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import React from 'react'
import { useAgent, tapeQuestionAction, normalizeRoundQuestions, resolveRecommended } from './store'
import { AskRoundCard, matchOptionLabel, resolveRoundHit } from './components'

const fetchMock = vi.fn()

afterEach(() => {
  vi.unstubAllGlobals()
  fetchMock.mockReset()
  cleanup()
  useAgent.setState({ conversationId: null, pendingQuestions: {} })
})

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

const ROUND = {
  callId: 'r1',
  question: '',
  options: [],
  round: [
    {
      question: 'Test on the VM harness?',
      options: [{ label: 'VM harness', description: 'isolated' }, { label: 'Myself', description: 'fast' }],
      recommended: 'VM harness',
    },
    {
      question: 'Commit directly?',
      options: [{ label: 'Yes' }, { label: 'No' }],
      recommended: '1',
    },
  ],
  convKey: '7',
}

function setup() {
  useAgent.setState({ conversationId: 7 })
  fetchMock.mockResolvedValue(jsonResponse({ ok: true }))
  vi.stubGlobal('fetch', fetchMock)
}

describe('resolveRecommended / normalizeRoundQuestions', () => {
  it('resolves a label recommendation', () => {
    expect(resolveRecommended(ROUND.round[0])).toBe('VM harness')
  })
  it('resolves an index-as-string recommendation', () => {
    expect(resolveRecommended(ROUND.round[1])).toBe('No')
  })
  it('degrades an unknown recommendation to undefined', () => {
    expect(resolveRecommended({ question: 'q', options: [{ label: 'A' }], recommended: 'ZZZ' })).toBeUndefined()
  })
  // #1456 review: Number('') is 0 - a blank recommendation must NOT
  // silently pre-select option 0.
  it('leaves a blank recommendation unanswered', () => {
    expect(resolveRecommended({ question: 'q', options: [{ label: 'A' }, { label: 'B' }], recommended: '' })).toBeUndefined()
    expect(resolveRecommended({ question: 'q', options: [{ label: 'A' }, { label: 'B' }], recommended: '  ' })).toBeUndefined()
  })
  it('normalizes a malformed questions payload to []', () => {
    expect(normalizeRoundQuestions('nope')).toEqual([])
    expect(normalizeRoundQuestions([null, { question: '' }, { question: 'q', options: 'bad', recommended: 5 }]))
      .toEqual([{ question: 'q', options: [] }])
  })
})

describe('AskRoundCard', () => {
  it('shows only the recommended answer per row, with the hidden count', () => {
    setup()
    render(<AskRoundCard pending={ROUND} />)
    expect(screen.getByText('VM harness')).toBeTruthy()
    expect(screen.getByText('No')).toBeTruthy()
    // Alternatives stay hidden until the row is clicked.
    expect(screen.queryByText('Myself')).toBeNull()
    expect(screen.getAllByText(/\+2 ›/).length).toBe(2)
  })

  it('click expands the row inline; picking an alternative carries the amber picked badge and updates the footer', async () => {
    setup()
    render(<AskRoundCard pending={ROUND} />)
    fireEvent.click(screen.getByText('Test on the VM harness?'))
    fireEvent.click(screen.getByText('Myself'))
    expect(screen.getByText('picked')).toBeTruthy()
    expect(screen.getByText(/1 of 2 changed/)).toBeTruthy()
  })

  it('approve submits ONE request carrying every answer as a JSON payload', async () => {
    setup()
    render(<AskRoundCard pending={ROUND} />)
    fireEvent.click(screen.getByText('Commit directly?'))
    fireEvent.click(screen.getByText('Yes')) // swap the recommendation ("No")
    fireEvent.click(screen.getByText(/approve all 2/))
    await waitFor(() => expect(fetchMock).toHaveBeenCalled())
    const [url, init] = fetchMock.mock.calls[0]
    expect(String(url)).toContain('/api/conversations/7/answer')
    const body = JSON.parse((init as RequestInit).body as string)
    expect(body.call_id).toBe('r1')
    const payload = JSON.parse(body.answer)
    expect(payload).toEqual([
      { question: 'Test on the VM harness?', answer: 'VM harness', changed: false },
      { question: 'Commit directly?', answer: 'Yes', changed: true },
    ])
  })

  it('a 409 retires the card (the asking run is gone)', async () => {
    setup()
    // #1456 review: seed the store entry the card retires - without the
    // seed the assertion passes vacuously (an entry that was never there
    // reads as null either way), so removing the 409 handler would still
    // pass.
    useAgent.setState({ pendingQuestions: { '7': ROUND } })
    expect(useAgent.getState().pendingQuestions['7']).toBeTruthy()
    fetchMock.mockResolvedValue(jsonResponse({ detail: 'no pending question' }, 409))
    render(<AskRoundCard pending={ROUND} />)
    fireEvent.click(screen.getByText(/approve all 2/))
    await waitFor(() => expect(fetchMock).toHaveBeenCalled())
    await waitFor(() =>
      expect(useAgent.getState().pendingQuestions['7'] ?? null).toBeNull(),
    )
  })
})

describe('round dictate-before-approve (#1456 review round 2)', () => {
  const onceDictated = (): Promise<boolean> =>
    new Promise((resolve) => {
      const onDictated = (e: Event) => {
        window.removeEventListener('yaah-round-dictated', onDictated)
        resolve((e as CustomEvent<{ applied: boolean }>).detail.applied)
      }
      window.addEventListener('yaah-round-dictated', onDictated)
    })
  it('a shared label heard plainly never fuzzy-collapses to a sibling ("yes" stays "Yes", not "No")', () => {
    // Step 3's floor (>=4 chars) skips short labels, and "no" sits at
    // Levenshtein 1 from "yes" - the exact-match-before-fuzzy pass must
    // pin the plain word to its own label.
    expect(matchOptionLabel('yes', ['Yes', 'No'])).toBe('Yes')
    expect(matchOptionLabel('no', ['Yes', 'No'])).toBe('No')
  })

  it('the card applies a dictated transcript to the right row, then Enter approves the applied answer', async () => {
    setup()
    render(<AskRoundCard pending={ROUND} />)
    // The composer's Enter path: dispatch the dictate, then approve once
    // the card reports the answer was applied (the handshake the real
    // composer wires). The transcript carries the question prefix exactly
    // as the PTT router's prefixed-label match returns it.
    const dictated = onceDictated()
    window.dispatchEvent(new CustomEvent('yaah-round-dictate', {
      detail: { callId: 'r1', text: 'Test on the VM harness? — Myself', requestId: 1 },
    }))
    expect(await dictated).toBe(true)
    await waitFor(() => expect(screen.getByText('picked')).toBeTruthy())
    // The composer half of the handshake (approve after the applied
    // report) lives in the app component; here we dispatch the approve
    // the same way and check the SUBMITTED payload carries the applied
    // answer, not the pre-dictation picks.
    window.dispatchEvent(new CustomEvent('yaah-round-approve', { detail: { callId: 'r1' } }))
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1))
    // #1477 review (re-check): afterEach already mockResets fetchMock,
    // so no prior test's call can leak in; read the LAST call anyway -
    // if a stale-closure duplicate ever fires, the earlier wrong
    // submission cannot stand in for this test's.
    const [, init] = fetchMock.mock.calls[fetchMock.mock.calls.length - 1]
    const payload = JSON.parse((init as RequestInit).body as string).answer
    expect(JSON.parse(payload as string)).toEqual([
      { question: 'Test on the VM harness?', answer: 'Myself', changed: true },
      { question: 'Commit directly?', answer: 'No', changed: false },
    ])
  })

  it('a dictated transcript that matches nothing reports applied=false and changes no pick', async () => {
    setup()
    render(<AskRoundCard pending={ROUND} />)
    const dictated = onceDictated()
    window.dispatchEvent(new CustomEvent('yaah-round-dictate', {
      detail: { callId: 'r1', text: 'purple elephant', requestId: 2 },
    }))
    // The card reports applied=false, so the composer's handshake never
    // dispatches the approve: nothing is submitted on this path at all.
    expect(await dictated).toBe(false)
    expect(fetchMock).not.toHaveBeenCalled()
    // No row shows the swapped-pick badge - the transcript changed no
    // answer; the pre-filled recommendations stand.
    expect(screen.queryByText('picked')).toBeNull()
    expect(screen.getByText('VM harness')).toBeTruthy()
  })

  // #1456 review round 3: shared labels across rows. The router carries
  // the matched PAIR (question — label); the card resolves the pair
  // directly instead of re-finding the row by bare label.
  const SHARED = {
    callId: 'r2',
    question: '',
    options: [],
    round: [
      {
        question: 'Commit directly?',
        options: [{ label: 'Yes' }, { label: 'No' }],
        recommended: 'Yes',
      },
      {
        question: 'Push after commit?',
        options: [{ label: 'Yes' }, { label: 'No' }],
        recommended: 'Yes',
      },
    ],
    convKey: '7',
  }

  it('a shared label routes to the row the router paired it with (card path)', async () => {
    setup()
    render(<AskRoundCard pending={SHARED} />)
    // The router's prefixed hit names BOTH rows' labels - only the pair
    // resolves which row was meant; a bare-label re-find would collapse
    // to row 1.
    const dictated = onceDictated()
    window.dispatchEvent(new CustomEvent('yaah-round-dictate', {
      detail: { callId: 'r2', text: 'Push after commit? — No', requestId: 10 },
    }))
    expect(await dictated).toBe(true)
    // Wait for the applied render before approving - the approve
    // listener re-subscribes with the fresh picks on that render.
    await waitFor(() => expect(screen.getByText('picked')).toBeTruthy())
    window.dispatchEvent(new CustomEvent('yaah-round-approve', { detail: { callId: 'r2' } }))
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1))
    // #1477 review (re-check): afterEach already mockResets fetchMock,
    // so no prior test's call can leak in; read the LAST call anyway -
    // if a stale-closure duplicate ever fires, the earlier wrong
    // submission cannot stand in for this test's.
    const [, init] = fetchMock.mock.calls[fetchMock.mock.calls.length - 1]
    const payload = JSON.parse((init as RequestInit).body as string).answer
    expect(JSON.parse(payload as string)).toEqual([
      { question: 'Commit directly?', answer: 'Yes', changed: false },
      { question: 'Push after commit?', answer: 'No', changed: true },
    ])
  })

  it('a bare label ("Myself") through the composer Enter path applies to its row', async () => {
    setup()
    render(<AskRoundCard pending={ROUND} />)
    // The composer's Enter dispatches the dictated text as-is (a bare
    // transcript, no question prefix) and waits for the applied report
    // before approving - the exact handshake the real composer wires.
    const dictated = onceDictated()
    window.dispatchEvent(new CustomEvent('yaah-round-dictate', {
      detail: { callId: 'r1', text: 'Myself', requestId: 11 },
    }))
    expect(await dictated).toBe(true)
    // The applied pick re-renders the row - wait for the badge.
    await waitFor(() => expect(screen.getByText('picked')).toBeTruthy())
    window.dispatchEvent(new CustomEvent('yaah-round-approve', { detail: { callId: 'r1' } }))
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1))
    // #1477 review (re-check): afterEach already mockResets fetchMock,
    // so no prior test's call can leak in; read the LAST call anyway -
    // if a stale-closure duplicate ever fires, the earlier wrong
    // submission cannot stand in for this test's.
    const [, init] = fetchMock.mock.calls[fetchMock.mock.calls.length - 1]
    const payload = JSON.parse((init as RequestInit).body as string).answer
    expect(JSON.parse(payload as string)).toEqual([
      { question: 'Test on the VM harness?', answer: 'Myself', changed: true },
      { question: 'Commit directly?', answer: 'No', changed: false },
    ])
  })

  it('an ordinal transcript ("the second one") lands on the labeled row, not a shared-label collapse', async () => {
    setup()
    render(<AskRoundCard pending={ROUND} />)
    // #1477 review (re-check, corrected): "the second one" is POSITION 2
    // across the round's flattened (question, label) pairs - row 1's
    // "Myself", NOT row 2's recommendation. The badge-barrier test below
    // proves it: the applied payload carries "Myself" with changed:true
    // (row 1's recommendation is "VM harness").
    const dictated = onceDictated()
    window.dispatchEvent(new CustomEvent('yaah-round-dictate', {
      detail: { callId: 'r1', text: 'the second one', requestId: 3 },
    }))
    expect(await dictated).toBe(true)
    // The amber badge IS the render barrier for this pick (changed:true
    // renders only after the commit that carries it).
    await waitFor(() => expect(screen.getByText('picked')).toBeTruthy())
    window.dispatchEvent(new CustomEvent('yaah-round-approve', { detail: { callId: 'r1' } }))
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1))
    // #1477 review (re-check): afterEach already mockResets fetchMock,
    // so no prior test's call can leak in; read the LAST call anyway -
    // if a stale-closure duplicate ever fires, the earlier wrong
    // submission cannot stand in for this test's.
    const [, init] = fetchMock.mock.calls[fetchMock.mock.calls.length - 1]
    const payload = JSON.parse((init as RequestInit).body as string).answer
    // Position 2 = row 1's "Myself" (changed:true); row 2 keeps its
    // recommendation ("No"). The ordinal lands on the row it counts, not
    // on the shared-label first occurrence.
    expect(JSON.parse(payload as string)).toEqual([
      { question: 'Test on the VM harness?', answer: 'Myself', changed: true },
      { question: 'Commit directly?', answer: 'No', changed: false },
    ])
  })

  // #1477 review (re-check): the race-window proof test - an ordinal pick
  // that DIFFERS from the row's recommendation ("the third one" = row 2's
  // "Yes" vs its recommendation "No"), waited on the `picked` badge before
  // the approve. Proven against the tree: approving in the applied
  // report's own tick (no badge wait) submits the PRE-dictation picks;
  // waiting on the badge bridges the re-subscription and the fresh pick
  // submits. The production handshake now carries picksRef (components.tsx
  // AskRoundCard.approve reads the ref written in the dictate pass), so
  // even the un-bridged window submits the applied answer.
  it('an ordinal pick that differs from the recommendation submits the applied answer (badge barrier)', async () => {
    setup()
    render(<AskRoundCard pending={ROUND} />)
    const dictated = onceDictated()
    window.dispatchEvent(new CustomEvent('yaah-round-dictate', {
      detail: { callId: 'r1', text: 'the third one', requestId: 12 },
    }))
    // "the third one" -> position 3 = row 2's "Yes"; the recommendation is
    // "No", so the row swaps and the amber badge appears.
    expect(await dictated).toBe(true)
    // The badge IS the render barrier: it only renders after the commit
    // that carries the new picks, so the approve listener has re-subscribed
    // by the time it is on screen.
    await waitFor(() => expect(screen.getByText('picked')).toBeTruthy())
    window.dispatchEvent(new CustomEvent('yaah-round-approve', { detail: { callId: 'r1' } }))
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1))
    const [, init] = fetchMock.mock.calls[fetchMock.mock.calls.length - 1]
    const payload = JSON.parse((init as RequestInit).body as string).answer
    expect(JSON.parse(payload as string)).toEqual([
      { question: 'Test on the VM harness?', answer: 'VM harness', changed: false },
      { question: 'Commit directly?', answer: 'Yes', changed: true },
    ])
  })

  // #1477 review (re-check, the Major finding's second demand): a test
  // that DELAYS the commit relative to approval. The approve fires inside
  // the card's applied report's own tick - before any React commit
  // re-subscribes the approve listener - with a DIFFERING pick, so a
  // listener holding the pre-dictation closure submits the OLD picks.
  // Proven against the tree: without the picksRef fix this test fails with
  // the stale payload; with it, the applied pick submits.
  it('an approve in the report tick (before the commit) still submits the applied pick', async () => {
    setup()
    render(<AskRoundCard pending={ROUND} />)
    // "Myself" differs from row 1's recommendation ("VM harness"): a
    // stale approve listener submits "VM harness" and fails this payload.
    const dictated = onceDictated()
    window.dispatchEvent(new CustomEvent('yaah-round-dictate', {
      detail: { callId: 'r1', text: 'Myself', requestId: 21 },
    }))
    expect(await dictated).toBe(true)
    // NO badge wait: approve inside the report's own tick, the window
    // where the approve listener still holds the pre-dictation closure.
    window.dispatchEvent(new CustomEvent('yaah-round-approve', { detail: { callId: 'r1' } }))
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1))
    const [, init] = fetchMock.mock.calls[fetchMock.mock.calls.length - 1]
    const payload = JSON.parse((init as RequestInit).body as string).answer
    expect(JSON.parse(payload as string)).toEqual([
      { question: 'Test on the VM harness?', answer: 'Myself', changed: true },
      { question: 'Commit directly?', answer: 'No', changed: false },
    ])
  })

  // #1456 review round 4: the router carries a resolved {row, label} pair;
  // an ambiguous shared bare label never applies and never approves.
  it('resolveRoundHit: the apostrophe question routes "the fourth one" to the right row', () => {
    const rows = [
      { question: "Owner's choice?", options: [{ label: 'Yes' }, { label: 'No' }] },
      { question: 'Push after commit?', options: [{ label: 'Yes' }, { label: 'No' }] },
    ]
    // The bot's exact scenario: "the fourth one" resolves through the
    // ROUTER's prefixed labels to row 1's second option ("No"); the card
    // pins that pair directly - the apostrophe never enters a split.
    expect(resolveRoundHit('the fourth one', rows)).toEqual({ row: 1, label: 'No' })
  })

  it('resolveRoundHit: a question containing an em dash still pins its row', () => {
    const rows = [
      { question: 'Test — the harness?', options: [{ label: 'VM harness' }, { label: 'Myself' }] },
      { question: 'Commit directly?', options: [{ label: 'Myself' }, { label: 'Other' }] },
    ]
    // The label "Myself" is shared; only the prefixed pass pins it. The
    // question itself contains " — ", which the old split would have
    // cut at the wrong dash.
    expect(resolveRoundHit('Test — the harness? — Myself', rows)).toEqual({ row: 0, label: 'Myself' })
  })

  // #1456 review round 5: an ordinal ("the fourth one") names a POSITION
  // across the flattened pairs. When rows repeat question text AND labels,
  // matching the pair by TEXT collapsed repeats onto the first occurrence
  // and routed the ordinal to the wrong row.
  it('resolveRoundHit: an ordinal routes by matched position, not by repeated text', () => {
    const rows = [
      { question: 'Yes or No?', options: [{ label: 'Yes' }, { label: 'No' }] },
      { question: 'Yes or No?', options: [{ label: 'Yes' }, { label: 'No' }] },
    ]
    // "the fourth one" = position 3 of [Yes, No, Yes, No] = row 1's "No".
    // The pair text "Yes or No? — No" also matches row 0's second option,
    // so only the matched position separates them.
    expect(resolveRoundHit('the fourth one', rows)).toEqual({ row: 1, label: 'No' })
    expect(resolveRoundHit('the second one', rows)).toEqual({ row: 0, label: 'No' })
  })

  // #1456 review round 5: ordinal positions span rows of DIFFERENT option
  // counts - position arithmetic on a pair index would miscount rows; the
  // counted position must map through each row's own option list.
  it('resolveRoundHit: an ordinal spans rows with different option counts', () => {
    const rows = [
      { question: 'Where does it run?', options: [{ label: 'VM harness' }, { label: 'Myself' }, { label: 'Both' }] },
      { question: 'Commit directly?', options: [{ label: 'Yes' }, { label: 'No' }] },
    ]
    // position 3 = row 1's first option ("Yes"); a flat pos/2 map would
    // say row 1 only by luck here - pos 2 would be row 0's "Both", pos 3
    // must be row 1's "Yes" through the row's own option list.
    expect(resolveRoundHit('the fourth one', rows)).toEqual({ row: 1, label: 'Yes' })
    expect(resolveRoundHit('the third one', rows)).toEqual({ row: 0, label: 'Both' })
  })

  // #1456 review round 6: a bare letter / "option X" is a POSITIONAL form
  // (matchOptionLabel reads it as a position), so resolveRoundHit must
  // preserve the counted row - text re-matching collapsed repeated rows
  // onto the first occurrence.
  it('resolveRoundHit: "option d" routes by counted position across repeated rows', () => {
    const rows = [
      { question: 'Yes or No?', options: [{ label: 'Yes' }, { label: 'No' }] },
      { question: 'Yes or No?', options: [{ label: 'Yes' }, { label: 'No' }] },
    ]
    // "option d" = position 3 of [Yes, No, Yes, No] = row 1's "No"; the
    // label text "No" alone would collapse onto row 0.
    expect(resolveRoundHit('option d', rows)).toEqual({ row: 1, label: 'No' })
    expect(resolveRoundHit('d', rows)).toEqual({ row: 1, label: 'No' })
    expect(resolveRoundHit('option b', rows)).toEqual({ row: 0, label: 'No' })
  })

  // #1456 review round 6: a question CONTAINING " — " splits into a label
  // half that is no row's label ("Test — the harness?" + "No" ->
  // "the harness? — No"). The split is rejected; the bare pass then pins
  // the unique "No" to its row instead of the card submitting the
  // question fragment.
  // #1456 review round 7: a POSITIONAL transcript with an em dash in the
  // question. The positional path used to slice the flattened
  // "question — label" string at its first em dash, so "the second
  // one" on "Test — the harness?" returned "the harness? — No"
  // instead of "No". The label now comes from the row's OWN options.
  it('resolveRoundHit: ordinal and letter positions survive an em-dash-in-question', () => {
    const rows = [
      { question: 'Test — the harness?', options: [{ label: 'Yes' }, { label: 'No' }] },
    ]
    expect(resolveRoundHit('the second one', rows)).toEqual({ row: 0, label: 'No' })
    expect(resolveRoundHit('the first one', rows)).toEqual({ row: 0, label: 'Yes' })
    expect(resolveRoundHit('b', rows)).toEqual({ row: 0, label: 'No' })
    expect(resolveRoundHit('option a', rows)).toEqual({ row: 0, label: 'Yes' })
  })

  it('resolveRoundHit: an em-dash-in-question split is rejected, the bare pass decides', () => {
    const rows = [
      { question: 'Test — the harness?', options: [{ label: 'No' }] },
      { question: 'Commit directly?', options: [{ label: 'Yes' }, { label: 'Maybe' }] },
    ]
    expect(resolveRoundHit('Test — the harness? — No', rows)).toEqual({ row: 0, label: 'No' })
  })

  it('a shared bare label ("No") reports applied=false: no pick, no approve, and the card explains', async () => {
    setup()
    render(<AskRoundCard pending={SHARED} />)
    const dictated = onceDictated()
    window.dispatchEvent(new CustomEvent('yaah-round-dictate', {
      detail: { callId: 'r2', text: 'No', requestId: 20 },
    }))
    // The bare "No" answers BOTH rows - the round cannot know which was
    // meant, so nothing applies and the composer must not approve.
    expect(await dictated).toBe(false)
    // The card explains on its own surface (err line / footer hint).
    await waitFor(() => expect(screen.getByText(/answers more than one question/)).toBeTruthy())
    expect(screen.queryByText('picked')).toBeNull()
    expect(fetchMock).not.toHaveBeenCalled()
    // Even a manual approve after the ambiguous dictation must not
    // submit: the unpicked pin blocks the approve (safety net). #1456
    // review round 6: assert NO approve request is dispatched at all -
    // not merely that the pre-filled answers would not submit - so fetch
    // is allowed to resolve and the assertion is that no call ever
    // arrived within the wait window.
    fetchMock.mockResolvedValue(jsonResponse({ ok: true }))
    window.dispatchEvent(new CustomEvent('yaah-round-approve', { detail: { callId: 'r2' } }))
    await new Promise((r) => setTimeout(r, 200))
    expect(fetchMock).not.toHaveBeenCalled()
  })
})

describe('tapeQuestionAction (#1456 ingestion)', () => {
  it('installs a round card from an ask_round tool_start', () => {
    const act = tapeQuestionAction(
      {
        type: 'tool_start',
        name: 'ask_round',
        call_id: 'r1',
        args: {
          questions: [
            { question: 'q1', options: [{ label: 'A' }], recommended: 'A' },
          ],
        },
      },
      '42',
    )
    expect(act).toEqual({
      op: 'set',
      callId: 'r1',
      question: '',
      options: [],
      round: [{ question: 'q1', options: [{ label: 'A' }], recommended: 'A' }],
      convKey: '42',
    })
  })

  it('clears on the ask_round tool_result and on terminal events', () => {
    expect(tapeQuestionAction({ type: 'tool_result', name: 'ask_round' }, '42'))
      .toEqual({ op: 'clear', convKey: '42' })
    expect(tapeQuestionAction({ type: 'done' }, '42'))
      .toEqual({ op: 'clear', convKey: '42' })
  })
})
