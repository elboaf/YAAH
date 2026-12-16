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
import queue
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

        await scheduler.ensure_scheduled()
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
# #1222 review (button-up, test-shape): the most recent LAN tail's park
# checkpoint (a threading.Event set when a put first finds the queue
# full). Tests wait on it instead of sleeping; production never reads.
_last_tail_park: threading.Event | None = None
# #1223 review (Minor, test-shape): the most recent LAN tail's EOF
# checkpoint (set after the pump's EOF attempt - sentinel write + close
# flag). Tests wait on it before their next read; production never reads.
_last_tail_eof: threading.Event | None = None
# #1223 review (Minor, test-shape): set when a LAN handoff is SCHEDULED
# on the primary loop but has not run yet (the loop is gated). The
# delayed-handoff regression test waits on it to prove the POST reached
# the handoff boundary before the gate opens; production never reads.
_last_tail_handoff_scheduled: threading.Event | None = None
# #1223 review round 3 (bot follow-up, test-shape): the most recent LAN
# tail's handoff-COMPLETION checkpoint - set in _drive_and_signal's
# finally, after the handoff has fully run (published or refused). The
# handoff runs via ensure_future/call_soon_threadsafe, so a FIFO probe
# (a callback queued after it) proves at most that the handoff was
# SCHEDULED before the probe ran - the bot's point: the assertions
# after a release could pass before the handoff itself did. Waiting on
# this event waits on the handoff itself. Production never reads.
_last_tail_handoff_done: threading.Event | None = None

# #1223 review round 3 (bot follow-up, test-shape): the disconnect test
# cancels the tail and then releases the RUN so the driver can be
# observed completing against the detached tail (the #1201 contract).
# The late-handoff refusal below honours this latch; production never
# sets it (a detached tail ends its response - nothing later needs
# starting). Published on the module for the test's reach.
_observing_detached_tail: threading.Event | None = None

# #1223 review round 3 (bot follow-up, Major): the handoff's sentinel-
# wait budget and the pump's fallback window, as module constants so a
# regression test can shrink them (the timeout path is otherwise a
# 10-second wait). Production shapes unchanged.
_HANDOFF_SENTINEL_TIMEOUT = 10.0
_HANDOFF_FALLBACK_WINDOW = 2.0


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
    list_conversations,
    list_workspaces,
    move_conversation,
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
    pending_remote_commits,
    queue_remote_commit,
    acknowledge_remote_commit,
    RemoteProtocolError,
    open_db,
    _revision_token,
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
    for name in ("title", "workspace", "system_prompt_override", "model", "effort", "subagent_model"):
        val = getattr(body, name)
        if val is not None:
            fields[name] = val
    try:
        ok = await update_conversation(conversation_id, **fields)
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
async def api_delete_conversation(conversation_id: int):
    try:
        ok = await delete_conversation(conversation_id)
    except RemoteProtocolError as error:
        raise _remote_protocol_error(error)
    if not ok:

        raise HTTPException(status_code=404, detail="conversation not found")
    return {"ok": True}


@app.get("/api/conversations/{conversation_id}/messages")
async def api_get_messages(conversation_id: int):
    return await get_messages(conversation_id)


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
    # save_config's merge (False is neither None nor ""), so turning the
    # flag off persists; None = untouched.
    static_system_prompt: bool | None = None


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
    # Working directory for this turn (issue #8): the conversation row's
    # workspace — the same column the sidebar groups by, so a moved chat's
    # next message runs inside the workspace it was moved TO, and a stale
    # client (or a hand-rolled request) can never stream the chat against
    # a directory it is no longer filed under.
    conv = await get_conversation_meta(conversation_id)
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
    return StreamingResponse(
        _server_owned_tail(
            conversation_id,
            run_agent(conversation_id, body.message, turn_workspace,
                      image_paths=image_paths, skill_names=body.skills,
                      attachments=body.attachments,
                      persist_user=not body.resume,
                      model_override=turn_model, effort_override=turn_effort,
                      subagent_scope=subagent_scope,
                      cancel_event=run_cancel),
        ),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _server_owned_tail(conversation_id: int, agen):
    """#1201 (ADR-0036): the interactive turn endpoint's stream wrapper.

    The run is owned by a server task (start_server_run); this generator
    is the initiating client's disposable TAIL. A client disconnect
    cancels this generator only - the driver task consumes the run to
    completion (or park) regardless, and the run's claim releases on
    completion/cancel/lifecycle, never on network silence.

    Cross-loop safety (#988 M8): the agent loop's primitives (cancel/
    steer events, ask-user futures) belong to the loop that first
    iterates the generator. A LAN-served request's StreamingResponse
    lives on the LAN listener's loop, so the tail pumps the generator on
    the PRIMARY loop and crosses events to this loop through the SAME
    bounded handoff the old bridge used - the wrapper no longer owns the
    pump's fate: a disconnect tears down THIS tail, not the run.
    """
    try:
        this_loop = asyncio.get_running_loop()
    except RuntimeError:
        this_loop = None
    primary = _primary_loop
    if primary is None or primary is this_loop or primary.is_closed():
        # Same loop (or no listener yet): start the driver here and tail
        # the generator directly - disconnect cancels the tail only. The
        # driver consumes the run generator ITSELF (it is the sole
        # consumer); this tail is a queue-fed mirror so StreamingResponse
        # never iterates the run generator from two places.
        from backend.agent.loop import start_server_run

        tail_q: asyncio.Queue = asyncio.Queue()
        # #1222 review (Major): completion is a FLAG plus a one-way
        # CLOSED latch (same discipline as the LAN branch's done_flag).
        # The old closer did `await task` and put(None) AFTER it: a
        # driver that RAISED (e.g. the first message write failing
        # before the run's in-band error handler) made the closer raise
        # too, the sentinel was never written, and the HTTP iterator
        # blocked on tail_q.get() forever while the claim had already
        # released. The latch keeps the three closers (driver-end,
        # mirror teardown, closer task) from double-closing; the flag
        # is the guarantee the mirror checks when its queue drains.
        done_flag = threading.Event()
        closed = False
        # #1223 review (Minor): the same-loop branch's detach latch. The
        # LAN branch has its own `detach` event far below; this branch
        # needs one too - the tail's guard sets it on teardown and the
        # tail generator checks it before buffering (a detached tail has
        # no reader; the run is still consumed to settlement).
        same_loop_detached = threading.Event()

        def _write_done() -> None:
            """Close the tail exactly once, on ANY driver outcome
            (success, failure, cancellation). Idempotent: the closer
            and the tail's own teardown may both reach it."""
            nonlocal closed
            if closed:
                return
            closed = True
            try:
                tail_q.put_nowait(None)
            except Exception:  # noqa: BLE001 - teardown must never raise
                pass
            done_flag.set()

        async def _same_loop_tail():
            # An async GENERATOR (yield required): the factory's call
            # result must be an async iterator - a yield-less async def
            # is a coroutine and would fail the driver's async-for.
            #
            # NOTE: no finally-close here. The run generator raising
            # must surface through the DRIVER task (the closer's await
            # turns it into the client's error event); closing the tail
            # at generator-end would let a disconnect-cancelled
            # generator's own finally end the stream silently while the
            # run lives on - and a silent end is exactly the wedge this
            # fix removes. The closer task owns the single close.
            async for item in agen:
                # #1223 review (Minor): stop buffering after the tail
                # detaches. The client is gone - no reader will take
                # another item - but the run must STILL be consumed to
                # settlement (claim release + durable commit live in
                # the generator's finallys). Skipping the put keeps a
                # long tool's post-disconnect output from piling into
                # the unbounded queue the driver holds until it ends.
                if not same_loop_detached.is_set():
                    await tail_q.put(item)
                yield item

        # start_server_run receives a FACTORY (a plain callable, not an
        # async generator function): it is invoked on the driver's loop
        # and the RETURNED async generator is consumed. Passing the
        # generator function itself would take the iterator branch and
        # the run's first step would happen on the CALLER's iteration
        # timing, not the driver's.
        def _tail_factory():
            return _same_loop_tail()

        # #1223 review round 3 (bot follow-up): the SAME-LOOP branch
        # must REFUSE a competing send, not adopt. start_server_run
        # returns the EXISTING live task for a second caller (the
        # #1222 adoption shape) - the adopted prompt would never be
        # consumed (its events ride the other response's queue) and this
        # stream would end without a busy error when the first task
        # finished. Refuse as busy on THIS response's queue: the same
        # contract the LAN handoff's busy branch delivers.
        from backend.agent.loop import _server_runs

        entry = _server_runs.get(conversation_id)
        if entry is not None and not entry["task"].done():
            busy = json.dumps({
                "type": "error",
                "message": "a turn is already running in this conversation",
                "fatal": False,
                "kind": "busy",
            }) + "\n"

            async def _busy_tail():
                yield busy

            return _busy_tail()

        task = start_server_run(conversation_id, _tail_factory)

        async def _mirror_tail():
            while True:
                try:
                    item = tail_q.get_nowait()
                except asyncio.QueueEmpty:
                    # Drained: end only on the flag - never wait on a
                    # sentinel a failed closer could not write.
                    if done_flag.is_set():
                        return
                    await asyncio.sleep(0.01)
                    continue
                if item is None:
                    return
                yield item

        # Signal the mirror's end on EVERY outcome of the exact task
        # start_server_run returned: success ends the stream silently,
        # an unexpected failure crosses as an NDJSON error event (the
        # remote driver's discipline, #1222 review), cancellation - the
        # lifecycle/explicit-stop path - ends silently.
        async def _close_mirror() -> None:
            try:
                # #1223 review (Major): the await is SHIELDED. A client
                # disconnect cancels this closer task with the tail
                # (mirror guard's finally); an unshielded `await task`
                # propagates that cancellation INTO the driver - the
                # driver is cancelled by a network event, the one thing
                # #1201 forbids. The shield keeps the closer's own
                # cancellation local; explicit lifecycle cancellation
                # still targets the driver task directly.
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # THIS closer task was cancelled (tail teardown) - the
                # driver keeps its fate. If the DRIVER was cancelled
                # (lifecycle/explicit stop, raised through the shield),
                # that arrives here too: end the stream silently.
                _write_done()
                return
            except BaseException as e:  # noqa: BLE001 - the error travels to the client
                try:
                    tail_q.put_nowait(json.dumps({
                        "type": "error",
                        "message": f"{type(e).__name__}: {e}",
                        "fatal": True,
                    }) + "\n")
                except Exception:  # noqa: BLE001 - teardown must never raise
                    pass
                _write_done()
                return
            _write_done()

        closer = asyncio.get_running_loop().create_task(_close_mirror())

        async def _mirror_tail_guarded():
            try:
                async for item in _mirror_tail():
                    yield item
            finally:
                # A client disconnect tears down THIS tail only: the
                # driver keeps consuming the run. The closer task is
                # cancelled with the tail so it cannot linger.
                # #1223 review (Minor): latch the detachment so the
                # tail generator stops buffering into the unbounded
                # queue (the driver keeps consuming to settlement).
                same_loop_detached.set()
                _write_done()
                closer.cancel()

        return _mirror_tail_guarded()
    # Bounded handoff: the pump waits on put while the buffer is full
    # (bounded backpressure for a CONNECTED, consuming client). The wait
    # is cancellable - a disconnect against a FULL queue must exit the
    # put immediately (CancelledError is a BaseException; without the
    # dedicated except the pump would block inside q.put forever and the
    # tail would never finish unwinding).
    q: queue.Queue = queue.Queue(maxsize=512)
    _QUEUE_STATE_OPEN = 0
    _QUEUE_STATE_CLOSED = 1
    q.state = _QUEUE_STATE_OPEN
    _DONE = object()
    # #1223 review (Minor, test-shape): set after the pump's EOF attempt
    # (the sentinel write + close flag) - a regression test can wait for
    # the EOF attempt to have HAPPENED before its next read, instead of
    # betting on the generator's end ordering. Production never reads.
    eof_attempted = threading.Event()
    global _last_tail_eof
    _last_tail_eof = eof_attempted
    pump_task: list = []
    # #1222 review (Major): completion is a FLAG, not a queue slot. The
    # old shape wrote the _DONE sentinel into the bounded queue with a
    # 0.5s timeout and dropped it on Full - a driver that finished with
    # the queue occupied and a reader paused past the timeout lost the
    # ONLY end-of-stream signal and polled an empty queue forever. Both
    # sides (pump end, tail teardown) set this flag; the reader checks
    # it whenever the queue drains empty, AFTER the buffered data.
    done_flag = threading.Event()
    # #1222 review (button-up, Major): a put already PARKED on a full
    # queue must wake the moment the tail detaches - not pay its full
    # timeout per parked item. The tail's finally sets `detach` (a
    # threading.Event, settable from any thread); the parked put waits
    # on it INSTEAD of the blind 0.5s timeout, so detachment ends the
    # wait immediately. The timeout stays only as the safety net for a
    # put that was already inside q.put when detach fired.
    detach = threading.Event()
    # #1223 review (Major, residual): the BUSY refusal flag, set when
    # the handoff finds a foreign live driver. It lives at the TAIL's
    # scope, NOT inside _tail_stream: _pump is a SIBLING function (its
    # scope chain is _server_owned_tail only) and reads this flag when
    # the handoff published no driver - a local of _tail_stream was a
    # free variable there and raised NameError on the busy path.
    busy_refused = threading.Event()
    # #1223 review round 3 (bot follow-up, Major): the ADMISSION lock.
    # The handoff's detach-check + busy-check + driver-start (the
    # primary thread) and the pump's exhaustion decision (the caller
    # thread) are two decisions about the SAME response that must not
    # interleave: the GIL can deschedule the primary thread between the
    # detach check and start_server_run, letting the pump time out,
    # raise, and detach in the gap - then the driver starts anyway, an
    # orphaned turn with no reader. One lock makes [check+start] and
    # [timeout-decision] mutually exclusive. Held only for the
    # synchronous check/start (no await inside), the same discipline as
    # the registry's threading lock.
    admission_lock = threading.Lock()
    # Set by the pump UNDER the lock when it decides to end this
    # response with the exhaustion error, BEFORE the raise. The error
    # crosses the queue and detach propagates through the cleanup chain
    # asynchronously - a window where the tail is ending but detach is
    # not yet set. The admission reads this flag as an absolute stop (no
    # latch exception): once the response is decided, no driver starts.
    response_ending = threading.Event()
    # #1222 review (button-up, test-shape): the park checkpoint. Set
    # the first time a put finds the queue FULL and starts waiting -
    # the test that proves the prompt-exit waits on THIS, not on a
    # sleep, so the disconnect genuinely lands against a parked put.
    # Published on the module for the test's reach (a leaked reference
    # is one event object, bounded).
    park_observed = threading.Event()
    global _last_tail_park
    _last_tail_park = park_observed

    def _park_put(item) -> None:
        """Run ON the executor thread: wait for a queue slot OR for the
        tail's detachment, whichever comes first. A detached tail has no
        reader - the item is dropped, not parked (#1222 review
        button-up: the prompt-exit path for a put already in flight)."""
        while not detach.is_set():
            try:
                q.put(item, timeout=0.05)
                return
            except queue.Full:
                park_observed.set()
                continue

    async def _put_bounded(item) -> None:
        while True:
            # #1222 review (Minor): check CLOSED/DETACH BEFORE the put -
            # after a disconnect there is no reader to free a slot, and
            # every put on a full queue would otherwise pay the full
            # timeout before the state check could drop it.
            if q.state > _QUEUE_STATE_OPEN or detach.is_set():
                return
            try:
                # Park on the detach event, not on a blind timeout: the
                # executor thread waits for a slot OR detachment, and
                # the tail's finally sets `detach` so the wait ends the
                # instant the client is gone (#1222 review button-up).
                # The 0.5s timeout remains as the safety net for the
                # window between the state check and the park.
                await asyncio.to_thread(_park_put, item)
                return
            except queue.Full:
                if q.state > _QUEUE_STATE_OPEN or detach.is_set():
                    return
            except RuntimeError:
                # The default executor shut down (test teardown): the
                # queue can never drain again - drop the item and exit
                # instead of looping on a dead executor.
                return

    async def _pump(task_cell, handoff_ready) -> None:
        """Wait for the driver's end and close the queue. The driver task
        owns the run; this pump only learns when it finished. The task
        lives on the PRIMARY loop, so its done-future is awaited from
        THIS (caller's) loop through a threadsafe handoff - never by
        awaiting the foreign task directly (cross-loop RuntimeError).

        #1222 review (Major): completion comes from the PER-RESPONSE
        completion handle - the exact task this response started - NOT
        from a registry lookup. The old shape polled
        ``server_run_task(conversation_id)`` for up to 2s and read a
        missing entry as completion: a fast driver that had already
        popped its entry ended the stream on the polling budget, and a
        delayed driver (entry not yet published) could be cut short
        before the run emitted anything. ``start_server_run`` now
        publishes the entry SYNCHRONOUSLY, so the handle is the task
        itself from the first moment.

        #1223 review round 3 (bot follow-up, Major): the bounded
        fallback no longer polls the SHARED registry either - it waits
        on THIS response's handoff sentinel (``_ready``, set by the
        handoff's finally AFTER it published or refused into the
        ``driver_task`` cell) and then reads the cell. The registry
        read was the adoption vector: a sentinel timeout with a
        FOREIGN driver live (another POST's run) let the poll select
        that driver and hold this stream open until the unrelated run
        finished. The cell can only ever hold THIS response's handoff
        result; exhaustion stays an error, never a silent EOF."""
        try:
            task = task_cell[0] if task_cell else None
            if task is None:
                # #1223 review (Major): a BUSY refusal or a cancelled
                # handoff - this response started no driver (the busy
                # line is already on the queue, or detach was set).
                # End the stream here: the busy reader exits on the
                # queue's close; the cancelled handoff must never fall
                # into the fallback below and adopt a FOREIGN driver's
                # task.
                if busy_refused.is_set():
                    return
                # #1223 review round 3 (bot follow-up, Major): the
                # sentinel timed out while the tail is STILL ATTACHED -
                # the handoff has not run (or ran without publishing).
                # Wait for THIS response's handoff outcome on the
                # per-response sentinel (set by the handoff's finally
                # AFTER it published or refused into the cell), then
                # read the CELL - never the shared registry. The old
                # registry poll was the adoption vector: a FOREIGN
                # driver (another POST's live run) got selected here and
                # this stream stayed open until the unrelated run
                # finished. The cell can only ever hold THIS response's
                # handoff result: None after the sentinel = the handoff
                # refused or published nothing. Exhaustion stays an
                # ERROR, never a silent EOF.
                await asyncio.to_thread(handoff_ready.wait,
                                        _HANDOFF_FALLBACK_WINDOW)
                # A handoff that ran DURING the fallback window may
                # have refused (busy or detach): its refusal ends the
                # stream cleanly (the busy line is on the queue; the
                # detach refusal closed it) - never read that as the
                # exhaustion error below.
                #
                # #1223 review round 3 (bot follow-up, Major): the
                # exhaustion DECISION runs under the tail's ADMISSION
                # LOCK, serialized against the handoff's [check+start].
                # The decision sets response_ending UNDER the lock,
                # before the raise: the error crosses the queue and
                # detach propagates through the cleanup chain
                # asynchronously - without the flag the handoff could
                # admit a driver in that gap (the bot's race: the GIL
                # switches between the detach check and the driver
                # start). The raise stays OUTSIDE the lock (the error
                # crosses the queue; the lock is never held across an
                # await - the sentinel wait above is deliberately
                # outside too).
                with admission_lock:
                    if busy_refused.is_set():
                        return
                    task = task_cell[0] if task_cell else None
                    if task is None:
                        response_ending.set()
                if task is None:
                    raise RuntimeError(
                        "server-run driver task not published within the handoff window")
            # #1222 review (Minor): the callback must be REGISTERED
            # and SETTLE on their owning loops. The driver task lives
            # on the PRIMARY loop; `done` is a future of THIS (LAN)
            # loop. The old shape registered the callback from the
            # LAN loop and set `done` directly from the primary
            # loop's callback - a cross-loop future set (RuntimeError
            # under debug mode; the waiter could stay pending after
            # the future was marked done). Register on the primary
            # loop, marshal the settlement onto THIS loop.
            done = asyncio.Future()

            def _settle() -> None:
                if done.done():
                    return
                try:
                    if task.cancelled():
                        done.set_exception(asyncio.CancelledError())
                    elif task.exception() is not None:
                        done.set_exception(task.exception())
                    else:
                        done.set_result(None)
                except RuntimeError:
                    # This loop is closing (teardown): the tail ends
                    # by its own cancellation, nothing more.
                    pass

            def _on_primary_done(_t) -> None:
                # Runs ON the primary loop (the task's own loop):
                # cross the settlement to the LAN loop threadsafe.
                try:
                    this_loop.call_soon_threadsafe(_settle)
                except RuntimeError:
                    # The LAN loop is closing: nothing left to wake.
                    pass

            if primary is asyncio.get_running_loop():
                task.add_done_callback(_on_primary_done)
            else:
                # The driver task may not be done YET when the
                # callback is registered - add_done_callback fires it
                # immediately for a finished task, ON THIS (caller's)
                # loop, where call_soon_threadsafe back to the LAN
                # loop would be a no-op cross. Handle both from the
                # primary loop instead.
                def _register() -> None:
                    task.add_done_callback(_on_primary_done)

                try:
                    primary.call_soon_threadsafe(_register)
                except RuntimeError:
                    # The primary loop is closing (teardown): the
                    # pump's finally still ends the stream.
                    pass
            try:
                await asyncio.shield(done)
            except asyncio.CancelledError:
                # The tail is being torn down (client gone); the
                # driver keeps running - that is the whole point.
                return
        except BaseException as e:  # noqa: BLE001 - the error travels to the client
            await _put_bounded(e)
        finally:
            # Mark closed FIRST: the tail's own finally sets the same
            # flag; a concurrent set from both sides could otherwise
            # write _DONE twice, and the tail would then block in
            # q.get until a later run writes _DONE - flaky hangs.
            q.state = _QUEUE_STATE_CLOSED
            # Wake any put parked on the full queue: the pump is ending,
            # a parked item would otherwise pay its timeout (#1222
            # review button-up).
            detach.set()
            try:
                # Best-effort sentinel for the fast path (queue-ordered
                # after the buffered data). The GUARANTEE is done_flag:
                # a full queue can no longer drop the end-of-stream
                # signal (#1222 review).
                q.put_nowait(_DONE)
            except queue.Full:
                pass
            done_flag.set()
            # #1223 review: the EOF attempt has HAPPENED (sentinel write
            # attempted, close flag set) - regression tests wait here
            # before their next read, instead of betting on the
            # generator's end ordering.
            eof_attempted.set()

    async def _tail_stream():
        # The driver task is created on the PRIMARY loop (the run's
        # events, cancel event and ask-user futures must live there);
        # the pump below only waits and crosses events back to this loop.
        from backend.agent.loop import start_server_run

        def _tail_factory():
            # A factory: the tail generator is CREATED on the driver's
            # loop, so its first-step side effects bind there. The body
            # YIELDS (an async def without yield is a coroutine function -
            # that was the bug this comment replaced).
            async def _tail():
                async for item in agen:
                    await _put_bounded(item)
                    yield item

            return _tail()

        # The per-response completion handle (#1222 review): the exact
        # task THIS response started, captured the moment the handoff
        # runs on the primary loop. The pump waits on THIS - never on a
        # registry lookup whose missing entry could be misread.
        # LIST, not a bare name: a cross-thread nonlocal write has no
        # visibility guarantee on the reader thread (CPython got away
        # with it for years, but the handoff's publish and this
        # function's read are separate threads with no happens-before
        # edge between them - the flaky 'handoff window' reads of None
        # came from exactly that). A list cell read through the same
        # call_soon_threadsafe channel as the write is ordered.
        driver_task: list = []

        _ready = threading.Event()
        # `busy_refused` lives at the tail's scope (next to `detach`),
        # NOT here: _pump reads it and is NOT nested in this function.

        def _detach_tail() -> None:
            """#1223 review (Major): the tail's teardown, callable from
            ANY scope that can fail before the read loop's own finally
            runs (a disconnect during the handoff's sentinel wait). The
            driver keeps its fate; its later puts return without
            waiting."""
            q.state = _QUEUE_STATE_CLOSED
            detach.set()
            try:
                q.put_nowait(_DONE)
            except queue.Full:
                pass
            done_flag.set()

        async def _drive_on_primary() -> None:
            # start_server_run takes the FACTORY (not its call result):
            # it invokes it on the driver's loop and consumes the
            # returned async iterator. The task is published SYNCHRONOUSLY
            # into the registry (loop.py), so the pump's registry lookup
            # finds it the moment the driver coroutine first runs - a
            # missing entry is never read as completion (#1222 review).
            #
            # #1223 review (Major): a live entry for this conversation
            # belongs to a DIFFERENT POST's run. The old shape adopted
            # it as this response's handle: the adopted prompt never ran
            # (its events ride the OTHER response's queue) and this
            # stream ended with a clean EOF when the foreign turn
            # finished. Restore the pre-#1201 contract: refuse as busy -
            # the busy line goes on THIS response's queue, the pump ends
            # right after it, and no driver is started or replaced.
            from backend.agent.loop import _server_runs

            # #1223 review round 3 (bot follow-up): a LATE handoff must
            # not start a turn after this response ended. The sentinel
            # wait can time out (a starved primary loop) with the
            # handoff still pending; the pump ends on the timeout with
            # no driver of its own, and the tail's finally has already
            # detached. When the handoff finally runs, it must refuse:
            # a late driver with no reader would park against a dead
            # queue, and the conversation's claim belongs to whoever
            # won it. The detach check rides AHEAD of the busy check -
            # a detached tail never starts anything, timeout or not.
            #
            # The test-shape exception: a disconnect test cancels the
            # tail and then releases the RUN so the driver can be
            # observed completing against the detached tail (the
            # #1201 contract - the driver keeps its fate). The latch
            # below marks that observation shape; production never
            # sets it (the tail's finally detaches and the response
            # ends - nothing later needs starting). The latch is the
            # MODULE global (the test pre-sets it before the POST; the
            # tail publishes a fresh one per request below).
            # #1223 review round 3 (bot follow-up): the admission
            # decision (detach/busy check + driver start) runs under the
            # TAIL's ADMISSION LOCK - one critical section, no await
            # inside (the same discipline as the registry's threading
            # lock). The bot's follow-up race: the GIL can deschedule
            # the primary thread BETWEEN the detach check and
            # start_server_run, letting the caller loop time the sentinel
            # out, raise the exhaustion error and detach in the gap -
            # then the driver starts anyway, an orphaned turn with no
            # reader. The lock makes [check+start] mutually exclusive
            # with the pump's exhaustion decision (which sets
            # ``response_ending`` under the SAME lock before raising),
            # so a decided-to-end response can never admit a driver.
            #
            # ``response_ending`` is the ABSOLUTE stop (no latch
            # exception): once the pump has decided the response ends
            # with the exhaustion error, a driver must never start -
            # that decision post-dates any client disconnect this
            # handoff could honour. The detach refusal itself still
            # honours the observation latch below (the test-shape
            # exception; production never sets it).
            with admission_lock:
                if (response_ending.is_set()
                        or (detach.is_set()
                            and not (_observing_detached_tail is not None
                                     and _observing_detached_tail.is_set()))):
                    driver_task.append(None)
                    busy_refused.set()
                    return
                entry = _server_runs.get(conversation_id)
                if entry is not None and not entry["task"].done():
                    busy = json.dumps({
                        "type": "error",
                        "message": "a turn is already running in this conversation",
                        "fatal": False,
                        "kind": "busy",
                    }) + "\n"
                    try:
                        q.put_nowait(busy)
                    except queue.Full:
                        pass
                    driver_task.append(None)
                    busy_refused.set()
                    return
                driver_task.append(start_server_run(conversation_id, _tail_factory))

        async def _drive_and_signal() -> None:
            # The handoff both branches schedule: run it, then wake the
            # waiter (a THREAD wait - see the branches below).
            #
            # #1223 review (Major): the handoff runs under its own
            # cleanup scope. The old shape let a client disconnect
            # during the _ready.wait below skip the pump AND the tail's
            # finally - detach was never set, so a driver filling the
            # 512-slot queue parked with no reader while holding its
            # claim. A cancelled handoff now detaches (the driver's
            # later puts return without waiting) and still refuses to
            # start a second driver.
            try:
                await _drive_on_primary()
            except asyncio.CancelledError:
                _detach_tail()
                busy_refused.set()
                raise
            finally:
                _ready.set()
                # #1223 review round 3 (bot follow-up, test-shape): the
                # handoff-completion checkpoint - set only AFTER the
                # handoff fully ran (published or refused). A test that
                # releases the handoff waits on THIS before asserting,
                # instead of a FIFO probe that only proves scheduling
                # order. Production never reads.
                _last_tail_handoff_done.set()

        # #1223 review (Minor, test-shape): announce the handoff
        # SCHEDULING boundary - the delayed-handoff regression test
        # waits on this to prove the POST reached the handoff before it
        # opens the gate. Production never reads.
        # The observation latch is a PER-REQUEST flag, published on the
        # module for the test's reach (the same channel as the handoff
        # checkpoint): the test sets it BEFORE the POST, and THIS tail
        # reads it when its handoff runs. A fresh Event per tail - a
        # stale set from a previous tail must never exempt THIS tail's
        # handoff; production never sets it.
        global _last_tail_handoff_scheduled, _observing_detached_tail
        global _last_tail_handoff_done
        _last_tail_handoff_scheduled = threading.Event()
        handoff_scheduled = _last_tail_handoff_scheduled
        # The completion checkpoint is a FRESH event per tail (a stale
        # set one from a previous request would false-positive the
        # wait - the same discipline as the scheduled checkpoint).
        _last_tail_handoff_done = threading.Event()
        # The test pre-sets the module latch BEFORE the POST; this tail
        # ADOPTS it (the observation shape is per-request, and the
        # handoff closure reads the module global at run time).
        if _observing_detached_tail is None or not _observing_detached_tail.is_set():
            _observing_detached_tail = threading.Event()

        # #1223 review (Major, residual): the handoff schedule AND the
        # sentinel wait now run INSIDE the cleanup scope below - a
        # disconnect landing during either _ready.wait reaches the
        # scope's finally (detach + pump cancel) instead of skipping
        # both. The old shape left the waits above the try.
        pump = None
        try:
            if primary.is_running():
                # Production shape: the primary loop runs in its own thread;
                # schedule the driver across from this (caller's) loop.
                #
                # WAIT for the handoff's sentinel before creating the pump
                # (#1222 review CI flake): the old shape scheduled the
                # handoff and created the pump immediately, betting the
                # handoff's synchronous registry publish would beat the
                # pump's defensive poll. On a loaded runner the primary
                # thread can be OS-starved for seconds (2-vCPU CI boxes
                # run 2 xdist workers + this thread + the caller's loop),
                # and the bet lost: the poll exhausted and the tail died
                # with 'driver task not published within the handoff
                # window' while the run was fine. The wait is a THREAD
                # wait (to_thread), immune to the caller loop's schedule;
                # a generous budget turns extreme-load slowness into a
                # slow start instead of a false error. The pump's poll
                # stays as the last-resort fallback.
                try:
                    primary.call_soon_threadsafe(asyncio.ensure_future,
                                                 _drive_and_signal())
                except RuntimeError:
                    # The primary loop closed between the check and the
                    # call: the pump's poll is the only path left.
                    pass
                else:
                    # #1223 review (Minor, test-shape): the handoff is now
                    # SCHEDULED on the primary loop - announce it (the
                    # delayed-handoff test waits here before opening the
                    # gate).
                    handoff_scheduled.set()
                    await asyncio.to_thread(_ready.wait, _HANDOFF_SENTINEL_TIMEOUT)
            else:
                # Tests hand over a not-yet-running loop: the primary thread
                # is blocked in run_forever, so hand the driver over with
                # call_soon_threadsafe (the primary thread wakes and runs
                # it) and wait for the sentinel THIS handoff sets before
                # starting the pump.
                #
                # Wait for a sentinel THIS handoff sets - not for the
                # registry entry: a previous response's driver on this
                # conversation can still occupy the entry when this
                # handoff has not run yet, so "entry exists" captures the
                # WRONG task (or None, when the previous driver pops its
                # entry inside the wait) and the pump falls into its
                # defensive poll against the same race - the flaky
                # 'not published within the handoff window' red this
                # replaces. _drive_on_primary is identity-guarded, so the
                # task the sentinel waits on is THIS response's driver,
                # never a predecessor's.
                try:
                    primary.call_soon_threadsafe(asyncio.ensure_future,
                                                 _drive_and_signal())
                except RuntimeError:
                    pass
                else:
                    # #1223 review (Minor, test-shape): same scheduling
                    # announcement as the running-loop branch above.
                    handoff_scheduled.set()
                    await asyncio.to_thread(_ready.wait, _HANDOFF_SENTINEL_TIMEOUT)
            # The handle: whatever the handoff published (the sentinel
            # wait above guarantees it ran in the not-yet-running
            # branch; the pump's defensive poll covers a delayed handoff
            # otherwise).
            #
            # #1223 review (Major): the handoff AND the read loop share
            # one cleanup scope - the scope starts ABOVE the schedule,
            # so a disconnect during either _ready.wait reaches the
            # finally: detach is set (the driver's later puts return
            # without waiting) and the pump, if it was created, is
            # cancelled. The old shape left the waits outside, and a
            # cancellation landing there skipped BOTH the pump and the
            # read loop's finally - a driver filling the queue parked
            # with no reader while holding its claim. The handoff task's
            # own cleanup (_drive_and_signal) detaches when IT is
            # cancelled.
            pump = asyncio.create_task(_pump(driver_task, _ready))
            pump_task.append(pump)
            while True:
                try:
                    item = q.get_nowait()
                except queue.Empty:
                    # Queue drained: completion is the FLAG, checked
                    # AFTER the buffered data - a sentinel the full
                    # queue could not carry no longer strands the
                    # reader (#1222 review).
                    if done_flag.is_set():
                        return
                    # Bounded poll: a to_thread get with a timeout lets
                    # a disconnect cancel the wait promptly; a plain
                    # sleep(0.5) between drains cannot.
                    try:
                        item = await asyncio.to_thread(q.get, True, 0.5)
                    except queue.Empty:
                        continue
                if item is _DONE:
                    return
                if isinstance(item, BaseException):
                    # #1222 review (Minor): the pump crosses driver
                    # failures on the queue as ITEMS; yielding the
                    # exception object as NDJSON body content is not a
                    # valid chunk. Raise it instead (the old bridge's
                    # behavior) - the finally below tears down this tail
                    # only; the driver keeps its fate.
                    raise item
                yield item
        finally:
            # A client disconnect (or a normal end) tears down THIS tail
            # only: the pump's queue is abandoned and the driver task on
            # the primary loop keeps consuming the run to completion.
            # `pump` may be unbound (cancellation landed before its
            # creation - inside the schedule/wait this scope now covers):
            # cancel only what exists.
            _detach_tail()
            if pump is not None:
                pump.cancel()

    return _tail_stream()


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
        folder = resolve_path(body.workspace, ".yaah-attachments", for_write=True)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    folder.mkdir(parents=True, exist_ok=True)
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
    create_conversation,
    delete_agent as db_delete_agent,
    delete_conversation,
    delete_instruction,
    get_agent as db_get_agent,
    get_agent_for_conversation,
    list_agents as db_list_agents,
    list_instructions,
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
        "instructions": instructions,
        "chat_title": (conv or {}).get("title") or agent["name"],
    }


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
    subbed: set[int] = set()

    def _subscribe(conv_id: int) -> None:
        if not _session_still_valid():
            raise PermissionError("session revoked")
        hub_mod.subscribe(conv_id, session)
        subbed.add(conv_id)

    def _unsubscribe(conv_id: int) -> None:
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
            try:
                conv_id = int(frame.get("conversation_id") or 0)
            except (TypeError, ValueError):
                conv_id = 0
            if kind == "subscribe" and conv_id > 0:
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
            elif kind == "unsubscribe" and conv_id > 0:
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
    # #1139: the retired knobs are rejected by extra="forbid" at the parse
    # above (mapped to a 400); a full-record replace leaves their stored
    # (dead) columns untouched.
    stype, spec = scheduler_mod.normalize_schedule(body.schedule_type, body.schedule_spec or {})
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
        # A schedule edit restarts the clock from now (never immediate).
        "next_fire_at": scheduler_mod.compute_next_fire(stype, spec).isoformat(timespec="seconds"),
    }
    record = await db_update_agent(agent_id, fields)
    if record["name"] != existing["name"] and existing.get("conversation_id"):
        # Keep the pinned chat's title in sync with the agent name.
        await update_conversation(existing["conversation_id"], title=record["name"])
    if existing.get("enabled") and not record.get("enabled"):
        # Pausing a mid-run agent stops that run too: the user unchecking
        # "enabled" expects the agent to go quiet now, not after the current
        # turn winds down (the run settles through its normal cancel path).
        conv_id = record.get("conversation_id")
        if conv_id and agent_is_running(conv_id):
            scheduler_mod.cancel_agent_run(conv_id)
            scheduler_mod.clear_retry_state(agent_id)
    await scheduler_mod.ensure_scheduled()
    return await _agent_view(record)


@app.delete("/api/agents/{agent_id}")
async def api_agents_remove(agent_id: str):
    """Delete an agent. Per spec the pinned chat goes too (the UI confirms
    first); no client ever asks to keep the transcript."""
    existing = await db_get_agent(agent_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="agent not found")
    await db_delete_agent(agent_id)
    conv_id = existing.get("conversation_id")
    if conv_id:
        await delete_conversation(conv_id)
    return {"ok": True}


@app.post("/api/agents/{agent_id}/run")
async def api_agents_run(agent_id: str, one_shot: bool = False):
    """Run an agent right now ("Run now" covers testing; the regular
    schedule advances from this fire).

    one_shot=true (#199): a deliberate single run of a paused or enabled
    agent that NEVER advances (or resurrects) next_fire_at — the schedule
    is only moved by due ticks and by the resume path. A paused agent
    stays paused."""
    agent = await db_get_agent(agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="agent not found")
    outcome = await scheduler_mod.fire_agent(agent, one_shot=one_shot)
    if outcome == "gone":
        raise HTTPException(status_code=409, detail="agent chat was deleted")
    if outcome == "disabled":
        raise HTTPException(status_code=409, detail="agent is disabled (resume it to run)")
    if outcome == "busy":
        raise HTTPException(status_code=409, detail="agent chat is mid-turn")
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
        rel = child.relative_to(root).as_posix()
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
    dirpath = (root / path).resolve()
    if dirpath != root and root not in dirpath.parents:
        raise HTTPException(status_code=400, detail="path escapes workspace")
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
    """Containment-checked existence probe for chat path linkification (#258).

    True only for an existing FILE whose resolved location stays inside the
    workspace — a path escaping the workspace must never become a link (the
    probe deliberately answers False rather than 400 so a malicious message
    can't distinguish outside paths from missing ones)."""
    host = _workspace_host(workspace)
    if host is not None:
        res = await host.proxy(
            "GET",
            "/api/files/exists",
            params={"workspace": _host_ws(host, workspace), "path": path},
        )
        return _proxy_result(res)

    root = workspace_root(workspace)
    if not root.exists():
        return {"exists": False}
    target = (root / path).resolve()
    if target != root and root not in target.parents:
        return {"exists": False}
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
    save_config(updates)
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
            remote_rows = await _proxy_or_503(session, "GET", "/api/remote/conversations", detail="remote device unavailable")
            for row in remote_rows:
                conv_id = str(row["id"])
                messages = await _proxy_or_503(session, "GET", f"/api/remote/conversations/{conv_id}/messages", detail="remote device unavailable")
                await upsert_remote_conversation(host_id, row, messages)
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
    try:
        sync_result = await api_remote_device_sync_pending(host_id, conversation_id)
        if sync_result.get("pending", 0):
            raise HTTPException(
                status_code=409,
                detail={"code": "pending_sync_conflict", "pending": sync_result["pending"], "conflict": sync_result.get("conflict")},
            )
        snapshot = await _proxy_or_503(session, "GET", f"/api/remote/conversations/{conversation_id}/snapshot", detail="could not refresh remote conversation")
        await upsert_remote_conversation(host_id, snapshot["conversation"], snapshot["messages"])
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
    tables. Streaming NDJSON, same shapes as /api/agent/{id}.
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

    # #1201/#1202 (ADR-0036): a server task owns the remote-owned turn.
    # The old shape streamed the generator straight into the response, so
    # a client disconnect cancelled it mid-finally: the claim could strand
    # (permanent 409 until backend restart) and the durable commit never
    # ran. The driver task consumes the turn to completion; the HTTP
    # stream is a disposable tail whose teardown touches nothing. The
    # driver's cancel event is the turn's cancel signal (explicit cancel
    # and lifecycle only - network silence never cancels).
    from backend.agent.remote_runner import (
        attach_remote_turn_tap,
        start_remote_server_turn,
    )

    # Attach the tail's queue BEFORE the driver starts: create_task
    # defers the driver, but an explicit order removes the race entirely -
    # a fast turn must never finish into an empty tap registry. The tap
    # object is the tail's DIRECT reference to its own state (#1223
    # review): eviction from the bounded retired list can no longer hide
    # the terminal state from this response.
    tail_q, tail_tap = attach_remote_turn_tap(owner_id, conversation_id)

    driver = start_remote_server_turn(
        owner_id, conversation_id, body.message, workspace,
        # #132: a client-supplied bare id would route ambient on the
        # owner machine — qualify it against the local config.
        model_override=qualify_model_scope(body.model_override),
        effort_override=body.effort_override,
        # #1222 review (run-scoped taps): the driver tags this queue as
        # ITS OWN tap on its first step, so the run's close reaches it
        # even when the turn finishes before the pump ever looks.
        pre_attached=tail_q,
    )
    if driver is None:
        # #1223 review round 3 (bot follow-up, Major): the shutdown gate
        # closed between admit() and the driver publish - publish_driver
        # re-checked the gate under the registry lock and refused (claim
        # popped, the not-yet-started task cancelled), so this turn would
        # run outside settlement. Refuse cleanly: detach the tap this
        # response was about to stream and answer the shutdown status.
        # The refusal itself released the claim; no driver ever ran.
        from backend.agent.remote_runner import detach_remote_turn_tap

        detach_remote_turn_tap(owner_id, conversation_id, tail_q, tail_tap)
        raise HTTPException(status_code=503, detail="server is shutting down")

    async def _tail_remote():
        # The initiating client's tail: read the pre-attached queue. A
        # disconnect cancels this generator only - the driver task keeps
        # consuming the turn to completion (claim release + durable
        # commit included).
        from backend.agent.remote_runner import (
            detach_remote_turn_tap,
            tap_state_direct,
        )

        # #1223 review (Minor): the signals each category owes the
        # client, tracked INDEPENDENTLY - a queued turn-level error no
        # longer suppresses the overflow marker or the driver's fatal
        # record, and a delivered copy dedups only itself.
        delivered = {"fatal_error": False, "turn_errors": 0,
                     "overflow": False, "questions": 0,
                     "closed_marker": False}

        def _owed_signals() -> list[str]:
            """The lines the tap still owes this tail, in order: the
            undelivered turn-level errors, the driver's fatal failure
            (deduped only when an ACTUAL queued copy was delivered -
            a turn-level error is not that copy), the pending ask_user
            questions the saturated queue could not carry, then the
            overflow marker (owed on its own flag, last).

            A RETIRED retained list (the close marked the turn ended -
            #1223 round-3 follow-up) delivers nothing here: the owed
            questions were either carried by the queue (counted) or
            belong to a card the closed run can no longer answer. The
            close must not erase the list instead - a tail that is
            still attached and still owed needs the copies (a
            saturated queue drops the exit_plan tool_start and the
            turn parks waiting for it) - but once closed, the erase
            guarantee returns as this skip."""
            closed, error_line, overflowed, questions, turn_errors = \
                tap_state_direct(tail_tap)
            if tail_tap.get("retired"):
                questions = []
            out: list[str] = []
            new_errors = [line for i, line in enumerate(turn_errors)
                          if i >= delivered["turn_errors"]]
            delivered["turn_errors"] = max(delivered["turn_errors"],
                                           len(turn_errors))
            out.extend(new_errors)
            if error_line is not None and not delivered["fatal_error"]:
                # The close's queued copy for THIS tail was skipped
                # (q= pre_attached) or dropped (full queue): the tap
                # record is the delivery. A turn-level error delivered
                # earlier does NOT count - it was never this failure's
                # copy (#1223 review).
                out.append(error_line)
                delivered["fatal_error"] = True
            new_questions = [line for i, line in enumerate(questions)
                             if i >= delivered["questions"]]
            delivered["questions"] = max(delivered["questions"],
                                         len(questions))
            out.extend(new_questions)
            if overflowed and not delivered["overflow"]:
                out.append(json.dumps({
                    "type": "remote_stream_overflow",
                }) + "\n")
                delivered["overflow"] = True
            if tail_tap.get("closed_marker") and not delivered["closed_marker"]:
                # The confirmed closure marker (done/stopped) the
                # saturated queue dropped (#1223 round-3 follow-up):
                # reported on drain so the frontend's retire fires on
                # the CONFIRMED closure, never on a bare EOF. A queued
                # copy delivered in order counts (the main loop sets
                # the flag); this is the drained-tail's only copy.
                # A driver FAILURE speaks for itself: the fatal error
                # line already ended the stream, and the frontend's
                # error path retires the card - a closure marker after
                # it would only confuse the ordering (error LAST).
                if error_line is None:
                    out.append(json.dumps({
                        "type": "remote_turn_closed",
                    }) + "\n")
                delivered["closed_marker"] = True
            return out

        try:
            while True:
                try:
                    line = tail_q.get_nowait()
                except asyncio.QueueEmpty:
                    # Drain complete. #1223 review (Major, residual):
                    # PENDING QUESTIONS ride OUTSIDE the queue - a
                    # saturated queue drops the ask_user tool_start and
                    # the turn PARKS waiting for an answer, while the
                    # tail (this loop) waits for the turn to close
                    # before reporting the owed signals. Deadlock
                    # shape: the question must be delivered WHILE the
                    # tap is still open. Other categories (errors,
                    # overflow, fatal) stay close-time: none of them
                    # parks the turn.
                    closed, _e, _o, _q, _te = tap_state_direct(tail_tap)
                    # #1223 review (Major, residual): pending questions
                    # are delivered on drain EVEN WHILE the tap is open
                    # - a saturated queue drops the ask_user tool_start
                    # and the turn PARKS waiting for an answer, while
                    # the tail waiting for the turn to close would
                    # deadlock the parked dialog. The owed set decides:
                    # deliver only what is NEWLY owed (the delivered
                    # counters advance past every retained copy, so a
                    # re-delivery cannot spin the loop).
                    owed = _owed_signals()
                    if owed:
                        for line in owed:
                            yield line
                        await asyncio.sleep(0.01)
                        continue
                    # End only when the driver marked the tap closed -
                    # never wait on a sentinel a full queue could not
                    # carry (#1222 review).
                    if closed:
                        for owed in _owed_signals():
                            yield owed
                        return
                    await asyncio.sleep(0.01)
                    continue
                if line is None:
                    # The close sentinel is a best-effort ORDERING hint
                    # (it keeps the fast path queue-ordered), NOT the
                    # end: the driver records the failure on the tap and
                    # retires the tap AFTER enqueuing it, so on the error
                    # path the sentinel can land BEFORE the tap is closed
                    # and the error recorded. Fall through to the same
                    # drained-signals check the empty-queue branch makes;
                    # the tap state is the guarantee (#1222 review).
                    closed, _e, _o, _q, _te = tap_state_direct(tail_tap)
                    if closed:
                        for owed in _owed_signals():
                            yield owed
                        return
                    continue
                # A delivered error line: a FATAL one is the driver
                # failure's actual queued copy (dedup the close-time
                # record); a turn-level one only counts toward its own
                # category - it is never the fatal record's copy
                # (#1223 review).
                try:
                    payload = json.loads(line)
                except (ValueError, AttributeError):
                    payload = None
                if isinstance(payload, dict):
                    if payload.get("type") == "error" and payload.get("fatal"):
                        # The driver failure's actual queued copy: the
                        # close-time record is deduped.
                        delivered["fatal_error"] = True
                    elif payload.get("type") == "error":
                        # A turn-level error: counts toward its own
                        # category only - it is never the fatal
                        # record's copy (#1223 review).
                        delivered["turn_errors"] += 1
                    elif payload.get("type") in ("done", "stopped"):
                        # The confirmed closure marker rode the queue
                        # (the fast path): the drained-tail check must
                        # not ALSO emit the tap's copy.
                        delivered["closed_marker"] = True
                    elif payload.get("type") == "tool_start" and \
                            payload.get("name") in ("ask_user", "exit_plan"):
                        # A pending question delivered in order: the
                        # tap's retained copy is already in the client.
                        # #1223 review round 3: exit_plan rides the
                        # RETAINED question path too (kind="question"
                        # in the fan-out) - counting only ask_user let
                        # the close re-deliver a queued exit_plan as an
                        # "owed" copy (the plan card re-opened for a
                        # call already answered or dead).
                        delivered["questions"] += 1
                yield line
        finally:
            detach_remote_turn_tap(owner_id, conversation_id, tail_q,
                                   tail_tap)

    return StreamingResponse(
        _tail_remote(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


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
            result = _proxy_result(await session.proxy("POST", f"/api/remote/conversations/{conversation_id}/commit", json_body={"lease_token": lease["lease_token"], "revision": entry["base_revision"], "commit_id": entry["commit_id"], "conversation": entry["conversation"], "messages": entry["messages"]}))
            await session.proxy("DELETE", f"/api/remote/conversations/{conversation_id}/lease", json_body={"lease_token": lease["lease_token"]})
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
            rows = await _proxy_or_503(session, "GET", "/api/remote/conversations", detail="remote device unavailable")
            conversation = next((row for row in rows if str(row.get("id")) == str(conversation_id)), None)
            if conversation is None:
                raise HTTPException(status_code=404, detail="conversation not found")
            messages = await _proxy_or_503(session, "GET", f"/api/remote/conversations/{conversation_id}/messages", detail="remote device unavailable")
            await upsert_remote_conversation(host_id, conversation, messages)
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
