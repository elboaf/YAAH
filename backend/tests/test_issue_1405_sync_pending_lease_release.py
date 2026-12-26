"""#1405 - the sync-pending replay releases its pending-sync lease on every
exit path.

The queued-commit replay acquires a fresh "pending-sync" lease when the
first commit attempt is refused with lease_invalid_or_expired, retries the
same idempotent commit, then releases. Pre-fix, the release was a bare
await AFTER the retry commit with no try/finally: any raise between the
acquire and the release (a failing retry commit, a transport error on the
release itself) stranded the lease for its full 120-second life, refusing
every host-local write on the conversation (run claims, message
persistence, the agent DELETE route's lease pre-check).

The load-bearing guarantees pinned here:
- retry commit fails -> the lease IS released, the original error still
  propagates (409 lease_invalid_or_expired, not a masked 500);
- retry commit succeeds -> the lease is released exactly once (the
  happy path never regresses);
- the release call itself raises -> the original retry-commit error still
  propagates; the failing release is swallowed (the lease expires on its
  own).
"""

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from backend.agent import remote as remote_mod
from backend.agent.config import load_config, save_config
from backend.db.database import (
    pending_remote_commits,
    queue_remote_commit,
    upsert_remote_conversation,
)
from backend.main import app

HOST_ID = "sync-host"


def _conv_id(request):
    """A per-test conversation id: the redirected config/DB is shared across
    the file, so a shared id would accumulate queued commits between tests
    (test 1 deliberately leaves its failed retry queued)."""
    return request.node.name


@pytest.fixture(autouse=True)
def _no_remote_session():
    remote_mod.clear_remote()
    saved_devices = load_config().get("remote_devices", [])
    save_config({"remote_devices": []})
    yield
    remote_mod.clear_remote()
    save_config({"remote_devices": saved_devices})


async def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _register_with_pending_commit(conv_id):
    """A registered owner session profile plus one queued pending commit."""
    session = remote_mod.RemoteSession("http://host", "secret", {
        "host_id": HOST_ID, "hostname": "Host",
        "protocol": remote_mod.PROTOCOL_VERSION,
    })
    remote_mod.register_remote(session)
    save_config({"remote_devices": [
        {"host_id": HOST_ID, "url": "http://host", "cached_workspaces": []}]})
    conversation = {"id": conv_id, "title": "Chat", "workspace": None,
                    "revision": "r:4"}
    await upsert_remote_conversation(
        HOST_ID, conversation,
        [{"id": 1, "role": "user", "content": "old"}])
    commit_id = await queue_remote_commit(
        HOST_ID, conv_id, "r:4", conversation,
        [{"id": 2, "role": "user", "content": "pending"}])
    return session, commit_id


def _scripted_proxy(calls, commit_response, release_error=None):
    """A session.proxy fake: the first commit is refused with
    lease_invalid_or_expired (the one code the replay retries WITH a fresh
    lease); the retried commit answers `commit_response`; the release
    records (or raises, when `release_error` is set)."""
    state = {"commits": 0}

    async def proxy(method, path, **kwargs):
        calls.append((method, path))
        if path.endswith("/lease") and method == "POST":
            return httpx.Response(200, json={"lease_token": "lease-1"})
        if path.endswith("/commit") and method == "POST":
            state["commits"] += 1
            if state["commits"] == 1:
                return httpx.Response(
                    409, json={"detail": {"code": "lease_invalid_or_expired"}})
            return commit_response
        if path.endswith("/lease") and method == "DELETE":
            if release_error is not None:
                raise release_error
            return httpx.Response(200, json={"ok": True})
        raise AssertionError(path)

    return proxy


async def test_failed_retry_commit_still_releases_the_lease(monkeypatch, request):
    """The stranding shape: retry commit raises -> lease released, original
    error still propagates."""
    session, _commit_id = await _register_with_pending_commit(_conv_id(request))
    calls = []
    failing = httpx.Response(
        409, json={"detail": {"code": "lease_invalid_or_expired"}})
    monkeypatch.setattr(session, "proxy",
                        _scripted_proxy(calls, failing))

    async with await _client() as c:
        res = await c.post(
            f"/api/remote/devices/{HOST_ID}/conversations/{_conv_id(request)}/sync-pending")

    assert res.status_code == 409
    assert res.json()["detail"]["code"] == "lease_invalid_or_expired"
    releases = [call for call in calls
                if call[0] == "DELETE" and call[1].endswith("/lease")]
    assert len(releases) == 1, (
        "the pending-sync lease must be released even when the retry commit "
        f"fails; calls were {calls}"
    )


async def test_happy_path_releases_exactly_once(monkeypatch, request):
    """The control: a retry commit that succeeds releases the lease once
    and the replay acknowledges the commit."""
    session, commit_id = await _register_with_pending_commit(_conv_id(request))
    calls = []
    monkeypatch.setattr(
        session, "proxy",
        _scripted_proxy(calls, httpx.Response(200, json={"revision": "r:5"})))

    async with await _client() as c:
        res = await c.post(
            f"/api/remote/devices/{HOST_ID}/conversations/{_conv_id(request)}/sync-pending")

    assert res.status_code == 200
    assert res.json()["synced"] == 1
    releases = [call for call in calls
                if call[0] == "DELETE" and call[1].endswith("/lease")]
    assert len(releases) == 1
    assert res.json()["pending"] == 0
    assert await pending_remote_commits(HOST_ID, _conv_id(request)) == [], (
        "the successful replay must acknowledge the queued commit"
    )


async def test_failing_release_does_not_mask_the_retry_error(monkeypatch, request):
    """A release that itself raises is swallowed: the retry commit's error
    still propagates unchanged (no 500 masking)."""
    session, _commit_id = await _register_with_pending_commit(_conv_id(request))
    calls = []
    failing_commit = httpx.Response(
        500, json={"detail": {"code": "commit_failed"}})
    monkeypatch.setattr(
        session, "proxy",
        _scripted_proxy(calls, failing_commit,
                        release_error=httpx.ConnectError("release down")))

    async with await _client() as c:
        res = await c.post(
            f"/api/remote/devices/{HOST_ID}/conversations/{_conv_id(request)}/sync-pending")

    assert res.status_code == 500
    assert res.json()["detail"]["code"] == "commit_failed"
    releases = [call for call in calls
                if call[0] == "DELETE" and call[1].endswith("/lease")]
    assert len(releases) == 1, (
        "the release was attempted despite the failing retry commit"
    )