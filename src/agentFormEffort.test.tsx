/**
 * Issue #1027: the scheduled-agent editor's effort field offers the
 * resolved list — server caps > curated table > blind ladder — instead of
 * a hardcoded low/medium/high.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'

const { listAvailableModels, updateAgent, refreshAgents } = vi.hoisted(() => ({
  listAvailableModels: vi.fn(),
  updateAgent: vi.fn(),
  refreshAgents: vi.fn(),
}))

import { useAgent } from './store'

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return { ...actual, listAvailableModels, updateAgent }
})

import { AgentForm } from './components'
import type { ScheduledAgent } from './api'

/** The form under test: an existing agent whose override routes at groq
 *  with a stored 'high' pick. */
const savedAgent = {
  id: 'agent-1',
  workspace: '.',
  name: 'nightly',
  prompt: 'do the thing',
  schedule_type: 'interval',
  schedule_spec: { minutes: 60 },
  schedule_text: 'every 60 min',
  model: 'groq::mystery-model',
  effort: 'high',
  subagent_model: '',
  notify_on_success: false,
  enabled: true,
  token_ceiling: 0,
  conversation_id: 0,
  next_fire_at: '',
  last_fired_at: '',
  last_finished_at: '',
  last_status: '',
  running: false,
  pending_fires: 0,
  instructions: [],
  sentinels: [],
  chat_title: '',
} as ScheduledAgent

const findEffortPicker = () => screen.findByRole('combobox', { name: /Effort/i })

const optionNames = (picker: HTMLElement) =>
  within(picker).getAllByRole('option').map((o) => o.textContent?.trim() ?? '')

const fixture = {
  providers: {
    llamacpp: {
      models: ['qwen3-local'],
      model_info: [
        {
          id: 'qwen3-local',
          reasoning_efforts: [],
          supports_reasoning: false,
          detected_effort_levels: ['off', 'low', 'xhigh'],
        },
      ],
    },
    groq: {
      models: ['mystery-model'],
      model_info: [{ id: 'mystery-model', reasoning_efforts: [], supports_reasoning: false }],
    },
  },
}

beforeEach(() => {
  listAvailableModels.mockResolvedValue(fixture)
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  useAgent.setState({ globalModel: '' })
  useAgent.setState({ refreshAgents: refreshAgents as never })
})

describe('#1027: the agent editor resolves effort levels', () => {
  it('offers the server-detected levels for a detected model', async () => {
    render(
      <AgentForm
        agent={null}
        wsPath={null}
        onDone={() => {}}
        onCancel={() => {}}
      />,
    )
    // Seed the model override, then the effort list must follow it.
    const modelPicker = screen.getByRole('combobox', { name: 'Model override' })
    // Wait for the catalog to land first: the option only exists after the
    // probe resolves, and a change before that hits a valueless select.
    await waitFor(() => expect(modelPicker).toHaveValue(''))
    fireEvent.change(modelPicker, { target: { value: 'llamacpp::qwen3-local' } })

    const picker = await findEffortPicker()
    await waitFor(() => expect(modelPicker).toHaveValue('llamacpp::qwen3-local'))
    const names = optionNames(picker)
    // The hardcoded low/medium/high trio is gone: the detected ladder
    // (off/low/xhigh) is what's offered, and Off is present.
    expect(names).toEqual(['Default (inherit)', 'Off', 'Low', 'Xhigh'])
  })

  it('offers the blind ladder for an unknown model, with markers', async () => {
    render(<AgentForm agent={null} wsPath={null} onDone={() => {}} onCancel={() => {}} />)
    const modelPicker = screen.getByRole('combobox', { name: 'Model override' })
    await waitFor(() => expect(modelPicker).toHaveValue(''))
    fireEvent.change(modelPicker, { target: { value: 'groq::mystery-model' } })

    const picker = await findEffortPicker()
    await waitFor(() => expect(optionNames(picker)).toContain('Xhigh ?'))
    expect(optionNames(picker)).toEqual([
      'Default (inherit)', 'Off ?', 'Minimal ?', 'Low ?', 'Medium ?', 'High ?', 'Xhigh ?',
    ])
  })

  it('an empty override resolves the INHERITED model, not the blind ladder (#1032 review)', async () => {
    // Model override stays '' (inherit active model = llamacpp::qwen3-local
    // with detected off/low/xhigh). The editor must offer the INHERITED
    // model's levels — not a blind ladder keyed off the empty id.
    useAgent.setState({ globalModel: 'llamacpp::qwen3-local' })
    render(<AgentForm agent={null} wsPath={null} onDone={() => {}} onCancel={() => {}} />)
    const picker = await findEffortPicker()
    await waitFor(() => expect(optionNames(picker)).toEqual(['Default (inherit)', 'Off', 'Low', 'Xhigh']))
  })

  it('switching the model drops an effort pick the new model does not carry (#1032 review)', async () => {
    render(<AgentForm agent={null} wsPath={null} onDone={() => {}} onCancel={() => {}} />)
    const modelPicker = screen.getByRole('combobox', { name: 'Model override' })
    await waitFor(() => expect(modelPicker).toHaveValue(''))
    // Pick 'high' on the unknown model (blind ladder carries it)...
    fireEvent.change(modelPicker, { target: { value: 'groq::mystery-model' } })
    const picker = await findEffortPicker()
    await waitFor(() => expect(optionNames(picker)).toContain('High ?'))
    fireEvent.change(picker, { target: { value: 'high' } })
    expect(picker).toHaveValue('high')
    // ...then switch to a model whose resolved list lacks 'high' (Claude's
    // curated ladder is off/low/medium/high - #1046 stopped it at high -
    // so use 'minimal': in the blind ladder, absent from Claude's).
    fireEvent.change(picker, { target: { value: 'minimal' } })
    expect(picker).toHaveValue('minimal')
    fireEvent.change(modelPicker, { target: { value: 'llamacpp::qwen3-local' } })
    // qwen3-local's detected list is off/low/xhigh — 'minimal' must reset.
    await waitFor(() => expect(picker).toHaveValue(''))
  })

  it('switching to the inherited model while the probe is pending holds the pick and saves it unchanged (#1032 review round 3)', async () => {
    // The catalog probe has not answered: no provider entries exist, so the
    // destination (inherited, active provider unknown) is PENDING. The
    // reconciliation must return before resetting, and save must send the
    // stored 'high' untouched — a reset on a pending catalog would be a
    // guess against metadata nothing has confirmed yet.
    useAgent.setState({ globalModel: 'llamacpp::qwen3-local' })
    useAgent.setState({ refreshAgents: refreshAgents as never })
    listAvailableModels.mockReturnValue(new Promise(() => {})) // never settles
    updateAgent.mockResolvedValue(savedAgent)
    render(<AgentForm agent={savedAgent} wsPath="." onDone={() => {}} onCancel={() => {}} />)
    const modelPicker = screen.getByRole('combobox', { name: 'Model override' })
    // Wait until the form has rendered against the (pending) probe — the
    // model select exists from mount; give the effect a tick to run.
    await waitFor(() => expect(modelPicker).toHaveValue('groq::mystery-model'))
    // Switch from the saved override to the inherited model (blank scope).
    fireEvent.change(modelPicker, { target: { value: '' } })
    // The probe is pending: NO reset fired while the pick is held.
    expect(modelPicker).toHaveValue('')
    const picker = await findEffortPicker()
    fireEvent.click(screen.getByRole('button', { name: 'Save agent' }))
    await waitFor(() => expect(updateAgent).toHaveBeenCalledTimes(1))
    const body = updateAgent.mock.calls[0][1]
    expect(body.model).toBe('')
    expect(body.effort).toBe('high')
  })

  it('a pending probe offers only Default (inherit) — no levels before the catalog answers (#1032 review round 3)', async () => {
    // With the override empty (inherit) and the probe pending, the agent
    // has no confirmed scope to key: the editor offers ONLY the head
    // option, never a guessed ladder (the curated Qwen list or the blind
    // ladder) that could be picked and saved before the catalog lands.
    useAgent.setState({ globalModel: 'llamacpp::qwen3-local' })
    listAvailableModels.mockReturnValue(new Promise(() => {})) // never settles
    render(<AgentForm agent={null} wsPath={null} onDone={() => {}} onCancel={() => {}} />)
    const modelPicker = screen.getByRole('combobox', { name: 'Model override' })
    await waitFor(() => expect(modelPicker).toHaveValue(''))
    const picker = await findEffortPicker()
    // The probe never settles inside the test window: the list stays at
    // the head option alone.
    expect(optionNames(picker)).toEqual(['Default (inherit)'])
  })

  it('once the catalog lands, the inherited scope offers its levels (#1032 review round 3)', async () => {
    // The same setup with a probe that RESOLVES: the inherited scope's
    // detected levels appear (off/low/xhigh) — the pending case above is
    // the hold, this is the release.
    useAgent.setState({ globalModel: 'llamacpp::qwen3-local' })
    render(<AgentForm agent={null} wsPath={null} onDone={() => {}} onCancel={() => {}} />)
    const picker = await findEffortPicker()
    await waitFor(() => expect(optionNames(picker)).toEqual(['Default (inherit)', 'Off', 'Low', 'Xhigh']))
  })

  it('two providers list the same model id with different levels — the inherited scope resolves against the ACTIVE provider (#1032 review round 3)', async () => {
    // The same bare id on two providers with different detected levels:
    // the editor (and the save-path reconciliation) must key the ACTIVE
    // provider's entry, never whichever provider the catalog walk hits
    // first — the wrong provider's levels would drive the picker.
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
      active_provider: 'llamacpp',
      model: 'shared-model',
    })
    // The inherited scope is the BARE id ("" override -> active provider +
    // remembered model): the exact shape where a cross-provider search
    // could show the wrong provider's metadata.
    useAgent.setState({ globalModel: 'shared-model' })
    render(<AgentForm agent={null} wsPath={null} onDone={() => {}} onCancel={() => {}} />)
    const modelPicker = screen.getByRole('combobox', { name: 'Model override' })
    await waitFor(() => expect(modelPicker).toHaveValue(''))
    const picker = await findEffortPicker()
    // The inherited scope resolves against the ACTIVE provider's entry
    // (llamacpp): its detected ladder — NOT groq's caps, NOT the first
    // catalog key's, and no merge of the two. (The bare id is not in any
    // curated table, so the tier is Known-off-the-server, no "?" rungs.)
    await waitFor(() => expect(optionNames(picker)).toEqual(['Default (inherit)', 'Off', 'Low', 'Xhigh']))
  })

  it('the SAME bare id against the OTHER active provider shows that provider\'s levels (#1032 review round 3)', async () => {
    // Same fixture, active provider flipped: the identical empty override
    // must now offer groq's caps — the levels track the scope's routing
    // provider, not whichever provider the catalog walk hits first.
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
      model: 'shared-model',
    })
    useAgent.setState({ globalModel: 'shared-model' })
    render(<AgentForm agent={null} wsPath={null} onDone={() => {}} onCancel={() => {}} />)
    const modelPicker = screen.getByRole('combobox', { name: 'Model override' })
    await waitFor(() => expect(modelPicker).toHaveValue(''))
    const picker = await findEffortPicker()
    await waitFor(() => expect(optionNames(picker)).toEqual(['Default (inherit)', 'Minimal', 'High']))
  })

  it('the head option stays Default (inherit), never a level', async () => {
    render(<AgentForm agent={null} wsPath={null} onDone={() => {}} onCancel={() => {}} />)
    const picker = await findEffortPicker()
    // With no override and no active provider yet, the catalog is pending:
    // the head option alone renders until the probe lands.
    await waitFor(() => expect(picker).toHaveValue(''))
    expect(optionNames(picker)[0]).toBe('Default (inherit)')
  })
})

describe('#1264: the agent editor exposes the sub-agent selector', () => {
  const subagentPicker = () =>
    screen.findByRole('combobox', { name: 'Sub-agent model override' })

  it('a stored pin renders selected and saves back unchanged (round-trip)', async () => {
    updateAgent.mockResolvedValue(savedAgent)
    const withPin = { ...savedAgent, subagent_model: 'groq::small-helper' }
    render(<AgentForm agent={withPin} wsPath="." onDone={() => {}} onCancel={() => {}} />)
    const picker = await subagentPicker()
    await waitFor(() => expect(picker).toHaveValue('groq::small-helper'))
    fireEvent.click(screen.getByRole('button', { name: 'Save agent' }))
    await waitFor(() => expect(updateAgent).toHaveBeenCalledTimes(1))
    expect(updateAgent.mock.calls[0][1].subagent_model).toBe('groq::small-helper')
  })

  it('picking a model writes the complete provider::model scope', async () => {
    updateAgent.mockResolvedValue({ ...savedAgent, subagent_model: 'groq::small-helper' })
    const withPin = { ...savedAgent, subagent_model: 'groq::small-helper' }
    render(<AgentForm agent={withPin} wsPath="." onDone={() => {}} onCancel={() => {}} />)
    const picker = await subagentPicker()
    await waitFor(() => expect(picker).toHaveValue('groq::small-helper'))
    fireEvent.change(picker, { target: { value: 'llamacpp::qwen3-local' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save agent' }))
    await waitFor(() => expect(updateAgent).toHaveBeenCalledTimes(1))
    expect(updateAgent.mock.calls[0][1].subagent_model).toBe('llamacpp::qwen3-local')
  })

  it('resetting to auto saves the empty scope (the legal no-pin state)', async () => {
    updateAgent.mockResolvedValue(savedAgent)
    const withPin = { ...savedAgent, subagent_model: 'groq::small-helper' }
    render(<AgentForm agent={withPin} wsPath="." onDone={() => {}} onCancel={() => {}} />)
    const picker = await subagentPicker()
    await waitFor(() => expect(picker).toHaveValue('groq::small-helper'))
    fireEvent.change(picker, { target: { value: '' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save agent' }))
    await waitFor(() => expect(updateAgent).toHaveBeenCalledTimes(1))
    expect(updateAgent.mock.calls[0][1].subagent_model).toBe('')
  })

  it('the head option is sub-agent: auto, and every provider model is offered', async () => {
    render(<AgentForm agent={null} wsPath={null} onDone={() => {}} onCancel={() => {}} />)
    const picker = await subagentPicker()
    await waitFor(() => expect(optionNames(picker)).toContain('sub-agent: auto'))
    const names = optionNames(picker)
    expect(names[0]).toBe('sub-agent: auto')
    expect(names).toContain('qwen3-local')
    expect(names).toContain('mystery-model')
  })

  it('a stored pin no provider hosts stays visible and selectable (no save-time check)', async () => {
    // #1264 grill ruling 3: a dead pin fails LOUDLY AT FIRE, never at
    // save — the editor keeps the value visible via ModelOptions' orphan
    // branch instead of dropping or silently rewriting it.
    const deadPin = { ...savedAgent, subagent_model: 'groq::retired-model' }
    render(<AgentForm agent={deadPin} wsPath="." onDone={() => {}} onCancel={() => {}} />)
    const picker = await subagentPicker()
    await waitFor(() => expect(picker).toHaveValue('groq::retired-model'))
    // The orphan option is present even though no provider lists it.
    expect(optionNames(picker)).toContain('retired-model')
  })
})
