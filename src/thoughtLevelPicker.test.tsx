/**
 * Issue #1027 (ADR 0029): the composer's thought-level picker renders the
 * resolved levels — server caps green, blind rungs grey with a "?" marker
 * and a tooltip, both pickable — and the picker is never disabled for an
 * unknown model (the blind ladder is the answer, on by default).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'

const {
  getConfig,
  getConversation,
  updateConversation,
  updateConfig,
  setActiveModel,
  updateAgentModelEffort,
  listAvailableModels,
} = vi.hoisted(() => ({
  getConfig: vi.fn(),
  getConversation: vi.fn(),
  updateConversation: vi.fn(),
  updateConfig: vi.fn(),
  setActiveModel: vi.fn(),
  updateAgentModelEffort: vi.fn(),
  listAvailableModels: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return {
    ...actual,
    getConfig,
    getConversation,
    updateConversation,
    updateConfig,
    setActiveModel,
    updateAgentModelEffort,
    listAvailableModels,
  }
})

import { ChatScopePickers } from './components'
import { useAgent } from './store'

/** A llama.cpp-style server: /props detected levels on the model entry. */
const llamacppFixture = {
  providers: {
    llamacpp: {
      models: ['qwen3-local'],
      model_info: [
        {
          id: 'qwen3-local',
          reasoning_efforts: [],
          supports_reasoning: false,
          detected_effort_levels: ['off', 'low', 'medium', 'xhigh'],
        },
      ],
    },
    openrouter: {
      models: ['reasoner'],
      model_info: [{ id: 'reasoner', reasoning_efforts: ['low', 'high', 'max'], supports_reasoning: true }],
    },
  },
}

/** A bare catalog: the model exists but no source knows its levels. */
const unknownFixture = {
  providers: {
    groq: {
      models: ['mystery-model'],
      model_info: [{ id: 'mystery-model', reasoning_efforts: [], supports_reasoning: false }],
    },
  },
}

const findModelPicker = () => screen.findByRole('combobox', { name: 'Chat model' })
const findEffortPicker = () => screen.findByRole('combobox', { name: 'Chat reasoning effort' })

const optionNames = (picker: HTMLElement) =>
  within(picker).getAllByRole('option').map((o) => o.textContent?.trim() ?? '')

beforeEach(() => {
  getConfig.mockResolvedValue({ model: 'llamacpp::qwen3-local', reasoning_effort: '' })
  listAvailableModels.mockResolvedValue(llamacppFixture)
  updateConversation.mockResolvedValue({ ok: true })
  updateAgentModelEffort.mockResolvedValue({ id: 'a1' })
  updateConfig.mockResolvedValue({ ok: true })
  setActiveModel.mockResolvedValue({ ok: true })
  getConversation.mockResolvedValue({ id: 42, model: 'llamacpp::qwen3-local', effort: '', subagent_model: '' })
  useAgent.setState({
    conversationId: 42,
    agents: [],
    globalModel: 'llamacpp::qwen3-local',
    globalEffort: '',
    draftScope: null,
  })
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  useAgent.setState({ conversationId: null, agents: [], draftScope: null })
})

describe('#1027: server caps render green and pickable', () => {
  it('the picker offers exactly the detected levels plus Default and Off', async () => {
    render(<ChatScopePickers />)
    const picker = await findEffortPicker()
    await waitFor(() => expect(picker).not.toBeDisabled())
    // Detected: off/low/medium/xhigh — the catalog advertises nothing,
    // the server's caps are the answer.
    expect(optionNames(picker)).toEqual(['Default', 'Off', 'Low', 'Medium', 'Xhigh'])
    // No "?" markers — server-confirmed levels are Known (green).
    expect(optionNames(picker).join(' ')).not.toContain('?')
  })

  it('a detected level pick writes through like any other', async () => {
    render(<ChatScopePickers />)
    const picker = await findEffortPicker()
    await waitFor(() => expect(picker).not.toBeDisabled())

    fireEvent.change(picker, { target: { value: 'xhigh' } })
    await waitFor(() => expect(updateConversation).toHaveBeenCalledWith(42, { effort: 'xhigh' }))
    await waitFor(() => expect(updateConfig).toHaveBeenCalledWith({ reasoning_effort: 'xhigh' }))
  })

  it('switching to a model that does not confirm the pick resets it to Default', async () => {
    // 'minimal' is confirmed by the current model (the OpenAI curated
    // ladder carries it) but NOT by the new one: Claude's curated ladder
    // is off/low/medium/high (#1046 - the wire channel stops at high).
    // Switch openai::gpt-4o -> groq::claude-x -> reset to Default.
    useAgent.setState({ conversationId: 7, globalEffort: 'minimal' })
    listAvailableModels.mockResolvedValue({
      providers: {
        openai: {
          models: ['gpt-4o'],
          model_info: [{ id: 'gpt-4o', reasoning_efforts: [], supports_reasoning: false }],
        },
        groq: { models: ['claude-x'], model_info: [] },
      },
    })
    getConversation.mockResolvedValue({ id: 7, model: 'openai::gpt-4o', effort: 'minimal', subagent_model: '' })
    render(<ChatScopePickers />)
    const picker = await findModelPicker()
    await waitFor(() => expect(picker).toHaveValue('openai::gpt-4o'))

    fireEvent.change(picker, { target: { value: 'groq::claude-x' } })

    // Claude's curated ladder has no 'minimal' — the unconfirmed pick
    // resets (CodeRabbit round 2: blind rungs never confirm).
    await waitFor(() => expect(updateConversation).toHaveBeenCalledWith(7, { model: 'groq::claude-x', effort: '' }))
    await waitFor(() => expect(updateConfig).toHaveBeenCalledWith({ reasoning_effort: '' }))
  })
})

describe('#1027: blind ladder for unknown models', () => {
  beforeEach(() => {
    listAvailableModels.mockResolvedValue(unknownFixture)
    getConfig.mockResolvedValue({ model: 'groq::mystery-model', reasoning_effort: '' })
    getConversation.mockResolvedValue({ id: 42, model: 'groq::mystery-model', effort: '', subagent_model: '' })
    useAgent.setState({ globalModel: 'groq::mystery-model', globalEffort: '' })
  })

  it('the picker is enabled and offers the blind ladder with "?" markers', async () => {
    render(<ChatScopePickers />)
    const picker = await findEffortPicker()
    // The old rule disabled this picker for unadvertised models; the blind
    // ladder made that condition obsolete (ADR 0029).
    await waitFor(() => expect(picker).not.toBeDisabled())
    const names = optionNames(picker)
    expect(names[0]).toBe('Default')
    // Blind ladder: off/minimal/low/medium/high/xhigh — every rung grey.
    expect(names).toEqual(['Default', 'Off ?', 'Minimal ?', 'Low ?', 'Medium ?', 'High ?', 'Xhigh ?'])
  })

  it('a blind rung stays selectable and writes through', async () => {
    render(<ChatScopePickers />)
    const picker = await findEffortPicker()
    await waitFor(() => expect(picker).not.toBeDisabled())

    fireEvent.change(picker, { target: { value: 'low' } })
    await waitFor(() => expect(updateConversation).toHaveBeenCalledWith(42, { effort: 'low' }))
  })

  it('the marquee mirror carries the blind tier (grey + marker)', async () => {
    render(<ChatScopePickers />)
    const picker = await findEffortPicker()
    await waitFor(() => expect(picker).not.toBeDisabled())

    fireEvent.change(picker, { target: { value: 'high' } })
    await waitFor(() => expect(updateConversation).toHaveBeenCalledWith(42, { effort: 'high' }))

    // The closed control's marquee shows the same tier signal.
    const marquee = document.querySelector('[data-picker-wrap="effort"] .imp-marquee')
    expect(marquee?.textContent).toContain('High ?')
    expect(marquee?.className).toContain('imp-marquee--blind')
  })

  it('a stored pick whose tier is blind for the current model renders grey', async () => {
    getConversation.mockResolvedValue({ id: 42, model: 'groq::mystery-model', effort: 'high', subagent_model: '' })
    useAgent.setState({ globalEffort: 'high' })
    render(<ChatScopePickers />)
    const picker = await findEffortPicker()
    await waitFor(() => expect(picker).toHaveValue('high'))
    // Grey select (blind tier) — the pick renders, not resets.
    expect(picker.className).toContain('text-zinc-500')
    const marquee = document.querySelector('[data-picker-wrap="effort"] .imp-marquee')
    expect(marquee?.className).toContain('imp-marquee--blind')
  })
})

describe('#1027: curated table levels render green', () => {
  beforeEach(() => {
    listAvailableModels.mockResolvedValue({
      providers: {
        openai: {
          models: ['gpt-4o'],
          model_info: [{ id: 'gpt-4o', reasoning_efforts: [], supports_reasoning: false }],
        },
      },
    })
    getConfig.mockResolvedValue({ model: 'openai::gpt-4o', reasoning_effort: '' })
    getConversation.mockResolvedValue({ id: 42, model: 'openai::gpt-4o', effort: '', subagent_model: '' })
    useAgent.setState({ globalModel: 'openai::gpt-4o', globalEffort: '' })
  })

  it('a curated-family model shows the table ladder, no markers', async () => {
    render(<ChatScopePickers />)
    const picker = await findEffortPicker()
    await waitFor(() => expect(picker).not.toBeDisabled())
    // OpenAI family: off/minimal/low/medium/high — Known, no "?" rungs.
    expect(optionNames(picker)).toEqual(['Default', 'Off', 'Minimal', 'Low', 'Medium', 'High'])
  })
})

describe('#1027: per-provider catalog readiness (#1032 review)', () => {
  it('a down unrelated provider does not blank a healthy provider\'s levels', async () => {
    listAvailableModels.mockResolvedValue({
      providers: {
        openrouter: {
          models: ['reasoner'],
          model_info: [{ id: 'reasoner', reasoning_efforts: ['low', 'high'], supports_reasoning: true }],
        },
        groq: { models: [], error: 'HTTP 503' },
      },
    })
    getConfig.mockResolvedValue({ model: 'openrouter::reasoner', reasoning_effort: 'high' })
    getConversation.mockResolvedValue({ id: 42, model: 'openrouter::reasoner', effort: 'high', subagent_model: '' })
    useAgent.setState({ globalModel: 'openrouter::reasoner', globalEffort: 'high' })
    render(<ChatScopePickers />)
    const picker = await findEffortPicker()
    // The healthy provider's advertised levels survive an unrelated failure.
    await waitFor(() => expect(optionNames(picker)).toEqual(['Default', 'Low', 'High']))
    expect(picker).not.toBeDisabled()
  })

  it('switching to a healthy provider still resets an unconfirmed pick', async () => {
    listAvailableModels.mockResolvedValue({
      providers: {
        openrouter: {
          models: ['reasoner'],
          model_info: [{ id: 'reasoner', reasoning_efforts: ['low', 'high'], supports_reasoning: true }],
        },
        groq: {
          models: ['claude-x'],
          model_info: [{ id: 'claude-x', reasoning_efforts: [], supports_reasoning: false }],
        },
        dead: { models: [], error: 'HTTP 503' },
      },
    })
    useAgent.setState({ conversationId: 7, globalEffort: 'low' })
    getConversation.mockResolvedValue({ id: 7, model: 'openrouter::reasoner', effort: 'low', subagent_model: '' })
    render(<ChatScopePickers />)
    const picker = await findModelPicker()
    await waitFor(() => expect(picker).toHaveValue('openrouter::reasoner'))

    // 'low' IS confirmed by Claude's curated ladder — it survives the
    // switch even though a third, unrelated provider is down.
    fireEvent.change(picker, { target: { value: 'groq::claude-x' } })
    await waitFor(() => expect(updateConversation).toHaveBeenCalledWith(7, { model: 'groq::claude-x', effort: 'low' }))

  })

  it('a pick no source confirms resets — the blind rung is not a confirmation', async () => {
    // 'minimal': in the blind ladder, absent from Claude's curated ladder.
    // A blind rung is offered to nobody in particular, so it does not
    // confirm (#1032 review round 2 — the issue's acceptance criterion).
    listAvailableModels.mockResolvedValue({
      providers: {
        openrouter: {
          models: ['reasoner'],
          model_info: [{ id: 'reasoner', reasoning_efforts: ['low', 'high'], supports_reasoning: true }],
        },
        groq: {
          models: ['claude-x'],
          model_info: [{ id: 'claude-x', reasoning_efforts: [], supports_reasoning: false }],
        },
        dead: { models: [], error: 'HTTP 503' },
      },
    })
    useAgent.setState({ conversationId: 8, globalEffort: 'minimal' })
    getConversation.mockResolvedValue({ id: 8, model: 'openrouter::reasoner', effort: 'minimal', subagent_model: '' })
    render(<ChatScopePickers />)
    const picker = await findModelPicker()
    await waitFor(() => expect(picker).toHaveValue('openrouter::reasoner'))
    fireEvent.change(picker, { target: { value: 'groq::claude-x' } })
    await waitFor(() => expect(updateConversation).toHaveBeenCalledWith(8, { model: 'groq::claude-x', effort: '' }))
  })

  it('a bare scope keys the ACTIVE provider, not the first catalog match (#1032 review round 4)', async () => {
    // Both providers list the SAME bare id with different levels, and the
    // active provider (groq) is NOT the first catalog key (llamacpp). A
    // bare scope routes at the active provider at run time, so readiness
    // and metadata must key groq — keying the first match would read
    // llamacpp's entry and show the wrong provider's levels. (llamacpp is
    // healthy and lists the id, so a catalog-walk match would resolve to
    // llamacpp's ladder here — the negative control fails this test.)
    listAvailableModels.mockResolvedValue({
      providers: {
        llamacpp: {
          models: ['shared-model'],
          model_info: [
            { id: 'shared-model', reasoning_efforts: [], supports_reasoning: false, detected_effort_levels: ['off', 'low', 'xhigh'] },
          ],
        },
        groq: {
          models: ['shared-model'],
          model_info: [
            { id: 'shared-model', reasoning_efforts: ['minimal', 'high'], supports_reasoning: true },
          ],
        },
      },
      active_provider: 'groq',
    })
    getConfig.mockResolvedValue({ model: 'shared-model', reasoning_effort: '' })
    getConversation.mockResolvedValue({ id: 43, model: 'shared-model', effort: '', subagent_model: '' })
    useAgent.setState({ globalModel: 'shared-model', globalEffort: '' })
    render(<ChatScopePickers />)
    const picker = await findEffortPicker()
    // groq's caps — NOT the first catalog match's ladder, not the blind
    // ladder, and the picker is READY because the ACTIVE provider's entry
    // is clean.
    await waitFor(() => expect(picker).not.toBeDisabled())
    await waitFor(() => expect(optionNames(picker)).toEqual(['Default', 'Minimal', 'High']))
  })

  it('a bare scope with the ACTIVE provider down stays pending — the first match cannot make it ready (#1032 review round 4)', async () => {
    // Same catalog, but the ACTIVE provider (groq) is the one that is down.
    // The first catalog match (llamacpp, healthy) must NOT key readiness:
    // the scope routes at groq, so nothing is confirmed yet.
    listAvailableModels.mockResolvedValue({
      providers: {
        llamacpp: {
          models: ['shared-model'],
          model_info: [
            { id: 'shared-model', reasoning_efforts: ['minimal', 'high'], supports_reasoning: true },
          ],
        },
        groq: { models: [], error: 'HTTP 503' },
      },
      active_provider: 'groq',
    })
    getConfig.mockResolvedValue({ model: 'shared-model', reasoning_effort: '' })
    getConversation.mockResolvedValue({ id: 44, model: 'shared-model', effort: 'high', subagent_model: '' })
    useAgent.setState({ globalModel: 'shared-model', globalEffort: 'high' })
    render(<ChatScopePickers />)
    const picker = await findEffortPicker()
    // Pending: no levels keyed off llamacpp's entry while groq is down.
    await waitFor(() => expect(optionNames(picker)).toEqual(['Default']))
  })

  it('a pending catalog holds the pick instead of resetting on a guess', async () => {
    // The probe has not answered: no provider entries at all. A stored
    // 'high' must NOT reset just because the curated ladder for the
    // (unresolved) model lacks it.
    listAvailableModels.mockReturnValue(new Promise(() => {})) // never settles
    useAgent.setState({ conversationId: 9, globalEffort: 'high' })
    getConversation.mockResolvedValue({ id: 9, model: 'openrouter::reasoner', effort: 'high', subagent_model: '' })
    render(<ChatScopePickers />)
    const picker = await findModelPicker()
    await waitFor(() => expect(picker).toHaveValue('openrouter::reasoner'))
    fireEvent.change(picker, { target: { value: 'openrouter::reasoner' } })
    // No reset write: the pick is held while the catalog is pending.
    expect(updateConversation).not.toHaveBeenCalled()
    expect(useAgent.getState().globalEffort).toBe('high')
  })
})

describe('#1027: known levels render green (#1032 review)', () => {
  it('a known-tier pick colors the select and the marquee mirror green', async () => {
    render(<ChatScopePickers />)
    const picker = await findEffortPicker()
    await waitFor(() => expect(picker).not.toBeDisabled())

    fireEvent.change(picker, { target: { value: 'xhigh' } })
    await waitFor(() => expect(updateConversation).toHaveBeenCalledWith(42, { effort: 'xhigh' }))

    expect(picker.className).toContain('text-green-400')
    const marquee = document.querySelector('[data-picker-wrap="effort"] .imp-marquee')
    expect(marquee?.className).toContain('imp-marquee--known')
  })

  it('Default stays neutral — green signals a KNOWN level, not the picker', async () => {
    // The fixture's model has server caps, so the tier is 'known'; but
    // with no pick stored (Default) the control renders neutral.
    useAgent.setState({ globalEffort: '' })
    getConversation.mockResolvedValue({ id: 42, model: 'llamacpp::qwen3-local', effort: '', subagent_model: '' })
    render(<ChatScopePickers />)
    const picker = await findEffortPicker()
    await waitFor(() => expect(picker).not.toBeDisabled())
    expect(picker).toHaveValue('')
    expect(picker.className).not.toContain('text-green-400')
    expect(picker.className).not.toContain('text-zinc-500')
  })
})

describe('#1027: cold mount holds picks instead of resetting', () => {
  it('while the catalog has not answered, a stored pick is not reset', async () => {
    // A rejected probe: activeProvider stays null, catalogReady false.
    listAvailableModels.mockRejectedValue(new Error('offline'))
    getConversation.mockResolvedValue({ id: 42, model: 'openrouter::reasoner', effort: 'high', subagent_model: '' })
    useAgent.setState({ globalEffort: 'high' })
    render(<ChatScopePickers />)
    const picker = await findModelPicker()
    await waitFor(() => expect(picker).toHaveValue('openrouter::reasoner'))

    fireEvent.change(picker, { target: { value: 'openrouter::reasoner' } })
    // No write expected — the pick is already the value; the point is the
    // component did not crash or reset the store on a cold catalog.
    expect(useAgent.getState().globalEffort).toBe('high')
  })
})
