// show_image must render the artwork INLINE in the message flow, exactly
// like generate_image / upscale_image (#401). The backend marks every
// successful show_image result display:"inline" and the tool doc promises
// "returns display:inline so the artwork appears in the message flow" -
// but the frontend's inline gates were name-based (generate_image /
// upscale_image only), so a show_image result fell through to the
// expandable audit chip and the user never saw the image in chat.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render } from '@testing-library/react'

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return actual
})

import { MessageView, ToolCallRow } from './components'
import { isInlineImageAnchor } from './emissionSegments'
import { useAgent, type ChatMessage, type ToolCall } from './store'

const showResult = {
  image: 'agent/abc.png',
  display: 'inline',
  url: 'https://example.com/cat.jpg',
  note: 'Image downloaded from the URL above; shown below.',
}

const agentMsg = (over: Partial<ChatMessage>): ChatMessage => ({
  id: 'a1',
  role: 'assistant',
  content: '',
  ...over,
})

const showCall = (over: Partial<ToolCall>): ToolCall => ({
  id: 't1',
  name: 'show_image',
  args: { url: 'https://example.com/cat.jpg' },
  ...over,
})

const msg = () =>
  agentMsg({
    content: ' Here is the diagram.',
    toolCalls: [showCall({ result: showResult, contentOffset: 0 })],
  })

afterEach(() => {
  cleanup()
  useAgent.setState({ lightboxSrc: null })
})

describe('show_image renders inline in the message flow', () => {
  it('ToolCallRow renders the artwork without expanding anything', () => {
    const { container } = render(<ToolCallRow tc={showCall({ result: showResult })} />)
    const img = container.querySelector('img')
    expect(img).toBeTruthy()
    expect(img!.getAttribute('src')).toContain('/api/images/agent/abc.png')
  })

  it('MessageView anchors the artwork inline (no trace expand needed)', () => {
    const { container } = render(<MessageView msg={msg()} />)
    const img = container.querySelector('img[alt="shown image"]')
    expect(img).toBeTruthy()
    expect(img!.getAttribute('src')).toContain('/api/images/agent/abc.png')
    expect(container.textContent).toContain('Here is the diagram.')
  })

  it('isInlineImageAnchor accepts a marker-carrying show_image result', () => {
    expect(isInlineImageAnchor(showCall({ result: showResult }))).toBe(true)
  })

  it('the audit chip stays: args hidden until the expander opens', () => {
    const { container } = render(<MessageView msg={msg()} />)
    expect(container.textContent).toContain('show_image')
    expect(container.textContent).not.toContain('"url"')
    const expander = Array.from(container.querySelectorAll('span')).find(
      (b) => b.textContent === '[+]',
    )
    expect(expander).toBeTruthy()
    fireEvent.click(expander!)
    expect(container.textContent).toContain('example.com/cat.jpg')
    expect(container.querySelector('img[alt="shown image"]')).toBeTruthy()
  })

  it('clicking the artwork opens the lightbox', () => {
    const { container } = render(<MessageView msg={msg()} />)
    const img = container.querySelector('img[alt="shown image"]')!
    fireEvent.click(img)
    expect(useAgent.getState().lightboxSrc).toBe('agent/abc.png')
  })

  it('mid-run (no result yet) nothing anchors - the ticker chip runs', () => {
    const { container } = render(
      <MessageView
        live
        msg={agentMsg({
          content: ' Fetching',
          toolCalls: [showCall({ contentOffset: 0 })],
        })}
      />,
    )
    expect(container.querySelector('img')).toBeNull()
    expect(container.textContent).toContain('show_image')
  })

  it('a failed show_image anchors nothing and shows no phantom image', () => {
    const { container } = render(
      <MessageView
        msg={agentMsg({
          content: 'let me try another source',
          toolCalls: [showCall({ result: { error: 'local image file not found: x.png' }, contentOffset: 0 })],
        })}
      />,
    )
    expect(container.querySelector('img')).toBeNull()
  })

  it('a display:inline result from an unknown future tool anchors too', () => {
    // Marker-driven: any tool the backend marks display:"inline" with a
    // stored image renders inline, not just the three known names.
    const { container } = render(
      <MessageView
        msg={agentMsg({
          content: ' behold',
          toolCalls: [
            showCall({
              name: 'mcp__slides__render',
              result: { image: 'agent/deck.png', display: 'inline' },
              contentOffset: 0,
            }),
          ],
        })}
      />,
    )
    const img = container.querySelector('img')
    expect(img).toBeTruthy()
    expect(img!.getAttribute('src')).toContain('/api/images/agent/deck.png')
  })

  it('a display:inline result WITHOUT a stored image stays in the trace', () => {
    // Guard against decorative mimicry: no image rel, no anchor.
    const { container } = render(
      <MessageView
        msg={agentMsg({
          content: 'nothing to show',
          toolCalls: [showCall({ result: { display: 'inline', note: 'no image' }, contentOffset: 0 })],
        })}
      />,
    )
    expect(container.querySelector('img')).toBeNull()
  })

  it('a non-inline result with an image keeps the #50 trace behavior', () => {
    // view_image etc.: never anchors at message level; the artwork lives
    // behind the trace expander AND the row's own [+] expander (#50).
    const { container } = render(
      <MessageView
        msg={agentMsg({
          content: 'what I saw',
          toolCalls: [
            showCall({
              name: 'view_image',
              result: { image: 'agent/seen.png' },
              contentOffset: 0,
            }),
          ],
        })}
      />,
    )
    expect(container.querySelector('img')).toBeNull()
    // open the trace, then the row's expander; jsdom cannot see into the
    // overflow-auto panel while collapsed, so both clicks are needed.
    fireEvent.click(container.querySelector('button')!)
    const rowExpander = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent?.includes('[+]'),
    )
    expect(rowExpander).toBeTruthy()
    fireEvent.click(rowExpander!)
    expect(container.querySelector('img')).toBeTruthy()
  })
})
