"""LAN thin-client hosting (#988).

The browser thin client is a second view and control surface of THIS
desktop instance: same backend, same conversation store, same agent
loop. It rides its own listener so the desktop's loopback world
(127.0.0.1:8765, the Tauri window's API) stays byte-for-byte untouched
-- the owner's explicit two-port decision in the #988 grilling session.

Trust model (the owner's decision, D1): a PAIRED browser is a new trust
class, "local-equivalent for THIS instance only". Pairing happens once
with the host passphrase and mints a per-device session token; from then
on the browser authenticates with the token, never the passphrase. The
middleware in backend/main.py treats a token-authenticated,
origin-consistent request from beyond loopback exactly like a local UI
request. Every remote-PEER fail-close (the /api/conversations and
/api/agent namespace gates) keeps applying to unpaired and peer traffic.

Security gates for a LAN API request, in order:
1. Session token (X-Yaah-Lan-Token) must resolve to a paired session --
   the real gate, since a foreign web page cannot hold the token.
2. Exact-origin check per request (#788 lesson, adapted): an Origin
   header is admitted only when its scheme://host:port equals the origin
   this request actually arrived at. No regex, no stored pattern, no
   hand-managed set -- a DHCP change or a hostname spelling cannot break
   it, and a different port is always a different origin.

The LAN listener dispatches by path: /api/* (and /healthz) proxy into
the one FastAPI app object -- same routes, same middleware, and the
middleware sees the phone's REAL client IP -- everything else serves
the built frontend (dist/) with an index.html fallback.
"""

from __future__ import annotations

import asyncio
import mimetypes
import os
import secrets
import threading
import time
import uuid
import json
from pathlib import Path

from backend.agent.config import load_config, save_config

log = __import__("logging").getLogger(__name__)

DEFAULT_LAN_PORT = 8766  # the #988 decision: next to 8765, easy to remember
TOKEN_HEADER = "x-yaah-lan-token"
_LAST_SEEN_PERSIST_INTERVAL = 60.0


# ---- configuration -------------------------------------------------------

def lan_config(cfg: dict | None = None) -> dict:
    """The stored lan_hosting block with defaults applied. hosting is OFF
    by default (the #988 decision) -- nothing listens on the LAN until
    the user flips the toggle."""
    cfg = cfg if cfg is not None else load_config()
    blk = cfg.get("lan_hosting") or {}
    if not isinstance(blk, dict):
        return {"enabled": False, "port": DEFAULT_LAN_PORT, "pair_passphrase": ""}
    try:
        port = int(blk.get("port", DEFAULT_LAN_PORT))
    except (TypeError, ValueError):
        port = DEFAULT_LAN_PORT
    return {
        # Raw keys pass through first; the normalized fields below win so
        # callers never see a string port or an absent enabled.
        **blk,
        # Write-only dedicated pairing passphrase. Empty = pair with the
        # shared remote passphrase (Settings -> Connect) -- one secret to
        # rule both surfaces, the common case.
        "pair_passphrase": str(blk.get("pair_passphrase") or ""),
        "enabled": bool(blk.get("enabled", False)),
        "port": port,
    }


def pairing_passphrase(cfg: dict | None = None) -> str:
    """The passphrase a NEW device must present to pair: the dedicated
    lan_hosting.pair_passphrase when set, else the existing remote
    passphrase (Settings -> Connect) -- reuse, not reinvention (#988)."""
    blk = lan_config(cfg)
    dedicated = (blk.get("pair_passphrase") or "").strip()
    if dedicated:
        return dedicated
    cfg = cfg if cfg is not None else load_config()
    return str((cfg.get("remote") or {}).get("passphrase") or "")


# ---- session store -------------------------------------------------------
# In-process map: token -> session row. Rows persist in config.json under
# lan_hosting.sessions as {token, id, name, created, last_seen} so a
# backend restart keeps paired devices paired (the phone never re-pairs).

_sessions: dict[str, dict] = {}
_lock = threading.Lock()

# token -> the hub sessions of open sockets paired with it (#1182
# review: a revocation must cut the device's ALREADY-OPEN socket feed
# immediately, not wait for its next frame). Hub sessions are dicts, so
# they live in a list; a socket that drops removes itself.
_socket_sessions: dict[str, list] = {}
_socket_lock = threading.Lock()
# Sessions live in THEIR OWN file (round-2 review, id 4796198584): the
# previous design mirrored them into config.json, which made every
# config.json writer on the process (last_workspace stamps, agent
# updates, anything touching settings) a potential stale-snapshot writer
# that could resurrect a revoked session. A dedicated store with a
# single writer lock removes that race class wholesale: no other module
# writes this file, so last-writer-wins here is always session-truth.
_store_lock = threading.RLock()
_loaded = False
_last_persist = 0.0
# #1025: the throttle key must match the data's granularity. The old
# process-global stamp let the first heartbeat write of a window consume
# it, silently dropping every OTHER session's last_seen for the whole
# 60s. This dict records, per session token, the last_seen value that is
# already durable; a persist fires when any session's in-memory stamp has
# moved past its own durable value by the interval - and then snapshots
# ALL rows, so no write is ever dropped.
_persisted_seen: dict[str, float] = {}


def _sessions_due_for_persist(now: float) -> bool:
    """True when any session's in-memory last_seen has moved at least
    _LAST_SEEN_PERSIST_INTERVAL past its own last persisted value (or it
    has no recorded durable value yet - a fresh pair)."""
    # The dict read rides _store_lock, but a test may swap the lock for
    # an object whose __enter__ raises (the heartbeat-failure injection);
    # the eligibility check itself must not propagate that - the writer
    # owns the failure reporting.
    try:
        with _store_lock:
            for token, row in _sessions.items():
                seen = float(row.get("last_seen") or 0.0)
                durable = _persisted_seen.get(token)
                if durable is None or seen - durable >= _LAST_SEEN_PERSIST_INTERVAL:
                    return True
    except OSError:
        return True
    return False


def _sessions_path() -> Path:
    """Beside config.json (same YAAH_CONFIG_PATH / home logic), so test
    redirection and packaging behave exactly like the main config."""
    import backend.agent.config as config_mod

    return Path(config_mod.CONFIG_PATH).parent / "lan_sessions.json"


def _load_sessions() -> None:
    global _loaded
    if _loaded:
        return
    # One-time migration (the feature spent one day on master with
    # sessions mirrored inside config.json): import those rows once, so
    # no paired device has to re-pair across the revert/re-land.
    try:
        if not _sessions_path().exists():
            legacy = (load_config().get("lan_hosting") or {}).get("sessions")
            if isinstance(legacy, list) and legacy:
                for row in legacy:
                    if isinstance(row, dict) and row.get("token"):
                        _sessions[str(row["token"])] = dict(row)
                _loaded = True
                _persist_sessions(force=True)
                return
    except Exception as e:  # noqa: BLE001 - migration is best-effort
        log.warning("lan session legacy import skipped: %s", e)
    try:
        raw = _sessions_path().read_text(encoding="utf-8")
        rows = json.loads(raw)
    except FileNotFoundError:
        # A genuinely MISSING store is empty, and writes may create it.
        rows = []
    except (OSError, ValueError) as e:
        # Round-3 review (4796833120): UNREADABLE is not EMPTY. Marking
        # the map loaded here would let the next pairing PERSIST an
        # only-new-session store over an existing file whose devices
        # would all silently drop their pairing. Stay unloaded: reads
        # answer from whatever is in memory, writes to the shared store
        # are held off until the existing file actually loads.
        log.warning("lan session store unreadable (%s); session WRITES "
                    "are held off until the store loads", e)
        return
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and row.get("token"):
                _sessions[str(row["token"])] = dict(row)
    _loaded = True


def _persist_sessions(*, force: bool = False) -> None:
    """Write sessions to their own file, atomically (tmp + os.replace).
    Throttled for the heartbeat path; pair/revoke call it with force=True
    for a durable write.

    #1025: the heartbeat throttle is per-SESSION, not process-global. The
    window opens when ANY session's in-memory last_seen has moved past
    its own last durable value by the interval; the write then snapshots
    ALL rows, so a second device's stamp inside the window is never
    dropped - the old global stamp lost every but one session per 60s.

    A heartbeat failure is swallowed ON PURPOSE (#988 review): a valid
    request must not fail in middleware because the disk is briefly
    unwritable. The stamps stay eligible - the next call retries.
    Pair and revoke let the failure raise so the caller can report a
    real error instead of pretending the write stuck."""
    global _last_persist
    now = time.time()
    if not force and not _sessions_due_for_persist(now):
        return
    try:
        # Round-3 review (4796833120): an unreadable existing store
        # leaves _loaded False on purpose - do not overwrite a file we
        # have not read with an empty/new session set.
        _load_sessions()
        if not _loaded:
            raise OSError("session store unreadable; write refused")
        with _store_lock:
            path = _sessions_path()
            payload = json.dumps([dict(row) for row in _sessions.values()])
            tmp = path.with_suffix(".tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, path)
            _persisted_seen.clear()
            _persisted_seen.update(
                {token: float(row.get("last_seen") or 0.0)
                 for token, row in _sessions.items()}
            )
        _last_persist = now
    except Exception as e:  # noqa: BLE001 - heartbeat is best-effort by design
        if force:
            raise
        log.warning("lan session heartbeat persist failed (retried later): %s", e)


def pair(passphrase: str, name: str) -> dict | None:
    """Exchange the host passphrase for a per-device session token.
    Constant-time compare; None on a wrong passphrase (route maps to 401)."""
    _load_sessions()
    expected = pairing_passphrase()
    if not expected or not passphrase:
        return None
    # compare_digest accepts only ASCII str inputs; a passphrase with any
    # non-ASCII character would raise and surface as a 500 (#988 review).
    # Compare encoded bytes so every passphrase that Settings accepts also
    # pairs.
    if not secrets.compare_digest(passphrase.strip().encode("utf-8"),
                                  expected.strip().encode("utf-8")):
        return None
    token = secrets.token_urlsafe(32)
    row = {
        "token": token,
        "id": uuid.uuid4().hex[:12],
        "name": (name or "").strip() or "browser",
        "created": time.time(),
        "last_seen": time.time(),
    }
    with _lock:
        _sessions[token] = row
    try:
        _persist_sessions(force=True)  # durable: a pair that vanishes on restart is a lie
    except Exception:
        # Round-2 review (id 4796198589): the write failed, so the route
        # will report pair_not_persisted - the in-memory row must go with
        # it, or a retry pairs a SECOND device while this one lingers.
        with _lock:
            _sessions.pop(token, None)
        raise
    return {"token": token, "id": row["id"], "name": row["name"]}


def resolve_session(token: str) -> dict | None:
    """Resolve a session token, refreshing its last-seen stamp (the
    presence signal behind the Settings device list)."""
    if not token:
        return None
    _load_sessions()
    with _lock:
        row = _sessions.get(token)
        if row is None:
            return None
        row["last_seen"] = time.time()
        return dict(row)


_pending_revocations: set[str] = set()


def register_socket_sessions(token: str, session) -> None:
    """Track an open socket's hub session so a revocation can cut it.

    The /ws route registers its hub session here after accept, and
    unregisters when the socket dies (#1182 review: revocation must
    cut the feed of an already-open socket immediately)."""
    with _socket_lock:
        _socket_sessions.setdefault(token, []).append(session)


def unregister_socket_sessions(token: str, session) -> None:
    with _socket_lock:
        subs = _socket_sessions.get(token)
        if subs is None:
            return
        try:
            subs.remove(session)
        except ValueError:
            pass
        if not subs:
            _socket_sessions.pop(token, None)


def _cut_socket_sessions(token: str) -> None:
    """Cut every open hub session paired with `token` (revocation path).

    Called with the module _lock held; the hub's own state lock is taken
    inside hub.revoke_session (no lock cycles: hub never touches this
    module)."""
    from backend.agent import hub

    with _socket_lock:
        sessions = list(_socket_sessions.pop(token, ()))
    for session in sessions:
        hub.revoke_session(session)


def revoke_session(session_id: str) -> bool:
    _load_sessions()
    removed = False
    cut_tokens: list[str] = []
    with _lock:
        for token, row in list(_sessions.items()):
            if row.get("id") == session_id:
                del _sessions[token]
                removed = True
                cut_tokens.append(token)
        for token in cut_tokens:
            # Cut the device's already-open socket feeds NOW (#1182
            # review): a client that sends no further frame must not
            # keep receiving events for its existing subscriptions.
            _cut_socket_sessions(token)
    pending = session_id in _pending_revocations
    if not removed and not pending:
        return False
    global _last_persist
    _last_persist = 0.0
    try:
        _persist_sessions(force=True)
    except Exception:
        # M5: a revocation whose write failed stays PENDING - the device is
        # already dead in memory, and a retry persists the deletion and
        # reports success once it is durable, even though the session is
        # no longer in the map.
        _pending_revocations.add(session_id)
        raise
    _pending_revocations.discard(session_id)
    return True


def list_sessions() -> list[dict]:
    """Public rows for the Settings device list: never the token itself."""
    _load_sessions()
    with _lock:
        rows = sorted(_sessions.values(), key=lambda r: r.get("created", 0))
    return [
        {
            "id": r.get("id", ""),
            "name": r.get("name", "browser"),
            "created": r.get("created", 0),
            "last_seen": r.get("last_seen", 0),
        }
        for r in rows
    ]


def active_session_count() -> int:
    _load_sessions()
    with _lock:
        return len(_sessions)


# ---- request authentication ---------------------------------------------

def _request_origin(request) -> str:
    """The origin THIS request arrived at, from the Host header (the
    listener's actual bind name) plus the connection scheme. The Host
    header already omits default ports exactly like an Origin header
    does, so the two forms compare cleanly."""
    scope = request.scope
    scheme = scope.get("scheme") or "http"
    host = (request.headers.get("host") or "").strip()
    return f"{scheme}://{host.lower()}"


def origin_allowed(request) -> bool:
    """Exact-origin check (#788 lesson, per-request form). An Origin
    header is admitted only when it equals the origin the request
    arrived at -- same scheme, same host, same port. No Origin means a
    non-browser caller (curl, httpx, the test client): allowed, matching
    the long-standing no-Origin-is-not-a-browser rule the install route
    already uses. The session token is the real gate; this is defense in
    depth against a cross-origin PAGE that somehow learned a token."""
    origin = (request.headers.get("origin") or "").strip()
    if not origin:
        return True
    expected = _request_origin(request)
    return origin.lower() == expected.lower()


def authenticate_request(request, token: str | None = None) -> dict | None:
    """The middleware's LAN branch: resolve the session token and check
    the origin. Returns the session row when the request may proceed
    exactly like a local UI request, else None (the caller falls through
    to the existing passphrase demand / peer gates).

    The origin check runs BEFORE resolve_session: resolving stamps
    last_seen, and presence must only move for requests that pass the
    origin gate (#988 review) - a cross-origin probe with a stolen token
    must not refresh the device's 'active now' badge.

    `token` overrides the header source: <img> tags cannot send custom
    headers, so image GETs may carry the token as a query parameter
    instead (M11 review) - same session resolution, same origin gate."""
    if not origin_allowed(request):
        log.warning(
            "lan request refused: origin %s does not match request origin %s",
            request.headers.get("origin"), _request_origin(request),
        )
        return None
    if token is None:
        token = request.headers.get(TOKEN_HEADER) or ""
    session = resolve_session(token)
    if session is None:
        return None
    _persist_sessions()  # throttled, best-effort heartbeat write
    return session


# ---- static frontend -----------------------------------------------------

_STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".map": "application/json",
    ".webmanifest": "application/manifest+json",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


def resolve_dist_dir() -> Path | None:
    """Where the built frontend lives, if anywhere. Order: explicit env
    override, the packaged layout (Tauri ships dist/ into the resource
    dir and spawns the sidecar beside it; YAAH_BACKEND_EXE carries the
    sidecar path for onedir runs whose cwd is not the resource dir), then
    the repo layout for dev runs. None = serve nothing, API-only exactly
    as before this feature."""
    candidates: list[Path] = []
    env = os.environ.get("YAAH_DIST_DIR")
    if env:
        candidates.append(Path(env))
    exe = os.environ.get("YAAH_BACKEND_EXE")
    if exe:
        candidates.append(Path(exe).resolve().parent / "dist")
    candidates.append(Path.cwd() / "dist")
    candidates.append(Path(__file__).resolve().parents[2] / "dist")
    for candidate in candidates:
        try:
            if (candidate / "index.html").is_file():
                return candidate
        except OSError:
            continue
    return None


class LanDispatchApp:
    """ASGI dispatcher for the LAN listener: API paths go into the one
    real app (same middleware, real client IP visible), everything else
    serves the built SPA."""

    def __init__(self, inner_app):
        self.inner = inner_app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.inner(scope, receive, send)
            return
        # Mark the scope so the middleware (and the #1182 /ws route)
        # knows this connection arrived on the LAN listener: THERE, the
        # pairing rules apply to everyone - a same-PC browser on the LAN
        # port pairs exactly like a phone (#988: no special cases).
        # Loopback trust belongs to the desktop's own 8765 listener,
        # never to this one.
        scope = {**scope, "yaah.lan_listener": True}
        if scope["type"] != "http":
            await self.inner(scope, receive, send)
            return
        path = scope.get("path", "")
        if path == "/healthz" or path == "/api" or path.startswith("/api/"):
            await self.inner(scope, receive, send)
            return
        await self._static(scope, send)

    async def _static(self, scope, send) -> None:
        method = scope.get("method", "GET").upper()
        root = resolve_dist_dir()
        if root is None:
            await send({"type": "http.response.start", "status": 503,
                        "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
            await send({"type": "http.response.body",
                        "body": b"LAN hosting is on but no frontend build (dist/) is available"})
            return
        rel = scope.get("path", "/").lstrip("/") or "index.html"
        candidate = (root / rel).resolve()
        try:
            candidate.relative_to(root.resolve())
        except ValueError:
            await send({"type": "http.response.start", "status": 403,
                        "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
            await send({"type": "http.response.body", "body": b"forbidden"})
            return
        if not candidate.is_file():
            candidate = root / "index.html"
        if not candidate.is_file():
            await send({"type": "http.response.start", "status": 404,
                        "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
            await send({"type": "http.response.body", "body": b"not found"})
            return
        try:
            body = candidate.read_bytes()
        except OSError:
            await send({"type": "http.response.start", "status": 500,
                        "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
            await send({"type": "http.response.body", "body": b"unreadable"})
            return
        suffix = candidate.suffix.lower()
        ctype = _STATIC_TYPES.get(suffix) or mimetypes.guess_type(candidate.name)[0] \
            or "application/octet-stream"
        headers = [
            (b"content-type", ctype.encode("ascii")),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"cache-control", b"no-cache" if suffix == ".html" else b"max-age=3600"),
        ]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body",
                    "body": b"" if method == "HEAD" else body})


# ---- listener manager ----------------------------------------------------
# A SECOND uvicorn server in a daemon thread, sharing the process (and so
# the DB, the run state, the agent loop) with the loopback server. Signals:
# the secondary server must never install handlers (capture_signals=False)
# -- the primary owns SIGINT/CTRL_C, and a non-main thread cannot anyway.

class _LanServer:
    def __init__(self) -> None:
        self._server = None
        self._thread: threading.Thread | None = None
        self._port: int | None = None
        self._start_error = ""
        self._lock = threading.Lock()

    def status(self) -> dict:
        with self._lock:
            return self._status_locked()

    def start(self, port: int) -> dict:
        """Start the listener and WAIT for the bind outcome (round-2
        review, M9/4796198626-adjacent): a bind failure (port taken,
        permission denied) is reported to the caller so Settings can show
        a real error and the same port can be retried, instead of the old
        fire-and-forget that reported ok and silently stayed down.

        A failed attempt must never disturb an already-running listener:
        the live server/thread are snapshotted and restored when the new
        bind fails, so the running LAN port survives a bad re-bind (the
        live sandbox smoke caught exactly this)."""
        with self._lock:
            if self._server is not None:
                if self._port == port:
                    return {**self._status_locked(), "ok": True,
                            "already": True, "started": self._wait_started(5.0)}
            # Snapshot: if the new bind fails, the live listener stays.
            keep_server = self._server
            keep_thread = self._thread
            keep_port = self._port
            if keep_server is not None:
                self._server = None
                self._thread = None
                self._port = None
            import uvicorn

            from backend.main import app as inner_app

            config = uvicorn.Config(
                LanDispatchApp(inner_app),
                host="0.0.0.0",
                port=port,
                log_level="warning",
                lifespan="off",
                loop="asyncio",
            )
            server = uvicorn.Server(config)
            # Signals need no override: capture_signals is already a no-op
            # when the server runs in a non-main thread, so this daemon
            # thread never touches the primary's signal handlers.
            thread = threading.Thread(
                target=self._serve, args=(server,), daemon=True,
                name=f"yaah-lan-{port}",
            )
            self._server = server
            self._thread = thread
            self._port = port
            self._start_error = ""
            thread.start()
            started = self._wait_started(10.0)
            if not started:
                # Bind failure (or a crash before serve): tear THIS attempt
                # down, restore the snapshot, and report. The stored config
                # is untouched, so a retry with a different port (or the
                # same one after the conflict clears) just works.
                error = self._start_error or (
                    f"the listener did not bind port {port} within 10s "
                    "(in use, or blocked)"
                )
                self._stop_attempt(server, thread)
                # (still holding self._lock from the top of start - it is
                # a plain Lock, NOT reentrant, so no nested acquisition)
                self._server = keep_server
                self._thread = keep_thread
                self._port = keep_port
                return {"ok": False, "error": error, "running": bool(keep_server),
                        "port": keep_port}
            # The new bind WON - the snapshot listener on the old port has
            # lost its manager slot. Round-3 review (4796833129): the old
            # return handed back here without stopping it, leaving a live,
            # unmanaged uvicorn server that no later disable or shutdown
            # could reach. Retire it AFTER the new listener is up, while
            # still holding the lock, so the saved listener is kept intact
            # on the failure path above but never leaks on success.
            if keep_server is not None:
                self._stop_attempt(keep_server, keep_thread)
            return {"ok": True, "started": True, **self._status_locked()}

    def _stop_attempt(self, server, thread) -> None:
        """Tear down one failed start attempt without touching other
        manager state (the caller holds the lock)."""
        server.should_exit = True
        if thread is not threading.current_thread():
            thread.join(timeout=2)
            if thread.is_alive():
                server.force_exit = True
                thread.join(timeout=1)

    def _wait_started(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._start_error:
                return False
            server = self._server
            if server is not None and getattr(server, "started", False):
                return True
            # A bind failure on Windows surfaces as a LOGGED error plus a
            # clean uvicorn exit, not a raised exception: the thread dies
            # without ever setting started. Detect that immediately
            # instead of polling the full window (twice, on retry).
            if self._thread is not None and not self._thread.is_alive():
                if not self._start_error:
                    self._start_error = (
                        f"the listener could not bind port {self._port} "
                        "(already in use, or blocked)"
                    )
                return False
            time.sleep(0.05)
        return bool(
            self._server is not None and getattr(self._server, "started", False)
        )

    def _serve(self, server) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        def _capture(exc_type, exc, tb) -> None:
            self._start_error = f"{exc_type.__name__}: {exc}"

        try:
            # Drive serve() on OUR loop, not server.run(): uvicorn 0.32's
            # run() wraps serve() in asyncio.run(), which creates and
            # CLOSES its own loop - model calls would then pool onto a
            # loop we never see, and the retire below would target the
            # wrong one (PR #1187 review). loop_factory pins the factory
            # to this exact loop on every installed uvicorn (0.32's
            # serve() raises TypeError on the kwarg and we fall back to
            # the plain call, whose asyncio.run() lands on this loop
            # because it is already set current on this thread), so the
            # serving loop is the one created here - on every version.
            # lifespan="off" (set in start()) keeps uvicorn from closing
            # the loop from under us.
            try:
                loop.run_until_complete(server.serve(loop_factory=lambda: loop))
            except TypeError:
                loop.run_until_complete(server.serve())
        except SystemExit as e:
            # uvicorn exits non-zero on a failed bind (address in use...)
            if int(e.code or 0) != 0:
                _capture(SystemExit, f"uvicorn exited with code {e.code} "
                         "(port in use or unavailable)", None)
        except OSError as e:
            _capture(type(e), e, None)
        except Exception as e:  # noqa: BLE001 - a listener failure is logged, never fatal
            log.error("lan listener on port %s failed: %s", self._port, e)
            if not getattr(server, "started", False):
                _capture(type(e), e, None)
        finally:
            # #1187 review: this thread loop is finite - retire its shared
            # model client (close + drop, ON this loop, while it can still
            # run the close) before the loop goes away, so a
            # disable/re-enable of LAN hosting neither leaks the dead
            # loop's keep-alive sockets nor leaves a stale entry behind.
            from backend.agent import model_client as _mc

            _mc.retire_loop_client(loop)

    def stop(self) -> dict:
        with self._lock:
            return self._stop_locked()

    def _stop_locked(self) -> dict:
        """Graceful stop that does not lie (round-2 review, 4796198643):
        set should_exit, join the thread, and if it is still alive after
        the graceful window, force_exit so teardown cannot outlive the
        app lifespan. The result reports whether the drain completed."""
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        self._port = None
        if server is None:
            return {"ok": True, "already": True}
        server.should_exit = True
        drained = True
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
            if thread.is_alive():
                drained = False
                server.force_exit = True
                thread.join(timeout=2)
        return {"ok": True, "drained": drained}

    def _status_locked(self) -> dict:
        server = self._server
        return {
            "running": bool(server is not None and getattr(server, "started", False)),
            "port": self._port,
        }


_server = _LanServer()


def suppressed() -> bool:
    """True when YAAH_NO_HOSTING=1 is set (the headless server's
    --no-hosting). The listener must not start and must count as OFF for
    every middleware decision, even when the stored block says enabled."""
    return os.environ.get("YAAH_NO_HOSTING") == "1"


def server_status() -> dict:
    status = _server.status()
    if suppressed():
        status["suppressed"] = True
        status["running"] = False
    return status


def apply_config(blk: dict | None = None) -> dict:
    """The hot-apply primitive, shared by boot, the Settings save path and
    the explicit apply route: converge the running listener onto the
    STORED block, read at execution time (not at call time) so two
    overlapping saves cannot leave the listener up after a later disable
    (#988 review M10). YAAH_NO_HOSTING=1 always means off (M4)."""
    if suppressed():
        return {**_server.stop(), "suppressed": True}
    with _store_lock:
        blk = lan_config()
        enabled = bool(blk.get("enabled", False))
        port = blk["port"]
        if not enabled:
            return _server.stop()
        return _server.start(port)


def stop_server() -> dict:
    return _server.stop()


# ---- firewall (best-effort, Windows + admin only) ------------------------

def ensure_firewall_rule(port: int) -> dict:
    """Add the inbound rule for the LAN port so Windows never pops the
    Security Alert dialog mid-session (the #988 decision: we add our own
    rule, same pattern as SERVER-SETUP.md). Best-effort by design: no
    admin rights or a non-Windows host just logs, and the OS prompt
    remains the fallback."""
    if os.name != "nt":
        return {"added": False, "reason": "not windows"}
    import subprocess

    name = f"YAAH LAN thin client {port}"
    try:
        probe = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule", f"name={name}"],
            capture_output=True, text=True, timeout=10,
        )
        if probe.returncode == 0 and "No rules match" not in probe.stdout:
            return {"added": False, "exists": True}
        result = subprocess.run(
            ["netsh", "advfirewall", "firewall", "add", "rule",
             f"name={name}", "dir=in", "action=allow",
             "protocol=TCP", f"localport={port}"],
            capture_output=True, text=True, timeout=15,
        )
        if result.returncode == 0:
            return {"added": True}
        # The common failure: not elevated. The OS prompt stays the fallback.
        log.info("lan firewall rule not added (rc=%s): %s",
                 result.returncode, (result.stderr or "").strip()[:200])
        return {"added": False, "reason": "netsh refused (admin rights?)"}
    except (OSError, subprocess.TimeoutExpired) as e:
        log.info("lan firewall rule skipped: %s", e)
        return {"added": False, "reason": str(e)}


# ---- public config view --------------------------------------------------

def apply_settings_block(incoming: dict) -> dict:
    """Merge an incoming settings block over the stored one and persist
    it (round-2 store split: sessions no longer live in config.json, so
    a settings save physically cannot resurrect a revoked session or
    drop a fresh pairing - different file, different writers). Returns
    the merged block that was stored."""
    cfg = load_config()
    merged = {
        **(cfg.get("lan_hosting") or {}),
        **incoming,
    }
    save_config({"lan_hosting": merged})
    return merged


def public_block(cfg: dict | None = None) -> dict:
    """The /api/config view of the block. Sessions travel only through
    /api/lan/sessions (token rows never enter any config GET)."""
    cfg = cfg if cfg is not None else load_config()
    blk = lan_config(cfg)
    status = server_status()
    # Best-effort clickable URL for the Settings card: the discovery
    # helper already knows this host's primary LAN address.
    url = ""
    try:
        from backend.agent import discovery

        ip = discovery._local_ip()
        if ip:
            url = f"http://{ip}:{blk['port']}"
    except Exception:  # noqa: BLE001 - cosmetic field, never fatal
        url = ""
    return {
        "enabled": blk["enabled"],
        "port": blk["port"],
        "paired_devices": active_session_count(),
        "server_running": status.get("running", False),
        "server_port": status.get("port"),
        "url": url,
        # Boolean only, never the secret itself: the card shows whether a
        # dedicated pairing passphrase exists.
        "has_dedicated_passphrase": bool((blk.get("pair_passphrase") or "").strip()),
    }
