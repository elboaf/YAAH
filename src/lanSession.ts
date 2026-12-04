/**
 * LAN thin-client session state (#988) - the shared module.
 *
 * Everything about "is this page LAN-served, and what is its pairing
 * token" lives HERE so every consumer (api.ts image URLs, the pairing
 * gate, the fetch wrapper) reads ONE source of truth. CodeRabbit round
 * 2: api.ts's lanTokenQuery originally duplicated the origin rule and
 * read localStorage directly, bypassing the in-memory token fallback -
 * a private-mode browser would pair fine and then load zero images.
 */

export const LAN_TOKEN_KEY = 'yaah.lan.token'
export const LAN_NAME_KEY = 'yaah.lan.name'
export const LAN_TOKEN_HEADER = 'X-Yaah-Lan-Token'

/** Page-session fallback for the token when localStorage rejects writes
 *  (private mode, quota) - keeps a successful pairing working without
 *  persistence. */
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
  // session - the fetch wrapper and image URLs read getLanToken().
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

/** Query-string form for the ONE channel that cannot send headers:
 *  <img> src URLs (M11). Empty outside LAN pages or when unpaired. The
 *  backend accepts it exclusively on image paths. */
export function lanTokenQuery(): string {
  if (!IS_LAN_PAGE) return ''
  const token = getLanToken()
  return token ? `?token=${encodeURIComponent(token)}` : ''
}

let patched = false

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
