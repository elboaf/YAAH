// #1140: mermaid diagram-fence rendering in agent chat markdown.
//
// Covers the acceptance criteria: fence interception, the streaming
// fallback path (incomplete/invalid source stays a code block, a drawn
// diagram never flip-flops back), hostile-payload safety (the verifier
// rejects script/foreignObject/on* and the fence falls back), non-mermaid
// fences staying byte-identical, and the copy affordance.

import { describe, expect, it, beforeEach, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { AgentMarkdown } from './markdown'
import {
  verifySvg,
  memoizedMermaidRender,
  isMermaidLang,
  __clearMermaidRenderCache,
} from './mermaid'

// Load the real Pele engine once for the suite: the diagram chunks are
// lazily imported by the component, and these tests assert real renders,
// not stubs.
const { ensurePeleEngine } = await import('./mermaid')
await ensurePeleEngine()

const FENCE = (body: string) => '```mermaid\n' + body + '\n```'
const FLOW = 'flowchart LR\n  A[hello] --> B[world]'
const FENCED = FENCE(FLOW)

beforeEach(() => {
  document.body.innerHTML = ''
  __clearMermaidRenderCache()
})

describe('#1140: mermaid fence interception', () => {
  it('renders a mermaid fence as a diagram, not a code block', async () => {
    const { container } = render(<AgentMarkdown content={FENCED} />)
    await waitFor(() => {
      expect(container.querySelector('[data-mermaid-diagram]')).not.toBeNull()
    })
    const svg = container.querySelector('[data-mermaid-diagram] svg')
    expect(svg).not.toBeNull()
    expect(svg!.tagName.toLowerCase()).toBe('svg')
    // No code-block chrome (the lang chip header is diagram-specific here).
    expect(screen.getByText('mermaid')).toBeInTheDocument()
  })

  it('intercepts the info string case-insensitively', async () => {
    const { container } = render(<AgentMarkdown content={'```MERMAID\n' + FLOW + '\n```'} />)
    await waitFor(() => {
      expect(container.querySelector('[data-mermaid-diagram]')).not.toBeNull()
    })
  })

  it('isMermaidLang matches only the bare word', () => {
    expect(isMermaidLang('mermaid')).toBe(true)
    expect(isMermaidLang('MerMaId')).toBe(true)
    expect(isMermaidLang('mermaidx')).toBe(false)
    expect(isMermaidLang(undefined)).toBe(false)
    expect(isMermaidLang('js')).toBe(false)
  })

  it('non-mermaid fences render as code blocks, unchanged', () => {
    const { container } = render(
      <AgentMarkdown content={'```ts\nconst x = 1\n```'} />,
    )
    expect(container.querySelector('[data-mermaid-diagram]')).toBeNull()
    expect(container.querySelector('pre')).not.toBeNull()
    expect(screen.getByText('ts')).toBeInTheDocument()
  })

  it('a diagram carries a copy button holding the original source', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.assign(navigator, { clipboard: { writeText } })
    const { container } = render(<AgentMarkdown content={FENCED} />)
    await waitFor(() => {
      expect(container.querySelector('[data-mermaid-diagram] svg')).not.toBeNull()
    })
    const btn = screen.getByRole('button', { name: 'copy' })
    btn.click()
    await waitFor(() => {
      expect(writeText).toHaveBeenCalledWith(FLOW + '\n')
    })
  })
})

describe('#1140: streaming fallback - never break chat', () => {
  // A wider valid source: the redraw assertions below compare the drawn
  // output before/after, so the second source must render differently.
  const FLOW2 = 'flowchart LR\n  A[hello] --> B[world] --> C[again]'
  const FENCED2 = FENCE(FLOW2)
  it('an incomplete (unterminated) fence renders as a code block', async () => {
    // Mid-stream: the fence is open, the source is a prefix of valid text.
    const { container } = render(
      <AgentMarkdown content={'```mermaid\nflowchart LR\n  A[hello] --'} />,
    )
    // Give the lazy engine a chance to land; the diagram must NOT appear
    // for a source that does not parse.
    await waitFor(() => {
      expect(container.querySelector('[data-mermaid-diagram]')).toBeNull()
    })
    expect(container.textContent).toContain('flowchart LR')
  })

  it('invalid mermaid falls back to the code block with no error UI', async () => {
    const { container } = render(
      <AgentMarkdown content={'```mermaid\nthis is not a diagram at all ~~~\n```'} />,
    )
    await new Promise((r) => setTimeout(r, 50))
    expect(container.querySelector('[data-mermaid-diagram]')).toBeNull()
    expect(container.querySelector('pre')).not.toBeNull()
    // No error card, no exception text spilling into the message.
    expect(container.textContent).not.toMatch(/error|PeleError/i)
  })

  it('a drawn diagram does not flip back to code when the stream appends into it', async () => {
    const { container, rerender } = render(<AgentMarkdown content={FENCED} />)
    await waitFor(() => {
      expect(container.querySelector('[data-mermaid-diagram]')).not.toBeNull()
    })
    // The stream keeps appending inside the fence: the source now fails to
    // parse (unterminated bracket soup), but the diagram must stay drawn.
    rerender(<AgentMarkdown content={FENCE(FLOW + '\n  B[world[ broken [')} />)
    expect(container.querySelector('[data-mermaid-diagram]')).not.toBeNull()
    expect(container.querySelector('[data-mermaid-diagram] svg')).not.toBeNull()
  })

  it('a later valid source redraws the diagram (CodeRabbit #1144)', async () => {
    // Regression: the draw effect used to pin the first draw - a later
    // valid source never redrew. The stream appends INTO the fence, so
    // the source grows and stays parseable.
    const { container, rerender } = render(<AgentMarkdown content={FENCED} />)
    await waitFor(() => {
      expect(container.querySelector('[data-mermaid-diagram] svg')).not.toBeNull()
    })
    const first = container.querySelector('[data-mermaid-diagram] svg')!.outerHTML
    rerender(<AgentMarkdown content={FENCED2} />)
    await waitFor(() => {
      const svg = container.querySelector('[data-mermaid-diagram] svg')
      expect(svg).not.toBeNull()
      expect(svg!.outerHTML).not.toBe(first)
    })
  })

  it('a first-draw failure does not stick: a later valid source draws once the fence completes', async () => {
    // Regression (CodeRabbit #1144): if the FIRST render fails while the
    // engine is already ready, the old `svg !== null` guard could leave
    // the code block up for the instance's lifetime. Mid-stream an
    // incomplete (unterminated) fence is a plain code block; once the
    // stream completes it, the diagram must draw.
    const { container, rerender } = render(
      <AgentMarkdown content={'```mermaid\nflowchart LR\n  A[hello] --'} />,
    )
    await waitFor(() => {
      expect(container.querySelector('[data-mermaid-diagram]')).toBeNull()
    })
    rerender(<AgentMarkdown content={FENCED} />)
    await waitFor(() => {
      expect(container.querySelector('[data-mermaid-diagram] svg')).not.toBeNull()
    })
  })

  it('a failed redraw keeps the last good diagram (no flip-flop back)', async () => {
    const { container, rerender } = render(<AgentMarkdown content={FENCED} />)
    await waitFor(() => {
      expect(container.querySelector('[data-mermaid-diagram] svg')).not.toBeNull()
    })
    const good = container.querySelector('[data-mermaid-diagram] svg')!.outerHTML
    // The stream appends bracket soup: the new source fails to parse.
    rerender(<AgentMarkdown content={FENCE(FLOW + '\n  B[world[ broken [')} />)
    expect(container.querySelector('[data-mermaid-diagram]')).not.toBeNull()
    const now = container.querySelector('[data-mermaid-diagram] svg')!.outerHTML
    expect(now).toBe(good)
  })
})

describe('#1140: hostile payloads - sanitize-then-insert', () => {
  it('verifySvg accepts a clean Pele render', () => {
    const svg = memoizedMermaidRender(FLOW)
    expect(verifySvg(svg)).not.toBeNull()
    expect(verifySvg(svg)!.tagName.toLowerCase()).toBe('svg')
  })

  // The hostile roots carry the SVG namespace (CodeRabbit #1144): without
  // it verifySvg rejects at the root namespace check before the descendant
  // rules ever run, and these tests would pass for the wrong reason. Each
  // rejection is paired with its clean sibling, which must be accepted -
  // so the pair proves the specific rule fired, not the namespace gate.
  const NS = 'xmlns="http://www.w3.org/2000/svg"'

  it('verifySvg rejects a script element', () => {
    expect(verifySvg(`<svg ${NS}><script>alert(1)</script></svg>`)).toBeNull()
    expect(verifySvg(`<svg ${NS}><rect /></svg>`)).not.toBeNull()
  })

  it('verifySvg rejects foreignObject', () => {
    expect(
      verifySvg(
        `<svg ${NS}><foreignObject><div xmlns="http://www.w3.org/1999/xhtml">x</div></foreignObject></svg>`,
      ),
    ).toBeNull()
    expect(verifySvg(`<svg ${NS}><rect /></svg>`)).not.toBeNull()
  })

  it('verifySvg rejects on* event attributes', () => {
    expect(verifySvg(`<svg ${NS}><rect onclick="alert(1)" /></svg>`)).toBeNull()
    expect(verifySvg(`<svg ${NS}><rect ONLOAD="alert(1)" /></svg>`)).toBeNull()
    expect(verifySvg(`<svg ${NS}><rect /></svg>`)).not.toBeNull()
  })

  it('verifySvg rejects on* event attributes on the root <svg>', () => {
    // The descendant scan never sees the root itself (CodeRabbit #1144):
    // the root's own attributes are checked before the loop.
    expect(verifySvg(`<svg ${NS} onload="alert(1)"><rect /></svg>`)).toBeNull()
    expect(verifySvg(`<svg ${NS} ONCLICK="alert(1)"><rect /></svg>`)).toBeNull()
  })

  it('verifySvg rejects html-namespace elements inside the svg', () => {
    expect(
      verifySvg(
        `<svg ${NS}><div xmlns="http://www.w3.org/1999/xhtml">hack</div></svg>`,
      ),
    ).toBeNull()
    expect(verifySvg(`<svg ${NS}><rect /></svg>`)).not.toBeNull()
  })

  it('verifySvg rejects a non-svg root and malformed markup', () => {
    expect(verifySvg('<div>nope</div>')).toBeNull()
    // Unterminated: DOMParser produces a parsererror document.
    expect(verifySvg('<svg>')).toBeNull()
  })

  it('a hostile fence payload cannot execute: nothing injected, fence falls back or renders clean text', async () => {
    // Pele escapes diagram text internally, so a script-tag payload in the
    // source renders as inert text (or fails verification). Either way, no
    // script element and no event attribute may exist in the live DOM.
    const hostile =
      '```mermaid\nflowchart LR\n  A["<script>alert(1)</script>"] --> B["<img src=x onerror=alert(1)>"]\n```'
    const { container } = render(<AgentMarkdown content={hostile} />)
    await new Promise((r) => setTimeout(r, 50))
    expect(container.querySelector('script')).toBeNull()
    expect(container.querySelector('[onerror]')).toBeNull()
    expect(container.querySelector('[onclick]')).toBeNull()
    expect(container.querySelector('foreignObject')).toBeNull()
    expect(container.querySelector('img')).toBeNull()
  })
})

describe('#1140: render memo', () => {
  it('memoizedMermaidRender returns the identical string for the same source', () => {
    const a = memoizedMermaidRender(FLOW)
    const b = memoizedMermaidRender(FLOW)
    expect(a).toBe(b)
  })

  it('a failed render is not cached (a transient mid-stream failure must not stick)', () => {
    expect(() => memoizedMermaidRender('garbage ~~~ not a diagram')).toThrow()
    // Still throws on retry - nothing was cached from the failure... and a
    // later valid source of the SAME text would draw.
    expect(() => memoizedMermaidRender('garbage ~~~ not a diagram')).toThrow()
  })
})