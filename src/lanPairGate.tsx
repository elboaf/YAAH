/**
 * LAN thin-client session + pairing gate (#988).
 *
 * When this page is served by the desktop backend's LAN listener (the
 * two-port topology: the Tauri window's API stays on 127.0.0.1:8765,
 * browsers get http://<desktop-ip>:8766), every API call must carry the
 * per-device pairing token, and a browser that has not paired yet sees
 * only the pairing gate.
 *
 * Detection is structural, not a setting: the desktop window's origin is
 * the Tauri webview or localhost:1420 (dev); a LAN page is a
 * non-localhost origin served by the backend itself. The duplicated
 * Tauri check mirrors the seam in api.ts on purpose - api.ts and this
 * module must stay import-cycle-free (api.ts has no dependency here; the
 * boot fetch wrapper lives at the window layer beneath it).
 */

const LAN_TOKEN_KEY = 'yaah.lan.token'
const LAN_NAME_KEY = 'yaah.lan.name'
export const LAN_TOKEN_HEADER = 'X-Yaah-Lan-Token'

/** Page-session fallback for the token when localStorage rejects writes
 *  (private mode, quota) - keeps a successful pairing working without
 *  persistence (M12 review). */
let _memoryToken = ''

/** Pure origin rule: which hostnames count as "a LAN page served by the
 *  backend" (never the desktop webview, never a dev server on localhost). */
export function isLanOrigin(hostname: string): boolean {
  const h = (hostname || '').toLowerCase()
  return (
    h !== '' &&
    h !== 'localhost' &&
    h !== '127.0.0.1' &&
    h !== '[::1]' &&
    !h.endsWith('.localhost') &&
    !h.endsWith('.local.desktop')
  )
}

export const IS_LAN_PAGE =
  typeof window !== 'undefined' &&
  !('__TAURI_INTERNALS__' in window) &&
  isLanOrigin(window.location.hostname)

export function getLanToken(): string {
  if (_memoryToken) return _memoryToken
  try {
    return localStorage.getItem(LAN_TOKEN_KEY) ?? ''
  } catch {
    return ''
  }
}

export function getLanDeviceName(): string {
  try {
    return localStorage.getItem(LAN_NAME_KEY) ?? ''
  } catch {
    return ''
  }
}

export function storeLanToken(token: string, name: string): void {
  // In-memory FIRST (M12 review): if localStorage rejects the write
  // (private mode, quota), the pairing must still work for this page
  // session - the fetch wrapper reads getLanToken().
  _memoryToken = token
  try {
    localStorage.setItem(LAN_TOKEN_KEY, token)
    localStorage.setItem(LAN_NAME_KEY, name)
  } catch {
    // Storage unavailable: this session still works via the memory
    // fallback; a reload will ask to pair again.
  }
}

export function clearLanToken(): void {
  _memoryToken = ''
  try {
    localStorage.removeItem(LAN_TOKEN_KEY)
  } catch {
    /* nothing to clear */
  }
}

/** Best-effort device label sent at pairing time (shown in the desktop's
 *  device list). The browser family is enough; versions churn. */
export function defaultDeviceName(): string {
  const ua = typeof navigator !== 'undefined' ? navigator.userAgent : ''
  const family = ua.match(/(Firefox|Edg|OPR|Chrome|Safari)/)?.[1]
  const label = family === 'Edg' ? 'Edge' : family === 'OPR' ? 'Opera' : family
  return label ? `${label} browser` : 'browser'
}

// ---- boot fetch wrapper -----------------------------------------------------
// One wrapper around window.fetch at boot: every request this page makes
// (the api() helper, NDJSON streams, image URLs, transcription uploads)
// carries the token without touching each call site. Desktop pages never
// patch (the local UI sends no credentials by invariant).

let patched = false

/** Merge the pairing token into request headers (callers that already
 *  hold headers win; the token is only ever added, never overwritten). */
export function withLanHeaders(
  headersInit: HeadersInit | undefined,
): Headers {
  const headers = new Headers(headersInit)
  const token = getLanToken()
  if (token && !headers.has(LAN_TOKEN_HEADER)) headers.set(LAN_TOKEN_HEADER, token)
  return headers
}

export function patchFetchForLan(): void {
  if (patched || !IS_LAN_PAGE || typeof window === 'undefined') return
  patched = true
  const original = window.fetch.bind(window)
  window.fetch = (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const carried =
      init?.headers ?? (input instanceof Request ? input.headers : undefined)
    return original(input, { ...init, headers: withLanHeaders(carried) })
  }
}

// ---- pairing ----------------------------------------------------------------

export type PairOutcome = { ok: true } | { ok: false; error: string }

export async function pairDevice(
  passphrase: string,
  name: string,
): Promise<PairOutcome> {
  if (!passphrase) return { ok: false, error: 'Enter the passphrase first.' }
  try {
    const res = await fetch('/api/lan/pair', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ passphrase, name: name || defaultDeviceName() }),
    })
    if (res.status === 401)
      return { ok: false, error: 'Wrong passphrase. Check Settings - Connect on the desktop.' }
    if (res.status === 403)
      return { ok: false, error: 'This page was not served by the desktop it is talking to.' }
    if (!res.ok) return { ok: false, error: `Pairing failed (${res.status}).` }
    const data = (await res.json()) as { token?: string }
    if (!data.token) return { ok: false, error: 'The desktop did not return a session.' }
    storeLanToken(data.token, name || defaultDeviceName())
    patchFetchForLan()
    return { ok: true }
  } catch (e) {
    return { ok: false, error: `Cannot reach the desktop: ${String(e)}` }
  }
}

/** Boot check for the LAN page: does this browser hold a working token?
 *  Probed against a real authenticated route, not a dedicated status one
 *  (the management namespace is desktop-only by design).
 *  'needs-pairing' = the desktop ANSWERED and rejected the token (401) -
 *  pair again. 'error' = the desktop could not answer (503, connection
 *  failure) - retryable, do NOT touch the stored token (M12 review):
 *  showing the passphrase gate here would trick a paired device into
 *  re-pairing because of a transient blip. */
export async function assertPaired(): Promise<
  'paired' | 'needs-pairing' | 'error'
> {
  if (!IS_LAN_PAGE) return 'paired'
  patchFetchForLan()
  try {
    const res = await fetch('/api/config', {
      headers: lanTokenHeaders(),
      cache: 'no-store',
    })
    if (res.ok) return 'paired'
    if (res.status === 401) return 'needs-pairing'
    return 'error'
  } catch {
    return 'error'
  }
}

/** Token header for callers that build RequestInit by hand (the wrapper
 *  already covers plain fetch; this is for the few that construct
 *  headers objects directly). */
export function lanTokenHeaders(): Record<string, string> {
  const token = getLanToken()
  return IS_LAN_PAGE && token ? { [LAN_TOKEN_HEADER]: token } : {}
}

// ---- components ---------------------------------------------------------------

import { useEffect, useState } from 'react'

/** Full-screen pairing form: the ONLY thing an unpaired browser sees. */
export function LanPairGate({ onPaired }: { onPaired: () => void }) {
  const [passphrase, setPassphrase] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const submit = async () => {
    if (!passphrase || busy) return
    setBusy(true)
    setError('')
    const outcome = await pairDevice(passphrase, getLanDeviceName())
    setBusy(false)
    if (outcome.ok) onPaired()
    else setError(outcome.error)
  }

  return (
    <div
      className="flex h-full w-full items-center justify-center bg-[#1e1e1e] p-6"
      role="main"
      aria-label="Pair this device with the desktop"
    >
      <form
        className="w-full max-w-sm rounded-lg border border-zinc-700 bg-zinc-900 p-5"
        onSubmit={(e) => {
          e.preventDefault()
          void submit()
        }}
      >
        <h1 className="mb-1 text-sm font-semibold text-zinc-200">YAAH thin client</h1>
        <p className="mb-4 text-xs leading-relaxed text-zinc-500">
          A remote control for the desktop app. Enter the passphrase shown in
          Settings - Connect on the desktop to pair this device.
        </p>
        {/* M12: plain HTTP carries this passphrase in cleartext. The owner
            accepted that trade-off for the LAN threat model (#988); say it
            out loud so nobody pairs over a stranger's network. */}
        <p className="mb-3 rounded border border-amber-700/50 bg-amber-900/20 px-2 py-1.5 text-[11px] leading-relaxed text-amber-200/90">
          This link is not encrypted. Pair only on a network you trust -
          anyone on the same network could read the passphrase. A VPN or SSH
          tunnel keeps this safe off your home network.
        </p>
        <input
          type="password"
          value={passphrase}
          onChange={(e) => setPassphrase(e.target.value)}
          placeholder="Passphrase"
          aria-label="Host passphrase"
          autoFocus
          className="mb-3 w-full rounded border border-zinc-700 bg-zinc-800 px-2.5 py-1.5 text-sm text-zinc-200 placeholder-zinc-600 focus:border-zinc-500 focus:outline-none"
        />
        {error && (
          <p className="mb-3 text-xs text-red-400" role="alert">
            {error}
          </p>
        )}
        <button
          type="submit"
          disabled={busy || !passphrase}
          className="w-full rounded bg-zinc-700 px-3 py-1.5 text-sm text-zinc-100 hover:bg-zinc-600 disabled:cursor-not-allowed disabled:opacity-50"
        >
          {busy ? 'Pairing...' : 'Pair'}
        </button>
      </form>
    </div>
  )
}

/** "Connected to <desktop name>" chip: replaces the desktop window's
 *  implicit local-instance assumption. Desktop pages never render it. */
export function LanConnectedBadge() {
  const [name, setName] = useState('')
  useEffect(() => {
    if (!IS_LAN_PAGE) return
    fetch('/api/remote/info')
      .then((r) => (r.ok ? r.json() : null))
      .then((info: { display_name?: string } | null) => {
        if (info?.display_name) setName(info.display_name)
      })
      .catch(() => {})
  }, [])
  if (!IS_LAN_PAGE) return null
  return (
    <div
      className="fixed right-2 top-1 z-40 rounded bg-zinc-800/90 px-2 py-0.5 font-mono text-[10px] text-zinc-400"
      title="This browser is paired with the desktop YAAH instance"
    >
      {name ? `connected to ${name}` : 'connected to desktop'}
    </div>
  )
}
