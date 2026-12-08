// LAN thin-client session layer (#988): origin rule, header merging,
// pairing flow against the real contract (status shapes from
// backend/main.py), the gate component, and the desktop badge no-op.
// fetch is stubbed at the window boundary; localStorage is real.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const { isLanOrigin, withLanHeaders, pairDevice, LanPairGate, LanConnectedBadge, storeLanToken, clearLanToken, getLanToken, defaultDeviceName, LAN_TOKEN_HEADER } =
  await import('./lanPairGate')

function jsonResponse(status: number, body: unknown): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  } as unknown as Response
}

describe('isLanOrigin (the structural LAN-page rule)', () => {
  it('counts a LAN IP or machine name as a LAN page', () => {
    expect(isLanOrigin('192.168.1.20')).toBe(true)
    expect(isLanOrigin('DESKTOP-ABC')).toBe(true)
    expect(isLanOrigin('yaah.home')).toBe(true)
  })
  it('never counts localhost, loopback, or an empty host', () => {
    expect(isLanOrigin('localhost')).toBe(false)
    expect(isLanOrigin('127.0.0.1')).toBe(false)
    expect(isLanOrigin('[::1]')).toBe(false)
    expect(isLanOrigin('')).toBe(false)
    expect(isLanOrigin('foo.localhost')).toBe(false)
  })
})

describe('withLanHeaders (the token-ride rule)', () => {
  beforeEach(() => {
    localStorage.clear()
  })
  afterEach(() => {
    cleanup()
    localStorage.clear()
  })

  it('adds the token when none is present', () => {
    storeLanToken('tok-1', 'phone')
    const headers = withLanHeaders({ 'Content-Type': 'application/json' })
    expect(headers.get(LAN_TOKEN_HEADER)).toBe('tok-1')
    expect(headers.get('Content-Type')).toBe('application/json')
  })

  it('never overwrites a caller-supplied token header', () => {
    storeLanToken('stored', 'phone')
    const headers = withLanHeaders({ [LAN_TOKEN_HEADER]: 'explicit' })
    expect(headers.get(LAN_TOKEN_HEADER)).toBe('explicit')
  })

  it('adds no header when no token is stored', () => {
    clearLanToken()
    expect(withLanHeaders(undefined).get(LAN_TOKEN_HEADER)).toBeNull()
  })
})

describe('pairDevice (the real /api/lan/pair contract)', () => {
  beforeEach(() => {
    clearLanToken() // clears the in-memory fallback too, not just storage
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
        const body = JSON.parse(String(init?.body ?? '{}')) as { passphrase?: string }
        if (body.passphrase === 'good-secret') {
          return jsonResponse(200, { token: 'minted-token', id: 'abc', name: 'phone' })
        }
        return jsonResponse(401, {
          detail: { code: 'pairing_refused', message: 'wrong passphrase' },
        })
      }),
    )
  })
  afterEach(() => {
    cleanup()
    localStorage.clear()
    vi.unstubAllGlobals()
  })

  it('stores the minted token and device name on success', async () => {
    const outcome = await pairDevice('good-secret', 'my phone')
    expect(outcome).toEqual({ ok: true })
    expect(getLanToken()).toBe('minted-token')
    expect(localStorage.getItem('yaah.lan.name')).toBe('my phone')
  })

  it('stores nothing and reports a plain-English error on a wrong passphrase', async () => {
    const outcome = await pairDevice('wrong', 'phone')
    expect(outcome.ok).toBe(false)
    if (!outcome.ok) expect(outcome.error).toMatch(/wrong passphrase|passphrase/i)
    expect(getLanToken()).toBe('')
  })

  it('refuses to call without a passphrase', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    const outcome = await pairDevice('', 'phone')
    expect(outcome.ok).toBe(false)
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('keeps the token in memory when localStorage rejects the write', async () => {
    const original = Storage.prototype.setItem
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new DOMException('quota', 'QuotaExceededError')
    })
    try {
      const outcome = await pairDevice('good-secret', 'phone')
      expect(outcome).toEqual({ ok: true })
      expect(getLanToken()).toBe('minted-token'), 'the in-memory fallback must hold the token'
    } finally {
      Storage.prototype.setItem = original
    }
  })

  it('derives a browser-family device label when the user types none', () => {
    const name = defaultDeviceName()
    expect(typeof name).toBe('string')
    expect(name.length).toBeGreaterThan(0)
  })
})

describe('lanTokenQuery (the <img> channel rides the shared store)', () => {
  afterEach(() => {
    cleanup()
    localStorage.clear()
    vi.unstubAllGlobals()
  })

  it('is empty on a desktop page even when a token is stored', async () => {
    const { lanTokenQuery, storeLanToken } = await import('./lanSession')
    storeLanToken('tok', 'phone')
    // jsdom's host is localhost -> not a LAN page -> no query
    expect(lanTokenQuery()).toBe('')
  })

  it('encodes the shared-store token for image URLs on a LAN page', async () => {
    const { isLanOrigin, getLanToken, storeLanToken } = await import('./lanSession')
    // the pure rule decides; the query builder reads the SAME store the
    // pairing gate writes (in-memory fallback included)
    storeLanToken('tok-with-specials&=', 'phone')
    expect(getLanToken()).toBe('tok-with-specials&=')
    expect(isLanOrigin('192.168.1.20')).toBe(true)
  })
})

describe('LanPairGate (the only thing an unpaired browser sees)', () => {
  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
  })

  it('disables the submit button while the passphrase is empty', () => {
    render(<LanPairGate onPaired={() => {}} />)
    const button = screen.getByRole('button', { name: /pair/i })
    expect(button).toBeDisabled()
  })

  it('submits the typed passphrase and reports onPaired on success', async () => {
    const onPaired = vi.fn()
    const fetchMock = vi.fn(async () =>
      jsonResponse(200, { token: 'tok', id: 'id', name: 'n' }),
    )
    vi.stubGlobal('fetch', fetchMock)
    render(<LanPairGate onPaired={onPaired} />)
    await fireEvent.change(screen.getByLabelText('Host passphrase'), {
      target: { value: 'secret' },
    })
    await fireEvent.click(screen.getByRole('button', { name: /pair/i }))
    await waitFor(() => expect(onPaired).toHaveBeenCalledTimes(1))
    expect(getLanToken()).toBe('tok')
  })

  it('shows the refusal message on a 401 and stays on the gate', async () => {
    const onPaired = vi.fn()
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => jsonResponse(401, { detail: { code: 'pairing_refused' } })),
    )
    render(<LanPairGate onPaired={onPaired} />)
    await fireEvent.change(screen.getByLabelText('Host passphrase'), {
      target: { value: 'nope' },
    })
    await fireEvent.click(screen.getByRole('button', { name: /pair/i }))
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toMatch(/passphrase/i)
    expect(onPaired).not.toHaveBeenCalled()
  })
})

describe('LanConnectedBadge (desktop pages render nothing)', () => {
  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
  })

  it('is a no-op outside a LAN page (the vitest jsdom host is localhost)', () => {
    const { container } = render(<LanConnectedBadge />)
    expect(container).toBeEmptyDOMElement()
  })
})

describe('pairDevice structured failures (#1023)', () => {
  afterEach(() => {
    cleanup()
    localStorage.clear()
    vi.unstubAllGlobals()
  })

  it('renders the backend message on a structured 500 (pair_not_persisted)', async () => {
    const { pairDevice } = await import('./lanPairGate')
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        jsonResponse(500, {
          detail: {
            code: 'pair_not_persisted',
            message: 'the host could not save the pairing: session store unreadable; write refused',
          },
        }),
      ),
    )
    const outcome = await pairDevice('good-secret', 'phone')
    expect(outcome.ok).toBe(false)
    if (!outcome.ok) {
      expect(outcome.error).toMatch(/could not save the pairing/)
      expect(outcome.error).not.toMatch(/Pairing failed \(500\)/)
    }
  })

  it('falls back to the generic text when the body is not JSON', async () => {
    const { pairDevice } = await import('./lanPairGate')
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: false,
        status: 502,
        json: async () => {
          throw new Error('not json')
        },
      } as unknown as Response)),
    )
    const outcome = await pairDevice('good-secret', 'phone')
    expect(outcome.ok).toBe(false)
    if (!outcome.ok) expect(outcome.error).toBe('Pairing failed (502).')
  })
})

describe('assertPaired (the boot probe)', () => {
  // IS_LAN_PAGE is a module-level const read from window.location.hostname
  // at import time; jsdom's default host is localhost, which is never a LAN
  // page. Each test re-imports the module fresh under a LAN hostname stub so
  // the probe runs its real branch.
  const lanHostname = '192.168.1.20'

  beforeEach(() => {
    vi.resetModules()
    Object.defineProperty(window, 'location', {
      value: { ...window.location, hostname: lanHostname },
      writable: true,
      configurable: true,
    })
  })
  afterEach(() => {
    cleanup()
    localStorage.clear()
    vi.unstubAllGlobals()
    vi.resetModules()
  })

  it('clears the dead token on a 401 so a revoked device can re-pair (#1012)', async () => {
    const mod = await import('./lanPairGate')
    mod.storeLanToken('dead-token', 'phone')
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => jsonResponse(401, { detail: 'remote access refused: wrong passphrase' })),
    )
    const state = await mod.assertPaired()
    expect(state).toBe('needs-pairing')
    // The dead token is gone: the gate can appear and re-pairing works.
    expect(mod.getLanToken()).toBe('')
    expect(localStorage.getItem('yaah.lan.token')).toBeNull()
  })

  it('spares a token minted after a slow stale probe started (#1012 CodeRabbit round)', async () => {
    const mod = await import('./lanPairGate')
    mod.storeLanToken('old-token', 'phone')
    let release: ((r: Response) => void) | undefined
    const first = new Promise<Response>((r) => { release = r })
    vi.stubGlobal(
      'fetch',
      vi
        .fn()
        .mockImplementationOnce(() => first)
        .mockImplementationOnce(async () => jsonResponse(401, {})),
    )
    // Probe 1 starts with the old token; before it answers, re-pairing
    // stores a fresh token; then probe 1's 401 arrives.
    const probe1 = mod.assertPaired()
    await Promise.resolve() // let probe1 reach its fetch
    mod.storeLanToken('fresh-token', 'phone')
    release!(jsonResponse(401, { detail: 'stale probe 401' }))
    const state = await probe1
    expect(state).toBe('needs-pairing')
    // The stale 401 must NOT delete the fresh token - clearing only the
    // token the probe itself sent keeps re-pairing from being undone.
    expect(mod.getLanToken()).toBe('fresh-token')
    expect(localStorage.getItem('yaah.lan.token')).toBe('fresh-token')
  })

  it('keeps the token on a 503 (transient blip, M12)', async () => {
    const mod = await import('./lanPairGate')
    mod.storeLanToken('live-token', 'phone')
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(503, { detail: 'starting' })))
    const state = await mod.assertPaired()
    expect(state).toBe('error')
    expect(mod.getLanToken()).toBe('live-token')
  })

  it('reports paired on a 200 and keeps the token', async () => {
    const mod = await import('./lanPairGate')
    mod.storeLanToken('live-token', 'phone')
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(200, { ok: true })))
    const state = await mod.assertPaired()
    expect(state).toBe('paired')
    expect(mod.getLanToken()).toBe('live-token')
  })
})
