// Issue #50: images surface in-app instead of leaving the window.
// Two gaps closed here:
//  1. Chat attachment thumbnails used to shell out to the system browser
//     (openExternal) — now they open a full-res in-app lightbox.
//  2. Computer-use screenshots (and any tool result carrying a stored image
//     rel path) used to fall through to a raw JSON dump in the audit trail —
//     now they render the actual picture, clickable into the same viewer.

import { describe, expect, it, beforeEach, afterEach, vi } from 'vitest'
import { render, screen, cleanup, fireEvent, act } from '@testing-library/react'
import { MessageView, ImageLightbox } from './components'
import { useAgent, type ChatMessage, type ToolCall } from './store'
import * as api from './api'

const PNG_DATA_URL =
  'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='

const userMsg = (images: string[]): ChatMessage => ({
  id: 'u1',
  role: 'user',
  content: 'look at this',
  images,
})

const toolMsg = (tc: ToolCall): ChatMessage => ({
  id: 'a1',
  role: 'assistant',
  content: '',
  toolCalls: [tc],
})

/** Expand the finished turn's collapsed trace line AND its tool row so
 *  ToolCallRow bodies render (assistant messages render ToolCallRow nested
 *  inside TraceLine, both collapsed by default). */
function openTrace(container: HTMLElement) {
  fireEvent.click(screen.getByText(/1 call/))
  fireEvent.click(screen.getByText('[+]'))
  expect(container.textContent).toContain('args:')
}

beforeEach(() => {
  useAgent.setState({ lightboxSrc: null })
})

afterEach(() => {
  cleanup()
  useAgent.setState({ lightboxSrc: null })
})

describe('trace tool results with stored images (#50)', () => {
  it('a screenshot result renders the stored image, not a JSON dump', () => {
    const { container } = render(
      <MessageView
        msg={toolMsg({
          id: 't1',
          name: 'screenshot',
          result: { image: 'screenshots/abc.png', monitor: 1, origin: { x: 0, y: 0 } },
        })}
      />,
    )
    openTrace(container)
    const img = container.querySelector('img')
    expect(img).toBeTruthy()
    expect(img!.getAttribute('src')).toContain('/api/images/screenshots/abc.png')
    // The old failure mode: the raw result JSON as the only rendering.
    expect(container.textContent).not.toContain('"image"')
  })

  it('view_image keeps rendering (generalized branch, same mechanism)', () => {
    const { container } = render(
      <MessageView
        msg={toolMsg({
          id: 't2',
          name: 'view_image',
          result: { image: 'agent/pic.jpg', url: 'https://x/y.jpg' },
        })}
      />,
    )
    openTrace(container)
    const img = container.querySelector('img')
    expect(img).toBeTruthy()
    expect(img!.getAttribute('src')).toContain('/api/images/agent/pic.jpg')
  })

  it('an MCP result with images[] renders every stored image', () => {
    const { container } = render(
      <MessageView
        msg={toolMsg({
          id: 't3',
          name: 'mcp__vision__read',
          result: { result: 'two charts', images: ['mcp/1.png', 'mcp/2.png'] },
        })}
      />,
    )
    openTrace(container)
    const imgs = container.querySelectorAll('img')
    expect(imgs.length).toBe(2)
    expect(imgs[0].getAttribute('src')).toContain('/api/images/mcp/1.png')
    expect(imgs[1].getAttribute('src')).toContain('/api/images/mcp/2.png')
  })

  it('a result with image AND images[] renders both', () => {
    const { container } = render(
      <MessageView
        msg={toolMsg({
          id: 't4',
          name: 'weird_tool',
          result: { image: 'screenshots/main.png', images: ['screenshots/extra.png'] },
        })}
      />,
    )
    openTrace(container)
    expect(container.querySelectorAll('img').length).toBe(2)
  })

  it('a result without an image field still falls through to the JSON dump', () => {
    const { container } = render(
      <MessageView
        msg={toolMsg({
          id: 't5',
          name: 'bash',
          result: { error: 'command failed' },
        })}
      />,
    )
    openTrace(container)
    expect(container.querySelector('img')).toBeNull()
    expect(container.textContent).toContain('command failed')
  })

  it('an error result that happens to carry an image still renders the picture', () => {
    // The image check precedes the JSON dump regardless of other fields —
    // a failed capture that still stored a partial png stays inspectable.
    const { container } = render(
      <MessageView
        msg={toolMsg({
          id: 't6',
          name: 'screenshot',
          result: { image: 'screenshots/partial.png', error: 'stale monitor' },
        })}
      />,
    )
    openTrace(container)
    expect(container.querySelector('img')).toBeTruthy()
  })

  it('clicking a trace image opens the in-app lightbox', () => {
    const { container } = render(
      <>
        <MessageView
          msg={toolMsg({
            id: 't7',
            name: 'screenshot',
            result: { image: 'screenshots/click.png', monitor: 1 },
          })}
        />
        <ImageLightbox />
      </>,
    )
    openTrace(container)
    fireEvent.click(container.querySelector('img')!)
    const viewer = container.querySelector('img[alt="full-size image"]')
    expect(viewer).toBeTruthy()
    expect(viewer!.getAttribute('src')).toContain('/api/images/screenshots/click.png')
    expect(useAgent.getState().lightboxSrc).toBe('screenshots/click.png')
  })
})

describe('attached image thumbnails (#50)', () => {
  it('a stored attachment opens the lightbox in-app — no external hop', () => {
    const { container } = render(
      <>
        <MessageView msg={userMsg(['1/att.png'])} />
        <ImageLightbox />
      </>,
    )
    // The old implementation wrapped the thumbnail in <a target="_blank">.
    expect(container.querySelector('a')).toBeNull()
    fireEvent.click(container.querySelector('img')!)
    const viewer = container.querySelector('img[alt="full-size image"]')
    expect(viewer).toBeTruthy()
    expect(viewer!.getAttribute('src')).toContain('/api/images/1/att.png')
  })

  it('an optimistic (data URL) attachment opens the lightbox with the data URL', () => {
    const { container } = render(
      <>
        <MessageView msg={userMsg([PNG_DATA_URL])} />
        <ImageLightbox />
      </>,
    )
    fireEvent.click(container.querySelector('img')!)
    const viewer = container.querySelector('img[alt="full-size image"]')
    expect(viewer).toBeTruthy()
    expect(viewer!.getAttribute('src')).toBe(PNG_DATA_URL)
  })
})

describe('the lightbox itself (#50)', () => {
  it('esc closes it', () => {
    useAgent.setState({ lightboxSrc: 'screenshots/esc.png' })
    const { container } = render(<ImageLightbox />)
    expect(container.querySelector('img[alt="full-size image"]')).toBeTruthy()
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(useAgent.getState().lightboxSrc).toBeNull()
    expect(container.querySelector('img[alt="full-size image"]')).toBeNull()
  })

  it('clicking the backdrop closes it', () => {
    useAgent.setState({ lightboxSrc: 'screenshots/backdrop.png' })
    const { container } = render(<ImageLightbox />)
    const scrim = container.firstElementChild as HTMLElement
    fireEvent.pointerDown(scrim, { target: scrim })
    expect(useAgent.getState().lightboxSrc).toBeNull()
  })

  it('clicking the image zooms instead of closing', () => {
    useAgent.setState({ lightboxSrc: 'screenshots/zoom.png' })
    const { container } = render(<ImageLightbox />)
    const img = container.querySelector('img[alt="full-size image"]') as HTMLElement
    fireEvent.pointerDown(img, { target: img })
    // Zoomed to 2x: the zoom indicator shows it and the image stays open.
    expect(container.textContent).toContain('2x')
    expect(useAgent.getState().lightboxSrc).toBe('screenshots/zoom.png')
  })

  it('clicking the zoomed image snaps back to fit (the toggle)', () => {
    useAgent.setState({ lightboxSrc: 'screenshots/toggle.png' })
    const { container } = render(<ImageLightbox />)
    const img = container.querySelector('img[alt="full-size image"]') as HTMLElement
    fireEvent.pointerDown(img, { target: img })
    expect(container.textContent).toContain('2x')
    // Second press-and-release without dragging: back to fit (1x).
    fireEvent.pointerDown(img, { target: img })
    fireEvent.pointerUp(img, { button: 0, clientX: 0, clientY: 0 })
    expect(container.textContent).toContain('1x')
    expect(useAgent.getState().lightboxSrc).toBe('screenshots/toggle.png')
  })

  it('a data-URL image saves as image.png, not mid-base64 garbage', async () => {
    useAgent.setState({ lightboxSrc: PNG_DATA_URL })
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(new Uint8Array([1]), {
        headers: { 'content-type': 'image/png' },
      }),
    )
    const clicked: string[] = []
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(function (this: HTMLAnchorElement) {
        clicked.push(this.download)
      })
    const createSpy = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock')
    const revokeSpy = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    try {
      render(<ImageLightbox />)
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'Save image' }))
      })
      expect(clicked).toEqual(['image.png'])
    } finally {
      fetchSpy.mockRestore()
      clickSpy.mockRestore()
      createSpy.mockRestore()
      revokeSpy.mockRestore()
    }
  })

  it('a save finishing after the image switched writes no note under the new image', async () => {
    useAgent.setState({ lightboxSrc: 'screenshots/1/slow.png' })
    let resolveFetch: (r: Response) => void = () => {}
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockReturnValue(
      new Promise<Response>((r) => {
        resolveFetch = r
      }),
    )
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(() => {})
    const createSpy = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock')
    const revokeSpy = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    try {
      render(<ImageLightbox />)
      fireEvent.click(screen.getByRole('button', { name: 'Save image' }))
      // The user moves on to another image while the save is still in flight.
      await act(async () => {
        useAgent.setState({ lightboxSrc: 'screenshots/1/next.png' })
      })
      resolveFetch(new Response(new Uint8Array([1]), {
        headers: { 'content-type': 'image/png' },
      }))
      await act(async () => {})
      // The late completion must not paint its note under the new image.
      expect(useAgent.getState().lightboxSrc).toBe('screenshots/1/next.png')
      expect(screen.queryByRole('status')).toBeNull()
    } finally {
      fetchSpy.mockRestore()
      clickSpy.mockRestore()
      createSpy.mockRestore()
      revokeSpy.mockRestore()
    }
  })

  it('a right-click press does not close; the menu it opens dismisses first', () => {
    useAgent.setState({ lightboxSrc: 'screenshots/rightclick.png' })
    const { container } = render(<ImageLightbox />)
    const scrim = container.firstElementChild as HTMLElement
    // The button-down of a right-click must not close the lightbox.
    fireEvent.pointerDown(scrim, { target: scrim, button: 2 })
    expect(useAgent.getState().lightboxSrc).toBe('screenshots/rightclick.png')
    // The contextmenu that follows opens the save menu.
    fireEvent.contextMenu(scrim)
    expect(screen.getByRole('menu')).toBeTruthy()
    // A primary press while the menu is open dismisses only the menu.
    fireEvent.pointerDown(scrim, { target: scrim, button: 0 })
    expect(screen.queryByRole('menu')).toBeNull()
    expect(useAgent.getState().lightboxSrc).toBe('screenshots/rightclick.png')
  })

  it('a primary press on the stage empty space closes it as a backdrop click', () => {
    useAgent.setState({ lightboxSrc: 'screenshots/stage.png' })
    const { container } = render(<ImageLightbox />)
    const scrim = container.firstElementChild as HTMLElement
    // The stage wrapper is the scrim's first child (pill and caption follow).
    const stage = scrim.children[0] as HTMLElement
    fireEvent.pointerDown(stage, { target: stage, button: 0 })
    expect(useAgent.getState().lightboxSrc).toBeNull()
  })

  it('a right-click on the image at fit opens the menu without zooming (#1289)', () => {
    useAgent.setState({ lightboxSrc: 'screenshots/rc-fit.png' })
    const { container } = render(<ImageLightbox />)
    const img = container.querySelector('img[alt="full-size image"]') as HTMLElement
    // Right-click's pointer-down must not zoom the image under the menu.
    fireEvent.pointerDown(img, { target: img, button: 2 })
    expect(container.textContent).toContain('1x')
    expect(img.getAttribute('style')).toBeNull()
    // The contextmenu bubbles to the scrim: the menu opens over the fit image.
    fireEvent.contextMenu(img)
    expect(screen.getByRole('menu')).toBeTruthy()
  })

  it('a right-click on the image at fit opens the menu without zooming (#1289)', () => {
    useAgent.setState({ lightboxSrc: 'screenshots/rc-fit.png' })
    const { container } = render(<ImageLightbox />)
    const img = container.querySelector('img[alt="full-size image"]') as HTMLElement
    // Right-click's pointer-down must not zoom the image under the menu
    // (fit stays fit - the bug's first surface).
    fireEvent.pointerDown(img, { target: img, button: 2 })
    expect(container.textContent).toContain('1x')
    expect(img.getAttribute('style')).toBeNull()
    // The contextmenu bubbles to the scrim: the menu opens over the fit image.
    fireEvent.contextMenu(img)
    expect(screen.getByRole('menu')).toBeTruthy()
  })

  it('a right-click on a zoomed image arms no pan drag (#1289)', () => {
    useAgent.setState({ lightboxSrc: 'screenshots/rc-zoom.png' })
    const { container } = render(<ImageLightbox />)
    const img = container.querySelector('img[alt="full-size image"]') as HTMLElement
    // Zoom to 2x via the pill button - no drag armed this way.
    fireEvent.click(screen.getByRole('button', { name: 'Zoom in' }))
    expect(container.textContent).toContain('2x')
    // Right-click's pointer-down must not arm a pan drag: a later release
    // near the start must NOT toggle back to fit. If the right-click had
    // armed the drag, the release would toggle (dragged < 4px).
    fireEvent.pointerDown(img, { target: img, button: 2 })
    fireEvent.pointerMove(img, { clientX: 2, clientY: 0 })
    fireEvent.pointerUp(img, { button: 0, clientX: 2, clientY: 0 })
    expect(container.textContent).toContain('2x')
    // The contextmenu still bubbles to the scrim: the menu opens.
    fireEvent.contextMenu(img)
    expect(screen.getByRole('menu')).toBeTruthy()
  })

  it('a drag that returns to its start does not toggle back to fit', () => {
    useAgent.setState({ lightboxSrc: 'screenshots/drag-return.png' })
    const { container } = render(<ImageLightbox />)
    const img = container.querySelector('img[alt="full-size image"]') as HTMLElement
    fireEvent.pointerDown(img, { target: img })
    expect(container.textContent).toContain('2x')
    // Press, drag away, return near the start, release: still a drag.
    fireEvent.pointerMove(img, { clientX: 60, clientY: 0 })
    fireEvent.pointerMove(img, { clientX: 1, clientY: 0 })
    fireEvent.pointerUp(img, { button: 0, clientX: 1, clientY: 0 })
    expect(container.textContent).toContain('2x')
    expect(useAgent.getState().lightboxSrc).toBe('screenshots/drag-return.png')
  })

  it('the pill and caption carry a layer above the zoomed image', () => {
    useAgent.setState({ lightboxSrc: 'screenshots/layer.png' })
    const { container } = render(<ImageLightbox />)
    const scrim = container.firstElementChild as HTMLElement
    // The zoomed image is a transformed element (own stacking context);
    // the pill and the caption must carry relative z-10 to sit above it.
    const pill = scrim.querySelector('.relative.z-10.mt-3') as HTMLElement
    expect(pill).toBeTruthy()
    expect(scrim.querySelector('p.relative.z-10')).toBeTruthy()
  })

  it('the save menu portals to document.body, outside the scrim', () => {
    useAgent.setState({ lightboxSrc: 'screenshots/portal.png' })
    const { container } = render(<ImageLightbox />)
    const scrim = container.firstElementChild as HTMLElement
    fireEvent.contextMenu(scrim)
    const menu = screen.getByRole('menu')
    // Portal target: the menu is NOT a descendant of the lightbox scrim -
    // it must live in the viewport coordinate space (#282 UiScale drift).
    expect(scrim.contains(menu)).toBe(false)
    expect(document.body.contains(menu)).toBe(true)
  })

  it('renders nothing when no image is open', () => {
    const { container } = render(<ImageLightbox />)
    expect(container.firstElementChild).toBeNull()
  })

  // ---- save + menu usability (#50 follow-up, the dad-session gap) ----
  // The Linux webview's native context menu had no usable save/open item,
  // so the lightbox grew an explicit Save button and a right-click menu.

  it('the toolbar has a save button and a close button', () => {
    useAgent.setState({ lightboxSrc: 'screenshots/save.png' })
    render(<ImageLightbox />)
    expect(screen.getByRole('button', { name: 'Save image' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Close' })).toBeTruthy()
    expect(screen.getByText(/right-click to save/)).toBeTruthy()
  })

  it('the close button closes it', () => {
    useAgent.setState({ lightboxSrc: 'screenshots/close-btn.png' })
    render(<ImageLightbox />)
    fireEvent.click(screen.getByRole('button', { name: 'Close' }))
    expect(useAgent.getState().lightboxSrc).toBeNull()
  })

  it('save fetches the image bytes and triggers a blob download', async () => {
    useAgent.setState({ lightboxSrc: 'screenshots/1/abc.png' })
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(new Uint8Array([1, 2, 3]), {
      headers: { 'content-type': 'image/png' },
    }),
    )
    const clicked: string[] = []
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(function (this: HTMLAnchorElement) {
        clicked.push(this.download)
      })
    const createSpy = vi
      .spyOn(URL, 'createObjectURL')
      .mockReturnValue('blob:mock')
    const revokeSpy = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    try {
      render(<ImageLightbox />)
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'Save image' }))
      })
      expect(fetchSpy).toHaveBeenCalledWith(
        expect.stringContaining('/api/images/screenshots/1/abc.png'),
      )
      expect(clicked).toEqual(['abc.png'])
      expect(revokeSpy).toHaveBeenCalled()
      expect(screen.getByRole('status').textContent).toContain('saved')
    } finally {
      fetchSpy.mockRestore()
      clickSpy.mockRestore()
      createSpy.mockRestore()
      revokeSpy.mockRestore()
    }
  })

  it('a data-URL image saves without a backend fetch round-trip', async () => {
    useAgent.setState({ lightboxSrc: PNG_DATA_URL })
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(new Uint8Array([1]), {
      headers: { 'content-type': 'image/png' },
    }),
    )
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(() => {})
    const createSpy = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock')
    const revokeSpy = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    try {
      render(<ImageLightbox />)
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'Save image' }))
      })
      // fetch still runs (data URLs go through fetch), but the anchor name
      // falls back to image.png — the data URL carries no filename.
      expect(clickSpy).toHaveBeenCalled()
    } finally {
      fetchSpy.mockRestore()
      clickSpy.mockRestore()
      createSpy.mockRestore()
      revokeSpy.mockRestore()
    }
  })

  it('a remote-image ref saves through the device image endpoint', async () => {
    useAgent.setState({ lightboxSrc: 'remote-image:devbox:shots/2026/x.png' })
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(new Uint8Array([1]), {
      headers: { 'content-type': 'image/png' },
    }),
    )
    const clicked: string[] = []
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(function (this: HTMLAnchorElement) {
        clicked.push(this.download)
      })
    const createSpy = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock')
    const revokeSpy = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    try {
      render(<ImageLightbox />)
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'Save image' }))
      })
      expect(fetchSpy).toHaveBeenCalledWith(
        expect.stringContaining('/api/remote/devices/devbox/images/shots/2026/x.png'),
      )
      expect(clicked).toEqual(['x.png'])
    } finally {
      fetchSpy.mockRestore()
      clickSpy.mockRestore()
      createSpy.mockRestore()
      revokeSpy.mockRestore()
    }
  })

  it('a failed image fetch reports the failure instead of saving junk', async () => {
    useAgent.setState({ lightboxSrc: 'screenshots/1/gone.png' })
    const fetchSpy = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValue(new Response('nope', { status: 404 }))
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(() => {})
    const createSpy = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock')
    const revokeSpy = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    try {
      render(<ImageLightbox />)
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'Save image' }))
      })
      const note = screen.getByRole('status').textContent || ''
      expect(note).toContain('save failed')
      expect(note).toContain('404')
      expect(clickSpy).not.toHaveBeenCalled()
    } finally {
      fetchSpy.mockRestore()
      clickSpy.mockRestore()
      createSpy.mockRestore()
      revokeSpy.mockRestore()
    }
  })

  it('right-click opens the menu; picking Save image… saves and closes it', async () => {
    useAgent.setState({ lightboxSrc: 'screenshots/ctx.png' })
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(new Uint8Array([9]), {
      headers: { 'content-type': 'image/png' },
    }),
    )
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(() => {})
    const createSpy = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock')
    const revokeSpy = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    try {
      const { container } = render(<ImageLightbox />)
      const scrim = container.firstElementChild as HTMLElement
      fireEvent.contextMenu(scrim, { clientX: 10, clientY: 10 })
      const menu = screen.getByRole('menu', { name: 'Image actions' })
      expect(menu).toBeTruthy()
      expect(screen.getByRole('menuitem', { name: 'Save image…' })).toBeTruthy()
      await act(async () => {
        fireEvent.click(screen.getByRole('menuitem', { name: 'Save image…' }))
      })
      expect(fetchSpy).toHaveBeenCalled()
      expect(clickSpy).toHaveBeenCalled()
      // The menu closed; the lightbox stays open (save is not a close).
      expect(screen.queryByRole('menu')).toBeNull()
      expect(useAgent.getState().lightboxSrc).toBe('screenshots/ctx.png')
    } finally {
      fetchSpy.mockRestore()
      clickSpy.mockRestore()
      createSpy.mockRestore()
      revokeSpy.mockRestore()
    }
  })

  it('the menu Close item closes the lightbox', () => {
    useAgent.setState({ lightboxSrc: 'screenshots/menu-close.png' })
    const { container } = render(<ImageLightbox />)
    fireEvent.contextMenu(container.firstElementChild as HTMLElement)
    fireEvent.click(screen.getByRole('menuitem', { name: 'Close' }))
    expect(useAgent.getState().lightboxSrc).toBeNull()
  })

  it('esc dismisses the menu first, a second esc closes the lightbox', () => {
    useAgent.setState({ lightboxSrc: 'screenshots/menu-esc.png' })
    const { container } = render(<ImageLightbox />)
    fireEvent.contextMenu(container.firstElementChild as HTMLElement)
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(screen.queryByRole('menu')).toBeNull()
    expect(useAgent.getState().lightboxSrc).toBe('screenshots/menu-esc.png')
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(useAgent.getState().lightboxSrc).toBeNull()
  })

  it('a save failure surfaces in the status line instead of dying silently', async () => {
    useAgent.setState({ lightboxSrc: 'screenshots/broken.png' })
    const fetchSpy = vi
      .spyOn(globalThis, 'fetch')
      .mockRejectedValue(new Error('boom'))
    try {
      render(<ImageLightbox />)
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'Save image' }))
      })
      expect(screen.getByRole('status').textContent).toContain('save failed')
      // The lightbox stays open after a failed save.
      expect(useAgent.getState().lightboxSrc).toBe('screenshots/broken.png')
    } finally {
      fetchSpy.mockRestore()
    }
  })

  it('right-click menu offers Copy image; picking it writes the blob to the clipboard', async () => {
    useAgent.setState({ lightboxSrc: 'screenshots/copy.png' })
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(new Uint8Array([9]), {
        headers: { 'content-type': 'image/png' },
      }),
    )
    const write = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { write },
    })
    vi.stubGlobal('ClipboardItem', class {
      constructor(public items: Record<string, Blob>) {}
    })
    try {
      const { container } = render(<ImageLightbox />)
      const scrim = container.firstElementChild as HTMLElement
      fireEvent.contextMenu(scrim, { clientX: 10, clientY: 10 })
      const menu = screen.getByRole('menu', { name: 'Image actions' })
      expect(screen.getByRole('menuitem', { name: 'Copy image' })).toBeTruthy()
      await act(async () => {
        fireEvent.click(screen.getByRole('menuitem', { name: 'Copy image' }))
      })
      expect(fetchSpy).toHaveBeenCalled()
      expect(write).toHaveBeenCalledTimes(1)
      const item = write.mock.calls[0][0][0] as unknown as { items: Record<string, Blob> }
      expect(item.items['image/png']).toBeTruthy()
      // The menu closed; the lightbox stays open and the note confirms.
      expect(screen.queryByRole('menu')).toBeNull()
      expect(useAgent.getState().lightboxSrc).toBe('screenshots/copy.png')
      expect(screen.getByRole('status').textContent).toContain('copied to clipboard')
    } finally {
      fetchSpy.mockRestore()
      vi.unstubAllGlobals()
      Reflect.deleteProperty(navigator, 'clipboard')
    }
  })

  it('a copy failure surfaces in the status line instead of dying silently', async () => {
    useAgent.setState({ lightboxSrc: 'screenshots/copy-broken.png' })
    const fetchSpy = vi
      .spyOn(globalThis, 'fetch')
      .mockRejectedValue(new Error('boom'))
    try {
      render(<ImageLightbox />)
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'Copy image' }))
      })
      expect(screen.getByRole('status').textContent).toContain('copy failed')
      // The lightbox stays open after a failed copy.
      expect(useAgent.getState().lightboxSrc).toBe('screenshots/copy-broken.png')
    } finally {
      fetchSpy.mockRestore()
    }
  })

  // #1277 round: Chromium webviews reject non-PNG clipboard writes, so a JPEG
  // must be re-encoded to PNG before the write (createImageBitmap -> canvas).
  it('a non-PNG image is converted to PNG before the clipboard write', async () => {
    useAgent.setState({ lightboxSrc: 'screenshots/copy.jpg' })
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(new Uint8Array([9]), {
        headers: { 'content-type': 'image/jpeg' },
      }),
    )
    const write = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { write },
    })
    vi.stubGlobal('ClipboardItem', class {
      constructor(public items: Record<string, Blob>) {}
    })
    // jsdom has no canvas: stub the conversion primitives.
    const pngBlob = new Blob([new Uint8Array([1])], { type: 'image/png' })
    vi.stubGlobal('createImageBitmap', async () => ({
      width: 2,
      height: 2,
      close: () => {},
    }))
    const drawImage = vi.fn()
    const toBlob = vi.fn((cb: (b: Blob | null) => void) => cb(pngBlob))
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({
      drawImage,
    } as unknown as CanvasRenderingContext2D)
    vi.spyOn(HTMLCanvasElement.prototype, 'toBlob').mockImplementation(toBlob)
    try {
      const { container } = render(<ImageLightbox />)
      const scrim = container.firstElementChild as HTMLElement
      fireEvent.contextMenu(scrim, { clientX: 10, clientY: 10 })
      await act(async () => {
        fireEvent.click(screen.getByRole('menuitem', { name: 'Copy image' }))
      })
      expect(fetchSpy).toHaveBeenCalled()
      expect(drawImage).toHaveBeenCalled()
      expect(write).toHaveBeenCalledTimes(1)
      const item = write.mock.calls[0][0][0] as unknown as { items: Record<string, Blob> }
      expect(item.items['image/png']).toBe(pngBlob)
      expect(screen.getByRole('status').textContent).toContain('copied to clipboard')
    } finally {
      fetchSpy.mockRestore()
      vi.unstubAllGlobals()
      Reflect.deleteProperty(navigator, 'clipboard')
    }
  })

  // #1277 round: the supersession guard must stop the write itself, not just
  // the notice - a slow copy A superseded by B must never land on the
  // clipboard after B.
  it('a superseded copy never reaches the clipboard', async () => {
    useAgent.setState({ lightboxSrc: 'screenshots/copy.png' })
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(new Uint8Array([9]), {
        headers: { 'content-type': 'image/png' },
      }),
    )
    const write = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { write },
    })
    vi.stubGlobal('ClipboardItem', class {
      constructor(public items: Record<string, Blob>) {}
    })
    try {
      const { container } = render(<ImageLightbox />)
      const scrim = container.firstElementChild as HTMLElement
      fireEvent.contextMenu(scrim, { clientX: 10, clientY: 10 })
      // Hold the fetch open so the copy stays in flight.
      let releaseFetch!: () => void
      fetchSpy.mockImplementation(
        () =>
          new Promise((resolve) => {
            releaseFetch = () =>
              resolve(
                new Response(new Uint8Array([9]), {
                  headers: { 'content-type': 'image/png' },
                }),
              )
          }),
      )
      // Start the copy while the menu is open - it parks on the held fetch.
      await act(async () => {
        fireEvent.click(screen.getByRole('menuitem', { name: 'Copy image' }))
        await new Promise((r) => setTimeout(r, 0))
      })
      // Re-open the menu and Save: Save advances saveGeneration, superseding
      // the in-flight copy. (A pointerdown inside the portal closes the menu,
      // so the menu must be re-opened for the second item.)
      await act(async () => {
        fireEvent.contextMenu(scrim, { clientX: 10, clientY: 10 })
        await new Promise((r) => setTimeout(r, 0))
      })
      await act(async () => {
        fireEvent.click(screen.getByRole('menuitem', { name: 'Save image…' }))
        await new Promise((r) => setTimeout(r, 0))
      })
      // The copy's fetch now resolves - but the guard must have stopped it
      // before the clipboard write.
      releaseFetch()
      await act(async () => {
        await new Promise((r) => setTimeout(r, 0))
      })
      expect(write).not.toHaveBeenCalled()
    } finally {
      fetchSpy.mockRestore()
      vi.unstubAllGlobals()
      Reflect.deleteProperty(navigator, 'clipboard')
    }
  })

  // #1277 round: busy-state cleanup must not depend on the shared
  // saveGeneration - a Save click while a copy is in flight used to strand
  // the toolbar Copy button disabled.
  it('a Save click during an in-flight copy still re-enables the toolbar Copy button', async () => {
    useAgent.setState({ lightboxSrc: 'screenshots/copy.png' })
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(new Uint8Array([9]), {
        headers: { 'content-type': 'image/png' },
      }),
    )
    const write = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { write },
    })
    vi.stubGlobal('ClipboardItem', class {
      constructor(public items: Record<string, Blob>) {}
    })
    try {
      const { container } = render(<ImageLightbox />)
      const scrim = container.firstElementChild as HTMLElement
      fireEvent.contextMenu(scrim, { clientX: 10, clientY: 10 })
      // Hold every fetch open so the copy (and the Save that follows) stay
      // in flight; release them all at the end.
      const resolvers: Array<() => void> = []
      fetchSpy.mockImplementation(
        () =>
          new Promise((resolve) => {
            resolvers.push(() =>
              resolve(
                new Response(new Uint8Array([9]), {
                  headers: { 'content-type': 'image/png' },
                }),
              ),
            )
          }),
      )
      await act(async () => {
        fireEvent.click(screen.getByRole('menuitem', { name: 'Copy image' }))
        await new Promise((r) => setTimeout(r, 0))
      })
      const toolbarCopy = screen.getByRole('button', { name: 'Copy image' }) as HTMLButtonElement
      expect(toolbarCopy.disabled).toBe(true)
      // Save from the toolbar: it advances the shared generation. (The menu
      // is closed while the copy is in flight, and a disabled button cannot
      // be clicked, so the toolbar is the reliable path.)
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'Save image' }))
        await new Promise((r) => setTimeout(r, 0))
      })
      // Both parked fetches resolve; the copy's busy cleanup runs on the
      // copy's own generation, so the button must be usable again.
      resolvers.forEach((r) => r())
      await act(async () => {
        // The copy needs several microtask turns to run its finally block.
        for (let i = 0; i < 20; i++) await new Promise((r) => setTimeout(r, 0))
      })
      expect((screen.getByRole('button', { name: 'Copy image' }) as HTMLButtonElement).disabled).toBe(false)
    } finally {
      fetchSpy.mockRestore()
      vi.unstubAllGlobals()
      Reflect.deleteProperty(navigator, 'clipboard')
    }
  })

  // #1277 round: the menu clamps against its full rendered height, so the
  // Close row stays on-screen when right-clicking near the bottom edge.
  it('the menu clamps its top against the measured menu height', async () => {
    useAgent.setState({ lightboxSrc: 'screenshots/copy.png' })
    const { container } = render(<ImageLightbox />)
    const scrim = container.firstElementChild as HTMLElement
    // jsdom reports offsetHeight 0; the clamp falls back to the 80px reserve.
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 300 })
    fireEvent.contextMenu(scrim, { clientX: 10, clientY: 290 })
    const menu = screen.getByRole('menu', { name: 'Image actions' })
    expect(menu.style.top).toBe('220px')
    // With a measured height the clamp uses it instead of the 80px reserve:
    // Esc dismisses only the menu (Close would close the lightbox). The menu
    // is a fresh node per open, so the height stub goes on the prototype.
    await act(async () => {
      fireEvent.keyDown(window, { key: 'Escape' })
    })
    const offsetDesc = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'offsetHeight')
    Object.defineProperty(HTMLElement.prototype, 'offsetHeight', {
      configurable: true,
      get(this: HTMLElement) {
        return this.getAttribute('role') === 'menu' ? 110 : 0
      },
    })
    fireEvent.contextMenu(scrim, { clientX: 10, clientY: 290 })
    const menu2 = screen.getByRole('menu', { name: 'Image actions' })
    expect(menu2.style.top).toBe('190px')
    if (offsetDesc) Object.defineProperty(HTMLElement.prototype, 'offsetHeight', offsetDesc)
    else Reflect.deleteProperty(HTMLElement.prototype, 'offsetHeight')
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 768 })
  })

  it('saveImageFromUrl names the file after the rel path basename', async () => {
    const fetchSpy = vi.spyOn(api, 'saveImageFromUrl')
    try {
      useAgent.setState({ lightboxSrc: 'screenshots/1/abc.png' })
      render(<ImageLightbox />)
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'Save image' }))
      })
      expect(fetchSpy).toHaveBeenCalledWith(
        expect.stringContaining('/api/images/screenshots/1/abc.png'),
        'screenshots/1/abc.png',
      )
    } finally {
      fetchSpy.mockRestore()
    }
  })
})
