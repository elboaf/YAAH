"""Endpoint-level regression for #1020: the remote-device turn route must
refuse an unknown or offline device UP FRONT (404/503), like every sibling
route in the same namespace (lease, snapshot, images).

The old shape resolved the workspace, claimed the run slot (#903's grace
window), answered 200 + an NDJSON stream, and let the first stream event
carry the error ("remote owner ... is not connected"). A device that dropped
off the network between the conversation-list refresh and the send produced
a chat bubble whose only feedback was one error line, and the run-slot claim
was burned for that conversation.

The fix checks the saved-device profiles and the live session in the
handler, before any claim. The 404/503 split is deliberately narrow: a
saved-but-offline device is 503, a never-saved device is 404.
"""

import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent import remote as remote_mod
from backend.agent.config import load_config, save_config
from backend.main import app

PASSPHRASE = "turn-route-secret"
HEADERS = {"X-Yaah-Remote": "1", "X-Yaah-Passphrase": PASSPHRASE}


@pytest.fixture
def _isolate(monkeypatch):
    """Passphrase set, no remote sessions, device list fully controlled,
    config restored after. The device list is monkeypatched (not saved) so
    the real config file is never a test fixture."""
    remote_mod.clear_remote()
    saved = load_config()
    monkeypatch.setattr(remote_mod, "get_remote", lambda host_id=None: None)

    devices: list[dict] = []
    monkeypatch.setattr(
        "backend.main._remote_device_profiles", lambda: [dict(d) for d in devices]
    )
    save_config({"remote": {"passphrase": PASSPHRASE}})
    yield devices
    remote_mod.clear_remote()
    save_config(saved)


async def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _no_turn(monkeypatch):
    """The runner must never be reached when the route refuses up front."""
    from backend.agent import remote_runner as runner_mod

    calls = []

    async def fake_turn(*args, **kwargs):  # pragma: no cover - must not run
        calls.append((args, kwargs))
        # #1223 review round 3: the endpoint hands the claim to the
        # driver (claimed=True) and the REAL runner releases it in its
        # finally. This stub replaces the runner, so it must release
        # too - otherwise the claim leaks into later tests (the
        # registry is process-global).
        if kwargs.get("claimed"):
            from backend.agent.remote_run_state import remote_runs
            await remote_runs.release(args[0], args[1])
        yield '{"type": "done"}\n'

    monkeypatch.setattr(runner_mod, "run_remote_turn", fake_turn)
    return calls


@pytest.mark.asyncio
async def test_unknown_device_404s_before_the_claim(_isolate, monkeypatch):
    """A device that was never saved is refused with the namespace's 404,
    before the run slot is claimed or a stream is opened."""
    calls = _no_turn(monkeypatch)

    async with await _client() as c:
        res = await c.post(
            "/api/remote/devices/GHOST-DEVICE/turns/77",
            json={"message": "hello", "workspace": "C:/repo"}, headers=HEADERS,
        )
        assert res.status_code == 404
        assert res.json()["detail"] == "remote device not found"
    assert calls == []


@pytest.mark.asyncio
async def test_offline_saved_device_503s_before_the_claim(_isolate, monkeypatch):
    """A saved device with no live session is refused with 503 — the
    device-dropped-off-the-network case from the issue."""
    calls = _no_turn(monkeypatch)
    _isolate.append({"host_id": "host-a", "url": "http://host"})

    async with await _client() as c:
        res = await c.post(
            "/api/remote/devices/host-a/turns/77",
            json={"message": "hello", "workspace": "C:/repo"}, headers=HEADERS,
        )
        assert res.status_code == 503
        assert res.json()["detail"] == "remote device is offline"
    assert calls == []


@pytest.mark.asyncio
async def test_refused_turn_does_not_burn_the_run_slot(_isolate, monkeypatch):
    """The #903 grace-window claim must survive a refusal: after a 503 on
    the same conversation, a live device's send is still claimable."""
    from backend.agent.remote_runner import remote_runs

    _isolate.append({"host_id": "host-a", "url": "http://host"})
    async with await _client() as c:
        res = await c.post(
            "/api/remote/devices/host-a/turns/78",
            json={"message": "hello", "workspace": "C:/repo"}, headers=HEADERS,
        )
        assert res.status_code == 503
        # Nothing was claimed for the refused turn, so a claim still succeeds.
        assert await remote_runs.claim("host-a", "78")
        await remote_runs.release("host-a", "78")


@pytest.mark.asyncio
async def test_saved_online_device_still_reaches_the_runner(_isolate, monkeypatch):
    """The guard must not swallow the happy path: a saved device with a
    live session proceeds exactly as before."""
    calls = _no_turn(monkeypatch)
    _isolate.append({"host_id": "host-a", "url": "http://host"})

    class _FakeSession:
        host_id = "host-a"

    monkeypatch.setattr(remote_mod, "get_remote", lambda host_id=None: _FakeSession())

    async with await _client() as c:
        res = await c.post(
            "/api/remote/devices/host-a/turns/79",
            json={"message": "hello", "workspace": "C:/repo"}, headers=HEADERS,
        )
        assert res.status_code == 200, res.text
        # #1223 review round 3: the endpoint starts a server-owned driver
        # whose turn releases the claim in its finally. Drain the stream
        # so the driver runs to settlement and the claim does not leak
        # into later tests (the registry is process-global).
        await res.aread()
    assert calls, "a live device's turn must reach the runner"