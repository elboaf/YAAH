/**
 * Issue #1027: the scheduled-agent editor's effort field offers the
 * resolved list — server caps > curated table > blind ladder — instead of
 * a hardcoded low/medium/high.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'

const { listAvailableModels } = vi.hoisted(() => ({
  listAvailableModels: vi.fn(),
}))

import { useAgent } from './store'

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return { ...actual, listAvailableModels }
})

import { AgentForm } from './components'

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
    // ladder is off/low/medium/high/xhigh/max — it carries high, so use
    // 'minimal': in the blind ladder, absent from Claude's).
    fireEvent.change(picker, { target: { value: 'minimal' } })
    expect(picker).toHaveValue('minimal')
    fireEvent.change(modelPicker, { target: { value: 'llamacpp::qwen3-local' } })
    // qwen3-local's detected list is off/low/xhigh — 'minimal' must reset.
    await waitFor(() => expect(picker).toHaveValue(''))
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
