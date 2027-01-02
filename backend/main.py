"""AI Coding Agent — FastAPI backend entry point.

Runs as an embedded subprocess inside the Tauri desktop app (or standalone
during development). All model API calls, tool execution, and persistence
flow through this server.
"""
from contextlib import asynccontextmanager

import asyncio
import httpx
import json
import logging
import os
import re
import threading

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware

from backend._version import __version__
from backend.db.database import get_db

log = logging.getLogger("yaah.main")

@asynccontextmanager
async def lifespan(app: FastAPI):
    # #1223 review (residual, CI red): the teardown gate is
    # LIFESPAN-SCOPED. A TestClient-using test runs the full lifespan
    # per test in a shared xdist worker; the gate flag its teardown
    # left behind made start_server_run refuse every driver of the
    # NEXT test (the interactive streams came back empty). A fresh
    # lifespan OPENS the gate and stamps its own generation identity
    # (_live_generation), so a stale flag from a previous generation
    # can never refuse this one. Production boots one lifespan and
    # shuts it down once: the observable behaviour there is identical.
    global _teardown_started, _live_generation
    _teardown_started = False
    _live_generation = object()
    db = await get_db()
    await db.close()
    # #132 one-time repair: qualify conversations/agents rows still carrying
    # bare model ids (no routing provider — turns silently followed the
    # sidebar default's provider after a default change). Best-effort: if
    # providers are unreachable, the next boot retries. Runs BEFORE the
    # scheduler so a firing agent never resolves a half-scoped model.
    from backend.db.database import repair_bare_model_scopes

    _repair = await repair_bare_model_scopes()
    if _repair.get("repaired") or _repair.get("error"):
        log.info("model-scope repair: %s", _repair)
    # #364 one-time residue pass: removes the dead isolation design's
    # chat worktrees and merged run/wip branches, once per database (the
    # marker row is recorded in the DB, so it can never run twice).
    # Runs BEFORE the scheduler so a firing agent never races a tree
    # removal.
    from backend.agent.legacy_residue import run_legacy_residue_cleanup

    _residue = await run_legacy_residue_cleanup()
    if not _residue.get("skipped"):
        log.info("legacy residue cleanup: %s", _residue)
    # #1362: the write journal's only lifecycle - a retention sweep that
    # removes entries older than the window (14 days, settled ruling).
    # Hashes only, so the store stays tiny; a fresh entry is never swept.
    from backend.agent import journal as journal_mod

    _swept = await journal_mod.sweep_retention()
    if _swept:
        log.info("write journal retention sweep: %s entries removed", _swept)
    # Skills are scanned once at startup; the UI can force a rescan via
    # POST /api/skills/refresh. The directory is created on first run so
    # there is an obvious place to drop skills.
    from backend.agent import skills as skills_registry

    skills_registry.ensure_dir()
    skills_registry.ensure_scanned()
    # LAN hosting (on by default): advertise this backend over mDNS so
    # other YAAH instances can discover it. A host that can't advertise
    # is still reachable by direct IP; failures are logged, never fatal.
    # YAAH_NO_HOSTING (the headless server's --no-hosting) skips the
    # beacon for that run without touching the stored setting.
    from backend.agent import discovery
    from backend.agent.config import load_config

    if os.environ.get("YAAH_NO_HOSTING") != "1" and (
        load_config().get("remote") or {}
    ).get("hosting_enabled", True):
        discovery.start_advertising(_effective_api_port())
    # The PRIMARY loop, captured BEFORE the LAN listener starts (round-2
    # review S14, id 4796198626): a paired device reconnecting during boot
    # could otherwise reach a turn route while _primary_loop is still
    # None, and the bridge would silently leave that run on the LAN loop.
    global _primary_loop
    _primary_loop = asyncio.get_running_loop()
    # LAN thin-client hosting (#988): converge the second listener onto the
    # stored block. Default OFF -- nothing listens on the LAN unless the
    # user enabled it. YAAH_NO_HOSTING (the headless server's --no-hosting)
    # skips the listener for that run, same as it skips the beacon.
    from backend.agent import lan_host as lan_host_mod

    _lan_blk = lan_host_mod.lan_config()
    if _lan_blk.get("enabled"):
        try:
            await asyncio.to_thread(lan_host_mod.apply_config)
        except Exception as e:  # noqa: BLE001 - hosting must never block boot
            log.warning("lan listener failed to start on boot: %s", e)
    try:
        # Scheduled agents (issue #41): overdue next_fire slots roll forward
        # (missed fires skip silently — no catch-up), then the due-run tick
        # starts if any agent exists. Fires only while a backend process is
        # alive: desktop open, or the headless yaah-server service.
        from backend.agent import scheduler

        # boot=True: this is the process-lifespan pass - the only place
        # crash-leftover 'running' queue rows may be recovered (#1382
        # review round 2; the agent-CRUD callers pass boot=False).
        await scheduler.ensure_scheduled(boot=True)
        # Wake bridge (issue #688): config-gated tail of an external event
        # journal (e.g. an impeccable live session) that starts/queues turns
        # of one conversation. Off by default; start_wake_watcher re-checks
        # enabled + completeness itself, so this is only a logging gate.
        from backend.agent import wake as wake_mod

        if wake_mod.start_wake_watcher():
            log.info("wake bridge active")
        # Detached-process completion notifications (#1105): watch the
        # spawn_detached registry and push a task-notification into the
        # owning conversation when a process exits. Always on: every spawn
        # in this process owes its conversation a completion notice.
        from backend.agent import detached as detached_mod

        if detached_mod.start_process_watcher():
            log.info("detached-process watcher active")
        yield
    finally:
        # S6 (round-2 review, id 4796198631): the whole lifespan body sits
        # in try/finally - if scheduler or wake startup raises AFTER the
        # listener started, the listener is still stopped (it must never
        # outlive the app), and normal shutdown flows through the same
        # finally.
        await lifespan_teardown()
        # #1223 review (residual, CI red): the lifespan is OVER - its
        # generation is no longer live. Clear the gate so a teardown
        # flag stamped during this lifespan cannot refuse a LATER
        # lifespan's drivers (the TestClient-in-a-shared-worker leak:
        # every interactive test after a TestClient test streamed
        # empty). Production exits the process here, so the clear is a
        # no-op in practice. (The global was declared at the top of
        # this function - one declaration per name per scope.)
        _teardown_started = False
        _live_generation = None


async def lifespan_teardown() -> None:
    # #1222 review (Minor): server-run drivers FIRST. After a client
    # disconnects no response holds the server, so a graceful stop could
    # tear down host MCP, the scheduler, the wake watcher, discovery and
    # the LAN listener while a detached run was still executing - the
    # run would call services that had already stopped. Cancel and await
    # every registered driver before the first service stop (the driver's
    # nested finally releases the claim; the run's teardown is its own).
    # The drivers live on the primary loop - settle them FROM there.
    from backend.agent import loop as loop_cleanup

    # #1222 review (button-up, Major): after the bounded window, a
    # driver still unwinding must NOT reach the stopped services.
    # The teardown gate flips: run paths that check it before
    # touching a service (host MCP, scheduler, wake, discovery)
    # skip the call and end the turn with a shutdown error instead.
    # The window itself stays bounded - shutdown must not hang on a
    # wedged run - but "still running at the deadline" now means
    # "service use refused", not "service use against a corpse".
    #
    # #1223 review (Major): the gate flips BEFORE the snapshot, and
    # unconditionally. The old shape took the snapshot first and set
    # the flag only when entries existed: a LAN request starting a
    # driver in the window escaped both cancel and wait, and an empty
    # snapshot left the flag false for the whole teardown.
    #
    # #1223 review round 3 (Major): the flip happens UNDER the run
    # registry's lock (begin_settlement) and the snapshot is taken by
    # the very next call - one atomic step against the admission path.
    # A LAN request admitted before the flip publishes its driver
    # before the snapshot can complete; a request admitted after sees
    # the closed gate and refuses. The old shape left a window: gate
    # passed here, claim snapshot missed the still-None driver there,
    # driver started after settlement moved on.
    global _teardown_started, _teardown_generation
    # Stamp the generation this teardown belongs to (#1223 residual,
    # CI red): the LIVE identity when inside a lifespan - the gate
    # refuses while it stays current - or a fresh identity when called
    # outside any lifespan (a bare test call), which no live generation
    # matches, so the gate stays open for everyone else instead of
    # leaking a permanent refusal.
    _teardown_generation = _live_generation or object()
    from backend.agent.remote_runner import remote_runs as remote_runs_settle

    # #1223 review round 3 (bot follow-up, Major): the settlement also
    # stores the gate provider under the registry lock, so a publish
    # that lands AFTER this flip (admit ran before it, the driver task
    # did not exist at the snapshot) re-reads the gate and refuses
    # instead of stranding a driver outside settlement. The provider is
    # read at PUBLISH time (not here): inside a lifespan the generation
    # matches and it reads True; a bare test call stamps a fresh
    # identity, so it reads False and the publish stays free (the
    # CI-red discipline - no leaked refusal).
    remote_runs_settle.begin_settlement(gate_closed=teardown_started)
    _teardown_started = True
    entries = [e for e in loop_cleanup._server_runs.values()
               if e.get("task") is not None and not e["task"].done()]
    # #1223 review (Major): detached remote drivers join the settlement.
    # The remote endpoint discards its driver handle, so the interactive
    # registry cannot see them: a remote client that disconnected before
    # the turn reached its durable commit had its teardown race the
    # service stops. The claim registry holds every live remote run;
    # its per-run state now carries the driver task and owning loop.
    remote_entries = await remote_runs_settle.snapshot_for_settlement()
    if entries or remote_entries:
        def _cancel_all() -> None:
            for entry in entries:
                entry["task"].cancel()

        # Cooperative Stop FIRST for the remote drivers: the turn checks
        # its cancel event at step boundaries and settles through its
        # durable commit instead of being killed mid-flight by a raw
        # cancel. Cancellation stays the bounded-window backstop.
        def _signal_remote_stop() -> None:
            for (owner_id, conv_id), state in remote_entries:
                state.cancel_event.set()

        # #1223 review (residual): the cooperative stop gets a bounded
        # window of its OWN before ANY raw cancel is scheduled. The old
        # shape scheduled the cancels immediately after the stop signal:
        # a driver could be cancelled before it ever reached its durable
        # commit (queue_remote_commit), and each per-loop callback
        # cancelled ALL remote tasks - a driver on another loop was
        # killed by a callback running on this loop.
        _SETTLE_STOP_WINDOW = 0.5
        _SETTLE_TOTAL_WINDOW = 5.0

        def _settle_remote_tasks() -> list:
            """Remote tasks not done yet, re-read at cancel time."""
            return [st.task for (_k, st) in remote_entries
                    if st.task is not None and not st.task.done()]

        try:
            if _primary_loop is not None and not _primary_loop.is_closed():
                if _primary_loop.is_running():
                    _primary_loop.call_soon_threadsafe(_signal_remote_stop)
                    # Bounded stop window: give the remote drivers time
                    # to observe the stop at a step boundary and settle
                    # through their durable commit. Shutdown must not
                    # hang on a wedged run - the raw cancel below is the
                    # backstop for a driver that ignores the stop.
                    stop_deadline = (asyncio.get_running_loop().time()
                                     + _SETTLE_STOP_WINDOW)
                    while asyncio.get_running_loop().time() < stop_deadline:
                        if not _settle_remote_tasks():
                            break
                        await asyncio.sleep(0.05)

                    # Interactive drivers: cancelled on the primary loop
                    # (they live there).
                    _primary_loop.call_soon_threadsafe(_cancel_all)

                    # Remote backstop: ONLY this loop's tasks, cancelled
                    # ON their owning loop (the claim registry records
                    # it) - a callback running on loop X must never
                    # cancel a driver owned by loop Y.
                    def _cancel_mine(loop_ref) -> None:
                        for t in _settle_remote_tasks():
                            if getattr(t, "get_loop", lambda: None)() is loop_ref:
                                t.cancel()

                    this_loop = asyncio.get_running_loop()
                    _cancel_mine(this_loop)  # tasks on THIS loop, now
                    for (_k, st) in remote_entries:
                        if st.loop is not None and st.loop is not this_loop:
                            try:
                                st.loop.call_soon_threadsafe(
                                    _cancel_mine, st.loop)
                            except RuntimeError:
                                # The owning loop is closing: cancel the
                                # task directly - it cannot run its own
                                # callbacks anymore.
                                if (st.task is not None
                                        and not st.task.done()):
                                    st.task.cancel()
                    pending = [e["task"] for e in entries] + _settle_remote_tasks()
                    deadline = (asyncio.get_running_loop().time()
                                + _SETTLE_TOTAL_WINDOW)
                    while pending and asyncio.get_running_loop().time() < deadline:
                        if all(t.done() for t in pending):
                            break
                        await asyncio.sleep(0.05)
                    stragglers = [t for t in pending if not t.done()]
                    if stragglers:
                        log.warning(
                            "shutdown: %d server-run driver(s) still unwinding "
                            "after the 5s window; their service calls will be "
                            "refused by the teardown gate", len(stragglers))
                else:
                    _signal_remote_stop()
                    _cancel_all()
                    for (_k, st) in remote_entries:
                        if st.task is not None and not st.task.done():
                            st.task.cancel()
            else:
                _signal_remote_stop()
                _cancel_all()
                for (_k, st) in remote_entries:
                    if st.task is not None and not st.task.done():
                        st.task.cancel()
        except Exception as e:  # noqa: BLE001 - shutdown must never die here
            log.warning("server-run driver settle on shutdown failed: %s", e)
    # LAN listener (#988) FIRST among services: stop accepting and drain
    # in-flight LAN requests before the shared services below tear down
    # (M7 review).
    from backend.agent import lan_host as lan_host_cleanup

    try:
        await asyncio.to_thread(lan_host_cleanup.stop_server)
    except Exception as e:  # noqa: BLE001 - shutdown must never die here
        log.warning("lan listener stop on shutdown failed: %s", e)
    from backend.agent import scheduler as scheduler_teardown
    from backend.agent import discovery as discovery_teardown
    from backend.agent import wake as wake_teardown
    from backend.agent import detached as detached_teardown

    detached_teardown.stop_process_watcher()
    wake_teardown.stop_wake_watcher()
    scheduler_teardown.stop_scheduler()
    discovery_teardown.stop_advertising()
    # #959 host-side windows-mcp: the server is a child process of the
    # backend. On graceful exit, stop it so it does not outlive the
    # backend and leave an orphaned desktop-control process behind (its
    # lifetime must match the backend's).
    from backend.agent import host_mcp as host_mcp_mod

    try:
        host_mcp_mod.stop_sync()
    except Exception as e:  # noqa: BLE001 — shutdown must never die here
        log.warning("host mcp stop on shutdown failed: %s", e)


# #1222 review (button-up, Major): the teardown gate. Flipped by
# lifespan_teardown BEFORE the first service stop; run paths check it
# before touching a shared service (host MCP, scheduler, wake,
# discovery) so a driver still unwinding past the bounded settle window
# ends its turn with a shutdown error instead of calling a stopped
# service. Read-only elsewhere; set-once per lifespan.
# #1223 review (residual, CI red): the gate is LIFESPAN-SCOPED. The
# flag is stamped with the generation it belongs to
# (_teardown_generation); the live generation is whatever the current
# lifespan stamped at startup (_live_generation). teardown_started()
# refuses only while the two are the same object - a flag left behind
# by a previous lifespan's teardown (a TestClient-using test in a
# shared xdist worker) can never refuse a later test's driver.
_teardown_started = False
_teardown_generation: object | None = None
_live_generation: object | None = None

# #1203: the budget for the cross-loop ADMISSION VERDICT wait (LAN
# thread -> primary loop). The wait is for the verdict only (busy /
# started), never for the run: in practice the handoff runs in
# milliseconds. The timeout means the primary loop did not process the
# handoff at all (wedged or closing) - an honest refusal; the run may
# still start later and the client's retry meets the busy 409. A
# module constant so a regression test can shrink it.
_RUN_START_VERDICT_TIMEOUT = 10.0
# #1229 review: the claim verdict is the run's FIRST awaits (the claim
# transaction) - milliseconds in practice. A timeout here means the
# claim path is wedged, not that the run failed: the honest answer is
# run_started (the retry meets the busy 409), never a false refusal.
_RUN_CLAIM_VERDICT_TIMEOUT = 10.0


def teardown_started() -> bool:
    """Has the CURRENT lifespan begun stopping services?

    (#1222 button-up; #1223 residual, CI red: lifespan-scoped.) True
    only while the flag is set AND the generation that set it is still
    the live one. The lifespan's finally clears both, so a teardown
    flag left behind by a finished lifespan (the TestClient-in-a-
    shared-worker leak that made every later test's driver get
    refused) can never survive into the next generation.
    """
    if not _teardown_started:
        return False
    # A bare lifespan_teardown() call outside any lifespan (a test)
    # stamps a fresh identity no live generation matches: the gate
    # stays open for everyone else instead of leaking a refusal.
    if _live_generation is None:
        return _teardown_generation is None
    return _teardown_generation is _live_generation


def mark_teardown_started() -> None:
    """Flip the teardown gate (#1223 review round 3, Major).

    lifespan_teardown calls this THROUGH the run registry's
    begin_settlement() - the flip happens under the registry's lock,
    so the admission path (RemoteRunRegistry.admit) can never pass
    the gate and then have the settlement snapshot miss its claim.
    The generation stamping is the lifespan's own; this only sets the
    flag the gate reads.
    """
    global _teardown_started
    _teardown_started = True


# The sidecar always serves on this port (backend_entry.py, lib.rs spawn).
API_PORT = 8765

# The primary (desktop) event loop, captured in lifespan. The M8 stream
# bridge reads it to keep phone-started agent runs on the primary loop.
_primary_loop: asyncio.AbstractEventLoop | None = None

app = FastAPI(title="AI Coding Agent", version=__version__, lifespan=lifespan)

# The exact origins the API treats as its own UI (#776). A *set*, not a
# pattern: a different port is a different origin, so an unrelated local
# server on 127.0.0.1:8000 is not the UI and must not reach the install
# route. Two consumers, one value: CORSMiddleware (may the caller READ a
# reply) and the Interceptor install route's CSRF origin check (may this
# request ACT at all).
#
#   http://localhost:1420      Vite dev (vite.config.ts pins strictPort 1420,
#   http://127.0.0.1:1420      so the port cannot drift); the 127.0.0.1 form
#                              is a distinct origin a dev may type.
#   http://tauri.localhost     Tauri webview, Windows/Linux.
#   https://tauri.localhost    Same webview when built with the https scheme.
#   tauri://localhost          Tauri webview, macOS.
#
# A request with NO Origin is not in this set but is still accepted by the
# install check: non-browser callers (curl, the remote client's httpx, the
# test client) send none, and "did a browser page ask" is the question that
# matters. Browsers always send Origin on a cross-origin POST.
_UI_ORIGINS = frozenset(
    {
        "http://localhost:1420",
        "http://127.0.0.1:1420",
        "http://tauri.localhost",
        "https://tauri.localhost",
        "tauri://localhost",
    }
)

app.add_middleware(
    CORSMiddleware,
    # The Tauri webview origin differs per platform: tauri://localhost on
    # macOS, http(s)://tauri.localhost on Windows/Linux. Exact origins, so
    # no other page can read an API reply. (This adds no reach to a foreign
    # page: CORS is not what stops a side effect -- the install route's
    # origin check below is.)
    allow_origins=sorted(_UI_ORIGINS),
    allow_methods=["*"],
    allow_headers=["*"],
)


def _effective_api_port() -> int:
    """The port THIS process serves: the headless server records its bind
    in YAAH_API_PORT before starting uvicorn (service context and
    `serve --port`); the desktop app and dev runs bind API_PORT. The
    mDNS beacon advertises the port LAN clients must dial, so it must
    follow the process's real bind, not a constant."""
    try:
        return int(os.environ.get("YAAH_API_PORT") or API_PORT)
    except ValueError:
        return API_PORT


def _is_loopback_client(client_host: str) -> bool:
    """True for the local UI's connections. Non-IP clients (the ASGI test
    transport's 'testclient') count as local tooling, not remote."""
    import ipaddress

    if not client_host:
        return True
    try:
        return ipaddress.ip_address(client_host).is_loopback
    except ValueError:
        return True


@app.middleware("http")
async def remote_auth_guard(request, call_next):
    """Network gate: localhost stays trust-based (the local UI never sends
    secrets or headers), but every request from beyond loopback — and every
    loopback request carrying the X-Yaah-Remote marker (the client proxy) —
    must present the host's passphrase. A host with no passphrase set
    refuses all remote access, so binding 0.0.0.0 with hosting on exposes
    nothing unauthenticated."""

    from fastapi.responses import JSONResponse

    from backend.agent.config import load_config

    client_host = (request.client.host if request.client else "") or ""
    is_local = _is_loopback_client(client_host)
    # S8 (round-2 review, id 4796198654): on the LAN listener, loopback
    # trust NEVER applies - not even while hosting is off. The port can
    # still accept connections in the disable window, and a same-PC
    # browser on it would otherwise get desktop-local treatment and skip
    # pairing. With hosting off, the token/pairing machinery is dead
    # (the branch below is gated on the surface being active), so every
    # protected request on that port needs the passphrase - effectively
    # refusing browsers while the zombie listener drains. Unmarked
    # desktop traffic on the PRIMARY listener keeps its existing path.
    if request.scope.get("yaah.lan_listener"):
        from backend.agent import lan_host as _lan

        lan_surface_active = bool(
            _lan.lan_config().get("enabled") and not _lan.suppressed()
        )
        is_local = False
    marked = bool(request.headers.get("x-yaah-remote"))
    # LAN thin client (#988): a request from beyond loopback carrying a
    # valid lan session token is a PAIRED BROWSER -- local-equivalent for
    # this instance. The lan trust class exists ONLY on the marked LAN
    # listener (M3/M6: /api/lan/pair and tokens are unreachable from the
    # primary listener and from peer routes), and a marker-carrying
    # request is a remote PEER by declaration, never a lan browser.
    lan_session = None
    if (
        not is_local
        and not marked
        and request.scope.get("yaah.lan_listener")
        and lan_surface_active
    ):
        from backend.agent import lan_host

        lan_session = lan_host.authenticate_request(request)
        # M11: <img> tags cannot send custom headers, so IMAGE get requests
        # may carry the pairing token as a query parameter instead - same
        # session resolution, same exact-origin gate. Never accepted for
        # non-image paths: the URL would leak the token into logs.
        if lan_session is None and request.method == "GET" and (
            request.url.path.startswith("/api/images/")
            or (
                request.url.path.startswith("/api/remote/devices/")
                and "/images/" in request.url.path
            )
        ):
            lan_session = lan_host.authenticate_request(
                request, request.query_params.get("token") or ""
            )
    # The handshake and health probes stay open from anywhere: they carry no
    # secrets and are how a client learns the protocol/instance id before it
    # can know the passphrase. /api/lan/pair is open the same way - on the
    # LAN listener ONLY (M6): the passphrase travels in the BODY (a browser
    # cannot set custom headers before it holds a token), and the route
    # applies its own origin check.
    lan_listener = bool(request.scope.get("yaah.lan_listener"))
    path_open = request.url.path in ("/api/health", "/api/remote/info") or (
        lan_listener
        and lan_surface_active
        and request.url.path == "/api/lan/pair"
    )
    if lan_session is None and (marked or not is_local) and not path_open:
        # #1024: a token-less GET on an IMAGE path of the LAN listener is
        # the plain-<img> channel (no custom header possible, no ?token=
        # query). Refuse it with a machine-readable code instead of the
        # generic passphrase denial, so the client can tell "this image
        # URL carries no session" from a wrong-passphrase 401.
        if (
            lan_listener
            and lan_surface_active
            and request.method == "GET"
            and (
                request.url.path.startswith("/api/images/")
                or (
                    request.url.path.startswith("/api/remote/devices/")
                    and "/images/" in request.url.path
                )
            )
        ):
            return JSONResponse(
                {"detail": {"code": "lan_image_session_missing",
                            "message": "this image URL carries no LAN session "
                                       "token; image requests need the M11 "
                                       "?token= channel"}},
                status_code=401,
            )
        # YAAH_PASSPHRASE (set via systemd's EnvironmentFile=/etc/yaah/yaah.conf
        # on the Linux daemon) takes precedence over ~/.yaah/config.json.
        expected = (
            os.environ.get("YAAH_PASSPHRASE")
            or (load_config().get("remote") or {}).get("passphrase")
            or ""
        )
        got = request.headers.get("x-yaah-passphrase") or ""
        if not expected or got != expected:
            detail = (
                "remote access refused: no passphrase set on this host (set one under Settings)"
                if not expected
                else "remote access refused: wrong passphrase"
            )
            return JSONResponse({"detail": detail}, status_code=401)
    # Protocol v4 intentionally reserves host-owned transcript writes for the
    # lease-checked /api/remote/.../commit endpoint. Older generic local-chat
    # write routes cannot carry a revision + lease, so authenticated remote
    # peers must not use them to bypass host-enforced exclusion.
    parts = request.url.path.strip("/").split("/")
    remote_peer = marked or (not is_local and lan_session is None)
    # The lan management namespace is desktop-owned (#988 + M1/M6 review):
    # trusted desktop traffic ONLY. The lan_session-absent check alone
    # let a marker-carrying PEER with the shared passphrase through, and
    # let a phone-in-a-loopback-corner in; requiring unmarked loopback
    # closes both. A paired browser is a CONTROL surface, never an
    # administration surface.
    if (
        parts[:2] == ["api", "lan"]
        and request.url.path != "/api/lan/pair"
        and (marked or not is_local or lan_session is not None)
    ):
        return JSONResponse(
            {"detail": {"code": "lan_management_desktop_only",
                         "message": "paired devices are managed from the desktop app"}},
            status_code=409,
        )
    # Local conversation IDs, transcripts, and agent state are not an
    # owner-qualified remote conversation API. Never let a remote peer's
    # numeric ID reach local DB/run/cancel/queue/ask-user state; only the
    # dedicated /api/remote/... routes carry remote ownership and
    # lease/revision semantics. Keep this after the passphrase guard so it
    # does not widen remote access. Reads are blocked as well as writes to
    # prevent ID collisions from leaking local data.
    if remote_peer and parts[:2] == ["api", "conversations"]:
        # Preserve the established machine-readable denial for generic
        # transcript mutation attempts. Reads and operations without a
        # lease-aware owner route use the broader Phase 6 fail-closed code.
        if request.method in {"POST", "PATCH", "PUT", "DELETE"} and len(parts) >= 3:
            return JSONResponse(
                {"detail": {"code": "remote_write_requires_lease",
                             "message": "use the revision-aware remote conversation commit endpoint"}},
                status_code=409,
            )
        return JSONResponse(
            {"detail": {"code": "remote_turns_not_enabled",
                         "message": "owner-qualified remote conversation routes are required"}},
            status_code=409,
        )
    # The integer-ID agent routes own only this process's local run state.
    # Remote turns need a distinct owner-qualified endpoint and runner; until
    # that exists fail closed for every method/path beneath this namespace.
    if remote_peer and parts[:2] == ["api", "agent"]:
        return JSONResponse(
            {"detail": {"code": "remote_turns_not_enabled",
                         "message": "remote-owned turns are not enabled"}},
            status_code=409,
        )
    # Browser-control install state is host-owner-only (#776). This
    # namespace holds the most privileged action in the app -- a route that
    # downloads a third-party installer and runs it silently -- plus the
    # unlink of the host's own skill junctions. No remote surface consumes
    # it (a paired device drives the host through /api/remote/...), so it
    # fail-closes for every method/path, reads included, exactly like the
    # agent namespace above.
    if remote_peer and parts[:2] == ["api", "interceptor"]:
        return JSONResponse(
            {"detail": {"code": "remote_interceptor_not_enabled",
                         "message": "browser control is host-owner-only"}},
            status_code=409,
        )
    # #1014: the LAN listener refused the host's software-installing
    # routes (the interceptor namespace) for any caller on that listener.
    # Keyed on the lan_listener scope, NOT on remote_peer: a remote PEER
    # arrives on the PRIMARY listener (X-Yaah-Remote marker, no lan
    # scope).
    #
    # ADR-0033 owner decision (supersedes ADR-0032's tool ban, #1101):
    # a paired browser has tool parity with the desktop client it pairs
    # to, so /api/remote/exec and DELETE /api/files are NO LONGER
    # refused here. The interceptor namespace stays refused - it is
    # desktop-side browser control, not a workspace tool.
    if request.scope.get("yaah.lan_listener") and (
        parts[:2] == ["api", "interceptor"]
    ):
        return JSONResponse(
            {"detail": {"code": "lan_control_surface_only",
                         "message": "the LAN browser surface cannot reach "
                                    "the host's browser-control surface"}},
            status_code=409,
        )
    # Scheduled-agent administration (ADR-0032): a paired browser may
    # run and steer agents (list/read, "Run now", per-agent model
    # effort) but may not reconfigure them - no create/replace/delete
    # of agent definitions, no standing-instruction writes, no global
    # retry preference. Separate check so the denial names the boundary.
    if (
        request.scope.get("yaah.lan_listener")
        and request.method in ("POST", "PATCH", "PUT", "DELETE")
        and parts[:2] == ["api", "agents"]
        and (
            len(parts) == 2                                    # POST /api/agents
            or (len(parts) == 3 and parts[2] != "run")        # PATCH/DELETE /api/agents/{id}
            or parts[2:3] == ["retry"]                         # PUT /api/agents/retry
            # CodeRabbit review round: the agent id is parts[2], so the
            # instruction routes (/api/agents/{id}/instructions[/{iid}])
            # match on parts[3] - the old parts[2] test missed all three.
            or (len(parts) >= 4 and parts[3] == "instructions")
            # #1359 review (security): a paired browser may not create,
            # replace, or delete sentinels - a saved sentinel stores a
            # shell script the scheduler runs unattended. GET and run
            # stay open, as ADR-0032 allows.
            or (len(parts) >= 4 and parts[3] == "sentinels")
        )
    ):
        return JSONResponse(
            {"detail": {"code": "lan_agents_desktop_only",
                         "message": "scheduled agents are administered "
                                    "from the desktop app"}},
            status_code=409,
        )
    return await call_next(request)


@app.get("/api/health")
async def health():
    return {"status": "ok"}


# ---- Conversation / Message API ----

from pydantic import BaseModel, Field
from typing import Literal

from backend.db.database import (
    add_message,
    create_conversation,
    delete_workspace,
    get_conversation_meta,
    get_messages,
    get_message_rows,
    list_conversations,
    list_workspaces,
    move_conversation,
    set_workspace_label,
    touch_workspace,
    update_conversation,
    delete_conversation,
    search_all_workspaces,
    upsert_workspace,
    upsert_remote_conversation,
    list_remote_conversations,
    get_remote_messages,
    acquire_remote_edit_lease,
    renew_remote_edit_lease,
    release_remote_edit_lease,
    get_remote_conversation_snapshot,
    commit_remote_conversation,
    get_cache_purge_generation,
    purge_remote_device_cache,
    pending_remote_commits,
    queue_remote_commit,
    acknowledge_remote_commit,
    RemoteProtocolError,
    open_db,
    assert_no_active_remote_edit_lease,
    _revision_token,
    list_board_entries,
    post_board_entry,
    board_entry_count,
    board_entries_since,
)


class NewConversation(BaseModel):
    title: str = "New Task"
    workspace: str | None = None
    # Per-chat scope (#51/#76): the chat's pinned model, stored in complete
    # ("provider::model") or empty (deliberate Default) form — #132: a bare
    # id is qualified against the active provider at creation, never stored.
    # Blank strings are legal — they are the chat's deliberate Default,
    # distinct from "unspecified".
    model: str = ""
    effort: str = ""
    # #383: the chat's pinned sub-agent scope ('' = sub-agent: auto).
    subagent_model: str = ""


class ConversationUpdate(BaseModel):
    title: str | None = None
    workspace: str | None = None
    system_prompt_override: str | None = None
    # #51/#76: the header pickers write these; '' = Default (param not sent).
    model: str | None = None
    effort: str | None = None
    # #383: the chat's pinned sub-agent scope; '' = sub-agent: auto.
    subagent_model: str | None = None
    # #1366 review: the per-chat pressure-brief setting (0 = off -
    # the default - 1 = on). The DB accepted it; the contract did
    # not, so no owner-facing path could ever enable the trigger.
    handoff_brief_enabled: int | None = None


class ConversationMove(BaseModel):
    # Destination workspace path; null = the Default pseudo-workspace
    # (no root directory). The turn endpoint derives the working directory
    # from the conversation row, so THIS is what makes the move real —
    # the sidebar grouping alone would only relabel it (issue #8).
    workspace: str | None = None


class NewMessage(BaseModel):
    role: str
    content: str
    tool_calls: list | None = None
    tool_call_id: str | None = None


@app.post("/api/conversations")
async def api_create_conversation(body: NewConversation):
    cid = await create_conversation(
        body.title, body.workspace, model=body.model, effort=body.effort,
        subagent_model=body.subagent_model,
    )
    return {"id": cid}


# ---- Workspace registry ----


class NewWorkspace(BaseModel):
    path: str
    owner_id: str | None = None


class WorkspaceLabelUpdate(BaseModel):
    label: str | None = None


@app.get("/api/workspaces")
async def api_list_workspaces():
    """Aggregate local workspaces and each saved device's reachable or cached workspaces."""
    local_rows = [
        {**row, "owner_id": None, "device_status": "local"}
        for row in await list_workspaces()
        if remote_mod.parse_ns(row["path"]) is None
    ]
    profiles = _remote_device_profiles()
    if not profiles and remote_mod.get_remote() is not None:
        host = remote_mod.get_remote()
        try:
            rows = _proxy_result(await host.proxy("GET", "/api/workspaces/local"))
            remote_rows = [
                {**row, "path": remote_mod.ns_path(host.host_id, row.get("path")),
                 "owner_id": host.host_id, "device_status": "online"}
                for row in rows
            ]
            return local_rows + remote_rows
        except (httpx.HTTPError, HTTPException):
            return local_rows

    result = list(local_rows)
    for profile in profiles:
        host_id = profile["host_id"]
        host = remote_mod.get_remote(host_id)
        rows = profile.get("cached_workspaces") or []
        state = "offline"
        if host is not None:
            try:
                rows = _proxy_result(await host.proxy("GET", "/api/workspaces/local"))
                rows = [
                    {**row, "path": remote_mod.ns_path(host_id, row.get("path")),
                     "owner_id": host_id, "device_status": "online"}
                    for row in rows
                ]
                profile["cached_workspaces"] = rows
                profile.update({"name": host.name, "os": host.info.get("os")})
                state = "online"
            except (httpx.HTTPError, HTTPException):
                rows = [
                    {**row, "owner_id": host_id, "device_status": "error"}
                    for row in rows
                ]
                state = "error"
        else:
            rows = [
                {**row, "owner_id": host_id, "device_status": "cached"}
                for row in rows
            ]
        result.extend(rows)
        profile["status"] = state
    _save_remote_device_profiles(profiles)
    return result

@app.get("/api/workspaces/local")
async def api_list_local_workspaces():
    """This machine's registry only — the sidebar greys these out while a
    remote host is connected."""
    return [
        r for r in await list_workspaces()
        if remote_mod.parse_ns(r["path"]) is None
    ]


class ReorderWorkspaces(BaseModel):
    ordered_ids: list[int]


@app.post("/api/workspaces/reorder")
async def api_reorder_workspaces(body: ReorderWorkspaces):
    """Persist the sidebar's manual workspace order (#42).

    Local registry rows only: remote devices order their own sidebar.
    Unknown ids are ignored (the client sends its full visible list).
    """
    import backend.db.database as db_mod

    local_ids = {
        r["id"] for r in await list_workspaces()
        if remote_mod.parse_ns(r["path"]) is None
    }
    await db_mod.reorder_workspaces(
        [wid for wid in body.ordered_ids if wid in local_ids]
    )
    return {"ok": True}


@app.post("/api/workspaces")
async def api_add_workspace(body: NewWorkspace):
    """Register a folder on its explicit owner, or locally for local paths."""

    host = _workspace_host(body.path, body.owner_id)
    if host is None:
        # Typed paths need normalizing before anything resolves them: `~` does
        # not expand itself, and a bare name must anchor to the home directory
        # (the Default workspace), not the backend's root-owned install cwd.
        # NOT done for host-bound paths: expanduser/isabs would apply THIS
        # machine's OS rules to a path that must resolve on the HOST's — a
        # Linux-style path typed on a Windows client would be rewritten to
        # C:\\Users\\... before it ever left the machine.
        body.path = os.path.expanduser(body.path.strip())
        if body.path and not os.path.isabs(body.path):
            body.path = str(workspace_root("") / body.path)

    if host is not None:
        raw = remote_mod.parse_ns(body.path)
        remote_path = raw[1] if raw else body.path.strip()
        res = await host.proxy(
            "POST", "/api/workspaces", json_body={"path": remote_path}
        )
        row = _proxy_result(res)
        row["path"] = remote_mod.ns_path(host.host_id, row.get("path"))
        row["owner_id"] = host.host_id
        row["device_status"] = "online"
        return row
    ws = await upsert_workspace(body.path)
    ws["exists"] = True if ws["path"] is None else os.path.isdir(ws["path"])
    if ws["path"] is not None and not ws["exists"]:
        # Registering a folder that doesn't exist yet (the remote "add folder
        # on host" flow has no native picker, so paths are typed): create it
        # instead of leaving a permanent "missing" ghost entry.
        try:
            os.makedirs(ws["path"], exist_ok=True)
            ws["exists"] = True
        except OSError:
            pass
    return ws


@app.delete("/api/workspaces/{workspace_id}")
async def api_delete_workspace(workspace_id: int, owner_id: str | None = None):
    """Remove a workspace; its conversations relocate to Default (host-side
    registry and host-side relocation while connected)."""

    host = _workspace_host("", owner_id)
    if host is not None:
        res = await host.proxy("DELETE", f"/api/workspaces/{workspace_id}")
        return _proxy_result(res)

    try:
        result = await delete_workspace(workspace_id)
    except RemoteProtocolError as error:
        raise _remote_protocol_error(error)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except KeyError:
        raise HTTPException(status_code=404, detail="workspace not found")
    return {"ok": True, **result}


@app.patch("/api/workspaces/{workspace_id}")
async def api_update_workspace_label(workspace_id: int, body: WorkspaceLabelUpdate):
    """Set a workspace's custom display label (#1472).

    Local-only: no remote proxy path (matching the DELETE route's scope
    decision — renaming is a sidebar convenience, not a remote operation).
    An empty or null label resets to the path's basename.
    """
    label = body.label
    if label is not None and label.strip():
        if len(label.strip()) > 64:
            raise HTTPException(status_code=400, detail="label must be 64 characters or fewer")
    try:
        result = await set_workspace_label(workspace_id, label)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except KeyError:
        raise HTTPException(status_code=404, detail="workspace not found")
    return {"ok": True, **result}


@app.get("/api/conversations")
async def api_list_conversations():
    # Agent chats are a chat_type on the row itself (issue #41); the UI
    # pins them under their workspace from this field.
    return await list_conversations()
async def _conv_or_404(conversation_id: int):
    """Fetch a conversation or raise 404. Replaces the repeated get-or-404 dance.

    #1116: the read is the NARROW meta projection (identity + routing
    columns). Every route through this helper reads scalars only; a
    caller that genuinely needs a wide column (frozen_system_prompt,
    compaction_summary, persisted_skill_tail, system_prompt_override,
    compaction_watermark) reads get_conversation directly, not this.
    """
    from backend.db.database import get_conversation_meta

    conv = await get_conversation_meta(conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    return conv




@app.get("/api/conversations/{conversation_id}")
async def api_get_conversation(conversation_id: int):
    conv = await _conv_or_404(conversation_id)
    return conv


@app.get("/api/conversations/{conversation_id}/context")
async def api_conversation_context(conversation_id: int):
    """Exact context size of the session's latest model call (usage
    prompt_tokens persisted by the agent loop) plus the context window to
    display it against. Window resolution: Settings override for this model
    -> provider-reported value -> built-in table -> null (UI shows tokens
    without the %/bar)."""
    conv = await _conv_or_404(conversation_id)
    from backend.agent.context_window import get_context_window, split_model_route

    cfg = load_config()
    # The chip resolves against the model THIS chat actually uses (#51) —
    # the conversation's pinned model, falling back to the global default
    # (pre-upgrade rows). The window depends on the model, but the probe
    # rides the OWNING provider's endpoint (#578) — a pinned chat on a
    # non-active provider must query that provider's catalog, not the
    # active one's.
    model = conv.get("model") or cfg.get("model") or None
    bare, api_base, api_key = split_model_route(model or "", cfg) if model else ("", "", "")
    return {
        "context_tokens": conv.get("context_tokens"),
        "context_model": conv.get("context_model"),
        "model": bare or model,
        # #1342: the spend dial's readout - the run's spent-vs-ceiling
        # line (both null when no ceiling has ever run: unset means the
        # dial does not exist for this chat).
        "tokens_spent": conv.get("tokens_spent"),
        "token_ceiling": conv.get("token_ceiling"),
        "tokens_estimated": bool(conv.get("tokens_estimated")),
        "context_window": (
            await get_context_window(bare, cfg, api_base=api_base, api_key=api_key)
            if bare
            else None
        ),
        "cost_spent": conv.get("cost_spent"),
        "completion_tokens_total": conv.get("completion_tokens_total"),
    }


@app.get("/api/context-window")
async def api_context_window(model: str = ""):
    """Resolved context window for one model id (Settings pre-fills the
    override field with it). Resolution: per-model setting -> provider
    report -> llama.cpp router launch args -> built-in table -> null.
    "provider::model" probes the OWNING provider's endpoint (#578) —
    the Settings editor lists every provider's models, and probing the
    active provider's base for another provider's model reports the
    wrong catalog (or nothing)."""
    from backend.agent.context_window import get_context_window, split_model_route

    cfg = load_config()
    if not model:
        return {"model": "", "context_window": None}
    if "::" in model:
        bare, api_base, api_key = split_model_route(model, cfg)
    else:
        bare, api_base, api_key = model, cfg.get("api_base") or "", cfg.get("api_key") or ""
    return {
        "model": bare,
        "context_window": await get_context_window(
            bare, cfg, api_base=api_base, api_key=api_key
        ),
    }





@app.get("/api/workspaces/git-branches")
async def api_workspace_git_branches(workspace: str = ""):
    """Current branch and local branch names for an unsaved draft workspace.

    Draft chats have no conversation id yet, so keep this read path keyed by
    the destination path instead. #335: remote destinations read the
    HOST's branches through the gateway (the draft card's picker is live
    for remote chats); an unreachable host is the explicit offline state.
    """
    from backend.agent.gitexec import run_git
    from backend.agent.gitinfo import (
        _plain_branch_names,
        current_git_branch,
        list_local_branches,
    )
    from backend.agent.remote import parse_ns
    from backend.agent.tools import workspace_root

    workspace = workspace.strip()
    if not workspace:
        return {"branch": None, "branches": []}

    # #335: remote drafts read the HOST's branches through the gateway;
    # the raw distinguishability contract is surfaced, not collapsed:
    # None = host unreachable (an explicit `offline` for the card),
    # git-refused = the host answered but git failed (the card shows
    # the refusal), an empty list on success = no branches.
    if parse_ns(workspace) is not None:
        listing = await run_git(workspace, "branch")
        if listing is None:
            return {"branch": None, "branches": [], "offline": True}
        rc_b, out_b = listing
        if rc_b != 0:
            return {
                "branch": None,
                "branches": [],
                "error": (out_b or "git failed").strip(),
            }
        branch = await current_git_branch(workspace)
        return {"branch": branch, "branches": _plain_branch_names(out_b)}

    try:
        root = workspace_root(workspace)
    except ValueError:
        return {"branch": None, "branches": []}
    branches = await list_local_branches(root)
    if not branches:
        return {"branch": None, "branches": []}
    return {
        "branch": await current_git_branch(root),
        "branches": branches,
    }

class WorkspaceBranchSelectBody(BaseModel):
    branch: str


@app.post("/api/workspaces/branch-select")
async def api_workspace_branch_select(body: WorkspaceBranchSelectBody, workspace: str = ""):
    """Checkout for the draft card's branch chip (restored after #361): a
    thin wrapper around the same branch_select tool the per-conversation
    endpoint uses - git's own refusals surface verbatim. Remote
    destinations are refused there (no local tree to move)."""
    from backend.agent.tools import branch_select as _tool_branch_select

    ws = workspace.strip()
    if not ws:
        return {"ok": False, "error": "no local git workspace"}
    branch = body.branch.strip()
    if not branch:
        return {"ok": False, "error": "checkout target is empty"}
    return await _tool_branch_select(workspace=ws, branch=branch, create=True)


# /api/workspaces/git-checkout is GONE (#361, the direct world): the
# UI checkout action moved into the per-conversation git-command body.

class GitCommandBody(BaseModel):
    action: str  # status | commit | push | pull | checkout
    message: str | None = None  # commit message
    branch: str | None = None  # checkout target


class BranchSelectBody(BaseModel):
    branch: str


@app.post("/api/conversations/{conversation_id}/branch-select")
async def api_conversation_branch_select(conversation_id: int, body: BranchSelectBody):
    """Switch the conversation's workspace to a branch (the direct world,
    #359/ADR-0017): one plain checkout. The stored per-chat branch
    selector is gone; this moves the ONE tree. Git's own refusals surface
    verbatim - nothing is stashed or discarded by harness code."""

    conv = await _conv_or_404(conversation_id)
    branch = body.branch.strip()
    if not branch:
        return {"ok": False, "error": "checkout target is empty"}
    if branch.startswith("-"):
        return {"ok": False, "error": "checkout target must be a local branch name"}
    ws = conv.get("workspace") or ""
    if not ws.strip():
        return {"ok": False, "error": "no local git workspace"}
    if ws.startswith("remote:"):
        return {"ok": False, "error": "remote workspace: switch the branch on the host checkout"}
    from backend.agent.tools import branch_select as _tool_branch_select

    res = await _tool_branch_select(workspace=ws, branch=branch, create=True)
    if not res.get("ok"):
        return res
    return {"ok": True, "branch": branch, "created": bool(res.get("created"))}


@app.get("/api/conversations/{conversation_id}/git-branch")
async def api_conversation_git_branch(conversation_id: int):
    """The workspace's checked-out branch for the status-strip chip. The
    direct world has one tree and no per-chat picks: the endpoint reads
    the workspace truth (None when blank, offline, or non-git; a remote
    chat reads the host through the gateway, #333)."""
    from backend.agent.gitinfo import current_git_branch
    from backend.agent.remote import parse_ns

    conv = await _conv_or_404(conversation_id)
    ws = conv.get("workspace") or ""
    # #333/#335: remote chats read through the gateway with the raw
    # namespaced string - workspace_root's Path.resolve() would
    # mangle it into a client-local path.
    if parse_ns(ws) is not None:
        return {"branch": await current_git_branch(ws)}
    # #1117: hand the already-fetched row to the helper - one row read
    # per request, not two (this route family is polled every 2 s).
    root = await _conversation_git_root(conversation_id, conv)
    if root is None:
        return {"branch": None}
    return {"branch": await current_git_branch(root)}


@app.get("/api/conversations/{conversation_id}/git-info")
async def api_conversation_git_info(conversation_id: int):
    """Full git readout for the status strip: branch, dirty state, +N −N
    line counts, local vs upstream hashes and ahead/behind - read from the
    ONE workspace tree (the direct world; #359). TTL-cached in gitinfo
    (one git burst per ~2s per workspace) - the UI polls this while a
    session is open."""
    from backend.agent.gitinfo import git_workspace_info
    from backend.agent.remote import parse_ns

    conv = await _conv_or_404(conversation_id)
    ws = conv.get("workspace") or ""
    # #333: remote chats read through the gateway with the raw
    # namespaced string - workspace_root's Path.resolve() would
    # mangle it into a client-local path.
    if parse_ns(ws) is not None:
        return {"info": await git_workspace_info(ws)}
    # #1117: hand the already-fetched row to the helper - one row read
    # per request, not two (this route family is polled every 2 s).
    root = await _conversation_git_root(conversation_id, conv)
    if root is None:
        return {"info": None}
    return {"info": await git_workspace_info(root)}


@app.get("/api/conversations/{conversation_id}/git-branches")
async def api_conversation_git_branches(conversation_id: int):
    """Local branch names for the chip's checkout dropdown (not a repo -> [])."""
    from backend.agent.gitinfo import list_local_branches
    from backend.agent.remote import parse_ns

    conv = await _conv_or_404(conversation_id)
    ws = conv.get("workspace") or ""
    # #335: the chip's dropdown lists the HOST's branches through the
    # gateway; offline renders the same explicit empty answer the git-info
    # strip already shows.
    if parse_ns(ws) is not None:
        return {"branches": await list_local_branches(ws)}
    # #1117: hand the already-fetched row to the helper - one row read
    # per request, not two.
    root = await _conversation_git_root(conversation_id, conv)
    if root is None:
        return {"branches": []}
    branches = await list_local_branches(root)
    return {"branches": branches}


async def _conversation_git_root(conversation_id: int, conv: dict | None = None):
    """The conversation's git root: the workspace checkout itself (the
    direct world - one tree, no per-chat worktree remap), or None when
    the session has no local git workspace (remote:/empty handled by
    callers; non-repo workspaces surface git's own failure).

    #1117: pass the already-fetched conversation row (the callers that
    poll this every 2 s resolved it a moment ago for the remote check);
    the helper re-reads the row only when no row was handed in."""
    from backend.agent.tools import workspace_root

    if conv is None:
        conv = await _conv_or_404(conversation_id)
    ws = conv.get("workspace") or ""
    if not ws.strip() or ws.startswith("remote:"):
        return None
    try:
        return workspace_root(ws)
    except ValueError:
        return None


_GIT_ACTIONS = {"status", "commit", "push", "pull", "checkout"}


async def _run_ui_git(root, *args: str) -> dict:
    """One UI-initiated git command, shell-free (argument list exec — a
    crafted branch name or commit message cannot become a second command)."""
    from backend.agent.tools import _NO_WINDOW, _NEW_SESSION

    try:
        proc = await asyncio.create_subprocess_exec(
            "git", *args,
            cwd=str(root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            **_NO_WINDOW,
            **_NEW_SESSION,
        )
    except OSError as e:
        return {"error": f"git not runnable: {e}"}
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=120)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return {"error": "git timed out"}
    text = out.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        return {"error": text[:2000] or f"git exited {proc.returncode}"}
    return {"output": text[:2000]}


async def _post_git_trace(conversation_id: int, action: str, result: dict) -> None:
    """Record the command in the conversation as a synthetic tool row: it
    renders through the normal tool-trace UI, survives reloads, and is never
    replayed into model context (load_history drops rows whose tool_call_id
    has no matching assistant call)."""
    call_id = f"ui-git-{action}-{os.urandom(4).hex()}"
    await add_message(
        conversation_id,
        "tool",
        json.dumps(result),
        tool_calls=[
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": f"git {action}",
                    "arguments": json.dumps({}),
                },
            }
        ],
        tool_call_id=call_id,
    )


@app.post("/api/conversations/{conversation_id}/git-command")
async def api_conversation_git_command(conversation_id: int, body: GitCommandBody):
    """Human-initiated git action from the status strip. Deliberately NOT
    gated by access mode — that gate throttles the agent, not the user at
    their own machine. Whitelist-only actions; everything lands in the
    conversation as a trace row."""
    from backend.agent.gitinfo import invalidate_git_caches

    action = body.action
    if action not in _GIT_ACTIONS:

        raise HTTPException(status_code=400, detail=f"unsupported git action: {action}")

    root = await _conversation_git_root(conversation_id)
    if root is None:
        return {"ok": False, "error": "no local git workspace"}

    return await _ui_git_locked(
        root, conversation_id, action, body, invalidate_git_caches
    )


async def _ui_git_locked(root, conversation_id: int, action: str, body: GitCommandBody, invalidate) -> dict:
    """The git-command body, ending with the standard invalidate+trace+return.

    The ADR-0008 merge-mutex wording is retired. #286's stored-selector
    checkout died with the direct world (#359): checkout moves the ONE
    workspace tree like every other git action here (commit/push/pull
    still mutate it, and stay user-initiated)."""
    if action == "status":
        result = await _run_ui_git(root, "status", "--short", "--branch")
    elif action == "commit":
        msg = (body.message or "").strip()
        if not msg:
            return {"ok": False, "error": "commit message is empty"}
        added = await _run_ui_git(root, "add", "-A")
        if "error" in added:
            result = added
        else:
            result = await _run_ui_git(root, "commit", "-m", msg)
    elif action == "push":
        result = await _run_ui_git(root, "push")
        err = result.get("error", "").lower()
        if "error" in result and ("upstream" in err or "push destination" in err):
            # No upstream (new branch) or no remote configured yet: retry
            # with --set-upstream and say so in the recorded output.
            probe = await _run_ui_git(root, "rev-parse", "--abbrev-ref", "HEAD")
            branch = probe.get("output", "").strip() if "output" in probe else ""
            if branch:
                retried = await _run_ui_git(
                    root, "push", "--set-upstream", "origin", branch
                )
                retried.setdefault("note", f"set upstream to origin/{branch}")
                result = retried
    elif action == "pull":
        result = await _run_ui_git(root, "pull")
    elif action == "checkout":
        # The direct world (#359): checkout moves the ONE workspace tree,
        # a plain git checkout. Git's own refusals surface verbatim.
        branch = (body.branch or "").strip()
        if not branch:
            return {"ok": False, "error": "checkout target is empty"}
        if branch.startswith("-"):
            return {"ok": False, "error": "checkout target must be a local branch name"}
        result = await _run_ui_git(root, "checkout", branch)

    invalidate(root)
    await _post_git_trace(conversation_id, action, result)
    return {"ok": "error" not in result, **result}


@app.patch("/api/conversations/{conversation_id}")
async def api_update_conversation(conversation_id: int, body: ConversationUpdate):

    conv = await _conv_or_404(conversation_id)
    # #51/#76: a pinned agent chat must never silently diverge from its
    # agent — the header selectors there write through PATCH /api/agents/{id}
    # instead (the UI routes them; a stale client gets told where to write).
    if (conv.get("chat_type") or "chat") == "agent" and (
        body.model is not None or body.effort is not None
        or body.subagent_model is not None
    ):
        raise HTTPException(
            status_code=409,
            detail="this chat is owned by a scheduled agent — change the "
            "agent's model/effort/sub-agent scope, not the chat's",
        )
    fields = {}
    for name in ("title", "workspace", "system_prompt_override", "model", "effort",
                 "subagent_model", "handoff_brief_enabled"):
        val = getattr(body, name)
        if val is not None:
            fields[name] = val
    # #1466: a title write is cosmetic - it must not bump updated_at and
    # re-sort the sidebar. A cosmetic-only PATCH (just a title) passes
    # touch_updated_at=False; anything else keeps the old touch behavior.
    # #1466 review: the PATCH is the user-set rename path - stamp the
    # manual-title ownership flag so the auto-title generator never
    # overwrites it (any other title write clears the flag).
    touch = not (fields and set(fields) == {"title"})
    try:
        ok = await update_conversation(
            conversation_id, touch_updated_at=touch, manual_title="title" in fields, **fields
        )
    except RemoteProtocolError as error:
        raise _remote_protocol_error(error)
    return {"ok": ok}


@app.post("/api/conversations/{conversation_id}/move")
async def api_move_conversation(conversation_id: int, body: ConversationMove):
    """Move a chat to another workspace (issue #8).

    Re-files the conversation row under the target — which is also what the
    turn endpoint uses as the working directory for every future turn, so
    the chat's next message RUNS in the target workspace, not just sits
    under its group in the sidebar. Refuses while a run is streaming (the
    in-flight turn's tools already point at the old workspace; a move
    mid-run would strand the merge-back in the wrong tree) or while
    messages sit queued on that run (they were written against the old
    workspace's context)."""

    from backend.agent.loop import agent_is_running, queue_items

    conv = await _conv_or_404(conversation_id)
    if agent_is_running(conversation_id):
        raise HTTPException(
            status_code=409,
            detail="a run is active in this chat — stop it before moving",
        )
    if queue_items(conversation_id):
        raise HTTPException(
            status_code=409,
            detail="this chat has queued messages — send or discard them before moving",
        )
    try:
        result = await move_conversation(conversation_id, body.workspace)
    except RemoteProtocolError as error:
        raise _remote_protocol_error(error)
    if result is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    # Touch the destination so it re-sorts to the top of the sidebar picker.
    await touch_workspace(result["workspace"])
    return {
        "ok": True,
        "workspace": result["workspace"],
        "target_id": result["target_id"],
    }


@app.delete("/api/conversations/{conversation_id}")
async def api_delete_conversation(conversation_id: int, request: Request):
    # #1361 review (minor): capture the pinned agents' ids BEFORE the
    # delete - the FK is ON DELETE SET NULL, so after the commit every
    # agent's conversation_id is NULL and a lookup by the retired
    # relationship matches nothing; a post-commit read that fails would
    # also answer an already-committed delete with an error, and a
    # repeated DELETE returns 404 before the cleanup ever runs.
    pinned_agent_ids = await list_agents_for_conversation(conversation_id)
    # #1460 review (CodeRabbit, major/security): a paired LAN browser
    # must not delete agent definitions - ADR-0033 keeps
    # scheduled-agent administration desktop-only, and this route's
    # #1415 remedy A now removes the pinned agent rows with the
    # conversation. The middleware's /api/agents guard does not cover
    # this alternate path, so the route enforces the policy itself:
    # a pinned-agent conversation is refused on the LAN listener;
    # ordinary chat deletes stay open (the phone deletes its chats).
    if pinned_agent_ids and request.scope.get("yaah.lan_listener"):
        raise HTTPException(
            status_code=409,
            detail={"code": "lan_agents_desktop_only",
                    "message": "scheduled agents are administered "
                                "from the desktop app"},
        )
    # #1415 (owner ruling, remedy A): the agent's pinned chat IS the
    # agent, so a conversation delete takes the pinned agent rows with it
    # - one transaction covering BOTH deletes (the #1397 shape): the
    # conversation row, every pinned agent row, and the SET NULL FK sweep
    # commit together, so no half-state can strand a zombie agent row
    # (kept, silent, unrepairable via the UI) behind a failed commit.
    # agent_instructions cleans up via its own FK cascade.
    from backend.agent.loop import agent_is_running

    _delete_committed = False
    try:
        async with open_db() as db:
            # #1460 review: lock FIRST, cancel SECOND. A cancel before
            # BEGIN IMMEDIATE stops the active run even when the lease
            # check then refuses the delete - both rows survive, but
            # the run was killed for nothing. Under the lock the
            # cancel only fires once the delete is guaranteed to
            # proceed, and still runs BEFORE the conversation row
            # itself is deleted (the #1363/#1397 shape).
            await db.execute("BEGIN IMMEDIATE")
            # #1460 review (CodeRabbit, minor): the lease check runs
            # FIRST, under the lock and BEFORE any cancellation - the
            # agent-delete route's exact order (#1363's twin here). The
            # invariant makes a live run + held lease impossible
            # (acquire_remote_edit_lease refuses while agent_is_running;
            # a lease-holder's run is refused), but the ordering is
            # structural, not inferred: a refused delete can never stop
            # a run, whatever the invariant's future shape.
            await assert_no_active_remote_edit_lease(db, conversation_id)
            if agent_is_running(conversation_id):
                # #1415, symmetric with the agent-delete route (#1363):
                # ask an in-flight scheduled run to stop BEFORE its
                # conversation row is deleted under it.
                scheduler_mod.cancel_agent_run(conversation_id)
            ok = await delete_conversation(conversation_id, db=db)
            if not ok:
                raise HTTPException(
                    status_code=404, detail="conversation not found"
                )
            for _aid in pinned_agent_ids:
                await db_delete_agent(_aid, db=db)
            # Commit before the in-process purge (#1361): the purge must
            # never run for rows a later failure rolls back.
            await db.commit()
            _delete_committed = True
    except RemoteProtocolError as error:
        # The transaction has unwound and rolled back - nothing deleted,
        # no scheduler state touched (the agent-delete route's mapping).
        raise _remote_protocol_error(error)
    finally:
        # Clear retry state only on a COMMITTED delete (#1363/#1397): a
        # lease refusal raises BEFORE any delete and a raised delete
        # ROLLS BOTH ROWS BACK, so the agent rows survive and their
        # parked retry state must survive too.
        if _delete_committed:
            for _aid in pinned_agent_ids:
                scheduler_mod.clear_retry_state(_aid)
    # #1361: purge the per-conversation in-process registries (message
    # queue, steer flag, stop hold, pending notices, handoff custody,
    # reserved cancel event, tape buffer, detached-process keys) so a
    # queued message cannot be re-sent into the deleted row's FK crash
    # and a reused rowid cannot resurrect stale state.
    from backend.agent.loop import purge_conversation_state

    purge_conversation_state(conversation_id, cancel_live_run=True)
    # Scheduled agents pinned to this conversation lose their retry
    # bookkeeping too - and the agent rows themselves now go with the
    # conversation (#1415, remedy A), so a deleted agent's retry can
    # never fire again.
    for _aid in pinned_agent_ids:
        # #1408 review: the durable twin drops the row's parked-retry
        # metadata, so a deleted agent's retry can never notify at boot.
        await scheduler_mod.clear_retry_state_durable(_aid)
    return {"ok": True}


@app.get("/api/conversations/{conversation_id}/messages")
async def api_get_messages(
    conversation_id: int,
    limit: int | None = None,
    before_id: int | None = None,
):
    """#1455: the UI transcript endpoint gains optional bounding params.

    Param-less callers keep the full-transcript behavior (backward
    compatible: export, search, remote sync are unaffected). ``limit``
    returns the newest rows only; ``before_id`` is the scroll-up cursor
    - the newest ``limit`` rows strictly older than that id. The
    backend's own consumers (agent loop replay, memory extract,
    Markdown export) call ``get_messages`` directly and never adopt the
    bound.
    """
    if limit is not None:
        if limit <= 0:
            raise HTTPException(status_code=400, detail="limit must be positive")
        if before_id is not None and before_id <= 0:
            raise HTTPException(status_code=400, detail="before_id must be positive")
    return await get_message_rows(conversation_id, limit=limit, before_id=before_id)


# ---- The shared agent board (#1462) ------------------------------------
# The UI surface of the board: the sidebar ticker polls the count +
# newest entry; the board view lists the feed and posts as the owner
# (kind "user"). The board is per-workspace (the normalize_workspace
# contract: "" / "." = the Default pseudo-workspace = NULL).


class BoardPostBody(BaseModel):
    """One owner post on the board (kind is always "user" here - the
    agent tools post through the tool funnel, never this endpoint)."""

    text: str
    workspace: str | None = None


@app.get("/api/board")
async def api_board_list(limit: int = 50, kind: str | None = None,
                         workspace: str = ""):
    """The newest board entries for one workspace (oldest-first)."""
    try:
        entries = await list_board_entries(
            limit=limit, kind=kind, workspace=workspace or None)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"entries": entries, "count": len(entries)}


@app.post("/api/board")
async def api_board_post(body: BoardPostBody):
    """Post one owner entry (kind "user") on the board."""
    try:
        row = await post_board_entry(
            "owner", "user", body.text,
            workspace=body.workspace, conversation_id=None)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"posted": row, "id": row["id"]}


@app.get("/api/board/count")
async def api_board_count(workspace: str = "", since: int = 0):
    """The ticker's poll surface: the board's total entry count plus
    the newest entry. `since` is the id the client last saw; the
    ticker reads it amber while entries newer than it exist."""
    ws = workspace or None
    total = await board_entry_count(ws)
    newest = await list_board_entries(limit=1, workspace=ws)
    # #1462 review (minor): `since` is a GLOBAL entry id; ids are shared
    # across workspaces, so the unread count is THIS workspace's rows
    # newer than the seen id - never the total minus the id.
    new_count = await board_entries_since(int(since), workspace=ws)
    return {
        "count": total,
        "new_count": new_count,
        "latest": newest[0] if newest else None,
    }


@app.get("/api/search")
async def api_search(query: str = "", max_results: int = 10):
    """HTTP search endpoint for the UI.

    Searches across all conversations in all workspaces. Results are
    classified by kind (chat / tool / sub-agent) and carry conversation
    identity so the UI can open the source conversation.
    """
    if not query or not query.strip():
        raise HTTPException(status_code=400, detail="query must not be empty")
    q = query.strip()
    # kw: prefix (kept from the hybrid-search contract, ADR-0023 §4)
    if q.startswith("kw:"):
        q = q[3:].strip()
    # A "kw:"-only query leaves no search text after the strip: reject it
    # with the same 400 as a blank query, because the search helpers return
    # an error body (200) that the UI search box cannot render.
    if not q:
        raise HTTPException(status_code=400, detail="query must not be empty")
    return await search_all_workspaces(q, max_results)

class SummarizeObjectiveBody(BaseModel):
    """#893 (part 2): the goal text to summarize.

    conversation_id: when the goal belongs to a conversation, that row's
    pinned model names the brain the summary comes from (the same model
    the turn runs on). provider_model: an explicit override for callers
    that already know the model; wins over row resolution."""

    text: str = ""
    conversation_id: int | None = None
    provider_model: str = ""


@app.post("/api/summarize/objective")
async def api_summarize_objective(body: SummarizeObjectiveBody):
    """#893 (part 2): a short model-produced line for the goal overlay.

    Display-only — the result never touches the conversation row,
    session_goal, or message history. Never raises: every failure
    (no provider, unknown model hint, provider error, timeout, empty
    reply) returns the deterministic cap fallback with ``fallback:
    true``. The caller fires it and-forgets; the overlay shows the cap
    until this lands.
    """
    from backend.agent import objective_summary

    return await objective_summary.summarize_objective(
        body.text,
        provider_model=body.provider_model or "",
        conversation_id=body.conversation_id,
    )


@app.post("/api/conversations/{conversation_id}/messages")
async def api_add_message(conversation_id: int, body: NewMessage):
    try:
        mid = await add_message(
            conversation_id, body.role, body.content, body.tool_calls, body.tool_call_id
        )
    except RemoteProtocolError as error:
        raise _remote_protocol_error(error)
    return {"id": mid}


# ---- Agent streaming endpoint ----

from fastapi.responses import StreamingResponse

from backend.agent import config as cfgmod
from backend.agent.config import (
    load_config,
    qualify_model_scope,
    save_config,
    set_active_model,
    ConfigSaveError,
    set_last_workspace,
)
from backend.agent.loop import run_agent


class AgentTurn(BaseModel):
    message: str
    workspace: str
    images: list[str] = []  # image data URLs attached by the user
    # Structured text attachments (#142): {name, size, content?|path?} — the
    # message text holds only the user's words; the loop persists these on
    # the user row and load_history re-inlines them into model context.
    attachments: list[dict] = []
    skills: list[str] = []  # skill names invoked via /s or chips
    # True when continuing an interrupted turn: the user message is already
    # stored, so the loop must not persist it again.
    resume: bool = False


class HandoffAcceptBody(BaseModel):
    """#1229 review round 16: the batch a client received for a
    drained queued_autosend handoff. The batch-matched accept route
    clears the custody record ONLY when it still holds exactly this
    batch - a stale accept cannot erase a successor run's record."""
    items: list[dict] = []


def _resolve_turn_scope(
    conv: dict | None, agent: dict | None = None
) -> tuple[str, str | None, str]:
    """Per-chat model + effort + sub-agent scope resolution (#51/#76, #383):
    what a turn in this conversation runs on, and where its spawn_agent
    delegations run, before any streaming starts.

    - Normal chat: the conversation row pins all three — the sidebar
      defaults were stamped in at first send and only change when the
      chat's own pickers change them. effort '' (the chat's explicit
      Default) becomes the None sentinel so reasoning_effort is not sent
      even if a global default is configured. The sub-agent scope stays ''
      when unpinned ("sub-agent: auto") — its own fallback chain (global
      subagent_provider > inherit) resolves at spawn time.
    - Agent-pinned chat: resolve through the owning agent — the header
      selectors write through to the agent, so its values ARE the chat's.
      Agent effort '' means inherit-global here, matching the semantics the
      scheduler uses when it fires the same agent (an interactive turn in
      the pinned chat can't diverge from a scheduled one).
    - Unstamped rows (conv.model blank from a pre-upgrade row the stamp
      never reached) resolve to the global defaults: "" model, None effort.

    Returns (model_override, effort_override, subagent_scope) for
    run_agent. Provider-down fails the turn visibly in model_client — no
    fallback is substituted.

    #132: all returned values are provider-qualified or empty — a bare
    legacy id is qualified against the CURRENT config at resolve time (the
    write paths and the boot repair normally guarantee this already; this
    is the last-resort backstop so a turn can never half-resolve)."""
    if agent is not None:
        # #132: qualify any legacy bare id so the turn routes at the
        # provider that owned the model, not the active_provider of today.
        return (
            qualify_model_scope(agent.get("model") or ""),
            (agent.get("effort") or "").strip().lower(),
            qualify_model_scope(agent.get("subagent_model") or ""),
        )
    if conv is not None:
        model = qualify_model_scope(conv.get("model") or "")
        raw_effort = (conv.get("effort") or "").strip().lower()
        # #383: the chat's sub-agent pin qualifies like model itself.
        sub_scope = qualify_model_scope(conv.get("subagent_model") or "")
        return model, (raw_effort or None), sub_scope
    return "", None, ""


class ProviderEntry(BaseModel):
    api_base: str | None = None
    api_key: str | None = None
    model: str | None = None
    max_steps: int | None = None
    # Per-provider static system prompt: freeze each conversation's prompt
    # head for local prefix-caching providers (llama.cpp). A False survives
    # save_config's merge (False is neither None nor "" ), so turning the
    # flag off persists; None = untouched.
    static_system_prompt: bool | None = None
    # #1247: per-provider TLS opt-in (allow a self-signed certificate on
    # this provider's https endpoint). Same merge semantics: an explicit
    # False persists, None = untouched.
    allow_self_signed: bool | None = None


class ConfigUpdate(BaseModel):
    providers: dict[str, ProviderEntry] | None = None
    active_provider: str | None = None
    max_steps: int | None = None
    # Default reasoning effort for new chats (set in the sidebar picker).
    reasoning_effort: str | None = None
    voice: dict | None = None
    remote: dict | None = None
    # Windows Sandbox toggle (issue #112): only "enabled" is user-editable
    # from Settings; the rest of the block merges through untouched.
    sandbox: dict | None = None
    # Persistent-memory block (issue #169): Settings toggles only
    # `enabled`; the rest of the block merges through untouched.
    memory: dict | None = None
    # Windows-MCP integration block (#961): Settings toggles only `enabled`
    # — the master switch for the MCP surface (sandbox GUI layer + host-side
    # control). Validated as a strict boolean in the merge.
    mcp: dict | None = None
    # LAN thin-client hosting (#988): the Settings save carries
    # {enabled, port, pair_passphrase?}. Sessions are owned by the
    # /api/lan/sessions routes and stripped on the way in -- a settings
    # save can never mint, forge, or revoke a paired device.
    lan_hosting: dict | None = None
    ui_scale: float | None = None
    context_window_overrides: dict[str, int | None] | None = None
    model_context: dict[str, dict[str, int | None]] | None = None
    access_mode: str | None = None
    # Per-model step budgets (issue #111): model id -> steps (0 = unlimited).
    # Values are validated in the merge (bad entries dropped, not a 422).
    model_steps: dict[str, object] | None = None
    # Sub-agent routing: provider name or "provider::model"; "" = inherit
    # the parent's provider (default). Validated at spawn time, not here —
    # a stale name in the setting degrades to a structured spawn error.
    subagent_provider: str | None = None
    # Image generation block (sd-server): merged like remote/memory so a
    # partial save never wipes sibling keys.
    image_generation: dict | None = None
    # Wake bridge (issue #688): an external event file starts chat turns.
    # Partial-merged like the other blocks; None = untouched.
    wake: dict | None = None


@app.post("/api/agent/{conversation_id}")
async def api_agent_turn(conversation_id: int, body: AgentTurn, request: Request):
    """Run one agent turn; stream JSON-line events."""
    # One turn at a time per conversation: reject early so the UI can say so
    # instead of interleaving two streams into one chat. (run_agent re-checks
    # atomically in case of a race.)
    from backend.agent.loop import agent_is_running

    if agent_is_running(conversation_id):
        raise HTTPException(status_code=409, detail="conversation already running")
    if request.headers.get("x-yaah-remote"):
        raise HTTPException(status_code=409, detail={"code": "remote_turns_not_enabled", "message": "Remote turns are not enabled until Phase 6."})
    # Inline-cap gate (#183): attachments ride into model context verbatim
    # via re-inlining, so a record with more than INLINE_LIMIT_BYTES of
    # content is rejected here the way /api/attachments rejects oversize
    # staging — a direct API call must not smuggle multi-MB content into
    # the loop or the DB.
    from backend.agent.attachments import INLINE_LIMIT_BYTES

    for record in body.attachments:
        content = record.get("content") if isinstance(record, dict) else None
        if isinstance(content, str) and len(content.encode("utf-8")) > INLINE_LIMIT_BYTES:
            raise HTTPException(status_code=413, detail="attachment content exceeds the 100 KB inline limit")
    # #1223 review (Minor, residual): reserve this run's cancel signal
    # BEFORE the first await of the endpoint - the metadata load below
    # included. A Stop landing during the metadata await now hits THIS
    # exact event (cancel_agent prefers the reserved signal over the
    # pre-admission marker), so the marker's discard window can no
    # longer swallow a Stop that arrived while the POST was still
    # loading conversation metadata.
    from backend.agent.loop import cancel_event_for_run

    run_cancel = cancel_event_for_run(conversation_id)
    # #1229 review round 16 (CodeRabbit minor, main.py:2026): the LAN
    # admission's refusal raises below leave the run's RESERVED cancel
    # event in place - the run never entered the driver's lifecycle,
    # so the pop that kills the reservation never runs; the next POST
    # reuses the event (cancel_event_for_run) and a Stop aimed at the
    # refused request stopped that NEW turn. Identity-guarded, and
    # skipped when a live competitor re-used the event.
    def _drop_reservation() -> None:
        from backend.agent.loop import (
            _drop_reserved_cancel, agent_is_running, server_run_task,
        )
        if agent_is_running(conversation_id):
            return
        _task = server_run_task(conversation_id)
        if _task is not None and not _task.done():
            return
        _drop_reserved_cancel(conversation_id, run_cancel)
    # #1229 review (Major): the claim verdict signal. The run body
    # records its claim/refusal here before its first yield; the
    # admission wait below reads it so a refused turn (a remote edit
    # lease, or a scheduled run that won the claim during this POST's
    # metadata wait) answers the requester instead of discarding its
    # refusal inside the driver.
    claim_verdict = asyncio.Event()
    # #1229 review round 8 (bot follow-up): the cross-loop-safe set.
    # A LAN-served request's handler runs on the LAN listener's loop
    # while the run (and its claim) executes on the PRIMARY loop - the
    # Event belongs to the REQUEST's loop. The run body records the
    # verdict THROUGH this marshal (call_soon_threadsafe onto this
    # loop) instead of a raw set() from a foreign loop: no guaranteed
    # prompt wake-up and asyncio debug mode can raise on the raw shape.
    # The same-loop path passes None (the direct set stays).
    _verdict_loop = asyncio.get_running_loop()

    def _claim_verdict_set() -> None:
        if _verdict_loop is asyncio.get_running_loop():
            claim_verdict.set()
        else:
            try:
                _verdict_loop.call_soon_threadsafe(claim_verdict.set)
            except RuntimeError:
                # The request's loop closed under us (shutdown): the
                # waiter is gone with it - nothing to wake.
                pass

    claim_refusal: list = []
    # Working directory for this turn (issue #8): the conversation row's
    # workspace — the same column the sidebar groups by, so a moved chat's
    # next message runs inside the workspace it was moved TO, and a stale
    # client (or a hand-rolled request) can never stream the chat against
    # a directory it is no longer filed under.
    conv = await get_conversation_meta(conversation_id)
    if conv is None:
        # #1361: the conversation row is gone (deleted while this client
        # held a stale list). Refuse up front like the sibling routes -
        # the run's first DB write (persisting the user message) would
        # die on the messages FK, burning the admission for a run that
        # can never run. Drop this POST's cancel reservation too, the
        # same as every other refusal path.
        _drop_reservation()
        raise HTTPException(status_code=404, detail="conversation not found")
    turn_workspace = (conv or {}).get("workspace") or ""
    # Per-chat model + effort (#51/#76): resolve what this turn runs on.
    agent = None
    if conv is not None and (conv.get("chat_type") or "chat") == "agent":
        agent = await get_agent_for_conversation(conversation_id)
    turn_model, turn_effort, subagent_scope = _resolve_turn_scope(conv, agent)
    set_last_workspace(turn_workspace)
    # Remember it so the sidebar restores the same folder after an app
    # restart, and touch the registry row so the dropdown/group order
    # reflects recent activity.
    await touch_workspace(turn_workspace or None)
    # Attached images: decode data URLs to files on disk up front; only the
    # rel paths travel into the agent loop and the database.
    from backend.agent.imagedata import save_data_url

    image_paths = []
    for image in body.images[:4]:  # cap at 4 images per message
        if image.startswith("data:"):
            rel = save_data_url(image, subdir=str(conversation_id))
        else:
            # Queue autosend hands off stored relative paths. load_data_url
            # validates containment and existence before accepting one.
            from backend.agent.imagedata import load_data_url

            rel = image if load_data_url(image) else None
        if rel:
            image_paths.append(rel)
    # Issue #430: warm the vision-probe cache while the turn spins up, so
    # the seam's capped await usually hits an already-resolved verdict.
    # Fire-and-forget: never awaited by the endpoint, never blocks the
    # response, failures are the probe module's problem (it swallows all).
    if image_paths:
        try:
            from backend.agent import vision as vision_mod
            from backend.agent.model_client import _resolve_call_cfg

            _pcfg = _resolve_call_cfg(
                dict(__import__("backend.agent.config", fromlist=["load_config"]).load_config()),
                turn_model, turn_effort,
            )
            asyncio.create_task(
                vision_mod.preflight(_pcfg["api_base"], _pcfg["model"])
            )
        except Exception:  # noqa: BLE001 - prefetch must never break the send
            pass
    # (The run's cancel signal was reserved above, BEFORE the first
    # await - #1223 review residual.)
    #
    # #1203 (ADR-0036 decision 3): the turn POST returns immediately;
    # all clients (initiating or mirroring) read the hub WebSocket plus
    # tape catch-up. The driver task consumes the run to completion on
    # the server; a client disconnect cannot touch the run.
    from backend.agent.loop import start_server_run

    # #1229 review round 6: the run's OWN registry entry, handed back
    # by start_server_run (entry_out) so run_agent's arm can write its
    # tape handle through it - the driver's fatal branch reads the
    # entry, not a per-invocation dict. The factory forwards the list
    # the driver fills synchronously (the entry is published before the
    # task is scheduled, so the factory always sees it by run time).
    _entry_out: dict = {}

    def _run_factory():
        return run_agent(conversation_id, body.message, turn_workspace,
                        image_paths=image_paths, skill_names=body.skills,
                        attachments=body.attachments,
                        persist_user=not body.resume,
                        model_override=turn_model, effort_override=turn_effort,
                        subagent_scope=subagent_scope,
                        cancel_event=run_cancel,
                        # #1229 review: the claim verdict the admission
                        # wait below reads - a refused turn (lease-held
                        # or busy) answers the POST instead of hiding
                        # its refusal in a discarded driver yield.
                        claim_verdict=claim_verdict,
                        # #1229 review round 8: the cross-loop-safe set
                        # marshal (the request loop owns the Event; the
                        # run's claim executes on the driver's loop).
                        claim_verdict_set=_claim_verdict_set,
                        claim_refusal_kind=claim_refusal,
                        # #1229 review round 6: the entry channel the
                        # run's tape handle rides - start_server_run
                        # fills this dict's "list" with the registry
                        # entry synchronously (before the task runs).
                        driver_entry=_entry_out)

    # Cross-loop safety (#988 M8, preserved through the cutover): the
    # agent loop's primitives (cancel/steer events, ask-user futures)
    # belong to the loop that first iterates the generator. A LAN-served
    # request's handler runs on the LAN listener's loop, so the driver is
    # STARTED on the PRIMARY loop (its task is created there; the factory
    # runs there, so the run's first-step side effects bind there). The
    # old tail's handoff crossed EVENTS to the caller's loop; there are
    # no events to cross any more - the hub delivers to every subscriber
    # from the driver's own loop (a foreign socket's frames are scheduled
    # onto their owner loop by the hub itself).
    #
    # #1203: the admission verdict crosses the same way. A competing
    # caller gets RUN_BUSY (the response stream is gone, so there is no
    # busy line to carry - the 409 status is the refusal channel, the
    # same one the endpoint's early running-check uses). The cross-loop
    # wait is for the VERDICT only (milliseconds in practice), never for
    # the run: the POST still returns as soon as the run is admitted.
    from backend.agent.loop import RUN_BUSY, RUN_SHUTTING_DOWN

    this_loop = asyncio.get_running_loop()
    primary = _primary_loop
    if primary is None or primary is this_loop or primary.is_closed():
        verdict = start_server_run(conversation_id, _run_factory,
                                   entry_out=_entry_out)
        if verdict is RUN_BUSY:
            _drop_reservation()
            raise HTTPException(
                status_code=409, detail="conversation already running")
        if verdict is RUN_SHUTTING_DOWN:
            _drop_reservation()
            raise HTTPException(
                status_code=503, detail="server is shutting down")
        # #1229 review: await the CLAIM verdict only (the claim is the
        # run's first awaits - milliseconds; never the model work). The
        # driver consumes the generator, so the verdict yield would
        # otherwise be discarded and the refusal never reaches the
        # requester. Request-scoped: the refusal is this POST's answer,
        # not a conversation-wide terminal event.
        try:
            await asyncio.wait_for(claim_verdict.wait(),
                                   timeout=_RUN_CLAIM_VERDICT_TIMEOUT)
        except asyncio.TimeoutError:
            # #1229 review round 16: PENDING stays distinct from FAILED.
            # A failed claim now records a "claim_error: ..." verdict
            # (run_agent catches the unexpected raise), so an empty
            # record here really is a wedged claim path - the run may
            # still start; the client's retry meets the busy 409.
            return {"run_started": True}
        # The verdict record is the source of truth - NOT the live
        # claim set: a fast run may claim, finish and release before
        # this wait resumes, and reading the set then would misread a
        # COMPLETED run as a refusal. The run body recorded "claimed"
        # or the refusal kind on this request's own list.
        _reason = (claim_refusal[0] if claim_refusal else "busy")
        # #1229 review round 16: an unexpected claim failure rides the
        # same request-scoped record as a refusal - answer 500 with the
        # honest detail instead of a run_started the driver can never
        # honor. lease_held/busy stay 409; claimed stays run_started.
        if isinstance(_reason, str) and _reason.startswith("claim_error:"):
            raise HTTPException(
                status_code=500,
                detail=f"the run failed to start: {_reason.split(': ', 1)[1]}")
        if _reason == "claimed":
            return {"run_started": True}
        if _reason == "conversation_gone":
            # #1361 review (minor): the delete landed between the early
            # guard and the claim - the claim transaction refused it.
            # Honest 404, and the reservation is dropped (the run never
            # started).
            _drop_reservation()
            raise HTTPException(
                status_code=404, detail="conversation not found")
        raise HTTPException(
            status_code=409,
            detail=("a remote edit lease is active in this conversation"
                    if _reason == "lease_held"
                    else "a turn is already running in this conversation"))

    # LAN thread -> primary loop: the verdict crosses back through a
    # concurrent future (set on the primary loop, awaited here). A
    # timeout means the primary loop did not process the handoff at all
    # (wedged/closing) - honest refusal, the run may still start later
    # and the client's retry meets the busy 409.
    from concurrent.futures import Future as _CFuture
    from concurrent.futures import InvalidStateError as _CFutureInvalidState

    # #1229 review (Major, round 6): expiry and the handoff are ONE
    # atomic decision. A single read-modify-write under the lock: the
    # handoff ADMITS only when it claims the decision; the timeout
    # branch claims it only while nobody has - a published verdict is
    # preserved for the waiter, and a late handoff (queued before the
    # timeout, executed after) sees the decision claimed and drops its
    # admission instead of starting a turn after the 503.
    admission_lock = threading.Lock()
    admission: dict = {"claimed": False, "expired": False}
    # #1229 review round 11 (bot follow-up, the second-window 503): the
    # winner's task handle. The second-window 503 is gated on it: a
    # 503 must never contradict a run that is starting or already
    # running. The handle is written on the primary loop (inside
    # _handoff, right after start_server_run RETURNS - a start that
    # has not returned yet has published nothing to contradict).
    winner_task: list = []

    def _claim_admission() -> bool:
        """True when THIS caller won the admission decision."""
        with admission_lock:
            if admission["claimed"]:
                return False
            admission["claimed"] = True
            return True

    # #1229 review round 8 (bot follow-up): the timeout's claim is
    # CONDITIONAL - it claims only while nobody has. A handoff that
    # won the decision BEFORE the deadline (claimed, then paused past
    # it) keeps its verdict: its future already carries the result and
    # the waiter reads it; an unconditional second claim would mark a
    # won decision as expired and the resumed winner would have to
    # second-guess the flag. The timeout drops its 503 instead when
    # the decision is already claimed.
    def _timeout_claims_admission() -> bool:
        with admission_lock:
            if admission["claimed"]:
                return False
            admission["claimed"] = True
            admission["expired"] = True
            return True

    verdict_future: _CFuture = _CFuture()
    # #1229 review round 8 (bot follow-up): the verdict SLOT. The
    # winner records its verdict HERE before touching the future -
    # the future is a one-shot wake-up channel that the waiter's
    # timeout may have already cancelled (a cancelled concurrent
    # future rejects set_result/set_exception), so the slot is the
    # durable record the timeout branch reads when it finds the
    # decision already won.
    verdict_slot: list = []

    def _handoff() -> None:
        # The expiry (or a closed-loop refusal) may have claimed the
        # decision while this callback sat queued: the POST already
        # answered 503, so admitting the run now would start a turn
        # nobody asked for. Drop it instead.
        #
        # #1229 review round 11 (bot follow-up, the second-window
        # 503): the expiry flag is the SECOND gate, checked BEFORE the
        # claim. The round-8 shape claimed conditionally - a winner
        # paused past BOTH wait windows found the decision claimed by
        # the second timeout and started the turn anyway, after the
        # 503 the client already got. A claimed decision with the
        # expired flag set means a 503 was (or is being) answered:
        # the run must not start, whoever holds the claim. (A winner
        # that won BEFORE any timeout carries claimed-without-expired
        # and proceeds - its verdict is owed to the waiter.)
        with admission_lock:
            if admission["expired"]:
                return
            if admission["claimed"]:
                # #1229 review round 12 (bot follow-up): the claim is
                # ALREADY held - by the second timeout, which answers
                # 503 the moment its slot wait ends. This callback
                # must not start the run: the POST is being (or is
                # about to be) answered with a refusal, and a start
                # after it is exactly the finding's contract violation.
                # (A winner that won the decision BEFORE any timeout
                # never reaches this branch - its own claim succeeded.)
                return
            admission["claimed"] = True
        try:
            verdict = start_server_run(conversation_id, _run_factory,
                                       entry_out=_entry_out)
            # #1229 review round 11: publish the winner's task handle
            # for the 503 paths' liveness check (the refused verdicts
            # are sentinels, not tasks; the handle stays empty for
            # them - RUN_BUSY/RUN_SHUTTING_DOWN carry no run).
            if verdict is not RUN_BUSY and verdict is not RUN_SHUTTING_DOWN:
                winner_task.append(verdict)
        except BaseException as e:  # noqa: BLE001 - carried to the waiter
            verdict_slot.append(e)
            try:
                verdict_future.set_exception(e)
            except _CFutureInvalidState:
                pass
            return
        verdict_slot.append(verdict)
        try:
            verdict_future.set_result(verdict)
        except _CFutureInvalidState:
            # The waiter's timeout already cancelled the future: the
            # slot carries the verdict for the timeout branch's
            # conditional re-read.
            pass

    try:
        primary.call_soon_threadsafe(_handoff)
    except RuntimeError:
        # The primary loop closed between the check and the call
        # (shutdown): the run cannot bind there; refuse honestly.
        with admission_lock:
            admission["claimed"] = True
        _drop_reservation()
        raise HTTPException(
            status_code=503, detail="server is shutting down")
    try:
        verdict = await asyncio.wait_for(
            asyncio.wrap_future(verdict_future),
            timeout=_RUN_START_VERDICT_TIMEOUT,
        )
    except asyncio.TimeoutError:
        # #1229 review round 11 (bot follow-up): the liveness check
        # GATES the 503. A winner that claimed and is inside (or past)
        # start_server_run - parked beyond BOTH wait windows - has a
        # driver task published on the primary loop: answering 503
        # over it would contradict a run that is starting, and the
        # finding's contract is that a timed-out POST must not be
        # followed by a late start. The check reads the run registry
        # through the owner loop (the request loop never touches the
        # dict directly); a live driver means the verdict is owed -
        # one bounded wait on the winner's slot, then run_started (the
        # run IS starting; the claim verdict's own wait below carries
        # any refusal). Only a conversation with NO live driver may
        # answer 503.
        if winner_task and not winner_task[0].done():
            for _ in range(100):
                if verdict_slot:
                    break
                await asyncio.sleep(_RUN_START_VERDICT_TIMEOUT / 100)
            if verdict_slot:
                verdict = verdict_slot[0]
                if isinstance(verdict, BaseException):
                    _drop_reservation()
                    raise HTTPException(
                        status_code=500,
                        detail=f"could not start the run: {verdict}")
            else:
                return {"run_started": True}
        if _timeout_claims_admission():
            _drop_reservation()
            raise HTTPException(
                status_code=503, detail="server did not confirm the run start")
        # The decision is ALREADY claimed - a winner paused past the
        # deadline (or one that won the race between the deadline and
        # this handler). The first wait's timeout cancelled the
        # future, so the verdict is read from the winner's SLOT: a
        # published verdict is the truth (fall through to its
        # handling); a still-parking winner gets one bounded wait on
        # the slot. #1229 review round 11: a still-silent second wait
        # with NO live driver answers 503 - and the winner's late
        # resume is dropped by the expired gate in _handoff (the
        # claim it finds is the timeout's, expired-flagged), so the
        # 503 can never be followed by a late start.
        for _ in range(100):
            if verdict_slot:
                break
            await asyncio.sleep(_RUN_START_VERDICT_TIMEOUT / 100)
        if not verdict_slot:
            _drop_reservation()
            raise HTTPException(
                status_code=503,
                detail="server did not confirm the run start")
        verdict = verdict_slot[0]
        if isinstance(verdict, BaseException):
            _drop_reservation()
            raise HTTPException(
                status_code=500,
                detail=f"could not start the run: {verdict}")
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 - the handoff failed on the primary
        with admission_lock:
            admission["claimed"] = True
        _drop_reservation()
        raise HTTPException(
            status_code=500, detail=f"could not start the run: {e}")
    # The verdict arrived: the handoff won the decision (it only runs
    # under a claimed admission), so no further state change is needed.
    if verdict is RUN_BUSY:
        _drop_reservation()
        raise HTTPException(
            status_code=409, detail="conversation already running")
    if verdict is RUN_SHUTTING_DOWN:
        _drop_reservation()
        raise HTTPException(
            status_code=503, detail="server is shutting down")
    # #1229 review round 6: the cross-loop twin of the same-loop
    # claim-verdict wait - the claim runs on the PRIMARY loop and the
    # verdict record belongs to this request, so the refusal crosses
    # back here instead of dying in a discarded driver yield.
    try:
        await asyncio.wait_for(claim_verdict.wait(),
                               timeout=_RUN_CLAIM_VERDICT_TIMEOUT)
    except asyncio.TimeoutError:
        # Same honest-refusal shape as the same-loop branch: the run
        # may still start; the client's retry meets the busy 409.
        return {"run_started": True}
    _reason = (claim_refusal[0] if claim_refusal else "busy")
    # #1229 review round 16: an unexpected claim failure rides the
    # same request-scoped record as a refusal - answer 500 with the
    # honest detail instead of a run_started the driver can never
    # honor. lease_held/busy stay 409; claimed stays run_started.
    if isinstance(_reason, str) and _reason.startswith("claim_error:"):
        raise HTTPException(
            status_code=500,
            detail=f"the run failed to start: {_reason.split(': ', 1)[1]}")
    if _reason == "claimed":
        return {"run_started": True}
    if _reason == "conversation_gone":
        # #1361 review (minor): LAN twin of the same-loop 404 mapping.
        _drop_reservation()
        raise HTTPException(
            status_code=404, detail="conversation not found")
    raise HTTPException(
        status_code=409,
        detail=("a remote edit lease is active in this conversation"
                if _reason == "lease_held"
                else "a turn is already running in this conversation"))


@app.get("/api/images/{rel:path}")
async def api_image(rel: str):
    """Serve a stored image (chat attachments and view_image downloads)."""
    from fastapi.responses import FileResponse

    from backend.agent.imagedata import IMAGES_ROOT

    path = (IMAGES_ROOT / rel).resolve()
    if IMAGES_ROOT.resolve() not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="image not found")
    return FileResponse(path)


class NewAttachment(BaseModel):
    workspace: str
    name: str
    content: str


@app.post("/api/attachments")
async def api_save_attachment(body: NewAttachment):
    """Stage a user-attached text file inside the workspace so the agent's
    workspace-sandboxed read_file tool can open it on demand. Proxied to
    the host while a remote session is active (the file lands in the
    host's workspace, where its read_file will look)."""

    host = _workspace_host(body.workspace)
    if host is not None:
        res = await host.proxy(
            "POST",
            "/api/attachments",
            json_body={**body.model_dump(), "workspace": _host_ws(host, body.workspace)},
        )
        return _proxy_result(res)

    from backend.agent.tools import resolve_path

    if "\u0000" in body.content:
        raise HTTPException(status_code=415, detail="binary file content rejected")
    if len(body.content.encode("utf-8")) > 2_000_000:
        raise HTTPException(status_code=413, detail="attachment exceeds the 2 MB limit")
    name = os.path.basename(body.name.replace("\\", "/")) or "attachment"
    try:
        folder = resolve_path(body.workspace, ".yaah-attachments")
        folder.mkdir(parents=True, exist_ok=True)
    except ValueError as e:  # embedded null byte in workspace/path
        raise HTTPException(status_code=400, detail=str(e))
    stem, dot, ext = name.rpartition(".")
    candidate = folder / name
    n = 1
    while candidate.exists():
        candidate = folder / f"{stem or name}-{n}{dot + ext if dot else ''}"
        n += 1
    candidate.write_text(body.content, encoding="utf-8")
    return {"path": f".yaah-attachments/{candidate.name}"}


@app.post("/api/agent/{conversation_id}/cancel")
async def api_agent_cancel(conversation_id: int):
    """Ask a running agent turn to stop after its current step."""
    from backend.agent.loop import cancel_agent

    cancel_agent(conversation_id)
    return {"ok": True}


@app.post("/api/agent/{conversation_id}/handoff-accept")
async def api_agent_handoff_accept(conversation_id: int):
    """#1229 review round 6: accept the server-held queued_autosend
    custody record - the client has taken the handoff (live frame or
    tape catch-up) and the record must not re-fire the prompts. A new
    claim supersedes the record on its own; this is the prompt clear."""
    from backend.agent.loop import clear_handoff_custody

    # #1229 review round 16: the route has no body - a blanket accept.
    # Finding #7's architecture context: a client that received ONE
    # handoff must not erase a DIFFERENT (successor run's) record.
    # Blanket accept stays for the live-frame path (the frame names its
    # own conversation's items); the batch-matched variant below is
    # what snapshot recovery uses.
    clear_handoff_custody(conversation_id)
    return {"ok": True}


@app.post("/api/agent/{conversation_id}/handoff-accept-batch")
async def api_agent_handoff_accept_batch(conversation_id: int,
                                          body: HandoffAcceptBody):
    """#1229 review round 16: accept the custody record ONLY when it
    still holds the batch this client received - a stale accept (a
    client answering an OLD handoff) can never erase a successor
    run's record. Batch-mismatch is a no-op success.

    #1229 review round 17: the compare and the clear run under ONE
    lock (clear_handoff_custody_if_matches) - a successor's custody
    replacement landing between two unguarded steps used to let the
    stale accept delete the NEWER batch."""
    from backend.agent.loop import clear_handoff_custody_if_matches

    got = [dict(it) for it in (body.items or [])]
    if got:
        clear_handoff_custody_if_matches(conversation_id, got)
    return {"ok": True}


# ---- Message queue + steering (issue #7) ----

class QueueBody(BaseModel):
    message: str
    skills: list[str] | None = None
    images: list[str] | None = None
    attachments: list[dict] | None = None  # #142 structured text attachments


@app.post("/api/agent/{conversation_id}/queue")
async def api_agent_queue(conversation_id: int, body: QueueBody):
    """Queue a message while a run is in flight (#7). Held server-side with
    the running loop; drained at the next step boundary (soft injection)."""
    from backend.agent.loop import agent_is_running, enqueue_message

    if not agent_is_running(conversation_id):
        raise HTTPException(status_code=409, detail="conversation is not running")
    text = body.message.strip()
    if not text and not body.images and not body.attachments:
        raise HTTPException(status_code=400, detail="message must not be empty")
    # Same inline-cap gate as /api/agent (#183): queued records persist on
    # the user row and re-inline at the next step boundary.
    from backend.agent.attachments import INLINE_LIMIT_BYTES

    for record in body.attachments or []:
        content = record.get("content") if isinstance(record, dict) else None
        if isinstance(content, str) and len(content.encode("utf-8")) > INLINE_LIMIT_BYTES:
            raise HTTPException(status_code=413, detail="attachment content exceeds the 100 KB inline limit")
    from backend.agent.imagedata import save_data_url

    image_paths = []
    for data_url in (body.images or [])[:4]:
        rel = save_data_url(data_url, subdir=str(conversation_id))
        if rel:
            image_paths.append(rel)
    if not text and not image_paths:
        raise HTTPException(status_code=400, detail="message must contain text or a valid image")
    item = enqueue_message(conversation_id, text, body.skills, image_paths,
                           body.attachments)
    return {"ok": True, "item": item}


@app.get("/api/agent/{conversation_id}/queue")
async def api_agent_queue_list(conversation_id: int):
    from backend.agent.loop import queue_items

    return {"items": queue_items(conversation_id)}


@app.delete("/api/agent/{conversation_id}/queue/{item_id}")
async def api_agent_queue_remove(conversation_id: int, item_id: int):
    from backend.agent.loop import remove_queued

    if not remove_queued(conversation_id, item_id):
        raise HTTPException(status_code=404, detail="queued item not found")
    return {"ok": True}


@app.post("/api/agent/{conversation_id}/steer")
async def api_agent_steer(conversation_id: int):
    """Interrupt the in-flight step so queued messages land now (#7).
    The run continues at the next boundary with full context."""
    from backend.agent.loop import agent_is_running, steer_agent, _drain_queue

    if agent_is_running(conversation_id):
        if not steer_agent(conversation_id):
            raise HTTPException(status_code=409, detail="nothing to steer")
        return {"ok": True}

    # Run ended before steer arrived (#460). Check for queued items that
    # need to be sent as a fresh turn. Return them to the client so it can
    # start the turn with the correct conversation context.
    # #1133: generation-stamped items (detached notices) are split off to
    # the server-side continuation first - the client re-send path carries
    # no stamp, would persist the notice as ordinary user text, and would
    # advance the generation (claim-and-dropping sibling spawns). The
    # client hand-off keeps only the unstamped items. The conversation
    # row's own scope resolves the follow-up's fire scope (blank caller
    # scope -> row fallback inside deliver_notices).
    from backend.agent.loop import _handoff_end_items, queue_items

    had_any = bool(queue_items(conversation_id))
    items = _handoff_end_items(conversation_id, workspace="")
    if items:
        return {"ok": True, "run_ended": True, "queued": items}
    if had_any:
        # Only stamped notices remained: handed to the server-side
        # continuation; nothing for the client to send.
        return {"ok": True}
    raise HTTPException(status_code=409, detail="conversation is not running")


class AnswerBody(BaseModel):
    call_id: str
    answer: str


@app.post("/api/conversations/{conversation_id}/answer")
async def api_answer_question(conversation_id: int, body: AnswerBody):
    """Deliver the user's answer to a pending ask_user tool call; the
    blocked agent loop resumes with it as the tool result."""
    from backend.agent.loop import resolve_answer

    verdict = await resolve_answer(conversation_id, body.call_id, body.answer)
    if verdict is None:
        # Round-3 review (4796833143): an UNCONFIRMED delivery is not a
        # missing question - 409 would let the client believe the answer
        # was refused while the owner loop may still apply it. Say so
        # explicitly; the client can retry or wait for the run.
        raise HTTPException(
            status_code=503,
            detail={"code": "answer_delivery_unconfirmed",
                    "message": "the answer could not be confirmed as delivered; "
                               "retry or wait for the current turn"},
        )
    if verdict is False:
        raise HTTPException(
            status_code=409, detail="no pending question for this conversation"
        )
    return {"ok": True}


# ---- Skills ----

from backend.agent import skills as skills_registry


@app.get("/api/skills")
async def api_list_skills():
    """All loaded skills (name, description, manual-only flag, path)."""
    return {"skills": skills_registry.list_skills()}


@app.post("/api/skills/refresh")
async def api_refresh_skills():
    """Rescan the skills directory (Settings / UI refresh)."""
    return {"skills": skills_registry.refresh()}


# ---- Interceptor manager (browser control) — spec #630, tickets t1/t2/t3 ----

from backend.agent import interceptor as _interceptor
from backend.agent import interceptor_install as _interceptor_install

# Installs share one staging file (installer.exe): two concurrent POSTs
# must not run the flow in parallel or one deletes/rewrites the file the
# other is hashing -- and a verified-then-swapped file would run bytes
# the hash never saw. Serialize at the route layer (the flow itself has
# no concurrency control); a request that waited sees the done marker
# and takes the repair path.
_interceptor_install_lock = asyncio.Lock()


# A refused install maps to an HTTP status by its message prefix, the one
# seam interceptor_install keeps stable (its own unit tests match these).
# Orders: (substring, code, http_status, actionable text).
_INTERCEPTOR_ERROR_MAP: tuple[tuple[str, str, int, str], ...] = (
    # A mismatched download is refused BEFORE anything runs: the pinned
    # asset changed underneath us (or the fetch was corrupted) and the fix
    # is a manifest bump upstream of this code -- never a retry loop.
    (
        "hash mismatch",
        "hash_mismatch",
        502,
        "the downloaded installer did not match the pinned SHA-256; nothing "
        "was run or installed. If the pinned release changed upstream, the "
        "manifest needs a reviewable bump; otherwise retry later.",
    ),
    # curl --fail exited nonzero: the pinned asset was unreachable (404 on
    # a yanked release, offline machine, proxy refusal).
    (
        "download failed",
        "download_failed",
        503,
        "the pinned installer could not be downloaded. Check the network, "
        "or the release may have been yanked upstream (then a manifest "
        "bump is the fix).",
    ),
    # A pre-existing real directory (or any foreign entry) occupies a skill
    # slot: YAAH never replaces it, and the current state stands.
    (
        "conflict at skill slot",
        "slot_conflict",
        409,
        "a skill link slot is occupied by an entry YAAH did not create "
        "(a real directory is never replaced). Remove or rename it if you "
        "want YAAH to link that slot.",
    ),
    # The Inno Setup run finished but reported failure; its log is kept
    # for inspection by the flow that raised.
    (
        "installer exited",
        "installer_failed",
        500,
        "the Interceptor installer ran and reported failure. Its setup log "
        "is kept at ~/.yaah/_installer_tmp/installer.log for inspection.",
    ),
)


def _interceptor_http_error(exc: RuntimeError) -> HTTPException:
    """Classify an install-flow RuntimeError into a typed HTTPException.

    Unknown messages still get a 500 with the flow's own text (which is
    human-readable) rather than a bare traceback.
    """
    message = str(exc)
    for needle, code, http_status, actionable in _INTERCEPTOR_ERROR_MAP:
        if needle in message:
            return HTTPException(
                status_code=http_status,
                detail={
                    "code": code,
                    "message": f"{actionable} ({message})",
                },
            )
    return HTTPException(
        status_code=500,
        detail={"code": "install_failed", "message": message},
    )


@app.get("/api/interceptor/status")
async def api_interceptor_status():
    """The manager's status contract, verbatim (spec #630 ticket t3-api).

    Plus ``pinned``: the committed manifest (version, URL, SHA-256,
    license) so the UI can show what an install *would* pin to and the
    agent can answer "what is pinned" without reading the file. Plus
    ``extension_path``: the unpacked-extension folder Chrome must load
    (t6-guided-panel) -- derived from the same documented install-dir
    candidates, None when there is no folder to point at. It rides on
    the install POST's nested status too, so the guided panel has the
    real folder immediately after install without a second round-trip.
    Thin wrapper: no reshaping, no business logic -- the rest is the exact
    vocabulary interceptor.status() defined (t1).
    """
    status = await asyncio.to_thread(_interceptor.status)
    status["pinned"] = await asyncio.to_thread(_interceptor.read_pinned_manifest)
    status["extension_path"] = await asyncio.to_thread(_interceptor.extension_dir)
    return status


def _install_origin_refused(origin: str) -> bool:
    """True when a browser sent an Origin that is not the YAAH UI (#776).

    The install route is a bodiless POST, so a cross-origin page can reach
    it as a CORS *simple* request: no preflight, and the opaque reply does
    not stop the side effect (CORSMiddleware governs reading, not acting).
    A browser always sends Origin on a cross-origin POST, so any Origin
    outside ``_UI_ORIGINS`` is a page that is not the UI -- including an
    unrelated local server on a different loopback port, which is a
    different origin and the exact hole #776 names.

    A request with NO Origin is accepted: non-browser callers (curl, the
    remote client's httpx, the test client) send none, and the
    discrimination is "did a browser page ask", not "is this a browser".
    """
    return bool(origin) and origin not in _UI_ORIGINS


@app.post("/api/interceptor/install")
async def api_interceptor_install(request: Request):
    """Run the manager's install flow and answer with a clear outcome.

    Returns the flow's result plus the post-install status (one shape the
    UI renders directly). Expected failures never surface as a raw 500:
    a refused hash, a failed download, and a failed installer run each
    map to their own code and HTTP status.

    Refused when a browser page that is not the YAAH UI asks for it: this
    route downloads and silently runs a third-party installer, so a
    cross-origin page must not be able to trigger it.
    """
    if _install_origin_refused(request.headers.get("origin") or ""):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "cross_origin_refused",
                "message": "the Interceptor installer runs only for the "
                           "YAAH UI, never for a cross-origin page",
            },
        )
    try:
        async with _interceptor_install_lock:
            result = await asyncio.to_thread(_interceptor_install.install)
    except RuntimeError as exc:
        raise _interceptor_http_error(exc) from exc
    status = await asyncio.to_thread(_interceptor.status)
    # The guided panel (t6-guided-panel) needs the unpacked-extension
    # folder right after install: without it the card has no path to
    # offer until the next mount GET.
    status["extension_path"] = await asyncio.to_thread(_interceptor.extension_dir)
    return {**result, "status": status}


@app.delete("/api/interceptor/links")
async def api_interceptor_links_delete():
    """Remove the skill junctions YAAH created -- nothing else.

    Ownership is decided entirely by the manager's recorded manifest; the
    response reports exactly what was removed and what was left in place.
    """
    return await asyncio.to_thread(_interceptor_install.remove_links)


# ---- Scheduled agents (issue #41) ----

from backend.agent import scheduler as scheduler_mod
from backend.db.database import (
    add_instruction,
    create_agent as db_create_agent,
    create_sentinel as _db_create_sentinel,
    delete_sentinel as _db_delete_sentinel,
    get_sentinel as _db_get_sentinel,
    list_sentinels,
    update_sentinel as _db_update_sentinel,
    create_conversation,
    delete_agent as db_delete_agent,
    delete_conversation,
    delete_instruction,
    get_agent as db_get_agent,
    get_agent_for_conversation,
    list_agents_for_conversation,
    enqueue_fire as db_enqueue_fire,
    list_agents as db_list_agents,
    list_instructions,
    list_pending_fires,
    cas_next_fire_if,
    update_agent as db_update_agent,
    update_conversation,
    update_instruction,
)


def _new_agent_id() -> str:
    import uuid

    return uuid.uuid4().hex[:12]


async def _agent_view(agent: dict) -> dict:
    from backend.agent.loop import agent_is_running

    instructions = await list_instructions(agent["id"])
    conv = None
    if agent.get("conversation_id"):
        # #1116: the view reads only the chat's title - the narrow meta
        # read, not SELECT *. This runs for every agent on every 5 s
        # /api/agents poll.
        conv = await get_conversation_meta(agent["conversation_id"])
    return {
        **agent,
        # SQLite ints -> JSON booleans for the UI.
        "enabled": bool(agent.get("enabled")),
        "memory_enabled": bool(agent.get("memory_enabled")),
        "allow_ask_user": bool(agent.get("allow_ask_user")),
        "notify_on_success": bool(agent.get("notify_on_success")),
        "retention": int(agent.get("retention") or 0),
        # #296: fire-time speech policy surfaces to the editor verbatim.
        "say_mode": str(agent.get("say_mode") or "arrival"),
        "schedule_spec": scheduler_mod.parse_schedule_spec(agent["schedule_spec"]),
        "schedule_text": scheduler_mod.describe_schedule(
            agent["schedule_type"], agent["schedule_spec"]
        ),
        "running": agent_is_running(agent.get("conversation_id") or 0),
        # #1382: the pending-fire count for the sidebar marker (one word
        # on the agent row, no new panel).
        "pending_fires": len(await list_pending_fires(agent["id"])),
        "instructions": instructions,
        # #1359: the sentinel list rides the view - the sidebar chip counts
        # it and the editor section renders it, one poll, no extra round trip.
        "sentinels": [
            _sentinel_view(s) for s in await list_sentinels(agent["id"])
        ],
        "chat_title": (conv or {}).get("title") or agent["name"],
    }


def _sentinel_view(sentinel: dict) -> dict:
    """#1359: one sentinel row as the editor/UI sees it (SQLite ints ->
    JSON booleans; the schedule is described the same way the agent's is)."""
    return {
        **sentinel,
        "schedule_spec": scheduler_mod.parse_schedule_spec(sentinel["schedule_spec"]),
        "schedule_text": scheduler_mod.describe_schedule(
            sentinel["schedule_type"], sentinel["schedule_spec"]
        ),
        "state": str(sentinel.get("state") or "armed"),
        "dampening": bool(sentinel.get("dampening")),
        "enabled": bool(sentinel.get("state") == "armed"),
        "last_state": str(sentinel.get("last_state") or ""),
        "error_count": int(sentinel.get("error_count") or 0),
        "suppressed_count": int(sentinel.get("suppressed_count") or 0),
        "timeout_seconds": int(sentinel.get("timeout_seconds") or 60),
    }


class SentinelBody(BaseModel):
    """#1359: one sentinel row's editor payload. The script text is stored
    as saved and runs verbatim - the owner's save IS the trust pin (the
    issue's approval ruling); no separate approval-card flow."""
    model_config = {"extra": "forbid"}

    name: str
    schedule_type: str = "interval"          # interval | daily | weekly
    schedule_spec: dict = {}                 # the agent schedule's grammar, reused
    script: str
    timeout_seconds: int = 60
    state: str = "armed"                     # armed | paused
    dampening: bool = False


@app.post("/api/agents/{agent_id}/sentinels")
async def api_sentinel_add(agent_id: str, body: SentinelBody):
    """Create one sentinel for an agent. The trust pin is this save: the
    owner typed and approved the exact script text in the editor."""
    existing = await db_get_agent(agent_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="agent not found")
    if not body.name.strip():
        raise HTTPException(status_code=400, detail="name is required")
    if not body.script.strip():
        raise HTTPException(status_code=400, detail="script is required")
    if body.timeout_seconds <= 0 or body.timeout_seconds > scheduler_mod.SENTINEL_MAX_TIMEOUT:
        raise HTTPException(
            status_code=400,
            detail=f"timeout_seconds must be 1..{scheduler_mod.SENTINEL_MAX_TIMEOUT}",
        )
    if body.state not in ("armed", "paused"):
        raise HTTPException(status_code=400, detail="state must be armed or paused")
    stype, spec = scheduler_mod.normalize_schedule(
        body.schedule_type, body.schedule_spec or {}
    )
    record = await _db_create_sentinel({
        "id": _new_agent_id(),
        "agent_id": agent_id,
        "name": body.name.strip(),
        "schedule_type": stype,
        "schedule_spec": spec,
        "script": body.script,
        "timeout_seconds": int(body.timeout_seconds),
        "state": body.state,
        "dampening": int(bool(body.dampening)),
        # Never immediate: the first tick lands at the next clock slot.
        "next_fire_at": scheduler_mod.compute_next_fire(
            stype, spec
        ).isoformat(timespec="seconds"),
    })
    return _sentinel_view(record)


@app.patch("/api/agents/{agent_id}/sentinels/{sentinel_id}")
async def api_sentinel_update(agent_id: str, sentinel_id: str, body: SentinelBody):
    """Replace one sentinel's definition (the editor edits the whole row).

    A script-text change re-arms a paused sentinel and resets the error
    count (AC 5/6: the stored text changes only through the form; the
    re-save is the re-approval)."""
    existing = await db_get_agent(agent_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="agent not found")
    sentinel = await _db_get_sentinel(sentinel_id)
    if sentinel is None or sentinel.get("agent_id") != agent_id:
        raise HTTPException(status_code=404, detail="sentinel not found")
    if not body.name.strip():
        raise HTTPException(status_code=400, detail="name is required")
    if not body.script.strip():
        raise HTTPException(status_code=400, detail="script is required")
    if body.timeout_seconds <= 0 or body.timeout_seconds > scheduler_mod.SENTINEL_MAX_TIMEOUT:
        raise HTTPException(
            status_code=400,
            detail=f"timeout_seconds must be 1..{scheduler_mod.SENTINEL_MAX_TIMEOUT}",
        )
    if body.state not in ("armed", "paused"):
        raise HTTPException(status_code=400, detail="state must be armed or paused")
    stype, spec = scheduler_mod.normalize_schedule(
        body.schedule_type, body.schedule_spec or {}
    )
    script_changed = body.script != sentinel.get("script")
    fields = {
        "name": body.name.strip(),
        "schedule_type": stype,
        "schedule_spec": spec,
        "script": body.script,
        "timeout_seconds": int(body.timeout_seconds),
        "state": body.state,
        "dampening": int(bool(body.dampening)),
        "next_fire_at": scheduler_mod.compute_next_fire(
            stype, spec
        ).isoformat(timespec="seconds"),
    }
    if script_changed:
        # Re-approval resets the error ledger and clears the dampening hash
        # (a new script's payloads start fresh) - and re-arms a sentinel
        # the editor preserved as paused: the corrected script IS the
        # re-approval (#1359 review, AC 5).
        fields.update(error_count=0, last_payload_hash="", state="armed")
    elif sentinel.get("state") == "paused" and body.state == "armed":
        # Resume after an automatic pause: the error ledger restarts too,
        # or the next single timeout re-pauses after one error.
        fields.update(error_count=0)
    record = await _db_update_sentinel(sentinel_id, fields)
    return _sentinel_view(record)


@app.delete("/api/agents/{agent_id}/sentinels/{sentinel_id}")
async def api_sentinel_delete(agent_id: str, sentinel_id: str):
    """Delete one sentinel - it stops; the tick checks existence each tick."""
    sentinel = await _db_get_sentinel(sentinel_id)
    if sentinel is None or sentinel.get("agent_id") != agent_id:
        raise HTTPException(status_code=404, detail="sentinel not found")
    await _db_delete_sentinel(sentinel_id)
    return {"ok": True}


# (a stray route decorator once sat here, shadowing the real instructions
# handler - removed in the #1359 review round)


class AgentBody(BaseModel):
    # #1139: scheduled agents v1 fires as a FIXED profile — every fire is
    # autonomous, never speaks, starts from fresh context, keeps all runs,
    # and never blocks on a question. The retired knobs (approval_policy,
    # say_mode, memory_enabled, allow_ask_user, retention) are absent here
    # on purpose: a client still sending one is rejected before the handler
    # runs (FastAPI's extra="forbid" validation error), never a silent
    # ignore. The stored columns stay as dead data.
    model_config = {"extra": "forbid"}

    workspace: str = ""          # workspace path; "" = Default (home)
    name: str
    prompt: str
    schedule_type: str = "interval"          # interval | daily | weekly
    schedule_spec: dict = {}                 # see database.SCHEMA agents comment
    model: str = ""                          # '' = active global model
    effort: str = ""                         # '' | provider-advertised effort
    # #383: the agent's pinned sub-agent scope ('' = sub-agent: auto).
    subagent_model: str = ""
    notify_on_success: bool = False
    enabled: bool = True
    # #1342: the spend dial's token ceiling for every fire of this
    # schedule. 0 (the default) = unset - the fires run byte-identically
    # to today. A negative value is refused: a fire cannot be born dead.
    token_ceiling: int = 0


# ---- #1182: the run event hub's WebSocket surface -------------------------
# One endpoint on both listeners. The primary (8765) is loopback-trusted
# like today's HTTP; the LAN listener (8766) demands the pairing token in
# the handshake query, resolved through the SAME session resolver and
# exact-origin gate as the M11 image `?token=` channel. The socket is a
# LIVE-TAIL mirror only: a client that missed events while disconnected
# catches up from the tape buffer over REST (never replayed here).
#
# Auth lives in the route, not the http middleware: a websocket scope is
# not an http request, so BaseHTTPMiddleware never sees it. The handshake
# rules are applied by hand, mirroring the middleware's LAN branch.

@app.websocket("/ws")
async def ws_run_events(websocket: WebSocket):
    from fastapi import WebSocketDisconnect
    from starlette.websockets import WebSocketState

    from backend.agent import hub as hub_mod

    scope = websocket.scope
    # The token rides the query on BOTH listeners: a browser WebSocket
    # cannot set custom headers, exactly like the M11 <img> channel.
    # Read straight off the scope - a declared parameter would make
    # FastAPI demand it as a REQUIRED query field on every handshake.
    presented = (websocket.query_params.get("token") or "").strip()
    on_lan = bool(scope.get("yaah.lan_listener"))

    # Exact-origin gate FIRST, on BOTH listeners (#788 lesson, same order
    # as the http middleware): resolving stamps last_seen, and presence
    # must only move for handshakes that pass the origin gate. An Origin
    # header means a BROWSER page - a WebSocket handshake is not subject
    # to CORS, so without this check any page could open a socket to
    # 127.0.0.1:8765 and tail the run events. No Origin is a non-browser
    # caller (the desktop webview, tests): allowed, like the install
    # route's long-standing rule. The ASGI scheme is ws/wss; browsers
    # send http/https - convert before comparing (same host and port).
    origin = (websocket.headers.get("origin") or "").strip()
    if origin:
        host = (websocket.headers.get("host") or "").strip().lower()
        scheme = scope.get("scheme") or "ws"
        if scheme == "wss":
            scheme = "https"
        elif scheme == "ws":
            scheme = "http"
        # The accepted set: the connection's OWN origin (a same-origin
        # page - the LAN-served UI, the dev page, a test client) plus the
        # known UI origins (#1182 review round 4: the Tauri webview
        # connects to the loopback sidecar by absolute origin, so its
        # Origin header is http(s)://tauri.localhost while the socket
        # host is 127.0.0.1:8765 - a same-host comparison alone refused
        # the real UI). _UI_ORIGINS is the exact-set posture of #788:
        # no host pattern, no port drift.
        own_origin = f"{scheme}://{host}"
        if origin.lower() not in _UI_ORIGINS | {own_origin}:
            await websocket.close(code=1008)
            return

    # Credential gate (#1182 review, Critical): the packaged sidecar can
    # bind 0.0.0.0, so loopback-trust must be PROVEN per connection, not
    # assumed from the port. On the LAN listener every handshake pairs
    # through the same session resolver as the M11 image channel. On the
    # primary listener a non-loopback client carries the host passphrase
    # (the query form - a browser WebSocket cannot set headers) exactly
    # like the http middleware's remote branch; a host with no passphrase
    # set refuses remote sockets.
    lan_session = None
    if on_lan:
        from backend.agent import lan_host

        lan_session = lan_host.resolve_session(presented)
        if lan_session is None:
            await websocket.close(code=1008)
            return
    else:
        from backend.agent.config import load_config

        client_host = (websocket.client.host if websocket.client else "") or ""
        if not _is_loopback_client(client_host):
            expected = (
                os.environ.get("YAAH_PASSPHRASE")
                or (load_config().get("remote") or {}).get("passphrase")
                or ""
            )
            if not expected or presented != expected:
                await websocket.close(code=1008)
                return

    await websocket.accept()

    # ONE session object per socket, shared by every conversation this
    # client subscribes to: a send failure drops the whole socket's
    # registrations at once (the client reconnects and re-subscribes),
    # and the revocation check below revalidates through it.
    async def _send(payload: str) -> None:
        await websocket.send_text(payload)

    # #1182 review round 2: the session carries a close callable so the
    # hub can close a socket whose send failed or timed out - a
    # registration-less but still-open socket would sit connected and
    # receive nothing. websocket.close() is safe to call after a
    # disconnect (it no-ops on an already-closed state).
    async def _close() -> None:
        await websocket.close()

    session = {
        "send": _send,
        "close": _close,
        "loop": asyncio.get_running_loop(),
    }
    # A LAN socket carries its pairing token so an already-open socket
    # loses its feed the moment its session is revoked (#1182 review).
    # A primary-listener socket has no session to revalidate.
    token_for_auth = (lan_session or {}).get("token", "") if on_lan else ""
    # Register the session against its token so a revocation cuts this
    # open socket immediately - the hub trips the delivery gate and
    # closes it, with no further frame from the client needed (#1182
    # review). Unregistered when the socket dies (the finally below).
    if on_lan and token_for_auth:
        from backend.agent import lan_host as _lan_host_mod

        _lan_host_mod.register_socket_sessions(token_for_auth, session)

    def _session_still_valid() -> bool:
        if not on_lan:
            return True
        from backend.agent import lan_host

        # resolve_session REFRESHES last_seen; a revalidation must only
        # move presence for a socket that stays open, so check the token
        # against the live session map WITHOUT stamping.
        with lan_host._lock:  # noqa: SLF001 - same module family
            return token_for_auth in lan_host._sessions

    # Conversations this socket is registered under (the route's own
    # bookkeeping; the hub's drop_session is the socket-wide cleanup).
    # #1203: int ids AND owner-qualified remote keys share the set.
    subbed: set = set()

    def _subscribe(conv_id) -> None:
        if not _session_still_valid():
            raise PermissionError("session revoked")
        hub_mod.subscribe(conv_id, session)
        subbed.add(conv_id)

    def _unsubscribe(conv_id) -> None:
        hub_mod.unsubscribe(conv_id, session)
        subbed.discard(conv_id)

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                frame = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(frame, dict):
                continue
            kind = frame.get("type")
            # #1203 (ADR-0036): the subscribe/unsubscribe id is an int
            # conversation id OR an owner-qualified remote key
            # ("remote:<owner>:<conv>") - the hub's key namespace. A bare
            # or malformed id is dropped (conv_id = 0), as before.
            raw_id = frame.get("conversation_id")
            if isinstance(raw_id, str) and hub_mod.is_remote_hub_key(raw_id):
                conv_id: object = raw_id
            else:
                try:
                    conv_id = int(raw_id or 0)
                except (TypeError, ValueError):
                    conv_id = 0
            valid = (isinstance(conv_id, str) or conv_id > 0)
            if kind == "subscribe" and valid:
                # A revoked session must not gain new subscriptions, and
                # an open socket of a revoked session is closed here -
                # revocation cuts an already-open feed immediately
                # (#1182 review; the http surface promises this cutoff).
                if not _session_still_valid():
                    await websocket.close(code=1008)
                    break
                _subscribe(conv_id)
                # Ack so the client (and the test suite) has a definite
                # signal the subscription landed - the socket is a fire-
                # and-forget feed otherwise.
                # #1182 review round 10 (CodeRabbit, gap 1): the ack
                # carries the conversation's tape cursor - the last
                # event the tape holds for it. A client that missed the
                # live tail (socket down, page reloaded) seeds its
                # catch-up offset from this instead of guessing 0, so
                # its first reconnect drain resumes from exactly what
                # the backend already recorded.
                # #1182 review round 14 (CodeRabbit, "Keep tape sequence
                # IDs scoped to a backend instance"): the ack also
                # carries the backend epoch - a client whose watermark
                # came from a DIFFERENT instance (a restart: sequences
                # start at 0 again) resets both cursors here instead of
                # discarding the new run's frames.
                await websocket.send_text(json.dumps(
                    {"type": "subscribed", "conversation_id": conv_id,
                     "tape_cursor": hub_mod.tape_cursor(conv_id),
                     "epoch": hub_mod.BACKEND_EPOCH}))
            elif kind == "unsubscribe" and valid:
                _unsubscribe(conv_id)
                await websocket.send_text(json.dumps(
                    {"type": "unsubscribed", "conversation_id": conv_id}))
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001 - any transport failure ends the socket
        if websocket.client_state is not WebSocketState.DISCONNECTED:
            try:
                await websocket.close()
            except Exception:  # noqa: BLE001
                pass
    finally:
        # Socket-level cleanup: the session is dropped from EVERY
        # conversation registration it ever held (not just the ones this
        # coroutine tracked - a send-failure race can leave registrations
        # behind), so a dead socket never receives another frame.
        hub_mod.drop_session(session)
        if on_lan and token_for_auth:
            from backend.agent import lan_host as _lan_host_mod

            _lan_host_mod.unregister_socket_sessions(
                token_for_auth, session)


@app.get("/api/agents/tape")
async def api_agents_tape(conversation_id: int, after: int = 0, mode_only: bool = False,
                          access_mode: str | None = None):
    """Live UI-stream events of the agent run currently executing in this
    conversation, for the open chat's telemetry tape. `after` resumes a
    poll without re-fetching events the client already has.

    #1101 round 2: the poll doubles as the access-mode acknowledgment
    channel. The client passes the mode its indicator shows; while a mode
    change is pending, the gate holds until every connected client (the
    conversations with in-flight tool calls) has polled with the new
    mode. `pending_mode` in the response tells a client whose poll raced
    the save that a change is in flight and what to expect."""
    # An acknowledged live subscription needs the mode handshake only.
    result = {} if mode_only else scheduler_mod.tape_snapshot(conversation_id, after)
    if access_mode:
        from backend.agent.loop import ack_access_mode

        ack_access_mode(conversation_id, access_mode)
    from backend.agent.loop import _pending_mode_changes

    rec = _pending_mode_changes.get(0)
    if rec is not None:
        # Round 3 (CodeRabbit): the frontend reads `pendingMode` (the api()
        # helper returns the parsed JSON verbatim - no key translation), so
        # ship both spellings: the snake_case key stays the documented one,
        # the camelCase key is what the tape poll's fast-apply reads.
        result["pending_mode"] = rec["mode"]
        result["pendingMode"] = rec["mode"]
    return result


@app.get("/api/agents")
async def api_agents():
    """All agents (or one workspace's), each with its standing instructions
    and live run state (last_status drives the failure/success toasts)."""
    views = []
    for a in await db_list_agents():
        views.append(await _agent_view(a))
    rc, rb = scheduler_mod.get_retry_settings()
    return {"agents": views, "retry": {"retry_count": rc, "retry_backoff_minutes": rb}}


_RETIRED_AGENT_FIELDS = frozenset({
    "approval_policy", "say_mode", "memory_enabled", "allow_ask_user",
    "retention",
})


def _retired_field_errors(exc) -> list[str]:
    """#1139 review round: the retired agent knobs (approval_policy,
    say_mode, memory_enabled, allow_ask_user, retention) are gone from
    AgentBody, so extra="forbid" rejects a body still sending one. Those
    rejections surface as a 400 (the issue's contract), not FastAPI's
    default 422 - any OTHER validation error keeps its 422."""
    from fastapi.exceptions import RequestValidationError

    if isinstance(exc, RequestValidationError):
        # FastAPI-shaped errors: ("body", "<field>", ...)
        locs = [err.get("loc") or () for err in exc.errors()]
    else:
        # Raw pydantic ValidationError (direct model_validate): ("<field>",)
        locs = [err.get("loc") or () for err in exc.errors()]
    out = []
    for loc in locs:
        field = loc[-1] if len(loc) >= 2 and loc[0] == "body" else (loc[0] if loc else None)
        if field is not None and str(field) in _RETIRED_AGENT_FIELDS:
            out.append(str(field))
    return out


def _malformed_body_validation_error():
    """#1139 review round: the agent routes parse the body by hand
    (request.json()), which raises JSONDecodeError instead of FastAPI's
    auto-parse 422. A malformed or empty body must keep that 422 - the
    same shape FastAPI produced before the manual parse."""
    from fastapi.exceptions import RequestValidationError

    return RequestValidationError([
        {
            "type": "json_invalid",
            "loc": ("body",),
            "msg": "JSON decode error",
            "input": None,
            "ctx": {"error": "Invalid JSON"},
        }
    ])


@app.post("/api/agents")
async def api_agents_add(request: Request):
    """Create an agent + its pinned chat (chat_type='agent'). The first
    fire is never immediate: it lands after the first interval / at the
    next clock slot."""
    from fastapi.exceptions import RequestValidationError
    from pydantic import ValidationError

    try:
        body = AgentBody.model_validate(await request.json())
    except (RequestValidationError, ValidationError) as exc:
        retired = _retired_field_errors(exc)
        if retired:
            raise HTTPException(
                status_code=400,
                detail=f"retired field(s) no longer accepted: "
                       f"{', '.join(sorted(retired))}",
            )
        if isinstance(exc, ValidationError):
            exc = RequestValidationError(exc.errors())
        raise exc
    except json.JSONDecodeError:
        # #1139 review round: manual request.json() raises instead of the
        # auto-parse 422 - malformed/empty bodies keep the 422.
        raise _malformed_body_validation_error()
    from backend.agent.loop import agent_is_running

    if not body.name.strip():
        raise HTTPException(status_code=400, detail="name is required")
    if not body.prompt.strip():
        raise HTTPException(status_code=400, detail="prompt is required")
    # #1342: the ceiling is rejected at set time - a fire cannot be born
    # dead (a ceiling of 0 or below refuses every call before it starts).
    if body.token_ceiling < 0:
        raise HTTPException(
            status_code=400,
            detail="token_ceiling must be positive (0 = unset)",
        )
    # #1139: the retired knobs are rejected by extra="forbid" at the parse
    # above (mapped to a 400); the stored columns keep their schema
    # defaults (dead data).
    stype, spec = scheduler_mod.normalize_schedule(body.schedule_type, body.schedule_spec or {})
    # Direct world (#361): the pinned chat has no branch of its own - it runs
    # in the workspace tree.
    conv_id = await create_conversation(
        title=body.name.strip(),
        workspace=body.workspace or None,
        chat_type="agent",
    )
    record = await db_create_agent({
        "id": _new_agent_id(),
        "workspace": body.workspace,
        "name": body.name.strip(),
        "prompt": body.prompt.strip(),
        "schedule_type": stype,
        "schedule_spec": spec,
        # #132: qualify a bare id — the agent's row must be self-describing
        # too (scheduler fires resolve through the same bare branch).
        "model": qualify_model_scope(body.model.strip()),
        "effort": body.effort.strip(),
        # #383: the pinned sub-agent scope, same complete-or-empty rule.
        "subagent_model": qualify_model_scope(body.subagent_model.strip()),
        "notify_on_success": int(body.notify_on_success),
        "enabled": int(body.enabled),
        # #1342: the ceiling rides the fire definition (durable per
        # ADR-0019's service shape) - every fire of the schedule carries it.
        "token_ceiling": int(body.token_ceiling),
        "conversation_id": conv_id,
        "next_fire_at": scheduler_mod.compute_next_fire(stype, spec).isoformat(timespec="seconds"),
    })
    await scheduler_mod.ensure_scheduled()
    return await _agent_view(record)


class AgentModelEffort(BaseModel):
    """#51/#76 write-through body: the pinned chat's header selectors."""
    model: str = ""
    effort: str = ""
    # #383: the sub-agent picker in the same bar writes its scope here.
    subagent_model: str = ""


@app.patch("/api/agents/{agent_id}/model-effort")
async def api_agents_model_effort(agent_id: str, body: AgentModelEffort):
    """#51/#76: the header selectors of an agent-pinned chat write through
    to the owning agent's model/effort — the chat can never silently
    diverge from the agent that owns it. A targeted field patch, NOT the
    full-record replace (which would recompute next_fire from now); a live
    run refuses, matching the move-chat contract."""
    from backend.agent.loop import agent_is_running

    existing = await db_get_agent(agent_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="agent not found")
    conv_id = existing.get("conversation_id")
    if conv_id and agent_is_running(conv_id):
        raise HTTPException(
            status_code=409,
            detail="the agent is running — stop it before changing its model/effort/sub-agent scope",
        )
    record = await db_update_agent(
        agent_id,
        {
            # #132: qualify a bare id at the write-through path too.
            "model": qualify_model_scope(body.model.strip()),
            "effort": body.effort.strip(),
            # #383: the sub-agent scope qualifies the same way.
            "subagent_model": qualify_model_scope(body.subagent_model.strip()),
        },
    )
    return await _agent_view(record)


@app.patch("/api/agents/{agent_id}")
async def api_agents_update(agent_id: str, request: Request):
    """Replace the agent’s definition (the dialogue edits the whole record).
    A schedule edit recomputes next_fire from now — never immediately."""
    from backend.agent.loop import agent_is_running
    from fastapi.exceptions import RequestValidationError
    from pydantic import ValidationError

    try:
        body = AgentBody.model_validate(await request.json())
    except (RequestValidationError, ValidationError) as exc:
        retired = _retired_field_errors(exc)
        if retired:
            raise HTTPException(
                status_code=400,
                detail=f"retired field(s) no longer accepted: "
                       f"{', '.join(sorted(retired))}",
            )
        if isinstance(exc, ValidationError):
            exc = RequestValidationError(exc.errors())
        raise exc
    except json.JSONDecodeError:
        # #1139 review round: manual request.json() raises instead of the
        # auto-parse 422 - malformed/empty bodies keep the 422.
        raise _malformed_body_validation_error()

    existing = await db_get_agent(agent_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="agent not found")
    # #1378 review (race round 2): the run marker captured at entry -- a
    # fire that stamps a marker DURING this handler's life (its fire_agent
    # awaits interleave with this coroutine at every await point) is the
    # settlement that owns the row's slot; the idle recompute below must
    # not run against it. updated_at (the old epoch) has second resolution
    # and cannot see a same-second fire; the marker can.
    marker_at_entry = scheduler_mod.run_marker(agent_id)
    # #1426: the schedule slot captured at entry. A fire that stamps AND
    # settles inside this handler's awaits is invisible to the marker check
    # (its stamp returns to None); the slot's own movement is the second,
    # independent signal the post-write recovery checks.
    slot_at_entry = existing.get("next_fire_at")
    # #1139: the retired knobs are rejected by extra="forbid" at the parse
    # above (mapped to a 400); a full-record replace leaves their stored
    # (dead) columns untouched.
    stype, spec = scheduler_mod.normalize_schedule(body.schedule_type, body.schedule_spec or {})
    # #1342: same set-time rejection as the create path.
    if body.token_ceiling < 0:
        raise HTTPException(
            status_code=400,
            detail="token_ceiling must be positive (0 = unset)",
        )
    # #1378: while the agent's chat is mid-run, the busy fire's parked slot
    # owns next_fire_at (fire_agent postpones it ~60s out; the settle path's
    # _ensure_future_slot rolls it forward). An edit/pause must not rewrite
    # it -- the recompute would erase the postpone and hand a paused agent a
    # fresh future slot it never set. Idle agents keep the recompute: a
    # schedule edit restarts the clock from now (never immediate).
    conv_id = existing.get("conversation_id")
    fields = {
        "workspace": body.workspace,
        "name": body.name.strip(),
        "prompt": body.prompt.strip(),
        "schedule_type": stype,
        "schedule_spec": spec,
        # #132: qualify a bare id (full-record replace write path).
        "model": qualify_model_scope(body.model.strip()),
        "effort": body.effort.strip(),
        # #383: same rule on the full-record replace path.
        "subagent_model": qualify_model_scope(body.subagent_model.strip()),
        "notify_on_success": int(body.notify_on_success),
        "enabled": int(body.enabled),
        # #1342: the ceiling rides the fire definition on the replace path
        # too (the dialogue edits the whole record).
        "token_ceiling": int(body.token_ceiling),
    }
    # #1378 review (race round 2): the busy decision is re-checked at the
    # write site. The claim can release between the entry read and the write
    # (the bot's race: the handler saw busy, stashed the edit, then the run
    # released its claim and the handler's write landed as an IDLE one).
    busy = bool(conv_id and agent_is_running(conv_id))
    marker_now = scheduler_mod.run_marker(agent_id)
    fire_owns_row = marker_now is not None and marker_now != marker_at_entry
    # The stash records whenever a fire owns the row's settlement OR the
    # chat is busy -- including a marker that was ALREADY present at entry
    # (the handler entered while a fire was in flight and the fire is still
    # running: the classic busy-edit shape, now keyed on the marker so a
    # same-second claim release cannot hide it from the epoch-less check).
    if (stype, spec) != (
        existing.get("schedule_type") or "interval",
        existing.get("schedule_spec") or "{}",
    ) and (busy or marker_now is not None):
        # #1378 review: a schedule edit that landed mid-run keeps the busy
        # postpone's next_fire_at untouched, but the retained slot belongs
        # to the OLD schedule. Record the edit so settlement's
        # _ensure_future_slot applies it even while the slot is still
        # future (rename-only edits keep the old slot, as intended).
        scheduler_mod.record_busy_schedule_edit(agent_id, stype, spec)
    # #1378 review (race round 2): the recompute runs only while NO fire
    # owns the row's settlement (no run marker at all). A marker present at
    # entry (a fire in flight) or stamped during the handler's awaits means
    # the fire's park/settle chain owns the slot -- the post-write check and
    # settlement apply the edited schedule from there.
    if not busy and marker_now is None:
        # A schedule edit restarts the clock from now (never immediate).
        # #1378 review (race round 2): the recompute runs only while NO fire
        # owns the row's settlement. A fire that stamped its marker DURING
        # this handler's awaits makes the recompute stale -- the post-write
        # check below skips the retry-state clear and the fire's settlement
        # owns the slot from there.
        fields["next_fire_at"] = scheduler_mod.compute_next_fire(
            stype, spec
        ).isoformat(timespec="seconds")
        scheduler_mod.clear_busy_schedule_edit(agent_id)
    record = await db_update_agent(agent_id, fields)
    if record["name"] != existing["name"] and existing.get("conversation_id"):
        # Keep the pinned chat's title in sync with the agent name.
        # #1466 review: the agent name is user-set too - stamp ownership so
        # the sync'd title survives any later auto-title pass.
        await update_conversation(
            existing["conversation_id"], title=record["name"], manual_title=True
        )
    # #1378 review (race round): settlement raced this PATCH -- the row's
    # epoch moved between the entry read and this write. Settlement's roll
    # may have landed BEFORE the write above (the stale write would then
    # re-time the row from the schedule this read saw, losing an edit that
    # landed mid-handler). Re-read and, while the agent is idle, recompute
    # from the FRESH stored schedule so the latest edit wins; while busy,
    # the settle path (CAS-guarded roll) owns the slot.
    # #1378 review (race round 2): a fire stamped its marker DURING this
    # handler's life (the claim released and re-claimed within the handler's
    # awaits, or a fire started after the entry read). The handler's idle
    # recompute above is now stale: the fire's fire_agent parks the slot and
    # its settlement applies the stored schedule. Undo the stale parts:
    # restore the stash this handler may have dropped with its idle clear,
    # and skip the recompute + retry-state clear (the fire owns them).
    fresh = await db_get_agent(agent_id)
    marker_now = scheduler_mod.run_marker(agent_id)
    # #1426: the slot's own movement is the second signal. A fire that
    # stamped AND settled inside this handler's awaits returns the marker
    # to None -- marker_now == marker_at_entry, and the marker check alone
    # cannot see it. The fire's park write moves next_fire_at away from
    # what this handler's entry read saw (and, with #1426's CAS-guarded
    # park, never over the handler's own idle recompute -- a CAS abort
    # leaves the slot AT the handler's recompute, so the movement check
    # below stays quiet and the recompute wins, which is correct).
    slot_now = (fresh or {}).get("next_fire_at")
    # #1426 review (marker-owning settle): the movement signal counts ONLY
    # when NO marker is up. A marker present NOW is a fire's settlement in
    # progress (it stamped during this handler's awaits, or entered before
    # it): its retry-park write (`_patch(next_fire_at=retry_at)`) commits
    # BEFORE `clear_run_marker` runs, so a rename-only PATCH reading the
    # row in that await window sees the moved retry slot with
    # marker_now == marker_at_entry -- fire_moved_slot alone would let the
    # handler's recovery replace the retry slot with the regular schedule
    # slot (losing the retry, keeping _retry_state). With marker_now up,
    # the fire's settle path owns the slot from here; the marker-changed
    # signal below stays unchanged.
    fire_moved_slot = slot_now != slot_at_entry and marker_now is None
    fire_mid_handler = (
        marker_now is not None and marker_now != marker_at_entry
    )
    if fire_mid_handler:
        stype_e = existing.get("schedule_type") or "interval"
        spec_e = existing.get("schedule_spec") or "{}"
        if (stype, spec) != (stype_e, spec_e):
            # This handler's edit is live: re-record it so the fire's
            # settlement applies it (the idle clear above may have dropped
            # it, and a fire that started before the handler's write never
            # saw a stash).
            scheduler_mod.record_busy_schedule_edit(agent_id, stype, spec)
    elif (
        fresh is not None
        and (marker_now != marker_at_entry or fire_moved_slot)
        and not (conv_id and agent_is_running(conv_id))
    ):
        # No fire owns the row now, but the row moved during the handler
        # (a fire stamped AND settled within it, or a fire that only
        # parked: its marker is gone but its slot write is visible). The
        # settle's roll already applied the stored schedule -- recompute
        # from the FRESH row so this handler's write cannot re-time it
        # from the stale one.
        stype_f = fresh.get("schedule_type") or "interval"
        spec_f = fresh.get("schedule_spec") or "{}"
        # #1426 review (recovery race): the write is conditional on the
        # observed row -- an idle PATCH moves next_fire_at itself, so
        # recovery can fire with no fire at all, and a SECOND concurrent
        # PATCH committing a different schedule between this re-read and
        # the write below would get this handler's old-cadence slot landed
        # under its newer schedule. The WHERE clause compares the slot AND
        # the schedule this read saw; a concurrent edit lands first and
        # this write is a no-op (it owns the row from there).
        landed = await cas_next_fire_if(
            agent_id, slot_now, stype_f, spec_f,
            scheduler_mod.compute_next_fire(stype_f, spec_f).isoformat(
                timespec="seconds"
            ),
        )
        if landed:
            record = await db_get_agent(agent_id) or record
    # A schedule edit invalidates any parked retry state: the state's
    # scheduled_next belongs to the OLD schedule, and its presence would
    # make the next due tick re-enter as a retry (is_retry=True) and write
    # the old parked slot back over the edited next_fire_at. Cleared only
    # while the agent is idle -- settlement treats missing state as a
    # reason to skip that run's retry, so an active run keeps its
    # bookkeeping.
    if not (conv_id and agent_is_running(conv_id)) and marker_now is None:
        # #1378 review (race round 2): the idle cleanup runs only while NO
        # fire owns the row's settlement. clear_retry_state also drops the
        # busy-edit stash -- clearing it here while a fire's marker is up
        # (the bot's race: the claim released mid-handler, the fire has not
        # settled yet) would lose the edit before settlement applies it.
        # The fire's own settle path pops its retry state and stash.
        # #1408 review: durable twin - a parked retry's row metadata goes
        # with it, so an idle cleanup never leaves a stale retry_meta.
        await scheduler_mod.clear_retry_state_durable(agent_id)
    if existing.get("enabled") and not record.get("enabled"):
        # Pausing a mid-run agent stops that run too: the user unchecking
        # "enabled" expects the agent to go quiet now, not after the current
        # turn winds down (the run settles through its normal cancel path).
        if conv_id and agent_is_running(conv_id):
            scheduler_mod.cancel_agent_run(conv_id)
        # Clear on EVERY pause: during backoff no run is active, yet the
        # parked state would otherwise carry its stale attempt budget into
        # the resumed schedule.
        # #1408 review: durable twin - the deliberate pause reset drops the
        # row's parked-retry metadata too, so a paused agent never fires a
        # boot notification for a retry that was deliberately cleared.
        await scheduler_mod.clear_retry_state_durable(agent_id)
    await scheduler_mod.ensure_scheduled()
    return await _agent_view(record)


@app.delete("/api/agents/{agent_id}")
async def api_agents_remove(agent_id: str):
    """Delete an agent. Per spec the pinned chat goes too (the UI confirms
    first); no client ever asks to keep the transcript."""
    from backend.agent.loop import agent_is_running

    existing = await db_get_agent(agent_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="agent not found")
    conv_id = existing.get("conversation_id")
    # #1389 (review round): a held remote-edit lease must block the WHOLE
    # delete, so the lease check and both deletes share ONE transaction -
    # the refusal happens at the removal boundary, before any agent row or
    # scheduler state is touched. #1397 made that transaction REAL: the
    # route holds one open connection with a BEGIN IMMEDIATE write lock
    # across both deletes, so a lease granted between the route's
    # pre-check and delete_conversation's inner check rolls the agent-row
    # delete back too - no orphaned conversation, no retry-DELETE that
    # 404s, no route-level cleanup gap. The error mapping lives OUTSIDE
    # the transaction: open_db rolls back and re-raises on any exception,
    # so a raw RemoteProtocolError escaping the with-block would bypass
    # _remote_protocol_error and surface as a bare 500 (the exact pre-#1389
    # failure shape). Retry-state clearing follows the COMMIT, not the
    # agent row: a lease refusal raises BEFORE any delete and deliberately
    # PRESERVES the parked retry state (#1389), and a raised delete ROLLS
    # BOTH ROWS BACK (#1397) so the agent row survives the rollback and its
    # retry state must survive too - only a committed delete clears it
    # (#1363), because a leftover entry after a successful delete would
    # make a later due tick treat the retry as a fresh fire.
    _delete_committed = False
    try:
        async with open_db() as db:
            if conv_id:
                await assert_no_active_remote_edit_lease(db, conv_id)
            # Delete behaves like pause-plus-remove (#1363): ask an
            # in-flight run to stop BEFORE its conversation row is deleted
            # under it, and drop any parked retry state so a scheduled
            # retry can't resurrect the agent (clear_retry_state's own
            # docstring promises delete clears it).
            if conv_id and agent_is_running(conv_id):
                scheduler_mod.cancel_agent_run(conv_id)
            # One write lock across BOTH deletes (#1397): aiosqlite defaults
            # to isolation_level=None (autocommit), so each statement
            # commits on its own - without this BEGIN, the agent row's
            # DELETE would be durably gone before delete_conversation's
            # inner lease check ever ran, and a mid-handler lease refusal
            # would orphan the conversation behind a correct-looking 423.
            # BEGIN IMMEDIATE takes the write lock up front; delete_agent
            # and delete_conversation run on this SAME connection and
            # commit nothing themselves - one commit at the end of the
            # block is the single point of durability for BOTH deletes,
            # and open_db rolls BOTH back on any exception.
            await db.execute("BEGIN IMMEDIATE")
            await db_delete_agent(agent_id, db=db)
            if conv_id:
                await delete_conversation(conv_id, db=db)
            # Commit before the in-process purge (#1361): the purge must
            # never run for rows a later failure rolls back, and the
            # commit is the point where both deletes become durable
            # together.
            await db.commit()
            if conv_id:
                from backend.agent.loop import purge_conversation_state

                purge_conversation_state(conv_id)
        # Committed: the agent row is durably gone, so clear the parked
        # retry state on every exit path where the delete landed (#1363).
        _delete_committed = True
    except RemoteProtocolError as error:
        # The transaction has unwound and rolled back (nothing deleted, no
        # scheduler state touched); map the refusal to 423 lease_held now.
        raise _remote_protocol_error(error)
    finally:
        # Clear only on a COMMITTED delete: a lease refusal raises BEFORE
        # any delete and deliberately PRESERVES the parked retry state,
        # and a raised delete ROLLS BOTH ROWS BACK (#1397) - the agent row
        # survives the rollback, so clearing retry state on a rolled-back
        # delete would silently strip the schedule of an agent whose row
        # is still there. A later DELETE (once the fault clears) completes
        # normally.
        if _delete_committed:
            # #1408 review: durable twin - the deleted agent's parked-retry
            # metadata goes with it.
            await scheduler_mod.clear_retry_state_durable(agent_id)
    return {"ok": True}


@app.post("/api/agents/{agent_id}/run")
async def api_agents_run(agent_id: str, one_shot: bool = False):
    """Run an agent right now ("Run now" covers testing; the regular
    schedule advances from this fire).

    one_shot=true (#199): a deliberate single run of a paused or enabled
    agent that NEVER advances (or resurrects) next_fire_at — the schedule
    is only moved by due ticks and by the resume path. A paused agent
    stays paused. #1382: a busy agent no longer refuses — the run is
    queued (202 {ok, queued}) and the drain tick starts it when the chat
    goes idle; the one-shot posture still never re-times next_fire_at."""
    agent = await db_get_agent(agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="agent not found")
    # #1376 review round 4: a mid-race claim refusal that lands past
    # fire_agent's bounded verdict window still reaches this POST --
    # fire_agent waits LATE_CLAIM_WAIT more on the settle's late signal,
    # so a one-shot answers 202 {ok, busy} instead of a silent
    # {"ok": true}. A refusal later than that stays row-visible
    # (busy_missed / lease_missed).
    outcome = await scheduler_mod.fire_agent(agent, one_shot=one_shot)
    if outcome == "gone":
        raise HTTPException(status_code=409, detail="agent chat was deleted")
    if outcome == "disabled":
        raise HTTPException(status_code=409, detail="agent is disabled (resume it to run)")
    if outcome == "busy":
        # #1382: busy is no longer a refusal — append the durable queue
        # row (source 'manual', a fresh uuid source_id) and answer 202
        # {ok, queued}. The drain runs it when the chat goes idle; two
        # presses queue two fires (each carries its own uuid), and the
        # backlog rule (newest drains, older superseded) keeps that honest.
        from datetime import datetime
        from fastapi.responses import JSONResponse
        import uuid

        slot_ts = datetime.now().isoformat(timespec="seconds")
        # #1382 review: the requested one_shot mode rides the row (a
        # drained manual run keeps its #199 posture), and a None result
        # means the insert failed - report the error instead of telling
        # the user a lost run is queued.
        row = await db_enqueue_fire(
            agent_id, "manual", f"manual:{agent_id}:{uuid.uuid4().hex}",
            slot_ts, one_shot=one_shot,
        )
        if row is None:
            raise HTTPException(
                status_code=500,
                detail="the run could not be queued - the queue write failed",
            )
        # #1382 review round 4 (owed demand, thread PRRT_kwDOUUYFh88AAAABMUT5kA):
        # the 202 promise must match what the drain actually does. Round 5
        # (owed demand, thread PRRT_kwDOUUYFh87LDdAU): the drain now CLAIMS
        # a paused agent's queued one-shot (fire_agent's one_shot posture
        # starts it while the agent stays paused, without resuming it or
        # touching next_fire_at), so the paused one-shot detail promises
        # the run while paused - not the old "after the resume". Scheduled
        # rows on a paused agent still wait for the resume (never refused).
        paused = not agent.get("enabled")
        if paused and one_shot:
            detail = (
                "agent is paused; the run is queued — it starts while "
                "the agent stays paused"
            )
        elif paused:
            detail = (
                "agent is paused; the run is queued — it starts after "
                "the agent is resumed"
            )
        else:
            detail = (
                "agent chat is mid-turn; the run is queued — it starts "
                "when the turn finishes"
            )
        return JSONResponse(
            status_code=202,
            content={"ok": True, "queued": True, "detail": detail}
        )
    return {"ok": True}


class InstructionBody(BaseModel):
    content: str


@app.post("/api/agents/{agent_id}/instructions")
async def api_instruction_add(agent_id: str, body: InstructionBody):
    """Standing instructions: typed messages in an agent chat land here —
    they never trigger a run; they ride along at every fire."""
    if await db_get_agent(agent_id) is None:
        raise HTTPException(status_code=404, detail="agent not found")
    content = body.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="content is required")
    row = await add_instruction(agent_id, content)
    return row


class InstructionUpdate(BaseModel):
    content: str


@app.patch("/api/agents/{agent_id}/instructions/{instruction_id}")
async def api_instruction_update(agent_id: str, instruction_id: int, body: InstructionUpdate):
    content = body.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="content is required")
    if not await update_instruction(instruction_id, content):
        raise HTTPException(status_code=404, detail="instruction not found")
    return {"ok": True}


@app.delete("/api/agents/{agent_id}/instructions/{instruction_id}")
async def api_instruction_delete(agent_id: str, instruction_id: int):
    if not await delete_instruction(instruction_id):
        raise HTTPException(status_code=404, detail="instruction not found")
    return {"ok": True}


class AgentRetryBody(BaseModel):
    retry_count: int
    retry_backoff_minutes: int


@app.put("/api/agents/retry")
async def api_agents_retry(body: AgentRetryBody):
    """Global retry preference (Settings): failed fires backoff up to N times."""
    scheduler_mod.save_retry_settings(body.retry_count, body.retry_backoff_minutes)
    return {"ok": True, "retry": scheduler_mod.get_retry_settings()}


# ---- Provider / model discovery ----


from backend.agent import loras as loras_mod
from backend.agent import providers


@app.get("/api/providers")
async def api_providers():
    """Available provider presets (local + hosted)."""
    return {
        name: {**preset, "api_key": "***" if preset["needs_api_key"] else ""}
        for name, preset in providers.PRESETS.items()
    }


@app.post("/api/image-provider/probe")
async def api_image_provider_probe(body: dict):
    """Test-connection probe for the Image generation Settings block.

    GETs {api_base}/v1/models on the user-supplied sd-server URL. The
    URL is user-entered, never agent-supplied, so no SSRF hardening is
    required; this is exactly what the browser 'Test' buttons for chat
    providers do from the client side.
    """
    api_base = str((body or {}).get("api_base") or "").strip()
    if not api_base:
        return {"ok": False, "error": "api_base is empty"}
    if not api_base.lower().startswith(("http://", "https://")):
        return {"ok": False, "error": "api_base must start with http:// or https://"}
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            r = await client.get(api_base.rstrip("/") + "/v1/models")
        if r.status_code != 200:
            return {"ok": False, "error": f"HTTP {r.status_code}"}
        return {"ok": True, "models": ["sd-cpp-local"]}
    except (httpx.HTTPError, ValueError) as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


# ---- LoRA catalog (#398) ----


def _schedule_lora_scan(api_base: str) -> None:
    """Fire-and-forget the LoRA scan for one api_base. Called from the
    settings-save path (PUT /api/config): the response returns before the
    scan finishes, and any scan failure is a notice in the catalog, never
    a failed save."""
    async def _runner() -> None:
        try:
            scan = await _run_lora_scan(api_base)
            if scan.get("scanned_at"):
                await asyncio.to_thread(loras_mod.save_scan, api_base, scan)
        except Exception:  # noqa: BLE001 - scan must never break a save
            logging.getLogger(__name__).warning(
                "lora scan failed for %s", api_base, exc_info=True
            )

    asyncio.create_task(_runner())


async def _run_lora_scan(api_base: str) -> dict:
    """The scan itself (indirection exists so tests can stub it)."""
    return await loras_mod.run_scan(api_base)


@app.get("/api/loras")
async def api_loras():
    """The effective LoRA catalog for the configured image provider:
    persisted classifications plus a non-blocking notice pointing at the
    /loras slash command when files came back UNKNOWN."""
    cfg = load_config()
    api_base = str(((cfg.get("image_generation") or {}).get("api_base")) or "").strip()
    if not api_base:
        return {"loras": [], "count": 0, "unknown_count": 0, "notice": None}
    scan = loras_mod.load_scan(api_base)
    files = scan.get("files") or {}
    items = [
        {"path": path, **{k: v for k, v in (info or {}).items()}}
        for path, info in sorted(files.items())
    ]
    unknown = sum(1 for i in items if i.get("class") == "unknown")
    notice = (
        f"{unknown} LoRA{'s' if unknown != 1 else ''} could not be "
        "classified automatically - start a chat and run /loras to "
        "finish setup."
        if unknown
        else None
    )
    return {
        "loras": items,
        "count": len(items),
        "unknown_count": unknown,
        "scanned_at": scan.get("scanned_at"),
        "notice": notice,
    }


class LoraOverride(BaseModel):
    path: str
    cls: Literal["triggered", "triggerless", "img2img_helper", "skip"] = Field(
        alias="class"
    )
    trigger: str | None = None
    img2img_prompt: str | None = None
    multiplier: float | None = None
    notes: str | None = None

    model_config = {"populate_by_name": True}


@app.post("/api/loras/override")
async def api_loras_override(body: LoraOverride):
    """Persist one user-authored KB entry (from the /loras flow), keyed to
    the FILE's SHA256 so a rename or re-download still resolves."""
    api_base = str(((load_config().get("image_generation") or {}).get("api_base")) or "").strip()
    scan = loras_mod.load_scan(api_base) if api_base else {}
    info = (scan.get("files") or {}).get(body.path)
    if not info:
        raise HTTPException(status_code=404, detail="path not in the last scan")
    digest = info.get("sha256")
    if not digest:
        # No hash persisted (file classified on metadata): compute it now.
        lora_dir = scan.get("lora_dir")
        if not lora_dir:
            raise HTTPException(status_code=409, detail="file location unknown; rescan first")
        from backend.agent.loras import sha256_file

        digest = await asyncio.to_thread(sha256_file, _Path(lora_dir) / body.path)
        if not digest:
            raise HTTPException(status_code=409, detail="file could not be hashed")
    entry = {
        "class": body.cls,
        "trigger": body.trigger,
        "img2img_prompt": body.img2img_prompt,
        "multiplier": body.multiplier,
        "notes": body.notes,
        "name": info.get("name"),
    }
    await asyncio.to_thread(loras_mod.save_override, digest, entry)
    # Stamp the hash into the persisted scan for this path: a later KB
    # entry (or this override's removal) can then be consulted on the
    # next scan without rehashing a metadata-classified file.
    if info.get("sha256") != digest:
        info["sha256"] = digest
        await asyncio.to_thread(loras_mod.save_scan, api_base, scan)
    return {"ok": True, "sha256": digest, "entry": entry}


@app.get("/api/models/available")
async def api_available_models():
    """Models offered by every configured provider, queried in parallel.

    Returns {'providers': {name: {models|error}}, 'active_provider',
    'model'}. API keys stay server-side.
    """
    cfg = load_config()
    result = await providers.list_all_models(cfg["providers"])
    result["active_provider"] = cfg["active_provider"]
    result["model"] = cfg["model"]
    return result


# ---- File tree / preview (for the left panel) ----

from pathlib import Path as _Path

from backend.agent import remote as remote_mod
from backend.agent.tools import IGNORED_DIRS, read_file, resolve_path, workspace_root


TREE_DEPTH = 2  # levels returned eagerly; deeper levels load on expand


def _list_dir(dirpath: _Path, root: _Path, depth: int) -> list:
    """One directory's entries, recursing to `depth` more levels. Dirs at the
    cutoff come back with lazy=True (no children) — the UI fetches those on
    expand via /api/files/children. Runs in a worker thread: a synchronous
    walk of a big tree would otherwise freeze the event loop (it did —
    config reads queued behind whole-home-dir walks)."""
    entries = []
    try:
        children = sorted(dirpath.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
    except OSError:
        return entries
    for child in children[:500]:
        if child.name in IGNORED_DIRS or child.name.startswith("."):
            continue
        try:
            rel = child.relative_to(root).as_posix()
        except ValueError:
            rel = str(child)  # outside the workspace (#1450): absolute name
        if child.is_dir():
            if depth > 1:
                entries.append({"name": child.name, "path": rel, "type": "dir", "children": _list_dir(child, root, depth - 1)})
            else:
                entries.append({"name": child.name, "path": rel, "type": "dir", "lazy": True})
        else:
            entries.append({"name": child.name, "path": rel, "type": "file"})
    return entries


@app.get("/api/files")
async def api_file_tree(workspace: str):
    """Workspace file tree, TREE_DEPTH levels eager (lazy beyond).

    While a remote session is active the call is proxied to the host, so
    the FilesPanel transparently shows the host's workspace."""
    host = _workspace_host(workspace)
    if host is not None:
        res = await host.proxy(
            "GET", "/api/files", params={"workspace": _host_ws(host, workspace)}
        )
        return _proxy_result(res)

    root = workspace_root(workspace)
    if not root.exists():
        raise HTTPException(status_code=400, detail="workspace does not exist")
    tree = await asyncio.to_thread(_list_dir, root, root, TREE_DEPTH)
    return {"root": str(root), "tree": tree}


@app.get("/api/files/children")
async def api_file_children(workspace: str, path: str):
    """Children of a single directory (lazy tree expansion). One level;
    nested dirs come back lazy. Proxied like the rest while connected."""
    host = _workspace_host(workspace)
    if host is not None:
        res = await host.proxy(
            "GET",
            "/api/files/children",
            params={"workspace": _host_ws(host, workspace), "path": path},
        )
        return _proxy_result(res)

    root = workspace_root(workspace)
    # #1450: no containment gate - absolute paths browse as-is, relative
    # paths resolve against the workspace root.
    raw = path or ""  # no strip(): valid POSIX names may end in whitespace
    dirpath = (
        _Path(raw).resolve() if os.path.isabs(raw) else (root / raw).resolve()
    )
    entries = await asyncio.to_thread(_list_dir, dirpath, root, 1)
    return {"entries": entries}


class PreviewRequest(BaseModel):
    workspace: str
    path: str
    start_line: int | None = None
    end_line: int | None = None


@app.post("/api/files/preview")
async def api_file_preview(body: PreviewRequest):
    host = _workspace_host(body.workspace)
    if host is not None:
        res = await host.proxy(
            "POST",
            "/api/files/preview",
            json_body={**body.model_dump(), "workspace": _host_ws(host, body.workspace)},
        )
        return _proxy_result(res)
    result = await read_file(
        body.workspace, body.path, start_line=body.start_line, end_line=body.end_line
    )
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@app.get("/api/files/exists")
async def api_file_exists(workspace: str, path: str):
    """Existence probe for chat path linkification (#258).

    True only for an existing FILE (#1450: no containment gate - a path
    outside the workspace is linkable like any other). The probe
    deliberately answers False rather than 400 so a message can't use it
    as an error oracle for missing paths."""
    host = _workspace_host(workspace)
    if host is not None:
        res = await host.proxy(
            "GET",
            "/api/files/exists",
            params={"workspace": _host_ws(host, workspace), "path": path},
        )
        return _proxy_result(res)

    root = workspace_root(workspace)
    # #1450 review: an existing absolute file is linkable even when
    # the workspace directory itself is missing; missing relative
    # targets still answer False (resolution against a missing root
    # never exists).
    target = (root / path).resolve()
    return {"exists": target.is_file()}


@app.delete("/api/files")
async def api_delete_file(workspace: str, path: str):
    """Delete a file from the workspace (file-tree context menu)."""
    host = _workspace_host(workspace)
    if host is not None:
        res = await host.proxy(
            "DELETE",
            "/api/files",
            params={"workspace": _host_ws(host, workspace), "path": path},
        )
        return _proxy_result(res)

    from backend.agent.tools import delete_file

    result = await delete_file(workspace, path)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


def _workspace_host(workspace: str, owner_id: str | None = None):
    """Resolve an explicit remote owner; ordinary paths remain local."""
    ns = remote_mod.parse_ns(workspace)
    if ns is None and owner_id is None:
        return None
    host_id = ns[0] if ns is not None else owner_id
    if ns is not None and remote_mod.get_remote(host_id) is None:
        raise HTTPException(status_code=400, detail="that workspace belongs to a different remote host")
    host = remote_mod.get_remote(host_id)
    if host is None:
        raise HTTPException(status_code=503, detail=f"remote device {host_id} is offline or not connected")
    if owner_id and owner_id != host_id:
        raise HTTPException(status_code=400, detail="workspace owner does not match its namespace")
    return host


def _host_ws(host, workspace: str) -> str:
    """Strip only this host namespace; reject foreign owners."""
    ns = remote_mod.parse_ns(workspace)
    if ns is None:
        return workspace
    hid, path = ns
    if hid != host.host_id:
        raise HTTPException(status_code=400, detail="that workspace belongs to a different remote host")
    return path

def _proxy_result(res):
    """Unwrap a proxied host response; surface host errors as HTTP errors."""
    if res.status_code != 200:
        try:
            detail = res.json().get("detail") or res.text[:200]
        except ValueError:
            detail = res.text[:200]
        raise HTTPException(status_code=res.status_code or 502, detail=detail)
    return res.json()



async def _proxy_or_503(session, method, path, *, detail, **kw):
    """Proxy call with unwrap + error-remap to 503 (httpx errors only).

    HTTPException raised by _proxy_result (non-200 host response) is
    re-raised unchanged; network/transport errors become 503.
    """
    try:
        return _proxy_result(await session.proxy(method, path, **kw))
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail=detail) from exc



# ---- Markdown export ----


@app.get("/api/conversations/{conversation_id}/export")
async def api_export_conversation(conversation_id: int):
    """Export a conversation as a Markdown transcript."""
    conv = await _conv_or_404(conversation_id)
    rows = await get_messages(conversation_id)

    lines = [f"# {conv['title']}", ""]
    for r in rows:
        role = r["role"]
        if role == "tool":
            meta = (r.get("tool_calls") or [{}])[0]
            name = meta.get("name", "tool") if isinstance(meta, dict) else "tool"
            lines += [f"**🔧 tool: {name}**", "", "```json", r["content"], "```", ""]
        elif role == "assistant":
            lines += [f"**🤖 assistant**", "", r["content"] or "", ""]
            # #226/#230: the briefing the voice spoke for this emission, when
            # one was captured (say toggle off ⇒ column empty ⇒ no line here).
            # #230: fallback-derived lines are marked "(auto)" so a reader can
            # attribute the briefing; raw model briefings render verbatim.
            if r.get("say"):
                label = (
                    "Briefing (auto)"
                    if r.get("say_is_fallback")
                    else "Briefing"
                )
                lines += [f"*{label}:* {r['say']}", ""]
            for tc in r.get("tool_calls") or []:
                if isinstance(tc, dict) and tc.get("id") and not tc.get("name"):
                    fn = tc.get("function") or {}
                    try:
                        args = json.dumps(json.loads(fn.get("arguments") or "{}"), indent=2)
                    except json.JSONDecodeError:
                        args = fn.get("arguments", "")
                    lines += [f"**🤖 tool call: {fn.get('name', '?')}**", "", "```json", args, "```", ""]
        else:
            lines += [f"**🧑 user**", "", r["content"], ""]

    from fastapi.responses import Response

    content = "\n".join(lines)
    # #1159: header values are latin-1 on the wire, so the filename must
    # be ASCII: isalnum() is True for CJK/Cyrillic/accented letters, which
    # made the latin-1 encoder raise UnicodeEncodeError (500) before the
    # response was sent. The transcript body keeps full Unicode.
    safe_title = (
        "".join(
            c
            for c in conv["title"]
            if c.isascii() and (c.isalnum() or c in " -_")
        ).strip()
        or "conversation"
    )
    return Response(
        content=content,
        media_type="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="{safe_title}.md"'},
    )


@app.get("/api/config")
async def api_get_config(request: Request):
    from backend.agent import wake as wake_mod
    from backend.agent import lan_host

    cfg = load_config()
    # Voice settings; both API keys are masked like provider keys.
    voice_view = {**(cfg.get("voice") or {})}
    for key in ("cloud_api_key", "tts_api_key"):
        voice_view[key] = "set" if voice_view.get(key) else ""
    # Only reveal whether a key is set — never any part of it
    masked = {
        name: {**p, "api_key": "set" if p.get("api_key") else ""}
        for name, p in cfg["providers"].items()
    }
    return {
        "providers": masked,
        "active_provider": cfg["active_provider"],
        "api_base": cfg["api_base"],
        "api_key": "set" if cfg.get("api_key") else "",
        # #132: the DEFAULT model travels provider-qualified so frontend
        # consumers (the store's draftScope seeding, first-send fallbacks)
        # can never seed a chat with a bare id — a half-scope has no routing
        # provider and drifts to the active_provider of the day later.
        "model": qualify_model_scope(cfg["model"]),
        "max_steps": cfg.get("max_steps"),
        # Reasoning effort (#6): "" = don't send the param to the provider.
        "reasoning_effort": cfg.get("reasoning_effort") or "",
        "last_workspace": cfg.get("last_workspace") or "",
        # Interface scale (CSS zoom): 1.0 = the terminal-grade default ramp.
        "ui_scale": cfg.get("ui_scale", 1.0),
        # Voice settings (voice_view above; keys masked).
        "voice": voice_view,
        # LAN hosting block. The passphrase is stored plaintext by design
        # (same posture as provider keys) and shown only in this app's UI.
        "remote": cfg.get("remote") or {},
        # Windows Sandbox block (Settings toggles sandbox.enabled, #112).
        "sandbox": cfg.get("sandbox") or {},
        # Persistent-memory block (Settings toggles memory.enabled, #169).
        "memory": cfg.get("memory") or {},
        # Windows-MCP master switch (Settings toggles mcp.enabled, #961).
        "mcp": cfg.get("mcp") or {},
        # LAN thin-client hosting (#988): public facts only -- the pairing
        # passphrase and the session rows (device tokens, names, stamps)
        # never enter any config GET. Devices travel via /api/lan/sessions.
        # On a LAN-served page the Connect passphrase is masked when it is
        # the fallback pairing secret (M2): a paired browser must not be
        # able to re-pair itself after a revoke. The desktop Settings view
        # keeps the plaintext (same posture as provider keys).
        "lan_hosting": lan_host.public_block(cfg),
        # Round-2 review S2 (id 4796198683): on a LAN-served page the
        # Connect passphrase is masked ALWAYS, not only when it is the
        # fallback pairing secret - with a dedicated passphrase set, the
        # Connect secret still authenticates peer requests and must not
        # land in a browser. A whitespace-only dedicated value counts as
        # unset (pair() treats it as unset), so no plaintext window there
        # either. The desktop Settings view keeps the plaintext.
        "remote": (
            {**cfg.get("remote", {}), "passphrase": "set"}
            if request.scope.get("yaah.lan_listener")
            and (cfg.get("remote") or {}).get("passphrase")
            else cfg.get("remote") or {}
        ),
        # Per-model context-window overrides (Settings edits these).
        "context_window_overrides": cfg.get("context_window_overrides") or {},
        # Per-model context windows (the per-model Settings editor).
        "model_context": cfg.get("model_context") or {},

        # Per-model step budgets (the per-model Settings editor).
        "model_steps": cfg.get("model_steps") or {},
        # Access mode: ask | plan | full (header control; see
        # PLAN-access-modes.md).
        "access_mode": cfg.get("access_mode", "ask"),
        # Sub-agent routing ("" = inherit the parent's provider).
        # Sub-agent routing (#383): a provider name or complete
        # "provider::model"; "" = inherit the parent's model. Bare values
        # (older configs) qualify against the provider's configured model
        # at resolve time — the #132 back-compat branch.
        "subagent_provider": cfg.get("subagent_provider") or "",
        # Image generation (sd-server): its own Settings block; api_base
        # doubles as the configured flag for tool availability.
        "image_generation": cfg.get("image_generation")
        or {"provider": "sdcpp", "api_base": "", "size": "1024x1024"},
        # Wake bridge (issue #688): the sanitized view — garbage fields
        # never reach the UI; edits sanitize on the way back in.
        "wake": wake_mod.read_wake_config(cfg),
    }


def _normalize_int_map(entries, validator, keep=lambda w: w > 0):
    """Normalize a per-model int map, dropping bad entries.

    validator(entry) should return the validated int, or raise TypeError/
    ValueError for unparseable entries, or None to skip. keep(w) decides
    whether to retain a parsed value (default: w > 0).
    """
    result = {}
    for model_id, entry in entries.items():
        try:
            w = validator(entry)
        except (TypeError, ValueError):
            continue
        if w is not None and keep(w):
            result[str(model_id)] = w
    return result


def merge_block(name: str, updates: dict) -> dict:
    """Merge an incoming block over its stored counterpart, preserving sibling keys.

    For simple `{**existing, **incoming}` merges. Blocks with special logic
    (masked keys, enabled-only writes, validation) still inline their own.
    Returns the merged block.
    """
    existing = load_config().get(name) or {}
    incoming = updates[name]
    updates[name] = {**existing, **incoming}
    return updates[name]


@app.put("/api/config")
async def api_set_config(body: ConfigUpdate, request: Request):
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    # #1014: a paired browser on the LAN listener may change only a
    # narrow allowlist of display/model-default settings. Any other key
    # in the same request refuses the WHOLE request (403) - nothing is
    # saved. The allowlist names real ConfigUpdate fields the owner
    # called safe for a phone: ui_scale, reasoning_effort,
    # active_provider, max_steps. ADR-0033 (#1101): access_mode joins
    # the list at the owner's direction - a paired browser with tool
    # parity manages its own run approvals. The existing per-key codes
    # for lan_hosting and remote.passphrase stay below (pairing/
    # hosting/credential admin stays desktop-only). A desktop loopback
    # save is unchanged.
    if request.scope.get("yaah.lan_listener"):
        _LAN_CONFIG_ALLOWLIST = {"ui_scale", "reasoning_effort", "active_provider",
                                  "max_steps", "access_mode"}
        _extra_keys = set(updates) - _LAN_CONFIG_ALLOWLIST
        if _extra_keys:
            raise HTTPException(
                status_code=403,
                detail={"code": "settings_desktop_only",
                        "message": "a paired browser may change only "
                                    "display and model-default settings"},
            )
    # M6: LAN hosting settings are the desktop's alone. A peer or a
    # paired browser must not flip hosting, move the port, or change the
    # pairing secret (unrelated keys keep their existing policy).
    if "lan_hosting" in updates and (
        request.headers.get("x-yaah-remote")
        or request.scope.get("yaah.lan_listener")
    ):
        raise HTTPException(
            status_code=403,
            detail={"code": "lan_hosting_desktop_only",
                    "message": "LAN hosting is managed from the desktop app"},
        )
    # S1 (round-2 review, id 4796198695): a paired browser must not be
    # able to change the Connect passphrase through remote.* while LAN
    # pairing uses it as the fallback secret - that is a credential
    # change from the phone. The desktop-only guard covers lan_hosting;
    # this extends the same rule to remote.passphrase on non-desktop
    # surfaces, and strips the masked placeholder so a read-modify-write
    # of the LAN config view can never clobber the stored secret.
    if isinstance(updates.get("remote"), dict) and (
        request.headers.get("x-yaah-remote")
        or request.scope.get("yaah.lan_listener")
    ):
        remote_patch = updates["remote"]
        if "passphrase" in remote_patch:
            raise HTTPException(
                status_code=403,
                detail={"code": "remote_passphrase_desktop_only",
                        "message": "the Connect passphrase is managed from the desktop app"},
            )
    # Round-3 review (id 4796833160): the two markers above are not the
    # only way a caller can be non-desktop. A NON-LOOPBACK caller that
    # authenticates on the primary listener with X-Yaah-Passphrase alone
    # (no X-Yaah-Remote marker, no lan scope) is classified a remote
    # peer by the middleware, yet the checks above let its
    # remote.passphrase write through to save_config - a network peer
    # changing a desktop-managed credential. The rule is about WHERE the
    # caller sits, not which marker it carries: refuse passphrase
    # writes from every non-loopback client, on any surface.
    if isinstance(updates.get("remote"), dict) and "passphrase" in updates["remote"] and not _is_loopback_client(
        (request.client.host if request.client else "") or ""
    ):
        raise HTTPException(
            status_code=403,
            detail={"code": "remote_passphrase_desktop_only",
                    "message": "the Connect passphrase is managed from the desktop app"},
        )
    voice = updates.get("voice")
    if isinstance(updates.get("remote"), dict) and "passphrase" in updates["remote"]:
        # Any surface: an echoed mask must never overwrite the stored value.
        if updates["remote"]["passphrase"] == "set":
            updates["remote"].pop("passphrase")
    if isinstance(voice, dict):
        # Masked keys (#205 added tts_api_key): the GET view shows "set"/"",
        # so an echoed mask must never overwrite the stored key. A fresh
        # non-empty value passes through and replaces it.
        for key in ("cloud_api_key", "tts_api_key"):
            if voice.get(key) in ("set", ""):
                voice.pop(key, None)
        merge_block("voice", updates)
    remote = updates.get("remote")
    if isinstance(remote, dict):
        merged = merge_block("remote", updates)
    # Windows Sandbox block merges the same way (#112): a Settings save that
    # only touches enabled must not reset memory_mb / vgpu / etc. The toggle
    # never disables the Windows feature itself — only the agent's use of it.
    # Issue #340: the sandbox block is user-only — strip every key except
    # `enabled` so agents can't tuck extra sandbox settings into a
    # legitimate-looking save (an API write is not how the user flips it).
    sandbox = updates.get("sandbox")
    if isinstance(sandbox, dict):
        existing = load_config().get("sandbox") or {}
        if "enabled" in sandbox:
            updates["sandbox"] = {
                **existing, "enabled": bool(sandbox["enabled"]),
            }
        else:
            updates.pop("sandbox", None)
    cu = updates.get("computer_use")
    if isinstance(cu, dict):
        merged_cu = merge_block("computer_use", updates)
        if "allow_screenshot" in merged_cu:
            merged_cu["allow_screenshot"] = bool(merged_cu["allow_screenshot"])
    # Image-generation block merges the same way: a Settings save that
    # only touches size must not reset api_base. The provider kind is
    # fixed for this build (sdcpp only); the tool schema is derived from
    # api_base alone. Blank api_base strips the block (unconfigure).
    img = updates.get("image_generation")
    if isinstance(img, dict):
        existing_img = load_config().get("image_generation") or {}
        # api_base IS the configured flag, so it has three states: absent =
        # untouched (a size-only save must not wipe it), non-blank = the
        # user's explicit endpoint, blank = unconfigure. Every other key
        # merges blank-tolerantly like the remote/memory blocks.
        incoming_base = str(img["api_base"]).strip() if "api_base" in img else None
        img = {
            **existing_img,
            **{k: v for k, v in img.items() if v not in (None, "")},
        }
        if incoming_base is not None:
            # Blank must WIN over the merge: the filter above resurrected
            # the stored endpoint, and leaving it would keep the tool
            # enabled after the user cleared the field (regression).
            img["api_base"] = incoming_base
        img["provider"] = "sdcpp"
        updates["image_generation"] = img
        if incoming_base:
            # A real endpoint was set or changed (#398): schedule the LoRA
            # scan in the background - the save NEVER waits on it, and a
            # failed scan is a notice, not an error.
            _schedule_lora_scan(incoming_base)
        # enabled must be a real boolean (CodeRabbit return trip): bool("false")
    # is True in Python, so a string "false" must be rejected, not coerced.
    mem = updates.get("memory")
    if isinstance(mem, dict):
        if "enabled" in mem and not isinstance(mem["enabled"], bool):
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_memory_enabled", "message": "memory.enabled must be a boolean"},
            )
        merged_mem = merge_block("memory", updates)
        if "enabled" in merged_mem:
            merged_mem["enabled"] = bool(merged_mem["enabled"])
    # Windows-MCP master switch (#961): same strict-boolean treatment as the
    # memory block. bool("false") is True in Python, so a non-bool enabled
    # value is rejected rather than silently coerced.
    mcp_blk = updates.get("mcp")
    if isinstance(mcp_blk, dict):
        if "enabled" in mcp_blk and not isinstance(mcp_blk["enabled"], bool):
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_mcp_enabled", "message": "mcp.enabled must be a boolean"},
            )
        # Host sub-block (#959): strict boolean on host.enabled too, and a
        # shallow merge so a future sibling key can't be wiped by a
        # host-only save (the top-level merge below replaces `host` whole).
        host_blk = mcp_blk.get("host")
        if "host" in mcp_blk and not isinstance(host_blk, dict):
            # A non-object host value (e.g. PUT {"mcp":{"host":true}}) must
            # not persist: host_mcp._cfg() calls .get("enabled") on the
            # stored value, so a saved `true` raises AttributeError during
            # prompt construction on every later turn (#964 review).
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_mcp_host",
                        "message": "mcp.host must be an object"},
            )
        if isinstance(host_blk, dict):
            if "enabled" in host_blk and not isinstance(host_blk["enabled"], bool):
                raise HTTPException(
                    status_code=422,
                    detail={"code": "invalid_mcp_host_enabled",
                            "message": "mcp.host.enabled must be a boolean"},
                )
            existing_host = (load_config().get("mcp") or {}).get("host") or {}
            mcp_blk["host"] = {
                **existing_host,
                **{k: v for k, v in host_blk.items() if v is not None},
            }
            if "enabled" in mcp_blk["host"]:
                mcp_blk["host"]["enabled"] = bool(mcp_blk["host"]["enabled"])
        elif "mcp" in updates:
            # The top-level merge below REPLACES the stored mcp block
            # wholesale: an umbrella-only save ({"enabled": X}) must not
            # wipe the host sub-block back to default.
            updates["mcp"] = {**((load_config().get("mcp") or {})),
                              **mcp_blk}
        merged_mcp = merge_block("mcp", updates)
        if "enabled" in merged_mcp:
            merged_mcp["enabled"] = bool(merged_mcp["enabled"])
    wk = updates.get("wake")
    if isinstance(wk, dict):
        merge_block("wake", updates)
    # Interface scale is clamped to the shipped range (Settings offers a
    # 100–200% slider since #171; anything wilder would break the layout).
    if "ui_scale" in updates:
        updates["ui_scale"] = min(2.0, max(1.0, float(updates["ui_scale"] or 1.0)))
    # Context-window overrides: when the key is present it is the
    # authoritative full map (Settings sends everything it shows, so removals
    # persist); when absent the stored map is untouched.
    cwo = updates.get("context_window_overrides")
    if isinstance(cwo, dict):
        updates["context_window_overrides"] = _normalize_int_map(
            cwo,
            lambda v: None if v is None else int(v),
        )
    # Per-model context windows: when present this is the authoritative full
    # map (Settings sends everything it shows, so removals persist).
    mc = updates.get("model_context")
    if isinstance(mc, dict):
        raw = _normalize_int_map(
            mc,
            lambda e: int((e or {}).get("context_window") or 0),
        )
        updates["model_context"] = {k: {"context_window": v} for k, v in raw.items()}
    # Access mode is validated against the shipped set; anything else falls
    # back to "ask" (safe default) rather than 422ing a whole settings save.
    if "access_mode" in updates:
        mode = str(updates["access_mode"] or "").lower()
        updates["access_mode"] = mode if mode in ("ask", "plan", "full") else "ask"
    # Compaction merges over the stored block (a Settings save that only
    # touches enabled must not reset trigger_tokens, and vice versa).

    # Per-model step budgets: each value must be an int >= 0 (0 = unlimited);
    # anything else is dropped rather than persisted raw.
    msteps = updates.get("model_steps")
    if isinstance(msteps, dict):
        updates["model_steps"] = _normalize_int_map(
            msteps, int,
            keep=lambda w: w >= 0,
        )
    # LAN hosting (#988): shallow merge over the stored block, strict
    # boolean on enabled, an int port in range, and sessions stripped --
    # a settings save can never mint, forge, or revoke a paired device
    # (the /api/lan/sessions routes own that). The pairing passphrase
    # merges like the voice keys: the GET view never shows it, so an
    # echoed mask must not overwrite the stored secret. An empty string
    # is a deliberate clear (pairing falls back to the shared passphrase).
    lan_hosting_touched = False
    lan = updates.get("lan_hosting")
    if isinstance(lan, dict):
        if "sessions" in lan or "paired_devices" in lan:
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_lan_hosting",
                        "message": "paired sessions are managed by /api/lan/sessions"},
            )
        if "enabled" in lan and not isinstance(lan["enabled"], bool):
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_lan_hosting_enabled",
                        "message": "lan_hosting.enabled must be a boolean"},
            )
        if "port" in lan:
            raw_port = lan["port"]
            # bool is an int subclass: True must not become port 1, and
            # 8766.9 must not silently truncate (#988 review). Only real
            # ints and integer-form strings pass.
            if isinstance(raw_port, bool) or not isinstance(raw_port, (int, str)):
                raise HTTPException(
                    status_code=422,
                    detail={"code": "invalid_lan_hosting_port",
                            "message": "lan_hosting.port must be an integer"},
                )
            if isinstance(raw_port, str):
                if not raw_port.strip().isdigit():
                    raise HTTPException(
                        status_code=422,
                        detail={"code": "invalid_lan_hosting_port",
                                "message": "lan_hosting.port must be an integer"},
                    )
                try:
                    # isdigit accepts superscript/other Unicode digits
                    # that int() rejects (round-2 review, 4796198702):
                    # the ValueError must map to the same 422, not leak.
                    lan_port = int(raw_port.strip())
                except ValueError:
                    raise HTTPException(
                        status_code=422,
                        detail={"code": "invalid_lan_hosting_port",
                                "message": "lan_hosting.port must be an integer"},
                    )
            else:
                lan_port = raw_port
            if not (1 <= lan_port <= 65535):
                raise HTTPException(
                    status_code=422,
                    detail={"code": "invalid_lan_hosting_port",
                            "message": "lan_hosting.port must be 1-65535"},
                )
            lan["port"] = lan_port
        if lan.get("pair_passphrase") == "set":
            lan.pop("pair_passphrase")
        # M7: persist through the ONE lan_hosting writer lock; sessions in
        # the stored block come from the live in-memory map, so this save
        # can neither resurrect a revoked session nor drop a fresh one.
        from backend.agent import lan_host

        lan_host.apply_settings_block(lan)
        updates.pop("lan_hosting", None)
        lan_hosting_touched = True
    # #1041: a provider REMOVED in this save must not leave chats/agents
    # pinned to its dead name - every turn of those rows then fails with
    # "Unknown provider '...'" forever, with no in-product recovery path
    # (the boot repair only qualifies BARE ids; qualified values are never
    # rewritten). Re-point the affected rows to the empty (Default) scope
    # at removal time: the rail's own picker then shows the global default
    # and the user re-picks from there. save_config's merge is authoritative
    # for membership, so the removed set is exactly (saved - incoming).
    removed_providers: set[str] = set()
    incoming = updates.get("providers")
    if isinstance(incoming, dict):
        try:
            from backend.agent.config import load_config as _load_cfg

            saved_providers = (_load_cfg().get("providers") or {})
            removed_providers = set(saved_providers) - set(incoming)
        except Exception:  # noqa: BLE001 - the migration is best-effort
            removed_providers = set()
    try:
        save_config(updates)
    except ConfigSaveError as e:
        # #1256 review: a re-approval save with no endpoint to bind (no
        # api_base carried or stored) reports the condition instead of
        # persisting a binding load_config would silently drop.
        raise HTTPException(
            status_code=400,
            detail={"code": "waiver_requires_api_base", "message": str(e)},
        )
    # #1247 (CodeRabbit review, round 1): NO pool reset on a trust flip.
    # Each call reads the saved flag and selects its trust-profile client
    # (verified vs insecure pool key), so a flag change takes effect on the
    # next call without rebuilding anything - and a reset here would only
    # drop map entries whose clients live on loops this request cannot
    # close from (the LAN listener's thread loop included). The pool stays
    # bounded by loops x profiles; reset_shared_client() remains the test
    # seam.
    # #1101 round 2: a saved access_mode must not take effect at the tool
    # gate before every connected client's indicator shows it. Open the
    # pending-change record; the loop holds gated calls until the clients'
    # tape polls acknowledge (or the hold lapses).
    if updates.get("access_mode"):
        from backend.agent.loop import note_access_mode_change

        note_access_mode_change(updates["access_mode"])
    if removed_providers:
        try:
            from backend.db.database import repoint_dead_provider_pins

            await repoint_dead_provider_pins(removed_providers)
        except Exception as e:  # noqa: BLE001 - never break the save
            logging.getLogger(__name__).warning(
                "provider-removal re-point failed: %s", e)
    # LAN hosting (#988): hot-apply the listener when the save touched the
    # block (persisted above through the M7 writer lock). apply_config
    # reads the STORED block at execution time (M10: two overlapping saves
    # converge on the last saved state) and honors YAAH_NO_HOSTING itself.
    # The enable path also best-effort adds the firewall rule off the loop.
    if lan_hosting_touched:
        from backend.agent import lan_host

        await asyncio.to_thread(lan_host.apply_config)
        blk = lan_host.lan_config()
        if blk.get("enabled") and not lan_host.suppressed():
            await asyncio.to_thread(lan_host.ensure_firewall_rule, blk["port"])
    # Wake bridge (issue #688): a saved wake block hot-applies — start on
    # first enable, restart on edits, stop when disabled. An incomplete
    # block never starts (start_wake_watcher refuses and logs).
    if "wake" in updates:
        from backend.agent import wake as wake_mod

        wake_mod.stop_wake_watcher()
        if wake_mod.read_wake_config().get("enabled"):
            wake_mod.start_wake_watcher()
    # Hosting toggles need the mDNS advertiser to follow.
    if isinstance(remote, dict):
        from backend.agent import discovery

        if merged.get("hosting_enabled"):
            discovery.start_advertising(_effective_api_port())
        else:
            discovery.stop_advertising()
    return {"ok": True}


@app.get("/api/sandbox/status")
async def api_sandbox_status():
    """Feature availability + config state for the Settings toggle (#112).

    `available` reflects the Windows feature (WindowsSandbox.exe present),
    `enabled` the user toggle; when the feature is missing the enable command
    and a BIOS virtualization hint travel along for the UI to render.
    """
    from backend.agent import sandbox

    from backend.agent.config import load_config

    status = sandbox.status_sync()
    if not status.get("available"):
        status["enable_command"] = (
            "Enable-WindowsOptionalFeature -Online -FeatureName "
            "'Containers-DisposableClientVM' -All"
        )
        status["bios_hint"] = (
            "Windows Sandbox additionally requires virtualization to be "
            "enabled in the BIOS/UEFI (Intel VT-x / AMD-V); the VM will not "
            "start otherwise, even with the Windows feature installed."
        )
    return status


@app.get("/api/mcp-host/status")
async def api_mcp_host_status():
    """Host-side windows-mcp control (#959): whether the sub-flag is on
    and whether the host server is currently running (with its loopback
    connection info, for diagnostics)."""
    from backend.agent import host_mcp

    return host_mcp.status_sync()


@app.post("/api/mcp-host/stop")
async def api_mcp_host_stop():
    """Stop the host windows-mcp server (Settings surface: the user can
    cut the agent's host-control access without flipping the config
    flag). Never an error when nothing is running."""
    from backend.agent import host_mcp

    return host_mcp.stop_sync()


# ---- Detached processes panel (issue #770, stage 2) ----

class StopProcessBody(BaseModel):
    pid: int


@app.get("/api/processes")
async def api_processes():
    """Detached processes this backend started (issue #770, stage 2).

    Returns the in-process registry with live liveness applied: a row is
    reported alive only if the OS still shows the PID, and dead rows are
    pruned on read.

    The registry is ADVISORY, not exhaustive -- a detached child outlives the
    backend by design, so after a backend restart this list is empty while
    real processes are still running. `known` is therefore the count the
    backend can vouch for, never a claim about every process on the machine.
    """
    from backend.agent import detached as detached_mod

    return detached_mod.processes_payload()


@app.post("/api/processes/stop")
async def api_processes_stop(body: StopProcessBody):
    """Stop one detached process by PID, killing its whole tree.

    Stopping by PID kills an arbitrary process, so the registry is the gate:
    stop_process refuses any PID the backend did not record as agent-spawned.
    A refusal is a 400, not a silent ok=false, so the UI cannot read it as a
    successful stop.
    """
    from backend.agent import detached as detached_mod

    result = await detached_mod.stop_process("", body.pid)
    if not result.get("stopped"):
        raise HTTPException(
            status_code=400, detail=result.get("error") or "stop failed"
        )
    return result


class ModelPick(BaseModel):
    provider: str
    model: str


class LastWorkspace(BaseModel):
    workspace: str


@app.post("/api/config/active-model")
async def api_set_active_model(body: ModelPick):
    """Selecting a model from a provider's dropdown group makes that
    provider active and remembers the model it was last used with."""
    set_active_model(body.provider, body.model)
    return {"ok": True}


@app.post("/api/config/last-workspace")
async def api_set_last_workspace(body: LastWorkspace):
    """Remember the workspace so the sidebar restores it after a restart."""
    set_last_workspace(body.workspace)
    return {"ok": True}


# ---- Voice transcription (local whisper.cpp or BYOK cloud) ----

# Raw-bytes upload (audio/wav) instead of multipart on purpose: the client
# is always our own webview, and raw bodies keep python-multipart out of
# the sidecar dependency set.
MAX_AUDIO_BYTES = 25_000_000


@app.get("/api/transcribe/status")
async def api_transcribe_status():
    """What the mic button can use right now, and with which engine."""
    from backend.agent import transcribe

    voice = load_config().get("voice") or {}
    model = transcribe.find_model()
    return {
        "engine": voice.get("engine") or "local",
        "local_available": transcribe.local_available(),
        "local_model": model.name if model else None,
        "cloud_configured": bool(voice.get("cloud_endpoint")),
    }


@app.post("/api/transcribe")
async def api_transcribe(request: Request):
    """Transcribe a 16 kHz mono WAV body; engine per config (fallback:
    local if configured, else cloud if configured, else 503)."""
    from fastapi.responses import JSONResponse

    from backend.agent import transcribe

    pcm = await request.body()
    if len(pcm) > MAX_AUDIO_BYTES:
        return JSONResponse({"detail": "recording too large"}, status_code=413)
    if not pcm:
        return JSONResponse({"detail": "empty recording"}, status_code=400)
    voice = load_config().get("voice") or {}
    engine = voice.get("engine") or "local"
    if engine == "local" and not transcribe.local_available():
        # No silent cloud fallback: shipping a voice recording off-machine
        # because the local engine is missing is a local-first violation.
        # The mic button hides itself in this state; if a recording arrives
        # anyway (engine switched after mount), say so plainly.
        return JSONResponse(
            {"detail": "Local transcription engine not found — pick cloud under Settings > Voice dictation, or reinstall."},
            status_code=503,
        )
    try:
        wav_path = transcribe.save_wav(pcm)
    except ValueError as e:
        return JSONResponse({"detail": str(e)}, status_code=400)
    try:
        if engine == "cloud":
            text = await transcribe.transcribe_cloud(
                wav_path,
                voice.get("cloud_endpoint") or "",
                voice.get("cloud_api_key") or "",
                voice.get("cloud_model") or "",
            )
        else:
            text = await asyncio.to_thread(transcribe.transcribe_local, wav_path)
    except Exception as e:  # noqa: BLE001 — surfaced to the composer as a banner
        return JSONResponse({"detail": str(e)}, status_code=502)
    finally:
        try:
            os.unlink(wav_path)
        except OSError:
            pass
    return {"text": text, "language": transcribe.last_language()}


# ---- Text-to-speech: read-aloud of agent responses (Kokoro via sherpa-onnx) ----

class TtsBody(BaseModel):
    text: str
    voice: str | None = None
    speed: float | None = None
    # The utterance's generation, assigned by the frontend and sent with
    # EVERY chunk of that utterance (concurrent prefetch shares it — see
    # /api/tts/stop). Omit it only in hand-made requests (curl/tests).
    epoch: int | None = None


class TtsStopBody(BaseModel):
    """Optional body for the stop handshake: raise the supersede floor only
    up to this utterance generation (0/absent = invalidate everything)."""
    floor: int = 0


class TtsTestBody(BaseModel):
    """Settings Test button (#205): synthesize one short sample with these
    voice/speed drafts through the given engine (default: the saved one;
    the UI sends its on-screen draft so Test reflects unsaved edits)."""
    voice: str | None = None
    speed: float | None = None
    engine: str | None = None
    # On-screen draft override for the remote model (#449 review):
    # Test must send what the UI displays, not the last saved value.
    model: str | None = None


def _remote_engine_args(voice_cfg: dict, voice: str, speed, model_override=None):
    """The (endpoint, api_key, model, voice, speed) the remote engine
    needs from a voice config + request drafts. Raises RemoteTTSError
    ("not-configured") when no endpoint is set — the shared 409 gate for
    both the narration and the Test-button paths."""
    from backend.agent import speak

    endpoint = (voice_cfg.get("tts_endpoint") or "").strip()
    if not endpoint:
        raise speak.RemoteTTSError(
            "remote TTS selected but no endpoint configured (Settings → Voice)",
            code="not-configured",
        )
    # An explicit override (the Settings Test button's on-screen draft)
    # wins over the saved model (#449 review); narration passes None
    # and keeps the saved value.
    model = (model_override or "").strip() or (voice_cfg.get("tts_model") or "kokoro")
    return (
        endpoint,
        voice_cfg.get("tts_api_key") or "",
        model,
        voice,
        None if speed is None else float(speed),
    )


@app.post("/api/tts/test")
async def api_tts_test(body: TtsTestBody):
    """One short sample through the active engine; the detail of any
    failure comes back verbatim so Settings can show it. 200 = a WAV was
    produced; 409 = nothing configured (no endpoint / no local model);
    502 = remote synthesis failed; 503 = local engine failed. This
    endpoint never streams audio — it is a lighthouse, not a narration
    path. `engine` may override the saved choice so the button tests what
    is on screen before the user hits Save."""
    from backend.agent import speak
    from fastapi.responses import JSONResponse

    voice_cfg = load_config().get("voice") or {}
    engine = body.engine or voice_cfg.get("tts_engine") or "local"
    voice = body.voice or voice_cfg.get("tts_voice") or speak.DEFAULT_VOICE
    speed = body.speed if body.speed is not None else (voice_cfg.get("tts_speed") or 1.0)
    text = "Voice test. If you can hear this, narration is working."
    try:
        if engine == "remote":
            if (voice_cfg.get("tts_remote_api") or "openai") == "moss":
                # Test through the real MOSS path. The sample goes as-is:
                # the live server synthesizes short text fine (probe-
                # verified), and the server's own errors surface verbatim.
                await speak.synthesize_moss(
                    text,
                    endpoint=(voice_cfg.get("tts_endpoint") or "").strip(),
                    lang=voice_cfg.get("tts_moss_lang") or "en",
                    ref=voice_cfg.get("tts_moss_ref") or "",
                    voice=voice,
                )
            else:
                await speak.synthesize_remote(
                    text,
                    *_remote_engine_args(
                        voice_cfg, voice, speed, model_override=body.model
                    ),
                )
        else:
            if not speak.model_available():
                return JSONResponse({"detail": "TTS model not downloaded"}, status_code=409)
            await asyncio.to_thread(speak.synthesize, text, voice, float(speed), None)
    except speak.RemoteTTSError as e:
        status = 409 if e.code == "not-configured" else 502
        return JSONResponse({"detail": str(e), "code": e.code}, status_code=status)
    except RuntimeError as e:
        return JSONResponse({"detail": str(e)}, status_code=503)
    except Exception as e:  # noqa: BLE001 — the user is waiting on this answer
        return JSONResponse({"detail": f"{type(e).__name__}: {e}"}, status_code=500)
    return {"ok": True}


class TtsVoicesBody(BaseModel):
    """Voice discovery (#231/#443): the endpoint/key/dialect drafts
    Settings is showing. Optional fields fall back to the stored voice
    config — the probe works before the user touches the fields and with
    no body at all."""
    endpoint: str | None = None
    api_key: str | None = None
    remote_api: str | None = None


@app.post("/api/tts/voices")
async def api_tts_voices(body: TtsVoicesBody | None = None):
    """The voice names a remote server offers, via the non-standard
    ``GET {base}/voices`` the reference Kokoro server exposes (OpenAI's own
    API has none — a list-less server is normal, never an error). Always
    200 with {"voices": []} on any probe failure; the UI falls back to
    free-text. 409 not-configured only when no endpoint can be resolved at
    all. A typed-but-unsaved key draft wins over the stored key so
    discovery works before the first Save; the key goes ONLY to the probed
    endpoint and is never echoed back."""
    from backend.agent import speak
    from fastapi.responses import JSONResponse

    voice_cfg = load_config().get("voice") or {}
    endpoint = (body.endpoint if body else None) or (voice_cfg.get("tts_endpoint") or "")
    if not endpoint.strip():
        return JSONResponse(
            {"detail": "no endpoint configured (Settings → Voice)", "code": "not-configured"},
            status_code=409,
        )
    api_key = (body.api_key if body else None) or (voice_cfg.get("tts_api_key") or "")
    # A typed dialect draft wins over the stored dialect so discovery
    # reflects the on-screen selector before the first Save.
    remote_api = (body.remote_api if body and body.remote_api else None) or (
        voice_cfg.get("tts_remote_api") or "openai"
    )
    try:
        if remote_api == "moss":
            # The MOSS "voice" IS a reference clip: discovery lists the
            # server's uploaded refs (their names feed the form's ref
            # field). Key is OpenAI-flavor-only but tolerated as a header.
            voices = await speak.probe_moss_refs(endpoint, api_key=api_key)
        else:
            voices = await speak.probe_remote_voices(endpoint, api_key=api_key)
    except speak.RemoteTTSError as e:  # a malformed endpoint, same gate as Test
        return JSONResponse({"detail": str(e), "code": e.code}, status_code=409)
    # #448: the standard OpenAI model list rides along (— [] on any
    # failure), so Settings can offer real model ids from one round-trip.
    models = await speak.probe_remote_models(endpoint, api_key=api_key)
    return {"voices": voices, "models": models}


@app.get("/api/tts/status")
async def api_tts_status():
    """What the speaker toggle can use right now: model presence, the voice
    list, and the stored read-aloud settings."""
    from backend.agent import speak

    voice = load_config().get("voice") or {}
    engine = voice.get("tts_engine") or "local"
    # available = the ACTIVE engine can speak right now. Remote mode never
    # demands the local model (the download offer is meaningless there);
    # local mode keeps today's model_available() gate. A bare engine value
    # (a config written before #205) reads as local.
    remote_api = (voice.get("tts_remote_api") or "openai") if engine == "remote" else "openai"
    if engine == "remote":
        configured = bool((voice.get("tts_endpoint") or "").strip())
        if remote_api == "moss":
            # Soft availability: the endpoint is set AND the server says
            # it is ready. A dead/unloaded MOSS server reads unavailable
            # without an exception probe; this stays a hint - the next
            # synthesize is the authoritative answer either way.
            available = configured and await speak.probe_moss_health(
                (voice.get("tts_endpoint") or "").strip()
            )
        else:
            available = configured
    else:
        available = speak.model_available()
    # #451: is the active voice Kokoro-family? The frontend mirrors this
    # flag to gate the ear-shaping in src/speech.ts; speak.kokoro_voice_cfg
    # is the single decider on the backend.
    return {
        "engine": engine,
        "remote_api": remote_api,
        "kokoro": speak.kokoro_voice_cfg(voice),
        "available": available,
        # Local-model state, whatever the engine: remote mode keeps the
        # download UI hidden (spec) but the field honest.
        "model_available": speak.model_available(),
        "model": speak.MODEL_NAME,
        "model_bytes": speak.MODEL_BYTES,
        "voices": speak.ENGLISH_VOICES,
        "default_voice": speak.DEFAULT_VOICE,
        "tts_enabled": bool(voice.get("tts_enabled")),
        "tts_voice": voice.get("tts_voice") or speak.DEFAULT_VOICE,
        "tts_speed": voice.get("tts_speed", 1.0),
        "downloading": speak.download_in_progress(),
        # #207: the say-emission toggles ride along so the frontend can
        # hydrate both flags from the status probe it already makes.
        "say_emissions": voice.get("say_emissions") is not False,
        "say_in_chat": bool(voice.get("say_in_chat")),
    }


@app.post("/api/tts/stop")
async def api_tts_stop(body: TtsStopBody | None = None):
    """Client-side playback stop handshake. The browser owns the audio
    queue; this endpoint raises the supersede floor so any in-flight
    synthesis for the stopped (or older) utterances aborts at their next
    sentence boundary instead of holding the engine for a full chunk.
    floor = the frontend's current utterance generation (in-flight chunks
    always belong to that generation or an older one). floor 0/absent is a
    no-op — nothing can be in flight below the first generation."""
    from backend.agent import speak

    floor = body.floor if body else 0
    if floor > 0:
        speak.ensure_epoch(floor)
    return {"ok": True}


@app.post("/api/tts/download")
async def api_tts_download():
    """Download + unpack the TTS model; streams progress as JSON lines
    ({"stage": "download"|"extract"|"done"|"error", ...}). One download at
    a time — a second concurrent request is refused with 409."""
    from backend.agent import speak
    from fastapi.responses import StreamingResponse

    if speak.download_in_progress():
        raise HTTPException(status_code=409, detail="a download is already running")
    if speak.model_available():
        return {"ok": True, "stage": "done"}

    async def gen():
        q: asyncio.Queue = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def progress(p: dict):
            loop.call_soon_threadsafe(q.put_nowait, p)

        task = loop.run_in_executor(None, speak.download_model, progress)
        while True:
            try:
                p = await asyncio.wait_for(q.get(), timeout=0.5)
            except asyncio.TimeoutError:
                if task.done():
                    break
                continue
            yield json.dumps(p) + "\n"
            if p.get("stage") in ("done", "error"):
                break
        try:
            await asyncio.wait_for(task, timeout=5)
        except Exception:  # noqa: BLE001 — the thread reports via progress events
            pass

    return StreamingResponse(
        gen(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/tts/synthesize")
async def api_tts_synthesize(body: TtsBody):
    """One prose chunk in, one WAV out (24 kHz 16-bit mono). Voice/speed
    default to the stored settings. 409 = model not downloaded yet (the
    UI offers the Settings download); 503 = engine failed to start."""
    from backend.agent import speak
    from fastapi.responses import JSONResponse, Response

    text = (body.text or "").strip()
    if not text:
        return JSONResponse({"detail": "empty text"}, status_code=400)
    if len(text) > 5000:
        return JSONResponse({"detail": "text too long — split into sentences"}, status_code=413)
    voice_cfg = load_config().get("voice") or {}
    engine = voice_cfg.get("tts_engine") or "local"

    # Remote engine (#205/#443): the chunk POSTs through the remote
    # client for the configured flavor - the standard OpenAI-compatible
    # contract, or the MOSS job API. Voice/speed default from the tts_*
    # settings (an explicit body override still wins, like local mode;
    # speed is OpenAI-flavor-only - MOSS has no speed knob). The WAV
    # contract to the frontend is unchanged - every flavor returns raw
    # WAV bytes piped through byte-for-byte.
    if engine == "remote":
        voice = body.voice or voice_cfg.get("tts_voice") or speak.DEFAULT_VOICE
        speed = body.speed if body.speed is not None else voice_cfg.get("tts_speed")
        epoch = body.epoch if body.epoch is not None else 0
        if speak.superseded(epoch):
            return JSONResponse({"detail": "superseded"}, status_code=409)
        # #451: deliberately NO defensive normalization here - the
        # written→spoken pass is Kokoro-shaping, and a remote engine
        # (moss-tts) reads the written forms natively.
        try:
            if (voice_cfg.get("tts_remote_api") or "openai") == "moss":
                audio = await speak.synthesize_moss(
                    text,
                    endpoint=(voice_cfg.get("tts_endpoint") or "").strip(),
                    lang=voice_cfg.get("tts_moss_lang") or "en",
                    ref=voice_cfg.get("tts_moss_ref") or "",
                    voice=voice,
                )
            else:
                args = _remote_engine_args(voice_cfg, voice, speed)
                # synthesize_remote is async (httpx.AsyncClient) — awaited
                # directly; the thread offload is a local-engine concern only.
                audio = await speak.synthesize_remote(text, *args)
        except speak.SupersededError:
            return JSONResponse({"detail": "superseded"}, status_code=409)
        except speak.RemoteTTSError as e:
            status = 409 if e.code == "not-configured" else 502
            # 502 = upstream synthesis failed; the frontend skips the chunk
            # and the text stays visible (Settings' Test button shows the
            # same detail). 409 = nothing configured to narrate with.
            return JSONResponse({"detail": str(e), "code": e.code}, status_code=status)
        except Exception as e:  # noqa: BLE001 — surfaced as a spoken-output error
            return JSONResponse({"detail": f"{type(e).__name__}: {e}"}, status_code=500)
        return Response(content=audio, media_type="audio/wav")

    # Local engine: unchanged path.
    if not speak.model_available():
        return JSONResponse({"detail": "TTS model not downloaded"}, status_code=409)
    voice = body.voice or voice_cfg.get("tts_voice") or speak.DEFAULT_VOICE
    speed = body.speed if body.speed is not None else (voice_cfg.get("tts_speed") or 1.0)
    # #206: defensive normalization at the choke point — live-stream chunks
    # may carry un-normalized text from older sessions. Local synthesis IS
    # kokoro, so the full written→spoken pass applies (remote synthesis
    # returned earlier; #451 keeps its input untouched).
    text = speak.normalize_for_speech(text, kokoro=True)
    # The utterance's generation comes from the frontend (body.epoch); a
    # hand-made request without one gets epoch 0, which any stop invalidates.
    epoch = body.epoch if body.epoch is not None else 0
    try:
        pcm, rate = await asyncio.to_thread(
            speak.synthesize, text, voice, float(speed), epoch
        )
    except speak.SupersededError:
        # A newer utterance replaced this one; nothing to send.
        return JSONResponse({"detail": "superseded"}, status_code=409)
    except RuntimeError as e:
        return JSONResponse({"detail": str(e)}, status_code=503)
    except Exception as e:  # noqa: BLE001 — surfaced as a spoken-output error
        return JSONResponse({"detail": f"{type(e).__name__}: {e}"}, status_code=500)
    return Response(content=speak.wav_bytes(pcm, rate), media_type="audio/wav")


# ---- Remote hosting: host role (serve other YAAH instances) + client role ----

from backend.agent import discovery, remote as remote_mod
from backend.agent.remote import PROTOCOL_VERSION
from backend.agent import tools as tools_mod


class RemoteExec(BaseModel):
    name: str
    args: dict = {}
    workspace: str = ""


@app.get("/api/remote/info")
async def api_remote_info():
    """Handshake for a connecting client: identity + protocol + target OS."""
    info = remote_mod.host_info()
    info["app_version"] = app.version
    info["display_name"] = discovery._display_name()
    return info


@app.get("/api/remote/conversations")
async def api_remote_conversations():
    """Read host-owned conversation metadata for an authenticated client.

    The thin client renders a grouped list (title, workspace, last-updated)
    and opens a conversation detail screen on tap, which fetches the full
    message history through the per-conversation messages/snapshot endpoints.
    So this list must stay tiny: it returns only the lightweight metadata
    columns, not each row's full message history or system-prompt blobs.
    """
    async with open_db() as db:
        cur = await db.execute(
            "SELECT id, title, workspace, created_at, updated_at, chat_type, "
            "model, effort, remote_revision_counter FROM conversations "
            "ORDER BY updated_at DESC"
        )
        rows = [dict(r) for r in await cur.fetchall()]
    for row in rows:
        row["revision"] = _revision_token(row.pop("remote_revision_counter"))
    return rows


@app.get("/api/remote/conversations/{conversation_id}/messages")
async def api_remote_conversation_messages(conversation_id: int):
    """Read host-owned transcript for an authenticated client."""
    snapshot = await get_remote_conversation_snapshot(conversation_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    return snapshot["messages"]


class RemoteLeaseRequest(BaseModel):
    revision: str | None = None
    holder_id: str = ""
    lease_token: str | None = None

RemoteDeviceLease = RemoteLeaseRequest  # identical model, single definition


class RemoteCommitRequest(BaseModel):
    lease_token: str
    revision: str
    commit_id: str
    conversation: dict = {}
    messages: list[dict] = []


def _remote_protocol_error(error: RemoteProtocolError):
    statuses = {
        "conversation_not_found": 404,
        "lease_held": 423,
        "stale_revision": 409,
        "lease_invalid_or_expired": 409,
        "commit_id_reused": 409,
        "invalid_message_role": 422,
        # #1386 review: shape violations in the committed structured columns
        # are terminal client errors - the caller must correct the body, not
        # retry it (a retry of the same body can never succeed).
        "invalid_message_shape": 422,
        "invalid_attachments": 422,
        "invalid_meta": 422,
        "invalid_images": 422,
        "invalid_tool_calls": 422,
        "invalid_sub_agent_transcript": 422,
    }
    return HTTPException(
        status_code=statuses.get(error.code, 400),
        detail={"code": error.code, **error.details},
    )


@app.post("/api/remote/conversations/{conversation_id}/lease")
async def api_remote_conversation_lease(conversation_id: int, body: RemoteLeaseRequest):
    """Acquire, renew, or release the expiring lease for one host conversation."""
    try:
        if body.lease_token:
            result = await renew_remote_edit_lease(conversation_id, body.lease_token)
            return {"ok": True, **result}
        result = await acquire_remote_edit_lease(
            conversation_id, body.revision, body.holder_id
        )
        return {"ok": True, **result}
    except RemoteProtocolError as error:
        raise _remote_protocol_error(error)


@app.delete("/api/remote/conversations/{conversation_id}/lease")
async def api_remote_conversation_release_lease(conversation_id: int, body: RemoteLeaseRequest):
    try:
        released = await release_remote_edit_lease(conversation_id, body.lease_token or "")
        return {"ok": True, "released": released}
    except RemoteProtocolError as error:
        raise _remote_protocol_error(error)


@app.post("/api/remote/conversations/{conversation_id}/commit")
async def api_remote_conversation_commit(conversation_id: int, body: RemoteCommitRequest):
    if not body.commit_id.strip() or len(body.commit_id) > 200:
        raise HTTPException(status_code=422, detail={"code": "invalid_commit_id"})
    try:
        return await commit_remote_conversation(
            conversation_id, lease_token=body.lease_token,
            revision=body.revision, commit_id=body.commit_id,
            conversation=body.conversation, messages=body.messages,
        )
    except RemoteProtocolError as error:
        raise _remote_protocol_error(error)


@app.get("/api/remote/conversations/{conversation_id}/snapshot")
async def api_remote_conversation_snapshot(conversation_id: int):
    snapshot = await get_remote_conversation_snapshot(conversation_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    return snapshot


# ---- LAN thin client hosting (#988) -----------------------------------------
#
# The browser thin client pairs once (passphrase -> per-device token) and
# from then on authenticates with X-Yaah-Lan-Token; the middleware treats a
# token-authenticated, origin-consistent request from beyond loopback as a
# PAIRED BROWSER -- local-equivalent for this instance (the #988 trust
# decision). These routes manage the pairing lifecycle and the listener;
# the hosted PAGE itself is served by the LAN listener's static branch
# (backend/agent/lan_host.py), and every other route is reached exactly as
# the desktop UI reaches it.


class LanPairRequest(BaseModel):
    passphrase: str = ""
    name: str = ""


@app.post("/api/lan/pair")
async def api_lan_pair(body: LanPairRequest, request: Request):
    """Exchange the host passphrase for a per-device session token.

    Open by design (the middleware lets it through from anywhere): a
    browser cannot send a custom header before it holds a token, so the
    gate here is the passphrase in the body plus the same exact-origin
    check every other LAN request applies. A wrong passphrase is a 401;
    with no passphrase configured on the host at all, pairing refuses
    (fail closed) rather than minting tokens into the void.
    """
    from backend.agent import lan_host

    # M6: the pairing surface exists on the LAN listener ONLY. Loopback
    # traffic bypasses the middleware's peer gate, so the route itself
    # must refuse primary-listener pair attempts (a 404: nothing to see).
    if not request.scope.get("yaah.lan_listener"):
        raise HTTPException(status_code=404, detail="pairing is served by the LAN listener only")
    blk = lan_host.lan_config()
    if not blk.get("enabled") or lan_host.suppressed():
        raise HTTPException(
            status_code=409,
            detail={"code": "lan_hosting_disabled",
                    "message": "LAN hosting is off; enable it in Settings - Connect"},
        )
    if not lan_host.origin_allowed(request):
        raise HTTPException(status_code=403, detail="cross-origin pairing refused")
    try:
        result = lan_host.pair(body.passphrase, body.name)
    except OSError as e:
        # The token must not silently vanish on restart: a failed durable
        # write is a real 500 with a code the UI can show.
        raise HTTPException(
            status_code=500,
            detail={"code": "pair_not_persisted",
                    "message": f"the host could not save the pairing: {e}"},
        ) from e
    if result is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "pairing_refused",
                    "message": "wrong passphrase (or none set on the host)"},
        )
    return result


@app.get("/api/lan/sessions")
async def api_lan_sessions():
    """Paired-browser devices for the Settings list. Rows carry no
    tokens -- the server side is the only side that ever holds them."""
    from backend.agent import lan_host

    return {"devices": lan_host.list_sessions(),
            "active": lan_host.active_session_count()}


@app.delete("/api/lan/sessions/{session_id}")
async def api_lan_session_delete(session_id: str):
    """Revoke one paired device: its token stops working immediately.
    A failed durable write is a 503 with the device kept pending-revoked,
    so a retry succeeds once the store is writable again (M5)."""
    from backend.agent import lan_host

    try:
        removed = lan_host.revoke_session(session_id)
    except Exception as e:
        raise HTTPException(
            status_code=503,
            detail={"code": "revoke_not_persisted",
                    "message": f"the device is cut off in memory but the host "
                               f"could not save the revocation: {e}"},
        ) from e
    if not removed:
        raise HTTPException(status_code=404, detail="no such paired device")
    return {"ok": True}


@app.get("/api/lan/status")
async def api_lan_status():
    """Listener + pairing state for the Settings card."""
    from backend.agent import lan_host

    return lan_host.public_block()


@app.post("/api/lan/apply")
async def api_lan_apply():
    """Converge the LAN listener onto the stored block and, when hosting
    is on (and not suppressed), best-effort add the firewall rule. Called
    by the Settings save path right after PUT /api/config, and idempotent.
    Runs off the desktop event loop (review: a draining LAN request can
    hold apply_config for up to the shutdown join; the desktop UI must
    not wait on that)."""
    from backend.agent import lan_host

    result = await asyncio.to_thread(lan_host.apply_config)
    # M9: the bind outcome travels to Settings. A failed start (port in
    # use, blocked) is a real error the card renders, with the stored
    # config untouched so the same or another port can be retried.
    blk = lan_host.lan_config()
    if result.get("ok") and blk.get("enabled") and not lan_host.suppressed():
        result["firewall"] = await asyncio.to_thread(
            lan_host.ensure_firewall_rule, blk["port"]
        )
    return {
        **result,
        "suppressed": lan_host.suppressed(),
        "error": result.get("error", ""),
        **lan_host.public_block(),
    }


# #1362: the write executors that honor the _no_journal remote marker
# (backend/agent/tools.py). Kept in sync with their signatures - a
# marker on any other executor would TypeError into an error dict.
_JOURNALED_WRITERS = {"write_file", "edit_file", "create_file",
                      "delete_file", "move_file"}

@app.post("/api/remote/exec")
async def api_remote_exec(body: RemoteExec):
    """Execute one workspace tool on THIS host, in the workspace the client
    selected (empty = this host's default workspace = home). Only
    reachable with the passphrase (the X-Yaah-Remote middleware above
    enforces it for every marker-carrying request), and only for tools
    in REMOTE_TOOLS — the host never runs anything else on behalf of a
    remote peer. Dispatches through EXECUTORS directly, NOT execute_tool:
    the host-side executor must never consult this host's own remote
    session, or a host that is also connected out would forward the call
    in a loop."""
    fn = tools_mod.EXECUTORS.get(body.name)
    if body.name not in remote_mod.REMOTE_TOOLS or fn is None:
        raise HTTPException(status_code=400, detail=f"{body.name} is not a remote-capable tool")
    # Review #1112 round 5 (security): conversation_id is the NOTIFICATION
    # OWNER -- execute_tool injects it from the trusted local dispatch
    # context, and this boundary has no trusted local context. A
    # caller-supplied id would let a passphrase-authenticated peer name
    # any host-local conversation and have the completion watcher fire a
    # turn into it (the watcher treats the registry row's conversation_id
    # as authority). Remote spawns are owner-less BY DESIGN (the schema
    # promise is swapped for the completion-check workflow -- see
    # remote._NO_COMPLETION_NOTIFY_TOOLS), so the caller-supplied owner
    # is dropped here: a remote peer can never mint a notification owner.
    args = {k: v for k, v in (body.args or {}).items()
            if k != "conversation_id"}
    # #1362: a remote write must not journal on THIS host (the PR's
    # stated limit: remote workspace writes are not journaled). The
    # write executors honor an explicit no-journal marker -
    # conversation_id=None alone is NOT the exclusion (direct local
    # calls intentionally journal with that value). Only the five write
    # executors accept it: a marker on ANY other tool would TypeError
    # into an error dict (test_remote's fake executors broke on it), so
    # the marker rides only write-capable requests.
    if body.name in _JOURNALED_WRITERS:
        args["_no_journal"] = True
    # Passed through as-is: every workspace the client can name here came
    # from this host's registry (already normalized by /api/workspaces on
    # THIS host), so re-normalizing would just re-apply the wrong OS's rules.
    try:
        return await fn(workspace=body.workspace.strip(), **args)
    except TypeError as e:
        return {"error": f"Bad arguments for {body.name}: {e}"}
    except Exception as e:  # noqa: BLE001 — mirror execute_tool's never-raise
        return {"error": f"{type(e).__name__}: {e}"}


class RemoteConnect(BaseModel):
    url: str
    passphrase: str = ""


class RemoteDeviceConnect(BaseModel):
    url: str
    passphrase: str = ""


class RemoteDeviceReconnect(BaseModel):
    passphrase: str = ""


def _remote_device_profiles() -> list[dict]:
    profiles = load_config().get("remote_devices") or []
    return [dict(profile) for profile in profiles if isinstance(profile, dict)]


def _stored_remote_device_profiles() -> list[dict]:
    """Issue #1109: the profile list AS STORED, without load_config's merge.

    The poll routes pass the stored profiles through _remote_device_profiles()
    (a merge view), refresh them in place, and hand the result back. Comparing
    the result with load_config().get("remote_devices") would differ by
    construction (merged copies), making every poll look like a change. This
    reads the raw file so the guard in _save_remote_device_profiles compares
    the actual on-disk state."""
    try:
        raw = json.loads(cfgmod.CONFIG_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    stored = raw.get("remote_devices") if isinstance(raw, dict) else None
    return stored if isinstance(stored, list) else []


def _save_remote_device_profiles(profiles: list[dict]) -> None:
    """Save device profiles including passphrases. On Unix, chmod the config
    to owner-only (0600) since it now contains secrets.

    Issue #1109: skip the write when nothing changed. The device routes poll
    GET /api/remote/devices every 15 s (and on every sidebar refresh); the
    profiles they rebuild are usually identical to what is stored, and each
    poll used to rewrite the whole config file on the event loop."""
    import stat

    if profiles == _stored_remote_device_profiles():
        return
    cfgmod.save_config({"remote_devices": profiles})
    # Restrict the config file to owner-readable/writable only (Unix only).
    # On Windows, the controlling host is the trust anchor (like YAAH_PASSPHRASE).
    if os.name == "posix":
        try:
            os.chmod(cfgmod.CONFIG_PATH, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass


def _public_remote_device(profile: dict) -> dict:
    host_id = profile["host_id"]
    session = remote_mod.get_remote(host_id)
    status = profile.get("status", "offline")
    if session is not None and status != "error":
        status = "online"
    return {"host_id": host_id, "url": profile.get("url", ""),
            "name": (session.name if session else profile.get("name")) or profile.get("url", host_id),
            "os": session.info.get("os") if session else profile.get("os"), "status": status,
            "workspaces": profile.get("cached_workspaces") or []}


@app.get("/api/remote/devices/{host_id}/conversations")
async def api_remote_device_conversations(host_id: str):
    """Refresh and return cached conversation metadata for one saved device."""
    if not any(profile.get("host_id") == host_id for profile in _remote_device_profiles()):
        raise HTTPException(status_code=404, detail="remote device not found")
    session = remote_mod.get_remote(host_id)
    if session is not None:
        try:
            # #1414 review: sampled BEFORE the remote awaits, so a device
            # removal purging mid-refresh fences the stale write below.
            gen = get_cache_purge_generation(host_id)
            remote_rows = await _proxy_or_503(session, "GET", "/api/remote/conversations", detail="remote device unavailable")
            for row in remote_rows:
                conv_id = str(row["id"])
                messages = await _proxy_or_503(session, "GET", f"/api/remote/conversations/{conv_id}/messages", detail="remote device unavailable")
                await upsert_remote_conversation(host_id, row, messages, purge_generation=gen)
        except HTTPException as exc:
            cached = await list_remote_conversations(host_id)
            if not cached:
                raise HTTPException(status_code=503, detail="remote device unavailable and no cached conversations") from exc
    cached = await list_remote_conversations(host_id)
    return {"conversations": cached, "status": "online" if session else "cached"}


@app.get("/api/remote/devices/{host_id}/conversations/{conversation_id}/snapshot")
async def api_remote_device_snapshot(host_id: str, conversation_id: str):
    session = _remote_device_session(host_id)
    if session is None:
        raise HTTPException(status_code=503, detail="remote device is offline; edits require a live owner")
    # #1414 review: sampled BEFORE the sync/proxy awaits (see conversations).
    gen = get_cache_purge_generation(host_id)
    try:
        sync_result = await api_remote_device_sync_pending(host_id, conversation_id)
        if sync_result.get("pending", 0):
            raise HTTPException(
                status_code=409,
                detail={"code": "pending_sync_conflict", "pending": sync_result["pending"], "conflict": sync_result.get("conflict")},
            )
        snapshot = await _proxy_or_503(session, "GET", f"/api/remote/conversations/{conversation_id}/snapshot", detail="could not refresh remote conversation")
        await upsert_remote_conversation(host_id, snapshot["conversation"], snapshot["messages"], purge_generation=gen)
        return snapshot
    except (httpx.HTTPError, HTTPException) as exc:
        raise HTTPException(status_code=503, detail="could not refresh remote conversation") from exc


class RemoteDeviceCommit(BaseModel):
    lease_token: str
    revision: str
    commit_id: str
    conversation: dict
    messages: list[dict]


def _remote_device_session(host_id: str):
    if not any(profile.get("host_id") == host_id for profile in _remote_device_profiles()):
        raise HTTPException(status_code=404, detail="remote device not found")
    return remote_mod.get_remote(host_id)


@app.post("/api/remote/devices/{host_id}/conversations/{conversation_id}/lease")
async def api_remote_device_lease(host_id: str, conversation_id: str, body: RemoteDeviceLease):
    session = _remote_device_session(host_id)
    if session is None:
        raise HTTPException(status_code=503, detail="remote device is offline; edits require a live owner")
    method = "POST"
    request = {"lease_token": body.lease_token} if body.lease_token else {"revision": body.revision, "holder_id": body.holder_id}
    return await _proxy_or_503(session, method, f"/api/remote/conversations/{conversation_id}/lease", json_body=request, detail="remote lease request failed")


@app.delete("/api/remote/devices/{host_id}/conversations/{conversation_id}/lease")
async def api_remote_device_release_lease(host_id: str, conversation_id: str, body: RemoteDeviceLease):
    session = _remote_device_session(host_id)
    if session is None:
        raise HTTPException(status_code=503, detail="remote device is offline")
    return await _proxy_or_503(session, "DELETE", f"/api/remote/conversations/{conversation_id}/lease", json_body={"lease_token": body.lease_token}, detail="remote lease release failed")


@app.post("/api/remote/devices/{host_id}/conversations/{conversation_id}/commit")
async def api_remote_device_commit(host_id: str, conversation_id: str, body: RemoteDeviceCommit):
    session = _remote_device_session(host_id)
    if session is None:
        raise HTTPException(status_code=503, detail="remote device is offline; commit remains pending")
    if body.commit_id not in {entry["commit_id"] for entry in await pending_remote_commits(host_id, conversation_id)}:
        await queue_remote_commit(host_id, conversation_id, body.revision, body.conversation, body.messages, body.commit_id)
    request = body.model_dump()
    result = await _proxy_or_503(session, "POST", f"/api/remote/conversations/{conversation_id}/commit", json_body=request, detail="commit outcome unknown; pending commit retained")
    await acknowledge_remote_commit(host_id, conversation_id, body.commit_id, result["revision"])
    return result


class RemoteDeviceTurn(BaseModel):
    message: str
    workspace: str = ""
    model_override: str = ""
    effort_override: str | None = None


@app.post("/api/remote/devices/{host_id}/turns/{conversation_id}")
async def api_remote_device_turn(host_id: str, conversation_id: str, body: RemoteDeviceTurn):
    """Run one owner-qualified agent turn for a remote-owned conversation.

    The local model/provider executes; transcript persistence goes through the
    owner's lease-checked snapshot commit, never the local integer-keyed
    tables. #1203 (ADR-0036): the POST answers {run_started: true}
    immediately - every event rides the hub under the owner-qualified key
    plus tape catch-up, same as /api/agent/{id}.
    """
    from backend.agent.remote_runner import remote_runs, run_remote_turn

    owner_id = host_id  # the conversation's owner IS this device

    # #1020: refuse an unknown/offline device UP FRONT, like every sibling
    # route in this namespace does (lease, snapshot, images). The old shape
    # claimed the run slot and answered 200 with the failure only inside the
    # stream, so the client rendered a bubble whose sole feedback was one
    # error line and the #903 grace-window claim was burned for the
    # conversation. The 404/503 split is deliberately narrow: only a
    # no-session-for-a-saved-device case is offline; a truly unknown device
    # stays a 404.
    if not any(profile.get("host_id") == host_id for profile in _remote_device_profiles()):
        raise HTTPException(status_code=404, detail="remote device not found")
    if remote_mod.get_remote(host_id) is None:
        raise HTTPException(status_code=503, detail="remote device is offline")

    # Resolve the turn workspace: request body first, then the cached
    # conversation row. A remote-owned chat needs a remote:<host>:<path>
    # workspace for tool dispatch; the runner fails closed without one.
    # (Reads only — no claim needed to decide the 400.)
    workspace = body.workspace
    if not workspace:
        for row in await list_remote_conversations(owner_id):
            if str(row.get("conversation_id")) == conversation_id:
                workspace = row.get("workspace") or ""
                break
    if not workspace:
        raise HTTPException(
            status_code=400,
            detail="remote turns require a workspace; pass one or cache this conversation's workspace first",
        )
    # A client sends a raw host path (e.g. C:\Users\me\YAAH); the runner
    # dispatches workspace tools through the namespaced form
    # (remote:<host-id>:<path>). Namespace a bare path here so a send from
    # the thin client actually reaches the owner's tools, rather
    # than failing closed with "require a remote:<host-id>:<path> workspace".
    # Already-namespaced values pass through parse_ns untouched.
    if remote_mod.parse_ns(workspace) is None:
        workspace = remote_mod.ns_path(owner_id, workspace)

    # Claim BEFORE the response goes out: the old check-then-stream shape
    # let two concurrent sends both pass the is_running check (the claim
    # happened inside the stream generator) and 409'd a fresh send while a
    # finished/abandoned turn's stream was still tearing down (#903).
    # The grace window rides out that transient teardown gap.
    #
    # #1223 review (Minor) + round 3 (Major): the claim AND the shutdown
    # gate check are ONE atomic step (RemoteRunRegistry.admit, under the
    # registry's threading lock). The old shape checked the gate and the
    # claim as separate steps: a LAN request could pass the gate (the
    # primary loop had not flipped it yet), the primary could flip and
    # snapshot while this request's driver did not exist yet (task
    # still None - the snapshot skips it), and the request then started
    # a driver that escaped settlement entirely. admit() collapses the
    # decision: refused means the gate closed OR the slot is busy past
    # the grace - the caller cannot tell the two apart on the wire the
    # way the old shape did (a busy slot answers 409 before the gate
    # ever mattered), so the shutdown refusal keeps its own 503.
    from backend.main import teardown_started as _remote_teardown_started

    if _remote_teardown_started():
        # Fast-path refusal (the common shutdown case): no claim was
        # taken, nothing to release.
        raise HTTPException(status_code=503, detail="server is shutting down")
    if not await remote_runs.admit(
            owner_id, conversation_id,
            gate_closed=_remote_teardown_started):
        if _remote_teardown_started():
            raise HTTPException(status_code=503, detail="server is shutting down")
        raise HTTPException(status_code=409, detail="a turn is already running in this conversation")

    # #1201/#1202/#1203 (ADR-0036): a server task owns the remote-owned
    # turn. The driver task consumes the turn to completion; the POST
    # returns immediately and the client reads the hub WebSocket plus tape
    # catch-up. A client disconnect cannot touch the run: the claim releases
    # and the durable commit runs inside the turn's own finally, on the
    # driver task (#1202), and the events keep flowing to every subscriber
    # of the owner-qualified hub key (#1203). The driver's cancel event is
    # the turn's cancel signal (explicit cancel and lifecycle only -
    # network silence never cancels).
    from backend.agent import hub as hub_mod
    from backend.agent import scheduler as scheduler_mod
    from backend.agent.remote_runner import start_remote_server_turn

    # Pre-arm the tape buffer under the owner-qualified hub key BEFORE the
    # driver starts: the closing window between the claim and the driver's
    # first step is then invisible to a tape poll - the buffer exists and
    # reads running from the moment of admission.
    hub_key = hub_mod.remote_hub_key(owner_id, conversation_id)
    pre_armed = scheduler_mod.rearm_interactive_tape(hub_key)

    driver = start_remote_server_turn(
        owner_id, conversation_id, body.message, workspace,
        # #132: a client-supplied bare id would route ambient on the
        # owner machine - qualify it against the local config.
        model_override=qualify_model_scope(body.model_override),
        effort_override=body.effort_override,
        # #1203: the endpoint pre-arms the tape (above); the driver uses
        # it directly so the arm is admit-adjacent.
        pre_armed=pre_armed,
    )
    if driver is None:
        # #1223 review round 3 (bot follow-up, Major): the shutdown gate
        # closed between admit() and the driver publish - publish_driver
        # re-checked the gate under the registry lock and refused (claim
        # popped, the not-yet-started task cancelled), so this turn would
        # run outside settlement. Refuse cleanly: retire the pre-armed tape
        # buffer so it never reads as a live run, and answer the shutdown
        # status. The refusal itself released the claim; no driver ran.
        # #1229 review: identity-guarded - only retire the buffer THIS
        # endpoint pre-armed, never a successor's rearm.
        scheduler_mod.settle_interactive_tape(hub_key, expected=pre_armed)
        raise HTTPException(status_code=503, detail="server is shutting down")

    return {"run_started": True}


@app.get("/api/remote/devices/{host_id}/running")
async def api_remote_device_running(host_id: str):
    """Backend-truth run state for one saved device (issue #457).

    Returns the conversations of this device that are mid-turn (yellow tracer)
    and the subset parked on a pending ask_user answer (orange bar), read from
    the registry and the owner-keyed pending-answer tracker. Local chats have
    this: the agents poller keeps every window's rows fresh regardless of which
    window started the run. Remote chats had no equivalent, so a turn started
    on another window, after an app restart, or with the transcript dialog
    closed showed nothing.

    The conversations-list response intentionally carries no run flags (AC 2):
    this is a dedicated endpoint the sidebar poller hits alongside the cached
    conversation list. A device that is offline/cached exposes no running
    state — signals for a disconnected device degrade to nothing (AC 3).
    """
    # A turn is only tracked by this backend's registry when the turn is run
    # through the local loop on a live owner connection; cached/offline devices
    # have no live registry view, so they report nothing.
    if remote_mod.get_remote(host_id) is None:
        return {"status": "cached", "running": [], "pending": []}

    owner_id = host_id
    from backend.agent.remote_runner import remote_runs
    running = await remote_runs.running_convs(owner_id)
    from backend.agent.loop import remote_pending_running_convs
    pending = await remote_pending_running_convs(owner_id)
    return {"status": "online", "running": sorted(set(running)),
            "pending": sorted(set(pending))}


@app.get("/api/remote/devices/{host_id}/tape")
async def api_remote_device_tape(host_id: str, conversation_id: str,
                                 after: int = 0):
    """#1203 (ADR-0036): the tape catch-up for a remote-owned turn.

    The remote turn POST no longer streams (#1203): clients read the hub
    WebSocket under the owner-qualified key and catch up from this tape
    over REST, exactly like local conversations do. The snapshot is the
    scheduler tape buffer keyed by hub.remote_hub_key(owner, conv) - the
    SAME buffer the remote driver appends into - so socket frames and
    catch-up drains share one sequence.
    """
    from backend.agent import hub as hub_mod
    from backend.agent import scheduler as scheduler_mod

    if not any(profile.get("host_id") == host_id
               for profile in _remote_device_profiles()):
        raise HTTPException(status_code=404, detail="remote device not found")
    # #1229 review: the tape is THIS backend's retained record (the
    # remote driver appends into it here), so an offline peer does not
    # block reading it - a disconnected saved device's retained events
    # stay recoverable until the peer reconnects. The saved-device
    # validation above stays.
    hub_key = hub_mod.remote_hub_key(host_id, conversation_id)
    return scheduler_mod.tape_snapshot(hub_key, after)


@app.post("/api/remote/devices/{host_id}/turns/{conversation_id}/answer")
async def api_remote_device_turn_answer(host_id: str, conversation_id: str, body: AnswerBody):
    """Deliver the user's answer to a pending ask_user call in a remote
    turn (issue #308 follow-up). The pending future is keyed on the
    remote conversation ID (the opaque string), so resolution routes
    through the same loop machinery the local numeric path uses."""
    from backend.agent.loop import resolve_answer

    verdict = await resolve_answer(conversation_id, body.call_id, body.answer)
    if verdict is None:
        # Round-3 review (4796833143): unconfirmed delivery - same honest
        # verdict as the local answer endpoint above.
        raise HTTPException(
            status_code=503,
            detail={"code": "answer_delivery_unconfirmed",
                    "message": "the answer could not be confirmed as delivered; "
                               "retry or wait for the current turn"},
        )
    if verdict is False:
        raise HTTPException(
            status_code=409, detail="no pending question for this remote conversation"
        )
    return {"ok": True}


@app.post("/api/remote/devices/{host_id}/turns/{conversation_id}/cancel")
async def api_remote_device_turn_cancel(host_id: str, conversation_id: str):
    """Signal the remote runner to stop after its current step."""
    from backend.agent.remote_runner import remote_runs_cancel

    cancelled = await remote_runs_cancel(host_id, conversation_id)
    return {"ok": True, "cancelled": cancelled}


@app.post("/api/remote/devices/{host_id}/conversations/{conversation_id}/sync-pending")
async def api_remote_device_sync_pending(host_id: str, conversation_id: str):
    session = _remote_device_session(host_id)
    if session is None:
        return {"synced": 0, "pending": len(await pending_remote_commits(host_id, conversation_id))}
    synced = 0
    for entry in await pending_remote_commits(host_id, conversation_id):
        try:
            result = await _proxy_or_503(session, "POST", f"/api/remote/conversations/{conversation_id}/commit",
                json_body={"lease_token": "", "revision": entry["base_revision"], "commit_id": entry["commit_id"], "conversation": entry["conversation"], "messages": entry["messages"]},
                detail="remote commit failed")
        except HTTPException as exc:
            # Acquire a fresh lease at the queued base revision and retry the
            # same idempotent commit, preserving conflict rather than overwriting.
            if not isinstance(exc.detail, dict) or exc.detail.get("code") != "lease_invalid_or_expired":
                return {"synced": synced, "pending": len(await pending_remote_commits(host_id, conversation_id)), "conflict": exc.detail}
            lease = _proxy_result(await session.proxy("POST", f"/api/remote/conversations/{conversation_id}/lease", json_body={"revision": entry["base_revision"], "holder_id": "pending-sync"}))
            # #1405: the release runs on EVERY exit path. A retry commit
            # that raises (non-200 host answer via _proxy_result, transport
            # error via session.proxy) used to skip the release and strand
            # the pending-sync lease for its full life, refusing every
            # host-local write on the conversation. A release that itself
            # fails is swallowed (the lease expires on its own) and must
            # not mask the original error.
            try:
                result = _proxy_result(await session.proxy("POST", f"/api/remote/conversations/{conversation_id}/commit", json_body={"lease_token": lease["lease_token"], "revision": entry["base_revision"], "commit_id": entry["commit_id"], "conversation": entry["conversation"], "messages": entry["messages"]}))
            finally:
                try:
                    await session.proxy("DELETE", f"/api/remote/conversations/{conversation_id}/lease", json_body={"lease_token": lease["lease_token"]})
                except Exception as exc:  # noqa: BLE001 - release must not mask the commit outcome
                    log.warning(
                        "pending-sync lease release failed for conversation %s: %s",
                        conversation_id, exc,
                    )
        await acknowledge_remote_commit(host_id, conversation_id, entry["commit_id"], result["revision"])
        synced += 1
    return {"synced": synced, "pending": len(await pending_remote_commits(host_id, conversation_id))}


@app.get("/api/remote/devices/{host_id}/conversations/{conversation_id}/messages")
async def api_remote_device_messages(host_id: str, conversation_id: str):
    """Refresh online, otherwise serve the owner-scoped cached transcript."""
    if not any(profile.get("host_id") == host_id for profile in _remote_device_profiles()):
        raise HTTPException(status_code=404, detail="remote device not found")
    session = remote_mod.get_remote(host_id)
    if session is not None:
        try:
            # #1414 review: sampled BEFORE the remote awaits (see above).
            gen = get_cache_purge_generation(host_id)
            rows = await _proxy_or_503(session, "GET", "/api/remote/conversations", detail="remote device unavailable")
            conversation = next((row for row in rows if str(row.get("id")) == str(conversation_id)), None)
            if conversation is None:
                raise HTTPException(status_code=404, detail="conversation not found")
            messages = await _proxy_or_503(session, "GET", f"/api/remote/conversations/{conversation_id}/messages", detail="remote device unavailable")
            await upsert_remote_conversation(host_id, conversation, messages, purge_generation=gen)
        except (httpx.HTTPError, HTTPException):
            pass
    messages = await get_remote_messages(host_id, conversation_id)
    if messages is None:
        raise HTTPException(status_code=404, detail="remote conversation is not cached")
    return messages


def _validate_remote_image_rel(rel: str) -> str:
    """Accept only POSIX-style relative image paths; reject traversal before proxying."""
    from pathlib import PurePosixPath

    if (not rel or rel.startswith(("/", "\\")) or "\\" in rel or "\x00" in rel):
        raise HTTPException(status_code=400, detail="invalid image path")
    parts = rel.split("/")
    if any(part in ("", ".", "..") or ":" in part for part in parts):
        raise HTTPException(status_code=400, detail="invalid image path")
    path = PurePosixPath(rel)
    if path.is_absolute() or path.as_posix() != rel:
        raise HTTPException(status_code=400, detail="invalid image path")
    return rel


@app.get("/api/remote/devices/{host_id}/images/{rel:path}")
async def api_remote_device_image(host_id: str, rel: str):
    """Retrieve media through the saved owner device without exposing its credentials."""
    from urllib.parse import quote

    from fastapi.responses import Response

    rel = _validate_remote_image_rel(rel)
    if not any(profile.get("host_id") == host_id for profile in _remote_device_profiles()):
        raise HTTPException(status_code=404, detail="remote device not found")
    session = remote_mod.get_remote(host_id)
    if session is None or getattr(session, "host_id", None) != host_id:
        raise HTTPException(status_code=503, detail="remote device is offline")
    try:
        # Quote each untrusted path character while preserving already-validated
        # separators; never accept a caller-supplied URL or forward client headers.
        remote_path = "/api/images/" + quote(rel, safe="/")
        res = await session.proxy("GET", remote_path)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail="remote image unavailable") from exc
    if res.status_code == 404:
        raise HTTPException(status_code=404, detail="image not found")
    if res.status_code != 200:
        # Do not relay remote response text/headers, which may contain secrets.
        raise HTTPException(status_code=502, detail="remote image retrieval failed")
    content_type = res.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type not in {"image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp"}:
        raise HTTPException(status_code=502, detail="remote endpoint returned unsupported media")
    return Response(
        content=res.content,
        media_type=content_type,
        headers={"X-Content-Type-Options": "nosniff"},
    )


@app.get("/api/remote/devices")
async def api_remote_devices():
    profiles = _remote_device_profiles()
    for profile in profiles:
        session = remote_mod.get_remote(profile.get("host_id", ""))
        if session is not None:
            try:
                rows = await _proxy_or_503(session, "GET", "/api/workspaces/local", detail="remote device unavailable")
                profile["cached_workspaces"] = [{**row, "path": remote_mod.ns_path(session.host_id, row.get("path")),
                    "owner_id": session.host_id, "device_status": "online"} for row in rows]
                profile.update({"name": session.name, "os": session.info.get("os"), "status": "online"})
            except (httpx.HTTPError, HTTPException):
                profile["status"] = "error"
                profile["cached_workspaces"] = [{**row, "owner_id": session.host_id, "device_status": "error"}
                    for row in profile.get("cached_workspaces", [])]
        else:
            profile["status"] = "offline"
    _save_remote_device_profiles(profiles)
    return {"devices": [_public_remote_device(profile) for profile in profiles]}


@app.post("/api/remote/devices")
async def api_add_remote_device(body: RemoteDeviceConnect):
    host = await _connect_remote_session(body.url, body.passphrase, make_active=False)
    profiles = _remote_device_profiles()
    profile = next((item for item in profiles if item.get("host_id") == host.host_id), None)
    if profile is None:
        profile = {"host_id": host.host_id, "cached_workspaces": []}
        profiles.append(profile)
    profile.update({"url": host.url, "name": host.name, "os": host.info.get("os"), "passphrase": body.passphrase, "status": "online"})
    _save_remote_device_profiles(profiles)
    return _public_remote_device(profile)


@app.post("/api/remote/devices/{host_id}/connect")
async def api_connect_remote_device(host_id: str, body: RemoteDeviceReconnect):
    profiles = _remote_device_profiles()
    profile = next((item for item in profiles if item.get("host_id") == host_id), None)
    if profile is None:
        raise HTTPException(status_code=404, detail="remote device not found")
    # Use the provided passphrase, or fall back to the saved one
    passphrase = body.passphrase or profile.get("passphrase", "")
    host = await _connect_remote_session(profile.get("url", ""), passphrase, make_active=False)
    if host.host_id != host_id:
        raise HTTPException(status_code=409, detail="the URL now identifies a different remote device")
    # If the user supplied a new passphrase, save it for future reconnects
    if body.passphrase:
        profile["passphrase"] = body.passphrase
    profile.update({"name": host.name, "os": host.info.get("os"), "status": "online"})
    _save_remote_device_profiles(profiles)
    return _public_remote_device(profile)


@app.post("/api/remote/devices/{host_id}/disconnect")
async def api_disconnect_remote_device(host_id: str):
    remote_mod.unregister_remote(host_id)
    profiles = _remote_device_profiles()
    for profile in profiles:
        if profile.get("host_id") == host_id:
            profile["status"] = "offline"
    _save_remote_device_profiles(profiles)
    return {"ok": True}


@app.delete("/api/remote/devices/{host_id}")
async def api_remove_remote_device(host_id: str):
    remote_mod.unregister_remote(host_id)
    _save_remote_device_profiles([profile for profile in _remote_device_profiles() if profile.get("host_id") != host_id])
    # Purge the removed device's cached transcripts and queued commit intents
    # in the same breath (#1414): the tables are unreachable once the profile
    # is gone, so anything left behind would persist forever.
    await purge_remote_device_cache(host_id)
    return {"ok": True}


async def _connect_remote_session(url: str, passphrase: str, *, make_active: bool):
    from urllib.parse import urlsplit
    url = url.strip()
    if url and not url.startswith(("http://", "https://")):
        url = f"http://{url}"
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=400, detail="device URL must be an HTTP or HTTPS address")
    if parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="device URLs must not contain embedded credentials")
    url = url.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            response = await client.get(f"{url}/api/remote/info")
        response.raise_for_status()
        info = response.json()
    except (httpx.HTTPError, ValueError) as error:
        raise HTTPException(status_code=502, detail=f"host unreachable: {error}")
    if info.get("protocol") != PROTOCOL_VERSION:
        raise HTTPException(status_code=409, detail="Incompatible YAAH versions: update both instances.")
    if info.get("instance_id") == remote_mod.INSTANCE_ID:
        raise HTTPException(status_code=400, detail="refusing to connect to this same instance")
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            verified = await client.get(f"{url}/api/remote/verify", headers={"X-Yaah-Remote": "1", "X-Yaah-Passphrase": passphrase})
    except httpx.HTTPError as error:
        raise HTTPException(status_code=502, detail=f"host unreachable: {error}")
    if verified.status_code == 401:
        raise HTTPException(status_code=401, detail="wrong passphrase")
    if verified.status_code != 200:
        raise HTTPException(status_code=502, detail=f"host verify failed ({verified.status_code})")
    host_id = str(info.get("host_id") or "")
    if not host_id:
        host_id = "h-" + (info.get("hostname") or url).lower().replace(" ", "-")[:120]
        info["host_id"] = host_id
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", host_id):
        raise HTTPException(status_code=502, detail="remote host returned an invalid device identity")
    existing = remote_mod.get_remote(host_id)
    if existing is not None and existing.url != url:
        raise HTTPException(status_code=409, detail="device identity is already connected at a different URL")
    host = remote_mod.RemoteSession(url, passphrase, info, app_version=info.get("app_version", ""))
    remote_mod.register_remote(host, make_active=make_active)
    return host


@app.post("/api/remote/connect")
async def api_remote_connect(body: RemoteConnect):
    host = await _connect_remote_session(body.url, body.passphrase, make_active=True)
    return remote_status_dict(host)





@app.get("/api/remote/discover")
async def api_remote_discover():
    """mDNS sweep for hosts on this LAN (blocking sweep, ~2.5s)."""
    hosts = await asyncio.to_thread(discovery.browse)
    return {"hosts": hosts}


@app.get("/api/remote/verify")
async def api_remote_verify():
    """Authenticated probe for connecting clients: carries no data - it
    exists so /api/remote/connect can confirm the passphrase BEFORE the
    session is accepted (the info handshake is deliberately open, so
    without this a wrong passphrase would "connect" green and only 401
    later on every proxied call)."""
    return {"ok": True}


@app.post("/api/remote/disconnect")
async def api_remote_disconnect():
    remote_mod.clear_remote()
    return {"ok": True}


def remote_status_dict(host: remote_mod.RemoteSession | None = None):
    host = host if host is not None else remote_mod.get_remote()
    if host is None:
        return {"connected": False}
    return {
        "connected": True,
        "url": host.url,
        "name": host.name,
        "host_id": host.host_id,
        "os": host.info.get("os"),
        "app_version": host.app_version,
        "workspace_root": host.info.get("workspace_root"),
    }


@app.get("/api/remote/status")
async def api_remote_status():
    # Legacy status reflects only the old explicit host switcher. Device
    # profiles and their sessions do not set a global execution mode.
    return remote_status_dict() if remote_mod._active_host_id else {"connected": False}
