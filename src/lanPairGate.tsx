/**
 * LAN thin-client pairing gate + session layer (#988).
 *
 * Session STATE lives in lanSession.ts (shared with api.ts's image URLs
 * - one source of truth for the LAN check and the token store, so the
 * in-memory fallback covers every channel). This module holds the
 * pairing FLOW: the boot probe, the /api/lan/pair call, and the gate
 * components a LAN page sees before it is paired.
 */

import { useEffect, useState } from 'react'
import {
  IS_LAN_PAGE,
  getLanToken,
  getLanDeviceName,
  storeLanToken,
  clearLanToken,
  defaultDeviceName,
  patchFetchForLan,
} from './lanSession'

export {
  IS_LAN_PAGE,
  isLanOrigin,
  getLanToken,
  getLanDeviceName,
  storeLanToken,
  clearLanToken,
  defaultDeviceName,
  LAN_TOKEN_HEADER,
  withLanHeaders,
  lanTokenQuery,
  patchFetchForLan,
} from './lanSession'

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
    if (!res.ok) {
      // #1023: the backend's structured failures (pair_not_persisted and
      // friends) carry a message written for the user - render it instead
      // of a generic status-only dead end.
      let detail: { code?: string; message?: string } | undefined
      try {
        const body = (await res.json()) as { detail?: { code?: string; message?: string } }
        detail = body?.detail
      } catch {
        /* non-JSON body: fall back to the generic text below */
      }
      if (detail?.message) return { ok: false, error: detail.message }
      return { ok: false, error: `Pairing failed (${res.status}).` }
    }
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
  const probedToken = getLanToken()
  try {
    const res = await fetch('/api/config', {
      headers: { 'X-Yaah-Lan-Token': probedToken },
      cache: 'no-store',
    })
    if (res.ok) return 'paired'
    if (res.status === 401) {
      // #1012: the desktop ANSWERED and rejected the token - it was
      // revoked (or the host rotated its passphrase). Clear the dead
      // token so the pairing gate appears and re-pairing is possible;
      // keeping it bricked the device until site data was cleared.
      // Clear only the token THIS probe sent (CodeRabbit round): a
      // slower overlapping probe with the old token could 401 AFTER
      // re-pairing stored a new one - an unconditional clear would
      // then delete the fresh token and force another re-pair.
      if (getLanToken() === probedToken) clearLanToken()
      return 'needs-pairing'
    }
    return 'error'
  } catch {
    return 'error'
  }
}

// ---- components ---------------------------------------------------------------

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
