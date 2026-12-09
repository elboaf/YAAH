"""Issue #1109: config.json is rewritten when nothing changed.

Three paths wrote the config on every poll or every turn:
- GET /api/remote/devices (polled every 15 s with Settings open, and on every
  sidebar refresh) rewrote the device profile list unconditionally.
- GET /api/workspaces did the same.
- set_last_workspace ran on EVERY turn with no comparison to the stored value.

The fix: _save_remote_device_profiles skips the write when the profile list
is unchanged (compared against the RAW stored file, not load_config's merged
view), and set_last_workspace skips the write when the stored value already
matches (casefold - the registry dedupes paths case-insensitively).

Acceptance criteria from the issue:
1. With no change in the device list, GET /api/remote/devices does not change
   the modification time of config.json.
2. Two turns in the same workspace cause one write of last_workspace, not two.
3. A change in a device name or in the cached workspace list is still stored.
4. The remote-devices and config tests stay green.
"""

import json
import time

import pytest
from httpx import ASGITransport, AsyncClient

import backend.main as main
from backend.agent import config as cfgmod
from backend.agent import remote as remote_mod
from backend.agent.config import load_config, save_config, set_last_workspace


def CONFIG_PATH():
    """The CURRENT redirected path: config.py binds CONFIG_PATH at import and
    tests patch the module attribute, so read it at call time."""
    return cfgmod.CONFIG_PATH


@pytest.fixture(autouse=True)
def isolated_config(tmp_path):
    """A config file of our own: these tests assert on mtime and raw content,
    so the session-shared config (conftest) must not be in play."""
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"access_mode": "full"}), encoding="utf-8")
    saved = cfgmod.CONFIG_PATH
    cfgmod.CONFIG_PATH = path
    yield
    cfgmod.CONFIG_PATH = saved


def _read_raw():
    return json.loads(CONFIG_PATH().read_text(encoding="utf-8"))


def _mtime():
    return CONFIG_PATH().stat().st_mtime_ns


def _set_devices(devices):
    save_config({"remote_devices": devices})


async def _client():
    return AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test")


# ---- 1. Polling with no change does not touch the file ----


@pytest.mark.asyncio
async def test_remote_devices_poll_with_no_change_keeps_mtime():
    _set_devices([{"host_id": "h1", "url": "http://h1:8765", "status": "offline"}])
    before = _mtime()
    time.sleep(0.01)  # the filesystem clock must be able to see a write
    async with await _client() as c:
        r = await c.get("/api/remote/devices")
    assert r.status_code == 200
    assert r.json()["devices"][0]["host_id"] == "h1"
    assert _mtime() == before, "an unchanged device poll rewrote config.json"


@pytest.mark.asyncio
async def test_workspaces_poll_with_no_change_keeps_mtime():
    _set_devices(
        [
            {
                "host_id": "h1",
                "url": "http://h1:8765",
                "status": "offline",
                "cached_workspaces": [],
            }
        ]
    )
    before = _mtime()
    time.sleep(0.01)
    async with await _client() as c:
        r = await c.get("/api/workspaces")
    assert r.status_code == 200
    assert _mtime() == before, "an unchanged workspaces poll rewrote config.json"


# ---- 2. set_last_workspace: one write for repeated identical turns ----


def test_set_last_workspace_writes_once_for_same_value():
    set_last_workspace("/tmp/proj-a")
    assert load_config().get("last_workspace") == "/tmp/proj-a"
    first = _mtime()
    time.sleep(0.01)
    set_last_workspace("/tmp/proj-a")
    assert _mtime() == first, "a repeat of the same workspace rewrote config.json"
    # ...but a real change still lands.
    set_last_workspace("/tmp/proj-b")
    assert load_config().get("last_workspace") == "/tmp/proj-b"


def test_set_last_workspace_case_insensitive_match_skips_write():
    save_config({"last_workspace": "C:/Proj"})
    first = _mtime()
    time.sleep(0.01)
    set_last_workspace("c:/proj")
    assert _mtime() == first, "a case-only difference rewrote config.json"
    assert load_config().get("last_workspace") == "C:/Proj"


def test_set_last_workspace_empty_and_dot_never_write():
    before = _mtime()
    time.sleep(0.01)
    set_last_workspace("")
    set_last_workspace(".")
    set_last_workspace("   ")
    assert _mtime() == before


# ---- 3. Real changes are still stored ----


@pytest.mark.asyncio
async def test_device_name_change_is_still_stored():
    _set_devices([{"host_id": "h1", "url": "http://h1:8765", "status": "offline"}])
    # A registered session refreshes name/os/cached workspaces on the poll.
    session = remote_mod.RemoteSession(
        "http://h1:8765",
        "p",
        {"host_id": "h1", "hostname": "H1", "display_name": "Renamed host"},
    )

    async def proxy(method, path, **kwargs):
        import httpx

        return httpx.Response(200, json=[])

    session.proxy = proxy
    remote_mod.register_remote(session)
    try:
        async with await _client() as c:
            r = await c.get("/api/remote/devices")
        assert r.status_code == 200
        stored = _read_raw()["remote_devices"]
        assert stored[0]["name"] == "Renamed host"
        assert stored[0]["status"] == "online"
    finally:
        remote_mod.clear_remote()


@pytest.mark.asyncio
async def test_cached_workspace_change_is_still_stored():
    _set_devices([{"host_id": "h1", "url": "http://h1:8765", "status": "offline"}])
    session = remote_mod.RemoteSession(
        "http://h1:8765",
        "p",
        {"host_id": "h1", "hostname": "H1"},
    )

    async def proxy(method, path, **kwargs):
        import httpx

        return httpx.Response(
            200, json=[{"id": 7, "path": "/home/h1/repo", "label": "repo"}]
        )

    session.proxy = proxy
    remote_mod.register_remote(session)
    try:
        async with await _client() as c:
            r = await c.get("/api/remote/devices")
        assert r.status_code == 200
        stored = _read_raw()["remote_devices"]
        # The route namespaces host rows (remote:<host>:<path>) before storing.
        assert stored[0]["cached_workspaces"][0]["path"] == "remote:h1:/home/h1/repo"
    finally:
        remote_mod.clear_remote()


def test_device_removal_still_stores():
    _set_devices([{"host_id": "h1", "url": "http://h1:8765"}])
    main._save_remote_device_profiles([])
    assert _read_raw()["remote_devices"] == []
