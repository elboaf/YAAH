import { describe, expect, it, vi } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { SubAgentRoutingCard } from './components'

const byProvider = {
  anthropic: { models: ['claude-opus-4-8'] },
  openai: { models: ['gpt-5'] },
} as Record<string, { models: string[]; error?: string }>

describe('SubAgentRoutingCard', () => {
  it('renders with the auto option selected by default', () => {
    render(
      <SubAgentRoutingCard value="" byProvider={byProvider} onChange={vi.fn()} />,
    )
    expect(screen.getByLabelText('Sub-agent model')).toBeInTheDocument()
    expect(screen.getByLabelText('Sub-agent model')).toHaveValue('')
  })

  it('shows the user-provided value', () => {
    render(
      <SubAgentRoutingCard
        value="anthropic::claude-opus-4-8"
        byProvider={byProvider}
        onChange={vi.fn()}
      />,
    )
    expect(screen.getByLabelText('Sub-agent model')).toHaveValue(
      'anthropic::claude-opus-4-8',
    )
  })

  it('calls onChange with the new value on select change', () => {
    const onChange = vi.fn()
    render(
      <SubAgentRoutingCard
        value=""
        byProvider={byProvider}
        onChange={onChange}
      />,
    )
    fireEvent.change(screen.getByLabelText('Sub-agent model'), {
      target: { value: 'anthropic::claude-opus-4-8' },
    })
    expect(onChange).toHaveBeenCalledWith('anthropic::claude-opus-4-8')
  })

  it('renders from the passed value and edits only through onChange', () => {
    const onChange = vi.fn()
    const { rerender } = render(
      <SubAgentRoutingCard value="" byProvider={byProvider} onChange={onChange} />,
    )
    rerender(
      <SubAgentRoutingCard
        value="openai::gpt-5"
        byProvider={byProvider}
        onChange={onChange}
      />,
    )
    expect(screen.getByLabelText('Sub-agent model')).toHaveValue('openai::gpt-5')
  })
})
