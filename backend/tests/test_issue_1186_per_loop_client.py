"""Issue #1186: the shared httpx client is per EVENT LOOP, not per process.

A process-lifetime singleton (the #1087 shape) lets httpcore hand a pooled
keep-alive connection to a request running on a DIFFERENT event loop - the
LAN listener's thread loop versus the primary loop. anyio's asyncio backend
keeps a read_event bound to the loop that opened the connection, so the
cross-loop reuse raises "bound to a different event loop" and the turn
dies intermittently.

The real bug needs two live loops sharing one pool; the contract tests here
pin the invariant that makes it impossible: one client object per running
loop, pooling preserved per loop, and the reset seam dropping all loops.
"""

import asyncio
import threading

import pytest

from backend.agent import model_client as mc


class _CountingClient:
    """Stand-in for httpx.AsyncClient that counts constructions."""

    instances: list["_CountingClient"] = []

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        _CountingClient.instances.append(self)


@pytest.fixture(autouse=True)
def _fresh_clients():
    _CountingClient.instances = []
    mc.reset_shared_client()
    yield
    mc.reset_shared_client()


@pytest.fixture()
def _pin_counting_client(monkeypatch):
    monkeypatch.setattr(mc.httpx, "AsyncClient", _CountingClient)


def test_same_loop_reuses_one_client(_pin_counting_client):
    """Pooling contract (#1087): repeated calls on one loop get the SAME
    client object, so httpx can reuse its pooled connections."""

    async def _drive():
        return [mc._new_client() for _ in range(5)]

    clients = asyncio.run(_drive())
    assert all(c is clients[0] for c in clients)
    assert len(_CountingClient.instances) == 1


def test_two_loops_get_distinct_clients(_pin_counting_client):
    """#1186 core: a client built on loop A must never be handed to loop
    B - each loop builds (and keeps) its own, so pooled connections never
    cross loops.

    The loops here are explicit (new_event_loop + run_until_complete) and
    kept alive: id() of a freed object can be reused, so two sequential
    asyncio.run() calls are NOT a reliable two-loop test - CPython
    demonstrably recycles the address of a closed loop."""

    async def _one():
        return mc._new_client()

    loop_a = asyncio.new_event_loop()
    loop_b = asyncio.new_event_loop()
    try:
        client_a = loop_a.run_until_complete(_one())
        client_b = loop_b.run_until_complete(_one())
        # Loop-local pooling: a second call on the SAME loop reuses.
        client_a2 = loop_a.run_until_complete(_one())
    finally:
        loop_a.close()
        loop_b.close()

    assert client_a is not client_b
    assert client_a is client_a2
    assert len(_CountingClient.instances) == 2


def test_two_live_concurrent_loops_share_within_loop(_pin_counting_client):
    """The two-loop shape of the bug, live: a primary loop and a second
    thread loop (the LAN listener's shape) each drive concurrent model
    calls; every client on one loop is that loop's single client, and the
    two loops never see each other's."""
    barrier = threading.Barrier(2)
    seen: dict[str, list] = {"a": [], "b": []}

    async def _drive(tag: str, n: int = 4):
        # Sync with the other loop once, so both loops are demonstrably
        # alive at the same time.
        await asyncio.get_running_loop().run_in_executor(None, barrier.wait)
        for _ in range(n):
            seen[tag].append(mc._new_client())

    def _thread_loop(tag: str):
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            loop.run_until_complete(_drive(tag))
        finally:
            loop.close()

    t = threading.Thread(target=_thread_loop, args=("b",))
    t.start()
    asyncio.run(_drive("a"))
    t.join(timeout=10)

    assert len(seen["a"]) == 4 and len(seen["b"]) == 4
    assert len(set(id(c) for c in seen["a"])) == 1, "loop A drifted clients"
    assert len(set(id(c) for c in seen["b"])) == 1, "loop B drifted clients"
    assert all(a is not b for a in seen["a"] for b in seen["b"]), \
        "a client leaked across loops"
    assert len(_CountingClient.instances) == 2


def test_reset_drops_clients_for_all_loops(_pin_counting_client):
    """The test seam contract: reset_shared_client() clears the map for
    every loop, so the next call on any loop builds a fresh client.
    Explicit loops, kept alive - id() reuse of a freed loop would make
    sequential asyncio.run() calls an unreliable probe."""
    loop_a = asyncio.new_event_loop()
    loop_b = asyncio.new_event_loop()
    try:
        async def _one():
            return mc._new_client()

        first_a = loop_a.run_until_complete(_one())
        first_b = loop_b.run_until_complete(_one())
        assert len(_CountingClient.instances) == 2

        mc.reset_shared_client()
        assert mc._shared_clients == {}, "reset left stale loop entries"

        second_a = loop_a.run_until_complete(_one())
        second_b = loop_b.run_until_complete(_one())
        assert second_a is not first_a
        assert second_b is not first_b
        assert len(_CountingClient.instances) == 4
    finally:
        loop_a.close()
        loop_b.close()


# ---- #1187 review round: finite-loop lifecycle (LAN disable/re-enable) ----


class _CloseTrackingClient:
    """Stands in for httpx.AsyncClient; records aclose() calls."""

    instances: list["_CloseTrackingClient"] = []

    def __init__(self, *args, **kwargs):
        self.closed = False
        _CloseTrackingClient.instances.append(self)

    async def aclose(self):
        self.closed = True


@pytest.fixture()
def _pin_close_tracking(monkeypatch):
    _CloseTrackingClient.instances = []
    monkeypatch.setattr(mc.httpx, "AsyncClient", _CloseTrackingClient)


def test_retire_closes_and_drops_the_loop_client(_pin_close_tracking):
    """A finite loop (the LAN listener's shape) retires its client on the
    way out: the entry leaves the map and aclose() runs. A later call on
    a replacement loop builds a fresh client - the dead one is never
    resurrected or reused."""
    loop = asyncio.new_event_loop()
    try:
        async def _use():
            return mc._new_client()

        client = loop.run_until_complete(_use())
        assert not client.closed
        # Retire from the loop's own thread, before the loop closes.
        loop.run_until_complete(asyncio.sleep(0))  # loop is live
        mc.retire_loop_client(loop)
    finally:
        loop.close()

    assert client.closed, "retire did not close the loop's client"
    assert mc._shared_clients == {}, "retire left the map entry behind"

    # Replacement loop builds its own client; reuse on a LIVE loop is
    # untouched (the second run below reuses within that loop).
    loop2 = asyncio.new_event_loop()
    try:
        async def _twice():
            return mc._new_client(), mc._new_client()

        c2a, c2b = loop2.run_until_complete(_twice())
    finally:
        loop2.close()
    assert c2a is c2b
    assert c2a is not client
    assert len(_CloseTrackingClient.instances) == 2


def test_retire_without_client_is_noop():
    """Retiring a loop that never made a model call changes nothing."""
    loop = asyncio.new_event_loop()
    try:
        mc.retire_loop_client(loop)
        mc.retire_loop_client(loop)  # idempotent, no KeyError
    finally:
        loop.close()
    assert mc._shared_clients == {}


def test_retire_survives_close_failure(_pin_close_tracking, monkeypatch):
    """A transport hiccup during aclose() must not break the teardown
    path: the entry is already dropped, and retire() does not raise."""
    loop = asyncio.new_event_loop()
    try:
        async def _use():
            return mc._new_client()

        client = loop.run_until_complete(_use())

        async def _boom():
            raise RuntimeError("transport gone")

        monkeypatch.setattr(client, "aclose", _boom)
        mc.retire_loop_client(loop)  # must not raise
    finally:
        loop.close()
    assert mc._shared_clients == {}


# ---- #1187 review round 2: lifecycle THROUGH _LanServer._serve ----------
#
# The round-1 tests called retire_loop_client() directly. The reviewer's
# counter was right that this does not exercise the serving loop itself:
# uvicorn 0.32's server.run() wraps serve() in asyncio.run(), which
# creates and closes ITS OWN loop - retiring the thread's loop would
# target the wrong one. _serve now drives serve() on the loop it created,
# and these tests pin that contract through the real _serve path.


class _ServeTrackingServer:
    """Stands in for uvicorn.Server: records which loop serve() ran on,
    then exits like a stopped listener."""

    def __init__(self, config=None):
        self.config = config
        self.should_exit = False
        self.force_exit = False
        self.started = True
        self.served_on = None

    async def serve(self):
        self.served_on = asyncio.get_running_loop()

    def run(self):  # pragma: no cover - _serve must NOT call run() anymore
        raise AssertionError("server.run() must not be used: it hides the loop")


def test_serve_retires_the_client_on_the_serving_loop(_pin_close_tracking):
    """Through the real _serve: a model call pools a client onto the
    serving loop, the listener stops, and the client is closed AND the
    map entry removed before the loop goes away."""
    from backend.agent import lan_host

    server = _ServeTrackingServer()
    mgr = lan_host._LanServer()

    original_serve = _ServeTrackingServer.serve

    async def _serve_and_call(self):
        self.served_on = asyncio.get_running_loop()
        # A model call on the serving loop pools its client.
        mc._new_client()

    _ServeTrackingServer.serve = _serve_and_call
    try:
        mgr._serve(server)
    finally:
        _ServeTrackingServer.serve = original_serve

    assert server.served_on is not None, "serve() never ran"
    assert server.served_on.is_closed(), (
        "_serve must close its loop after retiring the client"
    )
    assert mc._shared_clients == {}, (
        "the serving loop's client survived _serve teardown - the "
        "retire targeted the wrong loop or never ran"
    )
    closed = [c for c in _CloseTrackingClient.instances if c.closed]
    assert len(closed) == 1, "the serving loop's client was not closed"


def test_lan_restart_leaves_no_stale_client(_pin_close_tracking):
    """The disable/re-enable shape: first listener serves and is retired,
    the replacement listener serves on a NEW loop. After the restart the
    map holds exactly one client - the replacement loop's - and the dead
    loop's was closed."""
    from backend.agent import lan_host

    first = _ServeTrackingServer()
    second = _ServeTrackingServer()
    servers = [first, second]

    original_serve = _ServeTrackingServer.serve

    async def _serve_and_call(self):
        self.served_on = asyncio.get_running_loop()
        mc._new_client()

    _ServeTrackingServer.serve = _serve_and_call
    try:
        mgr = lan_host._LanServer()
        mgr._serve(first)   # listener #1 serves, stops, retires
        mgr._serve(second)  # listener #2 (the re-enable) serves, retires
    finally:
        _ServeTrackingServer.serve = original_serve

    assert first.served_on is not second.served_on, (
        "the replacement listener must serve on a new loop"
    )
    assert first.served_on.is_closed() and second.served_on.is_closed(), (
        "each _serve teardown must close its own loop"
    )
    # Both retired: the map is empty after both teardowns, and every
    # client that was built got closed.
    assert mc._shared_clients == {}
    assert all(c.closed for c in _CloseTrackingClient.instances), (
        "a retired loop's client was never closed"
    )
    assert len(_CloseTrackingClient.instances) == 2


def test_retire_closes_on_the_serving_loop_not_a_helper(_pin_close_tracking):
    """retire_loop_client runs the close ON the passed loop (run_until_
    complete), not on a private helper loop - a helper cannot run while
    the serving loop is running in the same thread, and by thread-level
    teardown the serving loop is already closed."""
    loops_that_ran = []

    loop = asyncio.new_event_loop()
    real_ruc = loop.run_until_complete

    def _spy(coro):
        loops_that_ran.append(asyncio.get_event_loop())
        return real_ruc(coro)

    try:
        async def _use():
            return mc._new_client()

        client = loop.run_until_complete(_use())
        loops_that_ran.clear()
        loop.run_until_complete = _spy
        mc.retire_loop_client(loop)
    finally:
        loop.run_until_complete = real_ruc
        loop.close()

    assert client.closed
    assert mc._shared_clients == {}
    # The spy proves retire drove the close through the serving loop's
    # own run_until_complete (no helper loop was involved).
    assert len(loops_that_ran) == 1


# ---- #1247: per-provider trust profiles in the pool ---------------------


def test_insecure_profile_gets_separate_client(_pin_counting_client):
    """#1247: httpx verifies at client construction, so the pool is keyed
    by trust profile too - an insecure call on a loop builds (and keeps)
    its OWN client with verify=False, while the default profile stays
    verified and pooled as before."""

    async def _drive():
        default1 = mc._new_client()
        insecure1 = mc._new_client(insecure=True)
        default2 = mc._new_client()
        insecure2 = mc._new_client(insecure=True)
        return default1, insecure1, default2, insecure2

    d1, i1, d2, i2 = asyncio.run(_drive())
    assert d1 is d2, "default-profile pooling broke"
    assert i1 is i2, "insecure-profile pooling broke"
    assert d1 is not i1, "trust profiles share a client"
    assert len(_CountingClient.instances) == 2
    by_verify = {c.kwargs.get("verify"): c for c in _CountingClient.instances}
    assert by_verify[True] is d1, "default-profile client was built unverified"
    assert by_verify[False] is i1, "insecure-profile client still verifies"


def test_retire_closes_both_profiles(_pin_close_tracking):
    """#1247: retiring a finite loop (LAN teardown) closes the insecure
    profile's client too - the map is emptied for both keys."""
    loop = asyncio.new_event_loop()
    try:
        async def _use():
            return mc._new_client(insecure=True)

        client = loop.run_until_complete(_use())
        mc.retire_loop_client(loop)
    finally:
        loop.close()
    assert client.closed, "retire did not close the insecure-profile client"
    assert mc._shared_clients == {}


def test_reset_drops_both_profiles(_pin_counting_client):
    """reset_shared_client() (the trust-change seam) clears the insecure
    profile too - a settings save that flips the flag must rebuild."""
    loop = asyncio.new_event_loop()
    try:
        async def _one():
            return mc._new_client(insecure=True)

        first = loop.run_until_complete(_one())
        mc.reset_shared_client()
        assert mc._shared_clients == {}, "reset left the insecure profile behind"
        second = loop.run_until_complete(_one())
    finally:
        loop.close()
    assert first is not second
